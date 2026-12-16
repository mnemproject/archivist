"""IX1a — the ENTRY FACTS: a validated record's type ancestry (`ytypes`) and edges (`graph`) ride in its
entry in the plaintext parent folder yObj, so a keyless reader of the tree (the index) can learn what a
SEALED record is and what it points at from the tree alone.

What these pin:
  · the writer that validated a record states its full ancestry and its edges; a raw/media leaf and a
    folder carry neither (absent is UNKNOWN, and the bytes of such an entry are unchanged);
  · every edge TARGET is a keyed hash under a key derived from the book key, never the target: the
    folder is plaintext and a record's edges name other books, hostnames and free text (the leak tests);
  · the delta cascade and the full cascade write IDENTICAL folder bytes with the facts present —
    including an untouched sibling whose facts the delta must carry verbatim;
  · an edge change re-files the record and rewrites its entry (the "updated" signal);
  · back-compat: a log / action row / tree without the fields loads, replays and cascades exactly as it
    did before the fields existed (pinned against kuris and bytes computed on the pre-IX1a tree).
"""
from __future__ import annotations

import json
import os
import random
import sys

import pytest

from content import navigate
from content.action_log import ActionLog, MergeConflict, action_from_row, action_row, replay
from content.archiver import Archiver
from content.cascade import Leaf, cascade, cascade_delta, leaf_of, record_facts
from content.crypto import generate_key
from content.databook import Databook
from content.delta_anchor import DeltaAnchorView, replay_delta
from content.predicates import edge_key, edge_target_hash, graph_edges
from content.schema import YObjValidationError, ancestry, validate_yobj_strict
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

sys.path.insert(0, os.path.dirname(__file__))
from test_databook import NOTE_TYPE, ChainedMnembook, _note  # noqa: E402

IMAGE_CHAIN = ["/ytypes/image/", "/ytypes/imedia/", "/ytypes/ibase/", "/ytypes/base/"]
NOTE_CHAIN = ["/ytypes/dbnote/", "/ytypes/base/"]
DOC_CHAIN = ["/ytypes/document/", "/ytypes/media/", "/ytypes/base/"]
TK = bytes(range(32))                          # a synthetic book key for the synthetic-leaf tests


def H(target: str, key: bytes = TK) -> str:
    return edge_target_hash(key, target)


def G(key: bytes, *pairs) -> list:
    """The expected `graph` of an entry: `(predicate, target)` pairs, hashed under `key`, sorted."""
    return [{"predicate": p, "target": t} for p, t in sorted((p, H(o, key)) for p, o in pairs)]


def _k(tag: str) -> str:
    return "blake3://" + (tag * 64)[:64]


def _store(tmp) -> ContentStore:
    return ContentStore(LocalDirBackend(str(tmp)))


def _items(store, root, folder) -> dict:
    """`{yobj_label: item}` of the folder at `folder` — the raw entries, as a keyless reader sees them."""
    kuri = navigate.resolve(store, root, folder)
    return {it["yobj_label"]: it for it in navigate.read_folder(store, kuri)["items"]}


def _edge(predicate: str, target: str) -> dict:
    return {"predicate": predicate, "ytype": "/ytypes/dbnote/", "ytype_label": "Db Note",
            "yobj": target, "yobj_label": target.rsplit("/", 1)[-1]}


# ---- the two computations ----------------------------------------------------------------------------

def test_ancestry_of_a_GLOBAL_chain_is_nearest_first_down_to_base():
    assert ancestry("/ytypes/image/") == IMAGE_CHAIN
    assert ancestry("/ytypes/list/") == ["/ytypes/list/", "/ytypes/base/"]


def test_ancestry_of_a_BOOK_LOCAL_type_uses_the_resolver_it_is_given():
    from content.schema import _load

    def load(name):
        return NOTE_TYPE if name == "dbnote" else _load(name)
    assert ancestry("/ytypes/dbnote/", load) == NOTE_CHAIN
    with pytest.raises(FileNotFoundError):
        ancestry("/ytypes/dbnote/")                          # the bundle alone does not know the type


def test_ancestry_names_a_DIAMONDS_shared_ancestor_once_after_both_parents():
    docs = {"d": ["/ytypes/b/", "/ytypes/c/"], "b": ["/ytypes/a/"], "c": ["/ytypes/a/"], "a": []}
    assert ancestry("/ytypes/d/", lambda n: {"inherits_from": docs[n]}) == [
        "/ytypes/d/", "/ytypes/c/", "/ytypes/b/", "/ytypes/a/"]


def test_ancestry_refuses_an_inheritance_cycle():
    with pytest.raises(YObjValidationError):
        ancestry("/ytypes/x/", lambda n: {"inherits_from": ["/ytypes/y/" if n == "x" else "/ytypes/x/"]})


def test_graph_edges_keeps_only_the_edge_and_is_order_independent():
    a = {"graph": [_edge("rel:references", "/n/b.yobj"), _edge("axiom:contradicts", "/n/z.yobj"),
                   _edge("rel:references", "/n/a.yobj"), _edge("rel:references", "/n/b.yobj"),
                   "rel:references", ["a", "b"], None]}                 # not edges: skipped, never split
    b = {"graph": list(reversed(a["graph"]))}
    want = G(TK, ("axiom:contradicts", "/n/z.yobj"), ("rel:references", "/n/a.yobj"),
             ("rel:references", "/n/b.yobj"))
    assert graph_edges(a, TK) == graph_edges(b, TK) == want
    assert graph_edges({"graph": []}, TK) == graph_edges({}, TK) == []


# ---- the edge target is a KEYED HASH, never the target --------------------------------------------

# Computed independently of `edge_target_hash`: HMAC-SHA256 under blake3.derive_key("mnem/edge-target/v1",
# TK) over "/notes/a.yobj". Pins the scheme — the context, the derivation, and that the raw content key is
# NOT the MAC key — so a later "simplification" cannot silently change every hash already sealed in a tree.
_PIN_TARGET = "/notes/a.yobj"
_PINNED_HASH = "hmac:48616ccdd728b442bfe2c1d04df1b3dd559534b6e6113f42fa8ca1cd7af4f0f0"
_PINNED_HOST = "hmac:012fd33a00a78c99cdf7ad2939802ae7ccce3303b28433eea38b5e1f49d3c432"   # over "nas-1"


def _independent(key: bytes, target: str) -> str:
    import hashlib
    import hmac
    import blake3
    k = blake3.blake3(key, derive_key_context="mnem/edge-target/v1").digest(length=32)
    return "hmac:" + hmac.new(k, target.encode(), hashlib.sha256).hexdigest()


def test_the_edge_target_hash_is_HMAC_under_a_DERIVED_key_never_the_content_key():
    import hashlib
    import hmac
    got = edge_target_hash(TK, _PIN_TARGET)
    assert got == _independent(TK, _PIN_TARGET) == _PINNED_HASH
    for spelling in ("/notes/a.yobj/", "notes/a.yobj", "//notes/a.yobj"):    # the path's other spellings
        assert edge_target_hash(TK, spelling) == _PINNED_HASH, spelling
    assert edge_target_hash(TK, "nas-1") == _independent(TK, "nas-1") == _PINNED_HOST
    assert got != "hmac:" + hmac.new(TK, _PIN_TARGET.encode(), hashlib.sha256).hexdigest()
    assert edge_key(TK) != TK and len(edge_key(TK)) == 32
    with pytest.raises(ValueError):
        edge_target_hash(b"", _PIN_TARGET)


def test_equal_targets_hash_equal_within_a_book_and_differently_across_books():
    other = bytes(reversed(range(32)))
    assert H("mnem://family/inventory/") == H("mnem://family/inventory/")
    assert H("mnem://family/inventory/") != H("mnem://family/inventory/", other)
    assert H("/a") != H("/a ")                               # EXACTLY as the record states it


def test_a_carrier_REFUSES_a_plaintext_target():
    """The last line: a writer that forgot to hash cannot get a plaintext target into an entry."""
    with pytest.raises(ValueError):
        Leaf("/n/x.yobj", _k("x"), NOTE_CHAIN[0], 1, ytypes=NOTE_CHAIN,
             graph=[{"predicate": "custody:runsOn", "target": "nas-1"}])
    with pytest.raises(ValueError):
        Leaf("/n/x.yobj", _k("x"), NOTE_CHAIN[0], 1, ytypes=NOTE_CHAIN,
             graph=[("custody:runsOn", "nas-1")])


def test_strings_are_not_split_into_ytypes_or_edge_pairs():
    leaf = Leaf("/n/x.yobj", _k("x"), NOTE_CHAIN[0], 1, ytypes="/ytypes/dbnote/", graph="ab")
    assert leaf.ytypes is None and leaf.graph is None


def test_an_entry_s_ytype_and_its_ancestry_head_are_ONE_spelling():
    with pytest.raises(ValueError):
        Leaf("/n/x.yobj", _k("x"), "dbnote", 1, ytypes=NOTE_CHAIN)


# ---- the writer: Databook.file_record ----------------------------------------------------------------

@pytest.fixture()
def book(tmp_path):
    chain = ChainedMnembook()
    b = Databook(Archiver(_store(tmp_path), chain), channel_id=9, book_uuid="DBK", key=generate_key())
    b.define_type(NOTE_TYPE, signer="s")
    return b


def _tree(book):
    return book._tree.store, book._tree.root_kuri   # noqa: SLF001 — the test reads the plaintext tree


def test_a_filed_record_s_entry_carries_its_ancestry_and_its_edges(book):
    rec = dict(_note("with edges"), graph=[_edge("rel:references", "/notes/n0.yobj"),
                                           _edge("axiom:contradicts", "/notes/m.yobj")])
    book.file_record(rec, "/notes/n1.yobj", signer="s")
    book.file_record(dict(_note("no edges"), uuid="11111111-2222-4333-8444-666666666666"),
                     "/notes/n2.yobj", signer="s")
    book.file_leaf("/notes/raw.bin", b"\x00opaque", signer="s")
    store, root = _tree(book)
    items = _items(store, root, "/notes")

    n1 = items["/notes/n1.yobj"]
    assert n1["ytype"] == "/ytypes/dbnote/" and n1["ytypes"] == NOTE_CHAIN
    assert n1["graph"] == G(book.key, ("axiom:contradicts", "/notes/m.yobj"),
                            ("rel:references", "/notes/n0.yobj"))
    n2 = items["/notes/n2.yobj"]
    assert n2["ytypes"] == NOTE_CHAIN and n2["graph"] == []          # KNOWN to have none — not unknown
    raw = items["/notes/raw.bin"]
    assert "ytypes" not in raw and "graph" not in raw                 # an unvalidated leaf: neither field
    ytdef = _items(store, root, "/.ytypes")["/.ytypes/dbnote.ytype"]
    assert "ytypes" not in ytdef and "graph" not in ytdef
    top = _items(store, root, "/")["/notes"]
    assert "ytypes" not in top and "graph" not in top                 # a folder entry never carries them


def test_a_folder_carrying_the_facts_passes_THE_ONE_GATE(book):
    book.file_record(dict(_note(), graph=[_edge("rel:references", "/notes/x.yobj")]),
                     "/notes/n1.yobj", signer="s")
    store, root = _tree(book)
    folder = navigate.read_folder(store, navigate.resolve(store, root, "/notes"))
    assert folder["items"][0]["ytypes"] == NOTE_CHAIN
    validate_yobj_strict(folder, stamp=False)                          # `/ytypes/list/` items stay open


def test_an_EDGE_CHANGE_rewrites_the_entry_and_the_folder_kuri(book):
    """The "updated" signal IX1b reads: re-filing the same path with different edges moves the entry."""
    book.file_record(dict(_note(), graph=[_edge("rel:references", "/notes/a.yobj")]),
                     "/notes/n1.yobj", signer="s")
    store, root1 = _tree(book)
    before = navigate.resolve(store, root1, "/notes")
    book.file_record(dict(_note(), graph=[_edge("axiom:contradicts", "/notes/a.yobj")]),
                     "/notes/n1.yobj", signer="s")
    store, root2 = _tree(book)
    after = navigate.resolve(store, root2, "/notes")
    assert after != before and root2 != root1
    assert _items(store, root2, "/notes")["/notes/n1.yobj"]["graph"] == G(
        book.key, ("axiom:contradicts", "/notes/a.yobj"))


def test_a_LOAD_keeps_every_entry_s_facts_through_an_unrelated_write(book, tmp_path):
    """`TreeBook.load` feeds the next FULL cascade: dropping the facts there would strip them from the
    whole book (and move its root) on the first unrelated write."""
    book.file_record(dict(_note(), graph=[_edge("rel:references", "/notes/a.yobj")]),
                     "/notes/n1.yobj", signer="s")
    store, root = _tree(book)
    fresh = TreeBook(Archiver(store, ChainedMnembook()), channel_id=9, book_uuid="DBK")
    fresh.load(root)
    assert fresh.root_kuri == root
    fresh.apply_leaves(add=[("/other/x.bin", _k("x"), "/ytypes/document/", 3)])
    n1 = _items(store, fresh.root_kuri, "/notes")["/notes/n1.yobj"]
    assert n1["ytypes"] == NOTE_CHAIN and n1["graph"] == G(book.key, ("rel:references", "/notes/a.yobj"))
    assert navigate.resolve(store, fresh.root_kuri, "/notes") == navigate.resolve(store, root, "/notes")


# ---- delta cascade == full cascade, with the facts ---------------------------------------------------

def _facts(rng, chain):
    if rng.random() < 0.3:
        return {}                                                     # a raw leaf: no facts
    edges = [{"predicate": rng.choice(["rel:references", "axiom:contradicts", "temporal:before"]),
              "target": H(f"/e/{rng.randint(0, 9)}.yobj")} for _ in range(rng.randint(0, 3))]
    rng.shuffle(edges)                                                # order must not matter
    return {"ytypes": chain, "graph": edges}


def _typed(rng):
    """`(ytype, facts)` — the leaf's ytype is its ancestry's head, as every writer files it."""
    chain = rng.choice([IMAGE_CHAIN, NOTE_CHAIN, DOC_CHAIN])
    return chain[0], _facts(rng, chain)


def test_cascade_delta_equals_full_cascade_BYTE_FOR_BYTE_with_facts_on_carried_siblings(tmp_path):
    rng = random.Random(7)
    base = {}
    for i in range(24):
        p = f"/{rng.choice(['a', 'b', 'a/c'])}/l{i}.yobj"
        yt, f = _typed(rng)
        base[p] = Leaf(p, _k(f"b{i}"), yt, rng.randint(0, 900), **f)
    live = _store(tmp_path / "live")
    root = cascade(base.values(), live).root_kuri
    changed = []
    for i, p in enumerate(rng.sample(sorted(base), 6)):
        yt, f = _typed(rng)
        changed.append(Leaf(p, _k(f"c{i}"), yt, 5, **f))                  # re-filed, new facts
    changed.append(Leaf("/a/new.yobj", _k("n"), NOTE_CHAIN[0], 9,
                        ytypes=NOTE_CHAIN, graph=[{"predicate": "rel:references", "target": H("/x")}]))
    removed = [sorted(base)[0]]

    delta = cascade_delta(root, live, changed=changed, removed=removed)
    final = dict(base)
    for l in changed:
        final[l.path] = l
    for p in removed:
        final.pop(p)
    oracle_store = _store(tmp_path / "oracle")
    oracle = cascade(final.values(), oracle_store)
    assert delta.root_kuri == oracle.root_kuri
    for folder, kuri in delta.folder_kuris.items():
        assert oracle.folder_kuris[folder] == kuri
        assert live.get(kuri) == oracle_store.get(kuri)              # the folder BYTES, not just the hash
    carried = [p for p in base if p not in {l.path for l in changed} and p not in removed
               and base[p].ytypes is not None]
    assert carried, "the case that matters: an untouched sibling carrying facts"
    for p in carried:
        item = _items(live, delta.root_kuri, p.rsplit("/", 1)[0])[p]
        assert item["ytypes"] == list(base[p].ytypes)


YT = NOTE_CHAIN[0]


def _base_book(store, leaves):
    book = TreeBook(Archiver(store, ChainedMnembook()), channel_id=7, book_uuid="BK")
    if leaves:
        book.apply_leaves(add=leaves)
    return book.root_kuri


def _random_base(rng):
    leaves = {}
    for _ in range(rng.randint(2, 12)):
        p = f"{rng.choice(['/photos', '/docs', '/a/b', '/a/c'])}/{rng.choice('xyz')}{rng.randint(0, 30)}.yobj"
        leaves[p] = (p, _k(f"L{rng.randint(0, 999)}"), YT, rng.randint(0, 5000), _facts(rng, NOTE_CHAIN))
    return list(leaves.values())


def _random_log(rng, base):
    log = ActionLog()
    paths = [t[0] for t in base]
    for _ in range(rng.randint(1, 6)):
        r = rng.random()
        if r < 0.45 and paths:
            p = rng.choice(paths)
        elif r < 0.75:
            p = f"{rng.choice(['/photos', '/docs', '/a/b', '/new/s'])}/n{rng.randint(0, 99)}.yobj"
        else:
            if paths:
                log.record_delete(rng.choice(paths), recorded_at="t")
            continue
        tag = f"r{rng.randint(0, 999)}"
        log.record_add(p, leaf_kuri=_k(tag), ytype=YT, size=rng.randint(0, 900), content_kuri=_k(tag + "c"),
                       recorded_at="t", facts=_facts(rng, NOTE_CHAIN) or None)
    return log


@pytest.mark.parametrize("seed", range(60))
def test_replay_delta_equals_replay_with_facts_fuzz(tmp_path, seed):
    """The full-vs-delta oracle (`test_replay_delta.py`) over bases AND logs that carry entry facts — and
    through a JSON round trip of the log, since a pending log / window record is persisted."""
    rng = random.Random(seed)
    store = _store(tmp_path)
    base = _random_base(rng)
    base_root = _base_book(store, base)
    log = ActionLog.from_json(_random_log(rng, base).to_json())

    oracle = TreeBook(Archiver(store, ChainedMnembook()), channel_id=7, book_uuid="BK")
    oracle.load(base_root)
    try:
        odocs = replay(log, oracle)
    except MergeConflict:
        odocs = None
    view = DeltaAnchorView(store, base_root, channel_id=7, book_uuid="BK")
    try:
        plan = replay_delta(log, view)
    except MergeConflict:
        plan = None
    assert (odocs is None) == (plan is None)
    if plan is None:
        return
    if plan["add"] or plan["remove"]:
        view.apply_delta(plan["add"], plan["remove"])
    assert plan["documents"] == odocs
    assert view.root_kuri == oracle.root_kuri


# ---- back-compat --------------------------------------------------------------------------------------

# Computed on the pre-IX1a tree (origin/main ff765f0f): a fact-less tree's kuris and a fact-less log's
# JSON must be exactly what they were before the fields existed.
_PRE_IX1A_ROOT = "blake3://ce893605aad10ac5f2779a9609f972855151be235a0f947f8881aca960ce6da8"
_PRE_IX1A_NOTES = "blake3://26d75ec92bd0df7bff4f2778f0be2e69e0c2593dba52b34c88ef838206480d21"
_PRE_IX1A_LOG = (
    '[{"base_kuri": "", "content_kuri": "blake3://' + "a" * 64 + '", "derivative_kuris": [], '
    '"folder_kuri": "", "kind": "add", "leaf_kuri": "blake3://' + "a" * 64 + '", "path": "/notes/a.yobj", '
    '"recorded_at": "2026-09-28T00:00:00Z", "size": 12, "ytype": "/ytypes/note/"}, {"base_kuri": "", '
    '"content_kuri": "", "derivative_kuris": [], "folder_kuri": "", "kind": "delete", "leaf_kuri": "", '
    '"path": "/notes/b.yobj", "recorded_at": "2026-09-28T00:00:01Z", "size": 0, "ytype": ""}]')


def test_a_tree_WITHOUT_facts_cascades_to_the_pre_IX1a_kuris(tmp_path):
    leaves = [Leaf("/notes/a.yobj", _k("a"), "/ytypes/note/", 12), Leaf("/notes/b.yobj", _k("b"), "/ytypes/note/", 30),
              Leaf("/media/p.jpg", _k("c"), "/ytypes/image/", 4000), Leaf("/top.txt", _k("d"), size=5)]
    r = cascade(leaves, _store(tmp_path))
    assert r.root_kuri == _PRE_IX1A_ROOT and r.folder_kuris["/notes"] == _PRE_IX1A_NOTES
    # and the delta, replacing a leaf with an identical fact-less one, lands on the same kuris
    d = cascade_delta(r.root_kuri, _store(tmp_path), changed=[Leaf("/notes/a.yobj", _k("a"), "/ytypes/note/", 12)])
    assert d.root_kuri == _PRE_IX1A_ROOT


def test_a_fact_less_log_serializes_to_the_pre_IX1a_bytes_and_round_trips():
    log = ActionLog()
    log.record_add("/notes/a.yobj", leaf_kuri="blake3://" + "a" * 64, ytype="/ytypes/note/", size=12,
                   content_kuri="blake3://" + "a" * 64, recorded_at="2026-09-28T00:00:00Z")
    log.record_delete("/notes/b.yobj", recorded_at="2026-09-28T00:00:01Z")
    assert log.to_json() == _PRE_IX1A_LOG
    back = ActionLog.from_json(_PRE_IX1A_LOG)                         # an OLD persisted pending log
    assert back.actions == log.actions
    assert back.actions[0].ytypes is None and back.actions[0].graph is None
    assert back.actions[0].add_tuple("/notes/a.yobj") == ("/notes/a.yobj", "blake3://" + "a" * 64,
                                                          "/ytypes/note/", 12)   # the 4-tuple it always was


def test_an_OLD_action_row_replays_to_an_entry_without_the_fields(tmp_path):
    store = _store(tmp_path)
    root = _base_book(store, [("/n/x.yobj", _k("x"), YT, 4, {"ytypes": NOTE_CHAIN, "graph": []})])
    old_row = {"kind": "add", "path": "/n/y.yobj", "leaf_kuri": _k("y"), "ytype": YT, "size": 6,
               "content_kuri": _k("y"), "recorded_at": "t", "base_kuri": "", "derivative_kuris": [],
               "folder_kuri": ""}
    log = ActionLog(actions=[action_from_row(old_row)])
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    plan = replay_delta(log, view)
    view.apply_delta(plan["add"], plan["remove"])
    items = _items(store, view.root_kuri, "/n")
    assert "ytypes" not in items["/n/y.yobj"] and "graph" not in items["/n/y.yobj"]
    assert items["/n/x.yobj"]["ytypes"] == NOTE_CHAIN                 # the sibling's facts carried over


def test_a_fact_bearing_action_row_round_trips_in_the_folder_entry_form():
    log = ActionLog()
    a = log.record_add("/n/y.yobj", leaf_kuri=_k("y"), ytype=YT, size=6, content_kuri=_k("y"),
                       recorded_at="t", facts={"ytypes": NOTE_CHAIN,
                                               "graph": G(TK, ("rel:references", "/b"),
                                                          ("rel:references", "/a"))[::-1]})
    row = action_row(a)
    assert row["ytypes"] == NOTE_CHAIN
    assert row["graph"] == G(TK, ("rel:references", "/a"), ("rel:references", "/b"))
    assert action_from_row(json.loads(json.dumps(row))) == a
    assert leaf_of(a.add_tuple(a.path)) == Leaf("/n/y.yobj", _k("y"), YT, 6, ytypes=NOTE_CHAIN,
                                                 graph=row["graph"])


def test_record_facts_is_the_pair_of_the_two_computations_and_WITHOUT_A_KEY_states_no_edges(tmp_path):
    rec = {"ytype": "image", "graph": [_edge("rel:references", "/a")]}      # a bare-name spelling
    assert record_facts(rec, None, TK) == {"ytypes": IMAGE_CHAIN, "graph": G(TK, ("rel:references", "/a"))}
    assert record_facts(rec) == {"ytypes": IMAGE_CHAIN}                  # no key → no `graph`, never plain
    leaf = Leaf("/p.yobj", _k("p"), IMAGE_CHAIN[0], 1, **record_facts(rec))
    store = _store(tmp_path)
    item = navigate.read_folder(store, cascade([leaf], store).root_kuri)["items"][0]
    assert item["ytypes"] == IMAGE_CHAIN and "graph" not in item


def test_a_three_way_MERGE_keeps_both_sides_facts(tmp_path):
    """A reconciled push re-cascades the merged leaf set: ours' leaves come off a walk and theirs' off a
    diff, and both must bring their entry facts or the merge silently strips them."""
    from content.merge import merge_trees
    store = _store(tmp_path)
    ours_f = {"ytypes": NOTE_CHAIN, "graph": [{"predicate": "rel:references", "target": H("/o")}]}
    theirs_f = {"ytypes": IMAGE_CHAIN, "graph": []}
    base = cascade([Leaf("/n/keep.yobj", _k("k"), YT, 1, **ours_f)], store).root_kuri
    ours = cascade([Leaf("/n/keep.yobj", _k("k"), YT, 1, **ours_f),
                    Leaf("/n/ours.yobj", _k("o"), YT, 2, **ours_f)], store).root_kuri
    theirs = cascade([Leaf("/n/keep.yobj", _k("k"), YT, 1, **ours_f),
                      Leaf("/n/theirs.yobj", _k("t"), "/ytypes/image/", 3, **theirs_f)], store).root_kuri
    merged = merge_trees(store, base, ours, theirs)
    assert not merged.conflicts
    by = {l.path: l for l in merged.leaves}
    assert by["/n/ours.yobj"].ytypes == tuple(NOTE_CHAIN) and by["/n/keep.yobj"].graph == (("rel:references", H("/o")),)
    assert by["/n/theirs.yobj"].ytypes == tuple(IMAGE_CHAIN) and by["/n/theirs.yobj"].graph == ()
    three = cascade([Leaf("/n/keep.yobj", _k("k"), YT, 1, **ours_f), Leaf("/n/ours.yobj", _k("o"), YT, 2, **ours_f),
                     Leaf("/n/theirs.yobj", _k("t"), "/ytypes/image/", 3, **theirs_f)], store).root_kuri
    assert cascade(merged.leaves, store).root_kuri == three


def test_a_three_way_MERGE_taking_theirs_MODIFIED_record_keeps_its_facts(tmp_path):
    """The reconciled-push case the gate found unpinned: theirs MODIFIED a record ours did not touch, so
    the merge takes theirs' version off a `treediff` MODIFIED change — which must carry the new facts."""
    from content.merge import merge_trees
    from content.treediff import MODIFIED, diff_trees
    store = _store(tmp_path)
    old_f = {"ytypes": NOTE_CHAIN, "graph": [{"predicate": "rel:references", "target": H("/old")}]}
    new_f = {"ytypes": NOTE_CHAIN, "graph": [{"predicate": "axiom:contradicts", "target": H("/new")}]}
    base = cascade([Leaf("/n/r.yobj", _k("r"), YT, 1, **old_f)], store).root_kuri
    ours = cascade([Leaf("/n/r.yobj", _k("r"), YT, 1, **old_f),
                    Leaf("/o/x.yobj", _k("x"), YT, 1, **old_f)], store).root_kuri
    theirs = cascade([Leaf("/n/r.yobj", _k("s"), YT, 2, **new_f)], store).root_kuri
    [ch] = diff_trees(store, base, theirs)
    assert ch.change == MODIFIED and ch.ytypes == tuple(NOTE_CHAIN)
    assert ch.graph == (("axiom:contradicts", H("/new")),)
    merged = merge_trees(store, base, ours, theirs)
    r = {l.path: l for l in merged.leaves}["/n/r.yobj"]
    assert r.kuri == _k("s") and r.graph == (("axiom:contradicts", H("/new")),)


# ---- THE LEAK: nothing an edge points at is readable in the plaintext tree ----------------------------

LEAKY = ["mnem://family/inventory/objects/storage/4f/9a/4f9a1c2d-0001.yobj", "nas-1",
         "the shoebox under Amma's bed"]


def test_a_record_s_OTHER_BOOK_URI_HOSTNAME_and_FREE_TEXT_edges_are_hashed_never_written(book):
    """Real writers put another book's `mnem://` URI (ops/operator-status.py), a hostname
    (`custody:runsOn → "nas-1"`, content/service.py) and free text in `graph[].yobj`. The folder entry is
    plaintext; it must record every one of those edges and contain NONE of their targets."""
    from content.service import build_service
    svc = build_service("index", runs_on=LEAKY[1])
    svc["graph"] += [_edge("custody:storedOn", LEAKY[0]), _edge("rel:references", LEAKY[2])]
    book.file_record(svc, "/services/idx.yobj", signer="s")
    rec = dict(_note(), graph=[_edge("rel:references", t) for t in LEAKY])
    book.file_record(rec, "/notes/n1.yobj", signer="s")
    store, root = _tree(book)
    for folder in ("/services", "/notes"):
        raw = bytes(store.get(navigate.resolve(store, root, folder))).decode()
        for t in LEAKY:
            assert t not in raw and json.dumps(t)[1:-1] not in raw, f"{t!r} leaked into {folder}"
    svc_item = _items(store, root, "/services")["/services/idx.yobj"]
    assert len(svc_item["graph"]) == 3 and all(e["target"].startswith("hmac:") for e in svc_item["graph"])
    assert {"predicate": "custody:runsOn", "target": H(LEAKY[1], book.key)} in svc_item["graph"]
    note_item = _items(store, root, "/notes")["/notes/n1.yobj"]
    assert note_item["graph"] == G(book.key, *[("rel:references", t) for t in LEAKY])
    # equal targets across two records hash equal — so a keyed query can find both
    shared = {e["target"] for e in svc_item["graph"]} & {e["target"] for e in note_item["graph"]}
    assert shared == {H(t, book.key) for t in LEAKY}


def test_the_SAME_record_in_two_books_hashes_its_targets_differently(tmp_path):
    a = Databook(Archiver(_store(tmp_path / "a"), ChainedMnembook()), channel_id=1, book_uuid="A",
                 key=generate_key())
    b = Databook(Archiver(_store(tmp_path / "b"), ChainedMnembook()), channel_id=2, book_uuid="B",
                 key=generate_key())
    targets = []
    for bk in (a, b):
        bk.define_type(NOTE_TYPE, signer="s")
        bk.file_record(dict(_note(), graph=[_edge("rel:references", "nas-1")]), "/n/x.yobj", signer="s")
        store, root = _tree(bk)
        targets.append(_items(store, root, "/n")["/n/x.yobj"]["graph"][0]["target"])
    assert targets[0] != targets[1]


# ---- same-book path targets are normalized before hashing; everything else hashes exactly -------------

@pytest.mark.parametrize("target,is_path", [
    ("/notes/a.yobj", True), ("/notes/a.yobj/", True), ("notes/a.yobj", True), ("//notes/a.yobj", True),
    ("/", True), ("nas-1", False), ("example.com", False), ("mnem://family/inventory/x.yobj", False),
    ("https://example.com/a", False), ("urn:x/y", False), ("host:8080/p", False),
    ("the shoebox / under the bed", False), ("", False),
    ("/My Photos/IMG 1.jpg", True), ("/My Photos/IMG 1.jpg/", True),       # absolute: spaces are paths
    ("/uploads/operator/pictures/For NGS copy.jpg.yobj", True),
    ("My Photos/IMG 1.jpg", False), ("and/or this", False),              # relative + space: free text
    ("/mnem://x", False),
])
def test_is_book_path_is_conservative(target, is_path):
    from content.predicates import is_book_path
    assert is_book_path(target) is is_path


def test_the_four_spellings_of_one_path_hash_EQUAL_and_a_URI_or_hostname_hashes_EXACTLY():
    spellings = ["/notes/a.yobj", "/notes/a.yobj/", "notes/a.yobj", "//notes/a.yobj"]
    assert len({H(t) for t in spellings}) == 1
    assert H("mnem://family/inventory/x.yobj") == _independent(TK, "mnem://family/inventory/x.yobj")
    assert H("mnem://family/inventory/x.yobj") != H("mnem://family/inventory/x.yobj/")   # a URI: as stated
    assert H("nas-1") == _independent(TK, "nas-1") != H("/nas-1")          # a hostname is not a path
    rec = {"graph": [_edge("rel:references", t) for t in spellings]}
    assert graph_edges(rec, TK) == G(TK, ("rel:references", "/notes/a.yobj"))   # one edge, not four


# ---- a READ never raises over a stored fact, and a malformed one is UNKNOWN ---------------------------

def _foreign(store, **patch):
    """A tree whose `/n/x.yobj` entry was written by SOMEONE ELSE — its item patched with `patch` — so the
    readers meet stored facts this writer would never have produced. Returns the root kuri."""
    from content.cascade import _folder_entry
    from content.tree import build_list_yobj, canonical_json
    r = cascade([Leaf("/n/x.yobj", _k("x"), "/ytypes/note/", 3), Leaf("/n/y.yobj", _k("y"), "/ytypes/note/", 4)],
                store)
    folder = navigate.read_folder(store, r.folder_kuris["/n"])
    folder["items"][0].update(patch)
    nk = store.put(canonical_json(folder).encode())
    return store.put(canonical_json(build_list_yobj("/", [_folder_entry("/n", nk, 2)])).encode())


MALFORMED = [
    {"ytypes": ["/ytypes/note/", ""]},                                  # an empty member
    {"ytypes": ["/ytypes/note/", 7]},                                   # a non-string member
    {"ytypes": ["/ytypes/other/", "/ytypes/base/"]},                    # a head that is not the ytype
    {"ytypes": "/ytypes/note/"},                                        # a bare string
    {"ytypes": ["/ytypes/note/", "/ytypes/base/"], "graph": [{"predicate": 5, "target": "hmac:" + "0" * 64}]},
    {"ytypes": ["/ytypes/note/", "/ytypes/base/"], "graph": ["rel:references"]},
    {"ytypes": ["/ytypes/note/", "/ytypes/base/"], "graph": [{"predicate": "rel:references", "target": "nas-1"}]},
    {"ytypes": ["/ytypes/note/", "/ytypes/base/"],
     "graph": [{"predicate": "rel:references", "target": "hmac:" + "0" * 64}, "junk"]},
]


@pytest.mark.parametrize("patch", MALFORMED)
def test_EVERY_read_path_treats_malformed_stored_facts_as_UNKNOWN_and_never_raises(tmp_path, patch):
    from content.merge import merge_trees
    from content.treediff import diff_trees
    store = _store(tmp_path)
    root = _foreign(store, **patch)
    kid = {c.label: c for c in navigate.list_folder(store, root, "/n")}["/n/x.yobj"]
    good_ancestry = patch["ytypes"] == ["/ytypes/note/", "/ytypes/base/"]   # only `graph` is malformed
    assert kid.ytypes == (tuple(patch["ytypes"]) if good_ancestry else None)
    if "graph" in patch:
        assert kid.graph is None, "a malformed graph must read as UNKNOWN, never as known-empty ()"
    tb = TreeBook(Archiver(store, ChainedMnembook()), channel_id=7, book_uuid="BK")
    tb.load(root)                                                        # must not raise
    d = cascade_delta(root, store, changed=[Leaf("/n/y.yobj", _k("z"), "/ytypes/note/", 4)])
    carried = _items(store, d.root_kuri, "/n")["/n/x.yobj"]
    if "graph" in patch:
        assert "graph" not in carried, "a re-cascade rewrote an unreadable graph as a claim"
    list(diff_trees(store, _foreign(store), root))
    merge_trees(store, _foreign(store), root, _foreign(store))


def test_a_foreign_entry_whose_ancestry_HEAD_mismatches_loads_as_unknown(tmp_path):
    store = _store(tmp_path)
    root = _foreign(store, ytypes=["/ytypes/other/", "/ytypes/base/"])
    tb = TreeBook(Archiver(store, ChainedMnembook()), channel_id=7, book_uuid="BK")
    tb.load(root)
    assert tb._leaves["/n/x.yobj"].ytypes is None                       # noqa: SLF001


def test_a_NON_CANONICAL_ytype_spelling_is_filed_under_its_ref(book):
    """A record may spell its ytype as a bare name; the gate accepts it. The entry must still use ONE
    spelling for `ytype` and `ytypes[0]` — the ref — or an ancestor filter misses the record."""
    book.file_record(dict(_note(), ytype="dbnote"), "/notes/bare.yobj", signer="s")
    store, root = _tree(book)
    item = _items(store, root, "/notes")["/notes/bare.yobj"]
    assert item["ytype"] == item["ytypes"][0] == "/ytypes/dbnote/"


def test_an_ABSOLUTE_path_with_SPACES_hashes_equal_across_spellings_and_a_RELATIVE_one_stays_exact():
    """Real tree paths carry spaces; v1 hashes seal forever, so this is settled before anything is written.
    A relative string with a space stays exact: `and/or this` is prose, not `/and/or this`."""
    assert H("/My Photos/IMG 1.jpg") == H("/My Photos/IMG 1.jpg/") == H("//My Photos/IMG 1.jpg")
    assert H("My Photos/IMG 1.jpg") == _independent(TK, "My Photos/IMG 1.jpg")      # exactly as stated
    assert H("My Photos/IMG 1.jpg") != H("/My Photos/IMG 1.jpg")
    assert H("and/or this") == _independent(TK, "and/or this")
