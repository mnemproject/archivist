"""`arann copies`: copies of a cloud archive on the person's own disks. The chain is a double, the bucket is a folder, a
disk is a folder with a marker; the tapping engine between them is the real one. No network, no real disk command."""
import dataclasses
import hashlib
import json
import os
import plistlib
import shutil
import sys
import types
from pathlib import Path

import pytest

from arann import chainexport as cx, chainnode as cn, chainupgrade as cu, checklist as cl, checklistformat as cf, checklistrun as cr, diskcopies as dc, upgrade as up
from arann.cli import main
from arann.gcprender import EXPORTS_ITEM, node_exports_only
from checklist_world import DEP, FACTS, World
from content import tapping as t
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend, blake3_kuri
from content.treebook import TreeBook
from physical import shelf as sh, tapper as tp

GEN, TB = FACTS["genesis"], 10 ** 12
UUID = "0928138f-4a31-5303-99af-a29e40047744"
EXAMPLES = Path(__file__).with_name("disk_copies_examples.json")
CONTENT = "arann-demo-1-demo-content"


class _NoChain:
    def add_arikuri(self, *a, **k):
        pass

    def list_arikuris(self, c):
        return []


class Chain:
    """The chain as the engine reads it, with one book in a folder that stands in for the content bucket."""

    def __init__(self, folder):
        self.folder, self.height, self.down, self.reads = folder, 1000, None, 0
        self.key = generate_key()
        self.book = TreeBook(Archiver(ContentStore(LocalDirBackend(folder / UUID)), _NoChain()), channel_id=5, book_uuid=UUID)
        for i in range(4):
            self.add(f"/f/{i}.txt", f"file {i} ".encode() * 40)

    def add(self, path, data):
        self.book.file(path, data, key=self.key, signer="s", file_arikuri=False)

    def genesis_hash(self):
        return GEN

    def finalized_head(self):
        self.reads += 1
        if self.down:
            raise self.down
        return self.height, "0x%064x" % self.height

    def channel_roots_snapshot(self, *, block_hash=None):
        return {5: {"root": self.book.root_kuri, "custodian": "x"}}

    def books_snapshot(self, *, block_hash=None):
        return {UUID: 5}

    def block_hash_of(self, h):
        return "0x%064x" % h


def exported(to=900, start=1):
    data, name = b"blocks", f"blocks/ranges/{start:09d}-{to:09d}"
    return {name + ".bin": data, name + ".json": json.dumps(
        {"format": "mnem-blocks-range/1", "genesis": GEN, "from": start, "to": to, "to_hash": "0x%064x" % to,
         "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}).encode()}


class Node:
    """The chain node behind `gcloud`: it adds a range to the bucket up to the finalized block, as the script does."""

    def __init__(self, w):
        self.w, self.calls, self.cut, self.says, self.up, self.t = w, [], False, None, True, 0.0
        who = "serviceAccount:" + cx.Place.of(DEP, cl.Archive.open(DEP, w.seams).settings).account
        self.policy = {"bindings": [
            {"role": cx.READER, "members": [who]},
            {"role": cx.WRITER, "members": [who], "condition": {"expression": node_exports_only("arann-demo-1-demo-artifacts")}}]}

    def __call__(self, argv, stdin=None):
        self.calls.append(argv)
        if argv[1:4] == ["storage", "buckets", "get-iam-policy"]:
            return 0, json.dumps(self.policy)
        assert argv[1:3] == ["compute", "ssh"] and "--tunnel-through-iap" in argv
        assert stdin == cx.SCRIPT.read_bytes() and hashlib.sha256(stdin).hexdigest() in argv[argv.index("--command") + 1]
        if self.says is not None:
            return 0, self.says
        last = max([int(k[-14:-5]) for k in self.w.ranges if k.endswith(".json")], default=0)
        new = exported(self.w.chain.height, last + 1)
        if self.cut:                                          # the line dropped between the .bin and the .json, which commits it
            self.cut = False
            self.w.ranges.update({k: v for k, v in new.items() if k.endswith(".bin")})
            return 255, "client_loop: send disconnect: Broken pipe"
        self.w.ranges.update(new)
        return 0, f"uploaded range {last + 1:09d}-{self.w.chain.height:09d} (6 bytes) -> x\narann-export 0 active\n"

    def look(self):
        if not self.up and len(self.calls) > 1:
            raise ConnectionRefusedError("Connection refused")
        self.w.chain.height += 2
        h = self.w.chain.height
        return cn.Live(GEN, h + 1, h, "demo", 1)

    def clock(self):
        self.t += 60
        return self.t

    @property
    def stopped(self):
        return sum(c[1:3] == ["compute", "ssh"] for c in self.calls)


class Disks:
    """This computer's external disks, as `diskutil` tells them, and every question that was asked."""

    def __init__(self):
        self.there, self.asked = {}, []

    def __call__(self, argv, stdin=None):
        self.asked.append(list(argv))
        if argv[:2] == ["diskutil", "list"]:
            rows = [{"DeviceIdentifier": d, "Size": n, "Partitions": []} for d, n in self.there.items()]
            if argv[-1] != "physical":
                rows = [r for r in rows if argv[-1].endswith(r["DeviceIdentifier"])]
            return 0, plistlib.dumps({"AllDisksAndPartitions": rows}).decode()
        if argv[:3] == ["diskutil", "apfs", "list"]:
            return 0, plistlib.dumps({"Containers": []}).decode()
        if argv[:2] == ["diskutil", "info"]:
            d = argv[-1].rsplit("/", 1)[-1]
            return 0, plistlib.dumps({"DeviceIdentifier": d, "DeviceNode": f"/dev/{d}", "ParentWholeDisk": d, "WholeDisk": True, "VirtualOrPhysical": "Physical",
                                      "Size": self.there.get(d, 0), "TotalSize": self.there.get(d, 0), "Internal": False,
                                      "MediaName": "Portable", "BusProtocol": "USB"}).decode()
        return 1, ""


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.keep_keys()
    w.found()
    w.sign_in()
    monkeypatch.setenv(sh.SHELF_ENV, str(tmp_path / "shelf"))
    monkeypatch.setitem(sys.modules, "qrcode", types.ModuleType("qrcode"))
    sys.modules["qrcode"].__spec__ = types.SimpleNamespace(name="qrcode")
    w.disks, w.ranges, w.dir = Disks(), {}, tmp_path
    w.chain = Chain(tmp_path / CONTENT)

    def listed():
        """Every object in the bucket, 5 GiB in all."""
        keys = sorted(str(f.relative_to(tmp_path / CONTENT)) for f in (tmp_path / CONTENT).rglob("*") if f.is_file())
        return [(k, 0 if i else 5 * dc.GIB) for i, k in enumerate(keys)]
    w.listed = listed
    tool, real_run, real_volume = dc.shelf_tool(), tp.run_and_stage, tp.te.Volume
    monkeypatch.setattr(tool, "_gcs_sizes", lambda: lambda ns: iter(
        w.listed() if ns == CONTENT + "/" else [("r", dc.GIB)] if w.ranges and "ranges" in ns else []))
    monkeypatch.setattr(tp, "rpc_view", lambda rpc: w.chain)
    monkeypatch.setattr(tp, "storage_folders", lambda ref: None)
    source = tp.source_factory
    monkeypatch.setattr(tp, "source_factory", lambda ref: source(str(tmp_path / CONTENT)))

    class Ranges:
        PREFIX = tp.GcsRanges.PREFIX

        def __init__(self, bucket):
            assert bucket == "arann-demo-1-demo-artifacts"

        def list(self):
            return sorted(w.ranges)

        def read(self, name):
            return w.ranges[name]
    monkeypatch.setattr(tp, "GcsRanges", Ranges)
    monkeypatch.setattr(tp, "mount_roots", lambda platform=None: [str(tmp_path / "mnt")])
    w.free = lambda: TB
    monkeypatch.setattr(tp.te, "Volume", lambda m, **kw: real_volume(m, free_bytes=lambda: w.free(), reserve_bytes=0))
    monkeypatch.setattr(tp, "run_and_stage", lambda plan, **kw: real_run(plan, **{**kw, "flush": lambda m: None}))
    from physical import tap_resources as tr
    monkeypatch.setattr(tr, "lower_priority", lambda: [])         # nice() would slow every later test of this process
    w.node = Node(w)
    w.copies = lambda platform="darwin": dc.Copies(DEP, seams=w.seams, run=w.disks, platform=platform, say=w.said.append,
                                                   gcloud=w.node, look=w.node.look, sleep=lambda s: None, clock=w.node.clock)
    return w


def status(w):
    body = w.copies().status()
    assert cf.problems_of(body) == [], body
    return body


def make_disk(w, vid=None, *, size=5 * TB, fs=None):
    """What a person's own `register --apply` leaves behind: the staged records, and the disk open."""
    row = w.copies().row()
    vid = vid or f"{row.code}-S2-V001"
    ref = t.parse_volume_id(vid)
    series = sh.read_staged(t.series_path(ref.series_id))
    if series is None:
        series = t.build_series(row.code, ref.series_seq, chain_genesis=GEN, site="home", shelf=t.shelf_path(ref.series_id))
        sh.stage_record(t.series_path(ref.series_id), series)
    f = Path(sh.staged_path(t.volume_path(vid)))
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"name": vid, "volume_label": vid, "capacity_bytes": size, "serial_number": "SER1", "model": "Portable"}))
    mount = w.dir / "mnt" / vid
    mount.mkdir(parents=True)
    marker = sh.volume_marker(row, series, vid, registered_at="2026-02-01T10:00:00Z")
    sh.write_skeleton(str(mount), {**marker, **({"filesystem": fs} if fs else {})})
    return vid, mount


def ready(w, **kw):
    assert w.copies().connect() == 0
    return make_disk(w, **kw)


def pause(w):
    f = w.data / "gcp" / "paused.json"
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps({"format": "arann-gcp-pause/1", "deployment": DEP, "state": "paused", "project": "arann-demo-1",
                             "since": "2026-02-02T00:00:00+00:00", "parts": []}))


def activity(w):
    return [x["text"] for x in cl.Records(w.data).activity()]


# ---- connect ------------------------------------------------------------------------------------------------------------

def test_connect_points_the_shelf_at_this_archive_and_twice_is_once(world):
    before = status(world)
    assert before["ready"] is False and before["disks"] == [] and before["cost_usd_estimate"] is None
    assert world.copies().connect() == 0
    row = world.copies().row()
    assert (row.genesis, row.inventory_channel_id, row.deployment) == (GEN, 4, DEP) and row.code not in t.CHAIN_CODES
    acc = tp.load_access(row.code)
    assert acc.rpc.startswith("ws://127.0.0.1:") and acc.store_ref == f"gs://{CONTENT}"
    assert acc.artifacts_bucket == "arann-demo-1-demo-artifacts"
    after = status(world)
    assert after["ready"] and after["your_turn"]["command"] == f"arann copies {DEP} setup"
    assert after["cost_usd_estimate"] == round(5 * dc.EGRESS_USD_PER_GIB, 2) and "US$0.60" in after["note"]
    said = activity(world)
    assert world.copies().connect() == 0
    assert world.copies().row() == row and len(sh.load_chains()) == 1 and activity(world) == said


def test_connect_never_takes_the_letters_of_another_archive(world):
    sh.add_chain(sh.ChainConfig(code="DEM", name="other", genesis="0x" + "2" * 64, inventory_channel="4", deployment="other",
                                inventory_channel_id=4))
    assert world.copies().connect() == 0
    assert world.copies().row().code != "DEM" and sh.load_chains()["DEM"].name == "other"


def test_connect_when_the_chain_does_not_answer_is_still_connected(world):
    world.chain.down = ConnectionRefusedError("Connection refused")
    assert world.copies().connect() == 0
    body = status(world)
    assert body["ready"] and body["cost_usd_estimate"] is None and "not known" in body["note"]


def test_an_archive_that_is_not_founded_has_nothing_to_copy(world):
    (world.data / "founding.json").unlink()
    with pytest.raises(cl.ChecklistError, match="not founded"):
        world.copies().connect()
    assert status(world)["your_turn"] is None


# ---- status ---------------------------------------------------------------------------------------------------------------

def test_status_asks_neither_the_chain_nor_google_and_writes_nothing(world, monkeypatch):
    ready(world)
    record, reads = cl.Records(world.data).read(), world.chain.reads
    monkeypatch.setattr(dc.shelf_tool(), "_gcs_sizes", lambda: pytest.fail("status asked Google"))
    status(world)
    assert world.chain.reads == reads and cl.Records(world.data).read() == record


def test_a_disk_is_connected_then_locked_then_away(world):
    vid, mount = ready(world)
    (d,) = status(world)["disks"]
    assert (d["volume"], d["state"], d["actions"], d["last_copy"], d["complete"]) == (vid, "connected", ["copy"], None, False)
    assert (d["free_gb"], d["used_gb"]) == (900.0, 100.0)
    shutil.move(mount, world.dir / "unplugged")
    world.disks.there = {"disk7": 5 * TB}
    body = status(world)
    assert body["disks"][0]["state"] == "locked" and body["disks"][0]["actions"] == [] and "locked" in body["your_turn"]["why"]
    world.disks.there = {"disk7": 4 * TB}                         # another disk
    assert status(world)["disks"][0]["state"] == "away"


def test_a_disk_of_another_chain_is_never_ours(world):
    vid, mount = ready(world)
    f = mount / sh.MARKER_NAME if hasattr(sh, "MARKER_NAME") else mount / "MNEM-VOLUME.json"
    f.write_text(f.read_text().replace(GEN, "0x" + "3" * 64))
    assert status(world)["disks"][0]["state"] == "away"
    with pytest.raises(cl.ChecklistError, match="not open"):
        world.copies().copy(vid, yes=True)


# ---- copy -----------------------------------------------------------------------------------------------------------------

def test_a_copy_without_a_yes_says_the_price_and_copies_nothing(world):
    vid, _ = ready(world)
    assert world.copies().copy(vid) == 2
    assert "US$0.60" in world.said[-1] and "--yes" in world.said[-1] and status(world)["disks"][0]["last_copy"] is None


def test_the_first_copy_says_its_price_before_a_yes_counts(world):
    world.chain.down = ConnectionRefusedError("Connection refused")
    vid, _ = ready(world)
    world.chain.down = None
    assert world.copies().copy(vid, yes=True) == 2 and "US$0.60" in world.said[-1]
    body = status(world)                                               # the page shows why, and the price
    assert "Nothing was copied yet" in body["problem"]["what"] and body["cost_usd_estimate"] == 0.6
    assert body["disks"][0]["actions"] == ["copy"]
    assert world.copies().copy(vid, yes=True) == 0 and status(world)["problem"] is None


def test_what_was_said_about_an_unknown_size_goes_once_it_is_known(world):
    world.chain.down = ConnectionRefusedError("Connection refused")
    vid, _ = ready(world)
    assert world.copies().copy(vid, yes=True) == cr.FAILED and status(world)["problem"]
    world.chain.down = None
    world.copies().look()
    assert status(world)["problem"] is None and "US$0.60" in status(world)["note"]


def test_a_copy_is_a_full_one_and_falls_behind(world):
    vid, mount = ready(world)
    assert "stops for a moment" in status(world)["before_yes"]
    assert world.copies().copy(vid, yes=True) == 0
    body = status(world)
    (d,) = body["disks"]
    first = tp.series_frontier(vid[:6]).blocks_to
    assert d["complete"] and d["last_copy"] and body["cost_usd_estimate"] is None and body["problem"] is None and first > 1000
    assert "your chain's history as they were" in body["note"] and d["behind_blocks"] < 20
    assert (mount / "store").is_dir() and not (mount / "taps" / ".tap.lock").exists()
    assert any("was copied onto" in x for x in activity(world))
    world.chain.height = first + 600
    world.copies().look()
    assert status(world)["disks"][0]["behind_blocks"] == 600
    assert world.copies().copy(vid, yes=True) == 0
    assert tp.series_frontier(vid[:6]).blocks_to > first + 600 and status(world)["disks"][0]["complete"]


# ---- what `complete` stands on ------------------------------------------------------------------------------------------------

def stored(w, data, folder=UUID):
    """An object no walk reaches without a key: sealed bytes, in a book's folder. Returns its file."""
    kuri = blake3_kuri(data)
    LocalDirBackend(w.dir / CONTENT / folder).write(kuri, data)
    return next(f for f in (w.dir / CONTENT / folder).rglob(kuri.rsplit("/", 1)[1]) if f.is_file())


def held(mount, data):
    return any(f.read_bytes() == data for f in mount.rglob(blake3_kuri(data).rsplit("/", 1)[1]))


def test_what_one_copy_could_not_read_is_asked_for_until_it_is_there(world):
    vid, mount = ready(world)
    whole = [os.urandom(900) for _ in range(3)]
    files = [stored(world, x) for x in whole]
    for f in files:
        f.write_bytes(b"damaged")
    assert world.copies().copy(vid, yes=True) == 0
    assert status(world)["disks"][0]["complete"] is False and "3 files of channel 5" in status(world)["note"]
    assert world.copies().copy(vid, yes=True) == 0                    # nothing moved, and they are still damaged
    assert status(world)["disks"][0]["complete"] is False and "3 files of channel 5" in status(world)["note"]
    for f, x in zip(files, whole):
        f.write_bytes(x)
    assert world.copies().copy(vid, yes=True) == 0
    assert all(held(mount, x) for x in whole) and status(world)["disks"][0]["complete"]


def test_the_chunks_of_a_large_file_are_copied_with_no_key(world):
    """Its record is sealed, so no walk finds the chunks. The bucket lists them, and that is what is compared."""
    vid, mount = ready(world)
    chunks = [os.urandom(5000) for _ in range(4)]
    for x in chunks:
        stored(world, x)
    assert world.copies().copy(vid, yes=True) == 0
    assert all(held(mount, x) for x in chunks) and status(world)["disks"][0]["complete"]
    late = os.urandom(5000)                                            # one that arrived with no new record
    stored(world, late)
    assert world.copies().copy(vid, yes=True) == 0
    assert held(mount, late) and status(world)["disks"][0]["complete"]


def test_after_a_rollover_neither_disk_is_complete_until_both_are(world):
    for i in range(12):
        world.chain.add(f"/big/{i}.txt", os.urandom(3000))
    lost = os.urandom(900)
    f = stored(world, lost)
    f.write_bytes(b"damaged")
    vid, mount = ready(world)
    world.free = lambda: 30000 - sum(x.stat().st_size for x in mount.rglob("*") if x.is_file())
    assert world.copies().copy(vid, yes=True) == cr.YOUR_TURN
    world.free = lambda: TB
    second, m2 = make_disk(world, vid[:-1] + "2")
    assert world.copies().copy(second, yes=True) == 0
    assert [d["complete"] for d in status(world)["disks"]] == [False, False]
    f.write_bytes(lost)
    assert world.copies().copy(second, yes=True) == 0
    assert held(m2, lost) and [d["complete"] for d in status(world)["disks"]] == [True, True]


@pytest.mark.parametrize("what, words", [("no-book", "channel 9 (it has records"), ("shared", "1 file shared between books"),
                                         ("odd", "in a form a copy does not know"), ("no-root", "1 file of channel 7")])
def test_what_no_copy_takes_is_named_and_never_complete(world, monkeypatch, what, words):
    vid, _ = ready(world)
    roots, books = world.chain.channel_roots_snapshot(), world.chain.books_snapshot()
    other = UUID.replace("0928138f", "0928138e")
    if what == "no-book":
        roots[9] = {"root": "blake3://" + "9" * 64, "custodian": "x"}
    elif what == "shared":
        stored(world, b"public bytes only a sealed record names", "public")
    elif what == "odd":
        (world.dir / CONTENT / UUID / "state.json").write_text("{}")
    else:
        stored(world, b"filed, and never anchored", other)
        roots[7], books[other] = {"root": None, "custodian": "x"}, 7
    monkeypatch.setattr(world.chain, "channel_roots_snapshot", lambda **k: roots)
    monkeypatch.setattr(world.chain, "books_snapshot", lambda **k: books)
    assert world.copies().copy(vid, yes=True) == 0
    body = status(world)
    assert body["disks"][0]["last_copy"] and body["disks"][0]["complete"] is False and words in body["note"]
    if what == "shared":                                   # it might be a file that was skipped: a copy asks for it again
        assert "Copy again to try once more" in body["note"]
        assert world.copies().copy(vid, yes=True) == 0        # and when all was asked for and it still is not there, that is it
        body = status(world)
    assert "copying again does not add them" in body["note"] and body["disks"][0]["complete"] is False
    asked, load = [], dc.shelf_tool

    def tool():
        mod = load()
        real = mod.run_tap
        monkeypatch.setattr(mod, "run_tap", lambda *a, **k: asked.append(k["remirror"]) or real(*a, **k))
        return mod
    monkeypatch.setattr(dc, "shelf_tool", tool)
    assert world.copies().copy(vid, yes=True) == 0
    assert asked == [False] and status(world)["disks"][0]["complete"] is False      # no whole mirror for nothing


def test_folders_of_no_book_are_named_beside_a_complete_copy(world):
    vid, _ = ready(world)
    (world.dir / CONTENT / "intake").mkdir()
    (world.dir / CONTENT / "intake" / "x.json").write_text("{}")
    assert world.copies().copy(vid, yes=True) == 0
    assert status(world)["disks"][0]["complete"] and "belong to no book: intake" in status(world)["note"]


def test_a_tap_made_by_hand_was_not_compared(world):
    vid, mount = ready(world)
    assert world.copies().copy(vid, yes=True) == 0
    world.chain.add("/f/more.txt", b"more " * 40)
    dc.shelf_tool().run_tap(str(mount), next_volume=lambda v: None)
    assert status(world)["disks"][0]["complete"] is False and "not compared" in status(world)["note"]
    assert world.copies().copy(vid, yes=True) == 0
    assert status(world)["disks"][0]["complete"]


# ---- the chain's history, saved first ----------------------------------------------------------------------------------------

def test_an_export_cut_off_half_way_copies_the_files_and_the_next_one_finishes(world):
    vid, _ = ready(world)
    world.node.cut = True
    assert world.copies().copy(vid, yes=True) == cr.YOUR_TURN
    body = status(world)
    assert body["disks"][0]["last_copy"] and body["disks"][0]["complete"] is False and body["disks"][0]["behind_blocks"] is None
    assert "history is not" in body["note"] and "only backup" in body["note"]
    assert body["problem"]["command"] == f"arann copies {DEP} copy {vid} --yes"
    assert world.copies().copy(vid, yes=True) == 0
    assert status(world)["disks"][0]["complete"] and status(world)["problem"] is None


def test_a_later_export_that_fails_says_how_far_the_history_goes(world):
    vid, _ = ready(world)
    assert world.copies().copy(vid, yes=True) == 0
    world.chain.add("/f/more.txt", b"more " * 50)
    world.node.says = "cat: write error: No space left on device\narann-export 1 active\n"
    assert world.copies().copy(vid, yes=True) == cr.YOUR_TURN
    body = status(world)
    assert not body["disks"][0]["complete"] and "only up to block" in body["note"] and "no room" in body["note"]


def test_a_node_that_does_not_come_back_is_said_and_nothing_is_copied(world):
    vid, mount = ready(world)
    world.node.up = False
    assert world.copies().copy(vid, yes=True) == cr.FAILED
    body = status(world)
    assert "YOUR CHAIN MAY BE STOPPED" in body["problem"]["what"] and "systemctl restart mnem-node" in body["problem"]["command"]
    assert body["disks"][0]["last_copy"] is None and not list((mount / "taps").glob("*"))
    assert any("MAY BE STOPPED" in x for x in activity(world))


@pytest.mark.parametrize("cleared_by", ["look", "copy"])
def test_a_stopped_chain_is_said_on_the_chain_nodes_own_row(world, monkeypatch, capsys, cleared_by):
    world.type_words(monkeypatch)
    world.install()
    assert world.statuses()["chain-node"] == "running"
    vid, _ = ready(world)
    world.node.up = False
    assert world.copies().copy(vid, yes=True) == cr.FAILED
    row = world.row("chain-node")
    assert row["status"] == "needs_attention" and "YOUR CHAIN MAY BE STOPPED" in row["problem"]["what"]
    assert "systemctl restart mnem-node" in row["problem"]["command"] and cf.problems_of(world.checklist()) == []
    capsys.readouterr()
    main(["checklist", DEP, "--json"])
    said = json.loads(capsys.readouterr().out)
    assert next(s for s in said["services"] if s["id"] == "chain-node")["status"] == "needs_attention"
    world.node.up = True
    if cleared_by == "look":
        cr.look_all(world.runner())
    else:
        assert world.copies().copy(vid, yes=True) == 0
    assert world.statuses()["chain-node"] == "running"


def test_without_the_grant_the_chain_is_not_stopped_and_the_files_are_copied(world):
    vid, _ = ready(world)
    world.node.policy["bindings"].pop()
    assert world.copies().copy(vid, yes=True) == cr.YOUR_TURN
    body = status(world)
    assert world.node.stopped == 0 and body["disks"][0]["last_copy"] and not body["disks"][0]["complete"]
    assert body["problem"]["command"] == f"arann apply {DEP} --only chain-node" and "Run apply once" in body["note"]


def test_a_chain_upgrade_that_has_begun_comes_first(world, monkeypatch):
    vid, _ = ready(world)
    monkeypatch.setattr(cu, "begun", lambda root: {"step": cu.MOVED})
    body = status(world)
    assert body["disks"][0]["actions"] == [] and body["before_yes"] is None and "upgrade" in body["note"]
    with pytest.raises(cl.ChecklistError, match="middle of an upgrade"):
        world.copies().copy(vid, yes=True)
    assert world.node.stopped == 0


@pytest.mark.parametrize("said, words", [
    ("another backup-blocks run holds /run/x.lock; exiting\narann-export 0 active", "Wait a few minutes"),
    ("upload of blocks/ranges/000000001-000001000.bin failed (HTTP 403)\narann-export 1 active", "Run apply once"),
    ("arann-export refused -", "did not arrive whole"), ("export-blocks: odd\narann-export 1 active", "could not save it"),
    ("", "did not say")])
def test_an_export_that_failed_says_why(world, said, words):
    ready(world)
    world.node.says = said
    c = world.copies()
    with pytest.raises(cx.ExportError, match=words):
        cx.save(cx.Place.of(DEP, c.a.settings), look=world.node.look, run=world.node, sleep=lambda s: None, clock=world.node.clock)


def test_what_the_node_is_sent_runs_only_when_it_arrived_whole(tmp_path):
    """The real command, by the real shell, with `sudo` and the folder of root's standing in: run once, checked, removed."""
    import subprocess
    bin_, root = tmp_path / "bin", tmp_path / "root"
    bin_.mkdir(), root.mkdir()
    for name, text in {"sudo": 'shift; exec "$@"', "systemctl": "echo active",
                       "sha256sum": f'exec {sys.executable} -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],\'rb\')'
                                    '.read()).hexdigest())" "$1"'}.items():
        (bin_ / name).write_text(f"#!/bin/bash\n{text}\n")
        (bin_ / name).chmod(0o755)
    script = b'echo "$MNEM_BUCKET $RANGES ${SECRET:-clean}"; echo "uploaded range"\n'
    place = cx.Place(DEP, "vm", "z", "p", "some-bucket", "a@b")
    cmd = cx.remote(place, hashlib.sha256(script).hexdigest()).replace("/root/", f"{root}/")
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "SECRET": "leaked"}
    ok = subprocess.run(["bash", "-c", cmd], input=script, capture_output=True, env=env, timeout=60)
    assert b"some-bucket 1 clean" in ok.stdout and ok.stdout.endswith(b"arann-export 0 active\n"), ok
    bad = subprocess.run(["bash", "-c", cmd], input=script + b"echo more", capture_output=True, env=env, timeout=60)
    assert bad.stdout == b"arann-export refused -\n" and not list(root.iterdir())
    with pytest.raises(cx.ExportError):
        cx.remote(cx.Place(DEP, "vm", "z", "p", "x'; rm", "a@b"), "0" * 64)


def test_an_archive_installed_before_gets_only_the_grant_from_one_more_apply(world, monkeypatch):
    whole = cl.row_plan
    monkeypatch.setattr(cl, "row_plan", lambda plan, row: dataclasses.replace(
        whole(plan, row), items=[i for i in whole(plan, row).items if i.id != EXPORTS_ITEM]))
    world.type_words(monkeypatch)
    monkeypatch.setattr(cl, "row_plan", whole)
    assert world.row("chain-node")["status"] in ("installed", "running", "ready", "working"), world.row("chain-node")
    world.google.calls.clear()
    world.type_words(monkeypatch)
    writes = [c for c in world.google.calls if {"create", "add-iam-policy-binding", "cp", "update"} & set(c)]
    assert len(writes) == 1 and "roles/storage.objectCreator" in writes[0]


def test_the_grant_is_exactly_adding_history():
    bucket, me = "b-artifacts", "serviceAccount:n@p"
    read = {"role": cx.READER, "members": [me]}
    add = {"role": cx.WRITER, "members": [me], "condition": {"expression": node_exports_only(bucket)}}
    assert cx.grant({"bindings": [read, add]}, bucket, "n@p") == (True, [])
    assert cx.grant({"bindings": [read]}, bucket, "n@p") == (False, [])
    for wide in ({**add, "condition": None}, {**add, "role": "roles/storage.objectAdmin"}, {"role": cx.READER, "members": ["allUsers"]},
                 {**add, "condition": {"expression": node_exports_only(bucket) + " || true"}}):
        assert cx.grant({"bindings": [read, add, wide]}, bucket, "n@p")[1], wide


def test_a_running_copy_is_seen_and_nothing_else_may_start(world, monkeypatch):
    vid, _ = ready(world)
    run, seen = tp.run_and_stage, {}

    def during(plan, **kw):
        seen["body"] = status(world)
        with pytest.raises(cr.Busy):
            world.copies().copy(vid, yes=True)
        with pytest.raises(up.Locked), up.upgrade_lock(world.data):   # `arann pause` and `arann upgrade` take this
            pass
        seen["list"] = world.checklist()
        return run(plan, **kw)
    monkeypatch.setattr(tp, "run_and_stage", during)
    assert world.copies().copy(vid, yes=True) == 0
    now = seen["body"]["now"]
    assert now["volume"] == vid and now["of"] >= now["done"] == 0 and seen["body"]["disks"][0]["actions"] == []
    assert cf.problems_of(seen["list"]) == [] and seen["list"]["now"] is None
    assert status(world)["now"] is None


def test_an_update_or_a_pause_that_runs_refuses_a_copy(world):
    vid, _ = ready(world)
    with up.upgrade_lock(world.data), pytest.raises(cr.Busy, match="update or a pause"):
        world.copies().copy(vid, yes=True)


def test_a_copy_that_lost_its_line_says_so_and_carries_on(world, monkeypatch):
    vid, _ = ready(world)
    run = tp.te.run_tap

    def dies(plan, *a, **k):
        raise ConnectionResetError("Connection reset by peer")
    monkeypatch.setattr(tp.te, "run_tap", dies)
    assert world.copies().copy(vid, yes=True) == cr.FAILED
    p = status(world)["problem"]
    assert p["lost"].startswith("Nothing is lost") and p["command"] == f"arann up {DEP}"
    monkeypatch.setattr(tp.te, "run_tap", run)
    assert world.copies().copy(vid, yes=True) == 0
    assert status(world)["problem"] is None and status(world)["disks"][0]["last_copy"]


@pytest.mark.parametrize("fs", ["ext4", "exfat"])
def test_a_copy_that_was_cut_off_is_told_and_resumed(world, fs):
    vid, mount = ready(world, fs=fs)
    dead = 2 ** 22 + 1
    cl.Records(world.data).change(lambda b: b["copies"].update(
        now={"volume": vid, "started_at": "2026-02-02T00:00:00+00:00", "pid": dead}))
    (mount / "taps").mkdir(exist_ok=True)
    (mount / "taps" / ".tap.lock").write_text(f"{vid[:6]}-T0001 {os.uname().nodename} pid {dead}")
    body = status(world)
    assert body["now"] is None and "cut off" in body["problem"]["what"] and body["problem"]["command"].endswith(f"copy {vid} --yes")
    if fs == "exfat":                                                # no journal: the person checks the disk first
        assert world.copies().copy(vid, yes=True) == cr.FAILED
        assert status(world)["problem"]["command"].endswith("--disk-checked")
        assert (mount / "taps" / ".tap.lock").exists()
        assert world.copies().copy(vid, yes=True, checked=True) == 0
    else:
        assert world.copies().copy(vid, yes=True) == 0
    assert status(world)["problem"] is None


def test_a_copy_stopped_halfway_goes_on_from_there(world, monkeypatch):
    vid, _ = ready(world)
    for i in range(12):
        world.chain.add(f"/big/{i}.txt", os.urandom(3000))
    run, reads = tp.te.run_tap, {"n": 0, "stop": True}
    monkeypatch.setattr(tp.te, "MIRROR_WORKERS", 1)
    monkeypatch.setattr(tp.te, "run_tap", lambda *a, **k: run(*a, **{**k, "checkpoint_blobs": 2}))
    make = tp.source_factory

    def counted(ref):
        inner = make(ref)

        def source(book):
            src = inner(book)
            read = src.read

            def one(ns, k):
                reads["n"] += 1
                if reads["stop"] and reads["n"] > 8:
                    raise KeyboardInterrupt
                return read(ns, k)
            src.read = one
            return src
        return source
    monkeypatch.setattr(tp, "source_factory", counted)
    with pytest.raises(KeyboardInterrupt):
        world.copies().copy(vid, yes=True)
    assert "cut off" in status(world)["problem"]["what"] and any("stopped before" in x for x in activity(world))
    reads["stop"] = False
    assert world.copies().copy(vid, yes=True) == 0
    assert [x["tap_id"] for x in tp.staged_taps(vid[:6])] == [f"{vid[:6]}-T0001"]      # the same copy, not a second one
    assert status(world)["problem"] is None


def test_a_full_disk_asks_for_the_next_one(world):
    for i in range(12):
        world.chain.add(f"/big/{i}.txt", os.urandom(3000))
    vid, mount = ready(world)
    world.free = lambda: 30000 - sum(f.stat().st_size for f in mount.rglob("*") if f.is_file())
    assert world.copies().copy(vid, yes=True) == cr.YOUR_TURN
    body = status(world)
    assert body["disks"][0]["actions"] == [] and "full" in body["your_turn"]["why"] and body["problem"] is None
    world.free = lambda: TB
    second, _ = make_disk(world, vid[:-1] + "2")
    assert world.copies().copy(second, yes=True) == 0
    assert [d["last_copy"] is not None for d in status(world)["disks"]] == [True, True]


def test_a_paused_archive_is_resumed_first(world):
    vid, _ = ready(world)
    pause(world)
    body = status(world)
    assert body["before_yes"] is None
    assert body["disks"][0]["actions"] == [] and "Resume it first" in body["note"]
    with pytest.raises(cl.ChecklistError, match=f"arann resume {DEP} --target gcp"):
        world.copies().copy(vid, yes=True)
    assert world.node.stopped == 0


def test_a_locked_disk_that_is_a_file_is_found_and_unlocked_by_its_own_command(world):
    vid, mount = ready(world, size=2048)
    rec = Path(sh.staged_path(t.volume_path(vid)))
    rec.write_text(rec.read_text().replace('"SER1"', f'"SER1:{vid}.hc"'))
    shutil.move(mount, world.dir / "unplugged")
    host = world.dir / "mnt" / "Other" / "shelf"
    host.mkdir(parents=True)
    (host / f"{vid}.hc").write_bytes(b"0" * 2048)
    assert status(world)["disks"][0]["state"] == "locked"
    world.copies().setup()
    assert any(f"open {vid} --container {host}/{vid}.hc" in x for x in world.said)


@pytest.mark.parametrize("said, command", [
    ("DefaultCredentialsError: Your default credentials were not found", cl.SIGN_IN),
    ("OSError: [Errno 28] No space left on device", f"arann copies {DEP} setup"),
    ("ShelfError: wrong endpoint", f"arann up {DEP}"), ("ValueError: odd", f"arann copies {DEP} copy DEM-S2-V001 --yes")])
def test_every_failure_says_what_to_do(said, command):
    p = dc.explain(said, dep=DEP, volume="DEM-S2-V001", there=True)
    assert p["command"] == command and p["lost"].startswith("Nothing is lost") and "Error" not in p["what"].split(":")[0]


# ---- setup ----------------------------------------------------------------------------------------------------------------

def test_setup_prints_the_commands_and_runs_none(world, monkeypatch):
    monkeypatch.setattr(dc.Copies, "missing", lambda self, series, which=None: [])
    world.disks.there = {"disk7": 5 * TB}
    assert world.copies().setup() == 0
    said = "\n".join(world.said)
    code = world.copies().row().code
    dry, real = [x for x in said.splitlines() if "ops/shelf.py register" in x]
    assert f"register {code} --series 2 --device /dev/disk7" in dry and "--apply" not in dry
    assert real.strip() == dry.strip() + " --apply" and "ERASE" in said and "passphrase-show" in said
    assert all(a[0] == "diskutil" and a[1] in ("list", "info", "apfs") for a in world.disks.asked)


def test_setup_never_offers_a_disk_that_is_already_ours(world, monkeypatch):
    monkeypatch.setattr(dc.Copies, "missing", lambda self, series, which=None: [])
    vid, mount = ready(world)
    world.disks.there = {"disk7": 5 * TB}
    world.copies().setup()                                          # open: not offered
    shutil.move(mount, world.dir / "unplugged")
    world.copies().setup()                                          # locked: how to unlock it
    said = "\n".join(world.said)
    assert " register " not in said and f"open {vid} --device /dev/disk7" in said


def test_setup_warns_about_a_disk_as_big_as_one_that_holds_a_copy(world, monkeypatch):
    """A Mac often cannot read a USB disk's serial number, and an encrypted disk looks empty: another archive's too."""
    monkeypatch.setattr(dc.Copies, "missing", lambda self, series, which=None: [])
    other = Path(sh.staged_path(t.volume_path("OTH-S2-V001")))
    other.parent.mkdir(parents=True)
    other.write_text(json.dumps({"name": "OTH-S2-V001", "capacity_bytes": 5 * TB, "serial_number": "SER9"}))
    world.disks.there = {"disk7": 5 * TB}
    world.copies().setup()
    assert "STOP AND LOOK" in world.said[-1] and "OTH-S2-V001 (serial number SER9)" in world.said[-1]


def test_setup_says_exactly_what_to_install(world, monkeypatch):
    monkeypatch.setattr(dc.Copies, "missing", lambda self, series, which=None: ["it"])
    assert world.copies().setup() == cr.YOUR_TURN and "VeraCrypt (www.veracrypt.fr)" in world.said[-1]
    assert world.copies("linux").setup() == cr.YOUR_TURN and "apt install cryptsetup e2fsprogs" in world.said[-1]


# ---- the command line and the examples --------------------------------------------------------------------------------------

def test_the_command_line(world, capsys):
    capsys.readouterr()
    assert main(["copies", DEP, "status", "--json"]) == 0
    assert cf.problems_of(json.loads(capsys.readouterr().out)) == []
    assert main(["copies", DEP, "connect"]) == 0 and main(["copies", DEP]) == 0
    assert "copies on your own disks" in capsys.readouterr().out
    assert main(["copies", DEP, "copy"]) == 2
    assert main(["copies", DEP, "copy", "DEM-S2-V001", "--yes"]) == 1
    assert "no disk called" in capsys.readouterr().err


def test_the_examples_are_answers_the_page_can_trust():
    examples = json.loads(EXAMPLES.read_text())
    assert {"not-connected", "no-disk", "connected", "locked", "away", "copying", "cut-off", "full", "paused"} <= set(examples)
    for name, body in examples.items():
        assert cf.problems_of(body) == [], name
    bad = json.loads(json.dumps(examples["copying"]))
    bad["disks"][0]["actions"] = ["copy"]
    assert cf.problems_of(bad)
    assert cf.problems_of({**examples["connected"], "extra": 1})
