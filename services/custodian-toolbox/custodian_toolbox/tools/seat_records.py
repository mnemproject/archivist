"""What a seat WRITES, worked out before anything is written (docs/directory-and-team-roles-plan.md; the
directory-done-properly plan of 2026-11-29).

A custodian approves a joiner on the console. Until now the approval was blind: the card showed a name and a
short address, and the seat then wrote the operator's `/whoami.yobj` and (on a tenant with a directory) their
identity record without the custodian ever seeing either. This module is the one place that works out those
records, so the SAME function serves:

  * `seat_preview` — a READ-ONLY tool the console calls to show the custodian, on the approval card, the full
    whoami and the identity record that will be saved, and a `digest` of them;
  * `join_accept` — which works them out again at seat time and REFUSES to write when the digest the custodian
    approved (`params.preview_digest`) no longer matches what it would write (a declared name changed, the
    directory moved, the deployment's endpoints changed between the look and the click).

WHAT THE DIGEST COVERS: the joiner's address and tier, every whoami field the custodian can judge (encryption
key, custodian coordinates, request book, deployment endpoints, projects), where the ch1 seat lands, and the
directory record (model, directory book, handle, names, email, whether it is confirmed). It leaves out what the
seat itself decides and the custodian cannot judge in advance: timestamps, the principal book (a new seat's
channel is assigned on chain at seat time; a resumed seat adopts the one it already provisioned), and the
operator's relay token — a BEARER SECRET that is never shown, only said to be issued.

Pure except for the reads it makes (the directory book, the ch1 invite prefill). Nothing here writes or anchors.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

PREVIEW_VERSION = 2   # 2: the directory record carries the custodian's attach choice and the address label
NEW_BOOK = "assigned at seat"          # the principal book of a NEW seat: provisioned on chain when it runs
RELAY_TOKEN_SHOWN = "issued at seat (hidden: it is a bearer token)"

# The directory models a deployment may name. `identity` (YIP-0034) is the directory; `actant-1` is the
# legacy 1.x path kept for callers that still pass it explicitly; `none` is an archive that has deliberately
# no directory yet — the seat then records a follow-up instead of silently skipping.
MODELS = ("identity", "actant-1", "none")


class SeatRefused(ValueError):
    """The seat would not write what the custodian approved, or cannot run as configured."""


def seat_tier(params: dict) -> str:
    """The seat's tier, refused before anything is written when it is not one: the seat would land, and its record in the
    custodian's main book, the last step, would not."""
    from physical.app_role import SEAT_TIERS  # noqa: PLC0415
    tier = params.get("tier", "reader")
    if tier not in SEAT_TIERS:
        raise SeatRefused(f"a seat is one of {', '.join(SEAT_TIERS)}, not {tier!r}; nothing was written")
    return tier


class WaitingForAdmission(SeatRefused):
    """A refusal that is not an error: the invite adds one more machine of an existing person and nobody has admitted this
    address yet (docs/design/admit-this-address.md §5). It is still a `SeatRefused` (nothing seats, every caller that
    handles that keeps working); `info` is what a console needs to say who has to do what, in plain words."""

    def __init__(self, message: str, info: dict) -> None:
        super().__init__(message)
        self.info = info


class UnexplainedChannels(SeatRefused):
    """A refusal a person can answer: `joiner` writes to `channels`, which no record explains (`own_request_book`). The
    preview says what is in them (`unexplained_info`); a seat only refuses, and does not spend time on it."""

    def __init__(self, message: str, joiner: str, channels: list) -> None:
        super().__init__(message)
        self.joiner, self.channels = joiner, channels


def _confirmer_gone(conf: Any, invite: dict, joiner: str, person: Optional[dict], records: list, verify: Any) -> bool:
    """True when `conf` is a well-formed confirmation of THIS joiner on THIS invite whose confirmer is no longer an active,
    interactive address of the person, AND whose signature verifies for that confirmer (an admission that was never
    genuine stays a plain refusal, not a waiting card). Never true for another address or invite."""
    from content import directory_machine as dm  # noqa: PLC0415
    from content import machine_seat  # noqa: PLC0415
    from content.machine_confirm import check_confirmation, confirm_machine_message  # noqa: PLC0415
    try:
        c = check_confirmation(conf)
    except ValueError:
        return False
    if c["invite_id"] != invite.get("invite_id") or not dm.same_address(c["address"], joiner) \
            or dm.same_address(c["confirmer"], joiner) or not isinstance(person, dict):
        return False
    try:
        msg = confirm_machine_message(genesis=invite.get("genesis"), deployment=invite.get("deployment"),
                                      invite_id=c["invite_id"], machine_of=invite.get("machine_of"), address=c["address"])
        if verify is None or not verify(c["confirmer"], msg, c["signature"]):
            return False
    except Exception:  # noqa: BLE001 — cannot prove it was genuine: a plain refusal
        return False
    rows = [a for a in person.get("addresses") or () if isinstance(a, dict)]
    active = any(dm.same_address(a.get("address"), c["confirmer"]) and a.get("status") == "active" for a in rows)
    return not (active and machine_seat.is_interactive_address(list(records or ()), c["confirmer"]))


def waiting_info(invite: dict, joiner: str, person: Optional[dict], records: list, now: str) -> dict:
    """What the console's state card says for a machine invite nobody has admitted: the invite, the person (by handle), the
    address waiting (first 8, last 4, and in full), when the invite ends, and which of the person's interactive machines
    can admit it, by nickname (never the address of a machine that is not theirs; a machine with no nickname reads as its
    short address). `can_admit` is empty when the person has no interactive machine at all."""
    from content import directory_machine as dm  # noqa: PLC0415
    from content import machine_invite as mi  # noqa: PLC0415
    from content import machine_seat  # noqa: PLC0415
    from content.addresskindpackets import clean_nickname  # noqa: PLC0415

    def plain(value: Any) -> Optional[str]:     # a nickname the console shows must be a plain token, never a sentence
        nick = clean_nickname(value)
        return nick if isinstance(nick, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", nick) else None

    rows = [a for a in (person or {}).get("addresses") or () if isinstance(a, dict)]
    can = []
    for address in machine_seat.interactive_addresses(records, invite.get("machine_of")):
        if dm.same_address(address, joiner):
            continue
        row = next((r for r in rows if dm.same_address(r.get("address"), address)), {})
        can.append({"address_short": mi.short(address), "nickname": plain(row.get("device"))})
    return {"invite_id": invite.get("invite_id"), "machine_of": invite.get("machine_of"), "address": joiner,
            "address_short": mi.short(joiner), "invite_expires_at": invite.get("expires_at"), "can_admit": can,
            "no_interactive_machine": not can, "as_of": now}


def directory_model(dep: dict) -> tuple[Optional[dict], str]:
    """`(directory_coords | None, model)` for a deployment. A deployment that names a directory book and no model
    is on the identity model (the default since 2026-11-29); one that names neither is REFUSED — the seat no
    longer skips the directory without saying so. `directory_model: "none"` is the explicit opt-out."""
    directory = dep.get("directory_databook")
    has = isinstance(directory, dict) and bool(directory.get("uuid")) and \
        directory.get("channel") not in (None, "", 0, "0")
    model = (dep.get("directory_model") or "").strip()
    if model and model not in MODELS:
        raise SeatRefused(f"directory_model must be one of {MODELS}, got {model!r}")
    if model == "none":
        return None, "none"
    if not has:
        if model:
            raise SeatRefused(f"directory_model is {model!r} but the deployment names no directory book "
                              "(directory_databook {uuid, channel})")
        raise SeatRefused("this archive has no directory: create one (the toolbox's `directory_create`, or the "
                          "console's Identity page) and pass directory_databook, or pass "
                          "directory_model: \"none\" to seat without one; nothing was written")
    try:
        int(directory["channel"])
    except (TypeError, ValueError):
        raise SeatRefused(f"directory_databook.channel must be a real channel, got {directory['channel']!r}") from None
    return {"uuid": str(directory["uuid"]), "channel": int(directory["channel"])}, (model or "identity")


def declared_identity(principal: dict, prefill: Optional[dict]) -> dict:
    """The names and email the directory will record: the custodian's prefill from the invite link when there is
    one, else what the joiner declared at the door. The email is always UNCONFIRMED at seat time."""
    from content import directory_identity as di  # noqa: PLC0415

    prof = principal.get("profile") or {}
    if prefill:
        names = {k: prefill.get(k) for k in ("first_name", "last_name") if prefill.get(k)}
        declared = prefill.get("email")
        source = "prefilled by the custodian"
    else:
        full = principal.get("display_name") or prof.get("full_name") or None
        names = {"full_name": full} if full else {}
        declared = prof.get("email")
        source = "declared by the joiner"
    email = di.usable_email(declared)
    out = {"names": names, "email": email, "email_confirmed": False, "source": source}
    if declared and not email:
        out["email_note"] = "declared email was not a single address; it will be left off"
    return out


#: The longest label an address may carry (what it is for: `laptop`, `releaser`).
MAX_LABEL = 64


def candidates(people: Any, leaf_paths: Any, decl: dict) -> tuple:
    """The people already in the directory this joiner may BE: their name AND email both match what the joiner
    declared (or what the custodian prefilled). Names compare with spaces collapsed and case folded; emails
    normalised. A person who is not active, or whose actant is retired, is never a candidate. Returns
    `(candidates, unchecked)`: each candidate is `{handle, name, email, email_confirmed, addresses, reason}`
    (the confirmed-email match first), and `unchecked` counts people whose record could not be read — one
    unreadable person never blocks a seat, it is only said."""
    from content import directory_identity as di  # noqa: PLC0415
    from content.addresses import normalize_email  # noqa: PLC0415

    name = di.person_name(decl.get("names") or {})
    email = decl.get("email")
    if not (name and email):
        return [], 0
    try:
        want = normalize_email(email)
    except Exception:  # noqa: BLE001
        return [], 0
    out, unchecked = [], 0
    for handle in di.handles_in(leaf_paths):
        try:
            doc, actant = people.identity(handle), people.actant(handle)
        except Exception:  # noqa: BLE001 — a missing or slow blob is one person unchecked, never every seat refused
            unchecked += 1
            continue
        if not doc or not actant or actant.get("status") == "retired" or doc.get("status", "active") != "active":
            continue
        try:
            same_email = bool(doc.get("email")) and normalize_email(doc["email"]) == want
        except Exception:  # noqa: BLE001
            same_email = False
        if not (same_email and di.same_name(di.person_name(doc), name)):
            continue
        out.append({"handle": handle, "name": di.person_name(doc), "email": doc.get("email"),
                    "email_confirmed": bool(doc.get("email_confirmed")),
                    "addresses": sum(1 for a in doc.get("addresses") or [] if a.get("status") in ("active", "pending")),
                    "reason": "confirmed email and name match" if doc.get("email_confirmed")
                    else "email and name match (email not confirmed)"})
    out.sort(key=lambda c: (not c["email_confirmed"], c["handle"]))
    return out, unchecked


def seat_label(params: dict, principal: dict) -> Optional[str]:
    """The nickname for the joiner's address (the address row's `device`): the custodian's (`directory_label`, ""
    for none), else the one the joiner's room sent (`profile.device`, e.g. the Reading Room identity's name), else
    None. The nickname rules are `content.nickname` (docs/actants-and-invites-design.md §3): a custodian's label
    that breaks one is refused, naming the rule; the joiner's is only their word, so one that breaks a rule is
    dropped (the seat still lands) — a joiner can never make their own seat fail with it. Both come back
    NFKC-normalised."""
    from content.nickname import NicknameError, check_nickname  # noqa: PLC0415

    given = params.get("directory_label")
    if given is not None:
        if not isinstance(given, str):
            raise SeatRefused("the address label must be text; nothing was written")
        if not given.strip():
            return None
        try:
            return check_nickname(given)
        except NicknameError as exc:
            raise SeatRefused(f"the address label is not a nickname: {exc}; nothing was written") from None
    sent = (principal.get("profile") or {}).get("device")
    if not isinstance(sent, str):
        return None
    try:
        return check_nickname(sent)
    except NicknameError:
        return None


def label_among(label: Optional[str], doc: Optional[dict], *, address: Optional[str] = None,
                from_custodian: bool) -> Optional[str]:
    """`label` when it is unique among the person's OTHER machines (the `device` of every other row of their
    identity, `address` itself excepted; case- and confusable-folded). A repeat is refused for the custodian's
    label (SeatRefused) and dropped for the joiner's (None: the seat still lands, unlabelled)."""
    from content.nickname import NicknameError, check_unique_among  # noqa: PLC0415

    if not label or not doc:
        return label
    others = [a.get("device") for a in doc.get("addresses") or [] if a.get("address") != address]
    try:
        return check_unique_among(label, others)
    except NicknameError as exc:
        if from_custodian:
            raise SeatRefused(f"the address label is not a nickname: {exc}; nothing was written") from None
        return None


def refresh_copies(raw: Any, people: Any, handle: str, *, signer: Any, now: str) -> dict:
    """File the person's CURRENT identity at `/identity.json` in the principal book of EVERY active or pending
    address that names one — so each of their keys reads the same person. Returns `{address: result}`, where a
    failure is `"deferred (<Type>); run refile_identity"` (a lagging copy is a follow-up, not a failure)."""
    doc = people.identity(handle)
    out: dict = {}
    for row in (doc or {}).get("addresses") or []:
        pb = row.get("principal_book")
        if not pb or row.get("status") not in ("active", "pending"):
            continue
        try:
            out[row["address"]] = file_identity_copy(raw.open_book, principal_book=str(pb["uuid"]),
                                                     principal_channel=int(pb["channel"]),
                                                     principal_key=raw.key_for(str(pb["uuid"])), doc=doc,
                                                     signer=signer, now=now)
        except Exception as exc:  # noqa: BLE001
            from .onboarding import copy_deferred  # noqa: PLC0415
            out[row["address"]] = copy_deferred(exc)
    return out


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest_of(view: dict) -> str:
    """sha256 over the canonical JSON of the stable view — what the custodian approves."""
    return "sha256:" + hashlib.sha256(_canonical(view)).hexdigest()


#: What a preview shows for a request book the seat makes for this joiner alone.
OWN_REQUEST_BOOK = "their own, made at the seat"


def _stable_whoami(whoami: dict) -> dict:
    w = json.loads(json.dumps(whoami))
    w.pop("updated_at", None)
    (w.get("deployment") or {}).pop("relay_token", None)
    # THE PRINCIPAL BOOK IS THE SEAT'S TO DECIDE — a new one, or the one a resumed seat already provisioned —
    # so it is never part of what the custodian approves: a seat that failed after provisioning re-runs with the
    # real coordinates, and must still match the preview approved before it ran.
    w["principal_book"] = {"uuid": NEW_BOOK, "channel": NEW_BOOK}
    return w


def seat_machine(params: dict, invite: Optional[dict], *, identity: bool = True) -> Optional[dict]:
    """The `machine` record a seat writes (`machine` 1.3.0, design §3 and §7.7), as `{kind, headless_actant}`: EVERY
    seat under the identity model writes one for the address it newly binds (so O18′ fails closed: an address with no
    record is never a new joiner's), and a seat under another model writes none (None).

    `kind` is the invite's `machine_kind` (`unclassified` when it names none: an Add-person, recovery or plain invite,
    and every plain join) unless the custodian TICKS the card: `params.machine_kind: "workstation"` ("an interactive
    workstation with a person at it") is the ONLY way a seat writes `workstation`, and only over `unclassified`.
    (On a machine already seated, the custodian's `directory_mark_workstation` is the same tick made later.)
    `params.headless_actant: true` is the custodian seating a headless machine as a namespace actant by hand (Q10),
    only for a `cloud_vm` / `cloud_run` machine. Both are in the digest. Raises `SeatRefused` on anything else."""
    from content.directory_machine import HEADLESS_KINDS, UNCLASSIFIED_KIND  # noqa: PLC0415

    inv = invite or {}
    tick, by_hand = params.get("machine_kind") or None, params.get("headless_actant")
    if not identity:
        if tick or by_hand:
            raise SeatRefused("the machine's kind is set only on a seat under the identity directory, which files the "
                              "machine record; nothing was written")
        return None
    base = inv.get("machine_kind") or UNCLASSIFIED_KIND
    if tick not in (None, base, "workstation"):
        raise SeatRefused(f"machine_kind is \"workstation\" (the custodian's tick) or the invite's own {base!r}, "
                          f"got {tick!r}; nothing was written")
    if tick == "workstation" and base != UNCLASSIFIED_KIND:
        raise SeatRefused(f"this invite is for a headless machine ({base}); it cannot be ticked as a workstation: "
                          "revoke it and invite an interactive machine instead; nothing was written")
    kind = tick or base
    if by_hand is not None and type(by_hand) is not bool:
        raise SeatRefused("headless_actant is true or false; nothing was written")
    if by_hand and kind not in HEADLESS_KINDS:
        raise SeatRefused(f"headless_actant seats a headless machine (cloud_vm, cloud_run) by hand; this one is "
                          f"{kind}; nothing was written")
    return {"kind": kind, "headless_actant": bool(by_hand)}


def listener_only_refusal(params: dict, invite: Optional[dict]) -> Optional[str]:
    """None unless `params.listener_only` asks for a seat this mode cannot make, else why not. `listener_only` is the
    narrow rule's seat (docs/actants-and-invites-design.md §7.3 option 2, §10 row G: the autoapprover's
    `seat_machine_listener`): a SELF-INVITED (`request_uuid`), `unclassified` machine of a person (`machine_of`),
    seated with every namespace grant at LISTENER, whatever seat the invite names, and nothing else. So: the tier is
    `reader`, the custodian's tick (`machine_kind`) and `headless_actant` are absent (the rule never ticks; only a
    human does, Q7, Q10), and the invite grants namespaces only. Absent or false: None (every other seat as before).
    Not a bool: refused."""
    lo = params.get("listener_only", False)
    if type(lo) is not bool:
        return "listener_only is true or false; nothing was written"
    if not lo:
        return None
    inv = invite or {}
    if params.get("tier", "reader") != "reader":
        return "a listener-only seat is at tier reader; nothing was written"
    if params.get("machine_kind") is not None or params.get("headless_actant") is not None:
        return ("a listener-only seat never ticks the machine or seats a headless actant: those are the custodian's "
                "by hand; nothing was written")
    if not inv.get("machine_of") or not inv.get("request_uuid"):
        return "a listener-only seat is only for a self-invited machine of a person (a requested machine invite); " \
               "nothing was written"
    if (inv.get("machine_kind") or "unclassified") != "unclassified":
        return (f"this invite is for a headless machine ({inv.get('machine_kind')}): a listener-only seat is only for "
                f"an unclassified machine; the custodian seats it by hand; nothing was written")
    grants = inv.get("grants") or {}
    if grants.get("projects") or grants.get("books") or not grants.get("namespaces"):
        return "a listener-only seat grants namespaces only, at least one; nothing was written"
    return None


def auto_seat_refusal(params: dict, invite: Optional[dict]) -> Optional[str]:
    """None unless `params.auto_seat` asks for a seat this mode cannot make, else why not. `auto_seat` is the seat the
    automatic lane makes for an address the custodian already approved by hand (`address_lane.seat_invited_address`): the
    invite must say so itself (`auto_seat`, invite 1.6.0), and the machine's kind must be the one the custodian ticked then.
    Absent or false: None. Not a bool: refused."""
    auto = params.get("auto_seat", False)
    if type(auto) is not bool:
        return "auto_seat is true or false; nothing was written"
    if not auto:
        return None
    inv = invite or {}
    if not inv.get("for_address") or not isinstance(inv.get("auto_seat"), dict):
        return "the custodian did not say this address may be let in without asking them again; nothing was written"
    if params.get("tier", "reader") != "reader" or params.get("listener_only") or params.get("headless_actant") is not None:
        return "an automatic seat is at tier reader, and never a headless actant's; nothing was written"
    if params.get("machine_kind") != inv["auto_seat"].get("machine_kind"):
        return "the machine is not the kind the custodian approved; nothing was written"
    return None


def seat_machine_name(address: str) -> str:
    """The name of the `machine` record a seat files for `address`: fixed by the address, so a re-run names the same
    machine (`m-` and 10 hex of the address key's sha256; the person renames it, the uuid stays)."""
    import hashlib  # noqa: PLC0415

    from content.directory_machine import address_key  # noqa: PLC0415
    return "m-" + hashlib.sha256(address_key(address).encode()).hexdigest()[:10]


def plan_seat(*, params: dict, principal: dict, stack: Any, rb_book: str, rb_channel: int,
              relay_token_issued: bool, now: str, prefill: Optional[dict] = None,
              prefill_note: Optional[str] = None, invite: Optional[dict] = None,
              invite_note: Optional[str] = None, verify: Any = None, own_request_book: bool = False,
              channel_answers: Optional[list] = None) -> dict:
    """Everything the seat will write for this joiner, without writing it.

    Returns `{version, joiner, tier, whoami, directory, writes, notes, digest}`. `whoami` is the record exactly
    as `/whoami.yobj` will hold it, except a NEW seat's principal book (assigned at seat) and the relay token
    (never shown). `directory` is `{model, book, handle, existing, names, email, email_confirmed, source,
    principal_copy}` — or `{model: "none"}`. Raises `SeatRefused` when the deployment cannot seat.

    A `machine_of` invite (1.2.0, design §7.3) is REFUSED here, before anything is written, unless
    `params.machine_confirmation` is a valid confirmation of the joiner's address (`content.machine_confirm`,
    checked with `verify`, the sr25519 verifier); the confirmation and the machine's kind (`seat_machine`) are in
    the digest, so a card ticked differently is a different digest."""
    from content.joinpackets import build_whoami  # noqa: PLC0415
    from ..own_request_book import refuse_rotated  # noqa: PLC0415 — it imports this module

    dep = params["deployment"]
    joiner = principal.get("address") or params["packet"]["address"]
    enc_key = params["packet"]["enc_key"]
    tier = seat_tier(params)
    refuse_rotated(stack, dep, joiner, params["custodian"])       # whatever the deployment names: ch1 is found without it too
    existing = params.get("existing") or None
    pb_uuid = str(existing["book_uuid"]) if existing else NEW_BOOK
    pb_ch = int(existing["channel_id"]) if existing else 0

    whoami = build_whoami(
        joiner, principal_book_uuid=pb_uuid, principal_channel=pb_ch, enc_public_hex=enc_key,
        custodian_address=params["custodian"], custodian_index_url=dep["index_url"],
        custodian_principal_book=dep["custodian_principal_book"], custodian_request_book=rb_book,
        custodian_request_channel=int(rb_channel), deployment_name=dep["deployment_name"],
        genesis=dep["genesis"], rpc=dep["rpc"], media=dep["media"], content_index=dep["index_url"],
        relay_url=dep.get("relay_url", ""), relay_token="", updated_at=now)
    if not existing:
        whoami["principal_book"] = {"uuid": NEW_BOOK, "channel": NEW_BOOK}
    if own_request_book:            # made at the seat, like the principal book: said, and in the digest, without coordinates
        whoami["custodian"].update(request_book=OWN_REQUEST_BOOK, request_channel=OWN_REQUEST_BOOK)
    if relay_token_issued:
        whoami["deployment"]["relay_token"] = RELAY_TOKEN_SHOWN

    notes: list[str] = []
    directory, model = directory_model(dep)
    writes = [{"book": "principal book" + ("" if existing else " (new)"), "path": "/principals/<uuid>.yobj",
               "what": "the joiner's verified principal"},
              {"book": "principal book" + ("" if existing else " (new)"), "path": "/whoami.yobj",
               "what": "the operator's whoami (sealed)"}]
    if dep.get("custodian_principal_book") and dep.get("custodian_principal_channel"):
        writes.append({"book": "custodian principal book (ch1)", "path": "/members/active/<seat>.yobj",
                       "what": f"operator seat ({tier})"})

    from physical.request_books import request_book_reader  # noqa: PLC0415
    reader, reader_problem = request_book_reader()
    if own_request_book:
        claimed = next((a["channel"] for a in channel_answers or () if a["said"] == "their request book"), None)
        if reader_problem:
            raise SeatRefused(f"{reader_problem}; nothing was written")
        also = f", and this archive's console ({reader}) may read it" if reader else ""
        who = f"they, the custodian and this archive's console ({reader})" if reader else "they and the custodian"
        writes.append({"book": "their own request book", "path": "/", "what": f"made for this joiner; only {who} read it"
                       if claimed is None else f"channel {claimed}, put back on record as theirs{also}. "
                       "Nothing takes it off again: look at what it holds"})
    for a in channel_answers or ():
        if a["said"] == "their principal book":
            notes.append(f"channel {a['channel']} is taken as their principal book, and what the archive keeps for them goes "
                         "there: look at what it holds")
            if a["holds"] is None:
                notes.append(f"something was filed on channel {a['channel']} and never saved, so what it holds cannot be shown")
            elif a["may_be_their_request_book"]:
                notes.append(f"nothing of theirs is in channel {a['channel']} yet, so it may as well be their request book: "
                             "taking the one for the other swaps the two")
            continue
        if a["said"] == "their request book" and a["holds"] is None:
            notes.append(f"something was filed on channel {a['channel']} and never saved, so what it holds cannot be shown")
        if a.get("may_be_their_principal_book"):
            notes.append(f"channel {a['channel']} is said to be none of theirs, but it says it is their principal book: "
                         "if it is, a second one is made and this one is left behind")
        if a["may_be_their_request_book"] is None:
            notes.append(f"channel {a['channel']} is said to be none of theirs, and it could not be looked into: if it is their "
                         "request book, a second one is made")
        if a["said"] == "none of theirs" and a["may_be_their_request_book"]:
            notes.append(f"channel {a['channel']} is said to be none of theirs, but only they and the custodian{', and the console that reads it,' if reader else ''} are on it: "
                         "if it is their request book, a second one is made and what they sent is split between the two")

    # AN INVITE FOR ONE ADDRESS: a joiner it may not seat now is refused here, before anything is written, and is never
    # seated as a plain join instead (another address, used, expired, revoked, its asker gone, a namespace changed).
    from .address_invites import address_seat_refusal  # noqa: PLC0415 — it imports this package's siblings
    from .invites import ADDRESS_BOUND, UNREADABLE  # noqa: PLC0415
    if invite is None and (invite_note or "").startswith(UNREADABLE):
        raise SeatRefused(f"{invite_note}: it may be for another address, so nobody is seated through it until it can be "
                          "read; try again; nothing was written")
    if invite is None and (invite_note or "").startswith(ADDRESS_BOUND):
        raise SeatRefused(f"{invite_note}; nothing was written")
    if (invite or {}).get("for_address"):
        from ..context import ToolContext  # noqa: PLC0415
        why = address_seat_refusal(
            ToolContext(stack=stack), stack, dep, invite, joiner, now=now, request_book=rb_book, request_channel=rb_channel,
            inventory_book_uuid=params.get("inventory_book_uuid") or dep.get("custodian_principal_book"),
            inventory_channel=params.get("inventory_channel") or dep.get("custodian_principal_channel"))
        if why:
            raise SeatRefused(f"{ADDRESS_BOUND}: {why}; nothing was written")
    lo_why = listener_only_refusal(params, invite) or auto_seat_refusal(params, invite)
    if lo_why:
        raise SeatRefused(lo_why)
    listener_only = params.get("listener_only") is True
    machine = seat_machine(params, invite, identity=model == "identity")
    if model != "identity" and ((invite or {}).get("attach_handle") or (invite or {}).get("machine_of")):
        raise SeatRefused("this invite binds the joiner to a person in the identity directory, and this archive is "
                          f"on the {model!r} directory model; revoke the invite or re-file it without attach_handle; "
                          "nothing was written")
    if model == "none":
        dir_view: dict = {"model": "none"}
        notes.append("this archive has no directory: the joiner is seated without a directory record "
                     "(a follow-up is recorded)")
    elif model == "actant-1":
        decl = declared_identity(principal, None)
        dir_view = {"model": "actant-1", "book": directory, "names": decl["names"], "email": decl["email"],
                    "email_confirmed": False, "source": decl["source"], "principal_copy": "/actant.yobj"}
        writes.append({"book": "directory", "path": "/actants/<shard>/<address>.yobj",
                       "what": "the joiner's actant (legacy 1.x)"})
        writes.append({"book": "principal book", "path": "/actant.yobj", "what": "the joiner's copy"})
        notes.append("legacy actant 1.x directory: migrate this archive to the identity model")
    else:
        from .onboarding import _open_loaded  # noqa: PLC0415 — avoid an import cycle at module load

        # DEFAULTED vs NAMED: a deployment that names a directory but no model is put on the identity model only
        # when that book is not still a 1.x directory — turning the identity model on over 1.x actants is the
        # A6 migration's separate, checked act (`migrate_directory`, then `directory_model: "identity"`).
        defaulted = not (dep.get("directory_model") or "").strip()
        try:
            from content import directory_identity as di  # noqa: PLC0415 — an older `content` is unreadable
            from content import directory_migration as dm  # noqa: PLC0415

            decl = declared_identity(principal, prefill)
            raw = getattr(stack, "raw", None)
            raw = raw() if callable(raw) else (raw or stack)
            if getattr(raw, "open_book", None) is None:
                raise RuntimeError("this stack cannot open books")
            db = _open_loaded(raw, directory["uuid"], directory["channel"])
            if defaulted and dm.legacy_paths(db.leaf_map()):
                raise SeatRefused("this archive's directory still holds actant 1.x records: run migrate_directory "
                                  "(with ch1; dry run, then apply with its plan_digest) and then name "
                                  "directory_model \"identity\" (or name \"actant-1\" to keep the "
                                  "legacy path); nothing was written")
            people = di.IdentityDirectory(di.databook_transport(db, signer=None), key=db.key,
                                          genesis=dep["genesis"], deployment=dep["deployment_name"])
            known = people.resolve(joiner)
            if known is None and db.has_path(di.address_path(joiner)):
                raise SeatRefused("the directory's record of this address cannot be read, so nothing says it is not a "
                                  "revoked one; the custodian looks at it first; nothing was written")
            handle = known["handle"] if known else people.planned_handle(joiner)
            cands, unchecked = candidates(people, db.leaf_map(), decl) if known is None else ([], 0)
            unreadable = None
        except SeatRefused:
            raise
        except Exception as exc:  # noqa: BLE001 — the seat writes what it can and records the rest as a follow-up
            if defaulted:
                raise SeatRefused(f"the directory could not be read ({type(exc).__name__}) to check it is on the "
                                  "identity model; try again, or name directory_model; nothing was written") from None
            known, handle, unreadable, cands, unchecked = None, None, type(exc).__name__, [], 0
            decl = {"names": {}, "email": None, "source": "unknown (directory unreadable)"}
        if known is not None and known["status"] not in ("pending", "active"):
            raise SeatRefused(f"this address is {known['status']} in the directory; nothing was written")
        # THE CUSTODIAN'S CHOICE (one actant, many addresses): add this new address to a person already here
        # whose name AND email match what the joiner declared, or start a new person. Only a listed candidate
        # can be chosen. The digest covers it through `handle` (attach H → H; "new" → a free handle no candidate
        # has) — never through `attach` itself, so a RESUMED seat whose directory step already landed (the
        # address now resolves to that same handle) still matches the preview approved before it ran.
        # AN INVITE THAT NAMES THE PERSON (`attach_handle`: someone `directory_add_person` made before they had an
        # address): the custodian decided who this is when they invited them, so the joiner is bound to that
        # person, not matched by name and email. The handle is in the digest through the invite view.
        # ONE MORE MACHINE (`machine_of`, 1.2.0): the joiner is bound to that person too, and only with a valid
        # confirmation of THIS address from another interactive machine of theirs (checked below).
        inv_attach = (invite or {}).get("attach_handle")
        inv_mof = (invite or {}).get("machine_of")
        bound = inv_attach or inv_mof
        attach = str(params.get("directory_attach") or bound or "new").strip()
        label = seat_label(params, principal)
        if bound and attach != bound:
            raise SeatRefused(f"this invite binds the joiner to {bound}, not {attach}; revoke the invite (or "
                              "re-file it) to choose otherwise; nothing was written")
        if attach != "new":
            if known is not None:
                if known["handle"] != attach:
                    raise SeatRefused(f"this address already belongs to {known['handle']}; it cannot be added to "
                                      "anyone else; nothing was written")
            elif inv_attach:
                from content import invites as iv  # noqa: PLC0415

                if unreadable:
                    raise SeatRefused(f"the directory could not be read ({unreadable}) to check the person this "
                                      "invite binds; try again; nothing was written")
                person = people.identity(attach)
                why = iv.attach_refusal(person, attach, joiner=joiner)
                if why:
                    raise SeatRefused(f"{why}: the invite cannot bind this joiner to them; revoke it or re-file it "
                                      "without attach_handle; nothing was written")
                # WHO ARRIVED must be the person the invite names: the joiner's OWN declared name (never the
                # invite's prefill) against the person's. A mismatch is refused, not only noted on the card.
                said = declared_identity(principal, None)["names"].get("full_name")
                if not di.same_name(said, di.person_name(person)):
                    # short on purpose: the console's secret filter reads twelve plain words in a row as recovery words, and
                    # it hid the half of this sentence that says what to do (2026-12-28)
                    what = ("did not declare the name of" if said else "sent no name, and did not declare the name of")
                    raise SeatRefused(f"the joiner {what} {attach}, who this invite is for. If it is them, ask them to send "
                                      "the join request again with the name you wrote; if it is not, decline it. "
                                      "Nothing was written")
            elif inv_mof:
                pass                              # the person and the confirmation are checked just below
            elif attach not in {c["handle"] for c in cands}:
                raise SeatRefused(f"{attach} is not a match for this joiner (same name and email); choose a "
                                  "listed person or a new one; nothing was written")
            handle = attach
        conf_view = None
        if inv_mof:
            from content import directory_machine as dmach  # noqa: PLC0415
            from content.machine_confirm import confirmation_refusal, confirmation_view  # noqa: PLC0415

            if unreadable:
                raise SeatRefused(f"the directory could not be read ({unreadable}) to check the machine "
                                  "confirmation; try again; nothing was written")
            # a REQUESTED machine invite (`request_uuid`, invite 1.3.0) waits out its cool-off and needs the
            # creator still DIRECTLY an actant of every namespace it grants, read from the chain now
            from .machine_invites import seat_hold_refusal  # noqa: PLC0415
            held = seat_hold_refusal(stack, invite, now)
            if held:
                raise SeatRefused(f"this invite adds a machine to {inv_mof}, and {held}")
            # the confirmation the joiner's params carry, else the one confirm_machine stored on the invite
            conf = params.get("machine_confirmation") or (invite or {}).get("confirmation")
            try:
                person = people.identity(inv_mof)
                records = dmach.directory_records(
                    db, addresses=[joiner] + ([conf["confirmer"]] if isinstance(conf, dict)
                                              and isinstance(conf.get("confirmer"), str) else []))
            except Exception as exc:  # noqa: BLE001 — cannot check → refuse (fail closed)
                raise SeatRefused(f"the directory could not be read ({type(exc).__name__}) to check the machine "
                                  "confirmation; try again; nothing was written") from None
            # a cancel of a REQUESTED invite still open in the request book stops the seat, fulfilled or not
            from .machine_invites import pending_cancel_refusal  # noqa: PLC0415
            cancelled = pending_cancel_refusal(
                stack, invite, request_book=rb_book, request_channel=rb_channel,
                ch1_channel=dep.get("custodian_principal_channel"),
                person_addresses=[a["address"] for a in (person or {}).get("addresses") or ()
                                  if isinstance(a, dict) and a.get("status") == "active"])
            if cancelled:
                raise SeatRefused(f"this invite adds a machine to {inv_mof}, and {cancelled}")
            why = confirmation_refusal(conf, invite=invite, joiner=joiner, identity=person, records=records,
                                       verify=verify)
            if why:
                if conf is None or _confirmer_gone(conf, invite, joiner, person, records, verify):
                    # not an error: nobody has admitted this address YET, or the one who did is no longer an active
                    # interactive machine of the person (retired, unticked): the admission is void, the address waits
                    # for another machine of theirs (design 6.5). A bad signature or a wrong address stays a refusal.
                    raise WaitingForAdmission(f"this invite adds a machine to {inv_mof}, and {why}",
                                              waiting_info(invite, joiner, person, records, now))
                raise SeatRefused(f"this invite adds a machine to {inv_mof}, and {why}")
            conf_view = confirmation_view(conf)
        if label and (attach != "new" or known is not None) and handle and not unreadable:
            # ONE NICKNAME PER MACHINE OF A PERSON: unique among the person's other addresses (confusable-folded).
            try:
                existing = people.identity(handle)
            except Exception:  # noqa: BLE001 — unreadable: the add step re-reads and the record is still written
                existing = None
            label = label_among(label, existing, address=joiner,
                                from_custodian=params.get("directory_label") is not None)
        dir_view = {"model": "identity", "book": directory, "handle": handle, "existing": known is not None,
                    "attach": attach, "attach_via": "invite" if bound else "join", "label": label,
                    "candidates": cands,
                    "names": decl["names"], "email": decl["email"], "email_confirmed": False,
                    "source": decl["source"], "principal_copy": "/identity.json"}
        if inv_mof:                       # absent → the digest of every other seat is unchanged
            dir_view["machine_of"] = inv_mof
            dir_view["confirmation"] = conf_view
        if machine is not None:
            dir_view["machine"] = machine
        if machine is not None and known is None:          # a re-seat of a known address files no new record
            writes.append({"book": "directory", "path": "the machine record (its old path and its /people/ path)",
                           "what": f"the joiner's machine, kind {machine['kind']}"})
            if machine["kind"] != "workstation":
                notes.append(f"this machine is written {machine['kind']}: it is not an interactive workstation, so "
                             "it is refused as a namespace actant"
                             + (" unless you seat it by hand (headless_actant, ticked)" if machine["headless_actant"]
                                else "") + "; tick the card to say a person sits at it")
        if unreadable:
            dir_view["unreadable"] = unreadable
            notes.append(f"the directory could not be read ({unreadable}): the handle is not known yet, and the "
                         "seat will record a follow-up if it cannot write the record either")
        if decl.get("email_note"):
            notes.append(decl["email_note"])
        if unchecked:
            notes.append(f"{unchecked} person(s) in the directory could not be read to check whether this joiner "
                         "is one of them")
        if prefill_note:
            notes.append(prefill_note)
        if known is not None:
            notes.append(f"this address already belongs to {handle} in the directory; nothing new is created "
                         "there, and their copy is refreshed")
        elif attach != "new":
            notes.append(f"this address is added to {handle}, who is already in the directory"
                         f"{' (the person the invite names)' if bound else ''}; their names and "
                         "email are kept, and every copy of their identity is refreshed")
            writes += [{"book": "directory", "path": di.address_path(joiner), "what": f"address → {handle}"},
                       {"book": "directory", "path": "(sealed blob)",
                        "what": "their identity document, with this address added"}]
        elif handle:
            if cands:
                notes.append(f"{len(cands)} person(s) already here match this joiner's name and email: choose "
                             "whether this address is theirs before approving")
            writes += [{"book": "directory", "path": di.actant_path(handle), "what": "the person's actant pointer"},
                       {"book": "directory", "path": di.address_path(joiner), "what": "address → person"},
                       {"book": "directory", "path": "(sealed blob)", "what": "the identity document"}]
        writes.append({"book": "principal book", "path": "/identity.json",
                       "what": "the person's own copy of their identity (sealed)"})

    # A PRE-APPROVED INVITE (docs/preapproved-invites-plan.md): what this one approval will also grant. It is in
    # the digest, so an invite edited or revoked after the custodian looked makes the seat refuse, not surprise.
    invite_view = None
    if invite is not None:
        from content import invites as iv  # noqa: PLC0415

        invite_view = {"invite_id": invite["invite_id"], "grants": iv.grants_summary(invite),
                       "expires_at": invite.get("expires_at")}
        if invite.get("attach_handle"):           # absent → the digest of an invite without one is unchanged
            invite_view["attach_handle"] = invite["attach_handle"]
        if invite.get("machine_of"):
            invite_view["machine_of"] = invite["machine_of"]
            invite_view["machine_kind"] = invite.get("machine_kind") or "unclassified"
        if invite.get("for_address"):
            invite_view["for_address"] = invite["for_address"]
        if params.get("auto_seat") is True:       # likewise absent for every seat made by hand
            invite_view["auto_seat"] = True
        if listener_only:                 # absent → the digest of every other invite seat is unchanged
            invite_view["listener_only"] = True
        n = len(invite_view["grants"])
        # WHO ACTUALLY ARRIVED. The record takes the invite's names; the card must still show what the person
        # at the door declared, so the one click can check that they are the person invited.
        own = declared_identity(principal, None)
        arrived = {"names": own["names"], "email": own["email"]}
        invite_view_card = {**invite_view, "arrived_as": arrived}
        inv_name = " ".join(x for x in (invite.get("first_name"), invite.get("last_name")) if x).casefold()
        said = (own["names"].get("full_name") or "").casefold()
        inv_mail = (invite.get("email") or "").strip().casefold()
        if (said and inv_name and not (inv_name in said or said in inv_name)) or \
                (own["email"] and inv_mail and own["email"].casefold() != inv_mail):
            notes.append("the person who arrived declared a different name or email from the invite's: check it "
                         "is the person you invited before approving (the invite's grants go with this approval)")
        notes.append(f"this joiner came through a pre-approved invite: approving also grants {n} "
                     f"project/book/namespace access{'es' if n != 1 else ''} listed under invite, and seals each book's key "
                     "into their keyring")
        actant_ns = [n["path"] for n in (invite.get("grants") or {}).get("namespaces") or ()
                     if n.get("seat") == "actant"]
        if listener_only:
            notes.append("the narrow listener rule seats this machine as a LISTENER on every namespace the invite "
                         "names, whatever seat it asked for: an actant seat stays the custodian's, by hand")
        elif actant_ns:
            notes.append("an ACTANT seat on a namespace governs every channel below it, sealed ones included: "
                         f"approving makes this joiner a governor of everything under {', '.join(actant_ns)}")
        writes.append({"book": "directory", "path": iv.invite_path(invite["invite_id"]),
                       "what": "the invite, marked used, with what each grant came to"})
    elif invite_note:
        notes.append(invite_note)
    stable = {"version": PREVIEW_VERSION, "joiner": joiner, "tier": tier, "whoami": _stable_whoami(whoami),
              "ch1": [dep.get("custodian_principal_book"), dep.get("custodian_principal_channel")],
              "directory": {k: v for k, v in dir_view.items()
                            if k not in ("existing", "source", "principal_copy", "candidates", "attach", "attach_via")}}
    if invite_view is not None:                       # absent → the digest of a plain seat is unchanged
        stable["invite"] = invite_view
    if own_request_book and reader:                   # likewise: who else reads the book is part of what was approved
        stable["request_book_reader"] = reader
    said = {"channel_answers": channel_answers} if channel_answers else {}      # absent → every other digest is unchanged
    stable.update(said)
    return {**said, "version": PREVIEW_VERSION, "joiner": joiner, "tier": tier, "whoami": whoami, "directory": dir_view,
            "invite": invite_view_card if invite_view is not None else None, "writes": writes, "notes": notes,
            "digest": digest_of(stable)}


def file_identity_copy(open_book: Any, *, principal_book: str, principal_channel: int, principal_key: Any,
                       doc: dict, signer: Any, now: str) -> str:
    """File `doc` SEALED at `/identity.json` in the person's principal book and anchor, unless it already holds
    exactly that document. Returns the path or "unchanged". Raises on failure (the CALLER decides whether that
    is a follow-up)."""
    from content import directory_identity as di  # noqa: PLC0415
    from .onboarding import _loaded, _pinned_anchor, _settled  # noqa: PLC0415

    pb, root = _settled(lambda: _loaded(open_book(str(principal_book), int(principal_channel), key=principal_key)))
    have = pb.retrieve(di.PRINCIPAL_IDENTITY_PATH) if pb.has_path(di.PRINCIPAL_IDENTITY_PATH) else None
    if have is not None and json.loads(have) == doc:
        return "unchanged"
    pb.file_leaf(di.PRINCIPAL_IDENTITY_PATH, di.identity_bytes(doc), signer=signer, ytype=di.IDENTITY_YTYPE)
    _pinned_anchor(pb, root, signer=signer, now=now)
    return di.PRINCIPAL_IDENTITY_PATH


def followups(audit: list) -> list:
    """The steps a custodian still has to see to: every audit entry that deferred, or a directory copy that did
    not land. Each is `{step, reason, retry}`; `retry` names the tool that finishes it, when one does."""
    out = []
    # the seat's ch1 step did not land: refile_identity's create then finds no operator record and refuses (it
    # cannot tell whether the seat was binding the address), so a deferred directory step's retry is the seat
    no_ch1 = any(e.get("step") == "register_operator" and (e.get("deferred") or e.get("detail") == "no ch1 channel")
                 for e in audit)
    for e in audit:
        step = e.get("step")
        if e.get("deferred"):
            retry = {"directory_identity": "refile_identity (it files the machine record unclassified), or "
                                           "join_accept again after a fresh seat_preview to tick it a workstation",
                     "file_actant_copy": "ops/refile-actant.py",
                     "directory_register": "ops/directory.py register",
                     "register_operator": "join_accept (re-run: it supersedes the seat)",
                     "invite_grants": "the joiner files join_project / grant_read / grant_write for what the "
                                      "invite meant to give, or the custodian makes a fresh invite",
                     "invite_used": "check the invite with list_invites; it may still read open — a used "
                                    "invite needs no revoke, an open one with the grants already given does"}.get(step)
            if step == "directory_identity" and e.get("binds_to"):
                retry = (f"join_accept again, after a fresh seat_preview: it binds this address to "
                         f"{e['binds_to']}" + (" and checks the machine confirmation again" if e.get("machine_of")
                                                else "") + "; never refile_identity, whose create would make a "
                         "second person (it refuses with binds_to)")
            elif step == "directory_identity" and no_ch1 and e.get("directory_landed") is not True:
                retry = ("join_accept again, after a fresh seat_preview: the seat's ch1 step did not land either, so "
                         "refile_identity refuses to create (no operator record says whether the seat was binding "
                         "this address to a person already here)")
            if e.get("refused_status") or e.get("refused"):      # never a way around a revocation
                retry = ("nothing to run again: the directory refuses this address (revoked, or its record is damaged). The "
                         "custodian looks at the person there first, and gives access again only if it was a mistake")
            row = {"step": step, "reason": e.get("detail") or "deferred", "retry": retry}
            if step == "directory_identity" and e.get("binds_to"):
                row["binds_to"] = e["binds_to"]
            out.append(row)
        elif step == "directory_identity" and str(e.get("copy", "")).startswith("deferred"):
            out.append({"step": "identity_copy", "reason": e["copy"], "retry": "refile_identity"})
        elif step == "directory_identity" and str(e.get("prefill", "")).startswith("applied; not consumed"):
            out.append({"step": "invite_prefill", "reason": "the invite's prefill was applied but not consumed: "
                        "a forwarded link could seat someone else under this name", "retry": "unfile it from ch1"})
        elif step == "register_operator" and e.get("detail") == "no ch1 channel":
            out.append({"step": "register_operator", "reason": "no ch1 principal book is configured: the console's "
                        "operator list will not show this seat", "retry": "configure ch1, then re-run the seat"})
        elif step == "invite_grants" and e.get("failed"):
            n = e.get("failed") or "the"
            out.append({"step": "invite_grants", "reason": f"{n} pre-approved grant(s) of the invite did not land "
                        "fully (see the audit's applied rows)", "retry": "re-run the seat (it re-applies the "
                        "invite for this joiner), or the joiner files join_project / grant_read / grant_write"})
        elif step == "directory" and e.get("model") == "none":
            out.append({"step": "directory", "reason": "this archive has no directory; the joiner has no "
                        "directory record", "retry": "directory_create, then refile_identity"})
    return out


# ---- the tools ------------------------------------------------------------------------------------------

from ..registry import tool  # noqa: E402 — the registry imports this module last; `tool` exists by then


@tool("seat_preview")
def seat_preview(ctx: Any, **params: Any) -> dict:
    """READ-ONLY: what `join_accept` would write for this joiner — the full `/whoami.yobj`, the directory record
    and where each lands — plus the `digest` the console sends back as `preview_digest` when the custodian
    approves. Same params as `join_accept`. Verifies Packet 1 first (a packet that does not verify is never
    previewed as if it would seat). Writes nothing, anchors nothing, mints nothing shown: the relay token is
    only said to be issued. Returns personal data (the declared name and email) to the custodian's console."""
    import os  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415

    from content.joinpackets import principal_from_join_request  # noqa: PLC0415

    from . import onboarding as ob  # noqa: PLC0415

    try:
        packet, dep = params["packet"], params["deployment"]
        principal = principal_from_join_request(packet, verify=getattr(ctx, "verify", None) or ob._live_sr25519_verify)
        if principal is None:
            return {"tool": "seat_preview", "status": "refused",
                    "reason": "Packet 1 failed signature verification; it cannot be seated"}
        rb_book, rb_channel = dep.get("custodian_request_book"), dep.get("custodian_request_channel")
        if not (rb_book and rb_channel):
            return {"tool": "seat_preview", "status": "refused",
                    "reason": "the deployment is missing custodian_request_book / custodian_request_channel"}
        stack = ctx.stack
        issued = bool(os.environ.get("MNEM_RELAY_TOKEN", "").strip() and dep.get("relay_url"))
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        si = ob.read_seat_inputs(stack, params, ch1_book=dep.get("custodian_principal_book"),
                                 ch1_channel=dep.get("custodian_principal_channel"), now=now,
                                 joiner=principal.get("address") or packet.get("address"))
        from ..own_request_book import due, heard  # noqa: PLC0415 — it imports this module
        params, said = heard(ctx, dep, principal.get("address") or packet.get("address"), params)
        own = due(ctx, dep, principal, joiner=principal.get("address") or packet.get("address"),
                  custodian=params.get("custodian"), shared_only=params.get("listener_only") is True,
                  params=params)
        plan = plan_seat(params=params, principal=principal, stack=stack, rb_book=rb_book, own_request_book=own,
                         channel_answers=said,
                         rb_channel=int(rb_channel), relay_token_issued=issued, now=now,
                         prefill=si["prefill"], prefill_note=si["prefill_note"], invite=si["invite"],
                         invite_note=si["invite_note"],
                         verify=getattr(ctx, "verify", None) or ob._live_sr25519_verify)
        return {"tool": "seat_preview", "status": "done", "preview": plan, "digest": plan["digest"]}
    except WaitingForAdmission as exc:      # still a refusal (nothing seats), plus what a console needs to say so plainly
        return {"tool": "seat_preview", "status": "refused", "reason": str(exc),
                "waiting_for_admission": exc.info}
    except UnexplainedChannels as exc:
        from ..own_request_book import unexplained_info  # noqa: PLC0415
        return {"tool": "seat_preview", "status": "refused", "reason": str(exc),
                "unexplained_channels": unexplained_info(ctx, params.get("deployment") or {}, exc.joiner, exc.channels)}
    except SeatRefused as exc:
        return {"tool": "seat_preview", "status": "refused", "reason": str(exc)}
    except KeyError as exc:
        return {"tool": "seat_preview", "status": "refused", "reason": f"missing {exc.args[0]}"}
    except Exception as exc:  # noqa: BLE001 — a library error can quote a declared value; name the type only
        return {"tool": "seat_preview", "status": "failed", "reason": f"could not work out the seat ({type(exc).__name__})"}


def seat_records(raw: Any, deployment: dict, address: str) -> list:
    """Every ch1 operator record (`/members/active/…`) for `address`, as the seat's register_operator step (or the
    seat backfill, `ops/propagate-custodian-config.py`) filed it. RAISES when ch1 is not named or cannot be read:
    a caller that would create a person then refuses (fail closed)."""
    import json  # noqa: PLC0415

    from .onboarding import _open_loaded  # noqa: PLC0415
    book, channel = deployment.get("custodian_principal_book"), deployment.get("custodian_principal_channel")
    if not (book and channel and int(channel) > 0):
        raise LookupError("the deployment names no custodian_principal_book / custodian_principal_channel")
    db = _open_loaded(raw, str(book), int(channel), key=raw.key_for(str(book)))
    out = []
    for path in sorted(db.leaf_map()):
        if not path.startswith("/members/active/") or not path.endswith(".yobj"):
            continue
        try:
            rec = json.loads(db.retrieve(path))
        except Exception:  # noqa: BLE001 — another seat's malformed leaf is not this address's record
            continue
        if isinstance(rec, dict) and rec.get("operator_address") == address:
            out.append(rec)
    return out


def binding_of(records: list) -> Optional[str]:
    """The handle `records` (one address's ch1 operator records) say the seat BOUND the address to
    (`operator_seat` 1.3.0 `binds_to`), or None (a seat that creates a person, or a record before 1.3.0)."""
    bound = None
    for rec in records:
        if isinstance(rec.get("binds_to"), str):
            bound = rec["binds_to"]
    return bound


def seat_binding(raw: Any, deployment: dict, address: str) -> Optional[str]:
    """The handle the seat BOUND `address` to, as its ch1 operator record says (`operator_seat` 1.3.0 `binds_to`),
    or None when the record names none (a seat that creates a person, or a record before 1.3.0) or there is no
    record. The record is in ch1, apart from the directory, so it stands when the seat's directory step was
    deferred. RAISES when ch1 is not named or cannot be read (see `seat_records`)."""
    return binding_of(seat_records(raw, deployment, address))


def refile_identity(stack: Any, *, address: str, directory: dict, deployment: dict, signer: Any, actor: str,
                    now: str, principal_book: Optional[dict] = None, create: Optional[dict] = None,
                    machine_kind: Optional[str] = None, binds_to: Optional[str] = None,
                    no_operator_record: bool = False) -> dict:
    """Finish a seat's directory work for ONE seated person: put them in the directory when they are not there
    yet (only with `create` = `{full_name? | first_name?, last_name?, email?}`, and a `principal_book`), then
    file their `/identity.json` copy into their principal book. Idempotent: a person already there is not
    created again, and an unchanged copy is not re-filed. Returns `{status, handle, created, copy}`, and
    `machine` when it creates them.

    A person it CREATES (a seat whose directory step was deferred) also gets the `machine` record the seat would
    have filed for that address, in the same pinned batch (O18′, design §7.7), always `unclassified`: so that
    address is never left in the directory with no record, which every later grant would read as outside the rule.
    The workstation TICK is never made here (a signed write with no preview): it is the seat's, covered by
    `seat_preview`'s digest, so a custodian who wants it runs the seat again (`machine_kind` other than
    `unclassified` is refused). A person already there keeps what they have: a person seated before machine 1.3.0
    is not reclassified here.

    A seat that was binding this address to a person ALREADY in the directory (an `attach_handle` invite, the
    custodian's match, one more machine of theirs) says so in its ch1 operator record (`operator_seat` 1.3.0
    `binds_to`), which lands in a book apart from the directory, before the directory step. For an address the
    directory does not hold, refile reads that record FIRST, whether or not the caller passed `binds_to` (the
    deferred seat's follow-up names it too): when it names a person, nothing is written, because that binding is
    the seat's to check again (and a `machine_of` seat's confirmation), so the retry is the seat, and `create`
    here would make a second person. A record before 1.3.0 names none, and refile creates as it did. When ch1 is
    not named in `deployment` (`custodian_principal_book`, `custodian_principal_channel`) or cannot be read,
    refile refuses rather than create on doubt.

    NO RECORD AT ALL is doubt too. Every `join_accept` seat files that ch1 record, but in a best-effort step: when
    that step AND the directory step both defer, `binds_to` survives only in the seat's audit, and a refile could
    not tell a seat that was binding the address to an existing person from one that was not. So `create` is
    refused when ch1 holds no operator record for the address, and the refusal names the seat as the retry (it
    files both). An address seated OUTSIDE `join_accept` (the host-side `ops/join-accept.py` of before the toolbox
    seat, which files no ch1 record) is created only on the custodian's explicit `no_operator_record: true`, their
    word that no seat was binding it; or they file its record first with the seat backfill
    (`ops/propagate-custodian-config.py`). The result says `operator_record: "none (custodian's word)"` then."""
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _open_settled, _pinned_anchor, file_seat_machine  # noqa: PLC0415

    if machine_kind not in (None, "unclassified"):
        return {"status": "refused", "handle": None, "created": False, "copy": None,
                "reason": "the machine's kind is ticked only at the seat, where seat_preview shows it in the digest: "
                          "run join_accept again after a fresh seat_preview; nothing was written"}
    kind = "unclassified"

    def bound_refusal(handle: str) -> dict:
        return {"status": "refused", "handle": None, "created": False, "copy": None, "binds_to": handle,
                "reason": f"this address's seat was binding it to {handle}, who is already in the directory: run "
                          "join_accept again after a fresh seat_preview (it checks that binding, and a machine "
                          "confirmation, once more); refile_identity never binds an address to an existing person, "
                          "and its create would make a second one; nothing was written"}

    raw = getattr(stack, "raw", None)
    raw = raw() if callable(raw) else (raw or stack)
    db, root = _open_settled(raw, str(directory["uuid"]), int(directory["channel"]))
    people = di.IdentityDirectory(di.databook_transport(db, signer=signer), key=db.key,
                                  genesis=deployment["genesis"], deployment=deployment["deployment_name"])
    known = people.resolve(address)
    created, records = False, []
    if known is None:
        if binds_to:                   # the deferred seat's follow-up said so: no create, whatever else is passed
            return bound_refusal(binds_to)
        if create is None or not principal_book:
            return {"status": "missing", "handle": None, "created": False, "copy": None,
                    "reason": f"{address} is not in the directory; pass create {{names, email}} and its "
                              "principal_book to add them"}
        # THE SEAT'S OWN WORD, whether or not the caller passed `binds_to`: its ch1 record says which existing
        # person it was binding this address to (operator_seat 1.3.0). Read before anything is created.
        try:
            records = seat_records(raw, deployment, address)
        except Exception as exc:  # noqa: BLE001 — cannot tell: never create on doubt
            return {"status": "refused", "handle": None, "created": False, "copy": None,
                    "reason": f"the seat's ch1 record could not be read to tell whether this address was being "
                              f"bound to an existing person ({type(exc).__name__}: "
                              f"{str(exc)[:120] if isinstance(exc, LookupError) else 'unreadable'}); nothing "
                              "was written"}
        bound = binding_of(records)
        if bound:
            return bound_refusal(bound)
        if not records and not no_operator_record:
            # the seat's own ch1 step deferred too (or the address was never seated by join_accept): nothing
            # durable says whether it was binding this address to a person already here, so never create on doubt
            return {"status": "refused", "handle": None, "created": False, "copy": None, "operator_record": None,
                    "reason": "ch1 holds no operator record for this address, so nothing says whether its seat was "
                              "binding it to a person already in the directory (when the seat's register_operator "
                              "step deferred as well as its directory step, only the seat's audit holds that): run "
                              "join_accept again after a fresh seat_preview, which files both; for an address seated "
                              "outside join_accept (no ch1 record ever), file its record with the seat backfill "
                              "(ops/propagate-custodian-config.py) or pass no_operator_record: true as your word "
                              "that no seat was binding it; nothing was written"}
        # THE BOOK MUST BE THIS PERSON'S: the canonical book of that channel, not the custodian's keyring escrow
        # home, with the address seated on it — so no caller can point a person's identity into another book.
        from content.book_id import book_uuid as _canonical_uuid  # noqa: PLC0415

        from .onboarding import refuse_escrow_home  # noqa: PLC0415
        pb_uuid, pb_ch = str(principal_book["uuid"]), int(principal_book["channel"])
        if _canonical_uuid(raw.mnembook.genesis_hash(), pb_ch) != pb_uuid:
            return {"status": "refused", "handle": None, "created": False, "copy": None,
                    "reason": "principal_book is not the canonical book of that channel"}
        refuse_escrow_home(raw, pb_uuid, where="refile_identity")
        seated = getattr(raw.mnembook, "channel_actants", None)
        if seated is None or address not in set(seated(pb_ch) or ()):
            return {"status": "refused", "handle": None, "created": False, "copy": None,
                    "reason": f"{address} is not seated on that principal book; nothing was written"}
        names = {k: create[k] for k in ("full_name", "first_name", "last_name") if create.get(k)}
        email = di.usable_email(create.get("email"))
        kw = dict(address=address, actor=actor, now=now, **names, email=email, email_confirmed=False,
                  principal_book={"uuid": str(principal_book["uuid"]), "channel": int(principal_book["channel"])},
                  via="join", source="join")
        try:
            handle = people.create(**kw)
        except di.EmailInUse:
            handle = people.create(**{**kw, "email": None})
        # O18′ FAILS CLOSED HERE TOO: the address a seat could not record gets the machine record the seat would
        # have filed, in the same pinned batch (`unclassified` unless the custodian ticks it a workstation), so a
        # later hand grant reads its kind like any joiner's and never as "no record, outside the rule"
        machine = file_seat_machine(db, people, handle=handle, joiner=address, kind=kind, fingerprint=None,
                                    signer=signer, now=now)
        _pinned_anchor(db, root, signer=signer, now=now)
        created = True
    else:
        machine = None
        if known["status"] not in ("pending", "active"):
            return {"status": "refused", "handle": known["handle"], "created": False, "copy": None,
                    "reason": f"this address is {known['status']} in the directory"}
        handle = known["handle"]
    doc = people.identity(handle)
    row = next((a for a in doc.get("addresses") or [] if a["address"] == address), {})
    pb = row.get("principal_book") or principal_book
    if not pb:
        return {"status": "missing", "handle": handle, "created": created, "copy": None,
                "reason": "the directory names no principal book for this address; pass principal_book"}
    try:
        copy = file_identity_copy(getattr(raw, "open_book"), principal_book=str(pb["uuid"]),
                                  principal_channel=int(pb["channel"]), principal_key=raw.key_for(str(pb["uuid"])),
                                  doc=doc, signer=signer, now=now)
    except Exception as exc:  # noqa: BLE001
        if not created:
            raise
        from .onboarding import copy_deferred  # noqa: PLC0415
        copy = copy_deferred(exc)            # the person IS in the directory: never answered as "nothing landed"
    # ONE PERSON, EVERY KEY: the person's other addresses read the same document (a copy already current is
    # "unchanged" and costs no write).
    others = {a: r for a, r in refresh_copies(raw, people, handle, signer=signer, now=now).items() if a != address}
    out = {"status": "done", "handle": handle, "created": created, "copy": copy}
    if created and not records:
        out["operator_record"] = "none (custodian's word)"
    if machine is not None:
        out["machine"] = machine
    if others:
        out["other_copies"] = others
    return out


@tool("refile_identity")
def _refile_identity_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `{address, directory: {uuid, channel}, deployment: {genesis, deployment_name},
    principal_book?: {uuid, channel}, create?: {full_name|first_name,last_name, email}, machine_kind?:
    "unclassified", binds_to?: handle, no_operator_record?: true}`; `create` also needs the deployment's
    `custodian_principal_book` / `custodian_principal_channel`, where the seat's ch1 record says whether it was
    binding the address to an existing person, and is refused when ch1 holds no record for the address unless
    `no_operator_record` is exactly `true` (a created person's machine record is always `unclassified`: the tick
    is the seat's; see `refile_identity`). A custodian-signed write (the directory and the person's principal book). Never logs a
    name or an email."""
    from datetime import datetime, timezone  # noqa: PLC0415

    try:
        out = refile_identity(ctx.stack, address=params["address"], directory=params["directory"],
                              deployment=params["deployment"], signer=ctx.signer,
                              actor=params.get("actor") or getattr(ctx.signer, "ss58_address", "custodian"),
                              now=params.get("now") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              principal_book=params.get("principal_book"), create=params.get("create"),
                              machine_kind=params.get("machine_kind"), binds_to=params.get("binds_to"),
                              no_operator_record=params.get("no_operator_record") is True)
        return {"tool": "refile_identity", **out}
    except KeyError as exc:
        return {"tool": "refile_identity", "status": "refused", "reason": f"missing {exc.args[0]}"}
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "refile_identity", "status": "failed",
                "reason": anchor_failure(exc, f"could not refile ({type(exc).__name__})")}


@tool("directory_create")
def directory_create(ctx: Any, *, deployment: dict, custodian: Optional[str] = None,
                     existing: Optional[dict] = None) -> dict:
    """Create the archive's DIRECTORY databook (the identity model, YIP-0034) with the custodian's key — the step
    every install runs, so an archive is born with a directory and every seat can file its people.

    Idempotent through the caller: pass the coordinates it already holds as `existing` and, when that book opens
    with the custodian's key, nothing is created (`status: "exists"`). Otherwise one data book is provisioned
    (the custodian is its configurator and only actant) and its coordinates are returned for the caller to record
    in the deployment's config (mnem.com: the tenant config → `SESSION_DIRECTORY_BOOK_UUID/_CHANNEL`, model
    `identity`). Provisioning is NOT idempotent on its own: a caller that loses the answer must look before
    calling again. Returns `{status, directory: {uuid, channel}, model}`.

    NS6 (Q-A1): the people directory book goes in the `/directory` namespace, resolved through the custodian's
    ledger (the deployment's `custodian_principal_book`). On a chain without `/directory` yet it is made unparented,
    as before, and the result says `namespace: {placement: "pending", …}` for NS5's sweep."""
    from datetime import datetime, timezone  # noqa: PLC0415

    from physical.system_namespaces import DIRECTORY_NAMESPACE  # noqa: PLC0415 — pure

    from .onboarding import _open_loaded, _placement_of, system_ledger  # noqa: PLC0415

    raw = getattr(ctx.stack, "raw", None)
    raw = raw() if callable(raw) else (raw or ctx.stack)
    if existing:
        if not (existing.get("uuid") and existing.get("channel") not in (None, "", 0, "0")):
            return {"tool": "directory_create", "status": "refused",
                    "reason": "the directory named as existing is incomplete (it needs uuid and a real channel); "
                              "nothing was created"}
        taken = {(str(deployment.get(b) or ""), str(deployment.get(c) or "")) for b, c in (
            ("custodian_principal_book", "custodian_principal_channel"),
            ("custodian_request_book", "custodian_request_channel"))}
        if (str(existing["uuid"]), str(existing["channel"])) in taken or \
                str(existing["uuid"]) in {str(deployment.get("custodian_principal_book") or "-"),
                                          str(deployment.get("custodian_request_book") or "-")}:
            return {"tool": "directory_create", "status": "refused",
                    "reason": "that is the custodian's principal or request book, not a directory; nothing was created"}
        try:
            # an unknown book opens EMPTY without complaint, so check what proves it is real: the uuid is the
            # canonical one for that channel on this chain, the custodian holds its key, and it opens
            from content.book_id import book_uuid as _canonical  # noqa: PLC0415
            if _canonical(raw.mnembook.genesis_hash(), int(existing["channel"])) != str(existing["uuid"]):
                raise ValueError("not the canonical book for that channel")
            if hasattr(raw, "finish_book_key"):       # a run that stopped before the book's key names it as existing
                raw.finish_book_key(str(existing["uuid"]), int(existing["channel"]))
            raw.key_for(str(existing["uuid"]))
            who_cfg = custodian or getattr(ctx.signer, "ss58_address", None)
            actants = getattr(getattr(raw, "mnembook", None), "channel_actants", None)
            if actants is not None and who_cfg and who_cfg not in set(actants(int(existing["channel"])) or ()):
                raise ValueError("the custodian is not an actant on that channel")
            _open_loaded(raw, str(existing["uuid"]), int(existing["channel"]))
            return {"tool": "directory_create", "status": "exists", "model": "identity",
                    "directory": {"uuid": str(existing["uuid"]), "channel": int(existing["channel"])}}
        except Exception as exc:  # noqa: BLE001 — an unreadable "existing" is refused, never silently replaced
            return {"tool": "directory_create", "status": "refused",
                    "reason": f"the directory named as existing could not be opened ({type(exc).__name__}); "
                              "fix or clear it before creating another — nothing was created"}
    who = custodian or getattr(ctx.signer, "ss58_address", None)
    if not who:
        return {"tool": "directory_create", "status": "refused", "reason": "no custodian address to configure the book"}
    try:
        name = deployment.get("deployment_name") or "this archive"
        channel, book, _key = raw.provision_book(
            who, signer=ctx.signer, committed_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            purpose=f"directory for {name}", namespace=DIRECTORY_NAMESPACE,
            ledger=system_ledger(raw, deployment.get("custodian_principal_book"),
                                 deployment.get("custodian_principal_channel")))
    except Exception as exc:  # noqa: BLE001
        made = getattr(exc, "provisioned", None)
        return {"tool": "directory_create", "status": "failed",
                "reason": f"could not provision the directory book ({type(exc).__name__})" + (
                    f"; book {made['book_uuid']} (ch{made['channel_id']}) was made without its key: run this again naming it "
                    "as existing, never a second one" if made else "")}
    placement = _placement_of(raw, book)
    return {"tool": "directory_create", "status": "done", "model": "identity",
            "directory": {"uuid": str(book), "channel": int(channel)},
            **({"namespace": placement} if placement is not None else {}),
            "next": "record these coordinates in the deployment's config with directory_model \"identity\"; "
                    "then run migrate_directory (with ch1; dry run, then apply with its plan_digest) to bring in "
                    "people already seated"}
