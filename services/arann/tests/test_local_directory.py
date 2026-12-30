"""An archive on the person's own machine: founding makes its people directory, and the services here read where it is. Without it the
console refuses every invite for an address."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from arann import console, found as fnd, launch  # noqa: E402
from arann.keys import SPLIT  # noqa: E402

ROOT = " ".join(["abandon"] * 23 + ["art"])           # a public BIP-39 test vector: never a real key
BOOK = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"


@pytest.fixture
def world(tmp_path, monkeypatch):
    import content.cloud_store as cs
    store = cs.InMemoryObjectStore()
    monkeypatch.setattr(cs, "GcsObjectStoreClient", lambda bucket, **kw: store)
    monkeypatch.setattr(fnd, "require_local_object_store", lambda: None)
    monkeypatch.setattr(fnd, "_ensure_bucket", lambda name: None)
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "kv"))
    data = tmp_path / "data"
    data.mkdir()
    chain = MetariumFake()

    def found():
        return fnd.found(deployment="home", data=data, rpc_ws="ws://x", genesis="0x1", phrase=ROOT,
                         operator_vault=str(tmp_path / "ov"), chain_client=chain, authority=SPLIT, say=lambda s: None)
    return data, chain, found


def _finish(data, chain):
    return fnd.finish_directory(data=data, phrase=ROOT, rpc_ws="ws://x", client=chain)


def test_founding_makes_the_directory_and_tells_the_services_here(world):
    data, chain, found = world
    rec = found()
    d, at = rec["directory"], fnd.directory_file(data)
    assert not fnd.needs_directory(rec) and d["book_uuid"] not in {n["book_uuid"] for n in rec["namespaces"]}
    assert json.loads(at.read_text()) == {"uuid": d["book_uuid"], "channel": d["channel_id"]}
    assert at.stat().st_mode & 0o777 == 0o600 and at.parent.stat().st_mode & 0o777 == 0o700
    assert chain.actants[d["channel_id"]] == {rec["custodian_addr"]}
    assert d["book_uuid"] in json.loads(Path(rec["keyring"]).read_text())["keys"]


def test_the_toolbox_reads_the_same_file(world):
    from arann.toolbox import Admissions
    data, _, found = world
    rec = found()
    a = object.__new__(Admissions)
    a.state_dir = str(data / "toolbox")
    assert a._dir_path() == str(fnd.directory_file(data))
    assert a.directory() == {"uuid": rec["directory"]["book_uuid"], "channel": rec["directory"]["channel_id"]}


def _unfinished(data, rec):
    """As a founding leaves it that stopped right before the directory."""
    fnd.directory_file(data).unlink()
    fnd.Places(data).save({**rec, "directory": None})


def test_a_founding_that_stopped_before_it_makes_it_later(world):
    data, chain, found = world
    _unfinished(data, found())
    did = _finish(data, chain)
    assert fnd.local_directory(data) == {"uuid": did["book_uuid"], "channel": did["channel_id"]}
    assert not fnd.needs_directory(fnd.Places(data).record()) and _finish(data, object()) == did


def _count(chain):
    return len(chain.actants)


def _unmade(chain, cid):
    """The chain as it was before its newest channel."""
    assert cid == chain._cid
    chain._cid -= 1
    for held in (chain.actants, chain.arikuris, chain.configurator, chain.custodian, chain.locked_by, chain.channel_parent,
                 chain.custodian_metadata, chain.latest_commit):
        held.pop(cid, None)
    chain.book_uuid_to_channel.pop(chain.channel_book_uuid.pop(cid, None), None)


def _book(chain, by, parent=None):
    """An empty book only the custodian is on: their own, or (in /directory) the first book of a person who is joining."""
    chain._cid += 1
    cid = chain._cid
    chain.actants[cid], chain.arikuris[cid], chain.locked_by[cid] = {by}, set(), None
    chain.configurator[cid] = chain.custodian[cid] = by
    if parent:
        chain.channel_parent[cid] = parent
    return cid


def test_one_the_toolbox_made_meanwhile_is_the_directory_and_no_second_is_made(world):
    data, chain, found = world
    rec = found()
    text, did = fnd.directory_file(data).read_text(), rec["directory"]
    owed = [k for k in rec["pending_key_backups"] if k["book_uuid"] != did["book_uuid"]]
    fnd.Places(data).save({**rec, "directory": None, "pending_key_backups": owed})
    before = _count(chain)
    assert _finish(data, chain) == did
    now = fnd.Places(data).record()
    assert _count(chain) == before and now["directory"] == did and fnd.directory_file(data).read_text() == text
    assert [k["book_uuid"] for k in now["pending_key_backups"]].count(did["book_uuid"]) == 1


def test_a_file_that_names_a_book_which_is_not_there_is_not_believed(world):
    data, chain, found = world
    _unfinished(data, found())
    fnd.directory_file(data).write_text(json.dumps({"uuid": BOOK, "channel": 77}))
    before = _count(chain)
    with pytest.raises(fnd.FoundError, match="not this archive's. Move that file away"):
        _finish(data, chain)
    assert _count(chain) == before and fnd.needs_directory(fnd.Places(data).record())
    assert fnd.local_directory(data) == {"uuid": BOOK, "channel": 77}


def test_a_file_that_names_nothing_stops_it(world):
    data, chain, found = world
    _unfinished(data, found())
    fnd.directory_file(data).write_text("2026")
    with pytest.raises(fnd.FoundError, match="Move that file away"):
        _finish(data, chain)


def test_one_the_toolbox_began_and_left_does_not_stop_it(world):
    data, chain, found = world
    _unfinished(data, found())
    begun = fnd.directory_file(data).with_name("directory.json.begun")
    begun.write_text("2026")
    assert fnd.local_directory(data) is None and _finish(data, chain)["channel_id"] == fnd.local_directory(data)["channel"]
    assert not begun.exists()


def test_a_stop_after_the_book_is_made_keeps_the_toolbox_from_making_another(world, monkeypatch):
    data, chain, found = world
    keep = fnd._keep_new_keys
    monkeypatch.setattr(fnd, "_keep_new_keys", lambda record: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(fnd.FoundError, match="not finished"):
        found()
    before = _count(chain)
    from arann.toolbox import Admissions
    a = object.__new__(Admissions)
    a.state_dir = str(data / "toolbox")
    with pytest.raises(ValueError, match="began and did not finish"):
        a.setup_directory(None, {})
    monkeypatch.setattr(fnd, "_keep_new_keys", keep)
    did = _finish(data, chain)
    assert _count(chain) == before and did["channel_id"] == max(chain.actants)
    assert not {"directory_since", "directory_channel"} & set(fnd.Places(data).record())


@pytest.mark.parametrize("of_a_joiner", [False, True])
def test_a_book_made_between_two_tries_is_not_taken_for_it(world, of_a_joiner):
    data, chain, found = world
    rec = found()
    _unfinished(data, rec)
    _unmade(chain, rec["directory"]["channel_id"])
    fnd.Places(data).save({**fnd.Places(data).record(), "directory_since": _count(chain)})
    ns = next(n["channel_id"] for n in rec["namespaces"] if n["path"] == "/directory")
    theirs = _book(chain, rec["custodian_addr"], ns if of_a_joiner else None)
    assert _finish(data, chain)["channel_id"] != theirs


def test_starting_the_chain_over_forgets_the_directory(world, tmp_path):
    data, _, found = world
    found()
    text = fnd.directory_file(data).read_text()
    done = fnd.reset_founding(data, tmp_path / "chain", "home")
    assert fnd.local_directory(data) is None and any("directory.json.before-reset" in line for line in done)
    aside, = fnd.directory_file(data).parent.glob("directory.json.before-reset-*")
    assert aside.read_text() == text


def test_it_waits_for_another_writer_of_the_archive(world, monkeypatch):
    from custodian_toolbox import one_writer as ow
    data, chain, found = world
    _unfinished(data, found())
    real = ow.one_writer
    monkeypatch.setattr(ow, "one_writer", lambda path, wait: real(path, wait=0.0))
    before = len(chain.actants)
    with real(str(data / "one-writer.lock")), pytest.raises(fnd.FoundError, match="WriterBusy"):
        _finish(data, chain)
    assert len(chain.actants) == before


def test_an_archive_founded_before_is_left_alone():
    for authority in ("single", "split", None):
        assert not fnd.needs_directory({"deployment": "home", "authority": authority})


@pytest.mark.parametrize("text", [None, "", "[]", "{}", '{"uuid": "x", "channel": 9}', json.dumps({"uuid": BOOK, "channel": "9"}),
                                  json.dumps({"uuid": BOOK, "channel": True}), json.dumps({"uuid": BOOK, "channel": 0}),
                                  json.dumps({"uuid": 7, "channel": 9})])
def test_a_file_that_names_no_book_is_no_directory(tmp_path, text):
    (tmp_path / "toolbox").mkdir()
    if text is not None:
        fnd.directory_file(tmp_path).write_text(text)
    assert fnd.local_directory(tmp_path) is None


@pytest.mark.parametrize("service, there, told", [("console-session", True, True), ("console-session", False, False),
                                                  ("console-hand", True, False)])
def test_the_console_is_told_which_book_it_is_at_each_start(tmp_path, monkeypatch, service, there, told):
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    m = cli.open_manifest("home")
    monkeypatch.setattr(launch, "resolve", lambda m, v, **kw: v)
    if there:
        fnd.directory_file(m.data).parent.mkdir(parents=True, exist_ok=True)
        fnd.directory_file(m.data).write_text(json.dumps({"uuid": BOOK, "channel": 9}))
    _, env, _ = launch.prepared(m, m.service(service), dict(os.environ))
    got = {k: env.get(k) for k in ("SESSION_DIRECTORY_BOOK_UUID", "SESSION_DIRECTORY_CHANNEL", "SESSION_DIRECTORY_MODEL")}
    assert got == ({"SESSION_DIRECTORY_BOOK_UUID": BOOK, "SESSION_DIRECTORY_CHANNEL": "9", "SESSION_DIRECTORY_MODEL": "identity"}
                   if told else dict.fromkeys(got))


@pytest.mark.parametrize("there, running, restarted", [(True, True, [["console-session"]]), (True, False, []), (False, True, [])])
def test_a_console_that_runs_is_started_again_when_the_directory_is_made(tmp_path, monkeypatch, there, running, restarted):
    did = []
    monkeypatch.setattr(console, "installed", lambda data: {"commit": "c"} if there else None)
    monkeypatch.setattr(console, "_ready_to_restart", lambda *a, **kw: None)
    monkeypatch.setattr(console, "_restart", lambda m, b, **kw: did.append(kw["names"]))
    console.told_of_directory(SimpleNamespace(data=tmp_path, deployment="home"), say=lambda s: None,
                              backend=SimpleNamespace(is_running=lambda label: running))
    assert did == restarted
