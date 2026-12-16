#!/usr/bin/env python3
"""The canvas site container's entrypoint — THE cold start (docs/cloud-orchestration-plan.md §2-§3).

    1. fetch the WRAP KEY from Secret Manager (the runtime SA's IAM is the only credential)
    2. content.secrets.cold_start → the config dict (incl. the state book's content key, hex)
    3. read the book's anchored root from the chain (custodian metadata) → TreeBook.load
    4. serve index.site_app over it — stateless; kill it, lose nothing

Env contract (set by commission_cloudrun's deploy):
    MNEM_SERVICE_REF        the record's provider_ref (the secrets seal context)
    MNEM_SECRETS_REF        the sealed secrets blob's kuri
    MNEM_WRAP_KEY_SECRET    Secret Manager resource name of the 32-byte wrap key
    MNEM_STATE_BOOK         the site book's uuid
    MNEM_CHANNEL            its channel id
    MNEM_RPC                the chain RPC (reads only — this container never signs)
    MNEM_CLOUD_STORE_REF    gs://… content store (or MNEM_STORE_DIR for a local run)
    PORT                    Cloud Run's port (default 8080)

The secrets dict must carry `state_book_key` (hex). Everything else in it is the site's own
business (the app can read it via app.state.secrets if a custom image wants to).
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(ROOT, "services", _s))


def fetch_wrap_key() -> bytes:  # pragma: no cover — live Secret Manager, IAM-scoped to the SA
    from google.cloud import secretmanager
    client = secretmanager.SecretManagerServiceClient()
    name = os.environ["MNEM_WRAP_KEY_SECRET"]
    if "/versions/" not in name:
        name = f"{name}/versions/latest"
    return bytes.fromhex(client.access_secret_version(name=name).payload.data.decode().strip())


def build() -> "object":  # pragma: no cover — live wiring; the pure parts are tested in-repo
    from content import secrets as csecrets
    from content.archiver import Archiver
    from content.store import ContentStore, LocalDirBackend
    from content.treebook import TreeBook
    from index.site_app import create_site_app
    from mnembook.client import connect

    service = os.environ["MNEM_SERVICE_REF"]
    conf = csecrets.cold_start(fetch_wrap_key, _store_for_blobs(), os.environ["MNEM_SECRETS_REF"],
                               service=service)
    key = bytes.fromhex(conf["state_book_key"])
    book_uuid, channel = os.environ["MNEM_STATE_BOOK"], int(os.environ["MNEM_CHANNEL"])

    chain = connect(os.environ["MNEM_RPC"])          # reads only; this container never signs
    root = chain.channel_custodian_metadata(channel)
    if not root:
        raise SystemExit(f"book {book_uuid} has no anchored root on channel {channel}")

    class _ReadOnly:                                  # the archiver's chain side is never used for reads
        def add_arikuri(self, *a, **k):
            raise RuntimeError("the site container is read-only")

        def list_arikuris(self, *a, **k):
            return []

    book = TreeBook(Archiver(_content_store(book_uuid), _ReadOnly()),
                    channel_id=channel, book_uuid=book_uuid)
    book.load(root)
    app = create_site_app(lambda: (book, key))
    app.state.secrets = {k: v for k, v in conf.items() if k != "state_book_key"}
    return app


def _content_store(book_uuid: str):  # pragma: no cover
    from content.store import ContentStore, LocalDirBackend
    if os.environ.get("MNEM_CLOUD_STORE_REF"):
        from content.cloud_store import cloud_object_store
        return cloud_object_store(os.environ["MNEM_CLOUD_STORE_REF"], book_uuid=book_uuid)
    return ContentStore(LocalDirBackend(os.environ.get("MNEM_STORE_DIR", "./site-store")))


def _store_for_blobs():  # pragma: no cover — the secrets blob lives in the same store namespace
    return _content_store(os.environ["MNEM_STATE_BOOK"])


if __name__ == "__main__":  # pragma: no cover
    import uvicorn
    uvicorn.run(build(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
