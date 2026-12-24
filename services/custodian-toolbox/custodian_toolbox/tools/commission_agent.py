"""`commission_agent` — the person commissions a machine agent (machine-agents design, row AG1; archivist
`docs/session-identity-and-agent-ecosystem.md` §3.6).

One PREVIEW then CONFIRM ceremony, as `register_machine` and PT2's `directory_edit_agent`: without `preview_digest` it
reads the directory and answers the whole commission — the `agent_identity` record (1.2.0, validated by mnem-core's own
builder), the SEAT PLAN and the seat term — with a digest, writing nothing; with the digest of that preview it writes
exactly that, refused if anything it was built from has changed.

THE SEAT PLAN is a plan, never a seat. It is derived from two lists and never from a tier the caller names:

  * `listen_on`  — namespace paths: the agent is to be a LISTENER there, never an actant;
  * `work_on`    — book uuids the person NAMES: the agent is to be an ACTANT there, on those books only.

Both lists are also the record's `scope` (the namespaces and books it MAY be seated on). Every entry must be one the
PERSON already holds on: any seat on a namespace, an ACTANT seat on a named book (`_person_holds`, which takes the tier
and fails closed: a read that failed or cannot tell refuses). Nothing here seats anyone: the seats are made by the seat
tools, one chain write each, on the person's word; this tool is inert.

WHAT IS RECORDED. The `agent_identity` record (its `scope` is the plan; agent_identity 1.2.0 has NO `ends_at` field) and,
for a namespace seat the agent ALREADY holds as a listener, its `seat_term` (the existing `set_term_for_invite_seat`).
Nothing else: a seat that does not exist yet, and every book seat, is answered `term: "pending_seat"`. No seat path reads
the commission's `ends_at`, so the end of a seat made LATER is not set by this tool: that is an open item for the design
(AG1 opens no new seat path), not something this tool does.

THE SEAT TERM is required: `ends_at`, an instant with a timezone, after now and no later than `MAX_TERM_DAYS` from
now. The clock is THIS HOST's (`_host_now`): a caller's `now` can only move the lower bound LATER, never the upper
bound, and never stamps a record.

WHO ASKS (`requested_by`): the person's root address, or an active address on an INTERACTIVE workstation of the
person, read over the merged directory (retired wins); never an agent, never a retired or headless machine's address,
never the agent being commissioned or an address of the machine it runs on. The agent's machine must be one of the
person's ACTIVE machines (judged on the merged directory, not on one copy).

AN EXISTING AGENT. A record already commissioned exactly this way is answered `done`, nothing written; one commissioned
differently is refused (it is edited with `directory_edit_agent`); a retired one is never commissioned again. An agent
filed but not yet commissioned keeps its `reports_to`, its `created_at` and its `environment` (a differing
`environment` is refused: it is part of its registration); the preview shows `before` and `after` of the commission.

NO KEY MATERIAL: the parameters are closed (an unknown one is refused by name, clipped); every free-text field is
screened (`_key_material`) and a refused text is never echoed; the answer carries only the record's own fields and
bounded reasons.

PARTIAL: the record lands first, in one pinned anchor; a seat term that then fails or raises is reported as
`partial`, naming what landed. Retrying with the same digest writes nothing again and sets the term."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..registry import tool
from .machines import DirectoryUnavailable, directory_book
from .onboarding import ConcurrentChange, _now_iso, _pinned_anchor, _settled, anchor_failure
from .seat_records import digest_of

TOOL = "commission_agent"
#: The longest a commissioned agent's seats may run before they must be renewed (days). A term is bounded, always.
MAX_TERM_DAYS = 90
#: Entries per list (the record's own scope limit is the same figure).
PLAN_MAX = 32
ECHO = 48                      # the most of the caller's input an answer repeats
#: Key WORDS, not words that merely appear in prose: a bare "seed", "keyring" or "keystore" is a plain word and is
#: allowed ("seed library", "keyring docs"); "seed phrase", "private key", a `//Alice` derivation path are not.
_KEY_WORDS = re.compile(
    r"(?i)\b(?:private[\s_-]?key|priv[\s_-]?key|secret[\s_-]?key|signing[\s_-]?key|seed[\s_-]?(?:phrase|words)|"
    r"mnemonic|passphrase|pass[\s_-]?phrase|secret[\s_-]?phrase|recovery[\s_-]?(?:phrase|words|seed))\b|"
    r"privkey|(?<![:/\w])//[A-Za-z0-9_]+|///")
_LONG_ALNUM = re.compile(r"[A-Za-z0-9]{20,}")
_HEX_RUN = re.compile(r"(?i)(?:0x)?[0-9a-f]{32,}")
_UUID = re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")   # a book id is not a key


def _clip(value: Any, n: int = ECHO) -> str:
    return str(value)[:n]


def _out(status: str, reason: Optional[str] = None, **extra: Any) -> dict:
    out = {"tool": TOOL, "status": status, **extra}
    if reason:
        out["reason"] = reason
    return out


def _host_now() -> str:
    """This host's wall clock, UTC. A seam: tests swap it."""
    return _now_iso()


def _instant(value: Any) -> Optional[datetime]:
    """`value` as an aware UTC datetime, or None when missing, unparseable, naive or out of range."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mixed_run(text: str) -> bool:
    """A run of 20+ letters and digits that is actually MIXED: it holds a digit and a letter, or flips case at least
    four times. A long plain word ("internationalization") is not one."""
    for m in _LONG_ALNUM.finditer(text):
        run = m.group(0)
        flips = sum(1 for a, b in zip(run, run[1:]) if a.isalpha() and b.isalpha() and a.islower() != b.islower())
        if (any(c.isdigit() for c in run) and any(c.isalpha() for c in run)) or flips >= 4:
            return True
    return False


#: A path segment that reads as words: CamelCase or lower-case words, ALL-CAPS words, then up to four digits
#: ("OrgName", "RepoName2", "Notes2026", "README"). A base64 secret's pieces are not.
_WORDLIKE = re.compile(r"(?:[A-Z]?[a-z]{2,}|[A-Z]{3,}(?![a-z]))+[0-9]{0,4}\Z")


def _b64ish(text: str) -> bool:
    """A base64-looking secret split by `/`, `+` or `=` ("wJalrXUt/K7MDENG/bPxRfi..."): the pieces joined are a run of
    20+ with upper case, lower case and a digit, or four case flips. A path or sentence in lower case is not one."""
    for m in re.finditer(r"[A-Za-z0-9]+(?:[/+=]+[A-Za-z0-9]+)+", text):
        if all(_WORDLIKE.match(seg) for seg in re.split(r"[/+=]+", m.group(0))):
            continue                                        # a URL or path made of words, not a secret
        run = re.sub(r"[/+=]", "", m.group(0))
        flips = sum(1 for x, y in zip(run, run[1:]) if x.isalpha() and y.isalpha() and x.islower() != y.islower())
        if len(run) >= 20 and ((any(c.isupper() for c in run) and any(c.islower() for c in run)
                                and any(c.isdigit() for c in run)) or flips >= 4):
            return True
    return False


def _glued_mnemonic(text: str) -> bool:
    """A recovery phrase written with its words run together ("legalwinnerthank..."): a run of 36+ letters that
    holds a chain of twelve or more BIP39 words (the archivist's vendored list, as `has_mnemonic`)."""
    from content import chain_sleep  # noqa: PLC0415
    words = chain_sleep.bip39_english()
    for m in re.finditer(r"[A-Za-z]{36,}", text):
        run = m.group(0).lower()
        best = [0] * (len(run) + 1)          # best[i]: most words in a chain ending at i; a chain may start ANYWHERE
        for i in range(len(run)):
            for j in range(i + 3, min(i + 8, len(run)) + 1):
                if run[i:j] in words:
                    best[j] = max(best[j], best[i] + 1)
        if max(best) >= 12:                  # so letters glued in front of (or behind) the phrase do not hide it
            return True
    return False


def _key_material(text: Any, *, name: bool = False) -> bool:
    """Whether a free text looks like key material: key words, a derivation path, a long hex run (also in groups),
    the core's base58 run, a mixed letters-and-digits run, a secret-shaped token, or twelve or more BIP39 words in a
    row (the archivist's own `chain_sleep.has_mnemonic`). `name=True` is the lighter screen for a text that must
    also pass `check_name` (a machine or agent name): hex and phrases only, since a name is allowed to hold a word.

    A screen, not a proof, and its limits are by design: a run of ELEVEN BIP39 words, a phrase written as 4-letter
    prefixes, and words with other letters between them are not caught (a lower threshold would refuse ordinary
    prose made of common words); the squash set below joins hex groups written with spaces or `- _ : , . / ;`.
    Also by design: a derivation path glued to a word ("Alice//hard", "example.com//Alice") is not caught (the
    path is matched only when it starts a token), a low risk next to the cost of refusing every URL."""
    import mnem_core.directory_machine as core  # noqa: PLC0415 — its shapes: one rule, not a copy
    from content import chain_sleep  # noqa: PLC0415 — the archivist's own BIP39 check and vendored list
    if not isinstance(text, str):
        return True
    text = _UUID.sub("", text)
    squashed = re.sub(r"[\s\-_:,.;/]", "", text)
    if name:
        return bool(_HEX_RUN.search(text) or _HEX_RUN.search(squashed) or _mixed_run(text)
                    or chain_sleep.has_mnemonic(text) or _glued_mnemonic(text))
    return bool(_KEY_WORDS.search(text) or _HEX_RUN.search(text) or _HEX_RUN.search(squashed)
                or core._SECRET_RE.search(text) or core._BASE58_RUN_RE.search(text)
                or _mixed_run(text) or _b64ish(text) or chain_sleep.has_mnemonic(text) or _glued_mnemonic(text))


def _person_holds(ctx: Any, deployment: dict, addresses: list, kind: str, ref: str, tier: str) -> Optional[bool]:
    """Whether ANY of the person's `addresses` holds, on the namespace `ref` (a path) or the book `ref` (a uuid), at
    least `tier`: `listener` (any seat) or `actant`. True / False, or None when it cannot be told (the read failed,
    or the book's channel is not known here): the caller refuses on anything but True. A seam: tests replace it.

    A namespace is read through the toolbox's own namespace-to-channel lookup and the channel's seat sets. A BOOK
    cannot be resolved to a channel from its uuid alone in the toolbox, so this default answers None (fail closed)
    until a lookup is supplied: until then only a `listen_on`-only commission can land."""
    if kind != "namespace":
        return None
    try:
        from . import seat_terms as stt  # noqa: PLC0415
        ch, why = stt._channel_of(ctx, ref, inventory_book_uuid=deployment.get("inventory_book_uuid"),
                                  inventory_channel=deployment.get("inventory_channel"))
        if why or ch is None:
            return None
        mb = stt._raw(ctx).mnembook
        tiers = [stt._tier(mb, a, int(ch)) for a in addresses]
        return any(t == "actant" or (t and tier != "actant") for t in tiers)
    except Exception:  # noqa: BLE001
        return None


def _agent_holds(ctx: Any, deployment: dict, address: str, path: str) -> Optional[str]:
    """The tier the AGENT already holds on namespace `path` (`listener`/`actant`), "" when none, None when unread.
    A seam: tests replace it."""
    try:
        from . import seat_terms as stt  # noqa: PLC0415
        ch, why = stt._channel_of(ctx, path, inventory_book_uuid=deployment.get("inventory_book_uuid"),
                                  inventory_channel=deployment.get("inventory_channel"))
        if why or ch is None:
            return None
        return stt.seat_tier(ctx, address, int(ch))
    except Exception:  # noqa: BLE001
        return None


def _set_term(ctx: Any, deployment: dict, address: str, path: str, ends_at: str, *, set_by: str, set_in: str,
              now: str) -> dict:
    """The agent's `seat_term` on a namespace it already holds a seat on, through the existing tool (every one of
    its own walls runs). A seam: tests replace it."""
    from . import seat_terms as stt  # noqa: PLC0415
    ch, why = stt._channel_of(ctx, path, inventory_book_uuid=deployment.get("inventory_book_uuid"),
                              inventory_channel=deployment.get("inventory_channel"))
    if why or ch is None:
        return {"status": "failed", "reason": "the namespace's channel could not be read"}
    res = stt.set_term_for_invite_seat(ctx, deployment=deployment, address=address, path=path, channel=int(ch),
                                       ends_at=ends_at, set_by=set_by, set_in=set_in, now=now)
    if res.get("status") == "kept":         # someone else's term was left alone: say when it ends
        try:
            db, _root = stt._directory(ctx, deployment)
            _leaf, term, _present = stt._read_leaf(db, address, int(ch))
            # only an OPEN term has an end: a cleared one still carries its old `ends_at` but the seat never ends
            open_term = term if isinstance(term, dict) and term.get("status") == "open" else {}
            res = {**res, "kept_ends_at": open_term.get("ends_at"),
                   "kept_status": term.get("status") if isinstance(term, dict) else None}
        except Exception:  # noqa: BLE001
            pass
    return res


SAME_KEYS = ("person", "machine", "agent", "address", "environment", "responsible", "status", "reports_to", "role",
             "purpose", "scope", "capabilities", "commissioned_by")


def _same_commission(rec: dict, new: dict) -> bool:
    return all(rec.get(k) == new.get(k) for k in SAME_KEYS)


@tool(TOOL)
def commission_agent(ctx: Any, *, person: str, machine: str, agent: str, address: str, environment: str,
                     handle: str, role: str, purpose: str, capabilities: list, ends_at: str, requested_by: str,
                     deployment: dict, listen_on: Optional[list] = None, work_on: Optional[list] = None,
                     preview_digest: Optional[str] = None, now: Optional[str] = None, **unknown: Any) -> dict:
    """Preview (no `preview_digest`) or confirm (with the digest of that preview) the commission of `agent` on
    `person`'s `machine`: its `address`, the `environment` it runs in, the person's `handle` (`commissioned_by`), its
    `role`, `purpose` and `capabilities` (closed lists, checked by the record's own builder), the seat plan
    (`listen_on` namespace paths: listener; `work_on` book uuids: actant) and the required `ends_at` of its seats.
    Emits `{"tool", "status": preview|done|partial|refused|routed|failed, "person", "machine", "agent", "record",
    "plan", "ends_at", "before", "digest"|"anchor"|"terms", "reason"}`. Nothing is seated here."""
    from content import directory_machine as dm  # noqa: PLC0415
    from content import machine_seat  # noqa: PLC0415

    def shown_name(v: Any) -> str:          # a name is repeated only when it is a valid, non-key-shaped name
        try:
            dm.check_name(v)
        except (ValueError, TypeError):
            return "[not shown]"
        return _clip(v) if not _key_material(v, name=True) else "[not shown]"

    def shown_address(v: Any) -> str:       # an address only when it is one
        try:
            dm._address(v, "address")
            return str(v)
        except (ValueError, TypeError):
            return "[not an address]"

    base = {"person": shown_address(person), "machine": shown_name(machine), "agent": shown_name(agent)}

    mname, aname = base["machine"], base["agent"]            # what an answer may repeat of them

    def refused(reason: str, status: str = "refused") -> dict:
        return _out(status, f"{reason} — nothing was written", **base)

    if unknown:
        names = sorted(_clip(k, 24) for k in unknown)[:6]
        return refused(f"{names} are not parameters of a commission (a commission names its seats only through "
                       f"listen_on and work_on; a tier, a key or a seat is never a parameter)")
    for lst, label in ((listen_on, "listen_on"), (work_on, "work_on")):
        if lst is not None and (not isinstance(lst, list) or len(lst) > PLAN_MAX
                                or not all(isinstance(x, str) for x in lst)):
            return refused(f"{label} is a list of at most {PLAN_MAX} texts")
    if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
        return refused("capabilities is a list of texts")
    listen_on, work_on = list(listen_on or []), list(work_on or [])
    # every free text is screened BEFORE anything else reads it, and a refused text is never repeated
    # (`machine` is not screened: it must be the name of an existing record, and a name may hold a word like "seed")
    for label, value, light in (("agent", agent, True), ("environment", environment, False),
                                ("handle", handle, False), ("role", role, False), ("purpose", purpose, False),
                                ("capabilities", capabilities, False), ("listen_on", listen_on, False),
                                ("work_on", work_on, False)):
        texts = value if isinstance(value, list) else [value]
        if any(_key_material(t, name=light) for t in texts):
            return refused(f"{label} is refused: it looks like a key, seed, secret or phrase, and none may be "
                           f"written into a record")
    # an invalid address or name is refused WITHOUT its value: the core's own message repeats what it was given
    for label, value in (("person", person), ("requested_by", requested_by), ("address", address)):
        try:
            dm._address(value, label)
        except (ValueError, TypeError):
            return refused(f"{label} is not a valid address")
    for label, value in (("machine", machine), ("agent", agent)):
        try:
            dm.check_name(value)
        except (ValueError, TypeError):
            return refused(f"{label} is not a valid name")
    if not listen_on and not work_on:
        return refused("the seat plan is empty: name at least one namespace to listen on or one book to work on")
    if role != "machine_agent":
        return refused("role must be 'machine_agent' (the duet role is set aside and is never commissioned here)")
    # THE SEAT TERM: required, in the future, bounded, on THIS HOST's clock (the caller's `now` only raises the floor)
    host = _instant(_host_now())
    if host is None:
        return refused("this host has no clock to bound the term by")
    caller = _instant(now)
    floor = max(host, caller) if caller is not None else host
    end = _instant(ends_at)
    if end is None:
        return refused("ends_at is required: every seat of an agent ends by itself (an instant with a timezone)")
    if end <= floor:
        return refused("ends_at is not after now: a seat's end is never set in the past")
    if end > host + timedelta(days=MAX_TERM_DAYS):
        return refused(f"ends_at is too far off: a commissioned agent's seats run at most {MAX_TERM_DAYS} days "
                       f"and are renewed by the person")
    ends = _z(end)
    stamp = _z(host)

    try:
        # loaded AT the root the one anchor is pinned to
        db, root = _settled(lambda: directory_book(getattr(ctx.stack, "raw", ctx.stack), deployment))
        records = dm.person_records(db, person)
        merged = dm.directory_records(db, addresses=[requested_by, person, address])
    except ConcurrentChange:
        return refused("the directory changed while it was being read; try again. Nothing was written", "routed")
    except DirectoryUnavailable as exc:
        return refused(str(exc), "routed")
    except Exception as exc:  # noqa: BLE001
        return refused(f"the directory could not be read ({type(exc).__name__})", "routed")

    # the machine and the agent are judged on the MERGED directory (every copy, retired wins), never on one copy
    mine = [r for r in merged if isinstance(r.get("person"), str) and dm.same_address(r["person"], person)]
    mrec = next((r for r in mine if r.get("ytype") == dm.MACHINE_YTYPE and r.get("machine") == machine), None)
    if mrec is None:
        return refused(f"{person} has no machine {mname!r} in the directory", "routed")
    if not db.has_path(dm.machine_path(person, machine)):
        return refused(f"{person}'s machine {mname!r} is filed only under /people/: the filing of an agent "
                       f"reads its machine at the legacy path, so it could not be written (re-file the machine first)")
    if mrec.get("status") != "active":
        return refused(f"{person}'s machine {mname!r} is retired: an agent is commissioned on an active machine")
    # WHO asks
    own = dm.machine_addresses_of(mrec) + [address]
    if any(dm.same_address(requested_by, a) for a in own if isinstance(a, str)):
        return refused("the requester is the agent or one of its machine's own addresses: a commission is the "
                       "person's act, never the agent's or its machine's")
    if not dm.may_add_machine_address(records, requested_by, person):
        return refused(f"{requested_by} may not commission for {person}: only the root address or an active address "
                       f"of one of their machines may ask, never an agent")
    listed = any(dm.same_address(requested_by, a) for r in merged if r.get("ytype") == dm.MACHINE_YTYPE
                 for a in dm.machine_addresses_of(r))
    if listed and not machine_seat.is_interactive_address(merged, requested_by):
        return refused(f"{requested_by} is on a retired, headless or unticked machine: only the root address or an "
                       f"address on an interactive workstation of {person} may commission")

    existing = next((r for r in mine if r.get("ytype") == dm.AGENT_IDENTITY_YTYPE and r.get("machine") == machine
                     and r.get("agent") == agent), None)
    if existing is not None:
        if existing.get("status") != "active":
            return refused(f"agent {aname!r} on {mname!r} is retired and can never be commissioned again; a new "
                           f"agent needs a new name and a new address")
        if not dm.same_address(existing.get("address"), address):
            return refused(f"agent {aname!r} on {mname!r} already has another address")
        if existing.get("environment") != environment:
            return refused("the agent is already filed with another environment: where it runs is part of its "
                           "registration and is not changed by a commission")
    try:
        new = dm.build_agent_identity(
            person, machine, agent, address=address, environment=environment, responsible=person,
            created_at=(existing or {}).get("created_at") or stamp, reports_to=(existing or {}).get("reports_to"),
            role=role, purpose=purpose, scope={"namespaces": listen_on, "books": work_on},
            capabilities=capabilities, commissioned_by=handle)
        new = dm._rebuilt(new)
    except (ValueError, KeyError, TypeError) as exc:
        return refused(f"the record would not be valid: {_clip(exc, 100)}")
    if existing is not None and all(k in existing for k in dm.AGENT_COMMISSION_KEYS) \
            and not _same_commission(existing, new):
        return refused(f"agent {aname!r} on {mname!r} is already commissioned differently: change its text with "
                       f"directory_edit_agent, never by commissioning it again")
    unchanged = existing is not None and _same_commission(existing, new)
    if not unchanged:                       # every wall of the filing, now, so a preview is never one confirm refuses
        try:
            dm.check_new_agent(merged, new)
        except ValueError as exc:
            return refused(f"the agent could not be filed: {_clip(exc, 100)}")
        if any(dm.same_address(address, a) for a in dm.machine_addresses_of(mrec)):
            return refused("an agent's address is never one of its machine's")

    # the seat plan: never more than listener on a namespace, actant on a named book, each one the person holds
    held_by = list(dm.active_machine_addresses(merged, person)) + [person]
    plan = ([{"kind": "namespace", "target": p, "tier": "listener", "ends_at": ends} for p in listen_on]
            + [{"kind": "book", "target": b, "tier": "actant", "ends_at": ends} for b in work_on])
    for row in plan:
        if _person_holds(ctx, deployment, held_by, row["kind"], row["target"], row["tier"]) is not True:
            return refused(f"the seat plan names {row['kind']} {_clip(row['target'])!r}, on which {person} does not "
                           f"hold what it asks (or it could not be read): an agent is never given more than the "
                           f"person holds")

    before = ({k: existing.get(k) for k in dm.AGENT_COMMISSION_KEYS} if existing is not None else None)
    after = {k: new.get(k) for k in dm.AGENT_COMMISSION_KEYS}
    # the clock is not part of what was previewed: a confirm minutes later is the same commission
    view = {"tool": TOOL, **base, "requested_by": requested_by, "before": before,
            "record": {k: v for k, v in new.items() if k != "created_at"}, "plan": plan, "ends_at": ends}
    digest = digest_of(view)
    # a commission that already stands is confirmed again with the digest it was first previewed under (no `before`)
    accepted = ((digest, digest_of({**view, "before": None}),
                 digest_of({**view, "before": {k: None for k in dm.AGENT_COMMISSION_KEYS}}))
                if unchanged else (digest,))
    shown = {"record": new, "plan": plan, "ends_at": ends, "before": before, "after": after, "unchanged": unchanged}
    if not preview_digest:
        return _out("preview", **base, **shown, digest=digest)
    if preview_digest not in accepted:
        return refused("this commission changed, or is not the one that was previewed; preview it again")

    # CONFIRM: the record in ONE pinned batch, then the term of each seat the agent already holds
    anchor = None
    if not unchanged:
        signer = getattr(ctx, "signer", None)
        try:
            dm.file_agent_identity(db, new, signer=signer, committed_at=stamp, anchor=False)
            anchor = _pinned_anchor(db, root, signer=signer, now=stamp)
        except Exception as exc:  # noqa: BLE001
            return _out("failed", anchor_failure(exc, f"the directory refused the commission ({type(exc).__name__}: "
                                                      f"{_clip(exc, 100)}) — nothing was written"), **base)
    terms, bad = [], []
    for row in plan:
        if row["kind"] != "namespace":
            terms.append({**row, "term": "pending_seat"})
            continue
        try:
            tier = _agent_holds(ctx, deployment, address, row["target"])
            if tier == "listener":
                res = _set_term(ctx, deployment, address, row["target"], ends, set_by=_clip(requested_by, 80),
                                set_in=f"commission_agent:{agent}", now=stamp)
                st = res.get("status")
                terms.append({**row, "term": st, **({"reason": _clip(res["reason"], 100)} if res.get("reason") else {})})
                if st == "kept":                 # another's term was left alone: fine only if it ends no later than ours
                    theirs = _instant(res.get("kept_ends_at"))
                    if theirs is None or theirs > end:
                        terms[-1]["reason"] = (
                            "another term was left as it is and it has no end (it was cleared)"
                            if res.get("kept_status") == "cleared"
                            else "another term was left as it is and ends later than this commission's")
                        bad.append(row["target"])
                elif st not in ("done", "unchanged"):
                    bad.append(row["target"])
            elif tier:
                terms.append({**row, "term": "refused", "reason": f"the agent holds {tier} here, more than the plan"})
                bad.append(row["target"])
            elif tier is None:
                terms.append({**row, "term": "unread", "reason": "the agent's seat could not be read"})
                bad.append(row["target"])
            else:
                terms.append({**row, "term": "pending_seat"})
        except Exception as exc:  # noqa: BLE001
            terms.append({**row, "term": "failed", "reason": f"{type(exc).__name__}"})
            bad.append(row["target"])
    landed = "the record was written" if not unchanged else "the record was already as commissioned"
    if bad:
        return _out("partial", f"{landed}, but the seat term failed on {[_clip(b) for b in bad]}: retry with the same "
                                f"digest (it writes nothing twice and sets the term)", **base, record=new,
                    plan=plan, ends_at=ends, anchor=anchor, terms=terms, unchanged=unchanged)
    reason = (f"agent {aname!r} on {mname!r} already reads that way — nothing was written to the directory"
              if unchanged else None)
    return _out("done", reason, **base, record=new, plan=plan, ends_at=ends, anchor=anchor, terms=terms,
                unchanged=unchanged)
