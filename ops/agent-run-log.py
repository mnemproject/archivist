#!/usr/bin/env python3
"""Append an agent run's log entry to its department book's timeline, as the vault's AGENT identity.

  ops/agent-run-log.py --deployment D --book <uuid> --channel N --run-id <id> --summary "scanned 3 codebooks" \
      [--report run.md] [--ref /com/example/2026/12/11/post/item.yobj ...] [--dry-run]

Files the report (when given) at `/runs/<YYYY>/<MM>/<DD>/<run-id>.md`, then posts a `run_log` entry on the agent
timeline (`content.agent_timeline`) whose refs are the report and every `--ref`. ONE shallow kilai push.

IDENTITY: it runs as the ACTIVE identity of `$MNEM_OPERATOR_VAULT` (or `--vault`, which is exported as
`MNEM_OPERATOR_VAULT` for the run and put back after it) for `--deployment` and refuses
unless that identity is a disposable AGENT (`content.agent_timeline.require_agent`). It never takes `--identity`,
and the seed, keyring and relay token come from that vault only (an exported `MNEM_OPERATOR_MNEMONIC` in the
shell is dropped), so it cannot run as a person. The signer that would push is checked against the bound agent's
address before anything is staged.

PUSH: one SHALLOW kilai worktree (`KilaiLocal(shallow=True)`, copies nothing), the report and the entry staged
into it, ONE `push_shallow` at the end: the same path `ops/kilai.py push` takes for a shallow worktree.

Exit: 0 landed (or dry run), 1 the push did not land, 2 refused.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import _core_script  # noqa: E402

_core_script.add_service_paths("content", "physical", "index", "mnembook", "bootstrap")

from content import agent_timeline as at  # noqa: E402

RUNS_PREFIX = "/runs/"
REPORT_MAX_BYTES = 2 * 1024 * 1024


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--vault", default=None, help="the agent's vault root (default $MNEM_OPERATOR_VAULT)")
    ap.add_argument("--deployment", required=True, help="the deployment in the vault to act on")
    ap.add_argument("--book", required=True, help="the department book's uuid")
    ap.add_argument("--channel", required=True, type=int, help="the department book's channel")
    ap.add_argument("--summary", required=True, help="one line: what this run did (the entry's caption)")
    ap.add_argument("--report", default=None, help="a markdown report file to file with the entry")
    ap.add_argument("--run-id", required=True, help="this run's id ([A-Za-z0-9._-])")
    ap.add_argument("--ref", action="append", default=[], help="a book path or metarium:// URI (repeatable)")
    ap.add_argument("--worktree", default=None, help="the shallow worktree dir (default a temp dir)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be filed; write nothing")
    return ap


def bind(args):
    """`(ctx, agent_slug)` for the vault's active AGENT identity, or raise `NotAnAgent`."""
    ctx = at.bind_agent(vault_root(args), args.deployment)
    return ctx, at.check_agent(ctx.label.lower())


class _scoped_environ:
    """The push session fills `os.environ` from the agent's vault (and points `MNEM_OPERATOR_VAULT` at
    `--vault`). None of that outlives the run: the environment is put back exactly as it was, however the run
    ends (the same discipline as `ops/codebook-remote.py`)."""

    def __enter__(self):
        self._saved = dict(os.environ)
        return self

    def __exit__(self, *exc):
        os.environ.clear()
        os.environ.update(self._saved)
        return False


def vault_root(args) -> str:
    from content import operator_vault as ov
    return os.path.abspath(args.vault) if args.vault else ov.vault_root()


def open_push_session(ctx, args):
    """Fill the process env from the AGENT's vault, open a shallow worktree, and check the signer is the
    agent. Returns `(book, kl, key, signer, dep_dir, owned)`. Call it inside `_scoped_environ`: it rewrites
    `os.environ`. `--vault` is exported as `MNEM_OPERATOR_VAULT` first, so every config the stacks read
    resolves against the agent's vault, not the shell's. A worktree this call made is removed when it refuses
    (or fails) before handing the session back."""
    if args.vault:
        os.environ["MNEM_OPERATOR_VAULT"] = vault_root(args)
    env = at.agent_env(ctx, dict(os.environ))
    for k in at.IDENTITY_ENV:
        os.environ.pop(k, None)
    os.environ.update(env)
    import bootstrap  # noqa: F401 — registers the stack wiring build_stacks reads

    owned = not args.worktree
    dep_dir = args.worktree or tempfile.mkdtemp(prefix="mnem-agent-wt-")
    handed_back = False
    try:
        os.makedirs(dep_dir, exist_ok=True)
        kl, key, signer = at.open_agent_worktree(dep_dir, args.book, args.channel)
        if not at.signer_is(signer, ctx.ss58):
            raise at.NotAnAgent(f"the push would be signed by {getattr(signer, 'ss58_address', '?')}, not the "
                                f"agent {ctx.ss58}; refusing")
        handed_back = True
        return at.KilaiStagingBook(kl), kl, key, signer, dep_dir, owned
    finally:
        if owned and not handed_back:
            shutil.rmtree(dep_dir, ignore_errors=True)


def push(kl, signer, dep_dir: str, owned: bool, message: str) -> int:  # pragma: no cover — live wiring
    from mnem_core.kilai_stacks import save_worktree
    res = kl.push_shallow(signer=signer, committed_at=at.iso_z(None), message=message)
    save_worktree(dep_dir, kl)
    print(f"push: {res.kind}  root={res.origin_root}  commit={res.commit_kuri}", file=sys.stderr)
    if res.kind in ("fast_forward", "up_to_date"):
        if owned:
            shutil.rmtree(dep_dir, ignore_errors=True)
        return 0
    why = f": {'; '.join(map(str, res.conflicts))}" if res.conflicts else ""
    print(f"the push did not land ({res.kind}{why}). The staged bytes are durable at origin; the worktree is "
          f"kept at {dep_dir}", file=sys.stderr)
    return 1


def report_path(run_id: str, when: datetime) -> str:
    return f"{RUNS_PREFIX}{when:%Y}/{when:%m}/{when:%d}/{at.check_run_id(run_id)}.md"


def plan(args, *, now: datetime) -> dict:
    """What this run files: `{report_path | None, report bytes | None, refs}`. Validates everything first."""
    at.check_run_id(args.run_id)
    if not args.summary.strip():
        raise at.AgentTimelineError("--summary is empty")
    refs = [at.check_ref(r) for r in args.ref]
    data = rpath = None
    if args.report:
        size = os.path.getsize(args.report)
        if size > REPORT_MAX_BYTES:
            raise at.AgentTimelineError(f"report is {size} bytes; the most is {REPORT_MAX_BYTES}")
        with open(args.report, "rb") as fh:
            data = fh.read()
        rpath = report_path(args.run_id, now)
        refs = [rpath, *refs]
    return {"report_path": rpath, "report": data, "refs": refs}


def file_run_log(book, p: dict, *, summary: str, agent: str, run_id: str, now: datetime, key, signer) -> dict:
    if p["report"] is not None:
        book.file(p["report_path"], p["report"], key=key, signer=signer)
    return at.post_entry(book, kind=at.RUN_LOG, caption=summary, refs=p["refs"], agent=agent, run_id=run_id,
                         posted_at=now, key=key, signer=signer)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        ctx, agent = bind(args)
    except (at.NotAnAgent, at.AgentTimelineError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 — the vault's own refusals are written for a human
        print(f"vault: {e}", file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        p = plan(args, now=now)
    except (at.AgentTimelineError, OSError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    print(f"# acting as agent {agent} ({ctx.identity} on {ctx.deployment}); run {args.run_id}", file=sys.stderr)
    if args.dry_run:
        if p["report_path"]:
            print(f"would file {p['report_path']}  ({len(p['report'])} bytes)")
        print(f"would post run_log at {at.entry_path(now, 'xxxxxxxx')}  refs={p['refs']}")
        print("dry run: nothing written", file=sys.stderr)
        return 0
    with _scoped_environ():
        try:
            book, kl, key, signer, dep_dir, owned = open_push_session(ctx, args)
        except at.NotAnAgent as e:
            print(f"REFUSED: {e}", file=sys.stderr)
            return 2
        out = file_run_log(book, p, summary=args.summary, agent=agent, run_id=args.run_id, now=now,
                           key=key, signer=signer)
        print(out["path"])
        return push(kl, signer, dep_dir, owned, f"{agent} run {args.run_id}: {args.summary.splitlines()[0][:120]}")


if __name__ == "__main__":
    raise SystemExit(main())
