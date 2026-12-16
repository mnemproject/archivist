#!/usr/bin/env python3
"""Serve mnem.com locally — build the informational site from the catalog into a throwaway local
book and serve it through the REAL canvas container app (`index.site_app`). This is the exact
engine a published canvas site runs on; the only difference from production is a local-dir store
instead of GCS and no chain anchor (a dev book, not a deployment book).

    ops/serve-mnem-site.py [--port 8080] [--store <dir>]

Point a browser (or the preview tools) at http://127.0.0.1:<port>/ . `/` renders the home page,
`/pages/<slug>` any page, `/health` the orchestrator probe — identical to what Cloud Run serves.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(ROOT, "services", _s))


def build_site_book(store_dir: str):
    """A dev TreeBook with the catalog rendered into it — the same sitegen a deployment runs."""
    from content import appstore_catalog, sitegen
    from content.archiver import Archiver
    from content.crypto import generate_key
    from content.store import ContentStore, LocalDirBackend
    from content.treebook import TreeBook

    class _NoChain:                       # a dev book anchors nothing — reads/renders only
        def add_arikuri(self, *a, **k):
            pass

        def list_arikuris(self, *a, **k):
            return []

    book = TreeBook(Archiver(ContentStore(LocalDirBackend(store_dir)), _NoChain()),
                    channel_id=1, book_uuid="mnem-com-dev")
    key = generate_key()
    sitegen.generate_store_site(book, appstore_catalog.OFFICIAL_CATALOG, key=key, signer="dev", domain="mnem.com")
    return book, key


def build_app(store_dir: str):
    from index.site_app import create_site_app
    book, key = build_site_book(store_dir)
    return create_site_app(lambda: (book, key))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Serve mnem.com locally via the canvas engine.")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--store", default=None, help="content store dir (default: a temp dir)")
    args = ap.parse_args(argv)
    store = args.store or tempfile.mkdtemp(prefix="mnem-com-")
    app = build_app(store)
    print(f"mnem.com dev site → http://127.0.0.1:{args.port}/  (store: {store})", file=sys.stderr)
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
