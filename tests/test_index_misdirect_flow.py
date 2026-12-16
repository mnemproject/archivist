"""Full-stack: the multi-index routing guard end to end across services.

The custodian PUBLISHES a book's `channel_config` (physical.channel_config.publish_channel_config —
PUBLIC bytes into the channel store + a functional_metadata pointer) naming index A as the book's
`index_endpoint`. Two index runtimes (index.runtime.build_index_app) over their own sqlite dbs then read
that ONE published binding through the SAME store:

  - index A (public_endpoint = A) SERVES the book (200, no 421 — the published endpoint is itself);
  - index B (public_endpoint = B) 421s, naming A as the right index;
  - a SECOND book with NO published config is served by BOTH (the guard fails open to today's behavior).

This proves the publish side (physical) and the serving side (index) agree on the wire form, not just
that each half works alone. Run under the index venv (imports index + physical + content); the root
tests venv has no fastapi, so this file targets the index venv per the suite's PYTHONPATH — and
SKIPS (not errors) where fastapi is absent, so `ops/test-all.sh`'s root-suite pass stays green.
"""
import pytest

pytest.importorskip("fastapi", reason="full-stack index flow needs the index venv (fastapi)")

from fastapi.testclient import TestClient  # noqa: E402

from content.store import ContentStore, LocalDirBackend  # noqa: E402
from index.repository import SqliteRepository  # noqa: E402
from index.runtime import IndexConfig, build_index_app  # noqa: E402
from physical.channel_config import build_channel_config, publish_channel_config  # noqa: E402

INDEX_A = "https://index-a.example"
INDEX_B = "https://index-b.example"
MEDIA_A = "https://media-a.example"

BOOK_BOUND = "BK-bound"        # channel published to index A
BOOK_UNBOUND = "BK-unbound"    # no channel_config published at all
CH_BOUND = 7
CH_UNBOUND = 8
ROOT = "blake3://" + "ab" * 32
KEY = b"k" * 32


class FakeChain:
    """The chain surface both the publish path (add_arikuri / set_functional_metadata) and the routing
    guard (channel_for_book / channel_functional_metadata) share — plus is_listener for the read ACL.
    ONE instance is the single source of truth both index runtimes read, mirroring the live chain."""

    def __init__(self, *, listeners, bindings):
        self._listeners = listeners        # {channel: {addr,...}}
        self._bindings = bindings          # {book_uuid: channel}
        self._arikuris: dict[int, list[str]] = {}
        self._fm: dict[int, str] = {}      # channel -> published-config kuri

    # --- read ACL (index) ---
    def is_listener(self, channel_id, address):
        return address in self._listeners.get(channel_id, set())

    # --- routing reads (index guard) ---
    def channel_for_book(self, book_uuid):
        return self._bindings.get(book_uuid)

    def channel_functional_metadata(self, channel_id):
        return self._fm.get(channel_id)

    # --- publish side (physical.publish_channel_config) ---
    def add_arikuri(self, kuri, channel_id, *, signer, idempotent=False):
        self._arikuris.setdefault(channel_id, []).append(kuri)

    def set_functional_metadata(self, channel_id, kuri, *, signer):
        if kuri not in self._arikuris.get(channel_id, []):     # content-first, as the pallet enforces
            raise ValueError("ArikuriNotFound")
        self._fm[channel_id] = kuri


def _index(tmp_path, name, *, public_endpoint, chain, store):
    """A built index runtime over its own sqlite db, both books seeded so a served request has data to
    fall through to (isolating the 421 to routing)."""
    db = str(tmp_path / f"{name}.db")
    repo = SqliteRepository(db)
    repo.put_book(BOOK_BOUND, root_kuri=ROOT, paths={"/": ROOT})
    repo.put_book(BOOK_UNBOUND, root_kuri=ROOT, paths={"/": ROOT})
    config = IndexConfig(db_path=db, capability_key=KEY,
                         book_channels={BOOK_BOUND: CH_BOUND, BOOK_UNBOUND: CH_UNBOUND},
                         public_endpoint=public_endpoint)
    app = build_index_app(config, mnembook=chain, channel_config_store=lambda b: store)
    return TestClient(app)


def test_two_indexes_agree_on_the_published_binding(tmp_path):
    chain = FakeChain(listeners={CH_BOUND: {"5Alice"}, CH_UNBOUND: {"5Alice"}},
                      bindings={BOOK_BOUND: CH_BOUND, BOOK_UNBOUND: CH_UNBOUND})
    store = ContentStore(LocalDirBackend(tmp_path / "chan-store"))

    # the custodian publishes BOOK_BOUND's config naming index A (the REAL publish path: content-first,
    # public bytes + a functional_metadata pointer). BOOK_UNBOUND publishes nothing.
    cfg = build_channel_config(BOOK_BOUND, CH_BOUND, index_endpoint=INDEX_A, media_endpoint=MEDIA_A)
    publish_channel_config(chain, store, CH_BOUND, cfg, signer="cust")

    index_a = _index(tmp_path, "a", public_endpoint=INDEX_A, chain=chain, store=store)
    index_b = _index(tmp_path, "b", public_endpoint=INDEX_B, chain=chain, store=store)

    # index A IS the published endpoint → serves the bound book (no 421)
    assert index_a.get(f"/books/{BOOK_BOUND}/root_kuri").json()["root_kuri"] == ROOT

    # index B is NOT → 421 naming A (chain-public routing facts only)
    r = index_b.get(f"/books/{BOOK_BOUND}/root_kuri")
    assert r.status_code == 421
    assert r.json() == {"error": "misdirected", "book_uuid": BOOK_BOUND, "channel_id": CH_BOUND,
                        "index_endpoint": INDEX_A, "media_endpoint": MEDIA_A}

    # the UNBOUND book (no published config) is served by BOTH — the guard fails open to today's behavior
    assert index_a.get(f"/books/{BOOK_UNBOUND}/root_kuri").json()["root_kuri"] == ROOT
    assert index_b.get(f"/books/{BOOK_UNBOUND}/root_kuri").json()["root_kuri"] == ROOT
