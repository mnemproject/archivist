"""KilaiLocal — the local, throwaway worktree over an origin book (slice A of the treebook design).

The robustness core mirrors the Phase-0 discipline: a push onto a MOVED origin reconciles by MERGE
(never rebase, never a force-flip) with the anchor's CAS base PINNED to the observed root — so a
concurrent writer makes the push HALT + retry and BOTH writes survive; a conflicted push DEFERS a
`vcs_merge_state` on the fork (the pull-request handoff) leaving origin's root untouched.

Two stacks over ONE faithful `MetariumFake` (real commit-thread lock + custodian CAS + arikuri set —
the thread-safe Phase-0 double) but SEPARATE store dirs play origin and the throwaway local — a real
clone boundary: content crosses only via replicate (clone), sync_tree (fetch), and the push's
outbound closure sync; state crosses only through the chain.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))                    # the shared faithful chain double

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.action_log import ActionLog  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.gitbook import GitBook  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402

T1, T2, T3, T4 = "2026-07-06T10:00:00Z", "2026-07-06T11:00:00Z", "2026-07-06T12:00:00Z", "2026-07-06T13:00:00Z"
AUTHOR = {"address": "5OperatorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "authored_at": T1}
KEY = generate_key()
CID = 1


def _stack(chain, tmp_path, name):
    cfg = default_config("local", storage_dir=str(tmp_path / name),
                         index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


def _origin(tmp_path):
    """An origin deployment with an initialized, one-commit, ANCHORED kilai repo on channel 1,
    over the faithful chain double."""
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    s = _stack(chain, tmp_path, "origin")
    s.vcs_init("BK", CID, key=KEY, signer="op", committed_at=T1)
    s.commit("BK", "/worktrees/main/docs/a.txt", b"alpha", CID, key=KEY, signer="op", committed_at=T1)
    s.vcs_commit("BK", CID, "main", "c1", key=KEY, signer="op", author=AUTHOR, committed_at=T1)
    return s, chain


class _Root:
    """dict-shim so the assertions read like the chain: state['root'] == the live custodian root."""
    def __init__(self, chain):
        self._chain = chain

    def __getitem__(self, _key):
        return self._chain.custodian_metadata.get(CID)


def _clone(tmp_path):
    origin_stack, chain = _origin(tmp_path)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_stack,
                          local_stack=_stack(chain, tmp_path, "local"), key=KEY,
                          project_path=str(tmp_path / "clone-project.json"), signer="op")
    return kl, origin_stack, _Root(chain)


def _origin_commit(origin_stack, path, data, t, msg="origin write"):
    """Origin-side write + vcs commit + anchor — 'another writer' advancing the origin."""
    origin_stack.commit("BK", f"/worktrees/main/{path}", data, 1, key=KEY, signer="op", committed_at=t)
    return origin_stack.vcs_commit("BK", 1, "main", msg, key=KEY, signer="op", author=AUTHOR,
                                   committed_at=t).result


def _origin_read(origin_stack, state, path):
    """A cold ORIGIN-SIDE reader: a FRESH stack over origin's OWN store loads the live chain root and
    reads the branch path — proves the push shipped the closure, not just flipped the root."""
    fresh = build_stack(default_config("local", storage_dir=str(origin_stack.config.storage_dir),
                                       inventory_channel_id=CID),
                        chain_client=state._chain, content_key=KEY)
    book = fresh._book("BK", CID)
    book.load(state["root"])
    return GitBook(book, key=KEY).read("main", path, key=KEY)


def _blob_count(root) -> int:
    """Count content blobs under a LocalDirBackend root (skip in-flight .tmp) — a proxy for 'how much
    of the book did this store pull'."""
    import os as _os
    n = 0
    for _d, _sub, files in _os.walk(str(root)):
        n += sum(1 for f in files if not f.endswith(".tmp"))
    return n


def _data_origin(tmp_path):
    """A plain DATA book (not a gitbook): two leaves under /docs, each its own anchored commit — the
    'big book' a shallow worktree appends to without pulling."""
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    s = _stack(chain, tmp_path, "origin")
    s.commit("BK", "/docs/a.txt", b"alpha", CID, key=KEY, signer="op", committed_at=T1)
    s.commit("BK", "/docs/c.txt", b"gamma", CID, key=KEY, signer="op", committed_at=T2)
    return s, chain


def _shallow_local(chain, tmp_path, origin_stack):
    """A LOCAL stack whose per-book store is a CachingProxyBackend over origin — the shallow wiring
    `ops/kilai.py --shallow` installs: reads pull touched folders on demand, writes go through to origin."""
    from content.store import CachingProxyBackend, LocalDirBackend
    cache_root = tmp_path / "shallow-cache"
    factory = lambda bu: CachingProxyBackend(                              # noqa: E731
        LocalDirBackend(str(cache_root / bu)), origin_stack.book_store(bu).backend)
    cfg = default_config("local", storage_dir=str(tmp_path / "shallow-local"),
                         index_db_path=str(tmp_path / "shallow-i.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY, content_backend_factory=factory), cache_root


def _origin_read_data(origin_stack, chain, path):
    """A cold ORIGIN-SIDE reader over origin's OWN store at the live chain root — proves the shallow push
    shipped the closure (the blob is durable in origin), not just flipped the root."""
    fresh = build_stack(default_config("local", storage_dir=str(origin_stack.config.storage_dir),
                                       inventory_channel_id=CID), chain_client=chain, content_key=KEY)
    book = fresh._book("BK", CID)
    book.load(chain.custodian_metadata[CID])
    return book.retrieve(path, key=KEY)


def test_shallow_clone_pulls_nothing(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    local_s, cache_root = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    assert kl.shallow and kl.origin.known_root == chain.custodian_metadata[CID]
    assert _blob_count(cache_root) == 0                               # O(1) clone — copied NOTHING
    assert _blob_count(origin_s.config.storage_dir) > 0               # …while origin holds the whole book


def test_shallow_append_lands_one_leaf_without_pulling_the_book(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    local_s, cache_root = _shallow_local(chain, tmp_path, origin_s)
    origin_blobs = _blob_count(origin_s.config.storage_dir)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    before = chain.custodian_metadata[CID]

    kl.stage("/docs/b.txt", b"beta", recorded_at=T2)
    res = kl.push_shallow(signer="op", committed_at=T2)

    assert res.kind == "fast_forward" and res.attempts == 1
    assert chain.custodian_metadata[CID] == res.origin_root != before  # the chain root advanced
    assert kl.origin.known_root == res.origin_root
    # the append is durable in ORIGIN and the whole book still reads (no orphan): new leaf + both siblings
    assert _origin_read_data(origin_s, chain, "/docs/b.txt") == b"beta"
    assert _origin_read_data(origin_s, chain, "/docs/a.txt") == b"alpha"
    assert _origin_read_data(origin_s, chain, "/docs/c.txt") == b"gamma"
    # SHALLOW proof: the local cache pulled only the touched spine (root + /docs + head commit) plus the
    # blobs it wrote — FAR fewer than origin's whole closure, and never the untouched sibling leaves.
    assert _blob_count(cache_root) < origin_blobs
    assert kl.read_shallow("/docs/b.txt") == b"beta"                  # shallow read resolves O(depth)


def _shallow(tmp_path, origin_s, chain):
    local_s, _ = _shallow_local(chain, tmp_path, origin_s)
    return KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                            local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                            signer="op", shallow=True)


def _record(ytype, **extra):
    base = {"ytype": ytype, "ytype_label": ytype.strip("/").split("/")[-1], "name": "n", "label": "n",
            "description": "d", "uuid": "00000000-0000-4000-8000-000000000001", "graph": []}
    base.update(extra)
    return base


# a minimal VALID record — kilai now validates every staged `.yobj` against its ytype
_DOC = json.dumps(_record("/ytypes/document/", source={"ypath": "/docs/a.txt", "mime_type": "text/plain"})).encode()

NOTE_TYPE = {"$version": "1.2.0", "$role": "type-definition", "name": "note", "label": "Note", "kind": "concrete",
             "inherits_from": ["/ytypes/base/"],
             "schema": {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"]}}


def test_shallow_stage_validates_a_yobj_against_its_ytype_and_types_the_leaf(tmp_path):
    """THE GATE lives in kilai: a `.yobj` staged through the shallow worktree is validated against its
    declared ytype with the schema REQUIRED — a record with a missing required field, an unknown type or
    non-JSON bytes is refused before a byte is sealed — and the stored bytes carry the yettagam stamps
    (`ytype_version`, `ytype_uri`) while the tree leaf takes the record's OWN ytype, never `document`."""
    from content.schema import YObjValidationError
    origin_s, chain = _data_origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)

    ok = _record("/ytypes/document/", source={"ypath": "/docs/a.txt", "mime_type": "text/plain"})
    kl.stage("/docs/a.txt.yobj", json.dumps(ok).encode(), recorded_at=T2)
    action = kl.pending_log.actions[-1]
    assert action.path == "/docs/a.txt.yobj" and action.ytype == "/ytypes/document/"
    stored = json.loads(kl._archiver().retrieve(action.content_kuri, CID, key=KEY))
    assert stored["ytype_version"] and stored["ytype_uri"].startswith("https://yettagam.net/ytypes/document/")

    n = len(kl.pending_log.actions)
    with pytest.raises(YObjValidationError):                       # media requires `source`
        kl.stage("/docs/bad.yobj", json.dumps(_record("/ytypes/document/")).encode(), recorded_at=T2)
    with pytest.raises(YObjValidationError):                       # a type nobody defines
        kl.stage("/docs/bad.yobj", json.dumps(_record("/ytypes/no_such_type/")).encode(), recorded_at=T2)
    with pytest.raises(YObjValidationError):                       # not even JSON
        kl.stage("/docs/bad.yobj", b"\xff\x00 not json", recorded_at=T2)
    assert len(kl.pending_log.actions) == n                        # nothing slipped into the log

    res = kl.push_shallow(signer="op", committed_at=T3, message="a validated record")
    assert res.kind == "fast_forward"
    assert json.loads(kl.read_shallow("/docs/a.txt.yobj"))["ytype_uri"] == stored["ytype_uri"]


def test_shallow_stage_resolves_book_local_types_first(tmp_path):
    """A book's own types (`/.ytypes/<name>.ytype`) gate its records: one already ANCHORED in origin, and one
    STAGED in the same pending log (defined and used in one push) both resolve — local-first, no global
    permalink is minted for them — and a record that misses the local type's required field is refused."""
    from content.schema import YObjValidationError
    origin_s, chain = _data_origin(tmp_path)
    origin_s.commit("BK", "/.ytypes/note.ytype", json.dumps(NOTE_TYPE).encode(), CID, key=KEY, signer="op",
                    committed_at=T2)
    kl = _shallow(tmp_path, origin_s, chain)

    with pytest.raises(YObjValidationError):                       # the LOCAL schema requires `body`
        kl.stage("/notes/n1.yobj", json.dumps(_record("/ytypes/note/")).encode(), recorded_at=T3)
    kl.stage("/notes/n1.yobj", json.dumps(_record("/ytypes/note/", body="hello")).encode(), recorded_at=T3)
    a = kl.pending_log.actions[-1]
    stored = json.loads(kl._archiver().retrieve(a.content_kuri, CID, key=KEY))
    assert a.ytype == "/ytypes/note/" and stored["ytype_version"] == "1.2.0" and "ytype_uri" not in stored

    memo = dict(NOTE_TYPE, name="memo", label="Memo", **{"$version": "0.1.0"})
    kl.stage("/.ytypes/memo.ytype", json.dumps(memo).encode(), recorded_at=T3)
    assert kl.pending_log.actions[-1].ytype == "/ytypes/ytype/"   # a type definition is typed as one
    with pytest.raises(YObjValidationError):
        kl.stage("/notes/m1.yobj", json.dumps(_record("/ytypes/memo/")).encode(), recorded_at=T3)
    kl.stage("/notes/m1.yobj", json.dumps(_record("/ytypes/memo/", body="from the pending log")).encode(),
             recorded_at=T3)
    assert kl.pending_log.actions[-1].ytype == "/ytypes/memo/"

    res = kl.push_shallow(signer="op", committed_at=T4, message="local types gate their records")
    assert res.kind == "fast_forward"
    assert json.loads(kl.read_shallow("/notes/m1.yobj"))["ytype_version"] == "0.1.0"


def test_the_gate_keeps_the_callers_bytes_when_it_changes_nothing(tmp_path):
    """A `.yobj` the caller already stamped is stored BYTE-FOR-BYTE: the gate re-serialises canonically
    only when validation actually mutated the record. `ops/kilai.py file --shallow` pushes source files
    from a code book, so a silent re-serialisation would stop the book round-tripping to its source."""
    origin_s, chain = _data_origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)

    # pre-stamped and pretty-printed: nothing for the gate to add, so nothing for it to rewrite
    rec = _record("/ytypes/document/", source={"ypath": "/docs/a.txt", "mime_type": "text/plain"})
    rec["ytype_version"] = "2.0.0"
    rec["ytype_uri"] = "https://yettagam.net/ytypes/document/2.0.0/document.ytype"
    pretty = json.dumps(rec, indent=2).encode()
    kl.stage("/docs/pretty.yobj", pretty, recorded_at=T2)
    a = kl.pending_log.actions[-1]
    assert kl._archiver().retrieve(a.content_kuri, CID, key=KEY) == pretty
    assert a.size == len(pretty)

    # …but an UNSTAMPED record must be rewritten, or the stamps the gate added never reach the store
    plain = json.dumps(_record("/ytypes/document/",
                               source={"ypath": "/docs/c.txt", "mime_type": "text/plain"})).encode()
    kl.stage("/docs/plain.yobj", plain, recorded_at=T2)
    stored = kl._archiver().retrieve(kl.pending_log.actions[-1].content_kuri, CID, key=KEY)
    assert stored != plain and json.loads(stored)["ytype_version"]


def test_a_yobj_under_worktrees_is_source_and_is_not_gated(tmp_path):
    """A gitbook's materialized branch holds SOURCE: a `.yobj` under `/worktrees/` may be a schema fixture
    or a deliberately-invalid test case, so the record gate must not make a code book unpushable."""
    origin_s, chain = _data_origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    junk = b'{"this": "is a fixture, not a record"}'
    kl.stage("/worktrees/main/tests/fixtures/broken.yobj", junk, recorded_at=T2)
    a = kl.pending_log.actions[-1]
    assert a.ytype == "/ytypes/document/"                       # staged as the raw bytes it is
    assert kl._archiver().retrieve(a.content_kuri, CID, key=KEY) == junk


def test_staging_a_record_reads_origins_root_at_most_once(tmp_path):
    """`validate_yobj` calls the type resolver six to eight times for one record, and an anchored lookup
    goes through `read_shallow` -> `_origin_root()` -> a chain/relay RPC. The resolver is MEMOISED and the
    root read once, so a per-record migration loop over a remote relay does not pay eight round-trips a
    record — and a transport hiccup mid-probe cannot escape as an opaque non-validation error."""
    origin_s, chain = _data_origin(tmp_path)
    origin_s.commit("BK", "/.ytypes/note.ytype", json.dumps(NOTE_TYPE).encode(), CID, key=KEY, signer="op",
                    committed_at=T2)
    kl = _shallow(tmp_path, origin_s, chain)
    reads = [0]
    inner = kl.local_stack.mnembook.channel_custodian_metadata

    def counted(*a, **kw):
        reads[0] += 1
        return inner(*a, **kw)

    kl.local_stack.mnembook.channel_custodian_metadata = counted
    kl.stage("/notes/n1.yobj", json.dumps(_record("/ytypes/note/", body="hello")).encode(), recorded_at=T3)
    assert reads[0] <= 1, f"one .yobj stage made {reads[0]} chain root reads"

    reads[0] = 0
    kl.stage("/docs/raw.txt", b"raw", recorded_at=T3)
    assert reads[0] == 0                                        # a raw leaf still touches no chain


def test_a_cyclic_book_local_type_is_refused_not_a_stack_overflow(tmp_path):
    """kilai stages `/.ytypes/` definitions without validating them, so a book can hold a self-inheriting
    type; resolving one used to recurse until the Python stack blew. It is a refusal."""
    from content.schema import YObjValidationError
    origin_s, chain = _data_origin(tmp_path)
    loop = {"$version": "1.0.0", "$role": "type-definition", "name": "loop", "label": "Loop",
            "kind": "concrete", "inherits_from": ["/ytypes/loop/"],
            "schema": {"type": "object", "properties": {}, "required": []}}
    origin_s.commit("BK", "/.ytypes/loop.ytype", json.dumps(loop).encode(), CID, key=KEY, signer="op",
                    committed_at=T2)
    kl = _shallow(tmp_path, origin_s, chain)
    with pytest.raises(YObjValidationError, match="cycle"):
        kl.stage("/x/one.yobj", json.dumps(_record("/ytypes/loop/")).encode(), recorded_at=T3)


def test_a_caller_may_offer_its_own_type_doc_but_the_books_copy_wins(tmp_path):
    """`load=` is how a lane that resolves a type OUT OF BAND keeps working — `ops/file-request-kilai.py`
    validates a request leaf against `physical.requests.REQUEST_LOCAL_TYPE` so filing never depends on the
    shallow clone having fetched `/.ytypes/`. It is consulted AFTER the book, so a book that holds its own
    copy of the type is never overridden by the caller's idea of it."""
    from content.schema import YObjValidationError
    origin_s, chain = _data_origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    caller = lambda name: NOTE_TYPE if name == "note" else (_ for _ in ()).throw(FileNotFoundError(name))  # noqa: E731

    with pytest.raises(YObjValidationError):                    # nobody has `note` without the caller's doc
        kl.stage("/notes/a.yobj", json.dumps(_record("/ytypes/note/", body="x")).encode(), recorded_at=T2)
    kl.stage("/notes/a.yobj", json.dumps(_record("/ytypes/note/", body="x")).encode(), recorded_at=T2,
             load=caller)
    assert kl.pending_log.actions[-1].ytype == "/ytypes/note/"

    # the book's own copy requires a DIFFERENT field, and it is the one that gates
    strict_note = dict(NOTE_TYPE, **{"$version": "9.0.0"})
    strict_note["schema"] = {"type": "object", "properties": {"tone": {"type": "string"}},
                             "required": ["tone"]}
    origin_s.commit("BK", "/.ytypes/note.ytype", json.dumps(strict_note).encode(), CID, key=KEY,
                    signer="op", committed_at=T3)
    kl2 = _shallow(tmp_path, origin_s, chain)
    with pytest.raises(YObjValidationError, match="tone"):
        kl2.stage("/notes/b.yobj", json.dumps(_record("/ytypes/note/", body="x")).encode(),
                  recorded_at=T3, load=caller)

def test_shallow_read_kuri_reads_a_leaf_by_content_address(tmp_path):
    """`read_kuri` is `read_shallow`'s retrieve + unseal WITHOUT the tree resolve. The media a record
    points at is named by content address — its `source.ypath` is the store's object name
    (`files/blake3/hh/hh/<hash>.ydata`), NotInTree if resolved as a path — so a reader that already
    holds the kuri fetches it here and gets the SAME bytes the path read would."""
    from content import navigate
    origin_s, chain = _data_origin(tmp_path)
    local_s, _ = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    kl.stage("/docs/b.txt", b"beta", recorded_at=T2)
    kl.push_shallow(signer="op", committed_at=T2)

    leaf_kuri = navigate.resolve(origin_s.book_store("BK"), chain.custodian_metadata[CID], "/docs/b.txt")
    assert leaf_kuri.startswith("blake3://")
    assert kl.read_kuri(leaf_kuri) == b"beta"                         # by kuri: no path, same unseal
    assert kl.read_kuri(leaf_kuri) == kl.read_shallow("/docs/b.txt")  # …and identical to the path read


def _origin_commit_yobj(origin_stack, commit_kuri):
    """Read a commit yObj back from origin's OWN store by its kuri (the SIGNED changelog the push landed)."""
    return json.loads(bytes(origin_stack.book_store("BK").get(commit_kuri)).decode("utf-8"))


def test_shallow_push_embeds_the_compliance_audit_in_the_signed_summary(tmp_path):
    """PR 1b: a shallow push audits the leaf paths it CREATES and embeds the report at the commit's
    `summary.audit` (SIGNED, since it rides inside the summary). A sharded path passes."""
    origin_s, chain = _data_origin(tmp_path)
    local_s, _cache = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    kl.stage("/likes/2026-07/27/like1.yobj", _DOC, recorded_at=T2)
    res = kl.push_shallow(signer="op", committed_at=T2)
    assert res.kind == "fast_forward"

    commit = _origin_commit_yobj(origin_s, res.commit_kuri)
    audit = commit["summary"]["audit"]
    assert audit["passed"] is True and audit["checked_at"] == T2
    assert audit["sharding"]["violations"] == []
    likes = next(f for f in audit["sharding"]["folders"] if f["folder"] == "/likes")
    assert likes["verdict"] == "sharded" and "time" in likes["families"]


def test_shallow_push_of_a_flat_growing_folder_records_a_violation(tmp_path):
    """PR 1b: two leaves under one UNSHARDED folder in a single push ⇒ the embedded audit flags a
    flat-growing violation with passed:false — the codebook version carries proof it broke the rule."""
    origin_s, chain = _data_origin(tmp_path)
    local_s, _cache = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    kl.stage("/registry/one.yobj", _DOC, recorded_at=T2)
    kl.stage("/registry/two.yobj", _DOC, recorded_at=T2)
    res = kl.push_shallow(signer="op", committed_at=T2)
    assert res.kind == "fast_forward"

    audit = _origin_commit_yobj(origin_s, res.commit_kuri)["summary"]["audit"]
    assert audit["passed"] is False
    assert any(v["folder"] == "/registry" for v in audit["sharding"]["violations"])


def test_shallow_append_rebases_onto_a_concurrent_origin_write(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    local_s, _cache = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    kl.stage("/docs/b.txt", b"beta", recorded_at=T3)
    # ANOTHER writer lands on origin AFTER we staged but BEFORE we push — the shallow push must rebase
    # (reattach the moved root, delta-replay) and still land, keeping BOTH writes.
    origin_s.commit("BK", "/docs/d.txt", b"delta", CID, key=KEY, signer="op", committed_at=T3)

    res = kl.push_shallow(signer="op", committed_at=T4)
    assert res.kind == "fast_forward"
    assert _origin_read_data(origin_s, chain, "/docs/b.txt") == b"beta"    # ours landed
    assert _origin_read_data(origin_s, chain, "/docs/d.txt") == b"delta"   # the concurrent write survived
    assert _origin_read_data(origin_s, chain, "/docs/a.txt") == b"alpha"   # …and the base is intact


def test_shallow_delete_retires_a_leaf(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    local_s, _cache = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    kl.stage_delete("/docs/c.txt", recorded_at=T2)
    res = kl.push_shallow(signer="op", committed_at=T2)
    assert res.kind == "fast_forward"
    assert _origin_read_data(origin_s, chain, "/docs/a.txt") == b"alpha"   # sibling kept
    from content.navigate import NotInTree
    with pytest.raises(NotInTree):
        _origin_read_data(origin_s, chain, "/docs/c.txt")                  # …the retired leaf is gone


def test_pending_log_is_a_distinct_member_from_the_log_verb_and_round_trips(tmp_path):
    # Regression: the buffered-ActionLog accessor must NOT be named `log` — that collides with the
    # git-log VERB `log(branch)`, and the second binding silently shadows the first (the property lost
    # to the method), which crashed the shallow CLI on `save_pending_log(kl.pending_log)` and made the
    # restore setter dead → buffered adds/deletes dropped between CLI invocations. They must be distinct.
    import inspect
    assert isinstance(inspect.getattr_static(KilaiLocal, "pending_log"), property)   # the buffer accessor
    assert inspect.isfunction(inspect.getattr_static(KilaiLocal, "log"))             # the git-log verb, intact

    origin_s, chain = _data_origin(tmp_path)
    local_s, _cache = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    kl.stage("/docs/n.txt", b"note", recorded_at=T2)
    saved = kl.pending_log                                    # getter → the buffered adds (persist target)
    assert [a.path for a in saved.actions] == ["/docs/n.txt"]
    kl.pending_log = ActionLog()                             # setter → the restore path must reach _log
    assert kl._log.actions == [] and kl.pending_log.actions == []


def test_clone_replicates_and_attaches_a_worktree(tmp_path):
    kl, _origin_s, state = _clone(tmp_path)
    assert kl.root_kuri == state["root"] == kl.origin.known_root   # the working copy IS origin's tree
    assert kl.branches() == ["main"]
    assert kl.read("main", "docs/a.txt") == b"alpha"               # content ported into the LOCAL store
    assert kl.vcs_index().tree_for("BK", "main")                   # the local read surface resolves


def test_commit_buffers_locally_and_touches_no_chain(tmp_path):
    kl, _origin_s, state = _clone(tmp_path)
    before = state["root"]
    kl.file("main", "docs/b.txt", b"local edit")
    oid = kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    assert state["root"] == before                                 # the chain NEVER moved
    assert kl.head("main")["commit_kuri"] == oid                   # …but the fork advanced
    assert kl.read("main", "docs/b.txt") == b"local edit"
    assert kl.root_kuri != before                                  # buffered on the local root only


def test_push_fast_forward_advances_origin_and_ships_the_closure(tmp_path):
    kl, origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T2)
    assert res.kind == "fast_forward" and not res.reconciled and res.attempts == 1
    assert state["root"] == kl.root_kuri == res.origin_root        # origin root IS the fork root
    assert kl.origin.known_root == kl.root_kuri                    # the fork base advanced
    # a cold origin-side reader gets the new content — the closure crossed, nothing dangles
    assert _origin_read(origin_s, state, "docs/b.txt") == b"local edit"
    assert _origin_read(origin_s, state, "docs/a.txt") == b"alpha"
    # …and the COMMIT OBJECT crossed too. The anchor creates it after the closure shipped, so it used to
    # stay in the fork's store while its kuri became the chain's commit head — origin held a head it could
    # not read (#660: every full-clone push raised the index's head_linkage alarm).
    assert res.commit_kuri
    at_origin = json.loads(bytes(origin_s.book_store("BK").get(res.commit_kuri)).decode("utf-8"))
    assert at_origin["root_kuri"] == res.origin_root and at_origin["ytype"] == "/ytypes/commit/"


def test_push_with_nothing_new_is_up_to_date(tmp_path):
    kl, _origin_s, state = _clone(tmp_path)
    before = state["root"]
    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T2)
    assert res.kind == "up_to_date" and state["root"] == before    # no CAS, no new commit


def test_unfile_removes_locally_and_the_push_ships_the_deletion(tmp_path):
    # the `git rm` twin of file(): remove a cloned leaf, commit, push — origin's tree loses the leaf
    # (tree-membership retirement; prior anchored roots still reach the bytes — not deaccession).
    kl, origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"keep me")
    root_after_rm = kl.unfile("main", "docs/a.txt")                # the cloned leaf, removed locally
    assert root_after_rm == kl.root_kuri
    kl.commit("main", "rm a.txt", author=AUTHOR, committed_at=T2)
    with pytest.raises(Exception):                                 # gone from the fork's working copy
        kl.read("main", "docs/a.txt")

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T2)
    assert res.kind == "fast_forward"
    assert _origin_read(origin_s, state, "docs/b.txt") == b"keep me"
    with pytest.raises(Exception):                                 # a cold origin reader: the leaf is GONE
        _origin_read(origin_s, state, "docs/a.txt")


def test_unfile_of_a_missing_path_fails_loud(tmp_path):
    # a typo'd delete must raise (NotInTree), never silently no-op
    from content.navigate import NotInTree
    kl, _origin_s, _state = _clone(tmp_path)
    with pytest.raises(NotInTree):
        kl.unfile("main", "docs/never-existed.txt")


def test_fetch_updates_the_fork_base_without_moving_the_local_head(tmp_path):
    kl, origin_s, state = _clone(tmp_path)
    local_head = kl.head("main")["commit_kuri"]
    base = kl.origin.known_root

    _origin_commit(origin_s, "docs/c.txt", b"origin moved", T2)    # another writer advances origin
    out = kl.fetch()
    assert not out.skipped and out.synced > 0                      # the delta crossed into our store
    assert kl.origin.known_root == state["root"] != base           # the fork base advanced
    assert kl.head("main")["commit_kuri"] == local_head            # the LOCAL ref did NOT move
    assert kl.read("main", "docs/a.txt") == b"alpha"               # the working copy is untouched


def test_push_reconciles_on_a_moved_base_via_merge_and_loses_no_write(tmp_path):
    """THE ROBUSTNESS CORE: local commits b.txt; origin concurrently lands c.txt; push must MERGE
    (two parents, ours first), advance origin to the merged root, and BOTH writes must be readable
    from origin's own store at the live root — no clobber, no rebase, nothing lost."""
    kl, origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local write")
    local_head = kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    origin_head = _origin_commit(origin_s, "docs/c.txt", b"origin write", T2)   # the race

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3)
    assert res.kind == "merged" and res.reconciled
    assert state["root"] == kl.root_kuri                           # origin advanced to the merged root

    merged = json.loads(bytes(kl.local_stack.book_store("BK").get(kl.head("main")["commit_kuri"])))
    assert merged["parents"][0] == local_head                      # ours-first two-parent merge
    assert set(merged["parents"]) == {local_head, origin_head}     # BOTH histories survive

    assert _origin_read(origin_s, state, "docs/b.txt") == b"local write"    # our write landed
    assert _origin_read(origin_s, state, "docs/c.txt") == b"origin write"   # theirs SURVIVED (no clobber)
    assert kl.branches() == ["main"]                               # the throwaway origin-* ref is gone


def test_push_halted_by_a_racer_inside_the_window_retries_and_converges(tmp_path):
    """A writer lands INSIDE the push's read→anchor window: the pinned-base anchor HALTs (never
    clobbers), the push loops (fetch → merge → re-anchor) and lands with every write intact."""
    kl, origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local write")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)

    real_anchor = kl.local_stack.anchor_book
    raced = {"done": False}

    def racing_anchor(*a, **kw):
        if not raced["done"]:                                      # the interloper lands mid-window
            raced["done"] = True
            _origin_commit(origin_s, "docs/c.txt", b"interloper", T2)
        return real_anchor(*a, **kw)

    kl.local_stack.anchor_book = racing_anchor
    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3)
    kl.local_stack.anchor_book = real_anchor

    assert res.kind == "merged" and res.reconciled and res.attempts >= 2   # HALT → loop → landed
    assert state["root"] == kl.root_kuri
    assert _origin_read(origin_s, state, "docs/c.txt") == b"interloper"    # the racer's write survived
    assert _origin_read(origin_s, state, "docs/b.txt") == b"local write"   # and so did ours


def test_push_conflict_defers_a_merge_state_and_leaves_origin_untouched(tmp_path):
    """Both sides edit the SAME path: the push must NOT flip origin — it defers a `vcs_merge_state`
    on the fork (the pull-request handoff) and reports the conflict triples."""
    kl, origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/a.txt", b"LOCAL version")
    kl.commit("main", "local edit of a", author=AUTHOR, committed_at=T2)
    _origin_commit(origin_s, "docs/a.txt", b"ORIGIN version", T2)
    origin_root_before = state["root"]

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3, on_conflict="defer")
    assert res.kind == "conflicts" and res.conflicts and res.merge_state_path
    assert state["root"] == origin_root_before                     # origin's root UNTOUCHED
    ms = kl._gitbook().merge_state(res.merge_state_path)
    assert ms["status"] == "open"                                  # resolvable later / PR-attachable
    assert _origin_read(origin_s, state, "docs/a.txt") == b"ORIGIN version"   # theirs still authoritative


def test_push_conflict_report_writes_nothing(tmp_path):
    kl, origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/a.txt", b"LOCAL version")
    local_head = kl.commit("main", "local edit", author=AUTHOR, committed_at=T2)
    _origin_commit(origin_s, "docs/a.txt", b"ORIGIN version", T2)
    root_before = state["root"]

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3, on_conflict="report")
    assert res.kind == "conflicts" and res.conflicts and res.merge_state_path is None
    assert state["root"] == root_before                            # origin untouched…
    assert kl.head("main")["commit_kuri"] == local_head            # …no local ref moved…
    assert not kl.book.list("/repo/merges") if kl.book.has_path("/repo/merges") else True
    # (report-first: conflict triples returned, nothing written — no merge-state leaf exists)


def test_push_contended_lock_files_a_pr_rather_than_jumping_the_holder(tmp_path):
    """The lock-ownership rule: when another writer HOLDS the commit-lock, the pallet rejects our
    acquire with AlreadyLocked. After a bounded retry it is still held → with on_contention="pr"
    (the default) we file a `pull_request` ("contended") rather than keep contending — origin's root
    is UNCHANGED and we surface our branch tip for the merger."""
    from mnembook.client import ChainError
    kl, _origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local edit")
    local_head = kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    root_before = state["root"]

    def always_locked(*a, **kw):                                   # the holder never lets go this window
        raise ChainError("ChannelCustodianMetadataCommitThreadAlreadyLocked")
    kl.local_stack.anchor_book = always_locked

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3, max_retries=3,
                  contention_backoff=0)                            # no real wait in the suite
    assert res.kind == "contended"
    assert res.attempts == 3                                       # bounded retry, then gave way
    assert res.commit_kuri == local_head                          # our tip is surfaced for the merger
    assert state["root"] == root_before                           # origin's root UNCHANGED (never jumped)


def test_push_contention_backs_off_a_block_between_retries_but_not_after_the_last(tmp_path):
    """The retry rides out the holder's ~1 block: on each AlreadyLocked (bar the final attempt) push
    SLEEPS `contention_backoff` so the holder can land, THEN retries — a tight spin would burn every
    retry inside the holder's single block. The last attempt does not sleep (it falls straight to PR)."""
    from mnembook.client import ChainError
    kl, _origin_s, _state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)

    slept: list = []
    kl._sleep = slept.append                                       # capture the backoff without waiting

    def always_locked(*a, **kw):
        raise ChainError("ChannelCustodianMetadataCommitThreadAlreadyLocked")
    kl.local_stack.anchor_book = always_locked

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3, max_retries=3,
                  contention_backoff=6.0)
    assert res.kind == "contended" and res.attempts == 3
    assert slept == [6.0, 6.0]                                     # slept between the 3 attempts, not after #3


def test_push_stale_base_reconciles_without_backing_off(tmp_path):
    """A moved base (`Mismatch`) is NOT contention — the holder already landed, so we merge + re-anchor
    immediately with NO backoff. Anchor raises Mismatch once (base moved), then lands on the retry."""
    from mnembook.client import ChainError
    kl, _origin_s, _state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)

    slept: list = []
    kl._sleep = slept.append
    real_anchor = kl.local_stack.anchor_book
    calls = {"n": 0}

    def mismatch_once(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ChainError("ChannelCustodianMetadataMismatch")
        return real_anchor(*a, **kw)
    kl.local_stack.anchor_book = mismatch_once

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3, max_retries=3,
                  contention_backoff=6.0)
    assert res.kind in ("fast_forward", "merged")                 # landed after re-anchoring on the fresh base
    assert slept == []                                            # a stale base never triggers the lock backoff


def test_push_contended_with_on_contention_retry_reports_halted_exhausted(tmp_path):
    """on_contention="retry" keeps the old behaviour: a persistently-held lock exhausts the retries
    and reports `halted_exhausted` (no PR filed)."""
    from mnembook.client import ChainError
    kl, _origin_s, _state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)

    def always_locked(*a, **kw):
        raise ChainError("ChannelCustodianMetadataCommitThreadAlreadyLocked")
    kl.local_stack.anchor_book = always_locked

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3, max_retries=3,
                  on_contention="retry", contention_backoff=0)
    assert res.kind == "halted_exhausted" and res.attempts == 3


def test_push_unknown_branch_refuses(tmp_path):
    kl, _origin_s, _state = _clone(tmp_path)
    from content.gitbook import GitBookError
    with pytest.raises(GitBookError, match="unknown local branch"):
        kl.push("nope", signer="op", author=AUTHOR, committed_at=T2)


def test_local_fork_serves_reads_through_the_vcs_route(tmp_path):
    """The 'index server' role: the fork's VcsIndex resolves `/vcs/<ref>/<path>` keylessly over the
    LOCAL store — including buffered, un-pushed commits (the local read surface is the fork)."""
    from content.serving import ContentServer
    kl, _origin_s, _state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"unpushed local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)

    server = ContentServer(kl.local_stack.make_store, kl.local_stack.repository,
                           vcs=kl.vcs_index())
    assert server.serve_vcs("BK", "main", "docs/b.txt")            # resolvable pre-push


def test_bulk_import_lands_in_one_cascade_and_the_root_rebuilds_from_origin(tmp_path, monkeypatch):
    """The ONE-cascade rule end-to-end: file_many imports a WHOLE tree in a single cascade, one commit
    + one push anchors it, and a COLD reader rebuilds EXACTLY the anchored root from origin's store
    alone (rebuilt-after-clone root == anchored root — the reference `fast_verify_clone.py` property:
    in production a clone is a parallel rsync DOWN + `book.load(root)`, no per-blob fetch) and reads
    content back. A 300-file tree round-trips in-process in well under a second — the per-file loop's
    O(N²) shape is gone."""
    import content.treebook as tb
    origin_stack, chain = _origin(tmp_path)
    state = _Root(chain)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_stack,
                          local_stack=_stack(chain, tmp_path, "local"), key=KEY,
                          project_path=str(tmp_path / "cp.json"), signer="op")

    calls = {"n": 0}
    real = tb.cascade

    def counting(*args, **kw):
        calls["n"] += 1
        return real(*args, **kw)

    monkeypatch.setattr(tb, "cascade", counting)
    items = [{"path": f"src/pkg{i % 9}/mod{i}.py", "data": f"# module {i}\n".encode()}
             for i in range(300)]
    kl.file_many("main", items)
    assert calls["n"] == 1                                    # 300 files → ONE cascade, not 300
    monkeypatch.undo()                                        # let commit/push run their own cascades

    kl.commit("main", "bulk import 300 files", author=AUTHOR, committed_at=T2)
    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T2)
    assert res.kind == "fast_forward"
    assert state["root"] == kl.root_kuri == res.origin_root   # one push anchored the whole tree

    # a COLD reader over origin's store rebuilds the exact anchored root (no re-cascade, no re-upload)
    # and reads two sampled leaves back — proving the closure crossed and the tree is intact.
    fresh = build_stack(default_config("local", storage_dir=str(origin_stack.config.storage_dir),
                                       inventory_channel_id=CID),
                        chain_client=chain, content_key=KEY)
    book2 = fresh._book("BK", CID)                            # _book loads the live chain root itself
    assert book2.root_kuri == state["root"]                  # rebuilt-after-clone root == anchored root
    gb = GitBook(book2, key=KEY)
    assert gb.read("main", "src/pkg3/mod3.py", key=KEY) == b"# module 3\n"
    assert gb.read("main", "src/pkg2/mod299.py", key=KEY) == b"# module 299\n"   # 299 % 9 == 2


# ---- the LINEAGE interface (B6) -----------------------------------------------------------------------
#
# `known_root` is the CAS base and NOT an ancestry base: `fetch()` advances it without moving the local
# tree, and a landed push sets it to the LOCAL root. A freshness reader that treats it as lineage reports
# the exact OPPOSITE of the truth in both of those states. `KilaiOrigin.tree_base_root` is the real lineage
# base (it moves only when the TREE moves) and `observed_roots` supplies the ORDER a bare hash lacks.
# These tests pin the MEANING of both against the live worktree, not their names.

def test_clone_gives_a_lineage_base_equal_to_the_local_tree(tmp_path):
    kl, _origin_s, state = _clone(tmp_path)
    lin = kl.lineage()
    assert lin.book_uuid == "BK" and lin.channel_id == CID and not lin.shallow
    assert lin.local_root_kuri == state["root"], "the working copy IS origin's tree at clone"
    assert lin.base_root_kuri == state["root"], "so origin's root is a TRUE lineage base here"
    assert lin.observed_roots == (state["root"],)
    assert lin.has_local_tree


def test_a_local_commit_moves_the_tree_but_not_the_lineage_base(tmp_path):
    kl, _origin_s, state = _clone(tmp_path)
    base = kl.lineage().base_root_kuri
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    lin = kl.lineage()
    assert lin.local_root_kuri == kl.root_kuri != base
    assert lin.base_root_kuri == base == state["root"], "we still descend from the root we cloned"


def test_fetch_advances_the_CAS_base_but_NOT_the_lineage_base(tmp_path):
    """THE post-fetch state (gate blocker 2, row 4). `fetch()` moves `known_root` to origin's new root
    while leaving the local tree where it was — so `known_root` is now AHEAD of the tree. The lineage base
    must stay put, and origin's new root must be recorded as merely OBSERVED."""
    kl, origin_s, state = _clone(tmp_path)
    r0 = kl.lineage().base_root_kuri
    _origin_commit(origin_s, "docs/c.txt", b"origin moved", T2)
    kl.fetch()
    r1 = state["root"]

    assert kl.origin.known_root == r1, "the CAS base advanced (a push must pin to origin's live root)"
    lin = kl.lineage()
    assert lin.base_root_kuri == r0 != r1, "the LINEAGE base did NOT advance — the tree never moved"
    assert lin.local_root_kuri == r0, "and the local tree is still on r0"
    assert lin.observed_roots == (r0, r1), "r1 is observed, and it is observed AFTER r0"
    # The verdict this state must produce: we are BEHIND. Reading known_root as lineage said LOCAL_AHEAD.
    from content import commit_tracking as ct
    rec = ct.empty_record("t")
    ct.observe_local_lineage(rec, lin)
    ct.observe_chain(rec, "BK", r1)
    assert ct.compare(rec, "BK").freshness == ct.Freshness.CHAIN_AHEAD


def test_a_landed_push_makes_our_root_the_lineage_base_and_the_newest_observed(tmp_path):
    """THE post-push state (gate blocker 2, row 5). After the push lands, `known_root` == the LOCAL root.
    A later index observation of the PREVIOUS root is a lagging index — we are ahead — and that is only
    decidable because the observation ORDER is recorded."""
    kl, _origin_s, state = _clone(tmp_path)
    r0 = kl.lineage().base_root_kuri
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T2)
    assert res.kind == "fast_forward"
    r1 = state["root"]

    lin = kl.lineage()
    assert lin.local_root_kuri == r1 and lin.base_root_kuri == r1
    assert lin.observed_roots == (r0, r1), "r1 is the NEWEST origin root we know"
    # An index still projecting r0 must read as "we are ahead", not "fetch the root you superseded".
    from content import commit_tracking as ct
    rec = ct.empty_record("t")
    ct.observe_local_lineage(rec, lin)
    ct.observe_chain(rec, "BK", r0)
    v = ct.compare(rec, "BK")
    assert v.freshness == ct.Freshness.LOCAL_AHEAD and "lags" in v.reason


def test_a_reconciling_push_advances_the_lineage_base_onto_origins_tip(tmp_path):
    """A MERGE genuinely moves the local tree onto origin's tip, so — unlike a bare fetch — the lineage
    base advances there. After the merged push lands, both sides are one history and we are in sync."""
    kl, origin_s, state = _clone(tmp_path)
    r0 = kl.lineage().base_root_kuri
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    _origin_commit(origin_s, "docs/c.txt", b"origin moved", T2)
    r_origin = state["root"]

    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3)
    assert res.kind == "merged" and res.reconciled
    lin = kl.lineage()
    assert r0 in lin.observed_roots and r_origin in lin.observed_roots
    assert lin.observed_roots.index(r_origin) > lin.observed_roots.index(r0)
    assert lin.base_root_kuri == lin.local_root_kuri == state["root"]
    from content import commit_tracking as ct
    rec = ct.empty_record("t")
    ct.observe_local_lineage(rec, lin)
    ct.observe_chain(rec, "BK", state["root"])
    assert ct.compare(rec, "BK").freshness == ct.Freshness.IN_SYNC


def test_the_ORDER_survives_a_reconciling_merge_which_is_where_it_matters_most(tmp_path):
    """The reconciling merge is the ONE case where `tree_base_root` advances onto a root that is neither
    where we started nor where we end — so it is where the ordering guarantee is most load-bearing and most
    easily broken.

    The sequence must come out `[r0, origin_tip, merged_root]` with the base at the END. Order is preserved
    by construction because the lineage is APPEND-ONLY: `push` fetches origin's moved root (appending it),
    the merge sets the base to it, and the landed anchor appends the merged root after it. Every root before
    the base — INCLUDING origin's own pre-merge tip, which a lagging index is very likely to still be
    projecting right after a reconcile — must therefore read as a lagging observation, never as an advance
    (which would tell the operator to fetch the tip they just merged and superseded)."""
    from content import commit_tracking as ct
    kl, origin_s, state = _clone(tmp_path)
    r0 = kl.lineage().base_root_kuri
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    _origin_commit(origin_s, "docs/c.txt", b"origin moved", T2)
    r_origin = state["root"]

    assert kl.push("main", signer="op", author=AUTHOR, committed_at=T3).kind == "merged"
    lin = kl.lineage()
    r_merged = state["root"]
    assert lin.observed_roots == (r0, r_origin, r_merged), "append-only, oldest first, base last"
    assert lin.base_root_kuri == r_merged == lin.observed_roots[-1]

    # An index still projecting EITHER pre-merge root must read as "we are ahead", not "fetch".
    for lagging in (r0, r_origin):
        rec = ct.empty_record("t")
        ct.observe_local_lineage(rec, lin)
        ct.observe_chain(rec, "BK", lagging)
        v = ct.compare(rec, "BK")
        assert v.freshness == ct.Freshness.LOCAL_AHEAD, f"index at {lagging[:16]} is lagging, not ahead"
        assert v.needs_push and not v.needs_fetch


def test_a_post_merge_worktree_that_commits_again_still_reads_local_ahead(tmp_path):
    """The state after a reconcile is not terminal — the operator keeps working. A local commit on top of a
    merged base, with the index still on the merged root, must be LOCAL_AHEAD (push), and with the index
    still lagging to origin's pre-merge tip it must ALSO be LOCAL_AHEAD, not DIVERGED."""
    from content import commit_tracking as ct
    kl, origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local edit")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    _origin_commit(origin_s, "docs/c.txt", b"origin moved", T2)
    r_origin = state["root"]
    kl.push("main", signer="op", author=AUTHOR, committed_at=T3)
    r_merged = state["root"]

    kl.file("main", "docs/d.txt", b"more local work")
    kl.commit("main", "local c3", author=AUTHOR, committed_at=T4)
    lin = kl.lineage()
    assert lin.local_root_kuri != r_merged and lin.base_root_kuri == r_merged

    for chain_root, why in ((r_merged, "index at our base"), (r_origin, "index lagging to the pre-merge tip")):
        rec = ct.empty_record("t")
        ct.observe_local_lineage(rec, lin)
        ct.observe_chain(rec, "BK", chain_root)
        assert ct.compare(rec, "BK").freshness == ct.Freshness.LOCAL_AHEAD, why


def test_an_up_to_date_push_against_a_strictly_ahead_origin_leaves_the_base_put(tmp_path):
    """Origin already contains our commit AND has moved past it: our TREE has not moved, so the lineage
    base must not jump forward — the recorded observation alone says origin advanced (→ fetch)."""
    kl, origin_s, state = _clone(tmp_path)
    r0 = kl.lineage().base_root_kuri
    _origin_commit(origin_s, "docs/c.txt", b"origin moved", T2)
    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T2)
    assert res.kind == "up_to_date"
    lin = kl.lineage()
    assert lin.base_root_kuri == r0, "the tree never moved, so the lineage base must not move"
    assert lin.observed_roots[-1] == state["root"] != r0


def test_a_shallow_worktree_refuses_to_report_a_local_root(tmp_path):
    """BLOCKER 3 at the SOURCE. `root_kuri` hands back ORIGIN's live root when shallow, so `lineage()`
    must return `local_root_kuri=None` instead — and surface the buffered work as a COUNT, so a reader can
    see unpushed work exists without being handed a chain root labelled 'local'."""
    origin_s, chain = _data_origin(tmp_path)
    local_s, _cache = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    kl.stage("/docs/n.txt", b"note", recorded_at=T2)

    assert kl.root_kuri == chain.custodian_metadata[CID], "root_kuri IS the chain root when shallow"
    lin = kl.lineage()
    assert lin.shallow and lin.local_root_kuri is None and not lin.has_local_tree
    assert lin.pending_actions == 1, "one staged action — real unpushed work"
    # The failure this prevents: chain-vs-chain reading as agreement over unpushed work.
    from content import commit_tracking as ct
    rec = ct.empty_record("t")
    ct.observe_local_lineage(rec, lin)
    ct.observe_chain(rec, "BK", chain.custodian_metadata[CID])
    v = ct.compare(rec, "BK")
    assert v.freshness != ct.Freshness.IN_SYNC
    assert v.freshness == ct.Freshness.NO_LOCAL_STATE and v.needs_attention


def test_a_shallow_push_advances_the_lineage_base_and_clears_the_pending_count(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    local_s, _cache = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    r0 = kl.lineage().base_root_kuri
    kl.stage("/docs/n.txt", b"note", recorded_at=T2)
    res = kl.push_shallow(signer="op", committed_at=T2)
    assert res.kind == "fast_forward"
    lin = kl.lineage()
    assert lin.pending_actions == 0
    assert lin.base_root_kuri == res.origin_root != r0
    assert lin.observed_roots == (r0, res.origin_root)


def test_the_worktree_state_round_trips_both_bases_and_the_order(tmp_path):
    """`attach` across CLI invocations must not lose the lineage — a dropped `observed_roots` silently
    degrades every direction verdict to LINEAGE_UNKNOWN."""
    from content import kilai as k
    kl, origin_s, _state = _clone(tmp_path)
    _origin_commit(origin_s, "docs/c.txt", b"origin moved", T2)
    kl.fetch()

    state = k.state_of(kl)
    back = k.origin_from_state(state)
    assert back.known_root == kl.origin.known_root
    assert back.tree_base_root == kl.origin.tree_base_root != back.known_root
    assert back.observed_roots == kl.origin.observed_roots
    assert k.lineage_from_state(state) == kl.lineage()


def test_reading_the_worktree_lineage_off_disk_needs_no_stack_or_chain(tmp_path):
    """What the B6 poller actually does: one file read, no Store, no chain, no network."""
    from content import kilai as k
    kl, _origin_s, state = _clone(tmp_path)
    dep = tmp_path / "dep"
    dep.mkdir()
    (dep / k.WORKTREE_STATE_FILENAME).write_text(json.dumps(k.state_of(kl)), encoding="utf-8")
    lin = k.read_worktree_lineage(dep)
    assert lin == kl.lineage() and lin.local_root_kuri == state["root"]


# ---- the IN transfer asks for concurrency, the way the OUT transfer always did ----------------------
def _fetch_spy(monkeypatch):
    """Record what `fetch` passes as `sync_tree`'s `concurrency` — the ARGUMENT, not a wall-clock guess.
    A fetch that drops the argument again records `"<omitted>"` and fails the assertion."""
    from content import kilai as k
    seen = []
    real = k.sync_tree

    def _wrapped(*a, **kw):
        seen.append(kw["concurrency"] if "concurrency" in kw else "<omitted>")
        return real(*a, **kw)
    monkeypatch.setattr(k, "sync_tree", _wrapped)
    return seen


def test_a_first_fetch_asks_for_the_parallel_transfer(tmp_path, monkeypatch):
    """THE DEFECT, pinned. A clone of an unborn origin holds nothing; when origin is then populated the
    fetch is a FULL copy — over the media gateway that is N sequential round trips if it takes the serial
    walk. It must ask for the pool (the push has asked since it was written; the fetch never did)."""
    from content.replicate import DEFAULT_SYNC_CONCURRENCY
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    origin_s = _stack(chain, tmp_path, "origin")                      # UNBORN: nothing anchored yet
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=_stack(chain, tmp_path, "local"), key=KEY,
                          project_path=str(tmp_path / "p.json"), signer="op")
    assert kl.origin.known_root is None                               # nothing to prune against
    origin_s.vcs_init("BK", CID, key=KEY, signer="op", committed_at=T1)
    origin_s.commit("BK", "/worktrees/main/docs/a.txt", b"alpha", CID, key=KEY, signer="op",
                    committed_at=T1)
    origin_s.vcs_commit("BK", CID, "main", "c1", key=KEY, signer="op", author=AUTHOR, committed_at=T1)

    seen = _fetch_spy(monkeypatch)
    out = kl.fetch()

    assert not out.skipped and out.synced > 0                         # the closure really crossed
    assert seen == [None], f"the fetch must ask sync_tree for its (parallel) default, got {seen}"
    assert DEFAULT_SYNC_CONCURRENCY > 1                               # and that default IS a worker pool


def test_an_incremental_fetch_asks_for_the_serial_subtree_prune(tmp_path, monkeypatch):
    """The other half of the same decision: we already hold origin's previous root, so the serial walk's
    subtree short-circuit (one `has()` per unchanged subtree, never a read from the remote origin) is the
    fast path — the parallel coordinator would re-read the WHOLE tree from origin to plan a one-leaf delta."""
    kl, origin_s, _state = _clone(tmp_path)
    _origin_commit(origin_s, "docs/c.txt", b"origin moved", T2)

    seen = _fetch_spy(monkeypatch)
    out = kl.fetch()

    assert not out.skipped and out.synced > 0
    assert seen == [1], f"an incremental fetch must ask for the serial walk, got {seen}"


def test_a_source_bearing_record_is_the_only_leaf_and_its_blobs_ride_the_anchor(tmp_path):
    """The preservation model from a shallow worktree: the picture and its thumbnail go to the store BY
    ADDRESS (`put_blob`), the folder holds ONE yObj whose `source.ypath`/`thumbnail.ypath` name them, and
    the push attests all three — the record's kuri AND the blobs it points at — in one anchor. Before this
    an upload staged three tree leaves in a date shard, and a record could not point at bytes the chain
    had never vouched for."""
    from content.files import parse_ypath, ypath_for
    origin_s, chain = _data_origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    picture, thumb = b"\x89PNG picture bytes " + b"x" * 200, b"\xff\xd8 thumb " + b"t" * 40
    pk, tk = kl.put_blob(picture), kl.put_blob(thumb)
    assert pk != tk and kl.read_kuri(pk) == picture and kl.read_kuri(tk) == thumb
    rec = _record("/ytypes/document/", source={"ypath": ypath_for("BK", pk), "mime_type": "image/png"})
    rec["thumbnail"] = {"ypath": ypath_for("BK", tk)}
    rec_bytes = json.dumps(rec).encode()
    kl.stage_record("/pictures/kuri.png.yobj", rec_bytes, recorded_at=T2, derivative_kuris=(pk, tk))
    record_only = kl.pending_log.actions[-1].size          # the record's own (gate-canonical) bytes
    # SOURCE STATISTICS: the leaf accounts for the record AND the bytes it holds by address, so the folder
    # item, every ancestor total and the commit's size_bytes say what the book preserves — not 2 KB of yObj
    held = len(picture) + len(thumb)
    kl.stage_record("/pictures/kuri.png.yobj", rec_bytes, recorded_at=T2,
                    derivative_kuris=(pk, tk), derivative_bytes=held)     # a re-stage replaces the action
    a = kl.pending_log.actions[-1]
    assert a.path == "/pictures/kuri.png.yobj" and a.derivative_kuris == (pk, tk)
    assert len(kl.pending_log.actions) == 1 and a.size == record_only + held
    assert set(kl.pending_log.content_kuris()) == {a.content_kuri, pk, tk}
    # the log round-trips with the field (the pending log persists across restarts)
    from content.action_log import ActionLog
    assert ActionLog.from_json(kl.pending_log.to_json()).actions[-1].derivative_kuris == (pk, tk)

    res = kl.push_shallow(signer="op", committed_at=T3, message="one picture, one record")
    assert res.kind == "fast_forward"
    filed = chain.arikuris[CID]
    assert {a.content_kuri, pk, tk} <= set(filed), "the record AND the blobs it points at are attested"
    # the folder holds ONE leaf; the record reads back as a record (sealed leaf, not followed to the bytes)
    listing = {c.name for c in kl.list_shallow("/pictures")} if hasattr(kl, "list_shallow") else None
    back = json.loads(kl.read_shallow("/pictures/kuri.png.yobj"))
    assert parse_ypath(back["source"]["ypath"]) == ("BK", pk)
    from content import navigate
    store = kl._proxy_store()
    pictures = next(c for c in navigate.children(store, res.origin_root) if c.label == "/pictures")
    leaf = next(c for c in navigate.children(store, pictures.kuri) if c.label == "/pictures/kuri.png.yobj")
    assert leaf.size == a.size == record_only + held                        # the folder item's size…
    head = json.loads(bytes(store.get(res.commit_kuri)).decode("utf-8"))
    assert head["size_delta_bytes"] == a.size                               # …and the commit's delta;
    assert head["size_bytes"] >= a.size                                     # the total also holds what
    #                                                                         the origin already kept
    # a raw-bytes leaf still carries no derivatives — the field is inert for the old model
    kl.stage("/pictures/raw.bin", b"raw", recorded_at=T3)
    assert kl.pending_log.actions[-1].derivative_kuris == ()
    # AN EDIT CARRIES THE SOURCE STATISTICS. The live leaf holds `held` bytes by address; a re-stage of
    # the record (a rename) at the same path keeps them, and re-names the blobs as derivatives — a plain
    # `stage` would have shrunk the folder item and the commit to the yObj alone.
    assert kl.source_bytes_at("/pictures/kuri.png.yobj") == held           # from the LIVE tree
    assert kl.source_bytes_at("/pictures/raw.bin") == 0 and kl.source_bytes_at("/nowhere.yobj") == 0
    assert kl.source_bytes_at("/cards/new/first.yobj") == 0   # a folder that does not exist yet: NotInTree → 0
    rec["label"] = "renamed, considerably longer than before"
    rec2 = json.dumps(rec).encode()
    kl.restage_record("/pictures/kuri.png.yobj", rec2, recorded_at=T3)
    e = kl.pending_log.actions[-1]
    assert e.path == "/pictures/kuri.png.yobj" and set(e.derivative_kuris) == {pk, tk}
    assert e.size > held and e.size - held != record_only or len(rec2) == len(rec_bytes)
    assert kl.source_bytes_at("/pictures/kuri.png.yobj") == held           # from the PENDING log now
    kl.restage_record("/pictures/kuri.png.yobj", rec2, recorded_at=T3)    # an edit of the edit: same
    assert kl.pending_log.actions[-1].size == e.size
    kl.restage_record("/cards/first.yobj", rec2, recorded_at=T3)          # a valid record under a NEW folder
    assert kl.pending_log.actions[-1].path == "/cards/first.yobj"        # …edits fine (0 held, no crash)
    kl.pending_log.actions = [x for x in kl.pending_log.actions if x.path != "/cards/first.yobj"]
    res2 = kl.push_shallow(signer="op", committed_at=T3, message="rename")
    assert res2.kind == "fast_forward"
    pictures2 = next(c for c in navigate.children(store, res2.origin_root) if c.label == "/pictures")
    leaf2 = next(c for c in navigate.children(store, pictures2.kuri) if c.label == "/pictures/kuri.png.yobj")
    assert leaf2.size == e.size == len(kl.read_shallow("/pictures/kuri.png.yobj")) + held


def test_restage_record_reads_its_edges_through_the_ONE_parse_for_every_shape(tmp_path, monkeypatch):
    """`restage_record` names the blobs a record points at through `navigate.leaf_source`, the one parse
    of a `{"ypath": …}` edge. It used to parse `(rec.get(key) or {}).get("ypath")` itself, which raised
    AttributeError on a string `source` — a shape the read side has always treated as "no edge"."""
    from content.files import ypath_for
    origin_s, chain = _data_origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    pk, tk = kl.put_blob(b"picture"), kl.put_blob(b"thumb")
    seen = []
    monkeypatch.setattr(kl, "stage_record", lambda path, data, **kw: seen.append(kw["derivative_kuris"]))

    def edges(rec):
        seen.clear()
        kl.restage_record("/pictures/p.yobj", rec if isinstance(rec, bytes) else json.dumps(rec).encode(),
                          recorded_at=T3)
        return seen[-1]

    normal = _record("/ytypes/document/", source={"ypath": ypath_for("BK", pk)},
                     thumbnail={"ypath": ypath_for("BK", tk)})
    assert edges(normal) == [pk, tk]                                        # the normal case: both
    assert edges(_record("/ytypes/document/", source="a string")) == []    # was AttributeError
    assert edges(_record("/ytypes/document/", source=["a", "list"], thumbnail="x")) == []
    assert edges(_record("/ytypes/document/", source={"ypath": ypath_for("BK", pk)},
                         thumbnail="a string")) == [pk]
    assert edges(_record("/ytypes/document/", source={"ypath": "/docs/a.txt"})) == []   # a tree path
    assert edges(_record("/ytypes/document/", source={"ypath": 5})) == []  # a non-string ypath
    assert edges(_record("/ytypes/document/", source={"ypath": ""})) == []
    assert edges(b"\xff not json") == [] and edges(b"[1, 2]") == []


def test_stage_record_refuses_a_non_yobj_path(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    with pytest.raises(ValueError):
        kl.stage_record("/pictures/kuri.png", b"{}", recorded_at=T2)
