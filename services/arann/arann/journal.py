"""The move journal: what a move agreed to do, and how far it got (A8, docs/arann-move-build-plan.md §3.1).

One file per move, `$ARANN_HOME/<dep>/arann/moves/<move-id>/journal.json`. It holds:

  agreement   what the person said yes to: the deployment, the direction, the old side and the new side
              (`MovePlan.agreement()`). Its fingerprint is how a resumed move knows it is still the move
              the person agreed to. It holds no step list and nothing that a step itself changes (such as
              whether the new side has a manifest yet), so running a step never makes the move "different".
  plan        the steps, fixed when the move was created. A resumed move runs THESE steps, read back from
              the journal, never a plan rebuilt from the machine as it is now.
  steps       for each step: its state, times, evidence (what it checked), error, and what it is asking.

It never holds a key, a word or a token: every write is scanned (`keyscan.scan_value`) and refused if it
would.

    pending ──▶ running ──▶ done
                  │  ▲
                  ▼  │ (the person said yes)
           waiting-for-word
         (running or waiting) ──▶ failed ──▶ running (on resume)

A move is open until it is `verified` (every step done) or `abandoned`. A step starts only after every
step before it is done; a `done` step never changes again.

ONE WRITER. Every change takes an exclusive lock on `moves/.lock`, re-reads the journal from disk, and
refuses if another arann changed it since this one read it (the `rev` counter). Creating a move takes the
same lock, so "at most one open move" holds between processes too.

Every write is atomic: the whole new journal goes to a temp file in the same folder (every byte written,
then flushed to disk), then replaces the old one with a rename; on any error the temp file is removed. A
kill at any moment leaves either the old journal or the new one, never a mix.
"""
from __future__ import annotations

import contextlib
import copy
import datetime
import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from . import keyscan

FORMAT = "arann-move-journal/2"
STATES = ("pending", "running", "waiting-for-word", "done", "failed")
CLOSED = ("verified", "abandoned")
_MOVE_ID = re.compile(r"^\d{8}T\d{6}Z-[a-z0-9-]{1,40}-[0-9a-f]{6}$")


class JournalError(RuntimeError):
    """The journal cannot do what was asked; the message says why and the way out."""


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def fingerprint(value: Any) -> str:
    """sha256 over canonical JSON: the same value always gives the same fingerprint."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def moves_dir(data: Path) -> Path:
    return Path(data) / "moves"


def new_move_id(direction: str) -> str:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{direction}-{secrets.token_hex(3)}"


@contextlib.contextmanager
def _locked(data: Path):
    """An exclusive lock over this deployment's moves (blocks until the other arann is done)."""
    import fcntl
    d = moves_dir(data)
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                        # closing releases the lock


def _write_atomic(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    data = (json.dumps(body, indent=2, sort_keys=True) + "\n").encode()
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            view = memoryview(data)
            while view:                     # write(2) may write less than asked (a full disk): loop
                n = os.write(fd, view)
                if n <= 0:
                    raise OSError("the journal could not be written in full")
                view = view[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.path.getsize(tmp) != len(data):
            raise OSError("the journal's temp file is not the size written")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):      # the rename itself survives a power cut once the folder is synced
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def _check_body(body: Any, where: str) -> dict:
    if not isinstance(body, dict) or body.get("format") != FORMAT:
        raise JournalError(f"{where} is not a move journal ({FORMAT})")
    for key in ("move_id", "status", "agreement", "agreement_fingerprint", "plan", "plan_fingerprint", "steps",
                "rev"):
        if key not in body:
            raise JournalError(f"{where}: the journal has no {key!r}")
    if fingerprint(body["agreement"]) != body["agreement_fingerprint"]:
        raise JournalError(f"{where}: the agreement inside the journal no longer matches its fingerprint")
    if fingerprint(body["plan"]) != body["plan_fingerprint"]:
        raise JournalError(f"{where}: the steps inside the journal no longer match their fingerprint")
    steps = body["steps"]
    names = [s.get("name") for s in body["plan"].get("steps") or []]
    if set(names) != set(steps) or any(steps[n].get("state") not in STATES for n in names):
        raise JournalError(f"{where}: the journal's steps do not match its plan")
    return body


@dataclass
class Journal:
    path: Path
    body: dict

    # ---- reading -----------------------------------------------------------------------------------

    @property
    def data(self) -> Path:
        return self.path.parent.parent.parent

    @property
    def move_id(self) -> str:
        return self.body["move_id"]

    @property
    def status(self) -> str:
        return self.body["status"]

    @property
    def is_open(self) -> bool:
        return self.status not in CLOSED

    @property
    def agreement_fingerprint(self) -> str:
        return self.body["agreement_fingerprint"]

    @property
    def steps(self) -> list[dict]:
        """The agreed steps, as fixed when the move was created."""
        return [dict(s) for s in self.body["plan"]["steps"]]

    def step_names(self) -> list[str]:
        return [s["name"] for s in self.body["plan"]["steps"]]

    def state(self, step: str) -> str:
        return self._step(step)["state"]

    def evidence(self, step: str) -> dict:
        return dict(self._step(step).get("evidence") or {})

    def next_step(self) -> Optional[str]:
        """The first step that is not done; None when every step is done."""
        for name in self.step_names():
            if self.state(name) != "done":
                return name
        return None

    def _step(self, step: str) -> dict:
        try:
            return self.body["steps"][step]
        except KeyError:
            raise JournalError(f"this move has no step {step!r}") from None

    # ---- changing ----------------------------------------------------------------------------------

    def _change(self, edit) -> None:
        """Apply `edit(body)` to a copy of the journal AS IT IS ON DISK, under the lock, and adopt it only
        once written. Refused if another arann changed the journal since this one read it."""
        with _locked(self.data):
            disk = _check_body(_read(self.path), str(self.path))
            if disk["rev"] != self.body["rev"]:
                raise JournalError(f"move {self.move_id} was changed by another arann since this one read it; "
                                   f"run the command again")
            body = copy.deepcopy(disk)
            edit(body)
            found = keyscan.scan_value(body)
            if found:
                # a bug in a step, never the person's doing: refuse loudly and write nothing
                raise JournalError("refusing to write the journal: it would hold key material at "
                                   + "; ".join(str(f) for f in found))
            body["rev"] = disk["rev"] + 1
            body["updated"] = _now()
            _write_atomic(self.path, body)
            self.body = body

    def _require_open(self) -> None:
        if not self.is_open:
            raise JournalError(f"move {self.move_id} is {self.status}; it cannot change")

    def start(self, step: str) -> None:
        self._require_open()
        state = self.state(step)
        if state == "done":
            raise JournalError(f"step {step!r} is already done")
        earlier = self.step_names()[: self.step_names().index(step)]
        undone = [n for n in earlier if self.state(n) != "done"]
        if undone:
            raise JournalError(f"step {step!r} cannot start before {', '.join(undone)}")

        def edit(b):
            s = b["steps"][step]
            s.update(state="running", started=_now(), error=None, asking=None)
        self._change(edit)

    def wait_for_word(self, step: str, asking: str) -> None:
        """The running step is ready and needs the person's yes (a chain write, or the switch-over)."""
        self._require_open()
        if self.state(step) != "running":
            raise JournalError(f"step {step!r} is {self.state(step)}; only a running step waits for a word")
        self._change(lambda b: b["steps"][step].update(state="waiting-for-word", asking=asking))

    def finish(self, step: str, evidence: Optional[dict] = None) -> None:
        self._require_open()
        if self.state(step) not in ("running", "waiting-for-word"):
            raise JournalError(f"step {step!r} is {self.state(step)}, not running")
        names = self.step_names()

        def edit(b):
            b["steps"][step].update(state="done", finished=_now(), evidence=evidence or {}, asking=None)
            if all(b["steps"][n]["state"] == "done" for n in names):
                b["status"] = "verified"    # the last step done closes the move, in the same write
        self._change(edit)

    def progress(self, step: str, evidence: dict) -> None:
        """Save part of a running step's evidence (a part of the switch-over that ended), merged into what
        it already holds, so a killed step resumes past the parts already done."""
        self._require_open()
        if self.state(step) not in ("running", "waiting-for-word"):
            raise JournalError(f"step {step!r} is {self.state(step)}, not running")
        self._change(lambda b: b["steps"][step].update(
            evidence={**(b["steps"][step].get("evidence") or {}), **evidence}))

    @property
    def abandoning(self) -> bool:
        return bool(self.body.get("abandoning"))

    def mark_abandoning(self) -> None:
        """`arann move --abandon` has begun undoing the new side: from here the move is only ever finished
        by `--abandon` (run again, it carries on), never run on."""
        self._require_open()
        if not self.abandoning:
            self._change(lambda b: b.update(abandoning=_now()))

    @property
    def retired(self) -> Optional[dict]:
        return self.body.get("retired")

    def record_retired(self, evidence: dict) -> None:
        """The old side was removed (`arann retire`). Only a VERIFIED move can be retired, and only once."""
        if self.status != "verified":
            raise JournalError(f"move {self.move_id} is {self.status}; only a verified move can be retired")
        if self.retired:
            raise JournalError(f"move {self.move_id}'s old side was already retired")
        self._change(lambda b: b.update(retired={**evidence, "at": _now()}))

    def fail(self, step: str, error: str) -> None:
        self._require_open()
        if self.state(step) not in ("running", "waiting-for-word"):
            raise JournalError(f"step {step!r} is {self.state(step)}; only a running step can fail")
        self._change(lambda b: b["steps"][step].update(state="failed", error=str(error)[:2000], asking=None))

    def abandon(self) -> None:
        self._require_open()
        self._change(lambda b: b.update(status="abandoned"))


def _read(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise JournalError(f"cannot read the journal {path}: {e}") from None


def create(data: Path, *, direction: str, agreement: dict, plan: dict, move_id: Optional[str] = None) -> Journal:
    """Start a journal for an agreed move. Refused while another move of this deployment is open."""
    move_id = move_id or new_move_id(direction)
    if not _MOVE_ID.match(move_id):
        raise JournalError(f"not a move id: {move_id!r}")
    steps = plan.get("steps") or []
    names = [s.get("name") for s in steps]
    if not names or any(not isinstance(n, str) or not n for n in names) or len(set(names)) != len(names):
        raise JournalError("a plan needs steps with unique names")
    now = _now()
    body = {"format": FORMAT, "move_id": move_id, "direction": direction, "status": "open", "rev": 1,
            "agreement": agreement, "agreement_fingerprint": fingerprint(agreement),
            "plan": plan, "plan_fingerprint": fingerprint(plan), "created": now, "updated": now,
            "steps": {n: {"state": "pending", "started": None, "finished": None, "evidence": {},
                          "error": None, "asking": None} for n in names}}
    found = keyscan.scan_value(body)
    if found:
        raise JournalError("refusing to write the journal: it would hold key material at "
                           + "; ".join(str(f) for f in found))
    with _locked(data):
        current = open_move(data)
        if current is not None:
            raise JournalError(f"move {current.move_id} is still open; continue it with `arann move`, or stop "
                               f"it with `arann move --abandon`")
        path = moves_dir(data) / move_id / "journal.json"
        if path.exists():
            raise JournalError(f"{path} already exists")
        _write_atomic(path, body)
    return Journal(path=path, body=body)


def load(path: Path) -> Journal:
    return Journal(path=Path(path), body=_check_body(_read(path), str(path)))


def journals(data: Path) -> Iterable[Journal]:
    root = moves_dir(data)
    if not root.is_dir():
        return []
    out = []
    for d in sorted(root.iterdir()):
        p = d / "journal.json"
        if d.is_dir() and _MOVE_ID.match(d.name) and p.is_file():
            out.append(load(p))
    return out


def open_move(data: Path) -> Optional[Journal]:
    """The deployment's open move, if any. Two open moves is a state arann never makes; it is refused."""
    found = [j for j in journals(data) if j.is_open]
    if len(found) > 1:
        raise JournalError(f"more than one open move: {', '.join(j.move_id for j in found)} — abandon all but one")
    return found[0] if found else None


def require_same_agreement(j: Journal, agreement: dict) -> None:
    if fingerprint(agreement) != j.agreement_fingerprint:
        raise JournalError(f"move {j.move_id} was agreed with different sides or a different direction; "
                           f"continue it with the arguments it was agreed with, or stop it with "
                           f"`arann move --abandon`")
