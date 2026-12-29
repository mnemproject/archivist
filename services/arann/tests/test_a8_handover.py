"""A8.3: the validator handover — fund, setKeys and addValidator for the new node, then removeValidator
for each old one — against a chain double that runs the runtime's rules:

  - pallet-session with the validator-set pallet as its SessionManager: a change handed over at one
    session end is ACTIVE one session later;
  - Aura authors round-robin among the active validators whose node is online;
  - GRANDPA: the voters change only once the block that changes them is FINALIZED, and that block must be
    finalized by the OLD voters, all of whom (two voters → both) must be online;
  - every read is of the state at the finalized head.

test_live_handover.py runs a real two-node chain."""
import copy
import os

import pytest
from substrateinterface import Keypair

from arann import handover as ho
from arann import joinnode, keys
from arann.chain import ChainError

PHRASE = "legal winner thank year wave sausage worth useful legal winner thank yellow"
OTHER = "letter advice cage absurd amount doctor acoustic avoid letter advice cage above"
K1, K2, K3 = keys.derive(PHRASE), keys.derive(PHRASE, 2), keys.derive(PHRASE, 3)
SUDO = K1.sudo_address
PERIOD = 10
LAG = 3          # finality trails the best block by this much, as on a real chain (not by one)


class FakeChain:
    def __init__(self):
        self.live = {"balances": {SUDO: 90 * ho.UNIT}, "set": [K1.validator_address],
                     "keys_of": {K1.validator_address: {"aura": K1.aura_public, "grandpa": K1.grandpa_public}},
                     "active": [K1.validator_address], "grandpa": [K1.validator_address]}
        self.queued = [K1.validator_address]
        self.flag = False
        self.voters = [K1.validator_address]          # the GRANDPA voters the nodes actually use
        self.pending = None                            # (block, voters) waiting for that block to be final
        self.online = {K1.validator_address, K2.validator_address, K3.validator_address}
        self.best_n = 1
        self.fin = 1
        self.snaps = {1: copy.deepcopy(self.live)}
        self.authors = {}
        self.calls = []
        self.fail_after = None
        self.fail_after_landing = False

    def advance(self, n=1):
        for _ in range(n):
            self.best_n += 1
            b = self.best_n
            if b % PERIOD == 0:
                self.live["active"] = list(self.queued)
                if self.flag:
                    self.queued = [v for v in self.live["set"] if v in self.live["keys_of"]]
                    self.flag = False
                if self.live["active"] != self.live["grandpa"]:
                    self.live["grandpa"] = list(self.live["active"])     # storage changes at once …
                    self.pending = (b, list(self.live["active"]))        # … the voters once b is final
            live = [v for v in self.live["active"] if v in self.online]
            if live:
                self.authors[b] = live[b % len(live)]
            self.snaps[b] = copy.deepcopy(self.live)
            self._finalize()

    def _finalize(self):
        while all(v in self.online for v in self.voters) and self.fin < self.best_n - LAG:
            target = self.best_n - LAG
            if self.pending and self.pending[0] <= target:
                self.fin = self.pending[0]                 # finalized by the OLD voters
                self.voters = self.pending[1]
                self.pending = None
                continue
            self.fin = target

    def _at_fin(self):
        return self.snaps[self.fin]

    # ChainOps (reads at the finalized head)
    def sudo_key(self):
        return SUDO

    def validators(self):
        return list(self._at_fin()["set"])

    def next_keys(self, account):
        return self._at_fin()["keys_of"].get(account)

    def free_balance(self, account):
        return self._at_fin()["balances"].get(account, 0)

    def aura_authorities(self):
        s = self._at_fin()
        return [s["keys_of"][v]["aura"] for v in s["active"]]

    def grandpa_authorities(self):
        s = self._at_fin()
        return [s["keys_of"][v]["grandpa"] for v in s["grandpa"]]

    def best(self):
        return self.best_n

    def finalized(self):
        return self.fin

    def author_of(self, block):
        return self.authors.get(block)

    def submit(self, call, signer):
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise ConnectionError("killed")
        who = signer.ss58_address
        self.calls.append((call.describe(), who))
        s = self.live
        if call.sudo:
            assert who == SUDO, "a sudo call signed by someone else"
            target = call.params["who"]
            if call.function == "add_validator":
                if target in s["set"]:
                    raise ChainError("failed inside sudo: AlreadyValidator")
                s["set"].append(target)
            else:
                if len(s["set"]) <= 1:
                    raise ChainError("failed inside sudo: TooFewValidators")
                s["set"].remove(target)
            self.flag = True
        elif call.function == "transfer_keep_alive":
            s["balances"][who] -= call.params["value"]
            s["balances"][call.params["dest"]] = s["balances"].get(call.params["dest"], 0) + call.params["value"]
        elif call.function == "set_keys":
            assert s["balances"].get(who, 0) > 0, "setKeys with no funds for its fee"
            s["keys_of"][who] = dict(call.params["keys"])
        else:
            raise AssertionError(call)
        self.advance(1)                                    # included …
        included = self.best_n
        for _ in range(50):                                # … and, like SubstrateChain.submit, waited for final
            if self.fin >= included:
                break
            self.advance(1)
        else:
            raise ChainError(f"in block {included} but not final: finality has stalled")
        if self.fail_after_landing:
            self.fail_after_landing = False
            raise ConnectionError("killed after it landed")
        return f"0xblock{self.best_n}"


def yes(_text):
    return True


def no(_text):
    return False


READY = lambda: {"roles": ["Authority"]}  # noqa: E731


def wait(chain, check, timeout=2000):
    start = chain.best_n
    return ho.wait_for(check, timeout=timeout, every=1, sleep=lambda _s: chain.advance(1),
                       clock=lambda: chain.best_n - start)


def add(c, node=2, **kw):
    return ho.add_validator(c, phrase=PHRASE, node=node, ask=kw.pop("ask", yes), ready=kw.pop("ready", READY),
                            say=lambda s: None, **kw)


def handed_over(c, node=2):
    ev = add(c, node)
    since = c.best_n
    wait(c, lambda: ho.authoring(c, ev, since_block=since))
    return ev


def gone_waiter(c, old_keys_of):
    def gone(acct):
        seen = {}
        wait(c, lambda: ho.removed(c, acct, old_keys_of[acct], seen=seen))
    return gone


# ---- adding the new validator ----------------------------------------------------------------------

def test_add_signs_fund_setkeys_add_in_order_by_the_right_keys():
    c = FakeChain()
    asked = []
    ev = add(c, ask=lambda t: asked.append(t) or True)
    assert [d for d, _ in c.calls] == [
        f"Balances.transfer_keep_alive(dest={K2.validator_address}, value={ho.FUND})",
        f"Session.set_keys(keys={{'aura': '{K2.aura_public}', 'grandpa': '{K2.grandpa_public}'}}, proof=0x)",
        f"sudo(ValidatorSet.add_validator(who={K2.validator_address}))"]
    assert [w for _, w in c.calls] == [SUDO, K2.validator_address, SUDO]
    assert len(asked) == 1 and "finality needs 2 of 2 validators online" in asked[0] and "WARNING: 2 validators" in asked[0]
    assert ev["account"] == K2.validator_address and set(ev["writes"]) == {"fund", "set-keys", "add"}
    assert PHRASE.split()[0] not in str(ev)


def test_nothing_is_asked_or_signed_unless_the_new_node_is_ready():
    c = FakeChain()

    def not_ready():
        raise ChainError("the new node is not running as a validator")
    with pytest.raises(ChainError, match="not running as a validator"):
        add(c, ask=lambda t: pytest.fail("asked"), ready=not_ready)
    assert c.calls == []


def test_nothing_is_signed_without_a_yes():
    c = FakeChain()
    with pytest.raises(ho.Declined):
        add(c, ask=no)
    assert c.calls == [] and K2.validator_address not in c.live["set"]


def test_a_kill_between_writes_resumes_without_repeating_one_that_landed():
    c = FakeChain()
    c.fail_after = 2
    with pytest.raises(ConnectionError):
        add(c)
    assert len(c.calls) == 2
    c.fail_after = None
    ev = add(c)
    assert [d.split("(")[0] for d, _ in c.calls] == ["Balances.transfer_keep_alive", "Session.set_keys", "sudo"]
    assert ev["already_on_chain"] == ["fund", "set-keys"] and list(ev["writes"]) == ["add"]
    again = add(c, ask=lambda t: pytest.fail("nothing left to ask"))
    assert again["writes"] == {} and len(c.calls) == 3


def test_a_write_that_landed_before_its_answer_was_lost_counts_as_done():
    c = FakeChain()
    c.fail_after_landing = True
    ev = add(c)
    assert ev["writes"]["fund"] == "already on chain" and len(c.calls) == 3


def test_another_archives_words_and_node_one_are_refused():
    c = FakeChain()
    with pytest.raises(ChainError, match="not this chain's"):
        ho.add_validator(c, phrase=OTHER, node=2, ask=yes, ready=READY, say=lambda s: None)
    for bad in (1, 0, True):
        with pytest.raises(ChainError, match="2 or higher"):
            add(c, node=bad)
    assert c.calls == []


def test_add_is_refused_while_finality_is_stalled():
    c = FakeChain()
    c.online.discard(K1.validator_address)
    c.advance(10)
    with pytest.raises(ChainError, match="finality is .* behind"):
        add(c)
    assert c.calls == []


def test_the_new_validator_is_authoring_only_after_the_session_change():
    c = FakeChain()
    ev = add(c)
    since = c.best_n
    with pytest.raises(ho.NotYet):
        ho.authoring(c, ev, since_block=since)
    got = wait(c, lambda: ho.authoring(c, ev, since_block=since))
    assert c.authors[got["authored"]] == K2.validator_address and got["finalized"] >= got["authored"]


def test_authoring_waits_while_the_new_node_is_offline_and_finality_stalls():
    c = FakeChain()
    ev = add(c)
    c.online.discard(K2.validator_address)
    with pytest.raises(ho.NotYet):
        wait(c, lambda: ho.authoring(c, ev, since_block=c.best_n), timeout=60)
    assert c.fin < c.best_n - 5          # two voters, one offline: finality stalls, as the plan warns


# ---- removing the old ones -------------------------------------------------------------------------

OLD_KEYS = {K1.validator_address: {"aura": K1.aura_public, "grandpa": K1.grandpa_public},
            K3.validator_address: {"aura": K3.aura_public, "grandpa": K3.grandpa_public}}


def test_remove_takes_the_old_validator_out_and_finality_goes_on_without_it():
    c = FakeChain()
    handed_over(c)
    ev = ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address], ask=yes, wait=gone_waiter(c, OLD_KEYS),
                              say=lambda s: None)
    assert list(ev["removed"]) == [K1.validator_address] and c.live["set"] == [K2.validator_address]
    assert c.voters == [K2.validator_address]          # the nodes use the new voters: safe to stop node 1
    c.online.discard(K1.validator_address)
    before = c.fin
    c.advance(20)
    assert c.fin > before and all(c.authors[n] == K2.validator_address for n in range(c.best_n - 5, c.best_n + 1))


def test_removed_waits_for_the_voter_change_to_be_final_not_just_in_the_best_block():
    """The hazard: the best block's state no longer lists the old voter, but the block that changes the
    voters is not final. Stopping the old node then stalls finality for good."""
    c = FakeChain()
    handed_over(c)
    c.submit(ho.Call("ValidatorSet", "remove_validator", {"who": K1.validator_address}, sudo=True),
             Keypair.create_from_uri(PHRASE + "//sudo"))
    while c.live["grandpa"] != [K2.validator_address]:        # up to the block that changes the voters
        c.advance(1)
    assert c.pending is not None and c.voters == [K1.validator_address, K2.validator_address]
    seen = {}
    with pytest.raises(ho.NotYet, match="still an authority at the finalized head|still a finality voter at the finalized head"):
        ho.removed(c, K1.validator_address, OLD_KEYS[K1.validator_address], seen=seen)
    assert seen == {}            # not even "gone at": the change block is not final yet
    # the state at the BEST block already says node 1 is no voter (what a best-block read would act on)
    assert K1.validator_address not in c.live["grandpa"] and c.fin < c.pending[0]
    # what the hazard would do: stop node 1 now — the change block can never be finalized
    stalled = copy.deepcopy(c)
    stalled.online.discard(K1.validator_address)
    stalled.advance(30)
    assert stalled.voters == [K1.validator_address, K2.validator_address] and stalled.fin < stalled.pending[0]
    # what arann does: keep node 1 until removed() says so
    got = wait(c, lambda: ho.removed(c, K1.validator_address, OLD_KEYS[K1.validator_address], seen=seen))
    assert c.voters == [K2.validator_address] and got["finalized"] > got["left_at"]


def test_remove_is_refused_before_the_new_validator_is_a_voter():
    c = FakeChain()
    gone = gone_waiter(c, OLD_KEYS)
    with pytest.raises(ChainError, match="not a validator yet"):
        ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address], ask=yes, wait=gone, say=lambda s: None)
    add(c)
    with pytest.raises(ChainError, match="not yet an authority and a finality voter"):
        ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address], ask=yes, wait=gone, say=lambda s: None)
    assert K1.validator_address in c.live["set"]


def test_remove_is_refused_while_finality_is_stalled():
    c = FakeChain()
    handed_over(c)
    c.online.discard(K1.validator_address)                  # the old laptop died in the window
    c.advance(10)
    with pytest.raises(ChainError, match="finality is .* behind"):
        ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address], ask=yes,
                             wait=gone_waiter(c, OLD_KEYS), say=lambda s: None)
    assert K1.validator_address in c.live["set"]


def test_remove_never_empties_the_set_and_asks_first():
    c = FakeChain()
    gone = gone_waiter(c, OLD_KEYS)
    with pytest.raises(ChainError, match="nothing to keep"):
        ho.remove_validators(c, phrase=PHRASE, keep=[], ask=yes, wait=gone, say=lambda s: None)
    handed_over(c)
    with pytest.raises(ho.Declined):
        ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address], ask=no, wait=gone, say=lambda s: None)
    assert K1.validator_address in c.live["set"]
    with pytest.raises(ChainError, match="not this chain's"):
        ho.remove_validators(c, phrase=OTHER, keep=[K2.validator_address], ask=yes, wait=gone, say=lambda s: None)


def test_two_old_validators_go_one_at_a_time_and_a_kill_resumes():
    c = FakeChain()
    handed_over(c, node=3)                 # a chain that already had validators 1 and 3 …
    handed_over(c, node=2)                 # … and the move brings node 2
    order = []
    inner = gone_waiter(c, OLD_KEYS)

    def gone(acct):
        order.append((acct, list(c.live["set"])))
        inner(acct)
    c.fail_after = len(c.calls) + 1
    with pytest.raises(ConnectionError):
        ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address], ask=yes, wait=gone, say=lambda s: None)
    assert c.live["set"] == [K3.validator_address, K2.validator_address]
    assert [a for a, _ in order] == [K1.validator_address]        # node 1 had fully left before node 3 was asked
    c.fail_after = None
    ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address], ask=yes, wait=gone, say=lambda s: None)
    assert c.live["set"] == [K2.validator_address] and c.voters == [K2.validator_address]


def test_already_handed_over_asks_nothing():
    c = FakeChain()
    handed_over(c)
    gone = gone_waiter(c, OLD_KEYS)
    ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address], ask=yes, wait=gone, say=lambda s: None)
    n = len(c.calls)
    ev = ho.remove_validators(c, phrase=PHRASE, keep=[K2.validator_address],
                              ask=lambda t: pytest.fail("nothing left to ask"), wait=gone, say=lambda s: None)
    assert ev["removed"] == {} and len(c.calls) == n


# ---- the ready check, and the RPC layer ------------------------------------------------------------

def _joined_node(tmp_path):
    import json
    import subprocess
    from pathlib import Path

    def run(argv, **_kw):
        base = Path(argv[argv.index("--base-path") + 1])
        sid = json.loads(Path(argv[argv.index("--chain") + 1]).read_text())["id"]
        (base / "chains" / sid / "network").mkdir(parents=True)
        (base / "chains" / sid / "network" / "secret_ed25519").write_bytes(os.urandom(32))
        return subprocess.CompletedProcess(argv, 0, "", "")
    spec = b'{"name": "x", "id": "x_chain", "genesis": {"raw": {"top": {}}}}'
    root = tmp_path / "chain"
    joinnode.prepare(node_bin=Path("/n"), root=root, spec_bytes=spec, genesis="0x" + "11" * 32, sudo=SUDO, run=run)
    return root


def test_new_node_ready_checks_record_keystore_role_and_sync(tmp_path):
    root = _joined_node(tmp_path)
    state = {"roles": ["Full"], "health": {"isSyncing": False, "peers": 1}}
    rpc = lambda url, m, p=None: state["roles"] if m == "system_nodeRoles" else state["health"]  # noqa: E731
    check = ho.new_node_ready(rpc_url="http://127.0.0.1:9945", rpc=rpc, chain_root=root, node=2)
    with pytest.raises(ChainError, match="not written for node 2"):
        check()
    joinnode.write_keystore(root, phrase=PHRASE, node=2, validators=[])
    with pytest.raises(ChainError, match="not running as a validator"):
        check()
    state["roles"] = ["Authority"]
    state["health"] = {"isSyncing": True, "peers": 1}
    with pytest.raises(ChainError, match="still syncing"):
        check()
    state["health"] = {"isSyncing": False, "peers": 1}
    assert check() == {"roles": ["Authority"], "peers": 1}
    with pytest.raises(ChainError, match="not written for node 3"):
        ho.new_node_ready(rpc_url="x", rpc=rpc, chain_root=root, node=3)()


def test_a_failed_inner_sudo_call_is_an_error():
    ok = [{"event": {"module_id": "Sudo", "event_id": "Sudid", "attributes": {"sudo_result": {"Ok": None}}}}]
    bad = [{"event": {"module_id": "Sudo", "event_id": "Sudid",
                      "attributes": {"sudo_result": {"Err": {"Module": {"index": 8, "error": "0x01000000"}}}}}}]
    assert ho.sudid_error(ok) is None
    assert "Module" in ho.sudid_error(bad)
    assert ho.sudid_error([]) is None


def test_grandpa_authorities_decode():
    a, b = "ab" * 32, "cd" * 32
    raw = "0x08" + a + (1).to_bytes(8, "little").hex() + b + (1).to_bytes(8, "little").hex()
    assert ho.decode_grandpa_authorities(raw) == ["0x" + a, "0x" + b]
    with pytest.raises(ChainError):
        ho.decode_grandpa_authorities("0x08" + a)


def test_wait_for_gives_up_at_the_deadline_and_passes_real_errors_through():
    t = {"now": 0.0}

    def never():
        raise ho.NotYet("not yet")
    with pytest.raises(ho.NotYet):
        ho.wait_for(never, timeout=10, every=3, sleep=lambda s: t.update(now=t["now"] + s), clock=lambda: t["now"])
    assert t["now"] >= 10

    def broken():
        raise ChainError("wrong chain")
    with pytest.raises(ChainError):
        ho.wait_for(broken, timeout=10, sleep=lambda s: pytest.fail("no waiting on a real error"))


def test_the_signers_are_the_words_keys():
    sudo, val, new = ho._signers(PHRASE, 2, SUDO)
    assert sudo.ss58_address == SUDO and val.ss58_address == K2.validator_address == new.account
    assert isinstance(val, Keypair) and new.aura == K2.aura_public
