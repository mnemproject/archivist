"""A3 of the local Archivist plan: a cloud archive made with one key, and what may then go to Secret Manager.

The root words never leave the process; a local archive is made exactly as before; every refusal fires before a byte
is sent."""
import json
import os
from types import SimpleNamespace

import pytest

from arann import archconfig, custody, gcpkeys, newside
from arann import chain as ch
from arann import found as fnd
from arann.keys import SINGLE, SPLIT, authority_of, derive, validator_seeds

ROOT = " ".join(["abandon"] * 23 + ["art"])           # a public BIP-39 test vector: never a real key
OTHER = " ".join(["legal winner thank year wave sausage worth useful"] * 2
                 + ["legal winner thank year wave sausage worth title"])
BOOK, BOOK2 = "11111111-1111-5111-8111-111111111111", "22222222-2222-5222-8222-222222222222"


def _kp(words):
    from substrateinterface import Keypair
    return Keypair.create_from_mnemonic(words, ss58_format=42)


# ---- the chain ---------------------------------------------------------------------------------------------

def test_split_is_the_default_and_single_makes_the_custodian_sudo():
    cust = _kp(fnd.child_phrase(ROOT, "custodian")).ss58_address
    split, single = derive(ROOT), derive(ROOT, authority=SINGLE)
    assert split.authority == SPLIT and split.sudo_address != cust
    assert single.sudo_address == cust
    # the validator's keys are the same either way
    assert (split.aura_public, split.grandpa_public) == (single.aura_public, single.grandpa_public)


def test_an_unknown_authority_is_refused_never_guessed():
    assert authority_of({}) == SPLIT and authority_of(None) == SPLIT and authority_of({"authority": "single"}) == SINGLE
    with pytest.raises(ValueError):
        authority_of({"authority": "both"})
    with pytest.raises(ValueError):
        derive(ROOT, authority="both")


def _spec():
    return {"genesis": {"runtimeGenesis": {"patch": {s: {} for s in ch.PATCHED_SECTIONS}}}}


def _node(argv, **kw):
    if "generate-node-key" in argv:
        base = argv[argv.index("--base-path") + 1]
        p = ch.Paths(__import__("pathlib").Path(base)).node_key("arann_home")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("k")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return SimpleNamespace(returncode=0, stdout=json.dumps(_spec()), stderr="")


@pytest.mark.parametrize("authority", [SPLIT, SINGLE])
def test_the_genesis_and_public_record_say_who_sudo_is(tmp_path, authority):
    keys = derive(ROOT, authority=authority)
    p = ch.init(node="node", root=tmp_path / "chain", deployment="home", seeds=validator_seeds(ROOT), keys=keys,
                run=_node, dev=set())
    patch = json.loads(p.plain.read_text())["genesis"]["runtimeGenesis"]["patch"]
    assert patch["sudo"] == {"key": keys.sudo_address}
    assert patch["balances"]["balances"][0][0] == keys.sudo_address
    public = json.loads(p.public.read_text())
    # a split record carries no new field: a local archive is made exactly as before
    assert public.get("authority") == (SINGLE if authority == SINGLE else None)
    for f in (tmp_path / "chain").rglob("*"):
        if f.is_file():
            assert ROOT not in f.read_text() and fnd.child_phrase(ROOT, "custodian") not in f.read_text()


def test_the_keystore_check_reads_the_chains_authority(tmp_path):
    for authority in (SPLIT, SINGLE):
        root = tmp_path / authority
        root.mkdir()
        rec = {"sudo": derive(ROOT, authority=authority).sudo_address}
        if authority == SINGLE:
            rec["authority"] = SINGLE
        ch.Paths(root).public.write_text(json.dumps(rec))
        out = gcpkeys.keystore_payload(ROOT, node=1, chain_root=root, validators=[], fresh_gcp=True, chain_where="gcp")
        assert ROOT.encode() not in out
        with pytest.raises(gcpkeys.KeyError_):
            gcpkeys.keystore_payload(OTHER, node=1, chain_root=root, validators=[], fresh_gcp=True, chain_where="gcp")


def test_one_key_is_refused_for_a_chain_on_this_machine(tmp_path, monkeypatch, capsys):
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    monkeypatch.setattr(cli, "_read_phrase", lambda a: pytest.fail("asked for the words"))
    assert cli.main(["chain", "init", "home", "--one-key"]) == 1
    assert "only for an archive that runs on Google Cloud" in capsys.readouterr().err


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    """`chain init --one-key --new` for an archive placed on Google Cloud, up to the chain itself."""
    from arann import cli
    m = SimpleNamespace(deployment="home", data=tmp_path, tools_dir=tmp_path, toolchain={"metarium-node": object()},
                        services=[SimpleNamespace(name=n, where="gcp")
                                  for n in ("chain", "object-store", "datastore", "index", "media")])
    st = SimpleNamespace(shown=[], made=[], cli=cli, data=tmp_path, right=True)
    monkeypatch.setattr(cli, "open_manifest", lambda d: m)
    monkeypatch.setattr(cli, "_written_chain_where", lambda d: "gcp")
    monkeypatch.setattr(cli.toolchain, "is_installed", lambda *a: True)
    monkeypatch.setattr(cli, "tool_bin", lambda *a: "node")
    # pytest gives each phase of a test its own streams, so the terminal is stood in for when the command runs
    def run(*argv):
        for stream in (cli.sys.stdin, cli.sys.stdout):
            monkeypatch.setattr(stream, "isatty", lambda: True, raising=False)
        return cli.main(["chain", "init", "home", "--one-key", *argv])
    st.run = run
    monkeypatch.setattr(cli, "_show_words", st.shown.append)
    monkeypatch.setattr(cli, "_confirm_words", lambda w: st.right)
    monkeypatch.setattr(ch, "init", lambda **kw: st.made.append(kw) or SimpleNamespace(raw="spec"))
    return st


def test_a_new_person_is_shown_24_words_and_the_chain_is_made_from_them(cloud, capsys):
    assert cloud.run("--new") == 0
    words = " ".join(cloud.shown[0])
    assert len(cloud.shown[0]) == 24 and cloud.made[0]["keys"].authority == SINGLE
    assert cloud.made[0]["keys"].sudo_address == derive(words, authority=SINGLE).sudo_address
    out = capsys.readouterr()
    assert words not in out.out + out.err


def test_words_not_written_down_or_an_existing_chain_make_nothing(cloud):
    cloud.right = False
    assert cloud.run("--new") == 1
    assert len(cloud.shown) == 1 and not cloud.made
    (cloud.data / "chain").mkdir()
    (cloud.data / "chain" / "spec.raw.json").write_text("{}")
    assert cloud.run("--new") == 1
    assert len(cloud.shown) == 1 and not cloud.made              # no second set of words was even shown


def test_a_12_word_root_makes_no_one_key_chain(cloud, monkeypatch):
    monkeypatch.setattr(cloud.cli, "_read_phrase", lambda a: " ".join(["abandon"] * 11 + ["about"]))
    assert cloud.run() == 1 and not cloud.made


def _cloud(tmp_path, monkeypatch, here=()):
    """A deployment whose plan runs everything but `here` on Google Cloud, with the chain itself stood in for."""
    from arann import cli
    made = []
    m = SimpleNamespace(deployment="home", data=tmp_path, tools_dir=tmp_path, toolchain={"metarium-node": object()},
                        exports={}, services=[SimpleNamespace(name=n, where="local" if n in here else "gcp")
                                              for n in ("chain", "object-store", "datastore", "index", "media")])
    monkeypatch.setattr(cli, "open_manifest", lambda d: m)
    monkeypatch.setattr(cli, "_written_chain_where", lambda d: "gcp")
    monkeypatch.setattr(cli.toolchain, "is_installed", lambda *a: True)
    monkeypatch.setattr(cli, "tool_bin", lambda *a: "node")
    monkeypatch.setattr(cli, "_read_phrase", lambda a: ROOT)
    monkeypatch.setattr(ch, "init", lambda **kw: made.append(kw["keys"]) or SimpleNamespace(raw="spec"))
    return cli, m, made


def test_chain_init_makes_the_kind_that_was_asked_for(tmp_path, monkeypatch, capsys):
    cli, _, made = _cloud(tmp_path, monkeypatch)
    assert cli.main(["chain", "init", "home", "--one-key"]) == 0 and cli.main(["chain", "init", "home"]) == 0
    assert [k.authority for k in made] == [SINGLE, SPLIT]


@pytest.mark.parametrize("here", ["chain", "object-store", "index"])
def test_one_key_needs_the_whole_archive_in_the_cloud(tmp_path, monkeypatch, capsys, here):
    cli, _, made = _cloud(tmp_path, monkeypatch, here=(here,))
    assert cli.main(["chain", "init", "home", "--one-key"]) == 1 and not made
    assert here in capsys.readouterr().err


def test_begin_again_finishes_a_founding_whose_runtime_key_was_not_seated(archive, monkeypatch):
    from arann import cli
    _cloud(archive, monkeypatch)
    (archive / "chain" / "spec.raw.json").write_text("{}")
    (archive / "watchlist.json").write_text("[]")
    places, did = fnd.Places(archive), []
    places.save({**places.record(), "runtime_seated": False})
    for name in ("cmd_fetch", "cmd_up", "_seat_runtime", "_recover", "_room_step"):
        monkeypatch.setattr(cli, name, lambda *a, _n=name, **k: did.append(_n) or 0)
    monkeypatch.setattr(cli, "_config_step", lambda m, a: None)
    monkeypatch.setattr(cli, "_phrase_for", lambda a: ROOT)
    monkeypatch.setattr(cli, "_org_offer", lambda *a, **k: None)
    assert cli.main(["begin", "home", "--existing"]) == 0
    assert did == ["cmd_fetch", "cmd_up", "_seat_runtime", "_recover", "_room_step"]


def test_an_unknown_authority_is_a_sentence_not_a_traceback(archive, monkeypatch, capsys):
    cli, _, _ = _cloud(archive, monkeypatch)
    ch.Paths(archive / "chain").public.write_text(json.dumps({"authority": "both", "sudo": "5X"}))
    monkeypatch.setattr(cli, "_phrase_for", lambda a: ROOT)
    assert cli.main(["recovery-check", "home"]) == 1
    assert "authority arann does not know" in capsys.readouterr().err


def test_words_are_checked_against_the_right_sudo():
    cust = _kp(fnd.child_phrase(ROOT, "custodian")).ss58_address
    rec = {"authority": SINGLE, "sudo_addr": cust, "custodian_addr": cust}
    assert newside.check_words(rec, ROOT, chain_sudo=cust)[1].ss58_address == cust
    with pytest.raises(newside.NewSideError):
        newside.check_words(rec, OTHER, chain_sudo=cust)


def test_moving_a_one_key_archive_is_refused_before_anything(tmp_path):
    with pytest.raises(newside.NewSideError, match="not built yet"):
        newside.adopt_record(data=tmp_path, deployment="home", old={"authority": SINGLE, "genesis": "0x1"},
                             genesis="0x1", rpc_ws="ws://x", moved_from="gcp")
    assert not list(tmp_path.iterdir())


def test_founding_with_one_key_needs_the_cloud_store(tmp_path):
    with pytest.raises(fnd.FoundError, match="only for an archive on Google Cloud"):
        fnd.found(deployment="home", data=tmp_path, rpc_ws="ws://x", genesis="0x1", phrase=ROOT, authority=SINGLE)
    assert not list(tmp_path.iterdir())


# ---- the custody keys --------------------------------------------------------------------------------------

class Vault:
    def __init__(self):
        from mnem_core.pq_seed import derive_pq_identity
        self.pq = fnd.pq_phrase(ROOT)
        self.keys = {"sr25519_mnemonic": fnd.child_phrase(ROOT, "custodian"),
                     "enc_public_hex": derive_pq_identity(self.pq).x25519_public.hex()}
        self.ring = {"default": None, "single": False, "keys": {BOOK: "ab" * 32}}

    def read_join_keys(self, *a):
        return self.keys

    def read_pq_words(self, *a):
        return {"pq_mnemonic": self.pq}

    def read_keyring(self, *a):
        return self.ring


class Gcloud:
    def __init__(self, bindings=(), held=None, project_bindings=()):
        self.bindings, self.held, self.sent, self.calls = list(bindings), held, [], []
        self.project_bindings = list(project_bindings)

    def run(self, argv):
        self.calls.append(argv)
        if argv[1:3] == ["projects", "get-ancestors-iam-policy"]:
            return 0, json.dumps([{"id": "p", "type": "project",
                                   "policy": {"etag": "x", "bindings": self.project_bindings}}])
        if argv[1:3] == ["secrets", "get-iam-policy"]:
            return 0, json.dumps({"etag": "x", "bindings": self.bindings})
        if argv[1:4] == ["secrets", "versions", "list"]:
            return 0, "1\n" if self.held is not None else ""
        if argv[1:4] == ["secrets", "versions", "access"]:
            return 0, self.held
        raise AssertionError(argv)

    def run_stdin(self, argv, data):
        self.calls.append(argv)
        self.sent.append(data)
        return 0, "Created version [1] of the secret"


@pytest.fixture
def archive(tmp_path, monkeypatch):
    cust = _kp(fnd.child_phrase(ROOT, "custodian")).ss58_address
    places = fnd.Places(tmp_path)
    runtime = fnd.write_runtime_key(places, "home", ROOT)
    from mnem_core.pq_seed import derive_pq_identity
    vault = tmp_path / "opvault"
    seat = vault / "deployments" / "home" / "identities" / "i" / "keys"
    seat.mkdir(parents=True)
    (seat / "join-keys.json").write_text("{}")             # what is read comes from the stand-in vault below
    ring = places.keyring("home")
    ring.write_text(json.dumps({"default": None, "single": False, "keys": {BOOK: "ab" * 32}}))
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "kv"))
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", str(vault))
    places.save({"deployment": "home", "authority": SINGLE, "custodian_addr": cust, "sudo_addr": cust,
                 "runtime_addr": runtime, "vault_identity": "i", "operator_vault": str(vault), "pq_native_since": "2026",
                 "custodian_pq_public": derive_pq_identity(fnd.pq_phrase(ROOT)).x25519_public.hex(),
                 "keyring": str(ring), "namespaces": [],
                 "books": {"custodian": {"inv_book_uuid": BOOK, "req_book_uuid": BOOK}}})
    (tmp_path / "chain").mkdir()
    ch.Paths(tmp_path / "chain").public.write_text(json.dumps({"authority": SINGLE, "sudo": cust}))
    _backed_up(tmp_path)
    return tmp_path


def _backed_up(data):
    """What a finished `arann backup` records of the key files as they are now."""
    from arann import backup as bk
    bk.backup_dir(data).mkdir(exist_ok=True)
    (bk.backup_dir(data) / "last.json").write_text(json.dumps({"entries": bk.custody_now(data)["entries"]}))


def _send(kind, data, g, vault=None, secret=None):
    return custody.send(kind, data=data, project="p", secret=secret or kind, planned={"serviceAccount:toolbox"},
                        run=g.run, run_stdin=g.run_stdin, vault=vault or Vault())


def test_the_runtime_key_is_its_own_low_privilege_key(archive):
    p = fnd.Places(archive).runtime_key("home")
    assert os.stat(p).st_mode & 0o777 == 0o600
    words = p.read_text()
    assert words not in (ROOT, fnd.child_phrase(ROOT, "custodian"), fnd.pq_phrase(ROOT)) and len(words.split()) == 24


@pytest.mark.parametrize("kind", custody.KINDS)
def test_each_custody_key_goes_over_stdin_once_and_is_never_the_root(archive, kind):
    g = Gcloud()
    res = _send(kind, archive, g)
    assert len(g.sent) == 1 and res["version"] == "1"
    sent = g.sent[0].decode()
    assert ROOT not in sent and sent not in json.dumps(g.calls) and sent not in json.dumps(res)


@pytest.mark.parametrize("kind", (custody.CUSTODIAN_KEY, custody.PQ_WORDS, custody.RUNTIME_KEY))
def test_the_root_words_in_any_keys_place_are_refused(archive, kind):
    v, g = Vault(), Gcloud()
    v.keys["sr25519_mnemonic"] = v.pq = ROOT
    fnd.Places(archive).runtime_key("home").write_text(ROOT)
    with pytest.raises(custody.CustodyError) as e:
        _send(kind, archive, g, v)
    assert not g.sent and "abandon" not in str(e.value)


@pytest.mark.parametrize("ring", [
    {"keys": {}}, {"keys": {BOOK: ROOT}}, {"keys": {"note": "ab" * 32}}, {"keys": {BOOK: "ab" * 32}, "note": ROOT},
    {"keys": {BOOK: "ab" * 32}, "default": ROOT}, None, [ROOT]])
def test_a_keyring_that_is_anything_more_is_refused(archive, ring):
    v, g = Vault(), Gcloud()
    v.ring = ring
    with pytest.raises(custody.CustodyError):
        _send(custody.KEYRING, archive, g, v)
    assert not g.sent


def test_nothing_goes_without_a_backup_of_these_very_keys(archive):
    from arann import backup as bk
    last = bk.backup_dir(archive) / "last.json"
    kept, g = last.read_text(), Gcloud()

    def refused():
        for kind in custody.KINDS:
            with pytest.raises(custody.CustodyError, match="backup"):
                _send(kind, archive, g)
        assert not g.calls
    # a promise given while planning, before any key existed, is not a backup
    archconfig.path(archive).write_text(json.dumps(archconfig.from_preset("3", "home", key_backup=True)))
    last.unlink()
    refused()
    last.write_text(kept)
    custody.require_backup(archive)
    fnd.Places(archive).keyring("home").write_text(json.dumps({"keys": {BOOK: "cd" * 32}}))      # changed since
    refused()


@pytest.mark.parametrize("edit", ["founding", "chain", "sudo", "no chain"])
def test_an_edited_founding_record_never_sends_a_local_archives_key(archive, edit):
    """`authority: single` in founding.json alone is not enough: the chain must have been made that way."""
    public = ch.Paths(archive / "chain").public
    other = _kp(OTHER).ss58_address
    if edit == "founding":
        rec = fnd.Places(archive).record()
        fnd.Places(archive).save({**rec, "sudo_addr": other})
    elif edit == "chain":
        public.write_text(json.dumps({"sudo": other}))
    elif edit == "sudo":
        public.write_text(json.dumps({"authority": SINGLE, "sudo": other}))
    else:
        public.unlink()
    v, g = Vault(), Gcloud()
    v.read_join_keys = v.read_pq_words = v.read_keyring = lambda *a: pytest.fail("the vault was read")
    for kind in custody.KINDS:
        with pytest.raises(custody.CustodyError):
            _send(kind, archive, g, v)
    assert not g.calls


def test_only_the_foundings_own_book_keys_go(archive):
    v, g = Vault(), Gcloud()
    v.ring["keys"][BOOK2] = "cd" * 32                       # merged into this machine's vault later
    _send(custody.KEYRING, archive, g, v)
    assert json.loads(g.sent[0])["keys"] == {BOOK: "ab" * 32}
    rec = fnd.Places(archive).record()
    fnd.Places(archive).save({**rec, "chain_books": {"code": {"book_uuid": BOOK2}}})
    with pytest.raises(custody.CustodyError, match="not this archive's"):       # one of its own, and its key is missing
        _send(custody.KEYRING, archive, Gcloud(), v)
    fnd.Places(archive).save({**rec, "namespaces": [{"book_uuid": BOOK2}]})
    with pytest.raises(custody.CustodyError, match="not this archive's"):
        _send(custody.KEYRING, archive, Gcloud(), v)


def test_another_custodians_post_quantum_words_are_refused_even_if_the_vault_agrees_with_them(archive):
    from mnem_core.pq_seed import derive_pq_identity
    v, g = Vault(), Gcloud()
    v.pq = fnd.pq_phrase(OTHER)
    v.keys["enc_public_hex"] = derive_pq_identity(v.pq).x25519_public.hex()
    with pytest.raises(custody.CustodyError, match="not this custodian's"):
        _send(custody.PQ_WORDS, archive, g, v)
    assert not g.sent


def test_a_vault_that_disagrees_with_the_founding_keyring_or_a_fifth_book_never_goes(archive):
    v, g = Vault(), Gcloud()
    v.ring["keys"][BOOK] = "ef" * 32
    with pytest.raises(custody.CustodyError, match="not this archive's"):
        _send(custody.KEYRING, archive, g, v)
    v.ring["keys"] = {BOOK: "ab" * 32, BOOK2: "cd" * 32}
    fnd.Places(archive).keyring("home").write_text(json.dumps({"keys": v.ring["keys"]}))
    _backed_up(archive)
    _send(custody.KEYRING, archive, g, v)
    assert json.loads(g.sent[0])["keys"] == {BOOK: "ab" * 32}


def test_a_key_goes_only_into_the_secret_of_its_name(archive):
    g = Gcloud()
    with pytest.raises(custody.CustodyError, match="only into the secret"):
        _send(custody.CUSTODIAN_KEY, archive, g, secret=custody.RUNTIME_KEY)
    assert not g.calls


def test_a_runtime_key_that_is_a_link_or_open_or_the_custodians_is_refused(archive):
    path, g = fnd.Places(archive).runtime_key("home"), Gcloud()
    words = path.read_text()

    def refused():
        _backed_up(archive)
        with pytest.raises(custody.CustodyError):
            _send(custody.RUNTIME_KEY, archive, g)
        assert not g.sent
    path.chmod(0o644)
    refused()
    path.unlink()
    real = archive / "elsewhere"
    real.write_text(words)
    real.chmod(0o600)
    path.symlink_to(real)
    with pytest.raises(custody.CustodyError, match="link"):
        custody.payload(custody.RUNTIME_KEY, archive, vault=Vault())
    path.unlink()
    path.write_text(fnd.child_phrase(ROOT, "custodian"))
    path.chmod(0o600)
    rec = fnd.Places(archive).record()
    fnd.Places(archive).save({**rec, "runtime_addr": rec["custodian_addr"]})
    refused()


def test_what_gcloud_says_is_never_repeated_and_an_unreadable_secret_stops_it(archive):
    for fail in ("list", "access", "add"):
        g = Gcloud(held="x" if fail == "access" else None)
        run, stdin = g.run, g.run_stdin
        g.run = lambda argv: (1, "LEAK") if argv[1:4] == ["secrets", "versions", fail] else run(argv)
        g.run_stdin = lambda argv, data: (1, "LEAK " + data.decode()) if fail == "add" else stdin(argv, data)
        with pytest.raises(custody.CustodyError) as e:
            _send(custody.CUSTODIAN_KEY, archive, g)
        assert not g.sent and "LEAK" not in str(e.value) and fnd.child_phrase(ROOT, "custodian") not in str(e.value)


# ---- who signs, and what this machine may run ----------------------------------------------------------------

def test_validator_changes_are_signed_by_whichever_key_the_chain_calls_sudo():
    from arann import handover as ho
    from arann.chain import ChainError
    cust = derive(ROOT, authority=SINGLE).sudo_address
    own = derive(ROOT).sudo_address
    assert ho._signers(ROOT, 2, cust)[0].ss58_address == cust and ho._signers(ROOT, 2, own)[0].ss58_address == own
    for stranger in (derive(OTHER).sudo_address, "", None):
        with pytest.raises(ChainError, match="not this chain's"):
            ho._signers(ROOT, 2, stranger)


def test_the_toolbox_here_gets_the_public_recovery_key_without_the_key_being_read(archive, monkeypatch):
    """It is the same value a local archive derives: the first half of the escrow's hybrid public key."""
    from content import operator_vault as ov
    from content.escrow import recovery_hybrid_public_from_pq_seed

    from arann import launch
    monkeypatch.setattr(ov, "read_join_keys", lambda *a: pytest.fail("the key was read"))
    m = SimpleNamespace(deployment="home", data=archive)
    assert launch.custodian_recovery_public(m) == recovery_hybrid_public_from_pq_seed(fnd.pq_phrase(ROOT)).hex()[:64]


def test_no_service_on_this_machine_is_given_the_one_key(archive, monkeypatch):
    from content import operator_vault as ov

    from arann import launch
    monkeypatch.setattr(ov, "read_join_keys", lambda *a: pytest.fail("the key was read"))
    with pytest.raises(launch.LaunchError, match="Google Cloud"):
        launch.custodian_mnemonic(SimpleNamespace(deployment="home", data=archive))


def test_a_lost_runtime_key_file_is_noticed_and_its_seating_is_finished_once(archive, monkeypatch):
    import bootstrap.founding as bf
    places, seen = fnd.Places(archive), []
    (archive / "watchlist.json").write_text("[]")
    rec = places.record()
    places.save({**rec, "runtime_seated": False, "books": {"custodian": {**rec["books"]["custodian"], "inv_cid": 3,
                                                                       "req_cid": 4}}})
    assert fnd.seat_complete(archive) and fnd.needs_runtime(places.record())
    places.runtime_key("home").unlink()
    assert not fnd.seat_complete(archive)
    monkeypatch.setattr(bf, "seat_runtime", lambda c, who, **kw: seen.append((who, kw)) or {"seated": [3, 4]})
    with pytest.raises(fnd.FoundError, match="not this archive's"):
        fnd.finish_runtime(data=archive, phrase=OTHER, rpc_ws="ws://x", client=object())
    assert not seen
    fnd.finish_runtime(data=archive, phrase=ROOT, rpc_ws="ws://x", client=object())
    assert seen[0][0] == rec["runtime_addr"] and seen[0][1]["channels"] == (3, 4)
    assert seen[0][1]["fund_amount"] == 10 * 10 ** 12 == fnd.RUNTIME_FUND
    assert places.runtime_key("home").is_file() and not fnd.needs_runtime(places.record())


@pytest.mark.parametrize("change", [{"authority": None}, {"authority": "both"}])
def test_an_archive_that_keeps_its_own_sudo_sends_nothing(archive, change):
    places = fnd.Places(archive)
    rec = places.record()
    rec.update(change)
    if rec["authority"] is None:
        del rec["authority"]
    places.save(rec)
    g = Gcloud()
    for kind in custody.KINDS:
        with pytest.raises(custody.CustodyError):
            _send(kind, archive, g)
    assert not g.calls


def test_a_reader_the_plan_does_not_name_stops_it(archive):
    reader = {"role": "roles/secretmanager.secretAccessor", "members": ["user:someone"]}
    for g in (Gcloud(bindings=[reader]), Gcloud(project_bindings=[reader])):
        with pytest.raises(custody.CustodyError):
            _send(custody.CUSTODIAN_KEY, archive, g)
        assert not g.sent


def test_a_grown_cloud_keyring_is_never_replaced(archive):
    grown = json.dumps({"default": None, "single": False, "keys": {BOOK: "ab" * 32, BOOK2: "cd" * 32}})
    g = Gcloud(held=grown)
    assert _send(custody.KEYRING, archive, g)["version"] == "already there"
    for held in (json.dumps({"keys": {BOOK2: "cd" * 32}}), json.dumps({"keys": {BOOK: "ef" * 32}}), "junk"):
        g = Gcloud(held=held)
        with pytest.raises(custody.CustodyError, match="never replaces"):
            _send(custody.KEYRING, archive, g)
        assert not g.sent


def test_another_key_already_there_is_never_replaced(archive):
    g = Gcloud(held=fnd.child_phrase(OTHER, "custodian"))
    with pytest.raises(custody.CustodyError) as e:
        _send(custody.CUSTODIAN_KEY, archive, g)
    assert not g.sent and g.held not in str(e.value)
    g = Gcloud(held=fnd.child_phrase(ROOT, "custodian"))
    assert _send(custody.CUSTODIAN_KEY, archive, g)["version"] == "already there"
