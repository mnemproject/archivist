"""Phase 6 (6a): per-operator inventory at N>1 — confirm the resolution model scales to many operators and
stays isolated. Inventory is ALWAYS per-operator (the single-operator deployment is just N=1): each
operator owns an inventory channel, the on-chain `PrincipalChannelOf` map keys it by the operator's
address (a keyed O(1) read), and `find_principal` resolves any address to ONLY its own operator's
principal. Cross-operator never leaks; an unregistered address signals bootstrap.

Uses REAL persisted inventory books (one per operator, each on its own channel); the on-chain map + the
read path are composed exactly as `build_stack` wires them."""
import hashlib

from _invkit import make_book
from content.principal import _claim_msg, build_principal, find_principal, verified_addresses

# a fake but binding signature scheme: sig = sha256(address || claim) — forgery-proof for the test
def _sign(addr, pid):
    return hashlib.sha256(addr.encode() + _claim_msg(pid)).hexdigest()


def _verify(addr, msg, sig):
    return sig == hashlib.sha256(addr.encode() + msg).hexdigest()


def _operator(tmp_path, *, name, channel, addrs):
    """A real persisted inventory book for one operator, carrying its co-signed principal."""
    book = make_book(tmp_path / name, channel_id=channel, book_uuid=name)
    pid = f"{name}-principal"
    principal = build_principal(pid, "person", {a: _sign(a, pid) for a in addrs})
    book.put_asset(pid, principal, signer=name)
    return book


def test_map_resolves_each_operator_independently_at_N_operators(tmp_path):
    # three operators, each with two controlled addresses, on three distinct channels
    ops = {
        "alice": {"channel": 10, "addrs": ["a-key1", "a-key2"]},
        "bob": {"channel": 20, "addrs": ["b-key1", "b-key2"]},
        "carol": {"channel": 30, "addrs": ["c-key1"]},
    }
    books = {name: _operator(tmp_path, name=name, channel=spec["channel"], addrs=spec["addrs"])
             for name, spec in ops.items()}

    # the on-chain PrincipalChannelOf map: every controlled address -> its operator's channel (O(1) keyed)
    channel_of = {a: spec["channel"] for spec in ops.values() for a in spec["addrs"]}
    # the read path: each book answers ONLY for its own channel, so composing them scales to N operators
    book_list = list(books.values())

    def read_principal(channel_id):
        for b in book_list:
            p = b.read_principal(channel_id)
            if p is not None:
                return p
        return None

    def resolve(addr):
        return find_principal(addr, principal_channel_of=channel_of.get,
                              read_principal=read_principal, verify=_verify)

    # each operator's keys resolve to that operator's principal — and to no one else's
    for name, spec in ops.items():
        for addr in spec["addrs"]:
            p = resolve(addr)
            assert p is not None and p["principal_id"] == f"{name}-principal"
            assert set(verified_addresses(p, verify=_verify)) == set(spec["addrs"])

    # cross-operator isolation: alice's key never resolves to bob's or carol's principal
    assert resolve("a-key1")["principal_id"] == "alice-principal"
    assert resolve("b-key1")["principal_id"] == "bob-principal"


def test_unregistered_address_is_a_bootstrap_signal(tmp_path):
    book = _operator(tmp_path, name="alice", channel=10, addrs=["a-key1"])
    channel_of = {"a-key1": 10}
    resolve = lambda addr: find_principal(addr, principal_channel_of=channel_of.get,
                                          read_principal=book.read_principal, verify=_verify)
    assert resolve("a-key1") is not None
    assert resolve("stranger") is None        # no map entry -> inventory not bootstrapped -> onboarding


def test_one_operators_read_path_never_serves_anothers_channel(tmp_path):
    # bob's book must answer None for alice's channel — the per-channel read-ACL boundary
    alice = _operator(tmp_path, name="alice", channel=10, addrs=["a-key1"])
    bob = _operator(tmp_path, name="bob", channel=20, addrs=["b-key1"])
    assert alice.read_principal(20) is None and bob.read_principal(10) is None
    assert alice.read_principal(10)["principal_id"] == "alice-principal"
