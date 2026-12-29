#!/usr/bin/env python3
"""ops/update.py — check for a newer version of this repo, and move to it on the person's yes
(docs/versioning-and-updates-plan.md §4).

The same command for every editor and agent (Claude Code, Codex, Cursor, VS Code, a plain terminal): the
instruction lives in AGENTS.md, and nothing here depends on any one tool.

    ops/update.py                  check: current version, latest release, notes, anything breaking
    ops/update.py --json           the same, as JSON (for agents)
    ops/update.py --apply --yes    move to the latest release (only after the person said yes)
    ops/update.py --rollback --yes go back to where the last --apply started

What --apply does, in order, stopping and rolling back at the first failure:
  1. refuses if tracked files have uncommitted changes (the person's work comes first), if it cannot verify
     that the release tag is on the remote's main (no remote-tracking main: fetch it first), if the branch
     has commits the release does not have, or if an untracked or ignored file sits at a path the move
     would rewrite;
  2. records where it starts (`.mnem-update/last.json`), before anything moves;
  3. moves to the release tag: a fast-forward when on a branch that the release contains, a detached
     checkout when already detached;
  4. re-runs `ops/setup.sh` when dependencies changed between the two versions (it rebuilds the venvs), and
     always when only migrations run (a plain `git pull` brought the code, so the change is not visible);
  5. runs every `ops/migrations/v<M>.<N>.0/` step this clone has not run yet, oldest first, recording each
     in `.mnem-update/migrations.json` (so a plain `git pull` past a release still gets its migrations) and
     in last.json. A step is every regular non-dot file there except README*; each must be executable;
  6. says what to restart.
--rollback works only while the clone is exactly where the last --apply left it. It moves the code only: the
migrations that apply ran stay applied, and it lists them.

Three install shapes, one command:
  * a GIT CLONE (how the public repos are used): handled here, from the release tags;
  * a RELEASE INSTALL (no `.git`; a signed release under `~/Projects/.releases/<product>/<version>/`, made by
    `ops/mnem-update.py` from the code channel): handed to `ops/mnem-update.py`, which verifies the signature
    and the chain's proof before it installs anything;
  * a DOWNLOADED ZIP (no `.git`, a RELEASE.json): handed to `arann.zipinstall`, which installs the release the signed
    feed names beside this one, checked by its sha256, and switches to it.

Releases are the annotated `vM.N.0` tags that `ops/version.py` makes; their message carries the notes and a
`breaking:` line. Stdlib only; Python 3.9+.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
#: what `--apply --exit-code` exits with when the code did not move (`arann.zipinstall.NOTHING_APPLIED`)
NOTHING_APPLIED = 3

WARNING = ("Experimental software (version 0.x). New versions can include breaking changes. We work hard to "
           "prevent them, but the risk is real and it is yours. Your data's structure is versioned: every record "
           "is a yObj of a versioned yType, so what an older version wrote stays readable by newer ones.")


def _load_version():
    spec = importlib.util.spec_from_file_location("mnem_ops_version", Path(__file__).with_name("version.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("mnem_ops_version", mod)
    spec.loader.exec_module(mod)
    return mod


V = _load_version()


def _load_suite_pin():
    """ops/suite-pin.py, or None where it is absent (a download from before it shipped): the pin is then reported as
    not checked, never trusted."""
    mod = None
    try:
        spec = importlib.util.spec_from_file_location("mnem_ops_suite_pin", Path(__file__).with_name("suite-pin.py"))  # ship-closure: optional (absent from a download made before it shipped, where the pin is reported as not checked)
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("mnem_ops_suite_pin", mod)
        spec.loader.exec_module(mod)
    except OSError:
        if mod is not None and sys.modules.get("mnem_ops_suite_pin") is mod:
            del sys.modules["mnem_ops_suite_pin"]
        return None
    return mod


SP = _load_suite_pin()


class UpdateError(RuntimeError):
    """The update refused or failed, with the reason."""


def _git(repo: Path, *args: str, check: bool = True) -> str:
    try:
        return V.git(repo, *args, check=check)
    except V.VersionError as e:
        raise UpdateError(str(e)) from None


def _tag_message(repo: Path, tag: str) -> str:
    return _git(repo, "tag", "--list", "--format=%(contents)", tag).strip()


def _is_breaking(message: str) -> bool:
    return any(line.strip().lower() == "breaking: true" for line in message.splitlines())


#: A change to any of these between two versions means the venvs must be rebuilt (`ops/setup.sh`).
DEPENDENCY_FILES = ("pyproject.toml", "uv.lock", "setup.sh", "venv-deps.sh")


def _deps_changed(changed: list[str]) -> bool:
    return any(Path(p).name in DEPENDENCY_FILES or Path(p).name.startswith("requirements") for p in changed)


def _commit_of(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", f"{ref}^{{commit}}")


def _branch(repo: Path) -> Optional[str]:
    b = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return None if b == "HEAD" else b


def _releases(repo: Path, remote: str) -> tuple[list, bool]:
    """(release tags, verified). Verified: only the tags that the remote's main contains, so a tag pushed to any
    other ref is never a target. With no remote-tracking main (a `--single-branch` clone of a tag, an offline
    clone) that cannot be checked: every release tag is listed, UNVERIFIED, and --apply refuses to move to one."""
    main = f"refs/remotes/{remote}/{V.DEFAULT_BRANCH}"
    have = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", main],
                          capture_output=True).returncode == 0
    return V.release_tags(repo, merged_into=main if have else None), have


# ── migrations: each runs once per clone, recorded ──────────────────────────────────────────────────────

def _state_dir(repo: Path) -> Path:
    """`.mnem-update/`, which ignores itself: git never commits it, whatever the repo's own .gitignore says."""
    d = repo / ".mnem-update"
    d.mkdir(exist_ok=True)
    ig = d / ".gitignore"
    if not ig.exists():
        ig.write_text("*\n")
    return d


def _migrations_file(repo: Path) -> Path:
    shared = repo.parent / ".archivist-install"       # a downloaded copy: its versions sit side by side and share
    if V.zip_release(repo) and (shared / "state.json").exists():     # one record (services/arann/arann/zipinstall.py)
        return shared / "migrations.json"
    return repo / ".mnem-update" / "migrations.json"


def _applied_migrations(repo: Path) -> list[str]:
    f = _migrations_file(repo)
    if not f.exists():
        return []
    try:
        return list(json.loads(f.read_text()))
    except (ValueError, TypeError) as e:
        raise UpdateError(f"{f} is unreadable ({e}); fix or remove it, then check again") from None


def _record_migration(repo: Path, step_id: str) -> None:
    _state_dir(repo)
    f = _migrations_file(repo)
    done = _applied_migrations(repo)
    done.append(step_id)
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(done, indent=2) + "\n")
    os.replace(tmp, f)                       # atomic: a crash never leaves a half-written record


def pending_migrations(repo: Path) -> list[tuple[str, Path]]:
    """Every migration step the code checked out here ships and this clone has not run, oldest release first.

    `ops/migrations/v<M>.<N>.0/<step>` runs when this clone's version reaches that release, however it got
    there (this tool, or a plain `git pull`). Steps must be safe to re-run: a clone that never recorded them
    (a fresh clone, or one older than this tool) runs each once."""
    root = repo / "ops" / "migrations"
    if not root.is_dir():
        return []
    cur = V.parse(V.current(repo)["version"])
    done = set(_applied_migrations(repo))
    out = []
    for d in sorted((p for p in root.iterdir() if p.is_dir() and V.RELEASE_TAG_RE.match(p.name)),
                    key=lambda p: V.parse(p.name)):
        if V.parse(d.name) > cur:
            continue
        for step in sorted(p for p in d.iterdir() if _is_step(p)):
            sid = f"{d.name}/{step.name}"
            if sid in done:
                continue
            if not os.access(step, os.X_OK):
                raise UpdateError(f"migration step {sid} is not executable (git mode 100755); a step is every "
                                  f"file in ops/migrations/{d.name}/ except README* and dotfiles, so it must "
                                  "be executable: fix the release (nothing was changed)")
            out.append((sid, step))
    return out


def _is_step(p: Path) -> bool:
    """Every regular, non-dot file in a migrations folder is a step, except a README."""
    return p.is_file() and not p.name.startswith(".") and not p.name.upper().startswith("README")


def default_remote(repo: Path) -> str:
    """Where release tags come from. A checkout wired to its codebook (ops/codebook-remote.py) has the codebook
    as `origin` and GitHub as `github`; the codebook carries no tags (a tag there would be a chain write), so
    the releases are read from `github`. Any other clone: `origin`."""
    remotes = _git(repo, "remote").split()
    return "github" if "github" in remotes else "origin"


def check(repo: Path = ROOT, *, fetch: bool = True, remote: Optional[str] = None) -> dict:
    """Current version, the latest release, every release in between with its notes, and pending migrations."""
    remote = remote or default_remote(repo)
    fetched, fetch_error = False, None
    if fetch:
        out = subprocess.run(["git", "-C", str(repo), "fetch", "--quiet", "--tags", remote],
                             capture_output=True, text=True)
        fetched = out.returncode == 0
        fetch_error = None if fetched else (out.stderr.strip() or "fetch failed")
    cur = V.current(repo)
    cur_v = V.parse(cur["version"])
    releases, verified = _releases(repo, remote)
    newer = [(v, t) for v, t in releases if v > cur_v]
    latest = releases[-1][1] if releases else None
    passed = []
    for v, t in newer:
        msg = _tag_message(repo, t)
        passed.append({"tag": t, "version": V.fmt(v), "breaking": _is_breaking(msg), "notes": SP.strip(msg) if SP else msg,
                       "verified": verified, "suite": _suite(repo, t, msg)})
    return {
        "remote": remote,
        "releases_verified": verified,
        "current": cur["version"],
        "commit": cur["commit"],
        "dirty": cur["dirty"],
        "latest": V.fmt(V.parse(latest)) if latest else None,
        "update_available": bool(newer),
        "breaking": any(p["breaking"] for p in passed),
        "releases": passed,
        "pending_migrations": [sid for sid, _ in pending_migrations(repo)],
        "fetched": fetched,
        "fetch_error": fetch_error,
        "warning": WARNING,
    }


def _suite(repo: Path, tag: str, msg: str) -> Optional[dict]:
    """The release's suite pin (S6 U1), checked against THIS tag's version and commit; never stops a check."""
    if SP is None:
        return {"signed": False, "signature": "not checked: this tree has no suite pin verifier", "sources": {}}
    try:
        return SP.summary(SP.extract(msg), tag_version=V.fmt(V.parse(tag)), tag_commit=_commit_of(repo, tag),
                          product=_product_name(repo))
    except Exception as e:  # noqa: BLE001 — a crafted tag must not stop `check`
        return {"signed": False, "signature": f"unreadable pin ({type(e).__name__})", "sources": {}}


def _product_name(repo: Path) -> Optional[str]:
    """The product a pin must name: the repo's own name (origin's last path part), or None when unknown (a codebook
    remote; the pin is then still bound to the tag's version and commit, which is what stops a replay)."""
    url = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"], capture_output=True,
                         text=True).stdout.strip()
    if not url or url.startswith(("mnem::", "mnem://")):   # a codebook remote: the commit binding still holds
        return None
    name = url.rstrip("/").rsplit("/", 1)[-1]
    return name[:-4] if name.endswith(".git") else name


def _state_file(repo: Path) -> Path:
    return repo / ".mnem-update" / "last.json"


def _run(cmd: list[str], cwd: Path, env: Optional[dict] = None) -> None:
    out = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, env=env)
    if out.returncode != 0:
        tail = (out.stderr or out.stdout).strip().splitlines()[-5:]
        raise UpdateError(f"{' '.join(cmd)} failed:\n  " + "\n  ".join(tail))


def _refuse_files_in_the_way(repo: Path, to: str) -> None:
    """Moving HEAD to `to` rewrites every path that differs between them. Git refuses to overwrite an untracked
    file there, but overwrites an IGNORED one silently (a local .env, a config, a build output): refuse first,
    naming them, so nothing of the person's is lost."""
    changed = _git(repo, "diff", "--name-only", "-z", "HEAD", to).split("\0")
    tracked = set(_git(repo, "ls-files", "-z").split("\0"))
    in_way = sorted(p for p in changed if p and p not in tracked and os.path.lexists(repo / p))
    if in_way:
        shown = in_way[:20] + ([f"… and {len(in_way) - 20} more"] if len(in_way) > 20 else [])
        raise UpdateError("these files are not tracked here (untracked or ignored) but the other version has them, "
                          "so moving would overwrite them; move them aside first (nothing was changed):\n  "
                          + "\n  ".join(shown))


def _check_move(repo: Path, tag: str) -> None:
    """Refuse a move that would lose anything: commits HEAD has that the release does not (they would be left
    behind), or files git would overwrite."""
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", "HEAD", tag]).returncode != 0:
        where = f"branch {_branch(repo)!r}" if _branch(repo) else "this detached HEAD"
        raise UpdateError(f"{where} has commits that {tag} does not; merge {tag} yourself (nothing was changed)")
    _refuse_files_in_the_way(repo, tag)


def _move_to(repo: Path, tag: str) -> None:
    """Fast-forward the branch to `tag`, or check it out when detached (after `_check_move`)."""
    if _branch(repo) is None:
        _git(repo, "checkout", "--quiet", "--detach", tag)
    else:
        _git(repo, "merge", "--quiet", "--ff-only", tag)


def _restore(repo: Path, state: dict) -> None:
    """Back to where the update started. Tracked files were clean when it started, so any tracked change since
    is the update's own (a migration's edit) and is discarded first; untracked files are left alone."""
    diff = _git(repo, "diff", "HEAD")
    if diff:                                  # kept, in case someone edited a tracked file while it ran
        keep = _state_dir(repo) / f"discarded-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.patch"
        keep.write_text(diff + "\n")
    _git(repo, "reset", "--quiet", "--hard", "HEAD")
    if state.get("branch"):
        _git(repo, "checkout", "--quiet", state["branch"])
        _git(repo, "reset", "--quiet", "--keep", state["from_commit"])
    else:
        _git(repo, "checkout", "--quiet", "--detach", state["from_commit"])


def _write_state(repo: Path, state: dict) -> None:
    _state_dir(repo)
    sf = _state_file(repo)
    tmp = sf.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(tmp, sf)


def _post_steps(repo: Path, from_commit: Optional[str], *, run_setup: bool, done: list[str]) -> None:
    """Dependencies first (a migration may need a package the release adds), then the pending migrations.
    Each finished migration is recorded at once, so a later failure never runs it a second time.

    `from_commit` None: the code did not move here (a plain `git pull` already brought it), so this tool cannot
    see what the pull changed; setup runs anyway before the migrations (it is safe to re-run)."""
    if from_commit is None:
        deps = True
        why = "the code arrived by a pull; dependencies may have changed"
    else:
        deps = _deps_changed(_git(repo, "diff", "--name-only", from_commit, "HEAD").splitlines())
        why = "dependencies changed"
    if deps:
        if run_setup and (repo / "ops" / "setup.sh").exists():
            _run(["bash", "ops/setup.sh"], repo)
            done.append(f"ops/setup.sh ({why})")
        else:
            done.append(f"{why}: run ops/setup.sh")
    for sid, step in pending_migrations(repo):
        _run([str(step)], repo)
        _record_migration(repo, sid)
        done.append(f"migration {sid}")


def apply(repo: Path = ROOT, *, fetch: bool = True, remote: Optional[str] = None, run_setup: bool = True,
          to: Optional[str] = None) -> dict:
    """Move to the newest release (or to exactly `to`, the tag the person saw in a plan: a release published since
    is not taken), set up, migrate; roll back on any failure."""
    info = check(repo, fetch=fetch, remote=remote)
    if info["update_available"] and not info["releases_verified"]:
        r = info["remote"]
        raise UpdateError(f"cannot tell which release tags are on {r}'s {V.DEFAULT_BRANCH} (no "
                          f"refs/remotes/{r}/{V.DEFAULT_BRANCH} here, e.g. a --single-branch clone); a tag on a "
                          f"side branch would be a wrong target. Fetch {r} {V.DEFAULT_BRANCH} first: "
                          f"git fetch {r} {V.DEFAULT_BRANCH}:refs/remotes/{r}/{V.DEFAULT_BRANCH} (nothing was changed)")
    if info["dirty"]:
        raise UpdateError("tracked files have uncommitted changes; commit or set them aside first "
                          "(nothing was changed)")
    if not info["update_available"]:
        if not info["pending_migrations"]:
            return {"applied": False, "reason": f"already at {info['current']} (latest {info['latest']})"}
        target = None                       # already here (e.g. a plain `git pull`): only the migrations run
    else:
        target = info["releases"][-1]["tag"]
    if to is not None:
        named = [r["tag"] for r in info["releases"] if r["tag"] == to or r["version"] == to.lstrip("v")]
        if not named:
            raise UpdateError(f"{to} is not a release newer than {info['current']} here (the plan was made against "
                              "other tags; plan again). Nothing was changed")
        target = named[0]
    state = {
        "from_commit": info["commit"], "from_version": info["current"], "branch": _branch(repo),
        "to": target or info["commit"], "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if target:
        _check_move(repo, target)            # refusals first: nothing has changed yet
    _write_state(repo, state)                # the rollback record exists before anything moves
    sf = _state_file(repo)
    done: list[str] = []
    try:
        if target:
            _move_to(repo, target)
        _post_steps(repo, info["commit"] if target else None, run_setup=run_setup, done=done)
        state["migrations"] = [d[len("migration "):] for d in done if d.startswith("migration ")]
        _write_state(repo, state)
    except BaseException as e:  # noqa: BLE001 — Ctrl-C, a bad shebang, anything: put the code back first
        why = str(e) or type(e).__name__
        try:
            _restore(repo, state)
            sf.unlink(missing_ok=True)
            back = f"rolled back to {info['current']} ({info['commit'][:12]})"
        except BaseException as r:  # noqa: BLE001
            back = f"ROLLBACK FAILED ({r}); the clone may be between versions: check `git status`"
        ran = [d for d in done if d.startswith("migration ")]
        notes = [back]
        if ran:
            notes.append("these migrations finished and are recorded, so they will not run again: " + ", ".join(ran))
        if any(d.startswith("ops/setup.sh") or d.endswith(": run ops/setup.sh") for d in done):
            notes.append("dependencies changed: re-run ops/setup.sh for the version you are on now")
        if not isinstance(e, Exception):
            print("\n".join(notes), file=sys.stderr)
            raise
        raise UpdateError(f"{why}\n" + "\n".join(notes)) from None
    return {"applied": True, "from": info["current"],
            "to": V.fmt(V.parse(target)) if target else info["current"], "steps": done,
            "breaking": info["breaking"],
            "restart": "bring each deployment's services to this code: arann upgrade <deployment> --plan, then "
                       "--apply --yes on the person's word (it converges local and cloud services, each checked)"}


def rollback(repo: Path = ROOT, *, run_setup: bool = True) -> dict:
    """Back to where the last --apply started — only while the clone is exactly where that apply left it. When the
    dependencies differ between the two versions, setup runs again for the version it is back on."""
    sf = _state_file(repo)
    if not sf.exists():
        raise UpdateError("no update to roll back (.mnem-update/last.json is missing)")
    state = json.loads(sf.read_text())
    if V.current(repo)["dirty"]:
        raise UpdateError("tracked files have uncommitted changes; nothing was changed")
    if _commit_of(repo, "HEAD") != _commit_of(repo, state["to"]) or _branch(repo) != state.get("branch"):
        raise UpdateError("the clone has moved since that update (new commits, a pull or another branch); "
                          "rolling back now would drop work. Go back with git yourself (nothing was changed)")
    changed = _git(repo, "diff", "--name-only", state["from_commit"], "HEAD").splitlines()
    _refuse_files_in_the_way(repo, state["from_commit"])
    ran = list(state.get("migrations") or [])
    _restore(repo, state)
    sf.unlink(missing_ok=True)
    if state["to"] == state["from_commit"]:
        out = {"rolled_back": False, "reason": "the last apply only ran migrations; the code never moved, and "
               "migrations are not undone"}
    else:
        out = {"rolled_back": True, "to": state["from_version"], "commit": state["from_commit"]}
        if _deps_changed(changed):
            if run_setup and (repo / "ops" / "setup.sh").exists():
                try:
                    _run(["bash", "ops/setup.sh"], repo)
                    out["setup"] = "ops/setup.sh ran (dependencies differ between the two versions)"
                except Exception as e:  # noqa: BLE001 — the code IS back; say what is left
                    raise UpdateError(f"the code is back at {state['from_version']}, but ops/setup.sh failed ({e}): "
                                      "re-run it before starting anything") from None
            else:
                out["next"] = "dependencies differ between the two versions: re-run ops/setup.sh"
    if ran:
        out["migrations_not_undone"] = ran
        out["note"] = ("these migrations ran in that update and stay applied (a rollback moves the code only; "
                       "they stay recorded, so they will not run again): " + ", ".join(ran))
    return out


def is_release_install(repo: Path) -> bool:
    """A release install (`~/Projects/.releases/<product>/<version>/`, no `.git`), which `ops/mnem-update.py` owns."""
    real = repo.resolve()
    return not (repo / ".git").exists() and real.parent.parent.name == ".releases"


def release_product(repo: Path) -> str:
    """The product of a release install: `~/Projects/.releases/<product>/<version>/`."""
    return repo.resolve().parent.name


def mnem_update_cmd(repo: Path, *, apply_: bool, rollback_: bool, extra: Optional[list] = None,
                    exit_code: bool = False) -> list[str]:
    """The `ops/mnem-update.py` call that does the same job for a release install. `extra` passes its own flags
    through (e.g. `--signature-only`, `--stop-room`, given after `--`); `exit_code`, this tool's own `--exit-code`."""
    tool = [sys.executable, str(Path(__file__).with_name("mnem-update.py"))]
    product = release_product(repo)
    if apply_:
        return tool + ["install", product, "--yes", *(["--exit-code"] if exit_code else []), *(extra or [])]
    if rollback_:
        return tool + ["rollback", product, "--yes", *(extra or [])]
    return tool + ["check", "--product", product, *(extra or [])]


def _zip(repo: Path, a) -> int:
    """A downloaded copy: `arann.zipinstall`, run by arann's own environment (the signature check needs it)."""
    py = repo / "services" / "arann" / ".venv" / "bin" / "python"
    if not py.exists():
        raise UpdateError(f"this copy is not set up yet, so it cannot check a release's signature (no {py}). Nothing was "
                          "changed. Run ops/setup.sh first")
    act = "apply" if a.apply else "rollback" if a.rollback else "check"
    return subprocess.run([str(py), "-P", "-m", "arann.zipinstall", act, *(["--yes"] if a.yes else []),
                           *(["--to", a.to] if a.to and a.apply else []),
                           *(["--pin", a.pin] if a.pin and a.apply else []), *(["--json"] if a.json else []),
                           *(["--exit-code"] if a.exit_code and a.apply else [])]).returncode


def _print_check(info: dict) -> None:
    print(f"current: {info['current']}{' (uncommitted changes)' if info['dirty'] else ''}")
    print(f"latest:  {info['latest'] or 'no release yet'}")
    if not info["fetched"] and info["fetch_error"]:
        print(f"note: could not reach the remote ({info['fetch_error'].splitlines()[0]}); showing local tags")
    if not info["releases_verified"] and info["update_available"]:
        print(f"note: UNVERIFIED: no {info['remote']}/{V.DEFAULT_BRANCH} here, so these tags may not be on "
              f"{V.DEFAULT_BRANCH}; --apply refuses until you fetch it")
    if info["pending_migrations"]:
        print("migrations not yet run here: " + ", ".join(info["pending_migrations"]))
    if not info["update_available"]:
        if info["pending_migrations"]:
            print("To run them, after the person says yes: ops/update.py --apply --yes")
        else:
            print("up to date.")
        return
    print(f"update available: {len(info['releases'])} release(s)"
          + ("  ** includes BREAKING changes **" if info["breaking"] else ""))
    for r in info["releases"]:
        print(f"\n--- {r['tag']} ---\n{r['notes']}")
        su = r.get("suite")
        if su:
            print(f"suite pin: {'signed' if su['signed'] else 'NOT verified'} ({su['signature']}); sources: "
                  + ", ".join(f"{k} {str(v)[:12] if isinstance(v, str) else v}" for k, v in su["sources"].items()))
    print(f"\n{info['warning']}\nTo update, after the person says yes: ops/update.py --apply --yes")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", type=Path, default=ROOT)
    ap.add_argument("--remote", default=None, help="where release tags come from (default: `github` if this "
                    "checkout has one, else `origin`)")
    ap.add_argument("--no-fetch", action="store_true", help="use the tags already here")
    ap.add_argument("--json", action="store_true")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true")
    g.add_argument("--rollback", action="store_true")
    ap.add_argument("--yes", action="store_true", help="the person agreed to this update")
    ap.add_argument("--skip-setup", action="store_true", help="do not re-run ops/setup.sh")
    ap.add_argument("--to", default=None, help="with --apply: move to exactly this release tag (refuse if it is not "
                    "a newer release here)")
    ap.add_argument("--pin", default=None, help="with --apply, in a downloaded copy: the `pin` the check showed; refuse "
                    "any other signed description of that release")
    ap.add_argument("--exit-code", action="store_true", help=f"with --apply: exit {NOTHING_APPLIED} when the code did not "
                    "move, so a caller does not undo what it did not do")
    ap.add_argument("passthrough", nargs="*", help="after `--`: flags for ops/mnem-update.py (release installs)")
    a = ap.parse_args(argv)
    repo = a.repo.resolve()
    try:
        if (a.apply or a.rollback) and not a.yes:
            raise UpdateError("an update changes the code you run: ask the person, then re-run with --yes")
        if is_release_install(repo):
            return subprocess.run(mnem_update_cmd(repo, apply_=a.apply, rollback_=a.rollback,
                                                  extra=a.passthrough, exit_code=a.exit_code)).returncode
        if V.zip_release(repo):
            return _zip(repo, a)
        if not (repo / ".git").exists():
            raise UpdateError(f"{repo} is neither a git clone nor a release install; nothing to update here")
        if a.passthrough:
            raise UpdateError(f"unexpected arguments {a.passthrough}: options start with -- "
                              "(e.g. --apply --yes)")
        if a.apply or a.rollback:
            if not a.yes:
                raise UpdateError("an update changes the code you run: ask the person, then re-run with --yes")
            res = (apply(repo, fetch=not a.no_fetch, remote=a.remote, run_setup=not a.skip_setup, to=a.to)
                   if a.apply else rollback(repo, run_setup=not a.skip_setup))
            print(json.dumps(res, indent=2) if a.json else "\n".join(f"{k}: {v}" for k, v in res.items()))
            if a.exit_code and a.apply and res.get("from") == res.get("to"):     # nothing to do, or only migrations ran
                return NOTHING_APPLIED
        else:
            info = check(repo, fetch=not a.no_fetch, remote=a.remote)
            if a.json:
                print(json.dumps(info, indent=2))
            else:
                _print_check(info)
    except (UpdateError, V.VersionError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
