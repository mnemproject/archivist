"""A design's JOB: which step is next, what happened to the last one, and what the custodian may do about it.

The record is plain JSON, holds no secret and is kept by the CALLER, who saves it after every call. It is a cursor and
nothing more: every fact a write rests on is read again, and what the runner trusts (this job's id, the
plan, where the chain stood, how far the design is) is in the custodian's ledger (`physical.design_mark`). A record one
call old does no harm. An older one never builds during an undo and never undoes an answered design; at worst it leaves an
empty channel unused, or an undo keeps a seat and says so. One exception, for a move with contents that takes no book along,
is in docs/design/design-namespaces-toolbox.md.

    planned -> running -> done            running -> paused | stopped -> running (resume) | undoing (undo) -> undone"""
from __future__ import annotations

from typing import Any, Optional

from .facts import op_refusal
from .plan import plan_digest
from .steps import ACTS, AGAIN, Blocked, InFlight, Keep, Look, RecordFirst, Run, Taken, design_leaf, follows_chain, \
    is_noted, may_go_on, not_there, note_is_open, place_name

VERSION = 2
STEP_STATES = ("todo", "done", "skipped", "failed", "needs_look")
JOB_STATES = ("planned", "running", "paused", "stopped", "done", "undoing", "undone")
ACTIONS = ("pause", "resume", "stop", "undo")
_SETTLED = ("done", "skipped")
_ADDED = ("state", "why", "wrote", "kept", "at_time", "unsure")
#: steps whose attempt is saved, in a call of its own, BEFORE the write: whether this job did it cannot be read afterwards
_TOLD_FIRST = ("create", "place", "seat", "unplace", "deliver_reply")
#: what an undo takes back only when this job did it: a row carries `ours` once a call saw its own write land
_WHOSE = ("place", "seat", "unplace")
#: writes that a retry can never double: each is pinned to the root it was made from, or keeps the key it already has
_PINNED = ("request_type", "claim", "begin", "undo_begin", "answer_begin", "over", "mint", "custody", "file_book", "file_namespace", "refile_book",
           "refile_namespace", "write_children", "retire_book", "retire_namespace", "drop_book", "drop_namespace",
           "reopen_book", "close_request", "note_hand", "close_note", "refile_project", "reopen_namespace")
#: the custodian's own way out of a namespace: never the requester's to allow, and done even when the rest is kept
_LEAVING = ("unseat_hand", "close_note")


class BadJob(ValueError):
    """The job record is not one this toolbox made, or was changed."""


def new(plan: dict, *, job_id: str, request_book: str, baseline: int, sealed_ok: bool = False) -> dict:
    """A job for an approved plan. `baseline` is the number of channels on the chain now: a lost `create` is looked for
    among the newer ones only. `sealed_ok`: a person approved the writes in sealed namespaces."""
    return {"v": VERSION, "id": job_id, "state": "running", "rev": 1, "plan": plan, "plan_digest": plan_digest(plan),
            "request_book": request_book, "baseline": int(baseline), "steps": [{"id": s["id"], "op": s["op"], "state": "todo"} for s in plan["steps"]],
            "sealed_ok": sealed_ok is True, "made": {}, "open_seats": [], "writes": 0}


def check(job: Any) -> None:
    """Refuse a record that is not whole. The plan inside must be the approved one, byte for byte."""
    if not isinstance(job, dict) or job.get("v") != VERSION or job.get("state") not in JOB_STATES:
        raise BadJob("that is not a design job of this version")
    if not isinstance(job.get("plan"), dict) or plan_digest(job["plan"]) != job.get("plan_digest"):
        raise BadJob("the job's plan is not the approved one")
    steps = job.get("steps")
    if not isinstance(steps, list) or [s.get("id") for s in steps] != [s["id"] for s in job["plan"]["steps"]] \
            or any(s.get("state") not in STEP_STATES for s in steps):
        raise BadJob("the job's steps do not match its plan")
    if not isinstance(job.get("made"), dict) or not isinstance(job.get("open_seats"), list) \
            or type(job.get("baseline")) is not int or not isinstance(job.get("id"), str) \
            or not isinstance(job.get("request_book"), str):
        raise BadJob("the job record is incomplete")
    if job.get("undo") is not None and _bare(job["undo"]) != _bare(undo_steps(job["plan"])):
        raise BadJob("the job's undo does not match its plan")


def _bare(rows: Any) -> list:
    """Undo rows without what running them adds: the rest is a function of the plan and must still be exactly that."""
    return [{k: v for k, v in u.items() if k not in _ADDED} for u in rows]


# ---- undo ------------------------------------------------------------------------------------------------------

def undo_steps(plan: dict) -> list:
    """The plan backwards: seats off, half-done retirements put back, moves back, made books and namespaces retired
    while empty, the lists brought in line, then the one reply. A function of the plan alone: each step reads what is
    really there, so it does not matter how far the build got or how old the job record is."""
    out: list = []

    def add(op: str, do: str, text: str, **fields: Any) -> None:
        out.append({"id": f"undo:{op}:{do}", "op": op, "do": do, "text": text, "undo": True, "state": "todo", **fields})

    def grouped(step: dict) -> dict:
        return {"group": step["group"]} if "group" in step else {}

    def back(step: dict) -> Optional[dict]:
        return None if step["was"] is None else {"channel": step["was"]}

    add("@request", "undo_begin", "Record in the ledger that this design is being undone")
    steps = list(reversed(plan["steps"]))
    for s in steps:
        if s["do"] == "seat" and not s["held"] and "copies" not in s:      # those stay until the books are back
            add(s["op"], "unseat", f"Undo: {s['text']}", at=s["at"], address=s["address"], tier=s["tier"])
    for s in steps:
        if s["do"] == "unplace" and "group" in s:      # finished or not: its books are to go back into it
            op, at, what = s["op"], s["at"], next(x for x in plan["steps"] if x["op"] == s["op"] and x["do"] == "retire_namespace")
            more = {"half": True, "whole": True, "path": what["path"], "by": "unmark" if s["was"] is None else "unplace",
                    "new": {"made": op.rsplit("/", 1)[0]}, "group": s["group"]}
            text = f"Undo: {what['text']}"
            add(op, "remark", text, at=at, to=back(s), **more)
            add(op, "put_back", text, at=at, to=back(s), empty=False, **more, **{"from": None})
            add(op, "unremark", text, at=at, to=back(s), group=s["group"])
            add(op, "reopen_book", text, at=at, **more)
            add(op, "reopen_namespace", text, at=at, **more)
        elif s["do"] == "unplace":
            op, at = s["op"], s["at"]
            add(op, "remark", "Undo a retirement that did not finish", at=at, half=True)
            add(op, "put_back", "Undo a retirement that did not finish", at=at, to=back(s), empty=False,
                half=True, **{"from": None})
            add(op, "reopen_book", "Undo a retirement that did not finish", at=at, half=True)
    for s in steps:
        if s["do"] == "place":
            op, at, old = s["op"], s["at"], back(s)
            role = next(x for x in plan["steps"] if x["op"] == op and x["do"] == "refile_book")["role"]
            add(op, "put_back", f"Undo: {s['text']}", at=at, to=old, empty=s["empty"], **grouped(s), **{"from": s["to"]})
            ns = next((x for x in plan["steps"] if x["op"] == op and x["do"] == "refile_namespace"), None)
            if ns is not None:
                add(op, "refile_namespace", f"Record it as {ns['old_path']} again", at=at, to=old, path=ns["old_path"])
            add(op, "refile_book", "Record it in its old place", at=at, to=old, role=role, **grouped(s))
    for s in steps:
        if s["do"] == "refile_project":
            add(s["op"], "refile_project", f"Undo: {s['text']}", project=s["project"], to=back(s), was=s["to"], **grouped(s))
    creates = [s for s in steps if s["do"] == "create"]
    kinds = {s["op"]: next(x for x in plan["steps"] if x["op"] == s["op"] and x["do"] == "file_book")["kind"]
             for s in creates}
    for s in creates:
        if kinds[s["op"]] == "book":
            at = {"made": s["op"]}
            add(s["op"], "drop_unplace", f"Undo: {s['text']}", at=at, kind="book")
            add(s["op"], "drop_book", f"Undo: {s['text']}", at=at, kind="book")
            add(s["op"], "drop_seat", "Take the custodian's own seat off the retired book", at=at)
    for s in plan["steps"]:
        if s["do"] in ("seat_hand", "write_children", "unseat_hand", "close_note") or s["do"] == "note_hand" and "in_undo" in s:
            extra = {**({"channels": s["channels"]} if "channels" in s else {}), **grouped(s)}
            add(s["op"], s["do"], s["text"], at=s["at"], **extra)
    for s in creates:
        if kinds[s["op"]] == "namespace":
            at = {"made": s["op"]}
            for do in ("drop_unplace", "drop_unmark", "drop_book", "drop_namespace"):
                add(s["op"], do, f"Undo: {s['text']}", at=at, kind="namespace", **grouped(s))
    for s in plan["steps"]:
        if s["do"] in ("deliver_reply", "over", "close_request"):
            add(s["op"], s["do"], "Record in the ledger that this design is undone" if s["do"] == "over" else s["text"])
    return out


# ---- the custodian's acts ----------------------------------------------------------------------------------------

def _rows(job: dict) -> list:
    return job["undo"] if job.get("undo") is not None else job["steps"]


def _waiting(job: dict) -> Optional[dict]:
    return next((s for s in _rows(job) if s["state"] not in _SETTLED), None)


def control(job: dict, action: Any, look: Any = None) -> Optional[str]:
    """Apply one act to the job in place. Returns why not, or None. It writes nothing anywhere else."""
    if action not in ACTIONS:
        return f"action must be one of {', '.join(ACTIONS)}"
    state, cur = job["state"], _waiting(job)
    if look is not None and action not in ("resume", "undo"):
        return "look goes with resume or undo"
    if action in ("pause", "stop"):
        if state not in ("running", "undoing"):
            return f"the job is {state}"
        job["state"] = "paused" if action == "pause" else "stopped"
        return None
    if state not in ("paused", "stopped"):
        return f"the job is {state}; {'pause it first' if state in ('running', 'undoing') else 'it is over'}"
    if action == "undo":
        if job.get("undo") is not None:
            return "the job is already being undone; resume it"
        if look == {"step": "@request:deliver_reply", "outcome": "not_landed"}:
            row = next((s for s in job["steps"] if s["id"] == look["step"]), None)
            if row is None:
                return "this design sends no reply"
            for k in ("tried", "unsure", "why"):       # said of the reply, whatever step the job stands at
                row.pop(k, None)
            if row["state"] == "needs_look":
                row["state"] = "todo"
            job["not_sent"], look = True, None
    if look is not None:
        why = _looked(job, cur, look)
        if why:
            return why
    if action == "undo" and not job.get("not_sent") and any(
            s.get("tried") or s["state"] in ("done", "skipped", "needs_look") for s in job["steps"]
            if s["id"] in ("@request:answer_begin", "@request:deliver_reply", "@request:over", "@request:close_request")):
        return ("the reply may already have been sent, so the design can no longer be undone (if you know that it was not, "
                "say so with look: step @request:deliver_reply, outcome not_landed)")
    if cur is not None and cur["state"] == "needs_look":
        return f"step {cur['id']} needs a look first: say whether it landed"
    if action == "undo":
        job["undo"], job["state"] = undo_steps(job["plan"]), "undoing"
        job.pop("reply", None)
    else:
        for s in _rows(job):
            if s["state"] not in _SETTLED:             # what is there is read back and skipped; the rest is done again
                s["state"] = "todo"
                s.pop("why", None)
        job["state"] = "undoing" if job.get("undo") is not None else "running"
        if job.get("undo") is None:
            job.pop("not_sent", None)                  # the build goes on, and may send it after all
    job.pop("why", None)
    return None


_KEPT_FROM_A_TRY = ("tried", "since", "ours", "lost", "said", "theirs")


def _whose(job: dict, cur: dict, look: dict) -> Optional[str]:
    """The answer to a question an undo asked, or a build about a channel it found: whose is it?"""
    do, landed = cur["do"] if "do" in cur else cur["id"].rsplit(":", 1)[1], look["outcome"] == "landed"
    rows = {s["id"]: s for s in job["steps"]}
    if do == "undo_begin":
        if landed:                                     # the requester was told it is done: it stays built
            job.pop("undo")
            for i in ("@request:answer_begin", "@request:deliver_reply"):
                if i in rows:
                    rows[i]["state"] = "done"
        else:
            job["not_sent"] = True
        return None
    if not isinstance(cur.get("unsure"), str):         # not about a new channel
        if do in ("unseat", "put_back", "remark", "reopen_book", "reopen_namespace"):
            if cur.get("half") and not landed:         # the ledger would call it a namespace in its old place
                return ("the retirement stopped half way, and the ledger has no record for such a namespace, so it cannot "
                        "stay like this: say landed, and it is put back, whoever took it out")
            row = rows[f"{cur['op']}:{'seat' if do == 'unseat' else cur.get('by', 'unplace') if cur.get('half') else 'place'}"]
            row.pop("tried", None)
            if landed:
                row["tried"] = row["ours"] = True
            elif do == "put_back":
                row["theirs"] = True                   # it stays, and the ledger records where the chain has it
            return None
        return None                                    # it is read again
    op = cur["unsure"]
    if landed:
        if type(look.get("channel")) is not int or look["channel"] <= 0:
            return "say which channel was made"
        job["made"][op] = {"channel": look["channel"], "named": True}
        return None
    job["made"].pop(op, None)                          # none of what was found is ours
    for s in job["steps"]:
        if s["op"] == op:
            if s["id"].endswith(":create") or (job.get("undo") is None and s is not cur):
                for k in _KEPT_FROM_A_TRY:
                    s.pop(k, None)
                s["state"] = "todo" if job.get("undo") is None else s["state"]
    return None


def _looked(job: dict, cur: Optional[dict], look: Any) -> Optional[str]:
    """The custodian says what they found. A channel they name is only a pointer: `Run.check_made` and the next step
    check it like any other."""
    if not isinstance(look, dict) or look.get("outcome") not in ("landed", "not_landed") \
            or set(look) - {"step", "outcome", "channel"}:
        return "look is {step, outcome: landed or not_landed, channel?}"
    if cur is None or look.get("step") != cur["id"]:
        return "that is not the step that needs a look"
    do = cur["id"].rsplit(":", 1)[1]
    if cur["state"] != "needs_look" and not (do == "deliver_reply" and job.get("undo") is None):
        return f"step {cur['id']} does not need a look"
    if cur.get("unsure"):
        why = _whose(job, cur, look)
        if why:
            return why
        cur.pop("unsure", None)
        cur["state"] = "todo"
    elif do == "create" and look["outcome"] == "landed":
        ch = look.get("channel")
        if type(ch) is not int or ch <= 0:
            return "say which channel was made"
        job["made"][cur["op"]] = {"channel": ch, "named": True}
        cur["state"] = "todo"                          # the step itself checks the channel, then goes on
    elif do == "deliver_reply" and look["outcome"] == "landed":
        cur["state"] = "done"
    elif "channel" in look:
        return "only a create step takes a channel"
    else:
        if do == "deliver_reply" and job.get("undo") is None:
            cur.pop("tried", None)
            job["not_sent"] = True
        elif do in _WHOSE:
            cur.pop("said", None)
            if look["outcome"] == "landed":
                cur["said"] = True                     # `advance` reads the chain before it believes this
        cur["state"] = "todo"                          # read back again; what is there is skipped, the rest is sent
    cur.pop("why", None)
    return None


# ---- one step ----------------------------------------------------------------------------------------------------

def _refused_outright(exc: BaseException) -> bool:
    """Did the chain, or our own checks, REFUSE the write? Then nothing is on its way. Anything else (a timeout, a
    dropped connection) may still land."""
    from mnembook.client import ApprovalDenied, ChainError, SeatRefused  # noqa: PLC0415
    if type(exc) is ChainError:
        return "did not emit" not in str(exc)          # that one landed; its receipt could not be used
    from content.databook import ChangedOnBothSides  # noqa: PLC0415
    from physical.design_mark import MarkRefused  # noqa: PLC0415
    from physical.namespace_book import AnchorRefused  # noqa: PLC0415
    return isinstance(exc, (ApprovalDenied, SeatRefused, AnchorRefused, ChangedOnBothSides, MarkRefused, Blocked, Keep))


def _authority(run: Run, step: dict) -> None:
    """The requester's standing, from the chain, before every step of a build. An undo and the custodian's own temporary
    seat are the custodian's acts."""
    if step.get("undo") or step["do"] in _LEAVING:
        return
    base = run.plan["base"]["channel"]
    standing = run.w.standing(run.request["requester"], base)
    op = next((c["op"] for c in run.plan["changes"] if c["id"] == step.get("group", step["op"])), "make_book")
    extra = {}
    if step["do"] == "seat":
        ch = run.at(step["at"])
        extra = {"tier": step["tier"], "on_base": ch == base, "sealed": run.w.sealed_over(ch)}
    why = op_refusal(standing, op, **extra)
    if why:
        raise Blocked(why)


def stray_seat(run: Run) -> Optional[dict]:
    """A temporary custodian seat an interrupted job left on, as the step that takes it off, or None. Asked of the chain
    for every seat the plan takes, so a job record saved before the seat still finds it. Once the ledger says the design is
    over, or when it never began, a seat with no open note of this job's is somebody's own."""
    if not run.own_mark.get("began"):
        return None
    working = run.job["state"] in ("paused", "stopped") and not run.over
    seated = [s for s in run.plan["steps"] if s["do"] == "unseat_hand"
              and (working or is_noted(run, s["op"]) and (run.job["open_seats"] or run.job["state"] in ("paused", "stopped")))]
    for s in seated:
        try:
            ch = run.at(s["at"])
        except (Blocked, Look):
            continue
        if run.me not in run.client.channel_actants(ch):
            continue
        if note_is_open(run, s) if is_noted(run, s["op"]) else working:
            return s
    return None


def stray_note(run: Run) -> Optional[dict]:
    """The step that closes the ledger's note of a temporary seat an interrupted job no longer holds, or None. Left open, it
    would cost the custodian a seat somebody gives it on purpose later."""
    if run.job["state"] not in ("paused", "stopped") or not run.own_mark.get("began"):
        return None
    for s in run.plan["steps"]:
        if s["do"] == "close_note" and not run.row(s["op"], "seat_hand").get("late"):   # else the seat may still land
            try:
                if note_is_open(run, s) and run.me not in run.client.channel_actants(run.at(s["at"])):
                    return s
            except (Blocked, Look):
                continue
    return None


def _group_of(job: dict, op: str) -> dict:
    return {s["id"].rsplit(":", 1)[1]: s for s in _rows(job) if s["op"] == op}


def _stop(job: dict, row: dict, state: str, why: str) -> None:
    row["state"], row["why"] = state, why
    job["state"], job["why"] = "stopped", f"{row['id']}: {why}"


def advance(run: Run) -> dict:
    """Do the next step. Answers `{"step", "state", "wrote", "why"?}`, or `{"idle": True}`. The job is changed in place.

    A write that raised is read back: there, it is `done`; provably not there, `failed`; and when neither can be said
    it is `needs_look`."""
    job = run.job
    if job["state"] not in ("running", "undoing"):
        s = stray_seat(run)
        note = stray_note(run) if s is None else None
        if note is not None:
            return _close_stray(run, note)
        if s is None:
            if not any(r["id"].endswith(":seat_hand") and r["state"] == "needs_look" for r in _rows(job)):
                job["open_seats"] = []                 # else the seat may still land: it stays on the record
            return {"idle": True}
        out = _take_off(run, s)
        return out
    row = _waiting(job)
    if row is None:
        _finish(job)
        return {"idle": True}
    undoing = job.get("undo") is not None
    step = row if undoing else next(s for s in run.plan["steps"] if s["id"] == row["id"])
    if run.over:
        out = _is_over(run, row, step)
        if out is not None:
            return out
    if undoing and step["do"] not in (*_LEAVING, "over", "unremark") and any(u["op"] == row["op"] and u.get("kept") for u in job["undo"]) \
            and not follows_chain(run, step):
        return _settle(run, row, "skipped", why="kept")
    holds, ready, write = ACTS[step["do"]]
    row["at_time"] = run.now
    try:
        if not run.over:                               # else only closing the request is left, which records it
            may_go_on(run, step)
            if undoing and not run.own_mark.get("began") and step["do"] not in ("undo_begin", "deliver_reply", "over"):
                raise Keep("nothing to undo: the design never began")
            if not (step["do"] == "over" and run.replied):      # the reply is out by then
                _authority(run, step)
        if step.get("half") and not step.get("whole") and run.w.namespace(run.at(step["at"])) is None:
            raise Keep("the retirement had finished, and a retirement is not undone")
        there = holds(run, step)
        if row.get("said") and not there:
            why = (f"you said that it landed, and the chain shows that it did not: {not_there(run, step)}. Say not_landed, "
                   "and it is sent again")
            row.pop("said")
            _stop(job, row, "needs_look", why)
            return {"step": row["id"], "state": "needs_look", "wrote": 0, "why": why}
        if row.pop("said", None):
            row["ours"] = True
        if there and follows_chain(run, step):
            return _settle(run, row, "skipped", why=f"left where the chain has it ({place_name(run, run.place[0])}), and the "
                                                    "ledger has it there")
        if there:
            return _settle(run, row, "skipped", **({"why": "it is there, and this design had asked for it: the answer was lost"}
                                                   if row.get("tried") and not undoing else {}))
        if step["do"] == "write_children" and run.me not in run.client.channel_actants(run.at(step["at"])):
            hand = _group_of(job, row["op"]).get("seat_hand")
            if hand is not None:                       # the seat was taken off after this record was saved
                hand["state"] = "todo"
                return advance(run)
        if step["do"] == "seat_hand":
            note = _group_of(job, row["op"]).get("note_hand")
            if note is not None and not note_is_open(run, step) and not ACTS["note_hand"][0](run, step):     # another run used the seat, took it off and closed it
                note["state"] = "todo"
                return advance(run)
        if not step.get("undo"):
            run.same_places(step)
            run.same_seats(step)
        ready(run, step)
        if (step["do"] in _TOLD_FIRST or step.get("told")) and not undoing and not row.get("tried"):
            if step["do"] == "create":
                row["since"] = run.client.total_channels()
            row["tried"] = True
            return {"step": row["id"], "state": "todo", "wrote": 0, "why": "saved before it is tried; the next call does it"}
    except RecordFirst:                                # it was moved between the two records: the namespace's goes again
        _group_of(job, row["op"])["refile_namespace"]["state"] = "todo"
        return advance(run)
    except Taken as exc:
        filed = run.row(row["op"], "file_book")
        if undoing or step["do"] == "create" or filed.get("state") in (None, *_SETTLED):
            _stop(job, row, "failed", str(exc))
            return {"step": row["id"], "state": "failed", "wrote": 0, "why": str(exc)}
        job["made"].pop(row["op"], None)               # another design recorded it first: make one of our own
        for r in job["steps"]:
            if r["op"] == row["op"]:
                r["state"] = "todo"
                for k in (*_KEPT_FROM_A_TRY, "why"):
                    r.pop(k, None)
        return {"step": row["id"], "state": "todo", "wrote": 0, "why": f"{exc}; this design makes its own"}
    except Keep as exc:
        row["kept"] = True
        return _settle(run, row, "skipped", why=str(exc))
    except Look as exc:
        row["unsure"] = exc.op or True
        _stop(job, row, "needs_look", str(exc))
        return {"step": row["id"], "state": "needs_look", "wrote": 0, "why": str(exc)}
    except Exception as exc:  # noqa: BLE001 — nothing was written: say why and stop
        why = str(exc) if isinstance(exc, (Blocked, InFlight)) else f"could not check it ({type(exc).__name__}: {exc})"
        _stop(job, row, "failed", why)
        return {"step": row["id"], "state": "failed", "wrote": 0, "why": why}
    try:
        n = write(run, step)
        if n is AGAIN:
            job["writes"] += 1
            return {"step": row["id"], "state": "todo", "wrote": 1, "why": "the request book's record type came first"}
        if (step["do"] in _WHOSE or step.get("told")) and not undoing:
            row["ours"] = True
        left = {"why": f"left where the chain has it ({place_name(run, run.place[0])}), and recorded there"} \
            if follows_chain(run, step) else {}
        return _settle(run, row, "done", wrote=1 if n is None or type(n) is not int else n, **left)
    except Exception as exc:  # noqa: BLE001 — the outcome is read back, never guessed
        return _read_back(run, row, step, holds, exc)


def _is_over(run: Run, row: dict, step: dict) -> Optional[dict]:
    """The ledger says this design is done, or undone, for good. Whatever record is sent, only closing the request is left:
    everything else is settled without asking what is there now. None: go on (it is that last step)."""
    job, undoing = run.job, run.job.get("undo") is not None
    if undoing and run.stage == "done":
        job.pop("undo")
        job["state"] = "stopped"
        job["why"] = why = ("this design was answered already as done, so it can no longer be undone. A resume closes its "
                            "request")
        return {"step": row["id"], "state": "failed", "wrote": 0, "why": why}
    if not undoing and run.stage == "undone":
        why = "this design was undone, and this record is from before that"
        _stop(job, row, "failed", why)
        return {"step": row["id"], "state": "failed", "wrote": 0, "why": why}
    if step["do"] == "close_request":
        return None
    if step["do"] == "create":                         # an old record does not know yet what was made
        try:
            run.find(step["op"])
        except (Blocked, Look):
            pass
    # `done`: an old record that only closes the request then says what the reply said
    return _settle(run, row, "done" if run.stage == "done" else "skipped", why="the design is over")


def _may_be_late(run: Run, step: dict) -> None:
    """The seat was asked for and may still land: said on the build's own row, where its note's steps look. An undo's seat
    counts when it goes with a note."""
    if not step.get("undo") or is_noted(run, step["op"]):
        run.row(step["op"], "seat_hand")["late"] = True


def _read_back(run: Run, row: dict, step: dict, holds: Any, exc: Exception) -> dict:
    said = f"{type(exc).__name__}: {exc}" if not isinstance(exc, (Blocked, Look, Keep)) else str(exc)
    try:
        if isinstance(exc, Look):
            raise exc
        for book in (run.request_book, run.custody):   # a failed commit leaves its unsent leaves in the open book
            if book is not None:
                book.roll_back_to_anchored()
        run._landed = False                            # this call sent one itself since it last asked
        run.w.reload()
        run.read_mark()
        if step["do"] in ("claim", "close_request"):
            run.leaf = design_leaf(run.request_book, run.request)
        landed = holds(run, step)
    except Exception as unread:  # noqa: BLE001
        if step["do"] == "seat_hand" and not _refused_outright(exc):
            _may_be_late(run, step)
        why = str(unread) if isinstance(unread, Look) else f"{said}; and it could not be read back ({unread})"
        _stop(run.job, row, "needs_look", why)
        return {"step": row["id"], "state": "needs_look", "wrote": 0, "why": why}
    refused = _refused_outright(exc)
    if step["do"] == "seat_hand" and not landed and not refused:
        _may_be_late(run, step)
    if (step["do"] in _WHOSE or step.get("told")) and not step.get("undo"):
        if landed and not refused:
            row["ours"] = True
        elif refused and not row.get("lost"):          # nothing of ours is on its way: one found later is not ours
            row.pop("tried", None)
        elif not landed:
            row["lost"] = True
    if landed and refused:                             # there all the same, and nothing of ours went out
        return _settle(run, row, "done", why=f"somebody else did this meanwhile ({said})")
    if landed:
        return _settle(run, row, "done", wrote=step.get("writes", 1), why=f"the answer was lost ({said}), but it landed")
    if step["do"] not in _PINNED and not refused:
        why = f"{said}; it is not there yet, but it may still land. Look again before going on"
        _stop(run.job, row, "needs_look", why)
        return {"step": row["id"], "state": "needs_look", "wrote": 0, "why": why}
    _stop(run.job, row, "failed", said)
    return {"step": row["id"], "state": "failed", "wrote": 0, "why": said}


def _settle(run: Run, row: dict, state: str, *, wrote: int = 0, why: Optional[str] = None) -> dict:
    job = run.job
    row["state"], row["wrote"] = state, wrote
    row.pop("unsure", None)
    if why:
        row["why"] = why
    job["writes"] += wrote
    if _waiting(job) is None:
        _finish(job)
    return {"step": row["id"], "state": state, "wrote": wrote, **({"why": why} if why else {})}


def _finish(job: dict) -> None:
    job["state"] = "undone" if job.get("undo") is not None else "done"
    job.pop("why", None)


def _take_off(run: Run, step: dict) -> dict:
    """Take a temporary seat off outside the run. The job goes back to before the seat when its one write is still to
    come, so a Resume takes the seat again."""
    job, ch = run.job, run.at(step["at"])
    try:
        run.client.remove_actant(ch, run.me, signer=run.signer)
    except Exception as exc:  # noqa: BLE001 — read back; still on: say so, and the next call tries again
        if run.me in run.client.channel_actants(ch):
            job["open_seats"] = sorted({*job["open_seats"], ch})
            return {"step": step["id"], "state": "failed", "wrote": 0,
                    "why": f"the custodian is still seated on channel {ch}: {exc}"}
    job["open_seats"] = [c for c in job["open_seats"] if c != ch]
    job["writes"] += 1
    run.row(step["op"], "seat_hand").pop("late", None)  # it did land, and it is off again
    by = _group_of(job, step["op"])
    if by["write_children"]["state"] in _SETTLED:
        by["unseat_hand"]["state"] = "done"
        by["unseat_hand"].pop("why", None)
        if job.get("undo") is None and _waiting(job) is None:
            _finish(job)
    elif by["seat_hand"]["state"] in _SETTLED:
        by["seat_hand"]["state"] = "todo"
    return {"step": step["id"], "state": "done", "wrote": 1}


def _close_stray(run: Run, step: dict) -> dict:
    """Close the note of a seat that is gone, outside the run. A Resume notes it again when the seat is still to come."""
    job = run.job
    try:
        ACTS["close_note"][2](run, step)
    except Exception as exc:  # noqa: BLE001 — pinned to the ledger it was read from: the next call tries again
        return {"step": step["id"], "state": "failed", "wrote": 0, "why": f"the note of the seat could not be closed: {exc}"}
    job["writes"] += 1
    by = _group_of(job, step["op"])
    if by["write_children"]["state"] in _SETTLED:
        by["close_note"]["state"] = "done"
        by["close_note"].pop("why", None)
    elif "note_hand" in by:
        by["note_hand"]["state"] = "todo"
    return {"step": step["id"], "state": "done", "wrote": 1}


__all__ = ["new", "check", "control", "advance", "stray_seat", "undo_steps", "BadJob"]
