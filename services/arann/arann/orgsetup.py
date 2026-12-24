"""The organization at setup: `arann org plan|apply`, and the offer `arann begin` ends with.

An archive is an organization whose org chart is its namespace tree. Setup OFFERS the org root (and, by template, a few
namespaces below it) and makes them only on the person's yes. The logic is the toolbox's (`custodian_toolbox.org.founding`,
`templates`, and the planner `plan.py`); this module is arann's half: the `call(tool, params)` the planner needs, which
here is the archive's local toolbox over HTTP (`POST /runs`, the same hand the archivist console uses), and the way the
plan is shown and the yes is taken.

Step 7 (the organization) calls `list_namespaces` (read; the tree is walked, archived ones too), `create_namespace` (a
dry run for the plan, the real act on the yes) and `activate_namespace` (an archived namespace offered for activation).
Step 8 (the first people) calls `person_add` (`directory_add_person`: a pending person with a name and an email, granted
nothing; a dry run, then the act) and `invite` (`create_invite` with the custodian's grants, `namespaces`, and
`attach_handle`; no dry run of its own, since it mints a link at the intake, so the plan shows it as planned and the act
files it), and reads `invites` so a person who already has an open invite is not given a second
link. Every write is the custodian's: a real apply needs the wallet or `arann sign` answering; with nobody there the
toolbox says so at once and nothing is made.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, MutableMapping, Optional

from custodian_toolbox.org import founding, templates

DEFAULT_TIMEOUT = 900.0


class OrgError(RuntimeError):
    """The toolbox could not answer what setup asked (stopped, a ledger it cannot read)."""


class OrgTimeout(OrgError):
    """A run the toolbox accepted is still waiting (nobody signed, or the answer is slow): it may yet finish."""


def request_uuid(deployment: str, path: str, owner: str = "") -> str:
    """One namespace, one act: the same deployment and path always name the same request, so a re-run adopts what an
    interrupted run made and never makes a second channel. A folder made FOR A PERSON (N3) adds that person's `owner` key, so
    the request, and what is stamped on the namespace, says whose it is: another person's never matches."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"mnem-org-setup:{deployment}:{path}" + (f":{owner}" if owner else "")))


class FileMap(MutableMapping):
    """A small dict kept in a JSON file (0600), so a second process finds what the first left. Reads fresh each time."""

    def __init__(self, path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(d))
        os.replace(tmp, self.path)

    def __getitem__(self, k):
        return self._load()[k]

    def __setitem__(self, k, v):
        d = self._load()
        d[k] = v
        self._save(d)

    def __delitem__(self, k):
        d = self._load()
        del d[k]
        self._save(d)

    def __iter__(self):
        return iter(self._load())

    def __len__(self):
        return len(self._load())


@contextlib.contextmanager
def apply_lock(directory, what: str = "organization") -> Iterator[None]:
    """One org apply (the organization's or the people's) at a time per archive: an exclusive, non-blocking flock on
    `<directory>/org-apply.lock`, held for the whole apply (plan, check and acts). A second one is refused at once, with
    nothing done, instead of both signing the same acts. The kernel lets go of the lock when its holder dies."""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / "org-apply.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OrgError(f"another {what} apply is running for this archive; nothing was done. Wait for it to finish, "
                           "then plan again (what it makes shows as already there)") from None
        yield
    finally:
        os.close(fd)                                    # closing the descriptor releases the flock


def make_call(http: Callable, deployment: str, *, timeout: float = DEFAULT_TIMEOUT, poll: float = 0.5,
              sleep: Callable = time.sleep, clock: Callable = time.monotonic,
              invite_hours: float = 168.0, pending: Optional[MutableMapping] = None) -> Callable[[str, dict], dict]:
    """`call(tool, params)` over the toolbox's `/runs`. `http(method, path, body=None, timeout=…)` answers `(code, json)`.
    `pending` (`{attach_handle: run id}`, a `FileMap` in the CLI) remembers an invite run until its answer is in hand:
    an invite mints a link at the intake, so a run that timed out or whose answer was lost is LOOKED UP the next time,
    never started again."""
    pending = {} if pending is None else pending
    given: set = set()                                   # invite handles whose link this process holds, not yet handed over

    def wait(tool: str, rid: str) -> dict:
        deadline = clock() + timeout
        while True:
            code, st = http("GET", f"/runs/{rid}")
            if code != 200 or not isinstance(st, dict):
                raise OrgError(f"the toolbox lost track of {tool} ({code})")
            if st.get("state") == "done":
                return st.get("result") if isinstance(st.get("result"), dict) else {}
            if st.get("state") == "parked" and tool == "invite":
                # parked may resume once signed: it is not a failure, and a second invite must not be started over it
                raise OrgTimeout("invite is parked, waiting to be signed")
            if st.get("state") in ("failed", "parked"):
                return {"status": "failed", "reason": str(st.get("error") or st.get("state"))}
            if clock() >= deadline:
                raise OrgTimeout(f"{tool} is still waiting after {int(timeout)} s (is the wallet or `arann sign` answering?)")
            sleep(poll)

    def run(tool: str, params: dict, remember: Optional[str] = None) -> dict:
        code, out = http("POST", "/runs", {"tool": tool, "params": params})
        if code != 200 or not isinstance(out, dict) or "id" not in out:
            raise OrgError(f"the toolbox would not start {tool} ({code}: {out})")
        if remember:
            pending[remember] = out["id"]                 # before the wait: a timeout must leave the trail
        res = wait(tool, out["id"])
        return res                                       # kept: `release` drops it once the link is handed over

    def known_run(rid: str) -> bool:
        code, st = http("GET", f"/runs/{rid}")
        if code not in (200, 404):                       # only a 404 means the toolbox forgot it; a busy one is not that
            raise OrgError(f"the toolbox could not say whether the earlier run {rid} is still there ({code}); this step "
                           "was not started, but steps before it in this apply may already be done: plan again to see what is")
        return code == 200 and isinstance(st, dict)

    def invite(params: dict) -> dict:
        handle = params.get("attach_handle")
        who = params.get("first_name") or "the person"
        rid = pending.get(handle) if handle else None
        try:
            if rid and known_run(rid):                   # an earlier run for this person: look it up, never mint again
                out = wait("invite", rid)
                if out.get("status") not in ("failed", "routed", "refused"):
                    given.add(handle)
                    return {"status": "done", **out, "recovered": True}
                pending.pop(handle, None)                # it ended without a link: nothing to keep
            elif rid and handle:
                pending.pop(handle, None)                # the toolbox restarted and forgot it: the invite list tells the rest
            out = run("invite", {k: params.get(k) for k in ("first_name", "last_name", "email", "namespaces", "attach_handle")
                                 } | {"hours": invite_hours}, remember=handle)
        except OrgTimeout as e:
            return {"status": "failed", "reason": f"{e}. The invite for {who} is not lost and no second link was made: "
                    "run the same command again and it picks the earlier one up"}
        if out.get("status") in ("failed", "routed", "refused"):
            if handle:
                pending.pop(handle, None)                # no link was made: nothing to keep
            return out
        if handle:
            given.add(handle)
        return {"status": "done", **out}

    def release() -> None:
        """Call once the links this process returned are handed over (printed): only then is the trail dropped, so a crash
        between the answer and the hand-over leaves the run to be looked up and the link recovered."""
        for h in list(given):
            pending.pop(h, None)
        given.clear()

    def tree() -> list:
        rows, seen, level = [], set(), [None]
        while level:
            parent = level.pop()
            # archived ones too: they still hold their path, so the plan must see them as there
            out = run("list_namespaces", {"include_archived": True, **({} if parent is None else {"parent_channel": parent})})
            if out.get("status") in ("routed", "failed", "refused") or "namespaces" not in out:
                raise OrgError("the namespaces could not be read: " + str(out.get("reason") or out.get("status") or "no answer"))
            for n in out["namespaces"]:
                if n["path"] not in seen:
                    seen.add(n["path"])
                    rows.append({"path": n["path"], "channel_id": n.get("channel_id"),
                                 "lifecycle": n.get("lifecycle") or "active",
                                 **({"origin_request": n["origin_request"]} if n.get("origin_request") else {})})
                    level.append(n["channel_id"])
        return rows

    def call(tool: str, params: dict) -> dict:
        if tool == "list_namespace_seats":
            return {"namespaces": tree()}
        if tool == "create_namespace":
            params = dict(params)
            owner = params.pop("owner", "")
            out = run(tool, {**params, "request_uuid": request_uuid(deployment, params["path"], owner)})
            if params.get("dry_run") and out.get("status") == "done":
                # a toolbox older than this change ignores dry_run and has just MADE the namespace: stop, say so
                raise OrgError("the toolbox ran a dry run as a real act (it is older than this arann): restart it with "
                               f"`arann up {deployment}` after `arann init {deployment} --refresh`, and look at the namespaces")
            return out
        if tool == "file_namespace_request":
            # N1: the namespace is FILED for the person's console click (the toolbox's `prepare_namespace`); `exists`
            # is answered here from the tree, so a namespace the click already made is never filed again
            if any(n["path"] == params["path"] for n in tree()):
                return {"status": "exists"}
            params = dict(params)
            owner = params.pop("owner", "")
            return run("prepare_namespace", {**params, "request_uuid": request_uuid(deployment, params["path"], owner)})
        if tool == "namespace_request":
            # N3: has the setup's own request for this folder been carried out? (a resume after the click)
            # the namespace's own stamp counts (the hand makes a folder directly, with no request in the book), then the book
            rid = request_uuid(deployment, params["path"], params.get("owner", ""))
            try:                                       # the stamp, read through `list_namespaces` (the local toolbox serves it)
                if any(n["path"] == params["path"] and n.get("origin_request") == rid for n in tree()):
                    return {"status": "done", "request_uuid": rid}
            except OrgError:
                pass                                   # cannot read the stamp: the request book below is asked, then
            return run("namespace_request", {"request_uuid": rid})
        if tool == "open_namespace_requests":
            # the folders filed for a click and not made yet, so two people planned before either folder exists cannot both
            # take the same name: the book's open `create_namespace` requests. The setup files them in the SHARED request
            # book, which must answer. An operator's own book that cannot be read (`unread`) does not stop the plan: a name
            # asked for there and made first is refused as taken at the create, and one broken book must not block everyone
            out = run("requests", {})
            if not isinstance(out.get("requests"), list):          # a failed or routed run: FAIL, never read it as "none filed"
                raise OrgError("the open requests could not be read: " + str(out.get("reason") or out.get("status") or "no answer"))
            return {"requests": [{"uuid": r.get("uuid"), "kind": r.get("kind"), "status": r.get("status"), "target": r.get("target")}
                                 for r in (out.get("requests") or []) if isinstance(r, dict) and r.get("kind") == "create_namespace"]}
        if tool == "activate":
            return run("activate_namespace", {"path": params["path"], "reason": params.get("reason")})
        if tool == "directory_add_person":
            keys = ("first_name", "last_name", "full_name", "email", "slug", "person_id", "dry_run")  # no namespace
            return run("person_add", {k: params[k] for k in keys if k in params})
        if tool == "create_invite":
            if params.get("dry_run"):                    # the link is minted at the intake: nothing to ask without making one
                return {"status": "planned"}
            return invite(params)
        if tool == "list_invites":
            out = run("invites", {})
            waiting = {h for h, rid in dict(pending).items() if known_run(rid)}
            if waiting and isinstance(out.get("invites"), list):
                # an invite whose link was never handed over (its run is still ours to look up) is NOT "open and shown":
                # the plan keeps it, and the apply recovers the link instead of skipping it
                out = {**out, "invites": [i for i in out["invites"] if i.get("attach_handle") not in waiting]}
            return out
        raise OrgError(f"setup does not run {tool!r} (a template makes namespaces; people are added by their own acts)")
    call.release = release
    return call


MAX_APPROVAL_BYTES = 8192


def _read_capped(path: Optional[Path], stream=None) -> str:
    """At most ~8 KB of text from a regular file (never a symlink, FIFO or device) or from a stream."""
    import stat as _stat  # noqa: PLC0415
    try:
        if stream is not None:
            text = stream.read(MAX_APPROVAL_BYTES + 1)
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not _stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OrgError("the approval file is not a plain file; nothing was made")
                text = os.read(fd, MAX_APPROVAL_BYTES + 1).decode("utf-8")
            finally:
                os.close(fd)
    except OrgError:
        raise
    except (OSError, ValueError) as e:
        raise OrgError(f"could not read the console's approval ({type(e).__name__}); nothing was made") from None
    if len(text) > MAX_APPROVAL_BYTES:
        raise OrgError("the approval is far larger than any real one; nothing was made")
    return text


def approval_kit(m: Any, data: Path, approval_file: Optional[str]) -> dict:
    """A4b: the keyword arguments `person_add.apply` takes for a run. With no approval file it is `mode="prepare"` (the folder
    is only FILED for the console's click). With one, `mode="approve"`: the signed approval is READ (at most 8 KB, a plain
    file or stdin, no repeated keys) and handed on. It is NOT verified here: this process holds no key. The toolbox's
    `create_namespace` verifies it (signature under the console-hand key, plan, freshness, single use) and refuses a person's
    folder without one, so the CLI is only a courier (see `custodian_toolbox/org/approval.py`)."""
    if not approval_file:
        return {"mode": "prepare"}
    import sys  # noqa: PLC0415

    from custodian_toolbox.org import approval as appr  # noqa: PLC0415
    text = _read_capped(None, sys.stdin) if approval_file == "-" else _read_capped(Path(approval_file))
    try:
        approval = appr.loads(text)
    except appr.ApprovalRefused as e:
        raise OrgError(str(e)) from None
    return {"mode": "approve", "approval": approval}


def command(deployment: str, proposal: dict, root: Optional[str]) -> str:
    return (f"arann org apply {deployment} --template {proposal['template']}" + (f" --root {shlex.quote(root)}" if root else "")
            + f" --yes --expect {proposal['fingerprint']}")


def summary(result: dict) -> str:
    made = [r["id"].split(":", 1)[1] for r in result["results"] if r["state"] == "done" and r["tool"] == "create_namespace"]
    stopped_at = {r["id"].split(":", 1)[1] for r in result["results"] if r["state"] == "refused" and r["id"].startswith("activate:")}
    woke = [r["id"].split(":", 1)[1] for r in result["results"] if r["state"] == "done" and r["tool"] == "activate"]
    there = [r["id"].split(":", 1)[1] for r in result["results"] if r["state"] == "exists" and r["id"].startswith("ns:")
             and r["id"].split(":", 1)[1] not in woke
             and r["id"].split(":", 1)[1] not in stopped_at]
    filed = [r["id"].split(":", 1)[1] for r in result["results"] if r["state"] == "filed" and r["tool"] == "create_namespace"]
    parts = [f"made {', '.join(made)}" if made else "made nothing"]
    if filed:
        parts.append(f"filed for your click in the custodian console: {', '.join(filed)} (parents first)")
    for state, words in (("declined", "not filed again: its request was decided against earlier"),
                         ("gone", "approved earlier but not on the chain now")):
        hit = [r["id"].split(":", 1)[1] for r in result["results"] if r["state"] == state]
        if hit:
            parts.append(f"{words}: {', '.join(hit)} (look at them in the console's Inbox)")
    if woke:
        parts.append(f"activated {', '.join(woke)}")
    if there:
        parts.append(f"already there: {', '.join(there)}")
    stuck = [f"{r['id']}: {r.get('why')}" for r in result["results"] if r["state"] == "refused"]
    if stuck:
        parts.append("stopped at " + "; ".join(stuck))
    return "; ".join(parts)


__all__ = ["OrgError", "OrgTimeout", "FileMap", "apply_lock", "make_call", "command", "summary", "request_uuid", "founding", "templates"]
