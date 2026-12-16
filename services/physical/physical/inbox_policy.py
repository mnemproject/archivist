"""The `inbox_policy` book-local type — who may reach an inbox (organization build plan D1; O12, O13, Q3–Q6).

An inbox belongs to a DEPARTMENT (a namespace, whose own book holds the policy) or to a PERSON (their
principal book). Either way the policy is ONE record at the fixed path `/inbox/policy.yobj`:

  * `addresses` — the inbox's names: email addresses (optional, Q3) and/or chain addresses;
  * `mode` — `open` (everyone except `deny`), `closed` (only `allow`), `off` (nothing delivered);
  * `allow` / `deny` — each entry an exact email address, a whole domain written `@domain` (`*@domain` is
    normalised to it), or a chain address (compared exactly, case-sensitive);
  * `auto_deliver` — whether a sender that passes is delivered with no person approving (O13);
  * `unlisted` — what a `closed` inbox does with a sender not on `allow`: `hold` (default, Q4: visible to
    admins, never delivered) or `drop`.

`decide(policy, sender)` is the PURE matcher the post office drain applies before filing (D2 wires it; nothing
calls it yet). Its rules, in order: no policy → deliver with approval (today's behaviour); `off` → drop; a
policy missing either list → hold; the parsed sender on `deny` → drop (deny always wins); a sender that does
not parse → drop if any address-like token in it is on `deny`, else hold for a person; `closed` and not on
`allow` → `unlisted`; otherwise deliver, approval unless `auto_deliver`. The sender must already be
authenticated (see `decide`). A domain entry `@x.org` matches `x.org` and its subdomains, never a suffix off a
dot boundary (`evilx.org`).

Who may WRITE a namespace's policy (its admins) is enforced where the request is fulfilled (A2/A4), not here.
Mirrors `physical.app_role` / `physical.namespace_book`: a `*_LOCAL_TYPE` dict, pure builders walled by
`ValueError`, writers over any `content.Databook`."""
from __future__ import annotations

import re
from dataclasses import dataclass
from email.utils import getaddresses
from typing import Any, Optional
from uuid import UUID, uuid5

INBOX_POLICY_YTYPE = "/ytypes/inbox_policy/"
INBOX_POLICY_PATH = "/inbox/policy.yobj"
_INBOX_POLICY_UUID_NAMESPACE = UUID("6d1c0b2a-4e3f-4a5b-8c7d-9e0f1a2b3c4d")

MODES = ("open", "closed", "off")
OWNER_KINDS = ("namespace", "person")
UNLISTED = ("hold", "drop")
OUTCOMES = ("deliver", "hold", "drop")

# An ss58 address: base58 (no 0, O, I, l), long enough to be a real key — the shape, not a checksum.
_SS58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{40,60}$")
# Every address-like token in a raw sender string — lenient on purpose: it is used only to find a DENIED
# address hiding in a sender that does not parse (trailing junk, two addresses, an underscore in a label).
_TOKEN = re.compile(r"[^\s<>,;:\"'()\[\]@]+@[^\s<>,;:\"'()\[\]@]+")
# RFC 5322 dot-atom: the only local-part form compared. A quoted local part whose inside is a dot-atom is the SAME
# mailbox (`"bad"@x.org` is `bad@example.org`) and is unquoted; any other quoted form is not compared at all (held).
_DOT_ATOM = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*$")
_DOMAIN = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")


def inbox_policy_uuid(owner_kind: str, owner: str) -> str:
    """Deterministic per-inbox uuid — ONE policy per owner, so an edit supersedes the same record."""
    return str(uuid5(_INBOX_POLICY_UUID_NAMESPACE, f"inbox-policy:{owner_kind}:{owner}"))


def _is_chain_address(s: str) -> bool:
    return bool(_SS58.match(s))


def _key(entry: str) -> str:
    """How an entry is compared and deduped: a chain address by its PUBLIC KEY (`content.directory_machine.
    address_key`), so one key written under any ss58 prefix is ONE entry and matches every spelling of that key
    (plan D3, gate B1); anything else by its canonical string."""
    if _is_chain_address(entry):
        from content.directory_machine import address_key
        return "key:" + address_key(entry)
    return entry


def _canon_domain(domain: str) -> str:
    """A domain as it is compared: lower-cased, ONE trailing dot (the DNS root) dropped, and an
    internationalised domain in its ASCII (punycode) form, so `späm.example` compares as `xn--spm-qla.example`.
    A domain IDNA cannot encode is returned lower-cased as it is (and then fails `_DOMAIN`)."""
    d = domain.strip().lower()
    if d.endswith("."):
        d = d[:-1]
    if not d.isascii():
        # Python's codec is IDNA2003, which MAPS (ß→ss, ς→σ, fullwidth→ASCII, drops ZWJ/ZWNJ) where registries
        # (IDNA2008) keep distinct domains. A domain the codec would map is NOT compared — it returns "" and so
        # fails `_DOMAIN` (a sender is held, an entry refused) — so two different domains can never compare equal.
        try:
            ascii_form = d.encode("idna").decode("ascii")
            if ascii_form.encode("ascii").decode("idna") != d:
                return ""
        except UnicodeError:
            return ""
        d = ascii_form
    return d


def _local(local: str) -> Optional[str]:
    """The local part as compared: a dot-atom lower-cased; a quoted dot-atom unquoted; anything else None."""
    if len(local) >= 2 and local[0] == local[-1] == '"':
        local = local[1:-1]
    return local.lower() if _DOT_ATOM.match(local) else None


def _email(raw: str) -> Optional[str]:
    """`a@example.org` / `Name <A@example.org>` → `a@example.org`; anything that is not exactly one address → None (two
    addresses, trailing junk, a bad domain)."""
    found = getaddresses([raw])
    if len(found) != 1:
        return None
    addr = found[0][1].strip()
    if addr.count("@") != 1:
        return None
    local, domain = addr.split("@")
    local, domain = _local(local), _canon_domain(domain)
    if not local or not _DOMAIN.match(domain):
        return None
    return f"{local}@{domain}"


def normalise_entry(raw: Any) -> str:
    """One allow/deny entry in its canonical form — `@domain`, `a@example.org`, or a chain address unchanged.
    Raises ValueError for anything else."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"inbox_policy entry must be a non-empty string, got {raw!r}")
    s = raw.strip()
    if _is_chain_address(s):
        return s
    if s.startswith("*@"):
        s = s[1:]
    if s.startswith("@"):
        domain = _canon_domain(s[1:])
        if not _DOMAIN.match(domain):
            raise ValueError(f"inbox_policy entry {raw!r} is not a domain (write it @example.org)")
        return "@" + domain
    addr = _email(s)
    if addr is None:
        raise ValueError(f"inbox_policy entry {raw!r} is not an email address, an @domain or a chain address")
    return addr


def normalise_sender(raw: Any) -> Optional[str]:
    """A sender as the matcher compares it: a chain address unchanged, an email lower-cased and taken out of
    `Name <a@b>`; None for an empty or unparseable sender."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if _is_chain_address(s):
        return s
    return _email(s)


def _entries(values: Any, field: str) -> list:
    if values is None:
        return []
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise ValueError(f"inbox_policy {field} must be a list")
    out: list = []
    for v in values:
        n = normalise_entry(v)
        if _key(n) not in {_key(o) for o in out}:
            out.append(n)
    return out


def _addresses(values: Any) -> list:
    if values is None:
        return []
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise ValueError("inbox_policy addresses must be a list")
    out: list = []
    for v in values:
        n = normalise_sender(v)
        if n is None:
            raise ValueError(f"inbox_policy address {v!r} is not an email address or a chain address")
        if n not in out:
            out.append(n)
    return out


def build_inbox_policy(owner_kind: str, owner: str, *, mode: str, addresses: Any = (), allow: Any = (),
                       deny: Any = (), auto_deliver: bool = False, unlisted: str = "hold",
                       updated_by: str, updated_at: str, name: Optional[str] = None,
                       label: Optional[str] = None, description: Optional[str] = None,
                       uuid: Optional[str] = None) -> dict:
    """Build an `/ytypes/inbox_policy/` yObj (book-local). Pure; every wall is a ValueError. Emails are
    lower-cased (and taken out of `Name <a@b>`), `*@domain` becomes `@domain`, lists are deduped in order,
    and an entry on both `allow` and `deny` is refused."""
    if owner_kind not in OWNER_KINDS:
        raise ValueError(f"inbox_policy owner_kind must be one of {list(OWNER_KINDS)}, got {owner_kind!r}")
    if not owner or not isinstance(owner, str) or not owner.strip():
        raise ValueError("inbox_policy owner is required")
    owner = owner.strip()
    if owner_kind == "namespace" and not owner.startswith("/"):
        raise ValueError(f"inbox_policy namespace owner must be a namespace path (/a/b), got {owner!r}")
    if mode not in MODES:
        raise ValueError(f"inbox_policy mode must be one of {list(MODES)}, got {mode!r}")
    if unlisted not in UNLISTED:
        raise ValueError(f"inbox_policy unlisted must be one of {list(UNLISTED)}, got {unlisted!r}")
    if not isinstance(auto_deliver, bool):
        raise ValueError("inbox_policy auto_deliver must be true or false")
    if not updated_by or not isinstance(updated_by, str):
        raise ValueError("inbox_policy updated_by is required")
    if not updated_at or not isinstance(updated_at, str) or len(updated_at) < 10:
        raise ValueError("inbox_policy updated_at is required — an ISO date (YYYY-MM-DD…)")
    allow_l, deny_l = _entries(allow, "allow"), _entries(deny, "deny")
    both = [e for e in allow_l if _key(e) in {_key(d) for d in deny_l}]
    if both:
        raise ValueError(f"inbox_policy entries on both allow and deny: {both}")
    who = owner if owner_kind == "namespace" else f"{owner[:8]}…"
    return {
        "ytype": INBOX_POLICY_YTYPE,
        "ytype_label": "InboxPolicy",
        "name": name or "inbox-policy",
        "label": label or f"Inbox policy for {who}",
        "description": description or f"Who may reach the inbox of {who} ({mode}).",
        "uuid": uuid or inbox_policy_uuid(owner_kind, owner),
        "graph": [],
        "owner_kind": owner_kind,
        "owner": owner,
        "addresses": _addresses(addresses),
        "mode": mode,
        "allow": allow_l,
        "deny": deny_l,
        "auto_deliver": auto_deliver,
        "unlisted": unlisted,
        "updated_by": updated_by,
        "updated_at": updated_at,
    }


# ---- the matcher ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Decision:
    outcome: str            # "deliver" | "hold" | "drop"
    needs_approval: bool
    reason: str


def _matches(entry: str, sender: Optional[str]) -> bool:
    """Does one canonical entry match a normalised sender? A chain address matches exactly; an email exactly;
    `@x.org` matches `…@x.org` and `…@sub.x.org`, never `…@evilx.org`."""
    if sender is None:
        return False
    if entry.startswith("@"):
        if "@" not in sender:
            return False
        domain, want = sender.rsplit("@", 1)[1], entry[1:]
        return domain == want or domain.endswith("." + want)
    if _is_chain_address(entry) and _is_chain_address(sender):
        return _key(entry) == _key(sender)          # one key, any ss58 prefix (gate B1)
    return entry == sender


def _first_match(entries: list, sender: Optional[str]) -> Optional[str]:
    for raw in entries:
        try:
            entry = normalise_entry(raw)
        except ValueError:
            continue                    # a malformed stored entry matches nothing
        if _matches(entry, sender):
            return entry
    return None


def _denied_token(deny: list, raw: Any) -> Optional[str]:
    """The first deny entry matched by ANY address-like token in the raw sender string — so a denied address
    cannot slip past by not parsing (`bad@example.org;`, `Bad <bad@example.org> trailing`, `bad@example.org, other@example.org`,
    `bot@a_b.spam.example`)."""
    if not isinstance(raw, str):
        return None
    for tok in _TOKEN.findall(raw.replace('"', "")):
        local, domain = tok.rsplit("@", 1)
        hit = _first_match(deny, f"{local.lower()}@{_canon_domain(domain)}")
        if hit:
            return hit
    return None


def canonical_domain(domain: Any) -> Optional[str]:
    """A domain in the form the matcher compares (`_canon_domain`: lower-cased, root dot dropped, IDN as
    punycode), or None when it is not a domain the matcher would accept (including any domain IDNA2003 would
    MAP). Public so the post office binds an authenticated domain with the SAME canonicalisation (D2)."""
    if not isinstance(domain, str) or not domain.strip():
        return None
    d = _canon_domain(domain)
    return d if _DOMAIN.match(d) else None


def deny_match(deny: Any, raw: Any) -> Optional[str]:
    """The first `deny` entry matching `raw` — parsed as one sender when it parses, else by every address-like
    token in it — or None. DENY ONLY: the post office uses it for a sender it could NOT authenticate (D2),
    where `decide` would be wrong (handing `decide` the raw string would also match `allow`)."""
    if not isinstance(deny, list):
        return None
    who = normalise_sender(raw)
    if who is not None:
        return _first_match(deny, who)
    return _denied_token(deny, raw)


def allow_match(allow: Any, sender: Any) -> Optional[str]:
    """The first `allow` entry matching `sender`, compared exactly as `decide` compares it, or None. ALLOW ONLY,
    and only for a sender that parses: plan D3's narrow auto-approval needs an EXPLICIT allow entry (an `open`
    mode lets an unlisted sender through `decide`, which is not enough). The sender must already be
    authenticated, as for `decide`."""
    if not isinstance(allow, list):
        return None
    who = normalise_sender(sender)
    return _first_match(allow, who) if who is not None else None


def decide(policy: Optional[dict], sender: Any) -> Decision:
    """What the inbox does with a message from `sender` — PURE.

    `sender` MUST ALREADY BE AUTHENTICATED: for a chain address, the verified signer of the send (Q5); for
    email, an address aligned with a passing SPF/DKIM check — never the raw `From` header. This function
    trusts the string it is given, so the caller (the post office drain, D2) must pass only such a sender.

    Rules, in order:
      * no policy → deliver, needs approval ("no policy" — today's behaviour);
      * mode off → drop;
      * allow/deny missing or stored as anything but a list → hold, needs approval (fails safe);
      * the parsed sender on deny → drop (deny always wins);
      * a sender that does not parse → drop if ANY address-like token in it is on deny, else hold with approval
        ("unparseable sender"), in every mode. A quoted local part is unquoted when its inside is a plain
        dot-atom (`"bad"@x.org` is `bad@example.org`); any other quoting, and any domain Python's IDNA2003 codec
        would MAP (ß, ς, fullwidth, ZWJ), does not parse.
      * closed and not on allow → `unlisted` (hold by default, or drop), needs approval;
      * otherwise deliver, needing approval unless `auto_deliver` is exactly true.
    An exact-address entry is literal: `bad+tag@example.org` and `b.ad@example.org` are other mailboxes. Deny a whole
    `@domain` to be robust.
    An unknown stored mode or `unlisted` value fails safe to hold."""
    if not policy:
        return Decision("deliver", True, "no policy")
    mode = policy.get("mode")
    if mode == "off":
        return Decision("drop", False, "off")
    allow, deny = policy.get("allow"), policy.get("deny")
    if not isinstance(allow, list) or not isinstance(deny, list):
        # missing, None, a string, a tuple: every stored policy carries both lists, so anything else is malformed
        return Decision("hold", True, "malformed policy: allow/deny is not a list")
    who = normalise_sender(sender)
    if who is not None:
        denied = _first_match(deny, who)
        if denied:
            return Decision("drop", False, f"deny {denied}")
    else:
        # the raw scan only for a sender that does NOT parse: a parsed sender's display name is not its address,
        # and scanning it dropped legitimate mail ("Fwd spam@x <ok@z>")
        denied = _denied_token(deny, sender)
        if denied:
            return Decision("drop", False, f"deny {denied}")
        return Decision("hold", True, "unparseable sender")
    allowed = _first_match(allow, who)
    auto = policy.get("auto_deliver") is True
    if mode == "closed":
        if not allowed:
            unlisted = policy.get("unlisted", "hold")
            return Decision(unlisted if unlisted in UNLISTED else "hold", True, "closed: not on allow")
        return Decision("deliver", not auto, f"allow {allowed}")
    if mode == "open":
        return Decision("deliver", not auto, f"allow {allowed}" if allowed else "open")
    return Decision("hold", True, f"unknown mode {mode!r}")


# ---- the writers ------------------------------------------------------------------------------------------------

def _same(stored: Any, record: dict) -> bool:
    if not isinstance(stored, dict):
        return False
    strip = lambda r: {k: v for k, v in r.items() if k != "ytype_version"}  # noqa: E731
    return strip(stored) == strip(record)


def read_policy(book: Any) -> Optional[dict]:
    """The book's inbox policy, or None when it holds none. Reads the one fixed path (never lists `/inbox/`,
    which also holds the delivered messages)."""
    if not book.has_path(INBOX_POLICY_PATH):       # a set lookup: an empty book simply has no such path
        return None
    return book.read_record(INBOX_POLICY_PATH)


def file_policy(book: Any, record: dict, *, signer: Any, committed_at: str) -> dict:
    """File `record` at `/inbox/policy.yobj` (registering the type first when the book lacks it or holds an
    older copy) and anchor once. An unchanged policy (compared without `ytype_version`) is not re-filed and
    nothing is anchored. Filing STAMPS `ytype_version` into the caller's `record` in place. Returns
    `{"path", "unchanged": bool, "anchor": kuri|None, "type_registered": bool}`."""
    wrote_type = book.define_type(INBOX_POLICY_LOCAL_TYPE, signer=signer, if_absent=True) is not None
    unchanged = _same(read_policy(book), record)
    if not unchanged:
        book.file_record(record, INBOX_POLICY_PATH, ytype=INBOX_POLICY_YTYPE, signer=signer, anchor=False,
                         committed_at=committed_at)
    anchor = book.anchor(signer=signer, committed_at=committed_at) if (wrote_type or not unchanged) else None
    return {"path": INBOX_POLICY_PATH, "unchanged": unchanged, "anchor": anchor, "type_registered": wrote_type}


_ENTRY_DOC = ("an exact email address (lower-case), a whole domain written @domain (matches the domain and its "
              "subdomains), or a chain address (exact, case-sensitive)")

INBOX_POLICY_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "inbox_policy",
    "label": "Inbox Policy",
    "description": (
        "Who may reach one inbox — a department's (in its namespace book) or a person's (in their principal "
        "book), always at /inbox/policy.yobj. mode open delivers everyone except deny; closed delivers only "
        "allow, and an unlisted sender is held for a person (or dropped); off delivers nothing. deny always "
        "wins. auto_deliver says whether a sender that passes is delivered with no person approving. "
        "Book-local (no global schema, no YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "owner_kind": {"type": "string", "x:enum": list(OWNER_KINDS),
                           "description": "namespace (a department's inbox) or person."},
            "owner": {"type": "string",
                      "description": "The namespace path (/portkey/hr) or the person's chain address."},
            "addresses": {"type": "array", "items": {"type": "string"},
                          "description": "The inbox's names: email addresses (optional) and/or chain addresses."},
            "mode": {"type": "string", "x:enum": list(MODES),
                     "description": "open: everyone except deny; closed: only allow; off: nothing delivered."},
            "allow": {"type": "array", "items": {"type": "string"},
                      "description": f"Senders let in. Each entry is {_ENTRY_DOC}."},
            "deny": {"type": "array", "items": {"type": "string"},
                     "description": f"Senders always dropped (deny wins). Each entry is {_ENTRY_DOC}."},
            "auto_deliver": {"type": "boolean",
                             "description": "A sender that passes is delivered with no person approving."},
            "unlisted": {"type": "string", "x:enum": list(UNLISTED),
                         "description": "In closed mode, a sender not on allow is held for a person (hold, the "
                                        "default) or dropped."},
            "updated_by": {"type": "string", "description": "The chain address that last set the policy."},
            "updated_at": {"type": "string", "description": "ISO date/datetime of the last change."},
        },
        "required": ["owner_kind", "owner", "addresses", "mode", "allow", "deny", "auto_deliver", "unlisted",
                     "updated_by", "updated_at"],
    },
}


__all__ = ["INBOX_POLICY_YTYPE", "INBOX_POLICY_PATH", "INBOX_POLICY_LOCAL_TYPE", "MODES", "OWNER_KINDS",
           "UNLISTED", "OUTCOMES", "Decision", "inbox_policy_uuid", "normalise_entry", "normalise_sender",
           "build_inbox_policy", "decide", "file_policy", "read_policy", "canonical_domain", "deny_match",
           "allow_match"]
