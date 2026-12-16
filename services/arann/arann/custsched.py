"""The last setup step for a custodian environment: the scheduled task `custodian-<archive>-archives` (plan §6B.5, row E6). PRESET 2 ONLY.

THE ARCHIVIST'S LAST SETUP STEP creates the custodian's 2-hourly task and shows the person the ONE grant to approve in the
Claude desktop app: the environment folder, nothing else. The app's saved environment is a SECOND layer that points at the folder
holding the seed; the folder's `environment.json` stays the authority. This module does the parts that are files and checks:

  * `plan(archive)`: refuses unless the environment is sound (`custenv.check`, stat only, and no extended ACL on the folder,
    `vault/` or the key: `custhand.acl_problems`), then returns what the scheduled-tasks
    tool and the app need: the task definition (`custodian_task.generate`: the task name `custodian-<archive>-archives`, a
    2-hour cron, the run lock, the fixed prompt that names only the folder) and the one folder grant. It REGISTERS NOTHING:
    registering is the Archivist skill's act with the scheduled-tasks tool, on the person's yes, and the grant is the person's
    click in the app.
  * `record(archive, task_id)`: after the task exists, writes `task.json` (0600) in the environment folder: the scheduled task
    id, the cron, the time. It is NOT a sidecar field: the Reading Room's sidecar schema refuses fields it does not know, and
    the room finds the task itself (`~/.claude/scheduled-tasks/<id>/`). The id must be exactly `custodian-<archive>-archives`.
  * `status(archive)`: the recorded task, or None (what the session-start reminder reads).
  * `require_task(folder, archive)`: what a RUN calls (`custodian_task.begin` does, for a custodian environment): refuses a run
    outside its environment, that is, an environment that is not sound, with no task recorded, or whose record names another
    archive, folder or task id. Delete the environment and the next run is refused: the task stops, because its folder is gone.

`task.json` IS SELF-ATTESTED. Any process of the same user (the scheduled agent, which holds the folder grant, included) can write
it; the gate that reads it is an ORDERING check (the last setup step was done for this archive and folder), not a security
boundary. The environment's modes, the hand's gate (`custhand`) and the person's own approvals are what protect the key.

KEYS. Nothing here reads the key or puts a key path in the task definition (`custodian_task` refuses a prompt that names one).
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from typing import Optional

from . import custenv, custhand, custodian_task, tenantenv

SCHEMA = "mnem.custodian-schedule/1"
PLAN_SCHEMA = "mnem.custodian-schedule-plan/1"
TASK_FILE = "task.json"
MAX_BYTES = 4096
FIELDS = ("schema", "scheduled_task_id", "archive", "folder", "every_hours", "cron", "registered_at")
_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


#: said plainly in the plan the person is shown (§6B.4's accepted costs; see `custhand` for the gate's own limits)
LIMITS = ["the key is plain on this machine: root, an administrator, any process of your own user (the scheduled agent too, "
          "unless it runs as a separate account) and copies by Spotlight or Time Machine can read it",
          "the task record (task.json) is self-attested and is an ordering check, not a security boundary",
          "the folder grant lets the app's task read and write this whole folder, the key included, unless the task runs as "
          "another account"]


class ScheduleError(RuntimeError):
    """A refusal. The message names what is wrong, never a value that could be a key."""


def plan(archive: str, *, home: Optional[str] = None, every_hours: int = custodian_task.DEFAULT_EVERY_HOURS) -> dict:
    """What to register and what to grant. Registers nothing."""
    folder = custenv.folder_for(archive, home)
    rep = custenv.check(folder, archive)
    if not rep.ok:
        raise ScheduleError("the environment is not sound, so no task is planned: " + "; ".join(rep.problems))
    acl = _acl(folder)
    if acl:
        raise ScheduleError("the environment is not sound, so no task is planned: " + "; ".join(acl))
    try:
        task = custodian_task.generate(archive, folder, every_hours=every_hours)
    except custodian_task.TaskError as e:
        raise ScheduleError(str(e)) from None
    return {"schema": PLAN_SCHEMA, "archive": archive, "scheduled_task_id": task["task_id"], "task": task,
            "grant": {"folder": folder, "access": "read and write this one folder", "anything_else": False},
            "registers": False, "limits": LIMITS,
            "steps": ["register the task with the scheduled-tasks tool, on the person's yes",
                      "the person approves the one folder grant in the Claude app",
                      f"then: python -m arann.custsched record {archive} --task-id {task['task_id']}"]}


def _acl(folder: str) -> list:
    """Extended ACLs on the folder, `vault/` or the key (`custhand.acl_problems`: paths only, the key is never opened). The
    stat-only check cannot see an ACL, and an ACL can give another account the access the mode bits deny."""
    return custhand.acl_problems([folder, os.path.join(folder, custenv.VAULT),
                                  os.path.join(folder, custenv.VAULT, custenv.KEY_FILE)])


def _record_problems(rec: object, folder: str, archive: str) -> list:
    if not isinstance(rec, dict):
        return ["task.json is not an object"]
    p = [f"unknown field in task.json" for k in rec if k not in FIELDS][:1]
    p += [f"task.json is missing {k!r}" for k in FIELDS if k not in rec]
    if p:
        return p
    if rec["schema"] != SCHEMA:
        p.append(f"task.json schema must be {SCHEMA!r}")
    if rec["archive"] != archive:
        p.append("task.json names a different archive")
    if rec["scheduled_task_id"] != custodian_task.task_id(archive):
        p.append("task.json names a task other than custodian-<archive>-archives")
    if not (isinstance(rec["folder"], str) and os.path.realpath(rec["folder"]) == os.path.realpath(folder)):
        p.append("task.json names a different folder")
    ev = rec["every_hours"]
    try:
        if custodian_task.cron_for(ev) != rec["cron"]:
            p.append("task.json's cron is not its schedule's own rendering")
    except custodian_task.TaskError:
        p.append("task.json's schedule is not an allowed one")
    if not (isinstance(rec["registered_at"], str) and _ISO.fullmatch(rec["registered_at"])):
        p.append("task.json's registered_at is not a UTC time")
    return p


def _read_record(folder: str) -> tuple:
    """(record or None, problems). A plain 0600 file of ours with one link, opened without following a link."""
    path = os.path.join(folder, TASK_FILE)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, []
    except OSError:
        return None, ["task.json cannot be examined"]
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:
        return None, ["task.json is not a plain 0600 file of ours with one link"]
    if st.st_size > MAX_BYTES:
        return None, ["task.json is too large"]
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)      # a FIFO swapped in never blocks the open
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
                return None, ["task.json changed while it was opened"]
            return json.loads(f.read(MAX_BYTES + 1).decode("utf-8")), []
    except (OSError, ValueError, RecursionError):
        return None, ["task.json cannot be read as JSON"]


def record(archive: str, task_id: str, *, home: Optional[str] = None, every_hours: int = custodian_task.DEFAULT_EVERY_HOURS,
           now: Optional[str] = None) -> dict:
    """Remember that the task now exists. The id must be the one name; an existing record is never replaced by another id."""
    folder = custenv.folder_for(archive, home)
    if task_id != custodian_task.task_id(archive):
        raise ScheduleError("the task must be named custodian-<archive>-archives")
    rep = custenv.check(folder, archive)
    if not rep.ok:
        raise ScheduleError("the environment is not sound: " + "; ".join(rep.problems))
    acl = _acl(folder)
    if acl:
        raise ScheduleError("the environment is not sound: " + "; ".join(acl))
    old, bad = _read_record(folder)
    if bad:
        raise ScheduleError("; ".join(bad))
    if old is not None and old.get("scheduled_task_id") != task_id:
        raise ScheduleError("another task is already recorded for this environment")
    rec = {"schema": SCHEMA, "scheduled_task_id": task_id, "archive": archive, "folder": folder, "every_hours": every_hours,
           "cron": custodian_task.cron_for(every_hours), "registered_at": now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    bad = _record_problems(rec, folder, archive)
    if bad:
        raise ScheduleError("; ".join(bad))
    custenv._write_atomic(os.path.join(folder, TASK_FILE), (json.dumps(rec, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return rec


def status(archive: str, *, home: Optional[str] = None) -> Optional[dict]:
    """The recorded task, or None while there is none (or the record is unsound)."""
    folder = custenv.folder_for(archive, home)
    rec, bad = _read_record(folder)
    return rec if rec is not None and not bad and not _record_problems(rec, folder, archive) else None


def require_task(folder: str, archive: str) -> dict:
    """What a run passes first, for a custodian environment: the environment is sound AND its task is recorded, as itself."""
    folder = os.path.abspath(os.path.expanduser(str(folder)))
    rep = custenv.check(folder, archive)
    if not rep.ok:
        raise tenantenv.EnvCheckError("environment refused: " + "; ".join(rep.problems))
    acl = _acl(folder)
    if acl:
        raise tenantenv.EnvCheckError("environment refused: " + "; ".join(acl))
    rec, bad = _read_record(folder)
    if rec is None and not bad:
        bad = ["no scheduled task is recorded for this environment (the last setup step has not been done)"]
    bad = bad or _record_problems(rec, folder, archive)
    if bad:
        raise tenantenv.EnvCheckError("run refused outside its environment: " + "; ".join(bad))
    return rec


def main(argv: Optional[list] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m arann.custsched", description="the custodian environment's scheduled task (preset 2)")
    ap.add_argument("--home")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("plan", "record", "status"):
        s = sub.add_parser(c)
        s.add_argument("archive")
        if c != "status":
            s.add_argument("--every-hours", type=int, default=custodian_task.DEFAULT_EVERY_HOURS)
        if c == "record":
            s.add_argument("--task-id", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "plan":
            print(json.dumps(plan(a.archive, home=a.home, every_hours=a.every_hours), indent=2))
        elif a.cmd == "record":
            print(json.dumps(record(a.archive, a.task_id, home=a.home, every_hours=a.every_hours), indent=2))
        else:
            st = status(a.archive, home=a.home)
            print(json.dumps(st, indent=2) if st else "no scheduled task recorded")
            return 0 if st else 1
        return 0
    except (ScheduleError, custenv.EnvError, custodian_task.TaskError) as e:
        print(f"REFUSED: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
