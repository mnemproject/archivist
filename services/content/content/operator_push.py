"""Operator GIT-PUSH — how an ACTANT writes a channel it holds a seat on, without waiting for a custodian
drain (arch §5/§6; the kilai treebook model applied to the write path).

── DEPRECATED / UNWIRED (pending the design decision in the PR that added this banner) ───────────────
This module has ZERO production callers — only its own test references it. The plain-content write path
that actually ships is the shared commit tail `content.commit_root.commit_root`, reached via:
  • `physical.inventory.PrincipalBook.anchor` + the Stack drainer  — the direct non-kilai actant write, and
  • `content.kilai.KilaiLocal.push` → `Stack.anchor_book`          — the staged local git-over-books worktree
    (which ALREADY does the reconcile-by-merge on a moved base that `git_push` below merely `raise`s on —
    the `anchor-stale-base-clobber` rule, docs/anchor-concurrency-audit.md).
Every capability this orchestrator advertises — fetch→commit→push→anchor, push-before-anchor durability
(`commit_root`'s `verify` callback / `push.push_to_receivers`), the CAS fast-forward — is already provided,
and better, by those two seams. So this is a designed-but-never-wired aspiration. The PR raises the choice:
  A. wire it as the real injected-anchor seam (route `anchor` into `commit_root`, add kilai-style reconcile), or
  B. delete it + its test and let `commit_root`/`PrincipalBook.anchor`/kilai be the named seam (recommended).
Do NOT cite `operator_push.git_push` as THE general plain-content updater until that decision lands — the
skills/docs were corrected to name `commit_root`/kilai instead.
──────────────────────────────────────────────────────────────────────────────────────────────────────

The realization: waiting for the custodian's ingest drain is only for channels you're NOT an actant of. On a
channel you ARE an actant of, you write it yourself, exactly like git:

  1. **fetch**  — load the channel's current on-chain `root_kuri` into a LOCAL treebook (empty for a fresh
                  book). This is `git fetch` — the base you commit onto.
  2. **commit** — apply your write to the local tree + cascade → a new `root_kuri` + the new sealed blobs,
                  all OFFLINE. This is `git commit` — nothing has touched the chain or the shared store yet.
  3. **push**   — upload the new blobs to the SHARED store (the media book's accept route), so the content
                  is durable + readable by everyone BEFORE the root that references it goes live. This is
                  `git push`'s object upload.
  4. **anchor** — take the per-channel commit lock (an actant), attach the commit, and advance the root
                  `from current_root → new_root` (`update_custodian_metadata`, a compare-and-swap). The CAS
                  is git's fast-forward check: it fails if another actant moved the root under you.

PUSH-BEFORE-ANCHOR is the load-bearing invariant: the blobs are in the shared store before the root advances,
so the anchored root is never orphaned (the ch9-class bug — a root referencing content only the writer's
local store holds — is impossible by ordering). If the push does not land on any receiver, we DO NOT anchor.

Pure orchestration: `commit` / `send` / `anchor` are injected, so this is unit-tested with no live media
server and no chain. The live wiring binds `send` to `content.transport.make_send` (POST to the media accept
route, capability-gated) and `anchor` to the stack's commit-lock + `update_custodian_metadata` CAS."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence, Tuple

from .push import push_to_receivers


class OperatorPushError(Exception):
    """The push could not be made durable on any receiver — so the root is NOT anchored (refusing to orphan)."""


@dataclass
class GitPushResult:
    new_root: str
    commit_kuri: str
    pushed: Any            # push.PushResult — which receivers ACKed a complete push
    anchored: bool


def git_push(*, commit: Callable[[], Tuple[str, str, Mapping[str, bytes]]],
             send: Callable, anchor: Callable[..., Any], hosts: Sequence[str], target: int = 1) -> GitPushResult:
    """Run the actant write as fetch→commit→push→anchor (see the module docstring). Steps:

      • `commit() -> (new_root, commit_kuri, fragment)` — the caller's LOCAL commit: it loaded the channel's
        current root into a local treebook, applied the write, cascaded, and returns the new root, the commit
        kuri, and the `{kuri: bytes}` fragment (the closure of `new_root` to make durable). Nothing on-chain.
      • `send(host, new_root, fragment) -> PushAck` — deliver the fragment to one receiver's accept route
        (`content.transport.make_send`); `push_to_receivers` tries `hosts` until `target` ACK a COMPLETE push.
      • `anchor(new_root=…, commit_kuri=…)` — the on-chain CAS (commit lock + add_arikuri + update_custodian_
        metadata from the base root → new_root). Raises on a lost CAS (another actant moved the root).

    Refuses to anchor if `target > 0` and NO receiver ACKed a complete push — anchoring then would orphan the
    root. Returns the result; the push shortfall below `target` (but ≥1) is advisory (the follow/pin layer
    catches the rest), only ZERO complete ACKs is fatal."""
    new_root, commit_kuri, fragment = commit()
    pushed = push_to_receivers(new_root, fragment, hosts, send=send, target=target)
    if target > 0 and not pushed.acked:
        raise OperatorPushError(
            f"no receiver ACKed a complete push of {new_root} — NOT anchoring (would orphan the root). "
            f"errors: {pushed.errors}")
    anchor(new_root=new_root, commit_kuri=commit_kuri)
    return GitPushResult(new_root=new_root, commit_kuri=commit_kuri, pushed=pushed, anchored=True)
