"""IX1a through the kilai LANES: a record staged through the worktree gate — the window lane
(`KilaiWindow.record_many` / `record_add` / `record_media`) and the immediate lane (`KilaiLocal.stage` →
`push_shallow`) — lands with its ENTRY FACTS (type ancestry + edges) in its plaintext parent folder entry,
computed from the resolver the gate validated it with. A raw leaf lands with neither field.

These run the real anchor paths (session store → committer → `anchor_actions_delta` → `cascade_delta`), so
they pin the whole ride: gate → action → persisted window record → replay → folder entry.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from content import navigate  # noqa: E402
from content.app_session import WINDOW_SECONDS  # noqa: E402
from content.leaf import build_media_leaf  # noqa: E402
from content.predicates import edge_target_hash  # noqa: E402
from content.schema import _load  # noqa: E402

from test_kilai_window import CID, KEY, _Clock, _lane, _origin, _shallow  # noqa: E402


def G(*pairs):
    """The expected entry `graph`: targets keyed-hashed under the book key, sorted."""
    return [{"predicate": p, "target": t} for p, t in sorted((p, edge_target_hash(KEY, o)) for p, o in pairs)]

NOTE_TYPE = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "lanenote", "label": "Lane Note",
    "description": "test-local note", "kind": "concrete", "final": False, "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"]},
}
T2 = "2026-09-12T10:05:00Z"


def _load_note(name):
    return NOTE_TYPE if name == "lanenote" else _load(name)


def _note(uuid_tail: str, graph=()) -> bytes:
    return json.dumps({"ytype": "/ytypes/lanenote/", "ytype_label": "Lane Note", "name": "n", "label": "n",
                       "description": "d", "uuid": f"11111111-2222-4333-8444-{uuid_tail:0>12}",
                       "graph": list(graph), "body": "b"}).encode()


def _edge(predicate, target):
    return {"predicate": predicate, "ytype": "/ytypes/lanenote/", "ytype_label": "Lane Note",
            "yobj": target, "yobj_label": "t"}


def _items(origin_s, chain, folder):
    store, root = origin_s.book_store("BK"), chain.custodian_metadata[CID]
    kuri = navigate.resolve(store, root, folder)
    return {it["yobj_label"]: it for it in navigate.read_folder(store, kuri)["items"]}


def test_the_WINDOW_lane_writes_each_validated_record_s_facts_into_its_entry(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    clock = _Clock()
    w = _lane(tmp_path, kl, clock)

    media = kl.put_blob(b"\x89PNG fake picture bytes")
    image = build_media_leaf("BK", media, mime_type="image/png", dimensions={"width": 2, "height": 3},
                             thumbnail=media)
    w.record_many([
        {"path": "/notes/a.yobj", "data": _note("a", [_edge("rel:references", "/notes/b.yobj"),
                                                      _edge("axiom:contradicts", "/notes/c.yobj")])},
        {"path": "/notes/b.yobj", "data": _note("b")},
        {"path": "/pics/p.yobj", "data": json.dumps(image).encode(), "derivative_kuris": [media],
         "derivative_bytes": 23},
        {"path": "/notes/raw.txt", "data": b"just bytes"},
    ], load=_load_note)
    w.record_add("/notes/d.yobj", _note("d", [_edge("temporal:before", "/notes/a.yobj")]), load=_load_note)
    clock.advance(WINDOW_SECONDS)
    done = w.commit_due()
    assert [d["done"] for d in done] == [True]

    notes = _items(origin_s, chain, "/notes")
    assert notes["/notes/a.yobj"]["ytypes"] == ["/ytypes/lanenote/", "/ytypes/base/"]
    assert notes["/notes/a.yobj"]["graph"] == G(("axiom:contradicts", "/notes/c.yobj"),
                                                ("rel:references", "/notes/b.yobj"))
    assert notes["/notes/b.yobj"]["graph"] == []
    assert notes["/notes/d.yobj"]["graph"] == G(("temporal:before", "/notes/a.yobj"))
    assert "ytypes" not in notes["/notes/raw.txt"] and "graph" not in notes["/notes/raw.txt"]
    pic = _items(origin_s, chain, "/pics")["/pics/p.yobj"]
    assert pic["ytypes"] == ["/ytypes/image/", "/ytypes/imedia/", "/ytypes/ibase/", "/ytypes/base/"]
    assert pic["graph"] == []
    # the pre-existing leaf the origin was seeded with (a raw commit) carries neither, and survived
    seeded = _items(origin_s, chain, "/docs")["/docs/a.txt"]
    assert "ytypes" not in seeded and "graph" not in seeded


def test_the_window_record_PERSISTS_the_facts_it_will_replay(tmp_path):
    """A window's actions are durable objects a committer in another process reads back — the facts
    must be IN the stored record, not only on the in-memory action."""
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    w = _lane(tmp_path, kl, _Clock())
    ack = w.record_add("/notes/a.yobj", _note("a", [_edge("rel:references", "/x.yobj")]), load=_load_note)
    row = json.loads(w.store.get(ack["key"]))["action"]
    assert row["ytypes"] == ["/ytypes/lanenote/", "/ytypes/base/"]
    assert row["graph"] == G(("rel:references", "/x.yobj"))
    assert "/x.yobj" not in json.dumps(row["graph"])
    raw = json.loads(w.store.get(w.record_add("/notes/raw.txt", b"bytes")["key"]))["action"]
    assert "ytypes" not in raw and "graph" not in raw


def test_the_IMMEDIATE_lane_stage_then_push_writes_the_facts(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    kl.stage("/notes/a.yobj", _note("a", [_edge("part:isPartOf", "/notes/whole.yobj")]),
             recorded_at=T2, load=_load_note)
    kl.stage("/notes/raw.txt", b"bytes", recorded_at=T2)
    res = kl.push_shallow(signer="op", committed_at=T2)
    assert res is not None
    notes = _items(origin_s, chain, "/notes")
    assert notes["/notes/a.yobj"]["ytypes"] == ["/ytypes/lanenote/", "/ytypes/base/"]
    assert notes["/notes/a.yobj"]["graph"] == G(("part:isPartOf", "/notes/whole.yobj"))
    assert "ytypes" not in notes["/notes/raw.txt"]


def test_an_EDGE_CHANGE_through_the_lane_moves_the_folder_kuri(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    kl.stage("/notes/a.yobj", _note("a", [_edge("rel:references", "/n/1.yobj")]), recorded_at=T2,
             load=_load_note)
    kl.push_shallow(signer="op", committed_at=T2)
    store = origin_s.book_store("BK")
    before = navigate.resolve(store, chain.custodian_metadata[CID], "/notes")
    kl.stage("/notes/a.yobj", _note("a", [_edge("rel:references", "/n/2.yobj")]), recorded_at=T2,
             load=_load_note)
    kl.push_shallow(signer="op", committed_at=T2)
    after = navigate.resolve(store, chain.custodian_metadata[CID], "/notes")
    assert after != before
    assert _items(origin_s, chain, "/notes")["/notes/a.yobj"]["graph"] == G(("rel:references", "/n/2.yobj"))


def _image(kl):
    media = kl.put_blob(b"\x89PNG fake picture bytes")
    rec = build_media_leaf("BK", media, mime_type="image/png", dimensions={"width": 2, "height": 3},
                           thumbnail=media)
    rec["graph"] = [_edge("rel:references", "mnem://family/inventory/x.yobj")]
    return media, json.dumps(rec).encode()


IMAGE_CHAIN = ["/ytypes/image/", "/ytypes/imedia/", "/ytypes/ibase/", "/ytypes/base/"]


def test_record_media_CARRIES_the_facts(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    clock = _Clock()
    w = _lane(tmp_path, kl, clock)
    media, data = _image(kl)
    w.record_media("/pics/m.yobj", data, derivative_kuris=[media], derivative_bytes=23)
    clock.advance(WINDOW_SECONDS)
    assert [d["done"] for d in w.commit_due()] == [True]
    item = _items(origin_s, chain, "/pics")["/pics/m.yobj"]
    assert item["ytypes"] == IMAGE_CHAIN
    assert item["graph"] == G(("rel:references", "mnem://family/inventory/x.yobj"))


def test_stage_record_CARRIES_the_facts(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    media, data = _image(kl)
    kl.stage_record("/pics/s.yobj", data, recorded_at=T2, derivative_kuris=[media], derivative_bytes=23)
    kl.push_shallow(signer="op", committed_at=T2)
    item = _items(origin_s, chain, "/pics")["/pics/s.yobj"]
    assert item["ytypes"] == IMAGE_CHAIN
    assert item["graph"] == G(("rel:references", "mnem://family/inventory/x.yobj"))
    raw = bytes(origin_s.book_store("BK").get(
        navigate.resolve(origin_s.book_store("BK"), chain.custodian_metadata[CID], "/pics"))).decode()
    assert "family/inventory" not in raw


def test_a_caller_OVERRIDDEN_ytype_gets_NO_facts(tmp_path):
    """A caller filing a record under a ytype that is not the record's own: the ancestry would describe a
    different type than the entry names, so the entry states nothing rather than something wrong."""
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    kl.stage("/notes/o.yobj", _note("o", [_edge("rel:references", "/x.yobj")]), recorded_at=T2,
             ytype="/ytypes/media/", load=_load_note)   # not the default: a real override
    kl.stage("/notes/same.yobj", _note("s"), recorded_at=T2, ytype="lanenote", load=_load_note)
    kl.push_shallow(signer="op", committed_at=T2)
    notes = _items(origin_s, chain, "/notes")
    o = notes["/notes/o.yobj"]
    assert o["ytype"] == "/ytypes/media/" and "ytypes" not in o and "graph" not in o
    # an override that NAMES the record's own type (another spelling) is no override: facts, one spelling
    same = notes["/notes/same.yobj"]
    assert same["ytype"] == same["ytypes"][0] == "/ytypes/lanenote/"
