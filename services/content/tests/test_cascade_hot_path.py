"""The cascade HOT PATH: two optimizations that must produce exactly the SAME BYTES as before.

`cascade` / `cascade_delta` run on every write path in the deployment, so a change here that moves one
byte does not merely slow a tree down — it anchors a DIFFERENT tree under the same commit. Two changes
landed on this path:

  1. `content.schema.validate_yobj` caches the COMPILED jsonschema validator per
     (ytype, strict, grandfathered) instead of calling `jsonschema.validate`, which re-ran
     `check_schema` — the META-schema check — for every folder yObj the cascade built.
  2. `cascade_delta(folder_cache=…)` reuses the folder-children dict `navigate.classify` already filled
     during `replay_delta`, so one window reads each touched folder ONCE instead of twice.

Neither may move a byte, and "the two cascade paths still agree with each other" is NOT sufficient
evidence: a validation change moves `cascade` and `cascade_delta` TOGETHER, so the existing
delta-vs-full equivalence tests would stay green while every root in the deployment moved. This file
therefore pins ABSOLUTE root kuris — constants measured on the pre-change implementation
(`origin/main` @ 1f356634) — over a realistic member-sharded corpus at three member counts and over
five delta shapes (adds incl. a fresh shard, modifies, deletes that PRUNE a folder, a mixed window,
and mounts), plus the set of blobs each run stored.

A golden here is a claim about bytes the deployment has already anchored. Re-deriving one from a tree
that moved is not a fix; it is the corruption this file exists to catch.

THE CONSTANTS BELOW WERE RE-MEASURED ONCE, on purpose, for `/ytypes/list/` 2.0.0 -> 2.1.0 (`leaf_count`).
Every folder yObj gained a field and a new `ytype_version`/`ytype_uri` stamp, so every folder kuri and
every root moved — inherent to that change, not incidental. Two things keep this from becoming the
excuse the header warns about:

  · `test_the_goldens_moved_BECAUSE_of_leaf_count_and_nothing_else` states the cause in checkable terms.
    A LATER accidental move leaves that test green and the golden mismatch standing alone, unexplained;
  · the superseded 2.0.0 constants are kept here, so the one sanctioned move is auditable rather than a
    hash silently replaced by another hash:

      base   7 -> 7961873703607c4bd864ec0ea8416901b4e92453ab37d5dd09fa97bd076d5ed0 (blobs 7a2926ce…)
      base  61 -> c1c23b590f8cda353ffd5790be64228bb434d7da56318166749ad91f91802128 (blobs e7c27fad…)
      base 300 -> 488354eae741e89e2361e17cb857494b42eafa26e03a0b9206d29dab64ce3951 (blobs db3d390e…)
      delta   7: add 4bfb50ac… modify ecb52afd… delete b3755d17… mixed 990cbcc6… mount ab014a25…
      delta  61: add 57bd0a7f… modify 7073bbae… delete 8a4bb457… mixed 9d7a8ce9… mount 05de9cc9…
      delta 300: add 17e875f3… modify 8f9fbf1d… delete 043e3471… mixed 40bd0c58… mount 01490741…

No re-anchor is forced by this: a book's folders re-stamp on its next write, which was going to move
that root anyway. A backfill is an optional extra write that makes every count known at once.

Run: cd services/content && .venv/bin/python -m pytest tests/test_cascade_hot_path.py -q
"""
from __future__ import annotations

import hashlib
import json

import pytest

from content import navigate, schema as SCH
from content.cascade import Leaf, Mount, cascade, cascade_delta
from content.delta_anchor import DeltaAnchorView
from content.store import ContentStore, LocalDirBackend

jsonschema = pytest.importorskip("jsonschema")

MEMBER_COUNTS = (7, 61, 300)
SHAPES = ("add", "modify", "delete", "mixed", "mount")


# ---- the corpus -------------------------------------------------------------------------------------
#
# Shaped like the real one: members sharded two levels deep on a synthetic uuid
# (`/members/<ab>/<cd>/<uuid>/…`), each with a profile leaf and 1–4 posts, plus a shallow top-level file
# so the tree is not uniform. Everything is derived from the member index by hashing, so the corpus is a
# pure function of `members` — reproducible on any machine, and the goldens below mean something.

def _uuid(i: int) -> str:
    h = hashlib.sha256(f"member-{i}".encode()).hexdigest()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def _home(i: int) -> str:
    u = _uuid(i)
    return f"/members/{u[0:2]}/{u[2:4]}/{u}"


def _kuri(tag: str) -> str:
    return "blake3://" + hashlib.sha256(tag.encode()).hexdigest()


def _size(tag: str) -> int:
    return int(hashlib.sha256(tag.encode()).hexdigest()[:6], 16) % 50000


def base_leaves(members: int) -> list[Leaf]:
    out = [Leaf("/README.md", _kuri("readme"), size=_size("readme"))]
    for i in range(members):
        home = _home(i)
        out.append(Leaf(f"{home}/profile.yobj", _kuri(f"p{i}"), "/ytypes/person/", _size(f"p{i}")))
        for n in range(i % 4 + 1):
            out.append(Leaf(f"{home}/posts/{n}.yobj", _kuri(f"post-{i}-{n}"),
                            "/ytypes/document/", _size(f"post-{i}-{n}")))
    return sorted(out, key=lambda l: l.path)


def delta_for(members: int, shape: str) -> tuple[list[Leaf], list[str], list[Mount]]:
    """`(changed, removed, mounts)` for one window over the `members` corpus — deterministic."""
    picks = [i for i in range(members) if i % 5 == 0][:6] or [0]
    homes = [_home(i) for i in picks]
    if shape == "add":
        # net-new leaves, plus a member whose shard folders do not exist yet (a fresh two-level shard)
        fresh = _uuid(members + 1)
        out = [Leaf(f"{h}/posts/9.yobj", _kuri(f"new{h}"), "/ytypes/document/", _size(f"new{h}"))
               for h in homes]
        out.append(Leaf(f"/members/{fresh[0:2]}/{fresh[2:4]}/{fresh}/profile.yobj",
                        _kuri("fresh"), "/ytypes/person/", 4242))
        return out, [], []
    if shape == "modify":
        return ([Leaf(f"{h}/profile.yobj", _kuri(f"mod{h}"), "/ytypes/person/", _size(f"mod{h}"))
                 for h in homes], [], [])
    if shape == "delete":
        # every `posts/` folder of a member with exactly one post EMPTIES here, so the delta must prune
        return [], [f"{h}/posts/0.yobj" for h in homes], []
    if shape == "mixed":
        chg = [Leaf(f"{homes[0]}/profile.yobj", _kuri("mx1"), "/ytypes/person/", 11),
               Leaf(f"{homes[-1]}/posts/7.yobj", _kuri("mx2"), "/ytypes/document/", 22),
               Leaf("/README.md", _kuri("mx3"), size=33)]
        return chg, [f"{homes[1 % len(homes)]}/posts/0.yobj"], []
    if shape == "mount":
        return [], [], [Mount(path="/feed/reel-1", kuri=_kuri("subtree-a")),
                        Mount(path=f"{homes[0]}/mirror", kuri=_kuri("subtree-b"))]
    raise AssertionError(shape)


def apply_to(leaves: list[Leaf], changed: list[Leaf], removed: list[str]) -> list[Leaf]:
    by_path = {l.path: l for l in leaves}
    for l in changed:
        by_path[l.path] = l
    for p in removed:
        by_path.pop(p, None)
    return sorted(by_path.values(), key=lambda l: l.path)


# ---- store helpers ----------------------------------------------------------------------------------

class CountingStore:
    """A `ContentStore` that counts every get, and by which kuri — the read-cost instrument."""

    def __init__(self, inner):
        self.inner = inner
        self.gets: list[str] = []
        self.puts: list[str] = []

    def get(self, kuri):
        self.gets.append(kuri)
        return self.inner.get(kuri)

    def put(self, data, **kw):
        kuri = self.inner.put(data, **kw)
        self.puts.append(kuri)
        return kuri


def _blobset(root) -> str:
    """A digest of the set of blobs the run STORED — pins that the same folder yObjs landed, not only
    that the root came out the same."""
    names = sorted(p.name for p in root.rglob("*") if p.is_file())
    return hashlib.sha256("\n".join(names).encode()).hexdigest()


def _store(tmp_path, name):
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    return ContentStore(LocalDirBackend(d)), d


# ---- why the goldens moved once, deliberately -------------------------------------------------------

def _all_folders(store, root_kuri):
    """Every folder yObj in the tree under `root_kuri`, by path."""
    out = {}

    def walk(path, kuri):
        out[path] = navigate.read_folder(store, kuri)
        for c in navigate.children(store, kuri):
            if c.is_folder:
                walk(c.label, c.kuri)

    walk("/", root_kuri)
    return out


@pytest.mark.parametrize("members", MEMBER_COUNTS)
def test_the_goldens_moved_BECAUSE_of_leaf_count_and_nothing_else(tmp_path, members):
    """The one sanctioned reason the constants above were re-measured — pinned so the NEXT move cannot
    borrow this one's excuse.

    `/ytypes/list/` 2.1.0 adds `leaf_count`, and `validate_yobj` stamps `ytype_version`/`ytype_uri` from
    the bundle, so every folder yObj in the deployment gained a field AND changed its version stamp. That
    moves every folder kuri and therefore every root — inherent to the change, not incidental to it.

    This test states the cause in checkable terms: if a future edit moves these roots again, this test
    still passes and the golden mismatch stands alone with no explanation attached to it. That is the
    whole point — re-deriving a golden is only ever defensible with a green claim about WHY."""
    store, _ = _store(tmp_path, "cause")
    res = cascade(base_leaves(members), store)
    folders = _all_folders(store, res.root_kuri)
    assert folders, "no folders walked — the corpus is not what this test thinks it is"

    for path, yobj in folders.items():
        assert yobj["ytype_version"] == "2.1.0", f"{path} is not stamped 2.1.0"
        assert yobj["ytype_uri"].endswith("/2.1.0/list.ytype"), f"{path} uri is stale: {yobj['ytype_uri']}"
        assert "leaf_count" in yobj, f"{path} carries no leaf_count — the corpus grafts nothing, so every "
        #                              folder here is fully owned and must be accounted

    # the count is the LEAF total, not a child count: the sharded corpus has more folders than members,
    # and the root must still report exactly the number of files.
    assert folders["/"]["leaf_count"] == len(base_leaves(members))
    assert len(folders) > 1, "the corpus is not sharded — this would not exercise transparency"
    assert folders["/"]["leaf_count"] != len(folders["/"]["items"]), \
        "root leaf_count equals its direct-child count — the corpus is too flat to prove anything"


def test_an_UNACCOUNTED_graft_leaves_the_folders_above_it_unknown(tmp_path):
    """The mount shape's goldens encode this, so it is asserted rather than left implicit in a hash.

    `delta_for(..., "mount")` grafts by kuri without a `leaf_count`, which is the cross-book case: the
    cascade cannot reach the origin book's store to count it and must not guess. Every folder from the
    mount up therefore omits the field, and a reader gets UNKNOWN rather than a total that silently
    excludes everything under the graft."""
    changed, removed, mounts = delta_for(7, "mount")
    assert mounts, "the mount shape grafts nothing — this test proves nothing"
    assert all(m.leaf_count is None for m in mounts), "this shape is meant to graft UNACCOUNTED"

    store, _ = _store(tmp_path, "unaccounted")
    base = cascade(base_leaves(7), store)
    assert "leaf_count" in navigate.read_folder(store, base.root_kuri), "the base tree is not accounted"

    res = cascade_delta(base.root_kuri, store, changed=changed, removed=removed, mounts=mounts)
    root = navigate.read_folder(store, res.root_kuri)
    assert "leaf_count" not in root, \
        f"the root claims {root.get('leaf_count')} leaves while a graft beneath it is uncounted"

    # …and supplying the count restores it, so the unknown is the graft's silence and not a dead field.
    counted = [Mount(path=m.path, kuri=m.kuri, leaf_count=4) for m in mounts]
    res2 = cascade_delta(base.root_kuri, store, changed=changed, removed=removed, mounts=counted)
    assert "leaf_count" in navigate.read_folder(store, res2.root_kuri)


# ---- the goldens ------------------------------------------------------------------------------------

GOLDEN_BASE = {
    7: ("blake3://84df28542353cb67a9b2a7896256ad66e116ad27571dd344d4c58fd1194e8f41",
        "8a4d700ed2247d41e48367e550226de43e92eba0d490a52bf88895b04e77de25"),
    61: ("blake3://b19810cb752df3daea924801731a24f9178d7840d74d774d44021ceb84b2e4d8",
         "911307972099847472f12b3532ae4cb5a42334a4c6aae6647c973c57b5c1ca17"),
    300: ("blake3://2abb553bcf6f4fee962ab28b81492d1e6a06282dd6496a78933f171ac551352e",
          "e63ae85f331a92eb6d09ff2772be82dd14397782e21748df6052b47d224978a6"),
}
GOLDEN_DELTA = {
    (7, "add"): "blake3://bfce68179071f00fb655a5b221a5117fcfb5706e1881f1f4fcb532ed3acd584b",
    (7, "modify"): "blake3://de993ec8d936ae69f79b20f337e39d5b17e3abff61442210254cf18f2c03a533",
    (7, "delete"): "blake3://6fb125f127be913b2573940ccf5c8903ea76dd0060ca66388886fbdf3475dde5",
    (7, "mixed"): "blake3://97f97ce1f7d230f75f523d15d59f74fd2429d6d27efa785882f53796bccd2303",
    (7, "mount"): "blake3://58f7bf879da55d8deebec8ead0808c648668a624526305e637a5d114f48de98a",
    (61, "add"): "blake3://c8e8ac06681e076a61b615440203cace4a58ea01c05893af219d9113890f7c7c",
    (61, "modify"): "blake3://eab1507ec414675a33eaa377fc2b0047e556bbdb06fcdfe2cb057b9ffa3c9914",
    (61, "delete"): "blake3://3a6b3a2312048820f3e326a09949aa060d33df1a8b1a13266ede0e158457f9a0",
    (61, "mixed"): "blake3://53a27ff96a588d6f9d60d8272c5c54a94b959df78f0a7381f23ddff31026ea41",
    (61, "mount"): "blake3://7d5ef80ba0f97852e518b63bcfb9a11c269d73861ef04db351ca66c066c89c44",
    (300, "add"): "blake3://8fea7c0ba5d1c5511bfa6125e4fb71e250d559ba89ce9e0a61789a684e436f5a",
    (300, "modify"): "blake3://4dd274c13a2df5ebde3ab223cdb85f46806a58cf10420b59b7581f0558ab65d0",
    (300, "delete"): "blake3://5d7243e0a1c8d676d83797cf20222b5c883cdb91c438412201f1af6d62696683",
    (300, "mixed"): "blake3://c52cd17b5ac5c00b8f049200dd06bfefba5c81a92d9da7b7aeb5087c8c995545",
    (300, "mount"): "blake3://f26a61497629f433095869a1a2778c3b5c39f6bb6192cd638e90d8133b609c88",
}


@pytest.mark.parametrize("members", MEMBER_COUNTS)
def test_base_corpus_root_and_blobs_are_unchanged(tmp_path, members):
    """A full `cascade` over the corpus derives the PINNED root and stores the PINNED blob set."""
    store, root = _store(tmp_path, "base")
    res = cascade(base_leaves(members), store)
    want_root, want_blobs = GOLDEN_BASE[members]
    assert res.root_kuri == want_root, "the full cascade moved the root — the tree is NOT the same tree"
    assert _blobset(root) == want_blobs, "the same root from a different blob set — folder yObjs moved"


@pytest.mark.parametrize("members", MEMBER_COUNTS)
@pytest.mark.parametrize("shape", SHAPES)
def test_delta_window_root_is_unchanged(tmp_path, members, shape):
    """`cascade_delta` over the corpus derives the PINNED post-window root, cached or not, and agrees
    with the full-cascade oracle over the resulting leaf set."""
    changed, removed, mounts = delta_for(members, shape)
    want = GOLDEN_DELTA[(members, shape)]

    store, _ = _store(tmp_path, "live")
    base = cascade(base_leaves(members), store)
    plain = cascade_delta(base.root_kuri, store, changed=changed, removed=removed, mounts=mounts)
    assert plain.root_kuri == want

    # …and with the shared folder cache threaded in, byte for byte, including every folder kuri,
    # the size delta, the prior-kuri map and the pruned set.
    store2, _ = _store(tmp_path, "live2")
    base2 = cascade(base_leaves(members), store2)
    cached = cascade_delta(base2.root_kuri, store2, changed=changed, removed=removed, mounts=mounts,
                           folder_cache={})
    assert cached.root_kuri == want
    assert (cached.folder_kuris, cached.size_delta, cached.prior_folder_kuris, cached.pruned) == \
           (plain.folder_kuris, plain.size_delta, plain.prior_folder_kuris, plain.pruned)

    if not mounts:   # a mount has no full-cascade leaf-set oracle (nothing under it is this tree's)
        oracle_store, _ = _store(tmp_path, "oracle")
        oracle = cascade(apply_to(base_leaves(members), changed, removed), oracle_store)
        assert oracle.root_kuri == want


@pytest.mark.parametrize("members", MEMBER_COUNTS)
@pytest.mark.parametrize("shapes", (("modify", "delete"), ("add", "mount"), ("mount", "mixed")))
def test_a_prefilled_folder_cache_never_changes_the_result(tmp_path, members, shapes):
    """The cache is keyed by folder KURI — a content address — so an entry can never go stale. Pinned
    the hard way: prefill it from the BASE tree, run a window, then run a SECOND window off the first
    window's root with the SAME (now full of old-tree entries) cache, and require the same roots a
    cold cache produces."""
    leaves = base_leaves(members)
    c1, r1, m1 = delta_for(members, shapes[0])
    c2, r2, m2 = delta_for(members, shapes[1])

    cold, _ = _store(tmp_path, "cold")
    b = cascade(leaves, cold)
    w1 = cascade_delta(b.root_kuri, cold, changed=c1, removed=r1, mounts=m1)
    w2 = cascade_delta(w1.root_kuri, cold, changed=c2, removed=r2, mounts=m2)

    warm, _ = _store(tmp_path, "warm")
    b2 = cascade(leaves, warm)
    shared: dict = {}
    for f in b2.folder_kuris.values():           # prefill with every folder of the BASE tree
        shared[f] = navigate.children(warm, f)
    x1 = cascade_delta(b2.root_kuri, warm, changed=c1, removed=r1, mounts=m1, folder_cache=shared)
    x2 = cascade_delta(x1.root_kuri, warm, changed=c2, removed=r2, mounts=m2, folder_cache=shared)
    assert (x1.root_kuri, x2.root_kuri) == (w1.root_kuri, w2.root_kuri)


@pytest.mark.parametrize("shape", ("modify", "delete", "mixed"))
def test_a_window_reads_each_touched_folder_once_not_twice(tmp_path, shape):
    """`replay_delta` reads the touched folders through the view's cache; `apply_delta` hands that same
    cache to `cascade_delta`. Without it the window fetched every touched folder a SECOND time."""
    from content.action_log import ActionLog
    from content.delta_anchor import replay_delta

    members = 61
    changed, removed, _ = delta_for(members, shape)
    inner, _ = _store(tmp_path, "live")
    base = cascade(base_leaves(members), inner)

    log = ActionLog()
    for l in changed:
        log.record_add(l.path, leaf_kuri=l.kuri, ytype=l.ytype, size=l.size,
                       content_kuri=l.kuri, recorded_at="2026-08-18T00:00:00Z")
    for p in removed:
        log.record_delete(p, recorded_at="2026-08-18T00:00:00Z")

    store = CountingStore(inner)
    view = DeltaAnchorView(store, base.root_kuri, channel_id=1, book_uuid="b")
    plan = replay_delta(log, view)
    view.apply_delta(plan["add"], plan["remove"])

    reads = [k for k in store.gets]
    assert len(reads) == len(set(reads)), \
        f"a folder was read twice in one window: {sorted({k for k in reads if reads.count(k) > 1})}"


# ---- the validator cache: same acceptances, same rejections, same messages ---------------------------

def _reference_validate(yobj: dict, *, require_schema=False, strict=False, load=None, stamp=True):
    """The PRE-CHANGE tail of `validate_yobj`, reproduced here as the oracle: build the effective
    schema and hand it to `jsonschema.validate`, which re-runs `check_schema` every call. The cached
    implementation must accept, reject, and WORD its rejections identically."""
    SCH.validate_graph_predicates(yobj)
    ytype = yobj.get("ytype")
    if not ytype:
        raise SCH.YObjValidationError("yObj has no `ytype`")
    name = SCH.ytype_name(ytype)
    load_fn = load or SCH._load
    if not SCH._resolvable(name, load_fn):
        if require_schema:
            raise SCH.YObjValidationError(f"no schema for ytype {ytype!r}; "
                                         f"run ops/mirror-schema.py, define it locally, or check the ytype")
        return
    type_doc = load_fn(name)
    if type_doc.get("kind") == "abstract":
        raise SCH.YObjValidationError(
            f"ytype {ytype!r} is ABSTRACT (kind=abstract) — abstract types exist only to be inherited "
            f"and cannot be instantiated; a yObj must declare a concrete subtype")
    if stamp:
        if "ytype_version" not in yobj and "$version" in type_doc:
            yobj["ytype_version"] = type_doc["$version"]
        if ("ytype_uri" not in yobj and SCH.available(name) and "$version" in type_doc
                and type_doc == SCH._load(name)):
            yobj["ytype_uri"] = (f"https://yettagam.net/ytypes/{name}/{type_doc['$version']}"
                                 f"/{name}.ytype")
    schema = SCH.resolve_schema(name, load=load)
    if strict:
        schema = {**schema, "additionalProperties": False}
    if not stamp and "ytype_version" in schema.get("required", []):
        schema = {**schema, "required": [r for r in schema["required"] if r != "ytype_version"]}
    try:
        jsonschema.validate(instance=yobj, schema=schema)
    except jsonschema.ValidationError as e:
        raise SCH.YObjValidationError(f"{name}: {e.message}") from e


def _outcome(fn, yobj, **kw):
    try:
        fn(json.loads(json.dumps(yobj)), **kw)
        return ("ok", None)
    except Exception as exc:                                    # noqa: BLE001 — the outcome IS the datum
        return (type(exc).__name__, str(exc))


def _folder_yobj(label="/photos", items=1):
    from content.tree import LIST_YTYPE, Entry, build_list_yobj
    return build_list_yobj(label, [Entry(name=f"f{i}", ytype="/ytypes/document/",
                                         yobj=f"{label}/f{i}", kuri=_kuri(str(i)), label=f"{label}/f{i}",
                                         size=i) for i in range(items)])


def _cases():
    good = _folder_yobj()
    # `_folder_yobj` goes through `build_list_yobj`, so it comes back ALREADY STAMPED. A yObj that has
    # never been through the gate is the only input on which the stamping branches actually run, so both
    # a lax and a strict bare case are needed or the stamping test pins nothing.
    bare = {k: v for k, v in good.items() if k not in ("ytype_version", "ytype_uri")}
    yield "folder-bare-lax", bare, {}
    yield "folder-bare-strict", bare, {"strict": True, "require_schema": True}
    yield "folder-bare-no-stamp", bare, {"strict": True, "require_schema": True, "stamp": False}
    yield "folder-ok", good, {"strict": True, "require_schema": True}
    yield "folder-lax", good, {}
    yield "folder-stray-field", {**good, "colour": "green"}, {"strict": True, "require_schema": True}
    yield "folder-stray-lax", {**good, "colour": "green"}, {"require_schema": True}
    yield "folder-no-label", {k: v for k, v in good.items() if k != "label"}, \
        {"strict": True, "require_schema": True}
    yield "folder-no-items", {k: v for k, v in good.items() if k != "items"}, \
        {"strict": True, "require_schema": True}
    yield "folder-items-wrong-type", {**good, "items": "not-a-list"}, \
        {"strict": True, "require_schema": True}
    yield "folder-bad-name", {**good, "name": "not a valid name!"}, \
        {"strict": True, "require_schema": True}
    yield "folder-item-missing-key", {**good, "items": [{"yobj_name": "x"}]}, \
        {"strict": True, "require_schema": True}
    yield "no-ytype", {"name": "x"}, {"strict": True}
    yield "unknown-ytype", {"ytype": "/ytypes/nonesuch/", "name": "x", "graph": []}, {"strict": True}
    yield "unknown-ytype-required", {"ytype": "/ytypes/nonesuch/", "name": "x", "graph": []}, \
        {"strict": True, "require_schema": True}
    yield "abstract-ytype", {"ytype": "/ytypes/base/", "name": "x", "graph": []}, {"strict": True}
    yield "folder-unstamped", {k: v for k, v in good.items() if k != "ytype_version"}, \
        {"strict": True, "require_schema": True, "stamp": False}


@pytest.mark.parametrize("case", [c[0] for c in _cases()])
def test_cached_validator_is_indistinguishable_from_the_uncached_one(case):
    """Same acceptance, same exception TYPE, same MESSAGE — for valid folder yObjs and for every way
    the write path is meant to reject one."""
    name, yobj, kw = next(c for c in _cases() if c[0] == case)
    assert _outcome(SCH.validate_yobj, yobj, **kw) == _outcome(_reference_validate, yobj, **kw)


@pytest.mark.parametrize("case", [c[0] for c in _cases()])
def test_the_cached_validator_stamps_exactly_what_the_uncached_one_stamps(case):
    """`validate_yobj` MUTATES its argument (ytype_version / ytype_uri) and those fields are hashed
    into the folder's kuri, so the stamping is part of the bytes, not a side note."""
    name, yobj, kw = next(c for c in _cases() if c[0] == case)
    a, b = json.loads(json.dumps(yobj)), json.loads(json.dumps(yobj))
    for fn, target in ((SCH.validate_yobj, a), (_reference_validate, b)):
        try:
            fn(target, **kw)
        except Exception:                                       # noqa: BLE001 — stamping happens first
            pass
    assert a == b


def test_the_validator_is_actually_cached():
    """The point of the change: the compiled validator for `/ytypes/list/` is built ONCE, not per yObj.
    Without this, `jsonschema.validate` re-ran the META-schema check on every folder the cascade built."""
    SCH.validate_yobj(_folder_yobj("/a"), strict=True, require_schema=True)
    before = SCH._bundle_validator.cache_info()
    for i in range(50):
        SCH.validate_yobj(_folder_yobj(f"/b{i}"), strict=True, require_schema=True)
    after = SCH._bundle_validator.cache_info()
    assert after.misses == before.misses, "a fresh validator was compiled per yObj — nothing is cached"
    assert after.hits >= before.hits + 50


# --- the cache-clearing helper, which nothing calls yet ------------------------------------------
# `clear_schema_caches()` is dead code whose whole value is being correct on the day someone adds an
# in-process bundle refresh. Untested, it is a statement standing in for the work — the exact defect
# this file exists to prevent. This pins BOTH that clearing `_load` alone leaves a stale write gate,
# and that the helper closes it; it fails the day a fourth bundle-derived memo is added unlisted.

def test_clear_schema_caches_clears_every_bundle_memo_and_nothing_is_left_unlisted():
    """`clear_schema_caches()` is dead code today; its whole value is being correct the day someone adds
    an in-process bundle refresh. Two properties, pinned structurally rather than through a yObj fixture:

    it empties EVERY bundle-derived memo, and `schema.py` holds no memo it does not clear. The second is
    what fails the day a fourth `lru_cache` is added without being listed — which is exactly how a helper
    that LOOKS complete becomes worse than no helper at all.
    """
    import contextlib
    import inspect

    from content import schema as sch

    memos = [n for n, o in vars(sch).items() if hasattr(o, "cache_clear") and hasattr(o, "cache_info")]
    assert sorted(memos) == ["_bundle_validator", "_load", "_resolve_bundle"], (
        f"schema.py's memo set changed to {sorted(memos)} — clear_schema_caches() must clear all of them")

    # every name in the set is actually named in the helper's body
    body = inspect.getsource(sch.clear_schema_caches)
    for name in memos:
        assert f"{name}.cache_clear()" in body, f"clear_schema_caches() does not clear {name}"

    sch.resolve_schema("document")                      # fill _load + _resolve_bundle
    with contextlib.suppress(sch.YObjValidationError):   # fill _bundle_validator; the VERDICT is irrelevant
        sch.validate_yobj({"ytype": "/ytypes/document/"}, require_schema=False)
    assert any(getattr(sch, n).cache_info().currsize for n in memos)

    sch.clear_schema_caches()
    for n in memos:
        assert getattr(sch, n).cache_info().currsize == 0, f"{n} survived clear_schema_caches()"


def test_a_LEGACY_siblings_absent_count_stays_UNKNOWN_through_a_delta(tmp_path):
    """`Child.leaf_count` — the last place absent could read as zero, and the one migration actually runs.

    Every deployed book predates 2.1.0, so its folders carry NO `leaf_count`. The first write to such a
    book is a delta: the touched folder is rebuilt with a real count, and every UNTOUCHED sibling's count
    rides through `navigate.Child.leaf_count` verbatim. If that read defaulted to 0 instead of None, the
    parent would fold a confident, WRONG total — the legacy siblings contributing nothing — and write it as
    known. That is absent-read-as-zero, in the exact spot every existing book passes through.

    Pinned here because the PR's other strip-the-count tests all strip a MOUNT root, which travels
    `Mount.leaf_count` and never touches this rail. Mutating `navigate.py`'s `item.get("leaf_count")` to
    `item.get("leaf_count", 0)` leaves the whole content suite green without this."""
    import json
    from content import navigate
    from content.cascade import Leaf, cascade, cascade_delta
    from content.store import ContentStore, LocalDirBackend
    from content.tree import canonical_json

    store = ContentStore(LocalDirBackend(str(tmp_path / "s")))
    leaves = ([Leaf(path=f"/a/f{i}.bin", kuri=store.put(f"a{i}".encode()), size=2) for i in range(3)]
              + [Leaf(path=f"/b/f{i}.bin", kuri=store.put(f"b{i}".encode()), size=2) for i in range(4)])
    modern = cascade(leaves, store)

    # …now age it: strip `leaf_count` from every folder yObj, bottom-up, exactly as a pre-2.1.0 book is.
    def age(kuri: str) -> str:
        doc = json.loads(bytes(store.get(kuri)).decode("utf-8"))
        doc.pop("leaf_count", None)
        for it in doc.get("items", []):
            if it.get("ytype") == "/ytypes/list/" and it.get("kuri"):
                it["kuri"] = age(it["kuri"])
            it.pop("leaf_count", None)
        return store.put(canonical_json(doc).encode("utf-8"))

    legacy_root = age(modern.root_kuri)
    assert "leaf_count" not in json.loads(bytes(store.get(legacy_root)).decode("utf-8")), "aging failed"

    # the first write to that legacy book — touches /a only, leaving /b untouched and unaccounted
    res = cascade_delta(legacy_root, store,
                        changed=[Leaf(path="/a/new.bin", kuri=store.put(b"n"), size=1)])
    root = navigate.read_folder(store, res.root_kuri)
    kids = {c.label: c for c in navigate.children(store, res.root_kuri)}

    assert kids["/b"].leaf_count is None, (
        f"an untouched LEGACY sibling read as {kids['/b'].leaf_count} — absent became a number")
    assert "leaf_count" not in root, (
        f"the root claims {root.get('leaf_count')} while /b is unaccounted — a confident undercount "
        f"(the true total is 8)")
    # …and the touched side really was accounted, so the test is not passing because nothing happened
    assert kids["/a"].leaf_count == 4, kids["/a"].leaf_count
