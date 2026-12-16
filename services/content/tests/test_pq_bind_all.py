"""ops/pq-bind-all.py: account collection, the consent gates, and what it reports when a step fails.

A fake chain stands in for SubstrateInterface (as in test_pqbind.py). The whole cycle (mint, fund, bind,
verify) was also run against a local runtime-109 dev node with a temp vault and a fake Secret Manager."""
import importlib.util
import os
import sys
import types

import pytest

pytest.importorskip("substrateinterface")
from substrateinterface import Keypair  # noqa: E402

from content import operator_vault as ov, seed_words  # noqa: E402

_OPS = os.path.join(os.path.dirname(__file__), "..", "..", "..", "ops", "pq-bind-all.py")
PROJECT = "test-tenant"
BOOK = "0b1d2c3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"


@pytest.fixture(scope="module")
def pba():
    spec = importlib.util.spec_from_file_location("pq_bind_all", _OPS)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pq_bind_all"] = mod
    spec.loader.exec_module(mod)
    return mod


def _gcloud(store, created=None):
    def run(cmd, input=None, capture_output=True, text=True):
        name = next((c.split("=", 1)[1] for c in cmd if c.startswith("--secret=")), None) or cmd[3]
        ns = types.SimpleNamespace
        if cmd[2] == "versions":
            return ns(returncode=0 if name in store else 1, stdout=store.get(name, ""), stderr="")
        if cmd[2] == "describe":
            return ns(returncode=0 if name in store else 1, stdout="", stderr="")
        if cmd[2] == "create":
            if name in store:
                return ns(returncode=1, stdout="", stderr="ALREADY_EXISTS")
            store[name] = input
            if created is not None:
                created.append(name)
            return ns(returncode=0, stdout="", stderr="")
        raise AssertionError(cmd)
    return run


def _operator(root, label, phrase=None, *, ss58=None):
    phrase = phrase or seed_words.new_mnemonic()
    kp = Keypair.create_from_mnemonic(phrase)
    d = ov.identity_dirname(label, ss58 or kp.ss58_address)
    ov.write_identity(root, "dev", d, {"label": label, "ss58": ss58 or kp.ss58_address})
    ov.write_join_keys(root, "dev", d, {"sr25519_mnemonic": phrase, "sr25519_address": kp.ss58_address,
                                       "enc_public_hex": "00" * 32, "enc_private_hex": "00" * 32, "profile": {}})
    return d, ss58 or kp.ss58_address, phrase


def _custodian(root, store, *, seed_secret="cust-seed", project=PROJECT, phrase=None, sudo=None):
    phrase = phrase or seed_words.new_mnemonic()
    addr = Keypair.create_from_mnemonic(phrase).ss58_address
    store[seed_secret] = phrase
    block = {"seed_secret": seed_secret, "secret_project": project, "inventory": {"book_uuid": BOOK, "channel": 2}}
    if sudo:
        store["sudo-seed"] = sudo
        block.update(sudo_seed_secret="sudo-seed", sudo_address=Keypair.create_from_mnemonic(sudo).ss58_address)
    return ov.init_custodian_identity(root, "dev", label="custodian", ss58=addr, block=block), addr


# ---- collection -------------------------------------------------------------------------------------

def test_collect_sorts_out_every_source(pba, tmp_path):
    root, store = str(tmp_path), {}
    good_dir, good_addr, good = _operator(root, "alpha")
    wrong_dir, _, _ = _operator(root, "wrong", ss58=Keypair.create_from_mnemonic(seed_words.new_mnemonic()).ss58_address)
    cust_dir, cust_addr = _custodian(root, store)
    seat = seed_words.new_mnemonic()
    store.update({"seat": seat, "token": '{"not": "a phrase"}', "dup": good})
    accts = pba.collect(root, "dev", ["seat", "token", "dup", "missing"], pba.Gcloud(PROJECT, _gcloud(store)))
    by = {a.name: a for a in accts}

    assert set(by) == {good_dir, wrong_dir, cust_dir, "secret:seat", "secret:token", "secret:dup", "secret:missing"}
    assert by[cust_dir].is_custodian and by[cust_dir].ss58 == cust_addr and not by[cust_dir].problem
    assert by[cust_dir].pq_secret == "cust-seed-pq-words"
    assert by[good_dir].ss58 == good_addr and not by[good_dir].problem
    assert by[wrong_dir].problem == "join-keys phrase is not this identity's address"
    assert "not a phrase" in by["secret:token"].problem
    assert by["secret:missing"].problem == "secret missing not readable"
    assert by["secret:dup"].problem == f"same address as {good_dir}"
    for a in accts:
        assert seat not in repr(a) and good not in repr(a)


def test_the_custodian_comes_from_the_vault_block_and_must_match_its_secret(pba, tmp_path):
    root, store = str(tmp_path), {}
    _operator(root, "alpha")
    cust_dir, _ = _custodian(root, store, sudo=seed_words.new_mnemonic())
    store["cust-seed"] = seed_words.new_mnemonic()                    # the secret now holds ANOTHER key
    accts = {a.name: a for a in pba.collect(root, "dev", [], pba.Gcloud(PROJECT, _gcloud(store)))}
    assert "not the recorded custodian" in accts[cust_dir].problem and accts[cust_dir]._phrase is None
    assert accts["sudo:sudo-seed"].role == "sudo" and not accts["sudo:sudo-seed"].problem
    with pytest.raises(SystemExit, match="not --project"):
        pba.collect(root, "dev", [], pba.Gcloud("other-project", _gcloud(store)))


def test_an_empty_or_mistyped_deployment_is_refused(pba, tmp_path):
    with pytest.raises(SystemExit, match="no identities"):
        pba.collect(str(tmp_path), "nope", [], pba.Gcloud(PROJECT, _gcloud({})))


def test_a_usable_copy_wins_over_a_broken_duplicate(pba, tmp_path):
    root, store = str(tmp_path), {}
    _custodian(root, store)
    phrase = seed_words.new_mnemonic()
    addr = Keypair.create_from_mnemonic(phrase).ss58_address
    d = ov.identity_dirname("seat", addr)
    ov.write_identity(root, "dev", d, {"label": "seat", "ss58": addr})   # no join-keys: broken vault copy
    store["seat"] = phrase
    by = {a.name: a for a in pba.collect(root, "dev", ["seat"], pba.Gcloud(PROJECT, _gcloud(store)))}
    assert by["secret:seat"]._phrase and not by["secret:seat"].problem
    assert by[d].problem == "no sr25519_mnemonic in keys/join-keys.json"


def test_pq_words_for_another_address_or_invalid_are_not_used(pba, tmp_path):
    root, store = str(tmp_path), {}
    _custodian(root, store)
    d, addr, _ = _operator(root, "alpha")
    ov.write_pq_words(root, "dev", d, seed_words.new_mnemonic(), for_address=addr)
    a = next(x for x in pba.collect(root, "dev", [], pba.Gcloud(PROJECT, _gcloud(store))) if x.name == d)
    assert a._pq and not a.problem
    store["cust-seed-pq-words"] = "not twenty four words"
    c = next(x for x in pba.collect(root, "dev", [], pba.Gcloud(PROJECT, _gcloud(store))) if x.is_custodian)
    assert c.problem == "its PQ words are not a valid 24-word seed of its own" and c._pq is None


# ---- a fake chain for the phases --------------------------------------------------------------------

class _Chain:
    """Enough of SubstrateInterface for status/bind/fund/verify: per-account free balance and binding."""

    def __init__(self, free, fee=1000, *, fail_submit_at=None):
        self.free, self.fee, self.bound, self.signed = dict(free), fee, {}, []
        self.fail_submit_at = fail_submit_at

    def rpc_request(self, method, params):
        return {"result": {"specName": "dev", "specVersion": 109}}

    def get_metadata(self):
        return types.SimpleNamespace(get_metadata_pallet=lambda name: object())

    def get_block_hash(self, n):
        return "0x" + "4d" * 32

    def get_constant(self, pallet, name):
        return types.SimpleNamespace(value=1)

    def query(self, pallet, item, params=None):
        who = params[0] if params else None
        val = {"BindingOpen": True, "Epochs": 1 if who in self.bound else 0, "Bindings": self.bound.get(who),
               "Account": {"data": {"free": self.free.get(who, 0)}}}[item]
        return types.SimpleNamespace(value=val)

    def query_map(self, pallet, item, page_size=None):
        return []

    def compose_call(self, pallet, call, params):
        return (call, params)

    def get_payment_info(self, call, kp):
        return {"partialFee": self.fee}

    def create_signed_extrinsic(self, call, keypair):
        self.signed.append((call[0], keypair.ss58_address))
        return (call, keypair)

    def submit_extrinsic(self, xt, wait_for_inclusion=True):
        (name, params), kp = xt
        if self.fail_submit_at is not None and len(self.signed) == self.fail_submit_at:
            raise ConnectionError("socket dropped")
        if name == "bind":
            import hashlib
            pk = bytes.fromhex(params["pk"][2:])
            self.bound[kp.ss58_address] = {"scheme": "MlDsa87", "pk_hash": "0x" + hashlib.blake2b(pk, digest_size=32).hexdigest(),
                                           "bound_at": 7}
        elif name == "transfer_keep_alive":
            self.free[params["dest"]] = self.free.get(params["dest"], 0) + params["value"]
        return types.SimpleNamespace(is_success=True, block_hash="0xb", extrinsic_hash="0xe", error_message=None)


def _setup(pba, tmp_path, *, cust_free=10 ** 12, alpha_free=10 ** 6, beta_free=0):
    root, store = str(tmp_path), {}
    _, cust = _custodian(root, store)
    da, alpha, _ = _operator(root, "alpha")
    db, beta, _ = _operator(root, "beta")
    for d, addr in ((da, alpha), (db, beta)):
        ov.write_pq_words(root, "dev", d, seed_words.new_mnemonic(), for_address=addr)
    created: list = []
    gc = pba.Gcloud(PROJECT, _gcloud(store, created))
    accts = pba.collect(root, "dev", [], gc)
    chain = _Chain({cust: cust_free, alpha: alpha_free, beta: beta_free})
    return root, gc, accts, chain, created


def _args(**k):
    return types.SimpleNamespace(**{"submit": False, "amount": 10 ** 5, "all": False, "deployment": "dev", **k})


def test_dry_runs_sign_nothing(pba, tmp_path):
    root, gc, accts, chain, created = _setup(pba, tmp_path)
    pba.cmd_mint(chain, accts, _args(), root, gc)                     # the custodian's words, in Secret Manager
    assert created == ["cust-seed-pq-words"]
    f = pba.cmd_fund(chain, accts, _args())
    b = pba.cmd_bind(chain, accts, _args())
    assert [p["to"].split("--")[0] for p in f["fund"]] == ["beta"] and not f["submitted"]
    assert len(b["bind"]) == 2 and not any(x["submitted"] for x in b["bind"])
    assert chain.signed == []


def test_submit_needs_a_terminal_and_the_typed_yes(pba, tmp_path, monkeypatch):
    root, gc, accts, chain, _ = _setup(pba, tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit, match="needs a terminal"):
        pba.cmd_bind(chain, accts, _args(submit=True))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda p="": "yes")
    with pytest.raises(SystemExit, match="not confirmed"):
        pba.cmd_fund(chain, accts, _args(submit=True))
    assert chain.signed == []


def test_fund_then_bind_then_verify(pba, tmp_path, monkeypatch):
    root, gc, accts, chain, _ = _setup(pba, tmp_path)
    pba.cmd_mint(chain, accts, _args(), root, gc)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda p="": p.rsplit("'", 2)[-2])   # types exactly what is asked
    assert pba.cmd_fund(chain, accts, _args(submit=True))["submitted"]
    assert len(pba.cmd_bind(chain, accts, _args(submit=True))["bind"]) == 3
    v = pba.cmd_verify(chain, accts, _args())
    assert v["all_bound_and_matching"] and v["unverified"] == []


def test_verify_is_not_all_while_an_account_is_skipped(pba, tmp_path):
    root, gc, accts, chain, _ = _setup(pba, tmp_path)
    accts[0].problem = "secret not readable"
    v = pba.cmd_verify(chain, accts, _args())
    assert not v["all_bound_and_matching"] and accts[0].name in v["unverified"]


def test_a_dropped_connection_in_fund_reports_what_landed(pba, tmp_path, monkeypatch):
    root, gc, accts, chain, _ = _setup(pba, tmp_path, alpha_free=0)
    chain.fail_submit_at = 2                                          # the second transfer's submit raises
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda p="": p.rsplit("'", 2)[-2])
    with pytest.raises(SystemExit) as e:
        pba.cmd_fund(chain, accts, _args(submit=True))
    msg = str(e.value)
    assert "OUTCOME UNKNOWN" in msg and "Done before it: [{" in msg and msg.count('"block_hash"') == 1


def test_fund_refuses_an_amount_that_does_not_cover_the_fee(pba, tmp_path):
    root, gc, accts, chain, _ = _setup(pba, tmp_path)
    with pytest.raises(SystemExit, match="too little"):
        pba.cmd_fund(chain, accts, _args(amount=10))
    with pytest.raises(SystemExit, match="must be positive"):
        pba.cmd_fund(chain, accts, _args(amount=0))


def test_mint_never_overwrites_and_reports_what_it_made(pba, tmp_path):
    root, gc, accts, chain, created = _setup(pba, tmp_path)
    cust = next(a for a in accts if a.is_custodian)
    other = pba.Account(name="secret:x", source="cloud", secret_name="x", pq_secret="cust-seed-pq-words")
    other._phrase = seed_words.new_mnemonic()
    other.ss58 = Keypair.create_from_mnemonic(other._phrase).ss58_address
    chain.free[other.ss58] = 10 ** 6
    with pytest.raises(SystemExit) as e:
        pba.cmd_mint(chain, [cust, other], _args(), root, gc)    # the custodian mints, then x collides
    assert "already exists" in str(e.value) and "minted before it: [{" in str(e.value)
    assert created == ["cust-seed-pq-words"]


def test_backup_and_submit_on_other_phases_are_refused(pba, tmp_path, monkeypatch):
    root, gc, accts, chain, _ = _setup(pba, tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit, match="only at a terminal"):
        pba.cmd_backup(chain, accts, _args())
    with pytest.raises(SystemExit, match="--submit applies to fund and bind"):
        pba.main(["--rpc", "ws://x", "--genesis", "0x00", "--deployment", "d", "--project", "p", "--submit", "plan"])
