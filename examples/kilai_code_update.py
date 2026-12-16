#!/usr/bin/env python3
"""EXAMPLE — update the code in a codebook with kilai, from your own Python program.

This is the whole loop an application (or a developer's script) runs to change the source
tree that lives in a mnem codebook:

    clone (or re-attach) -> checkout to disk -> edit -> file the changes -> commit -> push

Nothing local is authoritative: the worktree directory is a throwaway fork; delete it and
re-clone whenever you like. A push is a fast-forward or a reconcile-by-merge against the
origin book's live root — never a clobber. If someone else moved the branch and the merge
conflicts, the push can file a `pull_request` into a request book instead of failing.

RUN IT (from a repo checkout, with the bootstrap venv):

    services/bootstrap/.venv/bin/python examples/kilai_code_update.py \
        --origin-book <book-uuid> --origin-channel <N> \
        --as ~/wt-myfork --branch main \
        --path docs/hello.md --data "hello from the example"

CONNECTION — the environment picks the transport (see docs/kilai-quickstart.md):

  local / bucket   MNEM_STORE_DIR + MNEM_INDEX_DB   (or MNEM_CLOUD_STORE_REF=gs://...)
  remote-actant    MNEM_CLOUD_STORE_REF=https://media.<host>  +  MNEM_INDEX_URL
  chain anchor     MNEM_RPC (a node)  or  MNEM_RELAY_URL [+ MNEM_RELAY_TOKEN] (no node;
                   the relay wins when both are set)
  book key         MNEM_KEYRING_PATH  or  MNEM_CONTENT_KEY_HEX
  signer           MNEM_OPERATOR_MNEMONIC — or pass `signer=` to open_worktree(), which is
                   how a deployed application injects its RUNTIME KEY instead of using env

The functions below are import-friendly on purpose: an application calls open_worktree()
once, then update_code() per change. main() is just a thin CLI over them.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import Any, Optional

# From a repo checkout, put the service packages on sys.path. In a deployed application
# image these are installed packages and this loop is a no-op.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    _p = os.path.join(_ROOT, "services", _s)
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from bootstrap.kilai import build_stacks, is_shallow, load_state, save_worktree  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _author(signer: Any) -> dict:
    return {"address": signer.ss58_address, "authored_at": _now_iso()}


def open_worktree(workdir: str, *, origin_book: Optional[str] = None,
                  origin_channel: Optional[int] = None,
                  signer: Any = None) -> tuple[KilaiLocal, Any]:
    """Clone the origin book into `workdir`, or re-attach if a worktree already lives there.

    `signer=None` reads MNEM_OPERATOR_MNEMONIC (a developer at a shell). A deployed
    application passes its own runtime-key signer here so no mnemonic sits in the
    environment. Returns (worktree, signer) — keep the signer for commit/push.
    """
    state_file = os.path.join(workdir, "kilai.json")
    if os.path.exists(state_file):                     # re-attach across invocations
        origin = load_state(workdir)
        shallow = is_shallow(workdir)
        origin_stack, local_stack, key, kp = build_stacks(
            workdir, origin.book_uuid, origin.channel_id, shallow=shallow, signer=signer)
        kl = KilaiLocal.attach(origin=origin, local_stack=local_stack,
                               origin_stack=origin_stack, key=key, shallow=shallow)
        if shallow:
            # a shallow worktree has no local fork (kl.book is None); restore its buffered,
            # not-yet-pushed actions instead (ops/kilai.py keeps them in pending-log.json)
            from content.action_log import ActionLog
            plp = os.path.join(workdir, "pending-log.json")
            if os.path.exists(plp):
                with open(plp, encoding="utf-8") as f:
                    kl.pending_log = ActionLog.from_json(f.read())
        else:
            kl.book.resume()                           # reload the fork's local projection
        return kl, kp

    if not (origin_book and origin_channel is not None):
        raise SystemExit("no worktree at %s — pass --origin-book/--origin-channel to clone" % workdir)
    os.makedirs(workdir, exist_ok=True)
    origin_stack, local_stack, key, kp = build_stacks(
        workdir, origin_book, origin_channel, signer=signer)
    kl = KilaiLocal.clone(origin_book_uuid=origin_book, origin_channel_id=origin_channel,
                          origin_stack=origin_stack, local_stack=local_stack, key=key,
                          project_path=os.path.join(workdir, "clone-project.json"),
                          signer=kp)
    save_worktree(workdir, kl)
    return kl, kp


def update_code(kl: KilaiLocal, workdir: str, *, branch: str, signer: Any,
                changes: list[dict], deletes: Optional[list[str]] = None,
                message: str, pr_filer: Any = None) -> Any:
    """File `changes` ([{path, data}, ...]) + `deletes` on `branch`, commit, and push.

    Returns the PushResult. res.kind tells you what happened:
      fast_forward / merged  — landed; res.origin_root is the new anchored root
      up_to_date             — nothing to do
      conflicts              — merge conflict; deferred to res.merge_state_path, and if a
                               pr_filer was wired, filed as pull request res.pr_number
      contended / halted_exhausted — another writer held the lock; safe to retry
    """
    kl.file_many(branch, changes)
    for path in (deletes or []):
        kl.unfile(branch, path)
    kl.commit(branch, message, author=_author(signer), committed_at=_now_iso())
    save_worktree(workdir, kl)
    res = kl.push(branch, signer=signer, author=_author(signer), committed_at=_now_iso(),
                  on_conflict="defer", pr_filer=pr_filer)
    save_worktree(workdir, kl)
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as", dest="workdir", required=True,
                    help="the throwaway worktree directory (created on first run)")
    ap.add_argument("--origin-book", help="origin book uuid (first run only)")
    ap.add_argument("--origin-channel", type=int, help="origin channel id (first run only)")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--path", required=True, help="repo-relative path to write, e.g. docs/hello.md")
    ap.add_argument("--data", help="literal file content")
    ap.add_argument("--data-file", help="read the content from this local file instead")
    ap.add_argument("-m", "--message", default=None, help="commit message")
    ap.add_argument("--checkout-to", default=None,
                    help="also materialise the pushed tree to this directory")
    a = ap.parse_args()

    if (a.data is None) == (a.data_file is None):
        ap.error("pass exactly one of --data / --data-file")
    data = a.data.encode() if a.data is not None else open(a.data_file, "rb").read()

    kl, signer = open_worktree(a.workdir, origin_book=a.origin_book,
                               origin_channel=a.origin_channel)
    branches = kl.branches() if kl.book is not None else "(shallow worktree — no branches)"
    print(f"worktree ready — origin ch{kl.origin.channel_id} {kl.origin.book_uuid}, "
          f"branches: {branches}")
    if kl.book is None:
        raise SystemExit("this worktree is SHALLOW — update_code() needs a full clone "
                         "(use kl.stage()/push_shallow() for record appends instead)")

    res = update_code(kl, a.workdir, branch=a.branch, signer=signer,
                      changes=[{"path": a.path, "data": data}],
                      message=a.message or f"update {a.path}")
    print(f"push: {res.kind}  origin_root={res.origin_root}  commit={res.commit_kuri}")
    if res.kind == "conflicts":
        print(f"  merge conflicts deferred to {res.merge_state_path}")
        return 1

    if a.checkout_to:
        kl.checkout(a.branch, a.checkout_to)   # or materialise_worktree(workdir, kl, branch=...)
        print(f"checked out {a.branch} -> {a.checkout_to}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
