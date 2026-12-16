"""The canvas SITE server — the application container's HTTP surface (P3, the media-server shape).

A stateless FastAPI app over ONE site book: `/` renders the index, `/pages/{slug}` renders a page,
`/health` answers the orchestrator. The book loader is INJECTED (`book_and_key()` → the resumed
TreeBook + its content key), so the same app runs locally (dev), on a VM, or as the Cloud Run
container — where cold start is: `content.secrets.cold_start` (wrap key via the runtime SA) →
the state book's key → load the anchored root → serve. No durable state in the process.

This is the v1 engine image; a custom build is a DIFFERENT image over the same book (the template
sub-store's concern, later).
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse


def _classify(exc: Exception) -> HTTPException:
    """Map a render failure to the RIGHT status — the same rule for both routes:
    - a MISSING site/page (no manifest, or the leaf isn't in the tree) → 404. No existence oracle:
      the client can't tell an unpublished path from a real one.
    - an OPERATIONAL fault (store integrity failure, wrong/rotated content key) → 503. These are
      NOT a path-existence signal, so collapsing them into 404 would hide a mis-synced store or a
      key misconfig (a cold-start Cloud Run hazard) with zero operator signal.
    - anything else → re-raise (a genuine 500; a real bug should surface, not masquerade as 404).
    """
    from content.crypto import DecryptionError
    from content.navigate import NotInTree
    from content.store import ContentError
    if isinstance(exc, (NotInTree, ValueError)):
        return HTTPException(status_code=404, detail="not found")
    if isinstance(exc, (ContentError, DecryptionError)):
        return HTTPException(status_code=503, detail="content temporarily unavailable")
    raise exc


def create_site_app(book_and_key: Callable[[], Any]) -> FastAPI:
    """`book_and_key()` → `(book, key)` — called per request (cheap: the loader caches/refreshes
    the book as it sees fit; the stack's freshness rule already does the right thing)."""
    from content import canvas  # lazy: content is a sibling service

    app = FastAPI(title="canvas site", version="0.1.0")

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        book, key = book_and_key()
        try:
            return canvas.render_index(book, key=key)
        except Exception as e:  # noqa: BLE001 — mapped to 404/503/500 by _classify
            raise _classify(e) from None

    @app.get("/pages/{slug}", response_class=HTMLResponse)
    def page(slug: str) -> str:
        book, key = book_and_key()
        try:
            return canvas.render_page(book, slug, key=key)
        except Exception as e:  # noqa: BLE001 — mapped to 404/503/500 by _classify
            raise _classify(e) from None

    return app
