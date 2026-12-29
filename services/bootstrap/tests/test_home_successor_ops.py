"""PQ4 at the operator's hand: ops/home-key-successor.py (dry run, move), and ops/keyring-escrow.py and
ops/recovery-drill.py on an archive whose escrow has moved. Over the MetariumFake, with keys generated here."""
import importlib.util
import io
import json
import pathlib

import pytest

from test_home_successor import KP, OTHER, PQ, PQ2, WHO, Dep, sub
from bootstrap import home_move as hm
from content.escrow import (EscrowConfig, escrow_leaf_path, home_grant_path, home_grant_yobj,
                            recovery_keypair_from_seed, seed_of)
from content.home_successor import PIN_PREFIX, SUCCESSOR_PATH, pin_name, pinned_home
from content.keyring import KeyRing

ROOT = pathlib.Path(__file__).resolve().parents[3]


def _load(name, path):
    spec = importlib.util.spec_from_file_location("ops_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hks = _load("home_key_successor", ROOT / "ops" / "home-key-successor.py")
ke = _load("keyring_escrow", ROOT / "ops" / "keyring-escrow.py")
drill = _load("recovery_drill", ROOT / "ops" / "recovery-drill.py")
WORDS = KP.mnemonic
BOTH = f"{WORDS}\n{PQ}\n"


class Cli(Dep):
    def __init__(self, tmp, escrow=None):
        super().__init__(tmp, escrow)
        chain, plain = self.chain, self.chain._query
        chain.bound = {}                                       # `PqKeys.Bindings`
        chain.custodians = {KP.ss58_address}                   # `CustodianSetMap`, which the fake does not model

        def query(module, storage, params):
            if storage == "Bindings" and module == "PqKeys":
                return type("V", (), {"value": chain.bound.get(params[0])})()
            if storage == "CustodianSetMap":
                return type("V", (), {"value": params[0] in chain.custodians})()
            return plain(module, storage, params)
        chain._query = query

    def args(self, action=None, keyring=True):
        out = [action] if action else []
        out += ["--rpc", "ws://fake", "--store", str(self.tmp / "store"), "--custodian", KP.ss58_address]
        return out + (["--keyring", self.ring] if keyring else [])

    def check(self, capsys):
        rc = hks.main(self.args("check"), chain_client=self.chain)
        return rc, json.loads(capsys.readouterr().out)

    def move_cli(self, *extra, stdin=BOTH):
        genesis = [] if "--genesis" in extra else ["--genesis", self.s.mnembook.genesis_hash()]
        return hks.main([*self.args("move"), *genesis, *extra], chain_client=self.chain, stdin=io.StringIO(stdin))

    def drill(self, capsys, *extra, words=PQ, keyring=True):
        rc = drill.main([*self.args(keyring=keyring), *extra], chain_client=self.chain, stdin=io.StringIO(words + "\n"))
        return rc, json.loads(capsys.readouterr().out)

    def root(self, cid):
        return self.chain.custodian_metadata.get(cid)

    def state(self):
        c = self.chain
        return (dict(c.custodian_metadata), c._cid, {k: set(v) for k, v in c.actants.items()},
                pathlib.Path(self.ring).read_bytes(), sorted(str(p) for p in (self.tmp / "store").rglob("*")))


@pytest.fixture
def dep(tmp_path):
    return Cli(tmp_path)


@pytest.fixture
def moved(dep, capsys):
    assert dep.move_cli() == 0
    capsys.readouterr()
    dep.home = (dep.chain.book_uuid_to_channel[pinned_home(KeyRing.load(dep.ring))],
                pinned_home(KeyRing.load(dep.ring)))
    return dep


# ---- the dry run -------------------------------------------------------------------------------------------

def test_the_dry_run_says_what_a_move_would_do_and_changes_nothing(dep, capsys):
    before = dep.state()
    rc, r = dep.check(capsys)
    assert rc == 0 and r["ok"] and r["state"] == "not-moved" and not r["blockers"]
    assert [g["scheme"] for g in r["old_home"]["grants"]] == ["v1"]
    assert r["would_write"]["new_channels"] == 1 and r["would_write"]["anchors"] == 4
    assert r["would_write"]["book_keys_filed_in_the_successor"] == r["keyring_books_on_chain"]
    assert r["still_exposed_after_a_move"]["books"] == r["old_home"]["escrowed_books"] > 0
    assert any("must already run" in w for w in r["warnings"])
    assert dep.state() == before


def test_what_the_dry_run_promised_is_what_the_move_writes(dep, capsys):
    _rc, r = dep.check(capsys)
    channels, history = dep.chain._cid, sum(len(v) for v in dep.chain.cas_history.values())
    assert dep.move_cli() == 0
    out = json.loads(capsys.readouterr().out)
    assert dep.chain._cid - channels == r["would_write"]["new_channels"]
    assert sum(len(v) for v in dep.chain.cas_history.values()) - history == r["would_write"]["anchors"]
    assert out["filed"] == out["books_reopened"] == r["would_write"]["book_keys_filed_in_the_successor"]


def test_the_dry_run_prints_no_key(moved, capsys):
    ring = KeyRing.load(moved.ring)
    hks.main(moved.args("check"), chain_client=moved.chain)
    text = capsys.readouterr().out
    assert not [b for b in ring.book_uuids() if ring.key_for(b).hex() in text]


def test_check_after_a_move_is_clean_and_lists_what_stays_exposed(moved, capsys):
    rc, r = moved.check(capsys)
    assert rc == 0 and r["state"] == "moved" and r["escrowed_in_the_old_home_since"] == []
    assert r["successor"]["book_uuid"] == moved.home[1] and r["still_exposed_after_a_move"]["books"] > 0


def _on_old_code(dep, monkeypatch):
    """A service on today's deployed code: it knows no pin and no link."""
    import content.home_successor as hs
    svc = dep.service()
    svc.keyring_paths = []
    with monkeypatch.context() as mp:
        mp.setattr(hs, "pinned_home", lambda *_a: None)
        mp.setattr(type(svc), "_check_escrow_home", lambda *a, **k: False)
        mp.setattr(type(svc), "_ready_escrow_home", lambda *a, **k: None)
        _cid, bk, _key = svc.provision_book(KP.ss58_address, signer=KP)
    assert not svc.escrow_pending
    return bk


def test_check_names_a_book_that_old_code_escrowed_under_the_old_home_key(moved, capsys, monkeypatch):
    bk = _on_old_code(moved, monkeypatch)
    rc, r = moved.check(capsys)
    assert rc == 1 and [b["book_uuid"] for b in r["escrowed_in_the_old_home_since"]] == [bk]
    assert any("before PQ4" in p for p in r["problems"])
    assert any("not in the successor yet: " + bk in p for p in r["problems"])      # old code filed it nowhere else
    assert moved.move_cli() == 0                                                   # which this repairs
    capsys.readouterr()
    assert moved.check(capsys)[0] == 1                                             # the exposure stays, until accepted
    assert hks.main([*moved.args("check"), "--known", bk], chain_client=moved.chain) == 0
    capsys.readouterr()
    assert moved.home[1] not in moved.entries(moved.old)       # and the new home key itself never went there


def test_one_service_on_old_code_exposes_every_key_minted_since_the_switch(moved, capsys, monkeypatch):
    """Old code converges its WHOLE keyring into the old home, not only its own new book: why the deploy comes first."""
    _c, mine, _k = moved.service().provision_book(KP.ss58_address, signer=KP)
    assert mine not in moved.entries(moved.old)
    its = _on_old_code(moved, monkeypatch)
    assert {mine, its} <= moved.entries(moved.old) and moved.home[1] not in moved.entries(moved.old)
    _rc, r = moved.check(capsys)
    assert {b["book_uuid"] for b in r["escrowed_in_the_old_home_since"]} == {mine, its}


def test_a_book_made_between_preparing_and_switching_is_not_called_a_straggler(dep, capsys):
    assert dep.move_cli("--no-switch") == 0
    dep.service().provision_book(KP.ss58_address, signer=KP)
    assert dep.move_cli() == 0
    capsys.readouterr()
    rc, r = dep.check(capsys)
    assert rc == 0 and r["escrowed_in_the_old_home_since"] == []


def test_check_says_when_it_cannot_tell(moved, capsys, monkeypatch):
    monkeypatch.setattr(hm, "old_home_at_the_switch", lambda *a: None)
    rc, r = moved.check(capsys)
    assert rc == 1 and any("NOT known" in p for p in r["problems"]) and "escrowed_in_the_old_home_since" not in r


def test_the_new_home_key_under_a_bare_name_is_a_blocker(moved, capsys):
    ring = KeyRing.load(moved.ring)
    ring.set(moved.home[1], ring.key_for(pin_name(moved.home[1])))
    ring.save(moved.ring)
    rc, r = moved.check(capsys)
    assert rc == 1 and any("treat it as exposed" in b for b in r["blockers"])


@pytest.mark.parametrize("what", ["custodian set", "home key", "stale entry", "foreign pin"])
def test_a_blocked_archive_is_refused_before_anything_is_written(dep, capsys, what):
    if what == "custodian set":
        dep.chain.custodians = set()
    elif what in ("home key", "stale entry"):
        ring = KeyRing.load(dep.ring)
        if what == "home key":
            ring._keys.pop(dep.old[1])
        else:
            ring._keys[dep.before] = bytes(32 * [9])
        pathlib.Path(dep.ring).unlink()
        ring.save(dep.ring)
    else:
        ring = KeyRing.load(dep.ring)
        ring.set(pin_name(dep.before), bytes(32))
        ring.save(dep.ring)
    before = dep.state()
    rc, r = dep.check(capsys)
    assert rc == 1 and r["blockers"]
    with pytest.raises(SystemExit, match="Nothing was written"):
        dep.move_cli()
    assert dep.state() == before


def test_a_v2_grant_beside_the_v1_one_is_not_called_post_quantum(dep, capsys):
    svc = dep.service()
    key = svc.key_for(dep.old[1])
    leaf = EscrowConfig.from_pq_seed(KP, PQ).home_grant_yobj(dep.old[1], key)
    v1 = home_grant_yobj(dep.old[1], key, recovery_keypair_from_seed(seed_of(KP))[1])
    leaf["grants"].update(v1["grants"])
    book = svc.open_book(dep.old[1], dep.old[0])
    book.load(dep.root(dep.old[0]))
    book.file_record(leaf, home_grant_path(dep.old[1]), signer=KP, ytype=leaf["ytype"], public=True)
    book.anchor(signer=KP, committed_at="t")
    _rc, r = dep.check(capsys)
    assert r["state"] == "not-moved" and any("closes nothing" in w for w in r["warnings"])


@pytest.mark.parametrize("v1_first", [True, False])
def test_one_v1_copy_of_a_grant_outweighs_a_v2_one(v1_first):
    bk, key = "0" * 8 + "-0000-5000-8000-" + "0" * 12, bytes(32)
    v2 = EscrowConfig.from_pq_seed(KP, PQ).home_grant_yobj(bk, key)
    (who,) = v2["grants"]
    v1 = home_grant_yobj(bk, key, bytes.fromhex(who))
    leaves = {"/keyring/self/a.yobj": v1 if v1_first else v2, "/keyring/self/b.yobj": v2 if v1_first else v1}
    book = type("B", (), {"walk": lambda s: [(p, "") for p in leaves],
                          "read_public": lambda s, p: json.dumps(leaves[p])})()
    assert hks._home_grants(book, bk) == {who: "v1"}


def test_an_archive_born_post_quantum_has_nothing_to_move(capsys, tmp_path_factory):
    born = Cli(tmp_path_factory.mktemp("born"), EscrowConfig.from_pq_seed(KP, PQ))
    rc, r = born.check(capsys)
    assert rc == 0 and r["state"] == "born-post-quantum"
    with pytest.raises(SystemExit, match="nothing to move"):
        born.move_cli()


@pytest.mark.parametrize("readable", [True, False])
def test_a_v1_grant_replaced_by_a_v2_one_is_not_called_post_quantum(dep, capsys, monkeypatch, readable):
    leaf = EscrowConfig.from_pq_seed(KP, PQ).home_grant_yobj(dep.old[1], dep.s.key_for(dep.old[1]))
    book = dep.s.open_book(dep.old[1], dep.old[0])
    book.load(dep.root(dep.old[0]))
    book.file_record(leaf, home_grant_path(dep.old[1]), signer=KP, ytype=leaf["ytype"], public=True)
    book.anchor(signer=KP, committed_at="t")
    if not readable:
        monkeypatch.setattr("content.commit.path_history", lambda *a, **k: (_ for _ in ()).throw(OSError("gone")))
    rc, r = dep.check(capsys)
    assert r["state"] == "not-moved" and rc == (0 if readable else 1)
    assert any(("earlier version was v1" if readable else "NOT known") in w for w in r["warnings"])


def test_an_old_backup_is_named_and_never_used_for_a_repair(moved, capsys):
    from content.escrow import ESCROWED_KEY_YTYPE, escrow_key_yobj
    svc, new, ring = moved.service(), bytes(32 * [7]), KeyRing.load(moved.ring)
    _c, later, key = svc.provision_book(KP.ss58_address, signer=KP)
    svc.keyring._keys[moved.before] = new
    y = escrow_key_yobj(moved.before, new, home_book_uuid=moved.home[1], home_key=svc.escrow_home_key(moved.home[1]))
    svc.apply_escrow(moved.home, moved.root(moved.home[0]),
                     {escrow_leaf_path(moved.before): (y, ESCROWED_KEY_YTYPE, moved.before)})
    root = moved.root(moved.home[0])
    pathlib.Path(moved.ring).unlink()
    ring.save(moved.ring)                                      # the copy from before both
    rc, r = moved.check(capsys)
    assert rc == 1 and any("other keys than this keyring" in p and moved.before in p for p in r["problems"])
    assert any("lacks 1 book key(s) the successor holds" in p for p in r["problems"])
    with pytest.raises(SystemExit, match="may be an old copy"):
        moved.move_cli()
    assert moved.root(moved.home[0]) == root
    capsys.readouterr()
    ring._keys.pop(moved.before)
    pathlib.Path(moved.ring).unlink()
    ring.save(moved.ring)
    assert moved.move_cli() == 0                               # nothing wrong in it now, only missing
    capsys.readouterr()
    got = KeyRing.load(moved.ring)
    assert got.key_for(moved.before) == new and got.key_for(later) == key and moved.check(capsys)[0] == 0


def test_a_false_marker_does_not_stop_a_recovery_and_moving_answers_it(dep, capsys):
    from content.home_successor import moved_marker_kuri
    dep.s.mnembook.add_arikuri(moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1]), dep.old[0], signer=KP)
    rc, r = dep.drill(capsys, words=WORDS)
    assert rc == 0 and r["warning"].startswith("FALSE MARKER") and r["home"]["book_uuid"] == dep.old[1]
    rc, r = dep.check(capsys)
    assert rc == 1 and not r["blockers"] and r["problems"][0].startswith("FALSE MARKER")
    assert dep.move_cli() == 0
    capsys.readouterr()
    assert dep.check(capsys)[0] == 0 and dep.drill(capsys, "--pq-words")[0] == 0


def test_a_false_marker_on_an_archive_born_post_quantum(capsys, tmp_path):
    from content.home_successor import moved_marker_kuri
    born = Cli(tmp_path, EscrowConfig.from_pq_seed(KP, PQ))
    born.s.mnembook.add_arikuri(moved_marker_kuri(born.s.mnembook.genesis_hash(), born.old[1]), born.old[0], signer=KP)
    rc, r = born.check(capsys)
    assert rc == 1 and r["problems"][0].startswith("FALSE MARKER")
    rc, r = born.drill(capsys, "--pq-words")
    assert rc == 0 and r["warning"].startswith("FALSE MARKER") and r["home"]["book_uuid"] == born.old[1]
    assert born.move_cli() == 0
    capsys.readouterr()
    assert born.check(capsys)[0] == 0 and born.drill(capsys, "--pq-words")[0] == 0


def test_the_wrong_pq_words_after_a_move_are_not_called_a_false_marker(moved, capsys):
    rc, r = moved.drill(capsys, "--pq-words", words=PQ2)
    assert rc == 1 and "not the PQ words it was signed with" in r["error"] and not r["warning"]


def test_a_false_marker_does_not_let_the_pq_words_pass_on_a_v1_home(dep, capsys):
    from content.home_successor import moved_marker_kuri
    dep.s.mnembook.add_arikuri(moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1]), dep.old[0], signer=KP)
    rc, r = dep.drill(capsys, "--pq-words")
    assert rc == 1 and r["warning"].startswith("FALSE MARKER")


def test_a_deleted_marker_blocks_in_the_dry_run(dep, capsys, monkeypatch):
    monkeypatch.setattr(hm, "marker_refusal", lambda *a: "the marker was deleted")
    before = dep.state()
    rc, r = dep.check(capsys)
    assert rc == 1 and r["blockers"] == ["the marker was deleted"]
    with pytest.raises(SystemExit, match="Nothing was written"):
        dep.move_cli()
    assert dep.state() == before


def test_the_dry_run_calls_junk_under_the_successors_name_junk(dep, capsys):
    from content.escrow import ESCROWED_KEY_TYPE_DOC, escrow_key_yobj
    assert dep.move_cli("--no-switch") == 0
    capsys.readouterr()
    home = dep.check(capsys)[1]["successor"]["book_uuid"]
    junk = escrow_key_yobj(home, bytes(32), home_book_uuid=dep.old[1], home_key=bytes(32))
    book = dep.s.open_book(dep.old[1], dep.old[0])
    book.load(dep.root(dep.old[0]))
    book.define_type(ESCROWED_KEY_TYPE_DOC, signer=KP)
    book.file_record(junk, escrow_leaf_path(home), signer=KP, ytype=junk["ytype"], public=True)
    book.anchor(signer=KP, committed_at="t")
    rc, r = dep.check(capsys)
    assert rc == 1 and any("filed junk there" in b for b in r["blockers"])
    assert not any("treat it as exposed" in b for b in r["blockers"])


def test_the_request_book_report_still_judges_by_the_old_home(moved):
    """`ops/request-book-wraps.py` asks `home_of` how a book's escrow is wrapped. A book escrowed before the move is
    still exposed through the old home, so the answer must not become the successor's v2."""
    assert ke.home_of(moved.service(), KP.ss58_address) == moved.old
    assert ke.current_home(moved.service(), KP.ss58_address) == moved.home


def test_an_unreadable_book_is_a_report_not_a_traceback(dep, capsys, monkeypatch):
    monkeypatch.setattr(hm, "prepared_successors", lambda *a, **k: (_ for _ in ()).throw(OSError("no such blob")))
    rc, r = dep.check(capsys)
    assert rc == 1 and r["state"] == "unreadable" and "no such blob" in r["blockers"][0]


def test_an_unreadable_switch_root_is_a_report_too(moved, capsys, monkeypatch):
    monkeypatch.setattr(hm, "old_home_at_the_switch", lambda *a: (_ for _ in ()).throw(OSError("no such blob")))
    rc, r = moved.check(capsys)
    assert rc == 1 and r["state"] == "unreadable" and "no such blob" in r["blockers"][0]


# ---- what the review found -----------------------------------------------------------------------------------

def test_a_lost_pin_is_restored_even_after_old_code_misfiled_a_key(moved, capsys, monkeypatch):
    bk = _on_old_code(moved, monkeypatch)
    ring = KeyRing.load(moved.ring)
    ring._keys = {b: k for b, k in ring._keys.items() if not b.startswith(PIN_PREFIX)}
    pathlib.Path(moved.ring).unlink()
    ring.save(moved.ring)
    assert moved.check(capsys)[1]["state"] == "linked"
    assert moved.move_cli() == 0
    capsys.readouterr()
    rc, r = moved.check(capsys)
    assert rc == 1 and r["state"] == "moved" and len(r["problems"]) == 1     # only the exposure, which is for good
    assert bk in moved.entries(moved.home) and moved.drill(capsys, "--pq-words")[0] == 0


def test_a_keyring_that_cannot_be_saved_stops_the_move_before_any_chain_write(dep, capsys):
    bad = str(dep.tmp / "keyring.json")
    pathlib.Path(bad).write_bytes(pathlib.Path(dep.ring).read_bytes())
    dep.ring = bad
    before = (dict(dep.chain.custodian_metadata), dep.chain._cid)
    with pytest.raises(SystemExit, match="cannot be saved"):
        dep.move_cli()
    assert (dict(dep.chain.custodian_metadata), dep.chain._cid) == before


def test_an_old_copy_of_the_keyring_loses_no_book(dep, capsys):
    _c, late, key = dep.service().provision_book(KP.ss58_address, signer=KP)
    ring = KeyRing.load(dep.ring)
    ring._keys.pop(late)
    pathlib.Path(dep.ring).unlink()
    ring.save(dep.ring)
    _rc, r = dep.check(capsys)
    assert any("may be an old copy" in w for w in r["warnings"])
    assert dep.move_cli() == 0
    capsys.readouterr()
    assert KeyRing.load(dep.ring).key_for(late) == key
    assert dep.check(capsys)[0] == 0 and dep.drill(capsys, "--pq-words")[0] == 0


def test_a_channel_no_key_exists_for_is_named(dep, capsys):
    s = dep.service(escrow=False)
    s.keyring_paths = []
    cid, _bk, _k = s.provision_book(KP.ss58_address, signer=KP)
    _rc, r = dep.check(capsys)
    assert any("no words recover them" in w and w.endswith(f": {cid}") for w in r["warnings"])


def test_a_dropped_link_is_reported_and_move_puts_it_back(moved, capsys, monkeypatch):
    moved.drop_link()
    bk = _on_old_code(moved, monkeypatch)
    rc, r = moved.check(capsys)
    assert rc == 1 and r["state"] == "moved" and any("signed link is missing" in p for p in r["problems"])
    assert [b["book_uuid"] for b in r["escrowed_in_the_old_home_since"]] == [bk]
    assert moved.drill(capsys, "--pq-words")[1]["home"]["book_uuid"] == moved.home[1]     # recovery finds it anyway
    assert moved.move_cli() == 0
    capsys.readouterr()
    assert hm.filed_link(moved.s, KP.ss58_address)


def test_re_keying_an_old_book_after_the_move_is_not_a_problem(moved, capsys):
    svc = moved.service()
    ring = KeyRing.load(moved.ring)
    ring._keys[moved.before] = bytes(32 * [7])
    base, want = svc.plan_escrow(moved.home)
    from content.escrow import ESCROWED_KEY_YTYPE, escrow_key_yobj
    y = escrow_key_yobj(moved.before, bytes(32 * [7]), home_book_uuid=moved.home[1],
                        home_key=svc.escrow_home_key(moved.home[1]))
    svc.keyring._keys[moved.before] = bytes(32 * [7])
    svc.apply_escrow(moved.home, base, {escrow_leaf_path(moved.before): (y, ESCROWED_KEY_YTYPE, moved.before)})
    pathlib.Path(moved.ring).unlink()
    ring.save(moved.ring)
    rc, r = moved.check(capsys)
    assert rc == 0 and any("no longer match" in w for w in r["warnings"])


def test_an_interrupted_create_leaves_a_channel_the_dry_run_names(dep, capsys):
    cid, _bk = dep.s.create_book(KP.ss58_address, signer=KP)
    _rc, r = dep.check(capsys)
    assert any("--successor-channel" in w and str(cid) in w for w in r["warnings"])
    assert dep.move_cli("--successor-channel", str(cid)) == 0
    assert json.loads(capsys.readouterr().out)["successor"]["channel"] == cid


def test_a_prepared_move_promises_the_anchors_it_makes(dep, capsys):
    assert dep.move_cli("--no-switch") == 0
    capsys.readouterr()
    want = dep.check(capsys)[1]["would_write"]["anchors"]
    history = sum(len(v) for v in dep.chain.cas_history.values())
    assert dep.move_cli() == 0
    assert sum(len(v) for v in dep.chain.cas_history.values()) - history == want == 2


# ---- the move ----------------------------------------------------------------------------------------------

def test_a_move_interrupted_before_the_keyring_was_saved_is_finished_by_running_it_again(dep, capsys):
    ring = pathlib.Path(dep.ring).read_bytes()
    assert dep.move_cli() == 0
    pathlib.Path(dep.ring).write_bytes(ring)                   # the save never happened
    capsys.readouterr()
    rc, r = dep.check(capsys)
    assert rc == 1 and r["state"] == "linked" and any("does not hold the new home key" in w for w in r["problems"])
    assert dep.move_cli() == 0
    capsys.readouterr()
    assert dep.check(capsys)[0] == 0


def test_no_switch_leaves_the_archive_as_it_was_for_every_reader(dep, capsys):
    root, ring = dep.root(dep.old[0]), pathlib.Path(dep.ring).read_bytes()
    assert dep.move_cli("--no-switch") == 0
    capsys.readouterr()
    assert dep.root(dep.old[0]) == root and pathlib.Path(dep.ring).read_bytes() == ring
    rc, r = dep.check(capsys)
    assert rc == 0 and r["state"] == "prepared" and r["would_write"]["new_channels"] == 0


@pytest.mark.parametrize("stdin,extra,why", [
    (f"{WORDS}\n", (), "24 PQ words"), (f"{WORDS}\n{'zoo ' * 24}\n", (), "not a PQ seed"),
    (f"{OTHER.mnemonic}\n{PQ}\n", (), "not the custodian"), (BOTH, ("--genesis", "0x" + "00" * 32), "another chain")])
def test_wrong_words_or_the_wrong_chain_write_nothing_and_are_not_echoed(dep, capsys, stdin, extra, why):
    before = dep.state()
    with pytest.raises(SystemExit, match=why) as e:
        dep.move_cli(*extra, stdin=stdin)
    assert dep.state() == before
    said = str(e.value) + "".join(capsys.readouterr())
    assert not any(line and line in said for line in stdin.splitlines())


def _bind(dep, words, as_bytes=False):
    from mnem_core.pqbind import PqSigner
    h = PqSigner.from_words(words).pk_hash                       # the bind tool's own derivation
    dep.chain.bound[KP.ss58_address] = {"scheme": "MlDsa87", "pk_hash": h if as_bytes else "0x" + h.hex(),
                                        "bound_at": 5}
    return h.hex()


@pytest.mark.parametrize("as_bytes", [False, True])
def test_the_pq_words_must_be_the_key_bound_on_chain(dep, capsys, as_bytes):
    r = dep.check(capsys)[1]                                              # nothing bound: any PQ words, and it says so
    assert r["custodian_pq_key_on_chain"] is None and any("no PQ key is bound" in w for w in r["warnings"])
    _bind(dep, PQ2, as_bytes)
    before = dep.state()
    with pytest.raises(SystemExit, match="not the key bound to this custodian") as e:
        dep.move_cli()
    assert dep.state() == before and not any(w in str(e.value) for w in (PQ, PQ2, WORDS))
    h = _bind(dep, PQ, as_bytes)
    r = dep.check(capsys)[1]
    assert r["custodian_pq_key_on_chain"] == h and not any("no PQ key is bound" in w for w in r["warnings"])
    assert dep.move_cli() == 0


@pytest.mark.parametrize("marked", [False, True])              # a writer can mark the channel as moved, falsely
def test_a_move_prepared_with_words_that_are_not_the_bound_key_is_never_switched(dep, capsys, marked):
    assert dep.move_cli("--no-switch") == 0
    _bind(dep, PQ2)
    if marked:
        from content.home_successor import moved_marker_kuri
        dep.chain.arikuris[dep.old[0]].add(moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1]))
    capsys.readouterr()
    before = dep.state()
    r = dep.check(capsys)[1]
    assert r["state"] == ("linked" if marked else "prepared")
    assert any("prepared with other PQ words" in b for b in r["blockers"])
    for words in (PQ, PQ2):
        with pytest.raises(SystemExit, match="prepared with other PQ words"):
            dep.move_cli(stdin=f"{WORDS}\n{words}\n")
    assert dep.state() == before


def test_a_writer_cannot_make_a_good_prepared_move_look_like_other_words(dep, capsys):
    """The custodian's signature does not cover the ML-DSA key, so any writer can re-sign the principal's copy."""
    from content import pqkeys
    from content.home_successor import (BOOK_SUCCESSOR_TYPE_DOC, CONTEXT, PREDECESSOR_PATH, moved_marker_kuri,
                                        signed_bytes)
    _bind(dep, PQ)
    assert dep.move_cli("--no-switch") == 0
    (rec,) = hm.prepared_successors(dep.s, KP.ss58_address)
    private = pqkeys.derive_signing_seed(b"\x07" * 32)
    forged = dict(rec, ml_dsa_87_public=pqkeys.public_from_private(private).hex(),
                  ml_dsa_87_signature=pqkeys.sign(private, signed_bytes(rec), context=CONTEXT).hex())
    book = dep.s.open_book(dep.old[1], dep.old[0])
    book.load(dep.root(dep.old[0]))
    book.define_type(BOOK_SUCCESSOR_TYPE_DOC, signer=KP)
    book.file_record(forged, SUCCESSOR_PATH, signer=KP, ytype=forged["ytype"], public=True)
    book.anchor(signer=KP, committed_at="t")
    dep.chain.arikuris[dep.old[0]].add(moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1]))
    assert hm.filed_link(dep.s, KP.ss58_address)["ml_dsa_87_public"] == forged["ml_dsa_87_public"]   # it is believed
    capsys.readouterr()
    assert dep.check(capsys)[1]["blockers"] == []
    assert dep.move_cli() == 0


def test_a_finished_move_is_repaired_with_its_own_words_after_the_custodian_rotated(moved, capsys):
    _bind(moved, PQ2)
    assert moved.check(capsys)[0] == 0
    assert moved.move_cli() == 0


def test_a_prepared_move_with_the_bound_key_still_takes_only_its_words(dep):
    assert dep.move_cli("--no-switch") == 0
    _bind(dep, PQ)
    with pytest.raises(SystemExit, match="not the key bound"):
        dep.move_cli(stdin=f"{WORDS}\n{PQ2}\n")
    assert dep.move_cli() == 0


def test_a_chain_before_109_has_no_bindings_and_an_unreadable_one_stops_the_move(dep, capsys):
    real, meta = dep.chain._query, dep.chain.get_metadata_storage_function

    def broken(module, storage, params):
        if module == "PqKeys":
            raise ConnectionError("no node")
        return real(module, storage, params)
    dep.chain._query = broken
    before = dep.state()
    rc, r = dep.check(capsys)
    assert rc == 1 and r["state"] == "unreadable"
    with pytest.raises(SystemExit, match="REFUSED"):
        dep.move_cli()
    assert dep.state() == before
    dep.chain.get_metadata_storage_function = lambda m, n: None if m == "PqKeys" else meta(m, n)
    assert dep.check(capsys)[1]["custodian_pq_key_on_chain"] is None      # asked of the metadata, never queried


def test_other_pq_words_cannot_continue_a_prepared_move(dep, capsys):
    assert dep.move_cli("--no-switch") == 0
    root = dep.root(dep.old[0])
    with pytest.raises(SystemExit, match="STOPPED"):
        dep.move_cli(stdin=f"{WORDS}\n{PQ2}\n")
    assert dep.root(dep.old[0]) == root


def test_the_move_prints_no_key_and_no_word(dep, capsys):
    assert dep.move_cli() == 0
    said = "".join(capsys.readouterr())
    ring = KeyRing.load(dep.ring)
    assert not [b for b in ring.book_uuids() if ring.key_for(b).hex() in said]
    assert WORDS not in said and PQ not in said


# ---- the drill ---------------------------------------------------------------------------------------------

def test_the_pq_words_alone_open_every_channel_after_a_move(moved, capsys):
    moved.service().provision_book(KP.ss58_address, signer=KP)
    rc, r = moved.drill(capsys, "--pq-words")
    assert rc == 0 and r["escrow_moved"] and r["home"]["book_uuid"] == moved.home[1]
    assert r["home_grant_scheme"] == "x25519+ml-kem-1024/v2"
    assert len(r["channels"]) == moved.chain._cid and all(c["opens"] and c["match"] for c in r["channels"])


def test_the_drill_needs_no_keyring_and_writes_one_that_works(moved, capsys, tmp_path):
    fresh = tmp_path / "fresh-book-keyring.json"
    rc, r = moved.drill(capsys, "--pq-words", "--write-keyring", str(fresh), keyring=False)
    assert rc == 0 and not r["compared"]
    got, live = KeyRing.load(str(fresh)), KeyRing.load(moved.ring)
    assert pin_name(moved.home[1]) in got.book_uuids() and moved.home[1] not in got.book_uuids()
    assert all(got.key_for(b) == live.key_for(b) for b in got.book_uuids())
    svc = moved.stack(got)
    svc.keyring_paths = []
    _c, bk, _k = svc.provision_book(KP.ss58_address, signer=KP)
    assert not svc.escrow_pending and bk in moved.entries(moved.home)


def test_the_account_words_are_told_where_the_escrow_went_and_still_open_the_old_home(moved, capsys):
    _c, late, _k = moved.service().provision_book(KP.ss58_address, signer=KP)
    rc, r = moved.drill(capsys, words=WORDS)
    assert rc == 1 and "--pq-words" in r["error"] and "--retired-home" in r["error"]
    rc, r = moved.drill(capsys, "--retired-home", words=WORDS)
    assert rc == 0 and r["retired_home"] and r["home"]["book_uuid"] == moved.old[1]
    rows = {c["book_uuid"]: c for c in r["channels"]}
    assert rows[moved.before]["opens"] and rows[moved.before]["match"]
    assert not rows[late]["opens"] and rows[late]["required"] is False


def test_a_retired_home_missing_an_old_book_still_fails(moved, capsys):
    book = moved.s.open_book(moved.old[1], moved.old[0])
    book.load(moved.root(moved.old[0]))
    book.unfile_records([escrow_leaf_path(moved.before)])
    book.anchor(signer=KP, committed_at="t")
    assert moved.drill(capsys, "--retired-home", words=WORDS)[0] == 1


def test_the_drill_refuses_other_pq_words_a_mixed_request_and_a_keyring_from_the_old_home(moved, capsys, tmp_path):
    assert moved.drill(capsys, "--pq-words", words=PQ2)[0] == 1
    with pytest.raises(SystemExit, match="account words"):
        moved.drill(capsys, "--pq-words", "--retired-home")
    with pytest.raises(SystemExit, match="retired home"):
        moved.drill(capsys, "--retired-home", "--write-keyring", str(tmp_path / "x-book-keyring.json"), words=WORDS)


def test_the_drill_fails_when_the_successor_got_a_second_way_in(moved, capsys):
    svc = moved.service()
    key = svc.escrow_home_key(moved.home[1])
    path = home_grant_path(moved.home[1])
    leaf = json.loads(hm.open_public(svc, moved.home).read_public(path))
    leaf["grants"].update(home_grant_yobj(moved.home[1], key, recovery_keypair_from_seed(seed_of(KP))[1])["grants"])
    book = svc.open_book(moved.home[1], moved.home[0], key=key)
    book.load(moved.root(moved.home[0]))
    book.file_record(leaf, path, signer=KP, ytype=leaf["ytype"], public=True)
    book.anchor(signer=KP, committed_at="t")
    rc, r = moved.drill(capsys, "--pq-words")
    assert rc == 1 and "one recipient" in r["error"]
    assert moved.check(capsys)[0] == 1


def test_the_drill_of_an_archive_that_never_moved_is_unchanged(dep, capsys):
    rc, r = dep.drill(capsys, words=WORDS)
    assert rc == 0 and not r["escrow_moved"]
    assert dep.drill(capsys, "--retired-home", words=WORDS)[0] == 1
    assert dep.drill(capsys, "--pq-words")[0] == 1


# ---- the escrow tool, on the new home ----------------------------------------------------------------------

def test_the_escrow_tool_works_on_the_successor(moved, capsys, tmp_path):
    svc = moved.service()
    svc.escrow = False
    _c, bk, key = svc.provision_book(KP.ss58_address, signer=KP)
    ring = KeyRing.load(moved.ring)
    ring.set(bk, key)
    ring.save(moved.ring)
    assert ke.main(moved.args("check"), chain_client=moved.chain) == 1
    r = json.loads(capsys.readouterr().out)
    assert r["home"]["book_uuid"] == moved.home[1] and r["missing"] == [bk] and r["keyring_not_on_chain"] == []
    old, staged = moved.root(moved.old[0]), ["--stage", str(tmp_path / "s.json")]
    for action in ("stage", "push"):
        assert ke.main([*moved.args(action), *staged], chain_client=moved.chain, stdin=io.StringIO(WORDS + "\n")) == 0
    out = capsys.readouterr().out
    assert '"opened_with": "home key"' in out and bk in moved.entries(moved.home)
    assert moved.root(moved.old[0]) == old
    assert ke.main(moved.args("check"), chain_client=moved.chain) == 0


def test_the_escrow_tool_refuses_a_keyring_from_before_the_move(dep, capsys):
    ring = pathlib.Path(dep.ring).read_bytes()
    assert dep.move_cli() == 0
    pathlib.Path(dep.ring).write_bytes(ring)
    for action in (["check"], ["stage", "--stage", str(dep.tmp / "s.json")]):
        with pytest.raises(SystemExit, match="use the current keyring"):
            ke.main([action[0], *dep.args()[0:], *action[1:]], chain_client=dep.chain, stdin=io.StringIO(WORDS + "\n"))
