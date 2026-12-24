"""The ONE reply a design gets: the contract's object, as the JSON text of the ordinary answer to the request.

`keys` holds one wrapped key per book the design made, each a `keygrants` envelope sealed to the requester alone. A
key that cannot be wrapped is left out and its book says why, so one bad key never hides the others."""
from __future__ import annotations

import json
from typing import Any

from . import acts
from .facts import channel_of
from .steps import Blocked, Look, follows_chain, place_name, stands


def _status(run: Any, op: str) -> dict:
    """`{status, why?}` of one change. A build: `done`, or `skipped` when it was all there before the design came to it (one it
    had `tried` counts as done: the answer was lost, and what was asked for is there). An undo: `undone`,
    `done` when it stays (with the reason), or `skipped` when nothing had been made."""
    steps = [s for s in run.job["steps"] if s["op"] == op]
    undo = [s for s in run.job.get("undo") or () if s["op"] == op]
    kept = next((s["why"] for s in undo if s.get("kept")), None)
    reached = any(s.get("tried") or s["state"] in ("done", "skipped", "needs_look") for s in steps) \
        or any(s.get("wrote") for s in undo)
    if run.job.get("undo") is not None:
        if kept:
            nothing = kept.startswith("nothing to undo") or kept == "it was never moved"
            return {"status": "skipped" if nothing else "done", "why": kept + _left(run, undo)}
        if not reached:
            return {"status": "skipped", "why": "the design was undone before it came to this"}
        moved = next((s for s in undo if s["do"] == "refile_namespace"), None)
        reg = moved and run.w.namespace(run.at(moved["at"]))
        if reg and reg["path"] != moved["path"]:
            back = channel_of(reg.get("parent_channel")) == (moved["to"] and run.at(moved["to"]))
            return {"status": "undone", "why": f"it is back where it was, which is {reg['path']} now" if back else
                    f"it was moved again since, and the ledger has it as {reg['path']} now"}
        return {"status": "undone" if undo else "done"}   # no undo steps: a seat that was there before the design
    if steps and all(s["state"] == "skipped" and not s.get("tried") for s in steps):
        return {"status": "skipped", "why": "it was there already"}
    return {"status": "done"}


def _moved_whole(run: Any, change: dict) -> dict:
    """`{status, why?, channel?}` of a namespace moved with its contents: many steps, one answer, read from the chain."""
    ids = {s["id"] for s in run.plan["steps"] if s.get("group") == change["group"]}
    steps = [s for s in run.job["steps"] if s["id"] in ids]
    new = {"channel": run.at({"made": f"{change['id']}/{change['channel']}"})} if run.job.get("undo") is None else {}
    if run.job.get("undo") is None:
        if all(s["state"] == "skipped" and not s.get("tried") for s in steps):
            return {"status": "skipped", "why": "it was there already", **new}
        return {"status": "done", **new}
    undo, old = [s for s in run.job["undo"] if s.get("group") == change["group"]], {"channel": change["channel"]}
    if not (any(s.get("tried") or s["state"] in ("done", "skipped", "needs_look") for s in steps)
            or any(s.get("wrote") for s in undo)):
        return {"status": "skipped", "why": "the design was undone before it came to this", **old}
    books = [s for s in run.plan["steps"] if s["id"] in ids and s["do"] == "place"]
    away = [s for s in books if run.client.channel_parent(run.at(s["at"])) != s["was"]]
    gone = [p["from"] for p, ns in ((p, next(s["at"]["channel"] for s in run.plan["steps"] if s["id"] in ids
                                             and s["do"] == "retire_namespace" and s["path"] == p["from"]))
                                    for p in change["paths"]) if not stands(run, ns)]
    if not away and not gone:
        both = next((s["why"] for s in undo if s.get("kept") and s["do"].startswith("drop_")
                     and not s["why"].startswith("nothing to undo")), None)
        return {"status": "undone", **old, **({"why": f"the new namespace stays as well: {both}"} if both else {})}
    why = next((s["why"] for s in undo if s.get("kept") and s["do"] in ("remark", "put_back") and s["why"] != "it was never moved"),
               "its old place is gone")
    try:
        new = {"channel": run.at({"made": f"{change['id']}/{change['channel']}"})}
    except (Blocked, Look):
        new = old
    said = f"{len(away)} of the {len(books)} books that went along were not moved back" if away else \
        f"{_old_name(run, change, gone[0])} was not put back"
    return {"status": "done", "why": f"{said}: {why}", **new}


def _may_see(run: Any, ns: int) -> bool:
    """May the requester still be told of namespace `ns`? They could when they asked, or the plan was refused. Since then their
    seat can be gone, or a seal can stand between it and `ns`."""
    who = run.request["requester"]
    if who == run.me:
        return True
    if run.w.rotated(who):
        return False
    for c in run.w.spine(ns):                          # nearest first: a seat under the seal counts, one above it does not
        if who in run.client.channel_actants(c) or who in run.client.channel_listeners(c):
            return True
        if run.client.is_sealed(c):
            return False
    return False


def _old_name(run: Any, change: dict, path: str) -> str:
    """An old namespace in words, by its path only for a requester who may see the new one."""
    old = next(s["at"]["channel"] for s in run.plan["steps"]
               if s.get("group") == change["group"] and s["do"] == "retire_namespace" and s["path"] == path)
    try:
        if old == change["channel"] or _may_see(run, run.at({"made": f"{change['id']}/{old}"})):
            return f"the old namespace {path}"
    except (Blocked, Look):
        pass
    return "an old namespace inside it"


def _folders(run: Any, change: dict) -> list:
    """`[{old_path, path, old_channel, channel}]` of the namespaces inside it that are new ones now, parents first. One is listed
    only when its new namespace stands and the old one does not: after an undo that kept something, too. `path` is where it is now."""
    olds = {s["path"]: s["at"]["channel"] for s in run.plan["steps"]
            if s.get("group") == change["group"] and s["do"] == "retire_namespace"}
    out = []
    for p in sorted(change["paths"], key=lambda p: (p["from"].count("/"), p["from"])):
        old = olds[p["from"]]
        if old == change["channel"]:
            continue
        try:
            new = run.at({"made": f"{change['id']}/{old}"})
        except (Blocked, Look):
            continue
        if run.w.namespace(new) is None or run.w.disagreement(new) is not None or stands(run, old) or not _may_see(run, new):
            continue
        out.append({"old_path": p["from"], "path": run.w.namespace(new)["path"], "old_channel": old, "channel": new})
    return out


def _left(run: Any, undo: list) -> str:
    """Where a moved thing that stays is now, on the chain and in the ledger, read again here."""
    row = next((s for s in undo if s["do"] == "refile_book"), None)
    if row is None or not follows_chain(run, row):
        return ""
    ch = run.at(row["at"])
    now, reg = run.client.channel_parent(ch), run.w.book(ch)
    if reg is None:
        return ""
    said, own = channel_of(reg.get("namespace_channel")), run.w.namespace(ch)
    out = f"; it was left where the chain has it ({place_name(run, now)}), and the ledger "
    if said == now and own is not None:                # a namespace has a record of its own beside its book's
        said = channel_of(own.get("parent_channel"))
    if said == now:
        return out + "says so"
    return out + f"has it somewhere else ({place_name(run, said)})" + (f": {row['why']}" if row.get("kept") else "")


def _barred(run: Any, op: str, channel: int) -> str:
    """Why the requester does not get the key of a book this design made, or "". The book must be recorded as this
    design's, still be where the design put it, and stand under a base the requester still has a seat over."""
    who, made = run.request["requester"], run.plan_step(op, "create")
    if run.w.rotated(who):
        return "its key is not sent: the requester's address was rotated"
    if not run.w.standing(who, run.plan["base"]["channel"])["role"]:
        return "its key is not sent: the requester no longer holds a seat over it"
    if not run.w.registrations(channel):               # `Run.at` checked that any record there is this design's own
        return "its key is not sent: the ledger does not have the book yet; ask for it with request_keys"
    try:
        if run.client.channel_parent(channel) != run.parent(made):
            return "its key is not sent: the book was moved since; ask for it with request_keys"
        run.same_places(made)
    except (Blocked, Look) as exc:
        return f"its key is not sent: {exc}"
    return ""


def build(run: Any) -> dict:
    plan, results, keys = run.plan, [], []
    undone = run.job.get("undo") is not None
    for change in plan["changes"]:
        op, made = change["id"], run.job["made"].get(change["id"]) or {}
        if change.get("group"):
            row = {"id": op, "op": change["op"], "path": change["path"], "old_path": change["old_path"],
                   "old_channel": change["channel"], **_moved_whole(run, change)}
            folders = _folders(run, change)
            results.append({**row, **({"folders": folders} if folders else {})})
            continue
        row = {"id": op, "op": change["op"], **_status(run, op)}
        if change.get("path"):
            row["path"] = change["path"]
        ch = change.get("channel") or made.get("channel")
        if ch:
            row["channel"] = int(ch)
        if made.get("channel"):
            try:
                row["channel"] = run.at({"made": op})        # checked: a record never points a key at another book
            except (Blocked, Look):
                if not undone:
                    raise
                row.pop("channel")                           # another design has it now: nothing here was made for good
                results.append({**row, "status": "skipped"})
                continue
            if not undone and not run.w.made_by(run.origin(op)):
                raise Blocked(f"what {op} made is not in the ledger")
            row["book_uuid"] = acts.book_id(run.client, row["channel"])
            if row["status"] == "undone" and change["op"] == "make_namespace" and \
                    not run.client.is_never_anchored(row["channel"]):
                row["why"] = "its own book holds records; they and its key are kept"
        if change["op"] == "make_book" and row["status"] in ("done", "skipped") and made.get("channel") \
                and run.request["requester"] != run.me and not (undone and row["status"] == "skipped"):
            try:
                barred = _barred(run, op, row["channel"])
                if barred:
                    row["why"] = barred
                    results.append(row)
                    continue
                keys.append({"book_uuid": row["book_uuid"], "channel": row["channel"],
                             "wrapped": run.wrap_keys.wrap_for(row["book_uuid"], run.request["requester"])})
            except Exception as exc:  # noqa: BLE001 — said for this one book; never the key, never the others
                row["why"] = f"its key could not be wrapped ({type(exc).__name__}); ask for it with request_keys"
        results.append(row)
    return {"design_digest": run.request["design_digest"], "status": "undone" if undone else "done",
            "results": results, "keys": keys}


def text(run: Any) -> str:
    """The reply as text, always said from what is there now. The job keeps a copy for the console to show; it is never
    read back."""
    run.job["reply"] = build(run)
    return json.dumps(run.job["reply"], sort_keys=True, separators=(",", ":"))
