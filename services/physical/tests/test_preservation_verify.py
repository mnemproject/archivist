"""Phase 4 (4b): verify / fixity — re-derive a book's tree from its medium and check it against the
storage record's `fixity_anchor`. A clean re-derivation stamps `last_verified` (a new storage-record
version); bit-rot (a missing/corrupt blob on the medium) returns a "restore from a replica" signal and
does NOT stamp — a rotting copy must never look freshly-verified."""
from _invkit import book_store, make_book
from content.leaf import build_document_leaf
from content.storage import build_storage
from content.store import ContentStore, LocalDirBackend
from content.tree import Entry, build_list_yobj, canonical_json
from physical.preservation import FixityResult, verify_fixity

BOOK = "mnem://BK/objects/"


def _accession(inv, store, root, *, serial="WD-1"):
    """File a storage record (the medium) bound to `root` as its fixity anchor; return its accession #."""
    rec = build_storage("harddisk", status="online", fixity_anchor=root, stores=BOOK,
                        serial_number=serial, accessioned_at="2026-06-27", media_lifetime="P5Y")
    inv.put_asset(rec["uuid"], rec, signer="op")
    return rec["uuid"]


def test_clean_medium_verifies_and_stamps_last_verified(tmp_path):
    inv = make_book(tmp_path / "inv")
    store, root = book_store(tmp_path / "medium")
    acc = _accession(inv, store, root)

    res = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-01")

    assert isinstance(res, FixityResult)
    assert res.intact and res.missing == [] and res.last_verified == "2026-09-01"
    # the stamp is persisted as a NEW version of the same storage record
    assert inv.get_asset(acc)["last_verified"] == "2026-09-01"


def test_bit_rot_is_flagged_and_not_stamped(tmp_path):
    inv = make_book(tmp_path / "inv")
    store, root = book_store(tmp_path / "medium")
    acc = _accession(inv, store, root)
    # rot: drop a blob the tree references -> the medium can no longer re-derive the root
    a_leaf = store.put(b"aaa")
    store.delete(a_leaf)

    res = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-01")

    assert not res.intact and res.missing                      # a clear failure signal...
    assert "replica" in res.message.lower()                    # ...that points at restore-from-replica
    assert "last_verified" not in inv.get_asset(acc)           # NOT stamped — the copy isn't trustworthy


def test_corrupt_blob_is_flagged(tmp_path):
    inv = make_book(tmp_path / "inv")
    store, root = book_store(tmp_path / "medium")
    acc = _accession(inv, store, root)
    # tamper a leaf at rest -> the integrity re-hash on read rejects it
    a_leaf = store.put(b"aaa")
    store.backend._path(a_leaf).write_bytes(b"tampered")

    res = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-01")
    assert not res.intact and "last_verified" not in inv.get_asset(acc)


# ---- content-aware fixity: a media book's sealed bytes hang off source.ypath, NOT a tree child, so a
#      structure-only verify (the old default) says "intact" even when the bytes are gone (530MB→23KB trap).
#      Passing home_book_uuid re-derives those blobs too, so intact means the CONTENT survived. ----
BK = "BK"
VIDEO = b"\x00sealed media\x00" * 4000


def _content_book_store(dir_path):
    """A minimal ingest-model book on a real medium: root folder → one document leaf yObj → its SEPARATE
    sealed content blob (referenced only by source.ypath). Returns (store, root_kuri, content_kuri)."""
    store = ContentStore(LocalDirBackend(str(dir_path)))
    content_kuri = store.put(VIDEO)                                    # the sealed media, addressed separately
    leaf = build_document_leaf(BK, content_kuri, mime_type="video/mp4", native_path="/clip.mp4")
    leaf_kuri = store.put(canonical_json(leaf).encode("utf-8"))
    root = build_list_yobj("/", [Entry(name="clip.mp4", ytype="/ytypes/document/", yobj="/clip.mp4",
                                        kuri=leaf_kuri, label="/clip.mp4")])
    return store, store.put(canonical_json(root).encode("utf-8")), content_kuri


def test_verify_fixity_is_content_aware_when_given_home_book_uuid(tmp_path):
    inv = make_book(tmp_path / "inv")
    store, root, content_kuri = _content_book_store(tmp_path / "medium")
    acc = _accession(inv, store, root)
    store.delete(content_kuri)                                         # the sealed bytes rot away

    # structure-only (default): the folder + leaf yObj are intact, so the OLD check falsely passes...
    struct = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-01")
    assert struct.intact                                              # the 530MB→23KB trap, reproduced

    # ...but content-aware verify re-derives the source.ypath blob and CATCHES the missing media
    aware = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-02", home_book_uuid=BK)
    assert not aware.intact and content_kuri in aware.missing
    assert inv.get_asset(acc).get("last_verified") != "2026-09-02"    # a rotten media book is NOT stamped


# ---- policy-aware fixity (rollout step 5, docs/channel-commit-policy.md §verification): passing the
#      chain runs the ONE verify_book entrypoint too, so "verified" here == verified at the watcher. ----

class _PolicyChain:
    """The verify_book read surface: policy struct + anchored root + head + arikuri set."""

    def __init__(self, granularity="Minimal"):
        self.policy = {"granularity": granularity, "authorized_committer": None,
                       "max_anchor_lag": None}
        self.root = None
        self.head = None
        self.arikuris: set = set()

    def channel_commit_policy(self, _cid):
        return dict(self.policy)

    def channel_custodian_metadata(self, _cid):
        return self.root

    def channel_commit_head(self, _cid):
        return self.head

    def has_arikuri(self, kuri, _cid):
        return kuri in self.arikuris

    def list_arikuris(self, _cid):
        return sorted(self.arikuris)


def _anchor_on(chain, store, root, *, seq=0, prev=None, from_root=None):
    """One anchored commit over `root`, the way the pallet lands it (root+commit as arikuris)."""
    from content.commit import build_commit
    c = build_commit(seq=seq, from_root=from_root, to_root=root, previous_commit_kuri=prev,
                     documents=[], changed=[], committed_at="t", book=BK)
    kuri = store.put(canonical_json(c).encode("utf-8"))
    chain.root, chain.head = root, kuri
    chain.arikuris |= {root, kuri}
    return kuri


def test_policy_aware_fixity_at_the_live_root_runs_verify_book(tmp_path):
    inv = make_book(tmp_path / "inv")
    store, root = book_store(tmp_path / "medium")
    acc = _accession(inv, store, root)
    chain = _PolicyChain()
    _anchor_on(chain, store, root)

    res = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-01",
                        chain=chain, channel_id=9)
    assert res.intact and res.policy_report is not None and res.policy_report.ok
    assert inv.get_asset(acc)["last_verified"] == "2026-09-01"


def test_policy_violation_fails_fixity_and_never_stamps(tmp_path):
    """A medium at an OLDER anchor than the live chain root is a healthy SNAPSHOT while its root is
    chain-attested (arikuris are append-only) — but a root the chain NEVER anchored is not a
    preserved state of the book, no matter how cleanly its tree re-derives. Store fixity alone
    would stamp it — the false-all-clear this wiring closes."""
    inv = make_book(tmp_path / "inv")
    store, root = book_store(tmp_path / "medium")
    acc = _accession(inv, store, root)
    chain = _PolicyChain()
    _anchor_on(chain, store, root)
    chain.root = "blake3://" + "ee" * 32          # the chain moved past the medium's anchor
    chain.arikuris.add(chain.root)

    res = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-01",
                        chain=chain, channel_id=9)
    # the anchor is now a SNAPSHOT (chain moved past it) — still attested, so this passes...
    assert res.intact and "predates the live root" in res.policy_report.checked["snapshot_root_attested"]

    chain.arikuris.discard(root)                  # ...but a root the chain NEVER attested fails
    res2 = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-02",
                         chain=chain, channel_id=9)
    assert not res2.intact and res2.policy_report is not None
    assert not res2.policy_report.ok
    assert inv.get_asset(acc).get("last_verified") != "2026-09-02"     # never stamped


def test_policy_aware_fixity_flags_broken_content_promise(tmp_path):
    """A Content channel whose anchored commit promises a leaf the chain never got: the medium's
    bytes are all present (store fixity clean) yet the book does NOT verify."""
    from content.commit import build_commit
    inv = make_book(tmp_path / "inv")
    store, root = book_store(tmp_path / "medium")
    acc = _accession(inv, store, root)
    chain = _PolicyChain(granularity="Content")
    leaf_kuri = store.put(b"promised leaf bytes")
    c = build_commit(seq=0, from_root=None, to_root=root, previous_commit_kuri=None,
                     documents=[{"path": "/p.txt", "kuri": leaf_kuri, "change": "added"}],
                     changed=[], committed_at="t", book=BK)
    head = store.put(canonical_json(c).encode("utf-8"))
    chain.root, chain.head = root, head
    chain.arikuris |= {root, head}                 # the leaf arikuri NEVER landed — promise broken

    res = verify_fixity(inv, acc, store, signer="op", last_verified="2026-09-01",
                        chain=chain, channel_id=9)
    assert not res.intact and leaf_kuri in res.missing
    assert "policy" in res.message
    assert "last_verified" not in inv.get_asset(acc)
