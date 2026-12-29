"""A project's own DETAILS (its manifest, `/manifests/<project_id>.yobj`) following it to another namespace.

The ledger says which namespace a project is in, and `archive_project` / `activate_project` read the project's manifest
in THAT namespace's own book. So a project recorded elsewhere takes its manifest along: the same record (status,
history, books, owner, origin), of the namespace that takes over.

The order `set_project_namespace` keeps: the copy in the new book first, then the ledger, then `settle`: whatever changed
in the old copy meanwhile is brought along, and the old copy leaves the old book's list (its versions stay in that book's
history). Until the ledger is written the old copy is the one that counts; after it, the new one. So a run that died
anywhere is finished by running it again: a run that finds the project where it was asked to be looks through every
namespace in use for old copies, and for a temporary seat an earlier move of THIS project left on. Such a run only takes
copies off that the project's own details continue. It never writes over the details the ledger names: a later version
found elsewhere is said, and the caller names it (`details_from`) if it is the one that counts."""
from __future__ import annotations

from typing import Any, NamedTuple, Optional

from .tools.reads import _ns_channel


class Unclear(RuntimeError):
    """The project's details cannot be read, or different versions exist and none of them continues all the others."""


class Changed(RuntimeError):
    """The copy to take off is not the one that was read."""


class Found(NamedTuple):
    manifest: Optional[dict]          # None: no namespace's book holds one
    channel: Optional[int]            # the namespace whose book holds it
    copies: tuple                     # (namespace channel, copy) for each one in use that holds a copy, that one included
    unread: tuple                     # the namespaces whose books could not be read
    foreign: tuple                    # the namespaces with details under this id that name no book of this project


def _name(reg: dict) -> str:
    return f"{reg.get('path')} (ch{_ns_channel(reg.get('channel_id'))})"


def _in_use(reg: dict) -> bool:
    return (reg.get("status") or "active") == "active"


def _in_book(stack: Any, reg: dict, project_id: str) -> Optional[dict]:
    from physical.namespace_book import list_manifests  # noqa: PLC0415 — lazy

    ch = _ns_channel(reg.get("channel_id"))
    never = getattr(stack.mnembook, "is_never_anchored", None)
    if not reg.get("book_uuid") or (never is not None and never(ch)):
        return None
    found = next((m for m in list_manifests(stack.open_book(reg["book_uuid"], ch))
                  if str(m.get("project_id")) == project_id), None)
    return None if found is None else {k: v for k, v in found.items() if k != "ytype_version"}


def _bare(m: dict) -> dict:
    return {k: v for k, v in m.items() if k not in ("namespace", "namespace_channel", "description")}


def _channels(m: dict) -> set:
    return {_ns_channel(b.get("channel_id")) for b in m.get("books") or ()}


def continues(new: dict, old: dict) -> bool:
    """Is `new` the same version as `old`, or a later one of it? Its history starts with the whole of `old`'s, and it names
    every book `old` names. A difference that neither of the two explains is no continuation."""
    a, b = list(new.get("history") or ()), list(old.get("history") or ())
    if _bare(new) == _bare(old):
        return True
    return a[:len(b)] == b and _channels(old) <= _channels(new) and (len(a) > len(b) or (
        (new.get("status") or "active") == (old.get("status") or "active") and _channels(old) < _channels(new)))


def _registrations(ledger: Any) -> list:
    return [r for r in ledger.list_namespace_registrations(include_retired=True)
            if _ns_channel(r.get("channel_id")) is not None]


def _own_books(ledger: Any, project_id: str) -> set:
    from physical.app_registry import project_id_of  # noqa: PLC0415 — lazy

    return {_ns_channel(b.get("channel_id")) for b in ledger.list_book_registrations() if project_id_of(b) == project_id}


def find(stack: Any, ledger: Any, project_id: str, recorded: Optional[int], *, chosen: Optional[int] = None,
         settled: bool = False) -> Found:
    """The project's details: in the book of the namespace the ledger names (`recorded`), and only when that one has none,
    wherever an earlier move left them, retired namespaces included: the one version that continues every other. `chosen`
    names the namespace whose copy counts, whatever the ledger and the other copies say. `settled`: the project is recorded
    where it is to go, so a `chosen` copy that is gone was taken along by the run before, when the only copy left is there.
    Reads only."""
    regs = _registrations(ledger)
    here = [r for r in regs if recorded is not None and _ns_channel(r["channel_id"]) == recorded]
    for reg in here if chosen is None else ():
        try:
            m = _in_book(stack, reg, project_id)
        except Exception as exc:  # noqa: BLE001 — unknown is never "it has none"
            raise Unclear(f"the book of {_name(reg)}, where project {project_id} is recorded, could not be read "
                          f"({type(exc).__name__})") from exc
        if m is not None:
            return Found(m, recorded, ((recorded, m),) if _in_use(reg) else (), (), ())
    # another project may have had this id once: a copy counts only when it names a book that is this project's now
    own = _own_books(ledger, project_id)
    held, unread, foreign = [], [], []
    for reg in regs:
        if reg in here and chosen is None:
            continue
        try:
            m = _in_book(stack, reg, project_id)
        except Exception:  # noqa: BLE001 — weighed below; one broken book must not hold up a project without details
            unread.append(_name(reg))
            continue
        if m is not None:
            (held if _channels(m) & own else foreign).append((m, reg) if _channels(m) & own else _name(reg))
    copies = tuple((_ns_channel(r["channel_id"]), m) for m, r in held if _in_use(r))
    if chosen is not None:
        best = [(m, r) for m, r in held if _ns_channel(r["channel_id"]) == chosen]
        still_there = any(_name(r) in foreign for r in regs if _ns_channel(r["channel_id"]) == chosen)
        if (not best and settled and not unread and not still_there
                and [_ns_channel(r["channel_id"]) for _m, r in held] == [recorded]):
            best = held
        if not best:
            raise Unclear(f"ch{chosen} is not a namespace whose book holds details of project {project_id}")
    elif not held:
        return Found(None, None, (), tuple(unread), tuple(foreign))
    else:
        if unread:
            raise Unclear(f"details of project {project_id} are in {', '.join(_name(r) for _m, r in held)}, but there may "
                          f"be a later version in {', '.join(unread)}, which could not be read. Try again, or name the "
                          f"one that counts (details_from: its channel)")
        best = [(m, r) for m, r in held if all(continues(m, o) for o, _r in held)]
        if not best:
            raise Unclear(f"different versions of the details of project {project_id} are in "
                          f"{', '.join(_name(r) for _m, r in held)}, and nothing says which one counts. Name it "
                          f"(details_from: its channel)")
    m, reg = next(((m, r) for m, r in best if _in_use(r)), best[0])
    return Found(m, _ns_channel(reg["channel_id"]), copies, tuple(unread), tuple(foreign))


def refusal(stack: Any, ledger: Any, at: int, to: int, me: str) -> Optional[str]:
    """Why these details may not go from namespace `at` to `to`, or None. The new book must be one this hand may write in;
    and details in a sealed namespace leave it only where the custodian was given a seat there on purpose (the rule for
    books: nothing moves into or out of a sealed namespace by itself)."""
    from .tools.governance import _namespace_act_refusal, _sealed_by  # noqa: PLC0415 — call-time (cycle)

    why = _namespace_act_refusal(stack.mnembook, ledger, to, me)
    if why is None and at != to and _sealed_by(stack.mnembook, at) is not None:
        why = _namespace_act_refusal(stack.mnembook, ledger, at, me)
    return why


def _note_id(project_id: str) -> str:
    """What the notes of a move's own temporary seats carry, so that another run of it knows them from every other act's."""
    return f"project-details:{project_id}"


def put(stack: Any, ledger: Any, manifest: dict, path: str, channel: int, *, signer: Any, audit: list,
        committed_at: str) -> None:
    """File the details in namespace `channel`'s own book, as that namespace's. Nothing is written when they are there."""
    from .design.contents import manifest_at  # noqa: PLC0415
    from .tools.governance import _write_namespace_records, _write_on_namespace  # noqa: PLC0415 — call-time (cycle)

    out = _write_on_namespace(
        stack, ledger, channel,
        lambda: _write_namespace_records(stack, ledger, channel, signer=signer, committed_at=committed_at,
                                         manifest=manifest_at(manifest, path, channel)),
        signer=signer, audit=audit, committed_at=committed_at, note_id=_note_id(str(manifest["project_id"])))
    audit.append({"step": "write_project_details", "namespace_channel": channel, "anchor": out.get("anchor")})


def take_off(stack: Any, ledger: Any, project_id: str, channel: int, expect: dict, *, signer: Any, audit: list,
             committed_at: str) -> None:
    """The old copy `expect` leaves namespace `channel`'s list. `Changed`, with nothing taken off, when the book holds
    another one by now; raises when it could not be done."""
    from physical.namespace_book import list_manifests, write_records  # noqa: PLC0415 — lazy

    from .tools.governance import _namespace_book_of, _write_on_namespace  # noqa: PLC0415 — call-time (cycle)

    def write() -> dict:
        book = _namespace_book_of(stack, ledger, channel)[0]
        now = next((m for m in list_manifests(book) if str(m.get("project_id")) == project_id), None)
        if now is not None and {k: v for k, v in now.items() if k != "ytype_version"} != expect:
            raise Changed(f"the copy in ch{channel} changed meanwhile")
        return write_records(book, remove_manifests=[project_id], signer=signer, committed_at=committed_at)

    out = _write_on_namespace(stack, ledger, channel, write, signer=signer, audit=audit, committed_at=committed_at,
                              note_id=_note_id(project_id))
    audit.append({"step": "remove_old_project_details", "namespace_channel": channel, "anchor": out.get("anchor")})


def settle(stack: Any, ledger: Any, project_id: str, path: str, channel: int, found: Found, *, signer: Any, audit: list,
           committed_at: str, sweep: bool = False, seats: bool = False) -> dict:
    """The ledger names namespace `channel` now: the old copies go, each only while it is still the one `find` read. The one
    the details were taken from may have been written meanwhile (somebody archived the project): that later version goes
    along first. `sweep`: this run moved nothing, so every namespace in use is looked in. `seats`: also take off what an
    earlier move of this project left on. NEVER RAISES: the project is where it was asked to be. `{warning?, seat_left?}`."""
    said: list = []
    left: list = []
    try:
        _settle(stack, ledger, project_id, path, channel, found, said, left, sweep=sweep, seats=seats, signer=signer,
                audit=audit, committed_at=committed_at)
    except Exception as exc:  # noqa: BLE001
        said.append(f"whether an old copy of its details, or a temporary seat of the custodian, is left could not be read "
                    f"({type(exc).__name__}); run this again")
    return {**({"warning": f"project {project_id} is recorded in {path}, but " + "; ".join(said)} if said else {}),
            **({"seat_left": " ".join(dict.fromkeys(left))} if left else {})}


def _settle(stack: Any, ledger: Any, project_id: str, path: str, channel: int, found: Found, said: list, left: list, *,
            sweep: bool, seats: bool, **kw: Any) -> None:
    from .tools.governance import NamespaceSeatLeft, _signer_address  # noqa: PLC0415 — call-time (cycle)

    me = _signer_address(kw["signer"])
    regs = {_ns_channel(r["channel_id"]): r for r in _registrations(ledger) if _in_use(r)}

    def copy(ch: int) -> Optional[dict]:
        return _in_book(stack, regs[ch], project_id)

    def one(ch: int, expect: dict) -> None:
        """Take one old copy off, or say why it is still there."""
        name = _name(regs[ch])
        for _try in range(3):
            old, here = copy(ch), copy(channel)
            if old is None:
                return
            if here is None:                                   # never the last copy
                said.append(f"the details of project {project_id} do not read back in {_name(regs[channel])}, so the copy "
                            f"in {name} was left")
                return
            if old != expect:
                if ch != found.channel or sweep or not continues(old, here):
                    said.append(f"the copy of its details in {name} changed meanwhile and was left there")
                    return
                why = refusal(stack, ledger, ch, channel, me)
                if why:
                    said.append(f"its details changed in {name} meanwhile, and that version cannot go along: {why}")
                    return
                put(stack, ledger, old, path, channel, **kw)
                expect = old
            try:
                take_off(stack, ledger, project_id, ch, expect, **kw)
                return
            except Changed:
                continue
        said.append(f"the copy of its details in {name} kept changing and was left there")

    if sweep:
        own, unread, todo = _own_books(ledger, project_id), [], []
        here = copy(channel)
        for ch in regs:
            if ch == channel or here is None:
                continue
            try:
                old = copy(ch)
            except Exception:  # noqa: BLE001
                unread.append(_name(regs[ch]))
                continue
            if old is None or not _channels(old) & own:
                continue
            if continues(here, old):
                todo.append((ch, old))
            else:
                said.append(f"{'a later' if continues(old, here) else 'another'} version of its details is in "
                            f"{_name(regs[ch])}. It was left there, and the one in {_name(regs[channel])} counts. If it should "
                            f"be the other, say so (details_from: {ch})")
    else:
        unread, todo = list(found.unread), [(ch, m) for ch, m in found.copies if ch != channel and ch in regs]
    if unread:
        said.append(f"the books of {', '.join(unread)} could not be read, so an old copy may still be listed there")
    for ch, old in todo:
        try:
            one(ch, old)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, NamespaceSeatLeft):             # not the same thing as a copy that is left
                left.append(str(exc))
            try:
                still = copy(ch) is not None
            except Exception:  # noqa: BLE001
                still = None
            if still is not False:
                said.append(f"an old copy of its details {'is' if still else 'may be'} still listed in {_name(regs[ch])}"
                            + ("" if isinstance(exc, NamespaceSeatLeft) else f" ({type(exc).__name__}: {exc})"))
    if seats:
        _give_back(stack, ledger, project_id, me, regs, left, **kw)


def _give_back(stack: Any, ledger: Any, project_id: str, me: str, regs: dict, left: list, **kw: Any) -> None:
    """A run of this project's move that died with a seat on left an open note with the move's own id. Only that seat is
    taken off, and not while another act of this hand has noted one in the same place; a note with no seat behind it is
    closed, so that it never costs the custodian a seat given on purpose."""
    from physical.temporary_seat import closed  # noqa: PLC0415 — lazy

    from .tools.governance import NamespaceSeatLeft, _write_on_namespace  # noqa: PLC0415 — call-time (cycle)

    notes = [n for n in ledger.list_temporary_seats(None) if n.get("address") == me]
    for n in [n for n in notes if n.get("request_uuid") == _note_id(project_id)]:
        ch = int(n["channel_id"])
        where = _name(regs[ch]) if ch in regs else f"ch{ch}"
        try:
            if me not in stack.mnembook.channel_actants(ch):
                ledger.file_temporary_seats([closed(n, at=kw["committed_at"])], signer=kw["signer"],
                                            committed_at=kw["committed_at"])
            elif any(int(o["channel_id"]) == ch and o.get("uuid") != n.get("uuid") for o in notes):
                left.append(f"the custodian ({me}) is still seated on namespace {where}. Another act noted a temporary seat "
                            f"there too, so it was not taken off: look again when nothing is running.")
            else:
                _write_on_namespace(stack, ledger, ch, lambda: None, note_id=_note_id(project_id), **kw)
        except Exception as exc:  # noqa: BLE001 — a standing seat governs the whole subtree: said on its own
            left.append(str(exc) if isinstance(exc, NamespaceSeatLeft) else
                        f"the custodian ({me}) may still be seated on namespace {where}: {type(exc).__name__}: {exc}")
