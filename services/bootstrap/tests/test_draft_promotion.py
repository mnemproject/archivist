"""B4 — `draft` as a top-level deployment sibling + the local materialised layout (build plan #211).

Round-trip acceptance: lay out a draft item in the SHAPE the reference example uses
(`draft/reference/talks/2008/06/` — media + a subtitle track + `.info.json` + `.license.md` + a report,
all co-located with a kuri-free `.list.yobj.json`), confirm the structure audit passes on that tree
UNCHANGED, then PROMOTE it into a real archive through kilai (`KilaiLocal.file_many`/`.commit`/`.push` —
never a second write path) and confirm a cold, independent reader over the ORIGIN's own store gets back
byte-identical content — while the draft's own bookkeeping sidecars (never promoted) are absent there.

Same harness as `test_kilai_local.py`: two `build_stack`s over ONE faithful `MetariumFake` double, so
this proves the real thing (real commit-thread lock + custodian CAS + arikuri set), never a mock of
kilai itself — the promotion path is exercised through the SAME `KilaiLocal` every other kilai test uses.
"""
from __future__ import annotations

import hashlib
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))                    # the shared faithful chain double

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content import draft  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.gitbook import GitBook  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402
from content.navigate import NotInTree  # noqa: E402
from content.shard_audit import audit_paths  # noqa: E402

T1, T2 = "2026-07-06T10:00:00Z", "2026-07-28T09:00:00Z"
AUTHOR = {"address": "5OperatorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "authored_at": T1}
KEY = generate_key()
CID = 1
BOOK = "BK"
ITEM_FOLDER = "reference/talks/2008/06"

# Hard-coded round-trip literals — the test's OWN expectations, never derived from `content.draft` or
# from re-reading the draft tree the code under test wrote (trap #3: a test that reads its expected
# value from the code under test cannot detect a change in that code).
MEDIA_BYTES = b"FAKE-MP4-BYTES-Google-IO-2008-talk-v1"
SUBTITLE_BYTES = b"1\n00:00:00,000 --> 00:00:02,000\nHello, Google I/O.\n"
INFO_BYTES = b'{"title": "Google I/O 2008 - Python, Django, and App Engine", "uploader": "Google for Developers"}'
LICENSE_BYTES = b"# Licence\n\nStandard YouTube License (recorded faithfully; not a reuse grant).\n"
REPORT_BYTES = b"# archive_process_report\n\ntier: personal-reference\nnon_distributable: true\n"
MEDIA_SHA256 = hashlib.sha256(MEDIA_BYTES).hexdigest()


def _stack(chain, tmp_path, name):
    cfg = default_config("local", storage_dir=str(tmp_path / name),
                         index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


def _origin(tmp_path):
    """An origin with ONE pre-existing, anchored commit — proves promotion never disturbs it."""
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    s = _stack(chain, tmp_path, "origin")
    s.vcs_init(BOOK, CID, key=KEY, signer="op", committed_at=T1)
    s.commit(BOOK, "/worktrees/main/docs/a.txt", b"alpha", CID, key=KEY, signer="op", committed_at=T1)
    s.vcs_commit(BOOK, CID, "main", "c1", key=KEY, signer="op", author=AUTHOR, committed_at=T1)
    return s, chain


def _clone(tmp_path, origin_stack, chain):
    return KilaiLocal.clone(origin_book_uuid=BOOK, origin_channel_id=CID, origin_stack=origin_stack,
                            local_stack=_stack(chain, tmp_path, "local"), key=KEY,
                            project_path=str(tmp_path / "clone-project.json"), signer="op")


def _origin_read(origin_stack, chain, path):
    """A cold ORIGIN-SIDE reader: a FRESH stack over origin's OWN store, loaded at the live chain root —
    proves the promotion push shipped the closure, not just flipped a root. Independent of `KilaiLocal`
    and of the `draft` module: this is the SAME technique `test_kilai_local.py` uses for every push."""
    fresh = build_stack(default_config("local", storage_dir=str(origin_stack.config.storage_dir),
                                       inventory_channel_id=CID), chain_client=chain, content_key=KEY)
    book = fresh._book(BOOK, CID)
    book.load(chain.custodian_metadata[CID])
    return GitBook(book, key=KEY).read("main", path, key=KEY)


def _drafted_item(tmp_path):
    root = draft.draft_root(base=str(tmp_path / "draft"))
    item = draft.DraftItem(
        folder=ITEM_FOLDER,
        media=draft.DraftFile(name="talk.mp4", data=MEDIA_BYTES),
        companions=(
            draft.DraftFile(name="talk.en.srt", data=SUBTITLE_BYTES),
            draft.DraftFile(name=".info.json", data=INFO_BYTES),
            draft.DraftFile(name=".license.md", data=LICENSE_BYTES),
            draft.DraftFile(name="report.md", data=REPORT_BYTES),
        ),
        metadata={"license": "Standard YouTube License", "tier": "personal-reference",
                  "non_distributable": True},
    )
    laid = draft.lay_out_item(root, item)
    return root, item, laid


# ---- the local materialised layout -------------------------------------------------------------------

def test_draft_root_is_a_top_level_sibling_not_address_scoped(tmp_path):
    root = draft.draft_root(base=str(tmp_path / "draft"))
    assert root == tmp_path / "draft"                    # no address/archive segment anywhere in it


def test_draft_root_defaults_under_home_unless_overridden(monkeypatch):
    monkeypatch.delenv("MNEM_ARCHIVIST_DRAFT_ROOT", raising=False)
    assert draft.draft_root() == __import__("pathlib").Path.home() / ".mnem-archivist" / "draft"


def test_lay_out_item_co_locates_media_and_its_yobj_sidecar(tmp_path):
    root, item, laid = _drafted_item(tmp_path)
    assert laid.media_path.parent == laid.sidecar_path.parent == laid.folder     # SAME folder
    assert laid.media_path.read_bytes() == MEDIA_BYTES
    assert laid.folder == root / ITEM_FOLDER                                    # mirrors sub-folder shape


def test_sidecar_names_media_by_filename_not_kuri(tmp_path):
    import json
    _root, _item, laid = _drafted_item(tmp_path)
    sidecar = json.loads(laid.sidecar_path.read_text())
    assert sidecar["media_path"] == "talk.mp4"          # no kuri indirection — a filename in the same dir
    assert "kuri" not in sidecar
    assert sidecar["sha256"] == MEDIA_SHA256
    assert sidecar["non_distributable"] is True


def test_list_sidecar_is_kuri_free(tmp_path):
    import json
    _root, _item, laid = _drafted_item(tmp_path)
    listing = json.loads(laid.list_path.read_text())
    assert listing["ytype"] == "/ytypes/list/"
    names = {it["yobj_name"] for it in listing["items"]}
    assert names == {"talk_mp4", "talk_mp4_yobj_json", "talk_en_srt", "info_json", "license_md",
                     "report_md"}
    assert all("kuri" not in it for it in listing["items"])       # no chain locally — no kuri anywhere


def test_audit_taxonomy_passes_on_the_local_draft_tree_unchanged(tmp_path):
    _root, item, laid = _drafted_item(tmp_path)
    paths = draft.draft_leaf_paths(laid, item.folder)
    report = audit_paths(paths, checked_at=T2)
    assert report["violations"] == []
    verdicts = {f["folder"]: f["verdict"] for f in report["folders"]}
    assert verdicts["/reference"] == "sharded"          # the numeric "06" parent buckets every leaf here
    # laying out the item never renamed/moved anything — the paths audited are exactly what's on disk
    assert set(paths) == {f"/{ITEM_FOLDER}/{p.name}" for p in laid.content_paths()
                          + [laid.sidecar_path, laid.list_path]}


# ---- promotion, through kilai, round-tripping to a real archive and back ------------------------------

def test_promotion_lands_through_kilai_and_round_trips_byte_identical(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _clone(tmp_path, origin_s, chain)
    _root, item, laid = _drafted_item(tmp_path)

    res = draft.promote_item(kl, "main", laid, item.folder, author=AUTHOR, committed_at=T2, signer="op")
    assert res.kind == "fast_forward"

    # pre-existing origin content is untouched
    assert _origin_read(origin_s, chain, "docs/a.txt") == b"alpha"

    # the promoted content — read back COLD, off origin's own store, independent of `draft`/`KilaiLocal`
    assert _origin_read(origin_s, chain, f"{ITEM_FOLDER}/talk.mp4") == MEDIA_BYTES
    assert _origin_read(origin_s, chain, f"{ITEM_FOLDER}/talk.en.srt") == SUBTITLE_BYTES
    assert _origin_read(origin_s, chain, f"{ITEM_FOLDER}/.info.json") == INFO_BYTES
    assert _origin_read(origin_s, chain, f"{ITEM_FOLDER}/.license.md") == LICENSE_BYTES
    assert _origin_read(origin_s, chain, f"{ITEM_FOLDER}/report.md") == REPORT_BYTES

    # the draft's OWN bookkeeping never crossed — promotion creates the REAL yObjs, it does not copy
    # the fake ones (the real folder listing is what the archive's cascade built from the leaves above)
    with pytest.raises(NotInTree):
        _origin_read(origin_s, chain, f"{ITEM_FOLDER}/talk.mp4{draft.YOBJ_SIDECAR_SUFFIX}")
    with pytest.raises(NotInTree):
        _origin_read(origin_s, chain, f"{ITEM_FOLDER}/{draft.LIST_SIDECAR_NAME}")


def test_promotion_never_mutates_the_local_draft_tree(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _clone(tmp_path, origin_s, chain)
    _root, item, laid = _drafted_item(tmp_path)
    before = {p: p.read_bytes() for p in [laid.media_path, laid.sidecar_path, laid.list_path,
                                          *laid.companion_paths]}

    draft.promote_item(kl, "main", laid, item.folder, author=AUTHOR, committed_at=T2, signer="op")

    after = {p: p.read_bytes() for p in before}
    assert after == before                              # the draft on disk is exactly as it was
    # …and it STILL passes the audit, unchanged, after promotion (the acceptance criterion's wording)
    report = audit_paths(draft.draft_leaf_paths(laid, item.folder), checked_at=T2)
    assert report["violations"] == []


def test_promote_item_with_nothing_to_promote_fails_loud(tmp_path):
    """`promote_item` only ever asks its item for `content_paths()` — a duck-typed item with none
    (e.g. a folder that turned out to hold no real content) must fail loud, never silently no-op."""
    origin_s, chain = _origin(tmp_path)
    kl = _clone(tmp_path, origin_s, chain)

    class _EmptyItem:
        folder = "reference/talks/2008/06"

        def content_paths(self):
            return []

    with pytest.raises(ValueError):
        draft.promote_item(kl, "main", _EmptyItem(), ITEM_FOLDER, author=AUTHOR, committed_at=T2,
                           signer="op")
