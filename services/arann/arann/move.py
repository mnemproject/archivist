"""`arann move`: run an agreed move step by step from its journal; stop it before the switch-over; retire
the old side once it is checked (A8.6, docs/arann-move-build-plan.md §3.1, §3.6–§3.8).

THE RUNNER (`run`). A move's steps are the ones fixed in its journal when it was agreed (`moveplan`). The
runner takes the first step that is not done, marks it running, does it, and records its evidence; then
the next. What a step DOES belongs to a `MoveOps`: one method per step (`link`, `import_ranges`, `sync`,
`content`, `rekey`, `add_validator`, `mirror`, `delta`, `switch_over`, `remove_validators`, and `prepare`
when the new side has no folder yet). Every step is idempotent, so the runner needs no other memory:

  - killed anywhere (the process, the machine), the step is left `running` and the next `arann move` runs
    it again; whatever it had already done it finds done (copy log, keystore, chain state at finality);
  - a step that fails is recorded `failed` with its error, and the next `arann move` runs it again;
  - a step that needs the person's yes and does not get it is recorded `waiting-for-word` with what it
    asked, and the move stops there. The next `arann move` asks again.

THE WORD. Chain writes are asked for inside their step, batch by batch, by the handover itself (the exact
calls, then a yes). The switch-over is asked for by the runner before it starts; a switch-over resumed
after a kill is asked for again (its parts already done are not redone).

THE WORDS. The recovery words are read once, at a hidden prompt, by the first step that needs them (`rekey`),
held in this process's memory for the steps after it that sign (`add-validator`, `remove-validators`), and
dropped when the run ends. They are never an argument, never written, never in the journal (whose every
write is scanned for them).

THE SWITCH-OVER marks itself begun (`Ctx.touching_old_side`) just before it first acts on the old side;
from then on the move can only be finished, not abandoned. It keeps its own parts (`switchover.SwitchState`) in its step's evidence as each part ends
(`Journal.progress`), so a switch-over killed between parts resumes after the last one done.

ABANDON (`abandon`): before the switch-over only. The new validator, if it was added, is removed (on the
person's word), the new side's half-made state is discarded, and the journal is closed. The old side is
never touched.

RETIRE (`retire`): only for a VERIFIED move (switch-over and validator removal checked), only when the
person repeats the deployment's name, and only after they have seen what will be removed (and its size)
and said yes. Recorded in the journal; a second retire is refused.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
from typing import Any, Callable, Optional, Protocol

from . import journal as jn
from . import keyscan
from .handover import Declined

Say = Callable[[str], None]
Ask = Callable[[str], bool]


class MoveError(RuntimeError):
    """The move cannot do what was asked; the message says why and what to do."""


#: steps whose chain writes are shown and asked for by the step itself (the handover, batch by batch)
ASKS_ITSELF = frozenset({"add-validator", "remove-validators"})


class Ctx:
    """What a step gets: a way to ask, the words (read once, kept in memory), what it saved so far."""

    def __init__(self, j: jn.Journal, step: Optional[str], *, ask: Ask, phrase: Callable[[], str], say: Say):
        self._j, self.step, self._ask, self.phrase, self.say = j, step, ask, phrase, say
        self.asked: Optional[str] = None

    @property
    def saved(self) -> dict:
        """The evidence this step saved before (a killed or failed run of it); {} outside a step."""
        return self._j.evidence(self.step) if self.step else {}

    def evidence_of(self, step: str) -> dict:
        """What an earlier step recorded (the rekey's validator node, the new validator's account)."""
        return self._j.evidence(step)

    def progress(self, evidence: dict) -> None:
        if not self.step:
            raise MoveError("nothing to save progress to outside a running step")
        self._j.progress(self.step, evidence)

    def ask(self, text: str) -> bool:
        self.asked = text
        return bool(self._ask(text))

    def touching_old_side(self) -> None:
        """Called by a step just BEFORE it first acts on the old side (the switch-over's pause). From then on
        the move cannot be abandoned: the old side's writers may be paused. A switch-over that fails or is
        declined before this point (a dead tunnel, a "no") leaves the move free to be abandoned."""
        if not self.saved.get("begun"):
            self.progress({"begun": True})


class MoveOps(Protocol):
    """One method per step: does it (idempotently), checks it, returns its evidence (small, no keys)."""
    def link(self, ctx: Ctx) -> dict: ...
    def sync(self, ctx: Ctx) -> dict: ...
    def content(self, ctx: Ctx) -> dict: ...
    def rekey(self, ctx: Ctx) -> dict: ...
    def add_validator(self, ctx: Ctx) -> dict: ...
    def mirror(self, ctx: Ctx) -> dict: ...
    def delta(self, ctx: Ctx) -> dict: ...
    def switch_over(self, ctx: Ctx) -> dict: ...
    def remove_validators(self, ctx: Ctx) -> dict: ...


def _method(ops: Any, step: str) -> Callable[[Ctx], dict]:
    fn = getattr(ops, step.replace("-", "_"), None)
    if fn is None:
        raise MoveError(f"this arann cannot run the step {step!r}")
    return fn


@contextlib.contextmanager
def _one_run(j: jn.Journal):
    """One arann at a time on a move, for the WHOLE of a run, an abandon or a retire (the journal's own lock
    covers single writes only): two runs at once could both sign the same chain write. A non-blocking lock
    the kernel drops when the process dies, so a killed run never blocks the next one."""
    path = j.path.parent / ".run.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MoveError(f"another arann is working on move {j.move_id} right now; let it finish (or stop "
                            f"it) first") from None
        yield
    finally:
        os.close(fd)


def _safe(e: BaseException) -> str:
    """An error as it may be recorded and shown: never key material (a step's message naming the words)."""
    text = f"{type(e).__name__}: {e}"
    return "(the error is withheld: it held key material)" if keyscan.scan_value(text) else text


def _phrase_once(read_phrase: Callable[[], str]) -> tuple[Callable[[], str], Callable[[], None]]:
    box: dict = {}

    def get() -> str:
        if "p" not in box:
            box["p"] = " ".join(str(read_phrase()).split())
        return box["p"]

    return get, box.clear


def run(j: jn.Journal, ops: Any, *, ask: Ask, read_phrase: Callable[[], str], say: Say = print) -> dict:
    """Run the move from its first step that is not done. Returns `{"status": "verified" | "waiting" |
    "failed", "step": …, …}`. A kill leaves the journal as it was at the last step that ended."""
    with _one_run(j):
        j = jn.load(j.path)                                # as it is on disk now, under the run lock
        return _run(j, ops, ask=ask, read_phrase=read_phrase, say=say)


def _run(j: jn.Journal, ops: Any, *, ask: Ask, read_phrase: Callable[[], str], say: Say) -> dict:
    if not j.is_open:
        raise MoveError(f"move {j.move_id} is {j.status}; there is nothing to run")
    if j.abandoning:
        raise MoveError(f"move {j.move_id} is being abandoned; finish that with `arann move --abandon`")
    phrase, drop = _phrase_once(read_phrase)
    steps = {s["name"]: s for s in j.steps}
    try:
        while (name := j.next_step()) is not None:
            spec = steps[name]
            fn = _method(ops, name)
            say(f"[{name}] {spec.get('title', '')}")
            j.start(name)
            ctx = Ctx(j, name, ask=ask, phrase=phrase, say=say)
            try:
                if spec.get("asks_word") and name not in ASKS_ITSELF:
                    if not ctx.ask(_word_text(spec, resumed=bool(ctx.saved))):
                        raise Declined("the person did not say yes")
                evidence = fn(ctx)
            except Declined as e:
                j.wait_for_word(name, ctx.asked or str(e))
                say(f"  waiting for your word: {name} (run `arann move` again to be asked again)")
                return {"status": "waiting", "step": name}
            except Exception as e:  # noqa: BLE001 — recorded, and the move stops here
                err = _safe(e)
                j.fail(name, err)
                say(f"  {name} failed: {err}")
                return {"status": "failed", "step": name, "error": err}
            j.finish(name, {**ctx.saved, **(evidence or {})})
            say(f"  {name}: done")
    finally:
        drop()
    say(f"move {j.move_id}: every step done and checked")
    return {"status": "verified", "move_id": j.move_id}


def _word_text(spec: dict, *, resumed: bool) -> str:
    text = f"{spec.get('title', spec['name'])}.\nIt checks: {spec.get('checks', '')}."
    if resumed:
        text += "\n(This step was started before and stopped; the parts already done are not done again.)"
    return text + "\nGo ahead?"


# ---- abandon ---------------------------------------------------------------------------------------

class AbandonOps(Protocol):
    def remove_new_validator(self, ctx: Ctx) -> dict: ...     # on the person's word (the handover asks)
    def discard_new_side(self, ctx: Ctx) -> dict: ...         # the new side's half-made state; never the old


def abandon(j: jn.Journal, ops: Any, *, ask: Ask, read_phrase: Callable[[], str], say: Say = print) -> dict:
    """Stop an unfinished move BEFORE its switch-over has begun. The old side is never touched.

    The person is asked before anything changes; then the journal is marked `abandoning` (from there the
    move cannot be run on, only abandoned), the new validator is taken out if it may have been added (the
    handover asks for that chain write itself), the new side is discarded, and the journal is closed LAST.
    Killed or declined part way, `arann move --abandon` again carries on: each part is idempotent."""
    with _one_run(j):
        j = jn.load(j.path)
        if not j.is_open:
            raise MoveError(f"move {j.move_id} is {j.status}; there is nothing to abandon")
        names = j.step_names()
        if "switch-over" in names and (j.state("switch-over") == "done"
                                       or j.evidence("switch-over").get("begun")
                                       or j.evidence("switch-over").get("parts")):
            raise MoveError("the switch-over has begun: the new side is (becoming) the archive and the old "
                            "side's writers may be paused. Finish the move with `arann move`; a move is "
                            "abandoned only before its switch-over")
        validator = "add-validator" in names and j.state("add-validator") != "pending"
        if not j.abandoning and not ask(
                "Abandon this move: " + ("take the new validator out of the chain's set (its chain write is "
                                         "shown next), then " if validator else "")
                + "discard the new side's half-made state (its node, copied content and keys on this side). "
                  "The old side is not touched (if you paused its writers there, resume them: `arann resume "
                  "<deployment> processor watcher` on the old machine). Once you say yes the move can only be abandoned, not run on "
                  "(even if you then say no to the chain write). Go ahead?"):
            raise Declined("the person did not say yes")
        j.mark_abandoning()
        phrase, drop = _phrase_once(read_phrase)
        out: dict = {}
        try:
            if validator:
                say("the new validator may be in the set: taking it out (on your word)")
                out["validator"] = ops.remove_new_validator(Ctx(j, None, ask=ask, phrase=phrase, say=say))
            out["new_side"] = ops.discard_new_side(Ctx(j, None, ask=ask, phrase=phrase, say=say))
        except (Declined, MoveError):
            raise
        except Exception as e:  # noqa: BLE001 — never a traceback that could name the words
            raise MoveError(f"abandon stopped: {_safe(e)}; run `arann move --abandon` again to carry on") from None
        finally:
            drop()
        j.abandon()
    say(f"move {j.move_id} abandoned; the archive stays where it was")
    return out


# ---- retire ----------------------------------------------------------------------------------------

class RetireOps(Protocol):
    def retire_plan(self) -> list[dict]: ...                 # [{what, where, bytes, monthly?}], removes nothing
    def retire(self, items: list[dict]) -> dict: ...         # idempotent: a kill before it is recorded re-runs it


def _size(n: Optional[int]) -> str:
    if n is None:
        return "size unknown"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return ""                                                # pragma: no cover


def retire(j: jn.Journal, ops: Any, *, deployment: str, side: str, confirm: Optional[str], ask: Ask,
           say: Say = print) -> dict:
    """Remove the old side of a VERIFIED move, on the person's word (D5)."""
    with _one_run(j):
        return _retire(jn.load(j.path), ops, deployment=deployment, side=side, confirm=confirm, ask=ask, say=say)


def _retire(j: jn.Journal, ops: Any, *, deployment: str, side: str, confirm: Optional[str], ask: Ask,
            say: Say) -> dict:
    agreement = j.body.get("agreement") or {}
    old = agreement.get("old") or {}
    if agreement.get("deployment") != deployment:
        raise MoveError(f"move {j.move_id} moved {agreement.get('deployment')}, not {deployment}")
    if confirm != deployment:
        raise MoveError(f"retire removes the old side for good; repeat the deployment's name to say so: "
                        f"--confirm {deployment}")
    if j.status != "verified":
        raise MoveError(f"move {j.move_id} is {j.status}: the old side is retired only after every step, the "
                        f"switch-over and the validator removal included, is done and checked")
    for step in ("switch-over", "remove-validators"):
        if step in j.step_names() and j.state(step) != "done":
            raise MoveError(f"move {j.move_id}: {step} is not checked; nothing removed")
    if old.get("where") and side != old.get("where"):
        raise MoveError(f"the old side of move {j.move_id} is {old.get('where')}, not {side}")
    if j.retired:
        raise MoveError(f"move {j.move_id}'s old side was already retired")
    items = ops.retire_plan()
    if items and all(it.get("elsewhere") for it in items):
        # the old side is not on this machine: nothing here to remove, so nothing to ask and nothing recorded
        for it in items:
            say(f"{it['what']} ({it.get('where', '?')}): {it.get('guide', 'remove it there')}")
        return {"status": "elsewhere"}
    lines = [f"  - {it['what']} at {it.get('where', '?')}: {_size(it.get('bytes'))}"
             + (f", about {it['monthly']} a month" if it.get("monthly") else "") for it in items]
    text = ("Retire the old side of this archive. This removes, for good:\n" + "\n".join(lines or ["  (nothing)"])
            + "\nThe archive itself lives on the new side. Remove these?")
    if not ask(text):
        say("nothing removed")
        return {"status": "declined"}
    try:
        out = ops.retire(items)
    except Exception as e:  # noqa: BLE001
        raise MoveError(f"retire stopped: {_safe(e)}; run it again to carry on") from None
    j.record_retired({"side": side, "removed": [it["what"] for it in items], **(out or {})})
    say(f"the old side of {deployment} is retired")
    return {"status": "retired", **(out or {})}
