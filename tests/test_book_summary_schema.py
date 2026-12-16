"""The `book_summary` yType — a BOOK-LOCAL yType for the request book's discovery cards. A self-description
of a content book, filed in the custodian's REQUEST book's `directory/` area by an actant that worked in it —
UUID-SHARDED at directory/<aa>/<bb>/<book_uuid>.yobj (keyed on the DESCRIBED book's uuid — one card per book,
superseded in place; the version trail is the description's history). Validated against the book-local
resolver, staleness measurable via the `as_of_root_kuri` pin (`summary_is_stale`). Stays out of the infra
census, like requests/ and agents/. Permanent discovery infrastructure (NOT beta)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.schema import YObjValidationError  # noqa: E402
from physical.directory import build_book_summary, summary_is_stale  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

NOW = "2026-07-01"                     # a card's summarized_at — fixed, the caller's clock (never datetime.now())
BOOK = "9f3ac2d7-book-uuid"            # the described book → its shard directory/9f/3a/<uuid>.yobj
ROOT = "kuri://root-v1"                # the book's root at summary time — the staleness pin


def _inv(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    inv = stack.inventory
    inv.define_summary_type(signer="op", committed_at="t")            # define the book-local type once
    return inv, chain


def _card(**over):
    """A fully-layered card (every optional included) — tests trim from here."""
    kw = dict(summarized_by="5Actant", as_of_root_kuri=ROOT, summarized_at=NOW,
              abstract="Survey photos of the estate, filed weekly since 2026.",
              structure=[{"path": "/photos/", "count": 42, "ytypes": ["/ytypes/image/"],
                          "media": {"image/jpeg": 42}, "date_range": "2026-01..2026-06"}],
              affordances=["survey_note", "mnem-archivist-file"],
              as_of_commit="kuri://commit-v1")
    kw.update(over)
    return build_book_summary(BOOK, 7, "Estate survey photos, weekly.", **kw)


def test_file_and_list_a_summary_round_trips_every_layer(tmp_path):
    inv, _ = _inv(tmp_path)
    card = _card()
    _, path = inv.file_summary(card, signer="op", committed_at="t")
    assert path == f"/directory/{BOOK[:2]}/{BOOK[2:4]}/{BOOK}.yobj"   # UUID-SHARDED, not a flat directory/
    got = inv.list_summaries()
    assert len(got) == 1
    c = got[0]
    assert c["book_uuid"] == BOOK and c["uuid"] == BOOK               # the record's uuid IS the described book's
    assert c["channel_id"] == 7 and c["one_liner"] == "Estate survey photos, weekly."
    assert c["summarized_by"] == "5Actant" and c["summarized_at"] == NOW
    assert c["as_of_root_kuri"] == ROOT and c["as_of_commit"] == "kuri://commit-v1"
    assert c["abstract"].startswith("Survey photos")
    facet = c["structure"][0]                                         # derived facets survive the round trip
    assert facet["path"] == "/photos/" and facet["count"] == 42
    assert facet["ytypes"] == ["/ytypes/image/"] and facet["media"] == {"image/jpeg": 42}
    assert facet["date_range"] == "2026-01..2026-06"
    assert c["affordances"] == ["survey_note", "mnem-archivist-file"]


def test_refresh_supersedes_the_same_leaf(tmp_path):
    # ONE card per book: a refresh after the book moved re-files the SAME leaf — the version trail is the
    # description's history, never a second entry (unlike requests/, where a later-day re-ask is distinct).
    inv, _ = _inv(tmp_path)
    inv.file_summary(_card(), signer="op", committed_at="t")
    refreshed = _card(as_of_root_kuri="kuri://root-v2", summarized_at="2026-07-02")
    refreshed["one_liner"] = "Estate survey photos, weekly (now with drone shots)."
    _, p2 = inv.file_summary(refreshed, signer="op", committed_at="t")
    got = inv.list_summaries()
    assert len(got) == 1 and p2 == f"/directory/{BOOK[:2]}/{BOOK[2:4]}/{BOOK}.yobj"   # still one entry, same leaf
    assert got[0]["one_liner"].endswith("drone shots).")
    assert got[0]["as_of_root_kuri"] == "kuri://root-v2"              # the pin advanced with the refresh


def test_read_summary_is_a_point_lookup_and_none_when_unlisted(tmp_path):
    inv, _ = _inv(tmp_path)
    inv.file_summary(_card(), signer="op", committed_at="t")
    got = inv.read_summary(BOOK)
    assert got is not None and got["book_uuid"] == BOOK
    assert inv.read_summary("00000000-never-listed") is None          # unlisted is a choice, not an error


def test_name_only_card_is_legitimate(tmp_path):
    # Listing altitude is the custodian's choice — a card with ONLY the requireds (no abstract/structure/
    # affordances) validates and files; the optional layers must be absent, not null-stuffed.
    inv, _ = _inv(tmp_path)
    bare = build_book_summary(BOOK, 7, "A sensitive book — ask before reading.",
                              summarized_by="5Actant", as_of_root_kuri=ROOT, summarized_at=NOW)
    for layer in ("abstract", "structure", "affordances", "as_of_commit"):
        assert layer not in bare                                      # included only when given
    inv.file_summary(bare, signer="op", committed_at="t")
    assert inv.read_summary(BOOK)["one_liner"].startswith("A sensitive book")


def test_build_book_summary_rejects_empty_requireds(tmp_path):
    with pytest.raises(ValueError):
        build_book_summary(BOOK, 7, "", summarized_by="5A", as_of_root_kuri=ROOT, summarized_at=NOW)   # no scan line
    with pytest.raises(ValueError):
        build_book_summary(BOOK, 7, "x", summarized_by="5A", as_of_root_kuri="", summarized_at=NOW)    # unpinned
    with pytest.raises(ValueError):
        build_book_summary("", 7, "x", summarized_by="5A", as_of_root_kuri=ROOT, summarized_at=NOW)    # no book
    with pytest.raises(ValueError):
        build_book_summary(BOOK, None, "x", summarized_by="5A", as_of_root_kuri=ROOT, summarized_at=NOW)  # no channel
    with pytest.raises(ValueError):
        build_book_summary(BOOK, 7, "x", summarized_by="", as_of_root_kuri=ROOT, summarized_at=NOW)    # no claimant
    with pytest.raises(ValueError):
        build_book_summary(BOOK, 7, "x", summarized_by="5A", as_of_root_kuri=ROOT, summarized_at="")   # no clock


def test_missing_required_field_is_rejected_by_the_schema(tmp_path):
    inv, _ = _inv(tmp_path)
    bad = _card()
    del bad["summarized_by"]                                          # drop a required field post-build
    with pytest.raises(YObjValidationError):
        inv.file_summary(bad, signer="op", committed_at="t")


def test_card_uuid_must_equal_book_uuid(tmp_path):
    inv, _ = _inv(tmp_path)
    # The identity contract (`uuid` IS `book_uuid`) lives in the builder, but the schema validates the two
    # as independent strings — and the directory is a tier-shared surface. A decoupled pair would file at
    # the WRONG shard: orphaning its own book's leaf, or shadowing another book's (directory poisoning).
    bad = _card()
    bad["uuid"] = "deadbeef-0000-4000-8000-000000000001"              # tamper past the builder's coupling
    with pytest.raises(ValueError, match="must equal book_uuid"):
        inv.file_summary(bad, signer="op", committed_at="t")
    assert inv.list_summaries() == []                                 # nothing landed — the door held


def test_summary_is_stale_is_the_measurable_pin(tmp_path):
    card = _card()
    assert summary_is_stale(card, ROOT) is False                      # pins match — the card describes NOW
    assert summary_is_stale(card, None) is False                      # no current root = ignorance, not staleness
    assert summary_is_stale(card, "") is False
    assert summary_is_stale(card, "kuri://root-v2") is True           # the book moved past the pin


def test_define_summary_type_is_idempotent(tmp_path):
    inv, _ = _inv(tmp_path)
    inv.define_summary_type(signer="op", committed_at="t")            # second define (first ran in _inv)
    inv.file_summary(_card(), signer="op", committed_at="t")          # filing still validates + lands
    assert len(inv.list_summaries()) == 1


def test_directory_stays_out_of_the_infra_census_even_after_reload(tmp_path):
    from content.device import build_device
    inv, chain = _inv(tmp_path)
    inv.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")   # an infra record
    inv.file_summary(_card(), signer="op", committed_at="t")
    inv.anchor(signer="op", committed_at="t")
    root = inv.root_kuri

    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    reloaded = build_stack(cfg, chain_client=chain, content_key=b"k" * 32).inventory
    reloaded.load(root)
    assert reloaded.assets_by_folder()["devices"] == ["dev-1"]        # infra survives
    assert "directory" not in reloaded.assets_by_folder()             # cards NOT in the census
    assert [c["book_uuid"] for c in reloaded.list_summaries()] == [BOOK]   # but still discoverable
