"""content.draft — B4: `draft` as a top-level deployment sibling + the local MATERIALISED layout.

**Settled 2026-07-28** (build plan #211, B4, the explicit §4 resolution — do not re-litigate): `draft`
is a TOP-LEVEL sibling of the address-scoped archive labels — `~/.mnem-archivist/draft/…`, never
`<address>/draft/…` — because a draft can exist before any address is ever imported, which the
address-scoped keyring path cannot express. This module owns exactly that local layout plus the ONE
promotion step (draft → real archive), and nothing else:

  · **The draft is the MATERIALISED form.** Locally the filesystem carries the metadata:
    `path/file.extension`, with the media in the SAME folder as its yObj-equivalent sidecar, mirroring
    the sub-folder structure (the media's ypath is a subpath of the yObj's enclosing folder). A
    folder-level `.list.yobj.json` mirrors what a real cascade would build (built with the SAME
    `content.tree.build_list_yobj` primitive a real cascade uses), just with every `kuri` omitted — a
    draft has no content address yet, so **no kuri indirection**. **No chain locally**; no media shim.
  · **Promotion is the moment REAL yObjs are created.** It walks a drafted item folder and stages its
    RAW content files (media + companions) at their book-relative paths **through kilai**
    (`KilaiLocal.file_many` → `.commit` → `.push`) — never a second write path. The draft's
    `.yobj.json`/`.list.yobj.json` sidecars are LOCAL bookkeeping ONLY and are never pushed: the real
    folder-listing yObj that replaces them is the one the archive's own tree cascade builds from the
    pushed leaves, and it carries real kuris the draft version could never have had.

Do **not** build a second content store here: `content.cloud_store`'s layout is pure content-addressed
(`blake3/<aa>/<hash>`, not a browsable tree) and this module does not mirror it — the draft directory is
the opposite (a browsable, path-carries-everything tree) and stays that way until promotion.

Worked reference shape (build plan #211, B7/C1): `draft/reference/talks/2008/06/` — one item, one
folder, media + subtitle tracks + `.info.json` + `.license.md` + a report, all co-located.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .kilai import DEFAULT_LEAF_YTYPE, KilaiLocal, PushResult
from .tree import Entry, build_list_yobj

# The draft-shaped yObj-equivalent sidecar beside its media (filesystem-carried metadata — NOT a real,
# schema-validated yObj; that only exists after promotion).
YOBJ_SIDECAR_SUFFIX = ".yobj.json"
# The folder's draft-local listing — kuri-free, mirrors `content.tree.build_list_yobj`'s shape, local
# bookkeeping only (never promoted; the real cascade builds the real one from the pushed leaves).
LIST_SIDECAR_NAME = ".list.yobj.json"


def draft_root(base: Optional[str] = None) -> Path:
    """The draft deployment's root — a TOP-LEVEL sibling (`~/.mnem-archivist/draft`), never nested under
    an address (a draft can exist before any address is imported — see the module docstring). `base` (or
    the `MNEM_ARCHIVIST_DRAFT_ROOT` env var) overrides it, for tests; a real caller passes neither and
    gets the actual home-relative path."""
    if base is not None:
        return Path(base)
    env = os.environ.get("MNEM_ARCHIVIST_DRAFT_ROOT")
    return Path(env) if env else Path.home() / ".mnem-archivist" / "draft"


@dataclass(frozen=True)
class DraftFile:
    """One file to materialise inside an item's folder — raw bytes, unsealed (there is no chain, and no
    content key, locally)."""
    name: str
    data: bytes
    ytype: str = DEFAULT_LEAF_YTYPE


@dataclass(frozen=True)
class DraftItem:
    """One archivable "thing": a media file plus its companions (subtitle tracks, `.info.json`,
    `.license.md`, a report — the reference example's shape), all destined for ONE folder."""
    folder: str                                    # book-relative folder, e.g. "reference/talks/2008/06"
    media: DraftFile
    companions: tuple = ()
    metadata: dict = field(default_factory=dict)   # extra fields recorded onto the media's sidecar


@dataclass(frozen=True)
class LaidOutItem:
    """What :func:`lay_out_item` wrote, for the caller to audit/promote."""
    folder: Path
    media_path: Path
    sidecar_path: Path
    companion_paths: tuple
    list_path: Path

    def content_paths(self) -> list:
        """Every REAL content file this item holds — excludes the draft's own `.yobj.json`/
        `.list.yobj.json` bookkeeping, which is never promoted (see the module docstring)."""
        return [self.media_path, *self.companion_paths]


def lay_out_item(root: Path, item: DraftItem) -> LaidOutItem:
    """Materialise ONE :class:`DraftItem` on disk: the media, its yObj-equivalent sidecar (naming the
    media by FILENAME in the same folder — no kuri, there is no content address yet), every companion,
    and the folder's `.list.yobj.json` (built with :func:`content.tree.build_list_yobj` — the same
    primitive a real cascade uses, just without kuris, so a promoted folder's real shape is not a
    surprise). Idempotent per-file (re-laying-out the same item overwrites its own files)."""
    folder_dir = root / item.folder.strip("/")
    folder_dir.mkdir(parents=True, exist_ok=True)

    def _write(name: str, data: bytes) -> Path:
        p = folder_dir / name
        p.write_bytes(data)
        return p

    media_path = _write(item.media.name, item.media.data)
    sidecar = {
        "draft": True,                            # NEVER promoted — filesystem-carried metadata only
        "ytype": item.media.ytype,
        "media_path": item.media.name,            # same folder — no kuri indirection
        "sha256": hashlib.sha256(item.media.data).hexdigest(),
        "size": len(item.media.data),
        **item.metadata,
    }
    sidecar_path = _write(item.media.name + YOBJ_SIDECAR_SUFFIX,
                          json.dumps(sidecar, sort_keys=True, indent=2).encode("utf-8"))

    companion_paths = tuple(_write(c.name, c.data) for c in item.companions)

    entries = [Entry(name=p.name, ytype=DEFAULT_LEAF_YTYPE, yobj=p.name)
              for p in (media_path, sidecar_path, *companion_paths)]
    list_yobj = build_list_yobj(item.folder, entries)   # kuri-free: no `kuri` on any Entry above
    list_path = _write(LIST_SIDECAR_NAME, json.dumps(list_yobj, sort_keys=True, indent=2).encode("utf-8"))

    return LaidOutItem(folder=folder_dir, media_path=media_path, sidecar_path=sidecar_path,
                       companion_paths=companion_paths, list_path=list_path)


def draft_leaf_paths(item: LaidOutItem, book_folder: str) -> list:
    """Book-relative logical paths of EVERY file the draft folder holds (content + bookkeeping) — what
    the structure audit (`content.shard_audit.audit_paths`) checks. The draft tree must pass it
    UNCHANGED, exactly as it sits on disk — no pre-processing before the audit runs."""
    prefix = "/" + book_folder.strip("/")
    all_paths = [item.media_path, item.sidecar_path, item.list_path, *item.companion_paths]
    return sorted(f"{prefix}/{p.name}" for p in all_paths)


def promote_item(kl: KilaiLocal, branch: str, item: LaidOutItem, book_folder: str, *,
                 author: dict, committed_at: str, signer: Any = None) -> PushResult:
    """Promote ONE materialised draft item into a real archive — **through kilai, never a second write
    path** (this is exactly what the audit's Check B, `content.shard_audit.classify_write_source`,
    checks for — the source here calls `KilaiLocal.file_many`/`.commit`/`.push`, the sanctioned
    front-end). Stages the item's REAL content files (never its `.yobj.json`/`.list.yobj.json`
    bookkeeping — see :meth:`LaidOutItem.content_paths`) into the fork's `branch` worktree at their
    book-relative paths, commits, and pushes. The real folder-listing yObj is what the archive's own
    tree cascade builds from these pushed leaves — this function does not build one itself.

    Returns the :class:`content.kilai.PushResult`; the caller checks `.kind`
    (`"fast_forward"`/`"merged"` = landed; anything else means a merger or a retry is needed, exactly as
    for any other kilai push)."""
    prefix = book_folder.strip("/")
    files = item.content_paths()
    if not files:
        raise ValueError(f"nothing to promote under {item.folder}")
    staged = [{"path": f"{prefix}/{p.name}", "data": p.read_bytes()} for p in files]
    kl.file_many(branch, staged)
    kl.commit(branch, f"promote draft item: {book_folder}", author=author, committed_at=committed_at)
    return kl.push(branch, signer=signer, author=author, committed_at=committed_at)


__all__ = ["draft_root", "DraftFile", "DraftItem", "LaidOutItem", "lay_out_item", "draft_leaf_paths",
          "promote_item", "YOBJ_SIDECAR_SUFFIX", "LIST_SIDECAR_NAME"]
