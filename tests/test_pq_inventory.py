"""ops/pq-inventory.py (post-quantum plan Q0.1) — the read-only account inventory, over a fake substrate
(canned storage, no network): merge by address, power ordering, missing storage -> warning, the --json
shape, and the vault key-home hint reading folder NAMES only."""
import builtins
import importlib.util
import io
import json
import os
from contextlib import redirect_stdout

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops", "pq-inventory.py")
_spec = importlib.util.spec_from_file_location("pq_inventory", _P)
pq = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pq)

SUDO = "5SudoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
VAL = "5ValiAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
CUST = "5CustAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
ACT = "5ActnAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
RICH = "5RichAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
POOR = "5PoorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
NFT = "5NftoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


class _Scale:
    """Mimics substrate-interface's ScaleType: the decoded value sits on `.value`."""
    def __init__(self, value):
        self.value = value


def _acct(free, reserved=0, nonce=0):
    return {"nonce": nonce, "data": {"free": free, "reserved": reserved, "frozen": 0, "flags": 0}}


def canned():
    return {
        ("Sudo", "Key"): SUDO,
        ("ValidatorSet", "Validators"): [VAL, SUDO],
        ("Session", "NextKeys"): [(VAL, {"aura": "0xaa", "grandpa": "0xgg"})],
        ("Metarium", "CustodianAdmin"): None,
        ("Metarium", "ScribeAdmin"): CUST,
        ("Metarium", "CustodianSetMap"): [(CUST, True)],
        ("Metarium", "ScribeSetMap"): [(CUST, True), (ACT, False)],
        ("Metarium", "Channels"): [(3, {"custodian": CUST, "configurator": CUST, "maker": CUST,
                                        "actants": [ACT], "listeners": [POOR]})],
        ("Metarium", "ChannelMembership"): [((ACT, 7), 0b0000_1000), ((POOR, 3), 0b0001_0000)],
        ("Metarium", "ChannelsPerListenerMap"): [],
        ("Metarium", "ChannelTransferAccepted"): [],
        ("Metarium", "PrincipalChannelOf"): [(ACT, 9)],
        ("System", "Account"): [(SUDO, _acct(10)), (RICH, _acct(900, 100, nonce=4)), (POOR, _acct(1)),
                                (NFT, _acct(0)), (ACT, _acct(0))],
        ("Nfts", "CollectionAccount"): [((NFT, 0), None)],
        ("Nfts", "Account"): [((NFT, 0, 1), None), ((NFT, 0, 2), None)],
        # Multisig.Multisigs deliberately absent: exercises the missing-storage warning
    }


class FakeSubstrate:
    def __init__(self, storage, *, wrap=True):
        self.storage = storage
        self.wrap = wrap
        self.runtime_version = 108
        self.calls = []

    def _w(self, x):
        return _Scale(x) if self.wrap else x

    def get_metadata_storage_function(self, module, fn):
        return object() if (module, fn) in self.storage else None

    def get_block_hash(self, n):
        assert n == 0
        return "0xgenesis"

    def init_runtime(self):
        pass

    def query(self, module, fn, params):
        self.calls.append((module, fn))
        return self._w(self.storage[(module, fn)])

    def query_map(self, module, fn, params, page_size=100):
        self.calls.append((module, fn))
        for k, v in self.storage[(module, fn)]:
            key = tuple(self._w(i) for i in k) if isinstance(k, tuple) else self._w(k)
            yield key, self._w(v)

    # anything that would write must not exist on the read path
    def create_signed_extrinsic(self, *a, **k):
        raise AssertionError("pq-inventory must never sign")

    def submit_extrinsic(self, *a, **k):
        raise AssertionError("pq-inventory must never submit")


def _by(report):
    return {a["address"]: a for a in report["accounts"]}


def test_merge_by_address_collects_every_role(tmp_path):
    rep = pq.collect(FakeSubstrate(canned()), "ws://x", vault=tmp_path / "none")
    by = _by(rep)
    assert by[SUDO]["roles"] == ["sudo", "validator", "holder"]
    assert by[SUDO]["balance"] == 10
    cust = by[CUST]["roles"]
    for r in ("custodian", "scribe-admin", "scribe", "channel-owner:ch3", "configurator:ch3", "maker:ch3"):
        assert r in cust
    assert by[ACT]["roles"] == ["actant:ch3", "actant:ch7", "principal:ch9"]   # Channels + membership merged
    assert by[POOR]["roles"] == ["listener:ch3", "holder"]                   # duplicate listener deduped
    assert by[VAL]["session_keys"] == {"aura": "0xaa", "grandpa": "0xgg"}
    assert by[NFT]["roles"] == ["nft-collection-owner", "nft-owner"] and by[NFT]["nft_items"] == 2
    assert by[RICH]["balance"] == 1000 and by[RICH]["nonce"] == 4           # free + reserved


def test_zero_balance_is_not_a_holder(tmp_path):
    by = _by(pq.collect(FakeSubstrate(canned()), "ws://x", vault=tmp_path))
    assert "holder" not in by[NFT]["roles"] and by[NFT]["balance"] is None


def test_sorted_by_power_then_balance(tmp_path):
    rep = pq.collect(FakeSubstrate(canned()), "ws://x", vault=tmp_path)
    order = [a["address"] for a in rep["accounts"]]
    assert order == [SUDO, VAL, CUST, ACT, POOR, RICH, NFT]
    # holders alone: richer first
    st = canned()
    st[("System", "Account")] = [(POOR, _acct(1)), (RICH, _acct(5))]
    for k in list(st):
        if k[0] != "System":
            del st[k]
    rep = pq.collect(FakeSubstrate(st), "ws://x", vault=tmp_path)
    assert [a["address"] for a in rep["accounts"]] == [RICH, POOR]


def test_missing_storage_item_warns_instead_of_crashing(tmp_path):
    st = canned()
    del st[("Metarium", "ChannelMembership")]
    del st[("Nfts", "Account")]
    rep = pq.collect(FakeSubstrate(st), "ws://x", vault=tmp_path)
    w = "\n".join(rep["warnings"])
    assert "Metarium.ChannelMembership not in this chain's metadata" in w
    assert "Nfts.Account not in this chain's metadata" in w
    assert "Multisig.Multisigs not in this chain's metadata" in w
    assert _by(rep)[SUDO]["roles"][0] == "sudo"


def test_a_failing_read_warns_too(tmp_path):
    class Boom(FakeSubstrate):
        def query_map(self, module, fn, params, page_size=100):
            if fn == "Channels":
                raise RuntimeError("decode error")
            return super().query_map(module, fn, params, page_size)
    rep = pq.collect(Boom(canned()), "ws://x", vault=tmp_path)
    assert any("Metarium.Channels read failed" in w for w in rep["warnings"])


def test_multisig_pending_call_names_signers(tmp_path):
    st = canned()
    st[("Multisig", "Multisigs")] = [((SUDO, "0xcall"), {"depositor": RICH, "approvals": [RICH, POOR]})]
    by = _by(pq.collect(FakeSubstrate(st), "ws://x", vault=tmp_path))
    assert by[RICH]["roles"][0] == "multisig-signer" and by[RICH]["multisig_of"] == [SUDO]
    assert "multisig-signer" in by[POOR]["roles"]


def test_plain_values_without_scale_wrappers_work(tmp_path):
    rep = pq.collect(FakeSubstrate(canned(), wrap=False), "ws://x", vault=tmp_path)
    assert _by(rep)[ACT]["roles"] == ["actant:ch3", "actant:ch7", "principal:ch9"]


def test_json_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", str(tmp_path / "absent"))
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = pq.main(["--endpoint", "ws://127.0.0.1:9944", "--json"], substrate=FakeSubstrate(canned()))
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert set(out) == {"chain", "accounts", "warnings"}
    assert out["chain"] == {"genesis": "0xgenesis", "spec_version": 108, "endpoint": "ws://127.0.0.1:9944"}
    for a in out["accounts"]:
        assert {"address", "roles", "balance", "key_home"} <= set(a)
        assert a["key_home"] == "unknown"                     # no vault -> unknown everywhere
    assert isinstance(out["warnings"], list)


def test_table_output(tmp_path, monkeypatch):
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", str(tmp_path / "absent"))
    buf = io.StringIO()
    with redirect_stdout(buf):
        pq.main(["--rpc", "ws://x"], substrate=FakeSubstrate(canned()))
    text = buf.getvalue()
    assert "spec_version 108" in text and "actant:ch3,ch7" in text and "session keys" in text
    assert text.index(SUDO) < text.index(NFT)


def test_vault_key_home_matches_folder_names_and_opens_nothing(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    ids = vault / "deployments" / "acme" / "identities"
    (ids / f"alice--{CUST[:8].lower()}" / "keys").mkdir(parents=True)
    (ids / "bob--5zzzzzzz").mkdir()
    # files that must never be read: any open() at all fails the test
    (ids / f"alice--{CUST[:8].lower()}" / "keys" / "join-keys.json").write_text("SECRET")
    (vault / "deployments" / "acme" / "deployment.json").write_text("{}")
    (ids / "not-a-dir--5custaaa").write_text("x")             # a FILE named like an identity is ignored

    def no_open(*a, **k):
        raise AssertionError(f"opened {a[0]!r} — the vault hint must read names only")
    monkeypatch.setattr(builtins, "open", no_open)
    monkeypatch.setattr(os, "open", no_open)
    monkeypatch.setattr(type(vault), "open", no_open)
    monkeypatch.setattr(type(vault), "read_text", no_open)
    monkeypatch.setattr(type(vault), "read_bytes", no_open)

    homes = pq.vault_key_homes(vault)
    assert homes == {CUST[:8].lower(): ["alice"], "5zzzzzzz": ["bob"]}
    rep = pq.collect(FakeSubstrate(canned()), "ws://x", vault=vault)
    by = _by(rep)
    assert by[CUST]["key_home"] == "vault:alice"
    assert by[SUDO]["key_home"] == "unknown"


def test_absent_vault_means_unknown(tmp_path):
    assert pq.vault_key_homes(tmp_path / "nope") == {}
    assert pq.key_home(SUDO, {}) == "unknown"


def test_never_signs_or_submits(tmp_path):
    fake = FakeSubstrate(canned())
    pq.collect(fake, "ws://x", vault=tmp_path)            # the fake raises if signing were attempted
    assert all(fn not in ("create_signed_extrinsic", "submit_extrinsic") for _, fn in fake.calls)
