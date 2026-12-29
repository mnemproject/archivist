"""`system_services_state` and `populate_system_service`: `/system/services/<service>` and its code book (design §9, Q23; PR I).

The planning half (catalog, the release read from the RECORDED commit, the dry run and its `plan_digest`) is the
library `custodian_toolbox.system_services`; arann's `arann system <dep>` runs it, because the install record, the git
checkout and the running GCP services are arann's to read. This module is the custodian's half: one READ and one WRITE,
each on the ledger and the chain the toolbox holds.

`system_services_state` (READ, signs nothing): `/system/services` and every `/system/services/<service>` registration, its code book, and
the head's SYSTEM_RELEASE.json. Only namespaces directly under `/system/services` are read (and, for an archive populated under the
old layout, directly under `/system`, marked `legacy`), so an operator's deployment is never in it.

`populate_system_service` (WRITE, the custodian signs; arann calls it only after the person's yes on a plan whose digest
still holds) does, for ONE service, only what is missing:
  1. `create_namespace` `/system/services/<service>`, with the custodian seated as its admin (the one seat this PR adds, §10);
  2. `create_book` in it, purpose `code`, for the custodian;
  3. files the release as the book's FIRST version: every file read from git objects at the recorded commit (never
     the working tree), re-derived here and refused unless it is exactly the manifest the plan showed, then the
     manifest as SYSTEM_RELEASE.json; one push, pinned to the empty base (a book that already has a head is refused).
Each step is keyed (`request_uuid`), so an interrupted run re-driven adopts what it made. Nothing is deployed.

PR I2 adds `file_system_release` (WRITE: a release filed as a new version on the head) and `checkout_system_head` (a
clone of the head, refused unless the asked root IS the head) for `arann upgrade`, which builds from that clone only.
The head check is `custodian_toolbox.system_services.refuse_unless_head`: one function, called by `deploy_service`,
`checkout_head` and arann's converge.
"""
from __future__ import annotations

import os
import subprocess  # noqa: S404 — the live git reader; argv is a fixed list, never shell=True
from pathlib import Path
from typing import Any, Callable, Optional

from .. import system_services as ss
from ..registry import tool

TOOL = "populate_system_service"


def _routed(reason: str) -> dict:
    return {"tool": TOOL, "status": "refused", "reason": reason}


def populate_one(*, service: str, manifest: dict, git: ss.Git, state: dict, scope: str, custodian: str,
                 create_namespace: Callable[..., dict], create_book: Callable[..., dict],
                 push: Callable[..., dict], committed_at: Optional[str] = None,
                 placement: Optional[dict] = None) -> dict:
    """The write for one service (see the module). `state` is `system_state`'s answer read just before; `push(book,
    channel, files, base_root, message)` files a version and answers `{root_kuri}`. Returns what was made."""
    try:
        path = ss.system_path(service)
        if not isinstance(manifest, dict) or manifest.get("service") != service:
            return _routed(f"the manifest is not {service!r}'s")
        again = ss.release_from_commit(git, service, commit=manifest.get("commit"),
                                       tag=manifest.get("release_tag"), version=manifest.get("version"))
        where = ss.check_placement(service, placement)
    except ss.SystemServiceRefused as e:
        return _routed(str(e))
    if ss.digest_of(again) != ss.digest_of(manifest):
        return _routed(f"{service}: the release at {str(manifest.get('commit'))[:12]} is not the one the plan showed; "
                       f"plan again. Nothing was written")
    row = (state.get("services") or {}).get(service) or {}
    if row.get("legacy"):
        return _routed(f"{service} is already under the old layout ({row.get('namespace')}); this archive keeps its "
                       f"layout as it is. Ask the person. Nothing was written")
    if not state.get("system"):
        e = ss.missing_root_refusal()
        return {**_routed(str(e)), "next_step": e.step}
    if row.get("head"):
        if row["head"].get("commit") == manifest["commit"] and row["head"].get("content_id") == manifest["content_id"]:
            return {"tool": TOOL, "status": "done", "service": service, "already": True,
                    "code_book": row["code_book"], "code_channel": row["code_channel"],
                    "code_root": row["head"].get("root_kuri")}
        return _routed(f"{path}/code already holds release {row['head'].get('release_tag') or row['head'].get('commit')}"
                       f"; a later release is filed by `arann upgrade`, not as a first version. Nothing was written")
    made: list = []
    if not row.get("namespace"):
        out = create_namespace(path=path, admin=True, requester=custodian, display=f"System: {service}",
                               request_uuid=ss.request_uuid(scope, "namespace", service), committed_at=committed_at)
        if out.get("status") not in ("done", "created", "ok"):
            return {**_routed(f"creating {path} did not finish: {out.get('reason') or out.get('status')}"),
                    "made": made}
        made.append({"step": "create_namespace", "path": path, "channel_id": out.get("channel_id")})
    if not row.get("code_book"):
        out = create_book(requester=custodian, configurator=custodian, namespace=path, purpose="code",
                          request_uuid=ss.request_uuid(scope, "code-book", service), committed_at=committed_at)
        coords = out.get("book") if isinstance(out.get("book"), dict) else out     # create_book answers {book: {..}}
        book, channel = coords.get("book_uuid"), coords.get("channel_id")
        if out.get("status") in ("routed", "refused", "failed") or not book or channel is None:
            return {**_routed(f"creating {path}/code did not finish: {out.get('reason') or out.get('status')}"),
                    "made": made}
        made.append({"step": "create_code_book", "book_uuid": book, "channel_id": int(channel)})
    else:
        book, channel = row["code_book"], row["code_channel"]
    try:
        files = ss.release_files(git, {**manifest, **({"placement": where} if where else {})})
    except ss.SystemServiceRefused as e:
        return {**_routed(str(e)), "made": made}
    pushed = push(book=book, channel=int(channel), files=files, base_root=None,
                  message=f"{service} {manifest.get('release_tag') or manifest['commit'][:12]}: first version "
                          f"(commit {manifest['commit']}, tree {manifest['tree']})")
    root = (pushed or {}).get("root_kuri")
    if not root:
        return {**_routed(f"filing {service}'s release into {path}/code did not land "
                          f"({(pushed or {}).get('reason') or 'no root'}); re-run to finish"), "made": made}
    made.append({"step": "file_first_version", "root_kuri": root, "files": len(files)})
    return {"tool": TOOL, "status": "done", "service": service, "namespace": path, "code_book": book,
            "code_channel": int(channel), "code_root": root, "made": made, "redeployed": False}


FILE_TOOL = "file_system_release"


def file_release(*, service: str, manifest: dict, git: ss.Git, state: dict, base_root: Optional[str],
                 push: Callable[..., dict], placement: Optional[dict] = None) -> dict:
    """`arann upgrade`'s FILE step for a POPULATED service: the release (read from git objects at its recorded commit,
    re-derived here and refused unless it is the manifest given) as one new version of `/system/services/<service>/code`,
    pinned to `base_root`, the head the caller read (a head that moved since is refused). A head that already IS this
    release files nothing (a retry after a failed deploy: the head is not deployed yet)."""
    def refused(why: str) -> dict:
        return {"tool": FILE_TOOL, "status": "refused", "reason": why}
    try:
        if not isinstance(manifest, dict) or manifest.get("service") != service:
            return refused(f"the manifest is not {service!r}'s")
        again = ss.release_from_commit(git, service, commit=manifest.get("commit"),
                                       tag=manifest.get("release_tag"), version=manifest.get("version"))
        where = ss.check_placement(service, placement)
    except ss.SystemServiceRefused as e:
        return refused(str(e))
    if ss.digest_of(again) != ss.digest_of(manifest):
        return refused(f"{service}: the release at {str(manifest.get('commit'))[:12]} is not the one shown; "
                       f"nothing was written")
    row = ss.populated(state, service)
    if row is None:
        return refused(f"{service} is not populated under {ss.SYSTEM_ROOT} (its code book has no head): it "
                       f"redeploys from the checkout as before, and is populated by `arann system`")
    head = row["head"]
    if head.get("root_kuri") != base_root:
        return refused(f"{ss.system_path(service)}/code's head is {head.get('root_kuri')!r}, not {base_root!r}: it "
                       f"moved since it was read. Nothing was written; plan again")
    if head.get("commit") == manifest["commit"] and head.get("content_id") == manifest["content_id"]:
        return {"tool": FILE_TOOL, "status": "done", "service": service, "already": True,
                "code_book": row["code_book"], "code_channel": row["code_channel"], "code_root": base_root}
    try:
        files = ss.release_files(git, {**manifest, **({"placement": where} if where else {})})
    except ss.SystemServiceRefused as e:
        return refused(str(e))
    pushed = push(book=row["code_book"], channel=int(row["code_channel"]), files=files, base_root=base_root,
                  message=f"{service} {manifest.get('release_tag') or manifest['commit'][:12]} "
                          f"(commit {manifest['commit']}, tree {manifest['tree']})")
    root = (pushed or {}).get("root_kuri")
    if not root:
        return refused(f"filing into {ss.system_path(service)}/code did not land "
                       f"({(pushed or {}).get('reason') or 'no root'}); nothing was deployed")
    return {"tool": FILE_TOOL, "status": "done", "service": service, "code_book": row["code_book"],
            "code_channel": int(row["code_channel"]), "code_root": root, "previous_root": base_root,
            "files": len(files)}


CHECKOUT_TOOL = "checkout_system_head"


def checkout_head(*, service: str, expected_root: Optional[str], state: dict,
                  clone: Callable[[str, int, str], dict], dest: str) -> dict:
    """Clone `/system/services/<service>/code` at its head into `dest`, for a deploy that builds from that tree and nothing else.

    Refused (nothing cloned) unless the service is populated and `expected_root` IS the head (`ss.refuse_unless_head`,
    the one head check). Refused after the clone if the clone landed on any other root (the head moved between the
    read and the clone). Writes nothing to the chain; the caller builds from `dep_dir` and deletes it."""
    row = ss.populated(state, service)
    if row is None:
        return {"tool": CHECKOUT_TOOL, "status": "refused",
                "reason": f"{service} is not populated under {ss.system_path(service)}; it deploys from the checkout"}
    why = ss.refuse_unless_head(state, service=service, code_book=row["code_book"], expected_root=expected_root)
    if why:
        return {"tool": CHECKOUT_TOOL, "status": "refused", "reason": why}
    got = clone(row["code_book"], int(row["code_channel"]), dest) or {}
    if got.get("root_kuri") != expected_root or not got.get("dep_dir"):
        return {"tool": CHECKOUT_TOOL, "status": "refused",
                "reason": f"the clone of {ss.system_path(service)}/code landed on {got.get('root_kuri')!r}, not the "
                          f"head {expected_root}; refused, nothing was built"}
    return {"tool": CHECKOUT_TOOL, "status": "done", "service": service, "code_book": row["code_book"],
            "code_channel": int(row["code_channel"]), "root_kuri": got["root_kuri"], "dep_dir": got["dep_dir"],
            "checkout_dir": dest}                    # the caller removes it once built


# ---- live wiring --------------------------------------------------------------------------------------------------

def repo_root() -> Path:
    """The Archivist checkout this toolbox runs from (services/custodian-toolbox/custodian_toolbox/..): the ONLY repo
    a release is read from. A caller never names a path."""
    return Path(__file__).resolve().parents[4]


def live_git(repo: Optional[Path] = None) -> ss.Git:  # pragma: no cover — the real git; the bodies use doubles
    root = str(repo or repo_root())

    def run(argv: list) -> tuple:
        p = subprocess.run(["git", "-C", root, *argv], capture_output=True, timeout=120)
        if argv[:2] == ["cat-file", "blob"]:
            return p.returncode, p.stdout
        return p.returncode, p.stdout.decode("utf-8", "replace")
    return run


def live_head_of(ctx: Any) -> Callable[[str, int], Optional[dict]]:  # pragma: no cover — live chain + clone
    """Read SYSTEM_RELEASE.json at a code book's head (deploy branch), through the same kilai clone a deploy uses."""
    import json
    import tempfile
    from .deploy import _deploy_cfg, live_kilai  # noqa: PLC0415

    def head(book: str, channel: int) -> Optional[dict]:
        with tempfile.TemporaryDirectory(prefix="system-head-") as d:
            got = live_kilai(_deploy_cfg(ctx), getattr(ctx, "signer", None)).clone(
                origin_book=book, origin_channel=int(channel), as_name=os.path.join(d, "wt"))
            root = got.get("root_kuri")
            if not root:
                return None
            try:
                with open(os.path.join(got["dep_dir"], ss.MANIFEST_PATH), encoding="utf-8") as f:
                    doc = json.load(f)
            except (OSError, ValueError, KeyError):
                return {"root_kuri": root, "commit": None, "note": "no SYSTEM_RELEASE.json at the head"}
            return {**{k: doc.get(k) for k in ("release_tag", "version", "commit", "tree", "content_id",
                                               "placement")},
                    "root_kuri": root}
    return head


def live_clone(ctx: Any) -> Callable[[str, int, str], dict]:  # pragma: no cover — live clone (kilai)
    """Clone a code book's head (deploy branch) into `dest`: `{root_kuri, dep_dir}`, the same clone a deploy uses."""
    from .deploy import _deploy_cfg, live_kilai  # noqa: PLC0415

    def clone(book: str, channel: int, dest: str) -> dict:
        got = live_kilai(_deploy_cfg(ctx), getattr(ctx, "signer", None)).clone(
            origin_book=book, origin_channel=int(channel), as_name=os.path.join(dest, "wt"))
        return {"root_kuri": got.get("root_kuri"), "dep_dir": got.get("dep_dir")}
    return clone


def live_push(ctx: Any) -> Callable[..., dict]:  # pragma: no cover — live chain write (kilai), on the person's yes
    """File `files` as one new version of the code book on the deploy branch, as a FAST-FORWARD of `base_root` only."""
    import tempfile
    from datetime import datetime, timezone
    try:
        from bootstrap.kilai import build_stacks  # noqa: PLC0415
        from content.kilai import KilaiLocal  # noqa: PLC0415
        from physical.appengine import DEPLOY_BRANCH  # noqa: PLC0415
    except ImportError as e:
        raise NotImplementedError(f"the kilai toolchain is not importable here ({e})") from e
    signer = getattr(ctx, "signer", None)

    def push(*, book: str, channel: int, files: list, base_root: Optional[str], message: str) -> dict:
        with tempfile.TemporaryDirectory(prefix="system-file-") as d:
            origin, local, key, kp = build_stacks(d, book, int(channel), signer=signer)
            kl = KilaiLocal.clone(origin_book_uuid=book, origin_channel_id=int(channel), origin_stack=origin,
                                  local_stack=local, key=key, project_path=os.path.join(d, "clone-project.json"),
                                  signer=kp)
            if (kl.root_kuri or None) != (base_root or None):
                return {"root_kuri": None, "reason": f"the book's head is {kl.root_kuri!r}, not {base_root!r}"}
            return file_version(kl, files, branch=DEPLOY_BRANCH, message=message, signer=kp,
                                now=datetime.now(timezone.utc).isoformat())
    return push


def file_version(kl: Any, files: list, *, branch: str, message: str, signer: Any, now: str) -> dict:
    """One commit of exactly `files` on `branch` of this fresh copy (what the last version had and this one has not is
    gone from the head; the book's history keeps it), and the copy put on the book. NOT `KilaiLocal.push`: that one
    merges a head that moved, and what would land is then a tree nobody built. When it moved, nothing is written."""
    pre = f"/worktrees/{branch}/"
    keep = {f["path"].lstrip("/") for f in files}
    kl.unfile_many(branch, sorted(p[len(pre):] for p in kl.book.leaf_map() if p.startswith(pre) and p[len(pre):] not in keep))
    kl.file_many(branch, files)
    author = {"address": getattr(signer, "ss58_address", None), "name": "custodian", "authored_at": now}
    kl.commit(branch, message, author=author, committed_at=now)
    res = kl.push_fast_forward(signer=signer, committed_at=now, message=message)
    if res.kind != "fast_forward":
        return {"root_kuri": None, "reason": f"the push ended {res.kind}"}
    return {"root_kuri": res.origin_root, "commit_kuri": res.commit_kuri}


def _ledger_state(ctx: Any, only: Optional[str] = None) -> dict:  # pragma: no cover — live wiring
    from .inventory import _inventory_cfg, live_inventory  # noqa: PLC0415
    inv = live_inventory(_inventory_cfg(ctx), ctx)
    return ss.system_state(namespaces=inv.list_namespace_registrations(), books=inv.list_book_registrations(),
                           head_of=live_head_of(ctx), only=only)


@tool("system_services_state")
def _system_services_state_tool(ctx: Any) -> dict:  # pragma: no cover — live wiring
    return {"tool": "system_services_state", **_ledger_state(ctx)}


@tool(TOOL)
def _populate_system_service_tool(ctx: Any, *, service: str, manifest: dict, committed_at: Optional[str] = None,
                                  placement: Optional[dict] = None) -> dict:  # pragma: no cover — live wiring
    from .governance import _signer_address, create_book  # noqa: PLC0415
    from .migration import create_namespace  # noqa: PLC0415
    custodian = _signer_address(getattr(ctx, "signer", None))
    return populate_one(service=service, manifest=manifest, git=live_git(), state=_ledger_state(ctx),
                        scope=custodian, custodian=custodian,
                        create_namespace=lambda **kw: create_namespace(ctx, **kw),
                        create_book=lambda **kw: create_book(ctx, **kw), push=live_push(ctx),
                        committed_at=committed_at, placement=placement)


@tool(FILE_TOOL)
def _file_system_release_tool(ctx: Any, *, service: str, manifest: dict, base_root: Optional[str] = None,
                              placement: Optional[dict] = None) -> dict:  # pragma: no cover — live wiring
    return file_release(service=service, manifest=manifest, git=live_git(), state=_ledger_state(ctx),
                        base_root=base_root, push=live_push(ctx), placement=placement)


@tool(CHECKOUT_TOOL)
def _checkout_system_head_tool(ctx: Any, *, service: str,
                               expected_root: Optional[str] = None) -> dict:  # pragma: no cover — live wiring
    import tempfile  # noqa: PLC0415
    dest = tempfile.mkdtemp(prefix=f"system-head-{service}-")
    out = checkout_head(service=service, expected_root=expected_root, state=_ledger_state(ctx, only=service),
                        clone=live_clone(ctx), dest=dest)
    if out.get("status") != "done":
        import shutil  # noqa: PLC0415
        shutil.rmtree(dest, ignore_errors=True)
    return out
