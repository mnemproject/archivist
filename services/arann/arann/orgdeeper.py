"""N5 through arann: `arann org people-plan|people-apply <dep> --deeper-path SUB --slug SLUG --authority FILE`.

`SUB` is the part after the person's folder (`research/music`), `SLUG` the person's folder name, `FILE` (or `-`) the
path-authority skill's approval as JSON ({path, holds, growth, scheme, widest, verdict[, was]}). `people-plan` writes nothing
and shows the approval, the folders it would file and the command; `people-apply` needs `--yes --expect FP` and FILES each new
folder for the person's click in the custodian console. It never makes a namespace. A refused path files nothing."""
from __future__ import annotations

import json
import shlex
import sys

from . import orgsetup


def _authority(src):
    try:
        text = sys.stdin.read() if src == "-" else open(src, encoding="utf-8").read()
        return json.loads(text)
    except (OSError, ValueError) as exc:
        raise ValueError(f"--authority: the path-authority approval is a JSON file ({type(exc).__name__}: {str(exc)[:120]})") from None


def run(a, m, call) -> int:
    from custodian_toolbox.org import deeper_path as dpm

    if getattr(a, "add_person", None):
        print("org: --add-person and --deeper-path are two different plans: add the person first, then plan the deeper path "
              "(with --slug), each with its own yes", file=sys.stderr)
        return 2
    if not getattr(a, "slug", None):
        print("org: --deeper-path needs --slug, the person's folder name under parann/<archive>/", file=sys.stderr)
        return 2
    if not getattr(a, "authority", None):
        print("org: --deeper-path needs --authority FILE: the path-authority's approval for this path; run the check first "
              "and nothing is filed without it", file=sys.stderr)
        return 1
    ctx = {"scope": m.deployment}
    try:
        authority = _authority(a.authority)
        prop = dpm.propose(m.deployment, a.slug, a.deeper_path, authority, call, ctx, getattr(a, "agreed", None))
    except (dpm.DeeperPathRefused, ValueError) as e:
        print(f"org: {e}", file=sys.stderr)
        return 1
    cmd = (f"arann org people-apply {m.deployment} --slug {shlex.quote(a.slug)} --deeper-path {shlex.quote(a.deeper_path)}"
           f" --authority {shlex.quote(a.authority)}" + (f" --agreed {shlex.quote(a.agreed)}" if getattr(a, "agreed", None) else "")
           + " --yes --expect ")
    if a.action == "people-plan":
        if a.json:
            print(json.dumps({k: prop[k] for k in ("path", "fingerprint", "approval", "new", "blocked", "plan")}, indent=2, default=str))
        else:
            print(dpm.render(prop))
            print("\nnothing was made." + (" Not ready: see BLOCKED above." if prop["blocked"]
                                           else f" On your yes (a folder name is permanent):\n  {cmd}{prop['fingerprint']}"))
        return 1 if prop["blocked"] else 0
    try:
        with orgsetup.apply_lock(_data_dir(m), "people"):
            res = dpm.apply(m.deployment, a.slug, a.deeper_path, authority, call, yes=bool(a.yes), expect=a.expect,
                            agreed=getattr(a, "agreed", None), ctx=ctx)
    except (dpm.DeeperPathRefused, orgsetup.OrgError) as e:
        print(f"org: {e}", file=sys.stderr)
        return 1
    finally:
        getattr(call, "release", lambda: None)()
    print(orgsetup.summary(res))
    if res["status"] == "stopped":
        return 1
    states = [r["state"] for r in res["results"]]
    if "filed" in states:
        print(f"the folder(s) for {res['path']}/ are filed for your click in the custodian console; this command made none.")
    elif all(s == "exists" for s in states):
        print(f"nothing to file: each folder for {res['path']}/ exists; this command made none.")
    else:                                                    # declined earlier, gone, or waiting on one of those: NOT "exists"
        print("nothing new was filed: a folder above was declined earlier or is gone (see the line above); "
              "look at it in the console's Inbox; this command made none.")
    waiting = [r["id"].split(":", 1)[1] for r in res["results"] if r["state"] == "waiting"]
    if waiting:
        print("waiting on a folder that was declined or is gone: " + ", ".join(waiting))
    other = res.get("not_made_by_this_request") or []
    if other:
        print("not made by this request: " + ", ".join(other))
    return 0


def _data_dir(m):
    from .cli import data_dir  # noqa: PLC0415
    return data_dir(m.deployment)
