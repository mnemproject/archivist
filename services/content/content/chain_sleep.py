"""Chain sleep mode, S1 — the records (docs/chain-sleep-mode.md §0, §3 step 8, §4 step 7).

A chain that is not needed for a while goes to **sleep**: its archive node's blocks are kept as range files
in a data book of a project on another, running chain (the host), and its GCP footprint is torn down.
Waking rebuilds the same chain (same genesis hash, same head) from that book. Two records mark the act on
the host chain, both filed in the HOST data book next to the ranges:

- `chain_sleep` (§3 step 8) — genesis, the final finalized block F and its hash H(F), every channel's
  `root_kuri` at F, the range files that rebuild the chain (contiguous from block 1 to F), the code book
  commit, key-custody POINTERS (never key bytes, §3 step 7), and the tap series + final tap holding the
  contents. The final tap's own record is never filed (a write after F), so the tap is DATA here, not an
  edge; the one edge is to the final range's commit marker `/chain/blocks/<from>-<F>.json`, a leaf of the
  same host data book that names F and H(F);
- `chain_wake` (§4 step 7) — the restored head after the replay, linked to the sleep record it woke from.

Both are BOOK-LOCAL yTypes (private first, as `tapping.py`'s types), on the same envelope. Builders are pure
and refuse anything an immutable record could not correct later. Nothing here touches a chain or a book.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, Sequence

from .tapping import REFERENCES, _edge, _envelope, _type_doc, _when, parse_series_id, parse_tap_id

SLEEP_YTYPE = "/ytypes/chain_sleep/"
WAKE_YTYPE = "/ytypes/chain_wake/"
DOCUMENT_YTYPE = "/ytypes/document/"

_END = r"(?![\s\S])"
_HASH32_RE = re.compile(rf"^0x[0-9a-f]{{64}}{_END}")
_KURI_RE = re.compile(rf"^blake3://[0-9a-f]{{64}}{_END}")
_UUID_RE = re.compile(rf"^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}{_END}")
#: A range file as `backup-blocks.sh` names it: `<from>-<to>.bin`, both nine-digit zero-padded heights.
_RANGE_RE = re.compile(rf"^([0-9]{{9}})-([0-9]{{9}})\.bin{_END}")
#: Records are named by their UTC second, so a sleep, a wake and a second sleep on one day never collide.
_STAMP = r"[0-9]{8}T[0-9]{6}Z"
_SLEEP_PATH_RE = re.compile(rf"^sleep/([0-9a-f]{{8}})/({_STAMP})\.yobj{_END}")
_SERIES_PAT = r"^[A-Z]{3}-S[1-9][0-9]*(?![\s\S])"
_TAP_PAT = r"^[A-Z]{3}-S[1-9][0-9]*-T[0-9]{4,}(?![\s\S])"

# ── key custody: pointers, never key bytes (§3 step 7) ──────────────────────────────────────────────
#: A field whose NAME says it holds a secret is refused anywhere in a custody row.
_SECRET_NAME_RE = re.compile(r"seed|secret|mnemonic|private", re.IGNORECASE)
#: A run of 64+ hex characters: a raw 32-byte key (or longer). Refused in `kind`, and in `location` once the
#: recognised scheme-qualified ids below are stripped.
_KEY_HEX_RE = re.compile(r"[0-9a-fA-F]{64,}")
#: Legitimate pointers that carry 64 hex: `metarium://0x<genesis>/…` (e.g. the K2 escrow folder
#: `metarium://0x<genesis>/<channel>/keyring/escrow/`) and a `blake3://<hash>` kuri.
_POINTER_ID_RE = re.compile(r"metarium://0x[0-9a-fA-F]{64}|blake3://[0-9a-fA-F]{64}")
#: A fingerprint is a SHORT identifier: an SS58 address, or a hex prefix of at most 16 characters
#: (optionally `sha256:` / `blake3:` prefixed). A full-length hex fingerprint is refused ON PURPOSE: a 32-byte
#: public key and a 32-byte seed are indistinguishable in hex, so a field that accepted one would accept the
#: other.
_SS58_RE = re.compile(rf"^[1-9A-HJ-NP-Za-km-z]{{46,48}}{_END}")
_FP_HEX_RE = re.compile(rf"^(?:(?:sha256|blake3):)?(?:0x)?[0-9a-fA-F]{{1,16}}{_END}")
#: BIP39 phrase lengths. A run of at least the shortest one, every token a BIP39 English word, is refused.
_MNEMONIC_MIN = 12
_WORD_RE = re.compile(r"[A-Za-z]+")
_WORDLIST = Path(__file__).with_name("wordlists") / "bip39_english.txt"
#: sha256 of the canonical BIP39 English list (bitcoin/bips `bip-0039/english.txt`).
BIP39_ENGLISH_SHA256 = "2f5eed53a4727b4bf8880d8f3f199efc90e58503646d9ff8eff3a2ed3b24dbda"
_CUSTODY_FIELDS = ("kind", "fingerprint", "location")

_HASH32 = {"type": "string", "pattern": _HASH32_RE.pattern}
_KURI = {"type": "string", "pattern": _KURI_RE.pattern}
_UUID = {"type": "string", "pattern": _UUID_RE.pattern}
_DATETIME = {"type": "string", "format": "date-time"}
_BLOCK = {"type": "object", "required": ["number", "hash"], "additionalProperties": False,
          "properties": {"number": {"type": "integer", "minimum": 1}, "hash": _HASH32}}

CHAIN_SLEEP_TYPE_DOC = _type_doc(
    "chain_sleep", "Chain sleep",
    "The mark a sleeping chain leaves on its host chain (chain sleep mode): genesis, the final finalized "
    "block, every channel's final root_kuri, the block range files that rebuild the chain from block 1, "
    "the code book commit, key-custody pointers (never key bytes) and the tap holding the contents.",
    {
        "genesis": _HASH32,
        "final_block": _BLOCK,
        "channels": {"type": "array", "minItems": 1,
                     "items": {"type": "object", "required": ["channel", "book_uuid", "root_kuri"],
                               "additionalProperties": False,
                               "properties": {"channel": {"type": "integer", "minimum": 0},
                                              "book_uuid": _UUID, "root_kuri": _KURI}}},
        "ranges": {"type": "array", "minItems": 1, "items": {"type": "string", "pattern": _RANGE_RE.pattern}},
        "code_book": {"type": "object", "required": ["book_uuid", "commit"], "additionalProperties": False,
                      "properties": {"book_uuid": _UUID, "commit": _KURI}},
        "key_custody": {"type": "array", "minItems": 1,
                        "items": {"type": "object", "required": list(_CUSTODY_FIELDS),
                                  "additionalProperties": False,
                                  "properties": {k: {"type": "string", "minLength": 1}
                                                 for k in _CUSTODY_FIELDS}}},
        "tap": {"type": "object", "required": ["series", "last_tap"], "additionalProperties": False,
                "properties": {"series": {"type": "string", "pattern": _SERIES_PAT},
                               "last_tap": {"type": "string", "pattern": _TAP_PAT}}},
        "slept_at": _DATETIME,
    },
    ["genesis", "final_block", "channels", "ranges", "code_book", "key_custody", "tap", "slept_at"],
)

CHAIN_WAKE_TYPE_DOC = _type_doc(
    "chain_wake", "Chain wake",
    "A sleeping chain brought back (chain sleep mode): the head its replay restored, filed next to the "
    "sleep record it woke from.",
    {
        "genesis": _HASH32,
        "restored_head": _BLOCK,
        "sleep_record": {"type": "string", "pattern": _SLEEP_PATH_RE.pattern},
        "woke_at": _DATETIME,
    },
    ["genesis", "restored_head", "sleep_record", "woke_at"],
)

TYPE_DOCS = (CHAIN_SLEEP_TYPE_DOC, CHAIN_WAKE_TYPE_DOC)
_LOCAL = {d["name"]: d for d in TYPE_DOCS}


def type_loader(fallback=None):
    """A `schema.validate_yobj` loader: these local types first, then `fallback` (default: the bundled
    global snapshot) — the same shape as `tapping.type_loader`."""
    if fallback is None:
        from .schema import _load as fallback  # noqa: PLC0415

    def load(name: str) -> dict:
        from .schema import ytype_name  # noqa: PLC0415
        n = ytype_name(name)
        return _LOCAL[n] if n in _LOCAL else fallback(n)
    return load


# ── checks ───────────────────────────────────────────────────────────────────────────────────────────

def _hash32(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _HASH32_RE.fullmatch(value.lower()):
        raise ValueError(f"{name} must be a 0x-prefixed 32-byte hex hash, got {value!r}")
    return value.lower()


def _uuid(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value.lower()):
        raise ValueError(f"{name} must be a book uuid, got {value!r}")
    return value.lower()


def _kuri(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _KURI_RE.fullmatch(value):
        raise ValueError(f"{name} must be a blake3:// kuri, got {value!r}")
    return value


def _block(name: str, block: Any) -> dict:
    if not isinstance(block, dict):
        raise ValueError(f"{name} is required, as {{number, hash}}")
    n = block.get("number")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise ValueError(f"{name}.number must be an integer >= 1, got {n!r}")
    if block.get("hash") in (None, ""):
        raise ValueError(f"{name}.hash is required (a head is named by its hash, not only its number)")
    return {"number": n, "hash": _hash32(f"{name}.hash", block["hash"])}


def _stamp(name: str, value: Any) -> str:
    """An ISO-8601 date-time WITH a timezone → its UTC second, `YYYYMMDDTHHMMSSZ` (the record's name)."""
    dt: datetime = _when(name, value)
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _channels(rows: Any) -> list:
    rows = list(rows or ())
    if not rows:
        raise ValueError("a sleep record names at least one channel's final root_kuri")
    out, seen = [], set()
    for r in rows:
        if not isinstance(r, dict):
            raise ValueError(f"a channel row is an object, got {r!r}")
        ch = r.get("channel")
        if not isinstance(ch, int) or isinstance(ch, bool) or ch < 0 or ch in seen:
            raise ValueError(f"bad or repeated channel {ch!r}")
        seen.add(ch)
        out.append({"channel": ch, "book_uuid": _uuid(f"channel {ch} book_uuid", r.get("book_uuid")),
                    "root_kuri": _kuri(f"channel {ch} root_kuri", r.get("root_kuri"))})
    return sorted(out, key=lambda c: c["channel"])


def parse_range(name: Any) -> tuple[int, int]:
    """`000000001-000050000.bin` → (1, 50000); refuses any other spelling and `from > to`."""
    m = _RANGE_RE.fullmatch(name) if isinstance(name, str) else None
    if not m:
        raise ValueError(f"not a range file name <9-digit from>-<9-digit to>.bin: {name!r}")
    lo, hi = int(m.group(1)), int(m.group(2))
    if lo > hi:
        raise ValueError(f"range {name} runs backwards")
    return lo, hi


def check_ranges(names: Sequence[str], final_number: int) -> list:
    """The range files, ordered, covering blocks 1..`final_number` exactly once each: no gap, no overlap,
    nothing past the final block. Returns the names in block order."""
    parsed = sorted((parse_range(n), n) for n in (names or ()))
    if not parsed:
        raise ValueError("a sleep record lists the range files that rebuild the chain")
    expect = 1
    for (lo, hi), n in parsed:
        if lo < expect:
            raise ValueError(f"range {n} overlaps the range before it (starts at {lo}, expected {expect})")
        if lo > expect:
            raise ValueError(f"gap before range {n}: blocks {expect}..{lo - 1} are in no range")
        expect = hi + 1
    if expect - 1 != final_number:
        raise ValueError(f"the ranges end at block {expect - 1}, the final block is {final_number}")
    return [n for _, n in parsed]


def range_marker_path(range_name: str) -> str:
    """The commit marker of a range in the host data book (flat layout, plan §0):
    `000100001-000120000.bin` → `/chain/blocks/000100001-000120000.json`."""
    parse_range(range_name)
    return f"/chain/blocks/{range_name[:-len('.bin')]}.json"


@lru_cache(maxsize=1)
def bip39_english() -> frozenset:
    """The BIP39 English wordlist (vendored data file, pinned by sha256)."""
    data = _WORDLIST.read_bytes()
    if hashlib.sha256(data).hexdigest() != BIP39_ENGLISH_SHA256:
        raise RuntimeError(f"{_WORDLIST} is not the canonical BIP39 English list")
    words = frozenset(data.decode("ascii").split())
    if len(words) != 2048:
        raise RuntimeError(f"{_WORDLIST} holds {len(words)} words, not 2048")
    return words


def has_mnemonic(text: str) -> bool:
    """True when `text` holds a run of 12+ consecutive BIP39 English words (any case, anywhere in the text):
    the shortest BIP39 phrase, or a longer one (15/18/21/24) that contains it. Ordinary prose fails the
    test because most English words are not on the list."""
    words, run = bip39_english(), 0
    for tok in _WORD_RE.findall(text):
        run = run + 1 if tok.lower() in words else 0
        if run >= _MNEMONIC_MIN:
            return True
    return False


def _names(value: Any):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _names(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _names(v)


def _fingerprint(value: str) -> str:
    """A SHORT identifier: an SS58 address, or a hex prefix of at most 16 characters (optionally `sha256:` /
    `blake3:` prefixed). Full-length hex is refused on purpose — a public key and a seed are
    indistinguishable in hex."""
    ss58 = _SS58_RE.fullmatch(value) and not re.fullmatch(r"[0-9a-fA-F]+", value)
    if not (ss58 or _FP_HEX_RE.fullmatch(value)):
        raise ValueError(f"key_custody fingerprint must be an SS58 address or a hex prefix of at most 16 "
                         f"characters (optionally sha256:/blake3:), got a {len(value)}-character value; a "
                         f"full-length hex fingerprint is refused because it cannot be told apart from key bytes")
    return value


def check_custody(rows: Any) -> list:
    """Key-custody POINTERS: each `{kind, fingerprint, location}` (§3 step 7). Refused, before the shape is
    checked so a secret is named as a secret:
    - a field (at any depth) named seed / secret / mnemonic / private;
    - in any field, a run of 12+ BIP39 English words (a mnemonic, also embedded in other text);
    - in `kind`, a run of 64+ hex characters; in `location` the same, after stripping the legitimate
      `metarium://0x<64 hex>` and `blake3://<64 hex>` ids a pointer may carry;
    - a `fingerprint` that is not a SHORT identifier (`_fingerprint`)."""
    rows = list(rows or ())
    if not rows:
        raise ValueError("a sleep record names where the chain's keys are kept (key_custody)")
    out = []
    for r in rows:
        if not isinstance(r, dict):
            raise ValueError(f"a key_custody row is an object, got {type(r).__name__}")
        for k in _names(r):
            if _SECRET_NAME_RE.search(str(k)):
                raise ValueError(f"key_custody holds a field named {k!r}: key material never goes in a record")
        extra = set(r) - set(_CUSTODY_FIELDS)
        if extra:
            raise ValueError(f"key_custody fields are {_CUSTODY_FIELDS}; unexpected {sorted(extra)}")
        for k in _CUSTODY_FIELDS:
            if not isinstance(r.get(k), str) or not r[k].strip():
                raise ValueError(f"key_custody {k} is required, as text")
        for k in _CUSTODY_FIELDS:
            if has_mnemonic(r[k]):
                raise ValueError(f"key_custody {k} holds what looks like a BIP39 mnemonic phrase; record a pointer")
        if _KEY_HEX_RE.search(r["kind"]):
            raise ValueError("key_custody kind holds a run of 64+ hex characters (key bytes?)")
        if _KEY_HEX_RE.search(_POINTER_ID_RE.sub("", r["location"])):
            raise ValueError("key_custody location holds a run of 64+ hex characters (key bytes?) outside a "
                             "metarium:// or blake3:// id")
        _fingerprint(r["fingerprint"])
        out.append({k: r[k] for k in _CUSTODY_FIELDS})
    return out


def _tap(tap: Any) -> dict:
    if not isinstance(tap, dict) or not tap.get("series") or not tap.get("last_tap"):
        raise ValueError("a sleep record needs the final tap holding the contents: {series, last_tap} "
                         "(decommission does not start without a tap, §3 step 1)")
    code, s = parse_series_id(tap["series"])
    tcode, ts, _ = parse_tap_id(tap["last_tap"])
    if (code, s) != (tcode, ts):
        raise ValueError(f"tap {tap['last_tap']} is not in series {tap['series']}")
    return {"series": tap["series"], "last_tap": tap["last_tap"]}


# ── paths + builders ─────────────────────────────────────────────────────────────────────────────────

def sleep_path(genesis: str, slept_at: Any) -> str:
    """`sleep/<genesis first 8 hex>/<YYYYMMDDTHHMMSSZ>.yobj` (UTC) in the host data book."""
    g = _hash32("genesis", genesis)
    return f"sleep/{g[2:10]}/{_stamp('slept_at', slept_at)}.yobj"


def wake_path(genesis: str, woke_at: Any) -> str:
    """The wake record sits next to the sleep records: `sleep/<genesis8>/wake-<YYYYMMDDTHHMMSSZ>.yobj`."""
    g = _hash32("genesis", genesis)
    return f"sleep/{g[2:10]}/wake-{_stamp('woke_at', woke_at)}.yobj"


def build_chain_sleep(*, genesis: str, final_block: dict, channels: Sequence[dict], ranges: Sequence[str],
                      code_book: dict, key_custody: Sequence[dict], tap: dict, slept_at: str) -> dict:
    """A `chain_sleep` record (§3 step 8). Refuses: genesis or final block hash missing/malformed; no
    channel; ranges that do not cover 1..final_block.number exactly once; a code book without a commit
    kuri; key bytes in custody; no tap. One edge: `rel:references` the final range's commit marker
    (`/chain/blocks/<from>-<F>.json`) in the same host data book."""
    g = _hash32("genesis", genesis)
    head = _block("final_block", final_block)
    chans = _channels(channels)
    rng = check_ranges(list(ranges or ()), head["number"])
    if not isinstance(code_book, dict):
        raise ValueError("code_book is required, as {book_uuid, commit}")
    cb = {"book_uuid": _uuid("code_book.book_uuid", code_book.get("book_uuid")),
          "commit": _kuri("code_book.commit", code_book.get("commit"))}
    custody = check_custody(key_custody)
    tp = _tap(tap)
    path = sleep_path(g, slept_at)
    ident = path[:-len(".yobj")]
    graph = [_edge(REFERENCES, DOCUMENT_YTYPE, "Document", range_marker_path(rng[-1]))]
    y = _envelope(SLEEP_YTYPE, "Chain sleep", ident,
                  f"Chain {g[:10]}… asleep at block {head['number']} ({_stamp('slept_at', slept_at)}).", graph)
    y.update({"genesis": g, "final_block": head, "channels": chans, "ranges": rng, "code_book": cb,
              "key_custody": custody, "tap": tp, "slept_at": slept_at})
    return y


def build_chain_wake(*, genesis: str, restored_head: dict, sleep_record: str, woke_at: str,
                     sleep: Optional[dict] = None) -> dict:
    """A `chain_wake` record (§4 step 7). Refuses a restored head without its hash, a malformed sleep record
    path, and one of another chain. When the sleep record itself is passed as `sleep`, it must be this
    chain's, `sleep_record` must be its own path, and the restored head must equal its final block (the
    replay check, §4 step 3). Edge: `rel:references` the sleep record."""
    g = _hash32("genesis", genesis)
    head = _block("restored_head", restored_head)
    m = _SLEEP_PATH_RE.fullmatch(sleep_record) if isinstance(sleep_record, str) else None
    if not m:
        raise ValueError(f"sleep_record must be a sleep/<genesis8>/<YYYYMMDDTHHMMSSZ>.yobj path, "
                         f"got {sleep_record!r}")
    if m.group(1) != g[2:10]:
        raise ValueError(f"sleep record {sleep_record} is not this chain's ({g[2:10]})")
    if sleep is not None:
        if not isinstance(sleep, dict) or sleep.get("ytype") != SLEEP_YTYPE:
            raise ValueError("sleep must be the chain_sleep record itself")
        if sleep.get("genesis") != g:
            raise ValueError("the sleep record is another chain's (genesis differs)")
        if f"{sleep.get('name')}.yobj" != sleep_record:
            raise ValueError(f"sleep_record {sleep_record} is not the passed sleep record's own path "
                             f"({sleep.get('name')}.yobj)")
        if sleep.get("final_block") != head:
            raise ValueError(f"restored head {head} is not the sleep record's final block {sleep.get('final_block')}")
    path = wake_path(g, woke_at)
    graph = [_edge(REFERENCES, SLEEP_YTYPE, "Chain sleep", sleep_record)]
    y = _envelope(WAKE_YTYPE, "Chain wake", path[:-len(".yobj")],
                  f"Chain {g[:10]}… woke at block {head['number']} ({_stamp('woke_at', woke_at)}).", graph)
    y.update({"genesis": g, "restored_head": head, "sleep_record": sleep_record, "woke_at": woke_at})
    return y
