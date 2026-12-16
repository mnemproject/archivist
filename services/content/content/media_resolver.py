"""B5 — the local/archive media seam: ONE resolver, two strategies chosen by CONFIGURATION.

The operator's own words: *"the server can use the paths directly … media shim is not
required — keep it simple for local — this local vs archive should be gated on how the
operator can access media … but I don't want to split the codebase."*

There are two genuinely different places a draft's media can live:

- **LOCAL** — a draft materialized on disk (B4's shape: a draft's media file sits in the same
  folder as its yObj-equivalent — filesystem-carries-metadata, no kuri, no chain). The caller
  just needs the file's path; nothing needs serving over HTTP because the caller already runs
  on the same machine and can open the path directly.
- **ARCHIVE** — the existing production path: a logical path resolves through the book's index
  to a content-addressed **kuri** (`content.navigate.resolve` / `content.serving.ContentServer.resolve`),
  and the caller gets back the stable local-gateway permalink
  (`content.serving.ContentServer.permalink`, the ``http://<origin>/<book>/objects/<path>``
  form that fronts the media-server route) — the SAME resolution every other archive reader uses.

**There is exactly one `resolve()` entry point below.** The strategy is a construction-time
config value (`MediaResolver(strategy="local" | "archive", ...)`), never a forked module — that
duplication is the literal failure mode this file exists to prevent (see build plan #211, B5).

No local media server is built here. A `LOCAL` resolve() returns a `pathlib.Path` — the caller
reads the file directly (a Python backend, a CLI, a request handler all run on the same
filesystem as the draft). There is no caller in this codebase that needs a browser-facing HTTP
URL for a *draft*'s media (that only exists once content is filed into the archive, at which
point it IS a kuri and the ARCHIVE strategy already serves it through the real gateway). If a
browser-facing local preview surface is ever built, it fronts this same `resolve()` — it does not
duplicate the path lookup.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .serving import ContentServer
from .serving import NotFound as _ArchiveNotFound

STRATEGY_LOCAL = "local"
STRATEGY_ARCHIVE = "archive"
STRATEGIES = (STRATEGY_LOCAL, STRATEGY_ARCHIVE)


class MediaNotFound(Exception):
    """No media resolves at this path, under either strategy. Wraps the ARCHIVE-side
    `content.serving.NotFound` so callers of `MediaResolver` never need to import `serving`
    themselves — one seam, one exception vocabulary."""


@dataclass(frozen=True)
class MediaResolver:
    """The ONE seam a caller resolves media through, whichever strategy backs it.

    Construction selects the strategy; ``resolve(path)`` is the single call site every caller
    uses thereafter — it never branches on strategy itself.

    ``strategy="local"``   requires ``draft_root`` — resolve() returns a `pathlib.Path`.
    ``strategy="archive"`` requires ``content_server`` + ``book_uuid`` — resolve() returns a
                            permalink URL `str` (the existing production path→kuri→URL route).
    """

    strategy: str
    draft_root: Optional[Path] = None
    content_server: Optional[ContentServer] = None
    book_uuid: Optional[str] = None

    def __post_init__(self) -> None:
        if self.strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy {self.strategy!r} (expected one of {STRATEGIES})")
        if self.strategy == STRATEGY_LOCAL:
            if self.draft_root is None:
                raise ValueError("strategy='local' requires draft_root")
            object.__setattr__(self, "draft_root", Path(self.draft_root))
        else:  # STRATEGY_ARCHIVE
            if self.content_server is None or not self.book_uuid:
                raise ValueError("strategy='archive' requires content_server and book_uuid")

    # ---- the one read path -------------------------------------------------------------------

    def resolve(self, path: str):
        """Resolve `path` to something the caller can turn into bytes-or-a-URL:

        - LOCAL   → a `pathlib.Path` under `draft_root` (the caller opens it directly).
        - ARCHIVE → a permalink `str` (`ContentServer.permalink`, after `ContentServer.resolve`
          has confirmed the path is indexed — matches the existing production media-server route).

        Raises `MediaNotFound` if no media exists at `path` under the configured strategy.
        This is the ONLY branch on `self.strategy` in this module."""
        if self.strategy == STRATEGY_LOCAL:
            return self._resolve_local(path)
        return self._resolve_archive(path)

    # ---- strategy bodies (private — callers never reach these directly) ---------------------

    def _resolve_local(self, path: str) -> Path:
        root = self.draft_root.resolve()
        candidate = (root / path.lstrip("/")).resolve()
        # Refuse a path that escapes draft_root (e.g. "../../etc/passwd") rather than silently
        # serving whatever it happens to point at.
        if candidate != root and root not in candidate.parents:
            raise MediaNotFound(f"{path!r} escapes draft_root {root}")
        if not candidate.is_file():
            raise MediaNotFound(f"no draft media at {path!r} under {root}")
        return candidate

    def _resolve_archive(self, path: str) -> str:
        try:
            self.content_server.resolve(self.book_uuid, path)  # confirms the path is indexed
        except _ArchiveNotFound as exc:
            raise MediaNotFound(str(exc)) from exc
        return self.content_server.permalink(self.book_uuid, path)
