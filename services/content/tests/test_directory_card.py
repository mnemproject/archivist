"""content.directory_card — the cross-book LIVE directory for loops.mnem.com.

Covers announce/list/end, the phantom-live freshness guard + active sweep, and the rendered public page
(the projection served to the public — never the sealed book)."""
from content import directory_card as dc
from content.archiver import Archiver
from content.crypto import generate_key
from content.inspect import read_record
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, channel_id=9):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=channel_id)


BK = "61863af4-8c94-5949-916e-143173123f5c"
SID = "20260705T200000Z-deadbeef"


def _announce(b, key, book_uuid=BK, title="build the ingest"):
    return dc.announce_live(b, book_uuid=book_uuid, channel_id=5, stream_id="kuri-sessions", title=title,
                            session_id=SID, started_at="2026-07-05T20:00:00Z", announced_by="5FpQ",
                            as_of_root_kuri="blake3://abc", owner_username="example-owner", key=key, signer="op")


def test_card_path_is_uuid_sharded():
    assert dc.card_path(BK) == f"/directory/61/86/{BK}.yobj"
    assert dc.viewer_path_for(BK, SID) == f"/{BK}/stream/{SID}/live.m3u8"


def test_announce_live_self_provisions_type_on_a_fresh_book(tmp_path):
    # deployed-artifact-drift #1 regression: a FRESH directory book has no /.ytypes/live_stream_card/, so
    # announce_live must self-provision it (loops go-live 500'd before this) — NOT call define_directory_type
    # here, unlike the other tests. _file_card._ensure_type files the type in the same write.
    b = _book(tmp_path); key = generate_key()
    _announce(b, key)                                  # no define_directory_type first → must not raise
    assert [c["book_uuid"] for c in dc.list_live(b, key=key)] == [BK]


def test_announce_live_upgrades_a_pre_drift_type_doc(tmp_path):
    # gate F1 on #422: `_ensure_type` was if-absent-only, so a directory book that already held
    # `live_stream_card` NEVER learned a new property and bumping the doc's $version did nothing — the card
    # write still failed strict validation against the book's own stale copy. It is version-aware now.
    import copy

    from content.book_local_types import TYPE_STALE, define_local_type, local_type_state, read_local_type

    b = _book(tmp_path); key = generate_key()
    pre_drift = copy.deepcopy(dc.LIVE_STREAM_CARD_LOCAL_TYPE)
    pre_drift["$version"] = "1.0.0"
    for prop in ("heartbeat_at", "viewer_path", "owner_username", "visibility"):
        pre_drift["schema"]["properties"].pop(prop, None)
    define_local_type(b, pre_drift, key=key, signer="op", file_arikuri=False)
    assert local_type_state(b, dc.LIVE_STREAM_CARD_LOCAL_TYPE, key=key) == TYPE_STALE

    _announce(b, key)                                  # would raise YObjValidationError before the fix
    stored = read_local_type(b, "live_stream_card", key=key)
    assert stored["$version"] == dc.LIVE_STREAM_CARD_LOCAL_TYPE["$version"]
    assert "owner_username" in stored["schema"]["properties"]
    assert [c["book_uuid"] for c in dc.list_live(b, key=key)] == [BK]


def test_announce_live_then_list_live(tmp_path):
    b = _book(tmp_path); key = generate_key()
    dc.define_directory_type(b, key=key, signer="op")
    _announce(b, key)                                  # heartbeat_at ≈ real now
    live = dc.list_live(b, key=key)                    # now defaults to real now → the fresh card lists
    assert [c["book_uuid"] for c in live] == [BK]
    assert live[0]["viewer_path"] == f"/{BK}/stream/{SID}/live.m3u8"
    assert live[0]["owner_username"] == "example-owner"


def test_phantom_live_is_filtered_by_freshness(tmp_path):
    b = _book(tmp_path); key = generate_key()
    dc.define_directory_type(b, key=key, signer="op")
    _announce(b, key)                                  # heartbeat_at ≈ real now
    # far-future "now" makes the beat stale → status=live but NOT fresh → excluded
    assert dc.list_live(b, key=key, now="2999-01-01T00:00:00Z", stale_after_seconds=30) == []
    # a probe override wins over the heartbeat window
    assert dc.list_live(b, key=key, probe=lambda c: False) == []
    assert len(dc.list_live(b, key=key, probe=lambda c: True)) == 1


def test_heartbeat_keeps_a_card_fresh(tmp_path):
    b = _book(tmp_path); key = generate_key()
    dc.define_directory_type(b, key=key, signer="op")
    _announce(b, key)
    dc.heartbeat(b, BK, key=key, signer="op", now="2999-01-01T00:00:00Z")
    # now the beat is at 2999 → fresh relative to just after
    assert len(dc.list_live(b, key=key, now="2999-01-01T00:00:10Z", stale_after_seconds=30)) == 1


def test_sweep_phantoms_refiles_ended(tmp_path):
    b = _book(tmp_path); key = generate_key()
    dc.define_directory_type(b, key=key, signer="op")
    _announce(b, key)
    swept = dc.sweep_phantoms(b, key=key, signer="op", now="2999-01-01T00:00:00Z", stale_after_seconds=30)
    assert swept == [BK]
    assert read_record(b, dc.card_path(BK), key=key)["status"] == "ended"   # durable record self-healed
    assert dc.list_live(b, key=key, probe=lambda c: True) == []             # no longer live


def test_granted_streams_are_excluded_from_the_public_listing(tmp_path):
    b = _book(tmp_path); key = generate_key()
    dc.define_directory_type(b, key=key, signer="op")
    _announce(b, key)  # BK — public (the default)
    dc.announce_live(b, book_uuid="a1b2c3d4-0000-5000-9000-000000000002", channel_id=7,
                     stream_id="secret", title="private jam", session_id=SID,
                     started_at="2026-07-05T20:00:00Z", announced_by="5FpQ", as_of_root_kuri="k",
                     visibility="granted", key=key, signer="op")
    # the PUBLIC listing (the default, what loops.mnem.com renders) excludes the granted stream
    pub = dc.list_live(b, key=key, probe=lambda c: True)
    assert [c["book_uuid"] for c in pub] == [BK]
    # an AUTHORIZED listing includes it
    allc = dc.list_live(b, key=key, probe=lambda c: True, include_granted=True)
    assert len(allc) == 2
    # bad visibility is rejected at build
    import pytest
    with pytest.raises(ValueError):
        dc.build_live_stream_card(BK, 5, "s", "t", status="live", session_id=SID, started_at="x",
                                  announced_by="a", as_of_root_kuri="k", visibility="secret")


def test_announce_ended(tmp_path):
    b = _book(tmp_path); key = generate_key()
    dc.define_directory_type(b, key=key, signer="op")
    _announce(b, key)
    assert dc.announce_ended(b, BK, key=key, signer="op") is not None
    assert read_record(b, dc.card_path(BK), key=key)["status"] == "ended"
    assert dc.announce_ended(b, "never-filed-uuid", key=key, signer="op") is None


def test_directory_index_page_renders_and_escapes():
    cards = [dc.build_live_stream_card(BK, 5, "s1", "coding <live>", status="live", session_id=SID,
                                       started_at="2026-07-05T20:00:00Z", announced_by="5FpQ",
                                       as_of_root_kuri="k", owner_username="me")]
    html = dc.directory_index_page(cards, viewer_base="https://loops.mnem.com/")
    assert "coding &lt;live&gt;" in html and "<live>" not in html          # escaped, no injection
    assert f"https://loops.mnem.com/{BK}/stream/{SID}/live.m3u8" in html     # watch link
    assert f"/{BK}/stream/{SID}/viewers" in html                           # counter poll endpoint
    assert "no-store" in html                                              # bypasses CDN
    empty = dc.directory_index_page([], viewer_base="https://loops.mnem.com")
    assert "nobody is live" in empty
