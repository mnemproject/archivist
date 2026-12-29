"""The chain-records row: a chain's genesis, specs and source in its own two books (chainrecords.py, chainfile.file_genesis),
over the same real books as test_chainfile.py. Public test keys only."""
import contextlib
import hashlib
import json
from types import SimpleNamespace

import pytest

from arann import chainfile as cf, chainrecords as rec, nodebuild as nb
from checklist_world import World
from test_chainfile import C1, C2, GENESIS, NOW, QUIET, build, world  # noqa: F401

CODE_KEY, OTHER_KEY = "0x3a636f6465", "0x26aa394eea5630e07c48ae0c9558cef7"


@pytest.fixture
def made(world, tmp_path):  # noqa: F811
    """The chain's folder as `chain init` leaves it, made from a build."""
    d, record = build(tmp_path / "builds", C1)
    root = tmp_path / "data" / "chain"
    root.mkdir(parents=True)
    top = {CODE_KEY: "0x" + (d / nb.WASM).read_bytes().hex(), OTHER_KEY: "0x01"}
    (root / "spec.raw.json").write_text(json.dumps({"name": "acme", "genesis": {"raw": {"top": top}}}))
    (root / "spec.json").write_text('{"name": "acme"}')
    (root / "keys.public.json").write_text(json.dumps({"sudo": "5Sudo", "validator": "5Val", "authority": "single"}))
    return SimpleNamespace(w=world, root=root, build=(d, record), top=top)


def file(m, **kw):
    w = m.w
    return cf.file_genesis(w.books.open("data"), **{**dict(
        chain_root=m.root, genesis=GENESIS, chain="acme", public={"sudo": "5Sudo", "validator": "5Val"}, build=m.build,
        signer=w.kp, now=NOW, say=QUIET), **kw})


def held(m, folder=cf.GENESIS):
    return cf._held(m.w.books.open("data"), folder)


def test_the_genesis_its_specs_and_its_runtime_are_filed_byte_for_byte_and_named(made):
    got = file(made)
    there = held(made)
    assert got["kind"] == "filed" and set(there) == {*cf.GENESIS_FILES.values(), cf.GENESIS_RUNTIME, cf.GENESIS_MANIFEST,
                                                     cf.GENESIS_NOTE}
    assert there["/chain/chainspec-raw.json"] == (made.root / "spec.raw.json").read_bytes()
    assert there[cf.GENESIS_RUNTIME] == (made.build[0] / nb.WASM).read_bytes()
    note = json.loads(there[cf.GENESIS_NOTE])
    assert note["genesis"] == GENESIS and note["metarium_commit"] == C1 and note["spec_version"] == 109
    assert note["files"] == {p: hashlib.sha256(b).hexdigest() for p, b in there.items() if p != cf.GENESIS_NOTE}
    assert held(made, cf.RUNTIME)["/runtime/manifest.toml"] == there[cf.GENESIS_MANIFEST]
    cf.genesis_filed(made.w.books.open("data"), got["spec_sha256"], GENESIS)
    head = made.w.head("data")
    assert file(made, now="2027-01-01T00:00:00Z")["kind"] == "already" and made.w.head("data") == head


def test_another_genesis_is_never_written_over_the_one_that_is_there(made):
    file(made)
    head = made.w.head("data")
    (made.root / "spec.json").write_text('{"name": "acme", "x": 1}')
    with pytest.raises(cf.ChainFileError, match="never changes"):
        file(made)
    assert made.w.head("data") == head


@pytest.mark.parametrize("what", ["runtime", "spec", "chain"])
def test_what_does_not_belong_to_this_chain_is_not_filed(made, tmp_path, what):
    kw = {}
    if what == "runtime":
        kw["build"] = build(tmp_path / "other", C2, wasm=b"\x52\xbc\x53\x76 another")
    elif what == "spec":
        (made.root / "spec.raw.json").write_text("{}")
    else:
        kw["genesis"] = "0x" + "9" * 64
    with pytest.raises(cf.ChainFileError):
        file(made, **kw)
    assert made.w.head("data") is None


def test_an_upgrades_manifest_is_left_alone(made):
    kl = made.w.books.open("data")
    kl.stage("/runtime/manifest.toml", b"spec_version = 110\n", recorded_at=NOW)
    kl.push_shallow(signer=made.w.kp, committed_at=NOW, message="later")
    file(made)
    assert held(made, cf.RUNTIME)["/runtime/manifest.toml"] == b"spec_version = 110\n"


def rpc_of(top, first=GENESIS):
    def rpc(url, method, params=None, *, timeout=5.0):
        if method == "chain_getBlockHash":
            return first
        assert method == "state_queryStorageAt" and params[1] == first
        return [{"block": first, "changes": [[k, top.get(k)] for k in params[0]]}]
    return rpc


def test_the_spec_is_compared_with_the_chains_first_block(made):
    raw = (made.root / "spec.raw.json").read_bytes()
    rec.is_the_chains(raw, GENESIS, "u", rpc_of(made.top))
    for rpc, why in ((rpc_of({**made.top, OTHER_KEY: "0x02"}), "not the one your chain began with"),
                     (rpc_of({CODE_KEY: made.top[CODE_KEY]}), "not the one your chain began with"),
                     (rpc_of(made.top, "0x" + "8" * 64), "not the one this archive was founded on")):
        with pytest.raises(rec.ChainRecordsError, match=why):
            rec.is_the_chains(raw, GENESIS, "u", rpc)

    def silent(*a, **k):
        raise OSError("http://user:secret@host")
    with pytest.raises(rec.ChainRecordsError, match="did not answer") as e:
        rec.is_the_chains(raw, GENESIS, "u", silent)
    assert "secret" not in str(e.value)


def archive(m, monkeypatch, *, built=True, look=None):
    monkeypatch.setattr(rec.Records, "url", staticmethod(lambda a: "u"))
    monkeypatch.setattr(cf, "genesis_build", lambda data, files: built if callable(built) else lambda: m.build if built else None)
    a = SimpleNamespace(data=m.root.parent, founding={"genesis": GENESIS})
    t = SimpleNamespace(m=SimpleNamespace(deployment="demo"), rpc=rpc_of(m.top),
                        look=look or (lambda: SimpleNamespace(spec_name="acme", genesis=GENESIS)),
                        signers=lambda m_, w_: {"x": ("custodian", m.w.kp)},
                        filing=SimpleNamespace(_books=lambda s: contextlib.nullcontext(m.w.books)))
    def go():
        return rec.Records().install(a, QUIET, tools=t)
    go.source = lambda: rec.Records().file_source(a, QUIET, tools=t)
    return go


def test_the_step_files_the_data_book_only_and_the_source_is_its_own_optional_step(made, monkeypatch):
    go = archive(made, monkeypatch)
    fact = go()
    note = json.loads(held(made)[cf.GENESIS_NOTE])
    assert fact["genesis"] == GENESIS and fact["known"] and note["source"] == {"repo": cf.REPO, "commit": C1}
    assert made.w.head("code") is None
    head = made.w.head("data")
    go()
    assert made.w.head("data") == head and made.w.head("code") is None
    go.source()
    assert cf.source_head(made.w.books.open("code"))["commit"] == C1 and made.w.head("data") == head
    code = made.w.head("code")
    go.source()
    assert made.w.head("code") == code


def test_whether_the_source_is_offered(made):
    a = lambda **said: SimpleNamespace(founding={"genesis": GENESIS}, records=SimpleNamespace(  # noqa: E731
        read=lambda: {"facts": {rec.FACT: said}}))
    r = rec.Records()
    assert r.source(a(genesis=GENESIS, known=True)) == "to_do" and r.source(a(genesis=GENESIS, known=True, source=True)) == "done"
    assert r.source(a(genesis=GENESIS, known=False)) is None and r.source(a()) is None


def test_a_build_that_cannot_be_fetched_now_stops_it_before_anything_is_written(made, monkeypatch):
    from arann.gcpapply import ApplyError

    def signed_out():
        raise ApplyError("Reauthentication failed. cannot prompt during non-interactive execution")
    with pytest.raises(ApplyError):
        archive(made, monkeypatch, built=signed_out)()
    assert made.w.head("data") is None and made.w.head("code") is None
    archive(made, monkeypatch)()
    note = json.loads(held(made)[cf.GENESIS_NOTE])
    assert note["metarium_commit"] == C1 and note["source"] and cf.GENESIS_MANIFEST in note["files"]


def test_a_build_this_computer_never_knew_leaves_the_source_out_and_says_so(made, monkeypatch):
    fact = archive(made, monkeypatch, built=False)()
    note = json.loads(held(made)[cf.GENESIS_NOTE])
    assert fact["known"] is False and note["source"] is None and "not known" in note["source_note"]
    assert made.w.head("code") is None
    a = SimpleNamespace(founding={"genesis": GENESIS}, records=SimpleNamespace(read=lambda: {"facts": {rec.FACT: fact}}))
    assert rec.Records().filed(a) and rec.Records().source(a) is None
    with pytest.raises(rec.ChainRecordsError, match="not known on this computer"):
        archive(made, monkeypatch, built=False).source()


def test_a_build_that_made_another_runtime_writes_nothing_at_all(made, monkeypatch, tmp_path):
    made.build = build(tmp_path / "other", C2, wasm=b"\x52\xbc\x53\x76 another")
    with pytest.raises(cf.ChainFileError, match="not the one its build made"):
        archive(made, monkeypatch)()
    assert made.w.head("data") is None and made.w.head("code") is None


@pytest.mark.parametrize("began", [True, False])
def test_after_an_upgrade_the_source_goes_in_only_when_it_was_first(made, monkeypatch, tmp_path, began):
    d2, r2 = build(tmp_path / "next", C2, spec=110)
    if began:
        cf.file_first(made.w.books.open("code", shallow=False), get=lambda: made.build, signer=made.w.kp, now=NOW, say=QUIET)
    cf.file_source(made.w.books.open("code", shallow=False), d2 / cf.TARBALL, commit=C2, record=r2, signer=made.w.kp,
                   now=NOW, say=QUIET)
    go = archive(made, monkeypatch)
    go()
    if began:
        go.source()
    else:
        with pytest.raises(rec.ChainRecordsError, match="no longer go in"):
            go.source()
    assert cf.source_head(made.w.books.open("code"))["commit"] == C2
    assert json.loads(held(made)[cf.GENESIS_NOTE])["source"]["commit"] == C1


def test_a_chain_that_is_not_connected_names_the_command_that_connects_it(made, monkeypatch):
    from urllib.error import URLError

    from arann import checklist as cl

    def off():
        raise URLError(ConnectionRefusedError(61, "Connection refused"))
    with pytest.raises(Exception) as e:
        archive(made, monkeypatch, look=off)()
    row = cl.BY_ID["chain-records"]
    p = cl.explain(row, "install", e.value, dep="demo")
    assert p["command"] == "arann up demo" and "Google" not in p["what"] + p["next"]
    p = cl.explain(row, "install", rec.ChainRecordsError("your chain did not answer (TimeoutError)"), dep="demo")
    assert "Google" not in p["what"] and p["command"] is None
    def refuses(url, method, params=None, *, timeout=5.0):
        from arann.chain import ChainError
        if method == "chain_getBlockHash":
            return GENESIS
        raise ChainError("RPC call is unsafe to be called externally")
    with pytest.raises(rec.ChainRecordsError, match="would not show its first block.*unsafe") as e:
        rec.is_the_chains((made.root / "spec.raw.json").read_bytes(), GENESIS, "u", refuses, dep="demo")
    assert "arann up" not in str(e.value)
    p = cl.explain(row, "install", "Reauthentication failed. cannot prompt during non-interactive execution", dep="demo")
    assert p["command"] == cl.SIGN_IN


# ---- the row --------------------------------------------------------------------------------------------------------------

def test_an_archive_is_not_complete_before_its_chains_records_are_filed(tmp_path, monkeypatch):
    from arann import checklist as cl, checklistrun as cr
    w = World(tmp_path, monkeypatch)
    w.sign_in()
    w.keep_keys()
    w.all_seams()
    assert w.install() != cr.DONE                                        # the person's own steps, as ever
    w.type_words(monkeypatch)
    w.install()
    w.found()
    w.back_up()
    w.filing.fail = "the data book is being written by something else"
    assert w.install() == cr.FAILED
    st = w.statuses()
    assert st["console"] == "running" and st["chain-records"] == "needs_attention"
    assert cl._cloud_line(w.archive())["state"] != "well"
    w.filing.fail = None
    assert w.install() == cr.DONE and w.filing.did == 1 and w.statuses()["chain-records"] == "running"
    row = w.row("chain-records")
    assert row["monthly_usd"] == 0 and row["reversible"] is False and any("genesis" in x for x in row["makes"])
    assert cl._cloud_line(w.archive())["state"] == "well"
    assert w.install() == cr.DONE and w.filing.did == 1
    w.room.fail = "the download is not the one its makers signed"
    w.archive().records.change(lambda b: b["facts"].pop("reading_room"))
    assert w.install() == cr.FAILED and "makers signed" in w.row("reading-room")["problem"]["what"]


def test_an_archive_whose_chain_has_no_books_is_complete_without_it():
    a = SimpleNamespace(founding={"genesis": "0x1", "committed_at": "x", "authority": "single", "chain_books": {}},
                        records=SimpleNamespace(read=lambda: {"facts": {}}))
    assert rec.Records().filed(a) and "founded without books" in rec.Records().details(a)[0]
    assert "founded without books" in rec.Records().not_kept(a)
    a.founding["chain_books"] = {"code": {}, "data": {}}
    assert not rec.Records().filed(a) and rec.Records().details(a) == []


def test_the_fact_counts_only_for_the_chain_it_was_filed_for():
    a = lambda said, now: SimpleNamespace(founding={"genesis": now}, records=SimpleNamespace(  # noqa: E731
        read=lambda: {"facts": {rec.FACT: {"genesis": said}}}))
    assert rec.Records().filed(a("0x1", "0x1")) and not rec.Records().filed(a("0x1", "0x2"))
    assert not rec.Records().filed(a(None, None))


def test_an_answer_that_is_cut_off_is_asked_for_again(made):
    """Found live: the tunnel dropped half of the genesis state."""
    from http.client import IncompleteRead
    raw, good, cut = (made.root / "spec.raw.json").read_bytes(), rpc_of(made.top), []

    def drops(times):
        def rpc(url, method, params=None, *, timeout=5.0):
            if method == "state_queryStorageAt" and len(cut) < times:
                cut.append(1)
                raise IncompleteRead(b"half", 100)
            return good(url, method, params)
        return rpc
    rec.is_the_chains(raw, GENESIS, "u", drops(2))
    cut.clear()
    with pytest.raises(rec.ChainRecordsError, match="did not answer .IncompleteRead.*arann up demo"):
        rec.is_the_chains(raw, GENESIS, "u", drops(3), dep="demo")
