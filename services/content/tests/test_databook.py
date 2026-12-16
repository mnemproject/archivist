"""Databook — the generic typed-record discipline (define/file/list + pending + anchor).

The extraction contract (docs/structure-and-boundaries.md §2/§7): the book OWNS its changelog —
every write verb tracks its own leaf delta, and `anchor()`'s commit `documents`/`leaf_kuris` are
built from that changelog, so an untracked leaf (the F2 bug class) has no representation. The
type-def leaf and the record leaf ride the SAME anchor symmetrically.
"""
import json

import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import Databook
from content.store import ContentStore, LocalDirBackend


class ChainedMnembook:
    """The minimal anchor-capable chain surface (arikuris + CAS + commit head) — the same shape
    as the physical suite's fake, kept local so content tests stay self-contained."""

    def __init__(self):
        self.arikuris = {}
        self.root = None
        self.head = None
        self.size = 0
        self.locked = None

    def add_arikuri(self, kuri, channel_id, *, signer, idempotent=False):
        if idempotent and kuri in self.arikuris.get(channel_id, []):
            return
        self.arikuris.setdefault(channel_id, []).append(kuri)

    def list_arikuris(self, channel_id):
        return list(self.arikuris.get(channel_id, []))

    def has_arikuri(self, kuri, channel_id):
        return kuri in self.arikuris.get(channel_id, [])

    def channel_custodian_metadata(self, channel_id):
        return self.root

    def channel_commit_head(self, channel_id):
        return self.head

    def channel_commit_size(self, channel_id):
        return self.size

    def request_commit_lock(self, channel_id, *, signer):
        assert self.locked is None
        self.locked = signer

    def release_commit_lock(self, channel_id, *, signer):
        self.locked = None

    def update_custodian_metadata(self, channel_id, *, from_kuri, to_kuri, commit_kuri,
                                  commit_receipt=None, commit_size=0, release_lock=False,
                                  signer=None):
        assert from_kuri == (self.root or ""), "stale CAS base"
        self.root, self.head, self.size = to_kuri, commit_kuri, commit_size
        if release_lock:
            self.locked = None


NOTE_TYPE = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "dbnote", "label": "Db Note",
    "description": "test-local note", "kind": "concrete", "final": False, "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object", "properties": {"body": {"type": "string"}},
               "required": ["body"]},
}


def _note(body="hello"):
    return {"ytype": "/ytypes/dbnote/", "ytype_label": "Db Note", "name": "n1", "label": "n",
            "description": "d", "uuid": "11111111-2222-4333-8444-555555555555", "graph": [],
            "body": body}


@pytest.fixture()
def book(tmp_path):
    chain = ChainedMnembook()
    archiver = Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain)
    b = Databook(archiver, channel_id=9, book_uuid="DBK", key=generate_key())
    b.chain = chain  # test hook
    return b


def test_define_type_tracks_pending_and_is_idempotent(book):
    rec = book.define_type(NOTE_TYPE, signer="s")
    assert rec is not None and rec["change"] == "added"
    assert rec["path"] == "/.ytypes/dbnote.ytype" and rec["kuri"].startswith("blake3://")
    assert rec in book.pending                                   # tracked, not just returned
    assert book.define_type(NOTE_TYPE, signer="s") is None       # if_absent: second call no-ops
    assert len(book.pending) == 1


# ---- if_absent is REGISTER-OR-UPGRADE, not register-if-missing (#411 F1) ------------------------------
# `file_record` validates strict (`additionalProperties: False`) against the schema resolved from THIS
# book's own `/.ytypes/<name>.ytype`. If-absent-only registration therefore made a newly-added property
# un-fileable on every book an older build provisioned. Registration now compares `$version` and upgrades.

def _v(doc, version, **props):
    import copy
    out = copy.deepcopy(doc)
    out["$version"] = version
    out["schema"]["properties"].update(props)
    return out


def test_define_type_upgrades_a_stale_copy_so_the_new_field_files(book):
    book.define_type(NOTE_TYPE, signer="s")                          # the book is at 1.0.0
    v2 = _v(NOTE_TYPE, "1.1.0", tag={"type": "string"})
    rec = book.define_type(v2, signer="s")
    assert rec is not None and rec["change"] == "modified"            # superseded in place, not skipped
    book.file_record(dict(_note(), tag="x"), "/notes/n1.yobj", signer="s")   # raises on the 1.0.0 doc
    assert json.loads(book.retrieve("/notes/n1.yobj"))["tag"] == "x"
    assert book.define_type(v2, signer="s") is None                  # now current → no-op


def test_define_type_never_downgrades_a_copy_that_is_ahead(book):
    book.define_type(_v(NOTE_TYPE, "2.0.0", future={"type": "string"}), signer="s")
    assert book.define_type(NOTE_TYPE, signer="s") is None           # ours is OLDER → leave theirs alone
    doc = json.loads(book.retrieve("/.ytypes/dbnote.ytype"))
    assert doc["$version"] == "2.0.0" and "future" in doc["schema"]["properties"]


def test_define_type_if_absent_false_still_supersedes_version_blind(book):
    book.define_type(_v(NOTE_TYPE, "2.0.0"), signer="s")
    rec = book.define_type(NOTE_TYPE, signer="s", if_absent=False)    # a DELIBERATE re-definition
    assert rec is not None and rec["change"] == "modified"
    assert json.loads(book.retrieve("/.ytypes/dbnote.ytype"))["$version"] == "1.0.0"


def test_file_record_validates_tracks_and_supersedes(book):
    book.define_type(NOTE_TYPE, signer="s")
    kuri, path = book.file_record(_note(), "/notes/n1.yobj", signer="s")
    assert path == "/notes/n1.yobj"
    assert [d["change"] for d in book.pending] == ["added", "added"]
    kuri2, _ = book.file_record(_note("v2"), "/notes/n1.yobj", signer="s")
    assert kuri2 != kuri
    assert book.pending[-1]["change"] == "modified"
    bad = _note()
    del bad["body"]
    with pytest.raises(ValueError):
        book.file_record(bad, "/notes/bad.yobj", signer="s")     # the single gate holds
    assert book.read_record("/notes/n1.yobj")["body"] == "v2"
    assert book.list_records("notes")[0]["ytype_version"] == "1.0.0"   # stamped at the gate


def test_anchor_attests_exactly_the_pending_changelog(book):
    book.define_type(NOTE_TYPE, signer="s")
    book.file_record(_note(), "/notes/n1.yobj", signer="s")
    pending = list(book.pending)
    commit_kuri = book.anchor(signer="s", committed_at="2026-07-20T00:00:00Z")
    assert commit_kuri and book.pending == ()                    # changelog consumed by the anchor
    assert book.chain.root == book.root_kuri                     # CAS advanced to the book root
    commit = json.loads(book._tree.store.get(commit_kuri))
    docs = {(d["path"], d["kuri"]) for d in commit["documents"]}
    assert docs == {(d["path"], d["kuri"]) for d in pending}     # typedef + record, symmetrically
    assert any(p == "/.ytypes/dbnote.ytype" for p, _ in docs)    # the F2 leaf rides the manifest
    # idempotent: nothing new filed -> no second commit
    assert book.anchor(signer="s", committed_at="2026-07-20T00:00:01Z") is None


def test_public_record_roundtrip(book):
    book.define_type(NOTE_TYPE, signer="s")
    _kuri, path = book.file_record(_note(), "/notes/pub.yobj", signer="s", public=True)
    raw = json.loads(book.read_public(path))                     # plaintext, no book key needed
    assert raw["body"] == "hello"


def test_fresh_instance_resumes_anchored_book(tmp_path):
    chain = ChainedMnembook()
    key = generate_key()
    store_dir = str(tmp_path)
    a1 = Archiver(ContentStore(LocalDirBackend(store_dir)), chain)
    b1 = Databook(a1, channel_id=9, book_uuid="DBK", key=key)
    b1.define_type(NOTE_TYPE, signer="s")
    b1.file_record(_note(), "/notes/n1.yobj", signer="s")
    b1.anchor(signer="s", committed_at="2026-07-20T00:00:00Z")
    # a second instance over the same store, no repository: freshens from the chain root
    a2 = Archiver(ContentStore(LocalDirBackend(store_dir)), chain)
    b2 = Databook(a2, channel_id=9, book_uuid="DBK", key=key)
    assert b2.list_records("notes")[0]["body"] == "hello"        # _ensure_current loaded the anchor
    assert b2.define_type(NOTE_TYPE, signer="s") is None         # typedef visible across processes


# ---- the commit yObj must be ATTRIBUTABLE (the `path_history` signer:None finding) -------------------


class _Signer:
    """The minimum `build_commit` looks for — `.ss58_address` + `.sign` — with a RANDOMIZED signature,
    because the real one is. sr25519 signing here produces a different signature over identical bytes
    every time (measured: five distinct signatures over one message), and that is the property this
    fake has to reproduce: a double that signed deterministically would hide the re-drive cost of
    signing, which is the thing worth knowing about this change."""

    ss58_address = "5Hb5XFssPqSFBJJQbbPNRxYnsb7jwKDjAeP33fkmqMhymARm"

    def __init__(self):
        self.n = 0
        self.signed: list[bytes] = []

    def sign(self, message: bytes) -> bytes:
        self.n += 1
        self.signed.append(message)
        return b"\xab" * 63 + bytes([self.n])          # differs per call, like the real thing


def _committed(book, kuri):
    import json
    return json.loads(bytes(book.archiver.store.get(kuri)).decode("utf-8"))


def test_anchor_SIGNS_the_commit_yobj_not_only_the_extrinsic(book):
    """THE DEFECT. `anchor` passed its signer to `commit_root` — the extrinsic — and NOT to
    `build_commit`, so the commit it wrote carried no `signer`. Every commit on every book anchored
    through here was unattributed, while `stack.anchor_book` passed both all along.

    It surfaced through `path_history`, which reported `signer: None` for every version of a
    request-book leaf: a timeline in which nobody can be named. `build_commit`'s contract is that a
    signed commit is "attributable object-by-object with no database", and that holds only if the
    signer reaches it.

    Mutation: drop `signer=signer` from the `build_commit` call -> RED.
    """
    signer = _Signer()
    book.define_type(NOTE_TYPE, signer=signer)
    book.file_record(_note(), "/notes/n1.yobj", signer=signer)
    kuri = book.anchor(signer=signer, committed_at="2026-08-23T10:00:00Z")
    assert kuri, "the anchor produced no commit"

    commit = _committed(book, kuri)
    assert commit.get("signer") == _Signer.ss58_address, (
        "the commit yObj carries no signer, so its history is unattributable")
    assert commit.get("signature"), "signed but no signature field"
    # AND THE SIGNATURE COVERS THE COMMIT, not some other bytes: `build_commit` signs the canonical
    # JSON with the signature field ABSENT, so what was handed to `.sign` must be exactly that.
    from content.commit import canonical_json
    unsigned = {k: v for k, v in commit.items() if k != "signature"}
    assert signer.signed[-1] == canonical_json(unsigned).encode("utf-8"), (
        "the signature does not cover this commit's own canonical bytes")


def test_anchor_carries_a_SUMMARY_when_the_caller_writes_one(book):
    """Attribution answers "who"; only the summary answers "what". `path_history` reads `title` off the
    commit's `summary`, so without one every row of a timeline has an empty subject.

    Mutation: drop `summary=summary` from the `build_commit` call -> RED."""
    signer = _Signer()
    book.define_type(NOTE_TYPE, signer=signer)
    book.file_record(_note(), "/notes/n1.yobj", signer=signer)
    kuri = book.anchor(signer=signer, committed_at="2026-08-23T10:00:00Z",
                       summary="requests: file pull request #7")
    commit = _committed(book, kuri)
    assert (commit.get("summary") or {}).get("title") == "requests: file pull request #7"


def test_a_version_of_a_leaf_now_REPORTS_who_and_what(book):
    """END TO END, through the reader that exposed the gap. A row-level assertion on the commit yObj
    would pass while `path_history` still reported None — it reads `signer` off the commit ROOT and
    `title` off `summary`, and getting either location wrong is a silent None. So the pin goes through
    the consumer."""
    from content.commit import path_history

    signer = _Signer()
    book.define_type(NOTE_TYPE, signer=signer)
    _kuri, path = book.file_record(_note(), "/notes/n1.yobj", signer=signer)
    head = book.anchor(signer=signer, committed_at="2026-08-23T10:00:00Z",
                       summary="notes: the first note")
    out = path_history(book.archiver.store, head, path)
    assert out["versions"], f"no version recorded for {path}"
    v = out["versions"][0]
    assert v["signer"] == _Signer.ss58_address, "path_history still reports an unattributed version"
    assert v["title"] == "notes: the first note"


def test_signing_makes_a_REBUILT_commit_a_DIFFERENT_kuri_and_that_is_the_known_cost(book):
    """THE COST, PINNED SO NOBODY LATER ASSUMES OTHERWISE. sr25519 signatures are randomized, so a
    signed commit yObj is not byte-identical when rebuilt: a re-driven anchor stores a NEW blob and
    orphans the old one, where an unsigned one would have landed on the same kuri as a no-op.

    `stable_commit_head` exists to make a re-drive byte-stable and its docstring said so flatly — a
    claim that was already only true of UNSIGNED commits, since `stack.anchor_book` has signed all
    along. This test is here so that anyone who writes dedupe logic keyed on a commit kuri finds out
    from a test rather than from orphans accruing in a store.
    """
    from content.commit import build_commit, canonical_json

    signer = _Signer()
    args = dict(seq=1, from_root=None, to_root="blake3://" + "ab" * 32, previous_commit_kuri=None,
                documents=[], changed=[], committed_at="2026-08-23T10:00:00Z", book="DBK")
    a = canonical_json(build_commit(**args, signer=signer))
    b = canonical_json(build_commit(**args, signer=signer))
    assert a != b, "this fake signs deterministically — it no longer models the real signer"
    # the same inputs UNSIGNED are byte-identical, which is what the re-drive property relied on
    assert canonical_json(build_commit(**args)) == canonical_json(build_commit(**args))


def test_retrieve_leaf_reads_a_record_by_kuri_WITHOUT_loading_the_tree(tmp_path):
    """**THE READ THAT MADE A PAGE COST 26 SECONDS AFTER EVERY COMMIT.** A reader resolved each record's
    path by loading the whole tree; the index projects every path's leaf kuri, so that load is avoidable
    only if a record can be read BY its leaf kuri. Two directions: the bytes equal `retrieve(path)`'s,
    and a fresh instance that reads this way is still UNLOADED afterwards — or nothing was avoided."""
    chain = ChainedMnembook()
    key = generate_key()
    store_dir = str(tmp_path)
    writer = Databook(Archiver(ContentStore(LocalDirBackend(store_dir)), chain),
                      channel_id=9, book_uuid="DBK", key=key)
    writer.define_type(NOTE_TYPE, signer="s")
    writer.file_record(_note("by kuri"), "/notes/n1.yobj", signer="s")
    writer.anchor(signer="s", committed_at="2026-07-20T00:00:00Z")
    leaf = writer._tree.resolve("/notes/n1.yobj")
    expected = writer.retrieve("/notes/n1.yobj")

    reader = Databook(Archiver(ContentStore(LocalDirBackend(store_dir)), chain),
                      channel_id=9, book_uuid="DBK", key=key)
    assert reader._tree.root_kuri is None, "the fresh reader was already loaded — the test is void"
    assert reader.retrieve_leaf(leaf) == expected
    assert json.loads(reader.retrieve_leaf(leaf))["body"] == "by kuri"
    assert reader._tree.root_kuri is None, "reading by kuri loaded the tree anyway"
