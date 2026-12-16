"""Nickname paths for the directory by address (docs/design/security-namespace-and-agent.md §6).

The directory already maps an address to a person: address → handle → identity document → principal book
(docs/directory.md; the handle is `mnem_core.directory_identity.derive_handle`, eight Crockford base32 characters,
keyed, fixed for life). This module gives that principal a human path:

    /<namespace>/<nickname>-<suffix>/          e.g. /kilai/security/naledi-7kq2m/  (the security agent)

- **nickname**: a word from one of many languages (a star, rain, a bird, a term of endearment), picked
  deterministically from the handle as SUGGESTIONS; the person keeps one, or types their own word.
- **suffix**: from the handle and the namespace, keyed with the directory's key in production (HMAC-SHA256), in an
  alphabet with no vowels and no digit that reads as a vowel or an s (`26789` and Crockford consonants), so a suffix
  cannot spell a word, nor a leetspeak one. Different in each namespace, so one person's paths can't be linked
  across namespaces, and without the key a suffix can't be traced to a handle. Five characters by default; longer
  only when `<nickname>-<suffix>` is already taken in that namespace. Once assigned it never shortens.
- **stable**: a rename keeps the suffix when it can, and the old path redirects for a year and is then retired,
  never given to anyone else (the username rule, mnembyte-hosting-design §11h).

Pure: no chain, no book; the key is the caller's (the directory's). The registry that records assignments (and refuses a taken path) is
the directory's; this module computes, validates and suggests.

THE LIST, AND ITS ONE RULE. An entry is a word whose MAIN use in its own language is a common word: a noun, an
adjective, a term of endearment. Many common words are also given names (hana, yuki, deniz, naledi, kai); the test is
the word's main use, not whether anyone is called it. So these are OUT, and the module keeps the reason:
- a word used chiefly as a personal name, or the name of a famous real person: aram, yasmin, aylin, nadim, zola;
- the name of a deity, even when it is also the common word: luna, vesna, marama, bulan, tara, tala, lani; and
  anything sacred (a prophet, a saint, a sacred place): nabi, hira, sao, tenger, manu;
- a word that is vulgar, a slur, or slang in another widely spoken language: pula, pupa, fika, minou; and words
  with an unwanted association: fuchs;
- a word that looks like a reserved name by skeleton: mali (reads as `mail`).
Romanised to plain ASCII. Each entry still wants a native speaker's review before it is shown to people (design
§6.4, open question); `reviewed` records who has.

THE SUFFIX NEVER CARRIES A DENIED SUBSTRING (`DENY_SUBSTRINGS`: hate codes and vowel-less vulgarities, e.g. kkk, 88, h8,
fck, wtf). A hit moves to the next attempt of the keyed hash, deterministically, so the same handle always gets the same
suffix.

THE KEY IS REQUIRED. A suffix is keyed with the directory's nickname subkey; without it a suffix could be matched to
a handle by anyone who reads the directory book. `offline=True` is the only way to compute one without the key (tests,
local previews), and a path computed that way must never be published.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

LIST_VERSION = "1"
DENY_SUBSTRINGS = ("kkk", "88", "hh", "ss", "fck", "fgt", "fkn", "fkd", "cnt", "sht", "dck", "twt", "kkz", "jzz", "h8", "wtf",
                    "fk", "69", "666", "ngr", "bch", "mfk", "mfr", "f2k", "shx", "xxx", "kms", "nzs", "fkr")
MAX_ATTEMPTS = 64
SUFFIX_ALPHABET = "26789bcdfghjkmnpqrstvwxz"   # Crockford base32 lower case, without a e y, and without 0 1 3 4 5 (they read as o i e a s)
SUFFIX_MIN = 5
SUFFIX_MAX = 12
REDIRECT_FOR = timedelta(days=365)
NICK_RE = re.compile(r"^[a-z]{3,16}$")
HANDLE_RE = re.compile(r"^[0-9a-hjkmnp-tv-z]{8}$")      # mnem_core.directory_identity: 8 lowercase Crockford base32
NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}(/[a-z0-9][a-z0-9-]{0,62})*$")
PATH_RE = re.compile(r"^/(?P<ns>[a-z0-9][a-z0-9/-]*)/(?P<nick>[a-z]{3,16})-(?P<sfx>[26789bcdfghjkmnpqrstvwxz]{5,12})/$")


@dataclass(frozen=True)
class Nick:
    word: str
    language: str
    region: str
    meaning: str


# (word, language, region, meaning). Regions: africa, west-asia, europe, south-asia, east-asia, southeast-asia,
# pacific, americas. Kept in region order; the picker draws across regions, so the order does not bias it.
_RAW = """
zuri|Swahili|africa|beautiful, good
tembo|Swahili|africa|elephant
jua|Swahili|africa|sun
mvua|Swahili|africa|rain
duma|Swahili|africa|cheetah
kito|Swahili|africa|jewel
amani|Swahili|africa|peace
tamu|Swahili|africa|sweet
ayo|Yoruba|africa|joy
langa|Zulu|africa|sun
naledi|Sesotho|africa|star
qamar|Arabic|west-asia|moon
shirin|Persian|west-asia|sweet
setareh|Persian|west-asia|star
baran|Persian|west-asia|rain
tal|Hebrew|west-asia|dew
shai|Hebrew|west-asia|gift
noga|Hebrew|west-asia|glow, the evening star
deniz|Turkish|west-asia|sea
yildiz|Turkish|west-asia|star
toprak|Turkish|west-asia|earth, soil
lumi|Finnish|europe|snow
kuu|Finnish|europe|moon
ilma|Finnish|europe|air
nalle|Finnish|europe|teddy bear
hygge|Danish|europe|cosiness
lagom|Swedish|europe|just enough
neve|Italian|europe|snow
sole|Italian|europe|sun
brisa|Spanish|europe|breeze
cielo|Spanish|europe|sky; an endearment
nube|Spanish|europe|cloud
mar|Spanish|europe|sea
chispa|Spanish|europe|spark; an endearment
saudade|Portuguese|europe|a fond longing
lua|Portuguese|europe|moon
flor|Portuguese|europe|flower
amsel|German|europe|blackbird
spatz|German|europe|sparrow; an endearment
sowa|Polish|europe|owl
lis|Polish|europe|fox
iskra|Croatian|europe|spark
zora|Serbian|europe|dawn
zvezda|Bulgarian|europe|star
solnyshko|Russian|europe|little sun; an endearment
zaychik|Russian|europe|little hare; an endearment
dor|Romanian|europe|longing
cariad|Welsh|europe|love, darling
stor|Irish|europe|treasure; an endearment
etoile|French|europe|star
nuage|French|europe|cloud
bijou|French|europe|jewel
loulou|French|europe|an endearment
megh|Hindi|south-asia|cloud
baadal|Hindi|south-asia|cloud
titli|Hindi|south-asia|butterfly
chidiya|Hindi|south-asia|little bird
gudiya|Hindi|south-asia|doll; an endearment
mithu|Bengali|south-asia|parrot; an endearment
pakhi|Bengali|south-asia|bird
nodi|Bengali|south-asia|river
nila|Tamil|south-asia|moon
kili|Tamil|south-asia|parrot
malar|Tamil|south-asia|flower
thendral|Tamil|south-asia|gentle breeze
mazhai|Tamil|south-asia|rain
kuyil|Tamil|south-asia|koel, a songbird
chellam|Tamil|south-asia|darling
kanmani|Tamil|south-asia|apple of the eye
mayil|Tamil|south-asia|peacock
vaanam|Tamil|south-asia|sky
chinnu|Malayalam|south-asia|little one
bangaram|Telugu|south-asia|gold; an endearment
chinni|Telugu|south-asia|little
chand|Urdu|south-asia|moon
bulbul|Urdu|south-asia|nightingale
sitara|Urdu|south-asia|star
hana|Japanese|east-asia|flower
sora|Japanese|east-asia|sky
umi|Japanese|east-asia|sea
hoshi|Japanese|east-asia|star
kumo|Japanese|east-asia|cloud
yuki|Japanese|east-asia|snow
kaze|Japanese|east-asia|wind
neko|Japanese|east-asia|cat
tanuki|Japanese|east-asia|raccoon dog
haru|Japanese|east-asia|spring
sakura|Japanese|east-asia|cherry blossom
byeol|Korean|east-asia|star
haneul|Korean|east-asia|sky
bada|Korean|east-asia|sea
dal|Korean|east-asia|moon
baram|Korean|east-asia|wind
xingxing|Mandarin|east-asia|star
yueliang|Mandarin|east-asia|moon
baobei|Mandarin|east-asia|treasure; an endearment
xiaoyu|Mandarin|east-asia|light rain
xiaomao|Mandarin|east-asia|kitten
lanhua|Mandarin|east-asia|orchid
naran|Mongolian|east-asia|sun
saran|Mongolian|east-asia|moon
bintang|Malay|southeast-asia|star
langit|Malay|southeast-asia|sky
pelangi|Malay|southeast-asia|rainbow
sayang|Malay|southeast-asia|dear
embun|Malay|southeast-asia|dew
angin|Indonesian|southeast-asia|wind
mahal|Tagalog|southeast-asia|dear, beloved
ulan|Tagalog|southeast-asia|rain
bituin|Tagalog|southeast-asia|star
dagat|Tagalog|southeast-asia|sea
nalu|Hawaiian|pacific|wave
makani|Hawaiian|pacific|wind
honu|Hawaiian|pacific|sea turtle
pua|Hawaiian|pacific|flower
kai|Hawaiian|pacific|sea
tui|Maori|pacific|tui, a songbird
aroha|Maori|pacific|love, compassion
ruru|Maori|pacific|owl
kereru|Maori|pacific|wood pigeon
whetu|Maori|pacific|star
colibri|Spanish|americas|hummingbird
pajarito|Spanish|americas|little bird
tesoro|Spanish|americas|treasure; an endearment
lucero|Spanish|americas|bright star
tucan|Spanish|americas|toucan
capivara|Portuguese|americas|capybara
xodo|Portuguese|americas|darling
dengo|Portuguese|americas|tenderness
doudou|Haitian Creole|americas|darling
"""

NICKNAMES: tuple[Nick, ...] = tuple(Nick(*line.split("|")) for line in _RAW.strip().splitlines())
BY_WORD = {n.word: n for n in NICKNAMES}
REGIONS = tuple(dict.fromkeys(n.region for n in NICKNAMES))
reviewed: dict[str, str] = {}           # word → reviewer (a native speaker's handle), filled before v1 is shown


class NicknameError(ValueError):
    pass


# ------------------------------------------------------------------ reserved names (app-store-and-mnem-os §4.3)
# The floor until mnem-contracts' RESERVED_NAMES lands (S1): the union of the tenant and site slug lists, the §4.3
# rule 2 names, and the names that would let someone pass as the platform or its security team. The union, never
# the intersection.
RESERVED_FLOOR = frozenset("""
www api admin mnem mail app apps static cdn status index media intake sites drive mnembyte assets
marketplace app-store appstore store stores feeds music books video videos podcasts photography images
digital-images shorts help legal terms privacy about login signup account settings u user users explore search
kilai rsvp viewer concierge messenger loops kodi
security sec secure cert csirt psirt abuse trust safety root system sudo custodian operator official support
staff moderator mod team directory people org orgs
""".split())

_LOOKALIKE = (("rn", "m"), ("vv", "w"), ("0", "o"), ("5", "s"), ("l", "i"))
# Cyrillic and Greek letters that look like Latin ones (the common confusables); accents are stripped after this
_CONFUSABLE = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "ѕ": "s", "і": "i",
    "ї": "i", "ј": "j", "ԁ": "d", "ԛ": "q", "ԝ": "w", "һ": "h", "ӏ": "l", "к": "k", "м": "m", "т": "t", "н": "h",
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u",
    "χ": "x", "ω": "w", "ѵ": "v", "ɡ": "g", "ı": "i", "ȷ": "j",
})


def skeleton(name: str) -> set[str]:
    """The skeletons a name is compared by (§4.3 rule 3): NFKC, casefold, punycode decoded, - and _ removed, then the
    look-alike map. `1` reads as both `l` and `i`, so it yields two skeletons; `l` folds to `i` in both."""
    s = unicodedata.normalize("NFKC", str(name)).casefold()
    if s.startswith("xn--"):
        try:
            s = s.encode().decode("idna")
        except UnicodeError:
            pass
    s = s.translate(_CONFUSABLE)
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = s.replace("-", "").replace("_", "")
    out = set()
    for one in ("l", "i"):
        t = s.replace("1", one)
        for a, b in _LOOKALIKE:
            t = t.replace(a, b)
        out.add(t)
    return out


_RESERVED_SKELETONS = frozenset(k for n in RESERVED_FLOOR for k in skeleton(n))


def is_reserved(name: str, extra: Iterable[str] = ()) -> bool:
    """Whether `name` is reserved, or looks like a reserved name. The skeleton (NFKC, confusables folded, accents
    stripped, look-alikes mapped) is applied HERE, so no caller can forget it; a name that still holds a non-ASCII
    character after folding cannot be compared, and is treated as reserved (fail closed)."""
    keys = skeleton(name)
    if any(not k.isascii() for k in keys):
        return True
    if keys & _RESERVED_SKELETONS:
        return True
    return any(keys & skeleton(e) for e in extra)


def validate_nickname(word: str, *, reserved: Iterable[str] = (), deny: Iterable[str] = ()) -> str:
    """A nickname a person typed, or one from the list. `reserved`: the registry's reserved names (added to the
    floor); `deny`: the moderation list (§11g), compared by skeleton too. Returns the word; raises NicknameError."""
    w = str(word)
    if not NICK_RE.fullmatch(w):
        raise NicknameError(f"{word!r}: 3 to 16 lower-case letters a-z (romanise it; no digits or hyphens)")
    if is_reserved(w, reserved):
        raise NicknameError(f"{word!r} is reserved (or looks like a reserved name)")
    if any(skeleton(w) & skeleton(d) for d in deny):
        raise NicknameError(f"{word!r} is not allowed")
    return w


# ------------------------------------------------------------------ the suffix
def _check_handle(handle: str) -> str:
    if not HANDLE_RE.fullmatch(str(handle)):
        raise NicknameError(f"{handle!r} is not a directory handle (8 lower-case Crockford base32)")
    return handle


def _key(key: Optional[bytes], offline: bool) -> Optional[bytes]:
    if key is None and not offline:
        raise NicknameError("a suffix needs the directory's nickname key; offline=True is only for tests and local "
                            "previews, and such a path must never be published")
    return key


def _digits(handle: str, namespace: str, key: Optional[bytes], attempt: int = 0) -> str:
    """SUFFIX_MAX vowel-free characters for `handle` in `namespace`, attempt `attempt`; within one attempt every
    suffix is a prefix of this, so a longer one extends a shorter one."""
    msg = f"mnem-nick-suffix:v1:{namespace}:{_check_handle(handle)}" + (f":{attempt}" if attempt else "")
    digest = hmac.new(key, msg.encode(), hashlib.sha256).digest() if key else hashlib.sha256(msg.encode()).digest()
    n = int.from_bytes(digest, "big")
    out = []
    for _ in range(SUFFIX_MAX):
        n, r = divmod(n, len(SUFFIX_ALPHABET))
        out.append(SUFFIX_ALPHABET[r])
    return "".join(out)


def denied(suffix: str) -> bool:
    return any(d in suffix for d in DENY_SUBSTRINGS)


def suffixes(handle: str, *, namespace: str = "", key: Optional[bytes] = None, offline: bool = False,
             min_length: int = SUFFIX_MIN):
    """Every suffix `handle` may hold in `namespace`, in the order they are tried: attempt 0 at lengths min..12, then
    attempt 1, …; a length whose suffix holds a denied substring ends that attempt (a longer one would hold it too)."""
    key = _key(key, offline)
    for attempt in range(MAX_ATTEMPTS):
        d = _digits(handle, namespace, key, attempt)
        for length in range(max(SUFFIX_MIN, min_length), SUFFIX_MAX + 1):
            s = d[:length]
            if denied(s):
                break
            yield s


def suffix_for(handle: str, length: int = SUFFIX_MIN, *, namespace: str = "", key: Optional[bytes] = None,
               offline: bool = False) -> str:
    """The first suffix of `length` characters `handle` may hold in `namespace` (no denied substring)."""
    if not SUFFIX_MIN <= length <= SUFFIX_MAX:
        raise NicknameError(f"a suffix is {SUFFIX_MIN} to {SUFFIX_MAX} characters")
    for s in suffixes(handle, namespace=namespace, key=key, offline=offline, min_length=length):
        if len(s) == length:
            return s
    raise NicknameError("no clean suffix of that length")


def assign(namespace: str, word: str, handle: str, taken: Iterable[str], *, key: Optional[bytes] = None,
           offline: bool = False, min_length: int = SUFFIX_MIN, **checks) -> str:
    """The path for `handle` with nickname `word` in `namespace`: the first suffix (shortest first, ≥ min_length) whose
    path is not in `taken` (every path ever assigned in the namespace, retired ones included)."""
    validate_nickname(word, **checks)
    if not NAMESPACE_RE.fullmatch(namespace):
        raise NicknameError(f"namespace {namespace!r}: lower-case segments of letters, digits and hyphens")
    taken = set(taken)
    for sfx in suffixes(handle, namespace=namespace, key=key, offline=offline, min_length=min_length):
        p = path(namespace, word, sfx)
        if p not in taken:
            return p
    raise NicknameError(f"no free suffix for {word!r} in {namespace!r}; pick another nickname")


# ------------------------------------------------------------------ the path
def path(namespace: str, word: str, suffix: str) -> str:
    if not NAMESPACE_RE.fullmatch(namespace):
        raise NicknameError(f"namespace {namespace!r}: lower-case segments of letters, digits and hyphens")
    p = f"/{namespace}/{word}-{suffix}/"
    if not PATH_RE.fullmatch(p):
        raise NicknameError(f"{p!r} is not a nickname path")
    return p


def parse(p: str) -> Optional[dict]:
    """`{namespace, nickname, suffix}` for a nickname path, or None. Only the canonical form (lower case, a trailing
    slash) parses; the front answers any other spelling with a 308 to it, never a second copy."""
    m = PATH_RE.fullmatch(p or "")
    if not m or "//" in p or not NAMESPACE_RE.fullmatch(m["ns"]):
        return None
    return {"namespace": m["ns"], "nickname": m["nick"], "suffix": m["sfx"]}


# ------------------------------------------------------------------ suggestions
def suggest(handle: str, n: int = 5, *, exclude: Iterable[str] = ()) -> list[Nick]:
    """`n` distinct nicknames for `handle`, deterministic, each from a different region while regions last, so a
    person always sees a spread of languages. `exclude`: words they have already turned down."""
    _check_handle(handle)
    exclude = set(exclude)
    pool = [x for x in NICKNAMES if x.word not in exclude]
    out: list[Nick] = []
    regions: set[str] = set()
    i = 0
    while len(out) < min(n, len(pool)):
        h = int.from_bytes(hashlib.sha256(f"mnem-nick-pick:v{LIST_VERSION}:{handle}:{i}".encode()).digest()[:8], "big")
        i += 1
        cand = pool[h % len(pool)]
        if cand in out:
            continue
        if cand.region in regions and len(regions) < len(REGIONS) and i < 10_000:
            continue
        out.append(cand)
        regions.add(cand.region)
        if len(regions) == len({x.region for x in pool}):
            regions.clear()                   # every region shown once: start the spread again
    return out


# ------------------------------------------------------------------ renames
def rename(current: str, new_word: str, handle: str, taken: Iterable[str], *, now: Optional[datetime] = None,
           key: Optional[bytes] = None, offline: bool = False, **checks) -> dict:
    """A rename of `current` (this handle's path) to `new_word` in the same namespace. Returns
    `{path, redirect: {from, to, until}, retire: from}`: the old path answers 308 to the new one until `until`
    (a year), and is then retired, never assigned again (it stays in `taken`)."""
    cur = parse(current)
    if not cur:
        raise NicknameError(f"{current!r} is not a nickname path")
    if cur["suffix"] not in set(suffixes(handle, namespace=cur["namespace"], key=key, offline=offline)):
        raise NicknameError(f"{current!r} does not belong to this handle")
    taken = set(taken) | {current}
    new = assign(cur["namespace"], new_word, handle, taken, key=key, offline=offline, min_length=len(cur["suffix"]),
                 **checks)
    now = now or datetime.now(timezone.utc)
    until = (now + REDIRECT_FOR).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"path": new, "redirect": {"from": current, "to": new, "until": until}, "retire": current}


__all__ = ["BY_WORD", "NICKNAMES", "Nick", "NicknameError", "REGIONS", "RESERVED_FLOOR", "DENY_SUBSTRINGS", "SUFFIX_ALPHABET", "assign", "denied", "suffixes",
           "is_reserved", "parse", "path", "rename", "skeleton", "suffix_for", "suggest", "validate_nickname"]
