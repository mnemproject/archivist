"""PQ4: the keyring escrow moves to a successor home whose key is granted v2 only (content.home_successor,
bootstrap.home_move). Over the faithful MetariumFake, with keys generated here. It lives in this suite because this
venv has substrate-interface: in the top-level `tests` suite these would skip."""
import json
import os
import sys

import pytest
import substrateinterface as sub

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(_REPO, "tests"))
from _metarium_fake import MetariumFake  # noqa: E402
from bootstrap import home_move as hm
from bootstrap.plan import default_config
from bootstrap.stack import build_stack
from content.escrow import (EscrowConfig, EscrowError, escrow_paths, home_grant_path, home_grant_yobj, open_keyring,
                            recovery_keypair_from_pq_seed, recovery_keypair_from_seed, seed_of)
from content.home_successor import (BOOK_SUCCESSOR_TYPE_DOC, PIN_PREFIX, PREDECESSOR_PATH, SUCCESSOR_PATH, SWITCH_PATH,
                                    NoSuccessor, SuccessorError, check_successor_home,
                                    pin_name, pinned_home, sole_v2_recipient, verify_record)
from content.keygrants import KEYGRANTS_YTYPE
from content.keyring import KeyRing

KP = sub.Keypair.create_from_mnemonic(sub.Keypair.generate_mnemonic(), ss58_format=42)
OTHER = sub.Keypair.create_from_mnemonic(sub.Keypair.generate_mnemonic(), ss58_format=42)
PQ = sub.Keypair.generate_mnemonic(words=24)
PQ2 = sub.Keypair.generate_mnemonic(words=24)
WHO = {"signer": KP, "pq_seed": PQ}


class Dep:
    """An archive founded before PQ4: escrow on, its home key granted v1 to the account words."""

    def __init__(self, tmp, escrow=None):
        self.tmp, self.chain = tmp, MetariumFake()
        self.ring = str(tmp / "dep-book-keyring.json")
        self.s = self.stack(content_key=bytes(32 * [3]), escrow=escrow)
        self.s.provision_principal(KP.ss58_address, governs=True, role="custodian", committed_at="t", sudo_signer=KP,
                                   addr_signer=KP)
        self.before = self.s.provision_book(KP.ss58_address, signer=KP)[1]
        self.old = hm.principal_home(self.s, KP.ss58_address)

    def stack(self, keyring=None, escrow=None, **kw):
        cfg = default_config("local", storage_dir=str(self.tmp / "store"), inventory_channel_id=1,
                             index_db_path=str(self.tmp / f"i{len(list(self.tmp.iterdir()))}.db"))
        if keyring is not None:
            kw["keyring"] = keyring
            cfg = default_config("local", storage_dir=str(self.tmp / "store"), index_db_path=cfg.index_db_path,
                                 inventory_book_uuid=self.old[1])
        return build_stack(cfg, chain_client=self.chain, keyring_paths=[self.ring],
                           escrow=EscrowConfig.from_signer(KP) if escrow is None else escrow, **kw)

    def service(self, **kw):
        """Another service: a fresh stack over the SAVED keyring."""
        return self.stack(KeyRing.load(self.ring), **kw)

    def move(self, link=True, save=True):
        home = hm.create_successor(self.s, **WHO)
        hm.adopt_successor(self.s, home, **WHO)
        if save or link:
            self.s.save_keyring(self.ring)
        if link:
            self.link(home)
        return home

    def link(self, home, stack=None):
        return hm.link_successor(stack or self.s, home, **WHO, saved_keyring=self.ring)

    def drop_link(self):
        """An ordinary writer anchoring the principal book without the link leaf."""
        book = self.s.open_book(self.old[1], self.old[0])
        book.load(self.chain.custodian_metadata[self.old[0]])
        book.unfile_records([SUCCESSOR_PATH])
        book.anchor(signer=KP, committed_at="t")

    def entries(self, home):
        return set(escrow_paths(hm.open_public(self.s, home).leaf_map()))


@pytest.fixture
def dep(tmp_path):
    return Dep(tmp_path)


def _pq_opens(dep, home):
    priv, pub = recovery_keypair_from_pq_seed(PQ)
    return open_keyring(hm.open_public(dep.s, home), home_book_uuid=home[1], recovery_private=priv,
                        recovery_public=pub)


def _words_open(dep):
    priv, pub = recovery_keypair_from_seed(seed_of(KP))
    return open_keyring(hm.open_public(dep.s, dep.old), home_book_uuid=dep.old[1], recovery_private=priv,
                        recovery_public=pub)


# ---- the point of it ---------------------------------------------------------------------------------------

def test_a_key_minted_after_reopens_from_the_pq_words_and_is_never_under_the_old_home(dep):
    old_entries = dep.entries(dep.old)
    home = dep.move()
    svc = dep.service()
    _cid, after, key = svc.provision_book(KP.ss58_address, signer=KP)
    assert not svc.escrow_pending
    got = _pq_opens(dep, home)
    assert got["keys"][after] == key and not got["failed"]
    assert dep.entries(dep.old) == old_entries and after not in old_entries


def test_a_key_minted_before_still_opens_both_ways(dep):
    home = dep.move()
    assert _words_open(dep)["keys"][dep.before] == dep.s.key_for(dep.before)
    got = _pq_opens(dep, home)["keys"]
    assert got[dep.before] == dep.s.key_for(dep.before) and got[dep.old[1]] == dep.s.key_for(dep.old[1])


def test_the_old_home_is_unchanged_but_for_the_link(dep):
    before = dict(hm.open_public(dep.s, dep.old).leaf_map())
    dep.move()
    after = dict(hm.open_public(dep.s, dep.old).leaf_map())
    assert {p for p in after if after[p] != before.get(p)} == {SUCCESSOR_PATH, "/.ytypes/book_successor.ytype"}
    assert set(before) <= set(after)


def test_the_new_home_key_is_granted_once_v2_and_the_account_words_do_not_open_it(dep):
    home = dep.move()
    leaf = json.loads(hm.open_public(dep.s, home).read_public(home_grant_path(home[1])))
    assert list(leaf["grants"]) == [recovery_keypair_from_pq_seed(PQ)[1].hex()]
    assert set(leaf["schemes"].values()) == {"x25519+ml-kem-1024/v2"}
    priv, pub = recovery_keypair_from_seed(seed_of(KP))
    with pytest.raises(EscrowError):
        open_keyring(hm.open_public(dep.s, home), home_book_uuid=home[1], recovery_private=priv, recovery_public=pub)


# ---- the new home key never reaches the old home -----------------------------------------------------------

def _old_code_candidates(s, home_bk):
    """`Stack._escrow_candidates` as every deployed service runs it today, before PQ4."""
    from content.book_id import book_uuid
    g = s.mnembook.genesis_hash()
    on_chain = {book_uuid(g, c) for c in range(1, int(s.mnembook.total_channels()) + 1)}
    return [b for b in s.keyring.book_uuids() if b in on_chain and b != home_bk]


def test_a_service_on_old_code_cannot_pick_up_the_new_home_key(dep):
    home = dep.move()
    ring = KeyRing.load(dep.ring)
    assert pin_name(home[1]) in ring.book_uuids() and home[1] not in ring.book_uuids()
    svc = dep.service()
    assert home[1] not in _old_code_candidates(svc, dep.old[1])
    assert not any(PIN_PREFIX in b for b in _old_code_candidates(svc, dep.old[1]))


def test_adopting_refuses_a_keyring_that_holds_the_new_home_under_its_bare_uuid(dep):
    home = hm.create_successor(dep.s, **WHO)
    dep.s.keyring.set(home[1], bytes(32))
    with pytest.raises(hm.HomeMoveError, match="ordinary book key"):
        hm.adopt_successor(dep.s, home, **WHO)


def test_the_new_home_key_is_not_deliverable_and_not_reminted(dep):
    """Every delivery takes the key from `key_for(<book uuid>)`. A founding ring answers an unknown book with its
    default, a per-book ring raises; neither ever gives the home key."""
    home = dep.move()
    ring = KeyRing.load(dep.ring)
    assert ring.key_for(home[1]) != ring.key_for(pin_name(home[1]))
    with pytest.raises(KeyError):
        KeyRing({b: ring.key_for(b) for b in ring.book_uuids()}).key_for(home[1])
    with pytest.raises(ValueError, match="never re-minted"):
        dep.s.mint_book_key(home[1])
    assert dep.s.escrow_home_book() == dep.old[1]           # what the delivery guards protect: the retired home


# ---- fail closed: never back to the old home ----------------------------------------------------------------

def test_a_service_with_a_keyring_from_before_the_move_refuses_to_escrow_and_heals(dep):
    stale = dep.service()
    stale.keyring_paths = []                                   # a hosted service: its ring is a copy from boot
    old_entries = dep.entries(dep.old)
    home, held = dep.move(), stale.keyring.book_uuids()
    channels = dep.chain._cid
    with pytest.raises(SuccessorError, match="for a successor"):
        stale.provision_book(KP.ss58_address, signer=KP)
    assert dep.chain._cid == channels and stale.keyring.book_uuids() == held      # no channel, and no key
    assert dep.entries(dep.old) == old_entries
    stale.keyring_source = lambda: KeyRing.load(dep.ring)     # a hosted service that can read what is saved now
    _cid, bk, key = stale.provision_book(KP.ss58_address, signer=KP)
    assert _pq_opens(dep, home)["keys"][bk] == key and dep.entries(dep.old) == old_entries


def test_a_service_sharing_the_keyring_file_picks_the_pin_up_at_its_next_mint(dep):
    running = dep.service()
    home = dep.move()
    _cid, bk, _key = running.provision_book(KP.ss58_address, signer=KP)
    assert not running.escrow_pending and bk in dep.entries(home) and bk not in dep.entries(dep.old)


def test_a_dropped_link_does_not_send_a_pinned_service_back(dep):
    home = dep.move()
    dep.drop_link()
    assert hm.filed_link(dep.s, KP.ss58_address) is None
    assert hm.linked_successor(dep.s, KP.ss58_address)["successor_book_uuid"] == home[1]    # found by its own copy
    svc = dep.service()
    _c, bk, _k = svc.provision_book(KP.ss58_address, signer=KP)
    assert bk in dep.entries(home) and bk not in dep.entries(dep.old)


def test_an_unusable_pinned_home_is_never_replaced_by_the_old_one(dep):
    dep.move()
    ring = KeyRing.load(dep.ring)
    ring._keys = {k: v for k, v in ring._keys.items() if not k.startswith(PIN_PREFIX)}
    ring.set(pin_name("00000000-0000-5000-8000-000000000000"), bytes(32))
    old_entries = dep.entries(dep.old)
    svc = dep.stack(ring)
    svc.keyring_paths = []
    with pytest.raises(SuccessorError, match="for a successor"):
        svc.provision_book(KP.ss58_address, signer=KP)
    assert dep.entries(dep.old) == old_entries


def test_two_pins_or_a_malformed_pin_refuse():
    a, b = "0" * 8 + "-0000-5000-8000-" + "0" * 12, "1" * 8 + "-0000-5000-8000-" + "0" * 12
    assert pinned_home(KeyRing({a: bytes(32)})) is None
    assert pinned_home(KeyRing({pin_name(a): bytes(32)})) == a
    with pytest.raises(SuccessorError, match="2 escrow homes"):
        pinned_home(KeyRing({pin_name(a): bytes(32), pin_name(b): bytes(32)}))
    with pytest.raises(SuccessorError, match="does not name"):
        pinned_home(KeyRing({PIN_PREFIX + "nope": bytes(32)}))
    with pytest.raises(ValueError):
        pin_name("NOT-A-UUID")


def _tamper(dep, home, path, yobj, ytype=KEYGRANTS_YTYPE):
    key = dep.s.escrow_home_key(home[1])
    book = dep.s.open_book(home[1], home[0], key=key)
    book.load(dep.chain.custodian_metadata[home[0]])
    book.file_record(yobj, path, signer=KP, ytype=ytype, public=True)
    book.anchor(signer=KP, committed_at="t")


@pytest.mark.parametrize("what", ["v1 beside", "v1 only", "mislabelled v1", "other v2", "second leaf"])
def test_a_successor_with_any_other_way_in_is_refused(dep, what):
    home = dep.move()
    key = dep.s.escrow_home_key(home[1])
    path = home_grant_path(home[1])
    leaf = json.loads(hm.open_public(dep.s, home).read_public(path))
    _p, acct = recovery_keypair_from_seed(seed_of(KP))
    v1 = home_grant_yobj(home[1], key, acct)
    if what == "v1 beside":
        leaf["grants"].update(v1["grants"])
    elif what == "v1 only":
        leaf = v1
    elif what == "mislabelled v1":
        r = recovery_keypair_from_pq_seed(PQ)[1]
        leaf = dict(home_grant_yobj(home[1], key, r), schemes={r.hex(): "x25519+ml-kem-1024/v2"})
    elif what == "other v2":
        leaf = EscrowConfig.from_pq_seed(KP, PQ2).home_grant_yobj(home[1], key)
    else:
        path = f"/keyring/self/{dep.before}.yobj"
        leaf = dict(v1, book_uuid=dep.before)
    _tamper(dep, home, path, leaf)
    with pytest.raises(SuccessorError):
        dep.service().plan_escrow(home)


def test_the_sole_recipient_rule_does_not_depend_on_the_leafs_order():
    bk, key = "0" * 8 + "-0000-5000-8000-" + "0" * 12, bytes(32)
    good = EscrowConfig.from_pq_seed(KP, PQ).home_grant_yobj(bk, key)
    path, (r,) = home_grant_path(bk), good["grants"]
    read = lambda leaf: (lambda _p: json.dumps(leaf).encode())  # noqa: E731
    assert sole_v2_recipient([path], read(good), bk) == r
    v1 = home_grant_yobj(bk, key, recovery_keypair_from_seed(seed_of(KP))[1])["grants"]
    for bad in (dict(good, grants={**good["grants"], **v1}), dict(good, grants={**v1, **good["grants"]}),
                {k: v for k, v in good.items() if k != "schemes"}, dict(good, schemes={r: "x25519/v1"}),
                dict(good, grants={}), dict(good, book_uuid="x"), dict(good, ytype="/ytypes/other/")):
        with pytest.raises(SuccessorError):
            sole_v2_recipient([path], read(bad), bk)


def test_a_second_writer_on_the_successor_stops_the_escrow(dep):
    home = dep.move()
    dep.chain.actants[home[0]].add(OTHER.ss58_address)
    svc = dep.service()
    held = svc.keyring.book_uuids()
    with pytest.raises(SuccessorError, match="custodian only"):
        svc.provision_book(KP.ss58_address, signer=KP)
    assert svc.keyring.book_uuids() == held


def test_a_plan_never_adds_a_recipient_and_apply_refuses_one(dep):
    home = dep.move()
    svc = dep.service()                                        # an account-words config, as a service has today
    base, want = svc.plan_escrow(home)
    assert not want
    v1 = home_grant_yobj(home[1], svc.escrow_home_key(home[1]), recovery_keypair_from_seed(seed_of(KP))[1])
    with pytest.raises(ValueError, match="one recipient"):
        svc.apply_escrow(home, base, {home_grant_path(home[1]): (v1, KEYGRANTS_YTYPE, home[1])})
    assert not dep.service(escrow=EscrowConfig.from_pq_seed(KP, PQ)).plan_escrow(home)[1]
    with pytest.raises(SuccessorError, match="PQ seed"):
        dep.service(escrow=EscrowConfig.from_pq_seed(KP, PQ2)).plan_escrow(home)


def test_a_dropped_link_does_not_send_an_unpinned_service_back(dep):
    """The link is a leaf any writer of the principal book can drop; the marker is not."""
    stale = dep.service()
    stale.keyring_paths = []
    home = dep.move()
    dep.drop_link()
    old = dep.entries(dep.old)
    with pytest.raises(SuccessorError, match="for a successor"):
        stale.provision_book(KP.ss58_address, signer=KP)
    assert dep.entries(dep.old) == old
    assert dep.link(home) is True and hm.filed_link(dep.s, KP.ss58_address)       # and running the switch again heals


def test_a_link_overwritten_after_the_move_is_not_believed(dep):
    home = dep.move()
    fake = dict(hm.filed_link(dep.s, KP.ss58_address), successor_channel=dep.old[0])
    book = dep.s.open_book(dep.old[1], dep.old[0])
    book.load(dep.chain.custodian_metadata[dep.old[0]])
    book.file_record(fake, SUCCESSOR_PATH, signer=KP, ytype=fake["ytype"], public=True)
    book.anchor(signer=KP, committed_at="t")
    assert hm.filed_link(dep.s, KP.ss58_address) is None
    assert hm.linked_successor(dep.s, KP.ss58_address)["successor_channel"] == home[0]


def test_a_pinned_stack_refuses_every_other_home(dep):
    dep.move()
    svc = dep.service()
    base = dep.chain.custodian_metadata[dep.old[0]]
    with pytest.raises(SuccessorError, match="this keyring's escrow home is"):
        svc.plan_escrow(dep.old)
    want = {"/x": ({}, "/ytypes/escrowed_key/", dep.before)}
    with pytest.raises(SuccessorError, match="this keyring's escrow home is"):
        svc.apply_escrow(dep.old, base, want)


def test_a_writer_who_is_not_the_custodian_cannot_stop_the_escrow_with_a_leaf(dep):
    """Junk, or the custodian's own signed record copied from a prepared successor: with no marker, neither counts."""
    home = hm.create_successor(dep.s, **WHO)
    real = json.loads(hm.open_public(dep.s, home).read_public(PREDECESSOR_PATH))
    for leaf in (dict(real, custodian="x"), real):
        book = dep.s.open_book(dep.old[1], dep.old[0])
        book.load(dep.chain.custodian_metadata[dep.old[0]])
        book.define_type(BOOK_SUCCESSOR_TYPE_DOC, signer=KP)
        book.file_record(leaf, SUCCESSOR_PATH, signer=KP, ytype=leaf["ytype"], public=True)
        book.anchor(signer=KP, committed_at="t")
        svc = dep.service()
        svc.provision_book(KP.ss58_address, signer=KP)
        assert not svc.escrow_pending and hm.linked_successor(svc, KP.ss58_address) is None


def test_another_chains_pin_is_not_this_chains(dep):
    elsewhere = "9" * 8 + "-0000-5000-8000-" + "0" * 12
    ring = KeyRing.load(dep.ring)
    ring.set(pin_name(elsewhere), bytes(32))
    svc = dep.stack(ring)
    svc.keyring_paths = []
    _c, bk, _k = svc.provision_book(KP.ss58_address, signer=KP)
    assert not svc.escrow_pending and bk in dep.entries(dep.old)
    home = dep.move()
    ring = KeyRing.load(dep.ring)
    ring.set(pin_name(elsewhere), bytes(32))
    assert dep.stack(ring).pinned_escrow_home() == home[1]


def test_two_pins_refuse_before_a_channel_is_made(dep):
    dep.move()
    ring = KeyRing.load(dep.ring)
    ring.set(pin_name(dep.before), bytes(32))
    svc, channels = dep.stack(ring), dep.chain._cid
    with pytest.raises(SuccessorError, match="2 escrow homes"):
        svc.provision_book(KP.ss58_address, signer=KP)
    assert dep.chain._cid == channels


# ---- the signed record --------------------------------------------------------------------------------------

def _rec(dep, home):
    return json.loads(hm.open_public(dep.s, home).read_public(PREDECESSOR_PATH))


def test_the_record_verifies_and_every_signed_field_is_bound(dep):
    from content import pqkeys
    from mnem_core.pq_seed import pq_mini_secret
    home = dep.move()
    rec = _rec(dep, home)
    known = {"genesis": dep.s.mnembook.genesis_hash(), "custodian": KP.ss58_address, "predecessor": dep.old}
    pub = pqkeys.derive_signing_keypair(pq_mini_secret(PQ))[1]
    assert verify_record(rec, **known, successor=home, pq_public=pub) == rec
    for field, value in (("home_grant_recipient", "00" * 32), ("created_at", "x"), ("successor_channel", 99),
                         ("successor_book_uuid", dep.before)):
        with pytest.raises(SuccessorError, match="not signed"):
            verify_record(dict(rec, **{field: value}), **known)
    for field in ("genesis", "custodian", "predecessor_channel", "predecessor_book_uuid", "reason"):
        with pytest.raises(SuccessorError, match=field):
            verify_record(dict(rec, **{field: "x"}), **known)
    with pytest.raises(SuccessorError, match="successor_channel"):
        verify_record(rec, **known, successor=(99, home[1]))
    with pytest.raises(SuccessorError, match="ML-DSA-87 signature"):
        verify_record(dict(rec, ml_dsa_87_signature="00" * 4627), **known)
    with pytest.raises(SuccessorError, match="no readable"):
        verify_record({k: v for k, v in rec.items() if k != "ml_dsa_87_signature"}, **known)
    with pytest.raises(SuccessorError, match="not the custodian's"):
        verify_record(rec, **known, pq_public=pqkeys.derive_signing_keypair(pq_mini_secret(PQ2))[1])


def test_a_grant_the_custodian_did_not_sign_for_is_refused(dep):
    """What a minting service without the PQ words relies on: the record names the recipient."""
    home = dep.move()
    leaf = EscrowConfig.from_pq_seed(KP, PQ2).home_grant_yobj(home[1], dep.s.escrow_home_key(home[1]))
    _tamper(dep, home, home_grant_path(home[1]), leaf)
    with pytest.raises(SuccessorError, match="did not sign for"):
        check_successor_home(hm.open_public(dep.s, home), genesis=dep.s.mnembook.genesis_hash(),
                             custodian=KP.ss58_address, predecessor=dep.old, successor=home,
                             actants=[KP.ss58_address])


# ---- the move: resumable, and nothing switched until the link ------------------------------------------------

def test_before_the_link_other_services_are_untouched(dep):
    home = dep.move(link=False, save=False)
    svc = dep.service()
    _c, bk, _k = svc.provision_book(KP.ss58_address, signer=KP)
    assert not svc.escrow_pending and bk in dep.entries(dep.old) and bk not in dep.entries(home)


def test_an_interrupted_move_resumes_from_the_chain_and_the_pq_words(dep):
    home = hm.create_successor(dep.s, **WHO)
    fresh = dep.service()                                      # the process that held the new key is gone
    assert pinned_home(fresh.keyring) is None
    (rec,) = hm.prepared_successors(fresh, KP.ss58_address)
    assert (rec["successor_channel"], rec["successor_book_uuid"]) == home
    with pytest.raises(hm.HomeMoveError, match="already has"):
        hm.create_successor(fresh, **WHO)
    assert dep.before in hm.adopt_successor(fresh, home, **WHO)
    fresh.save_keyring(dep.ring)
    assert dep.link(home, fresh) is True and dep.link(home, fresh) is False
    assert hm.adopt_successor(fresh, home, **WHO) == []


def test_the_link_is_not_filed_unless_every_key_reopens(dep):
    home = hm.create_successor(dep.s, **WHO)                   # nothing adopted: the successor holds no book key
    with pytest.raises(hm.HomeMoveError, match="not switched"):
        dep.link(home)
    assert hm.linked_successor(dep.s, KP.ss58_address) is None


def test_a_keyring_with_a_dead_key_is_refused_and_leaves_no_pin(dep):
    home = hm.create_successor(dep.s, **WHO)
    root = dep.chain.custodian_metadata[home[0]]
    ring = KeyRing.load(dep.ring)
    ring.set(dep.before, bytes(32 * [9]))
    s = dep.stack(ring)
    with pytest.raises(hm.HomeMoveError, match="do not open to the keyring's key"):
        hm.adopt_successor(s, home, **WHO)
    assert dep.chain.custodian_metadata[home[0]] == root and pinned_home(ring) is None


def test_a_book_only_the_old_home_knows_is_carried_over(dep):
    ring = KeyRing.load(dep.ring)
    ring._keys.pop(dep.before)                                 # copied before that book was minted
    s = dep.stack(ring)
    home = hm.create_successor(s, **WHO)
    hm.adopt_successor(s, home, **WHO)
    assert _pq_opens(dep, home)["keys"][dep.before] == dep.s.key_for(dep.before) == s.key_for(dep.before)


def test_a_book_the_old_home_got_after_adopting_stops_the_switch(dep):
    home = hm.create_successor(dep.s, **WHO)
    s = dep.service()
    s.keyring_paths = []
    hm.adopt_successor(s, home, **WHO)
    s.save_keyring(dep.ring)
    other = dep.stack(KeyRing({b: k for b, k in KeyRing.load(dep.ring)._keys.items() if not b.startswith(PIN_PREFIX)}))
    other.keyring_paths = []
    other.provision_book(KP.ss58_address, signer=KP)
    with pytest.raises(hm.HomeMoveError, match="not switched"):
        dep.link(home, s)


def test_the_switch_needs_the_saved_pin(dep):
    home = hm.create_successor(dep.s, **WHO)
    ring = KeyRing.load(dep.ring)
    hm.adopt_successor(dep.s, home, **WHO)
    path = str(dep.tmp / "unsaved-book-keyring.json")
    ring.save(path)
    with pytest.raises(hm.HomeMoveError, match="save the keyring first"):
        hm.link_successor(dep.s, home, **WHO, saved_keyring=path)
    assert not hm.escrow_moved(dep.s, dep.old)


def test_a_failed_adopt_takes_the_pin_back_out(dep, monkeypatch):
    home = hm.create_successor(dep.s, **WHO)
    monkeypatch.setattr(type(dep.s), "apply_escrow", lambda *a, **k: (_ for _ in ()).throw(OSError("store")))
    with pytest.raises(OSError):
        hm.adopt_successor(dep.s, home, **WHO)
    assert pinned_home(dep.s.keyring) is None


def test_a_principal_channel_that_takes_no_marker_is_refused_first(dep):
    dep.chain.commit_policy[dep.old[0]] = {"granularity": "Content", "authorized_committer": None,
                                           "max_anchor_lag": None}
    channels = dep.chain._cid
    with pytest.raises(hm.HomeMoveError, match="no standalone arikuris"):
        hm.create_successor(dep.s, **WHO)
    assert dep.chain._cid == channels


def test_a_deleted_marker_is_refused_before_a_channel_is_made(dep, monkeypatch):
    from content.home_successor import moved_marker_kuri
    kuri = moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1])
    real = type(dep.s.mnembook).list_arikuris
    monkeypatch.setattr(type(dep.s.mnembook), "list_arikuris",
                        lambda m, c, include_deleted=False: real(m, c) + ([kuri] if include_deleted else []))
    channels = dep.chain._cid
    with pytest.raises(hm.HomeMoveError, match="once put on the principal channel"):
        hm.create_successor(dep.s, **WHO)
    assert dep.chain._cid == channels


def _re_keyed(dep, home):
    """A book from before the move gets a new key, filed by a current service. Returns (its new key, the old ring)."""
    from content.escrow import ESCROWED_KEY_YTYPE, escrow_key_yobj, escrow_leaf_path
    old_ring, svc, new = KeyRing.load(dep.ring), dep.service(), bytes(32 * [7])
    old_ring._keys = {b: k for b, k in old_ring._keys.items() if not b.startswith(PIN_PREFIX)}
    svc.keyring._keys[dep.before] = new
    y = escrow_key_yobj(dep.before, new, home_book_uuid=home[1], home_key=svc.escrow_home_key(home[1]))
    svc.apply_escrow(home, dep.chain.custodian_metadata[home[0]],
                     {escrow_leaf_path(dep.before): (y, ESCROWED_KEY_YTYPE, dep.before)})
    return new, old_ring


def test_an_old_backup_never_buries_the_successors_key(dep):
    home = dep.move()
    new, backup = _re_keyed(dep, home)
    with pytest.raises(hm.HomeMoveError, match="may be an old copy"):
        hm.adopt_successor(dep.stack(backup), home, **WHO)
    assert _pq_opens(dep, home)["keys"][dep.before] == new and pinned_home(backup) is None


def test_a_missing_key_comes_from_the_successor_first(dep):
    home = dep.move()
    new, backup = _re_keyed(dep, home)
    _c, later, key = dep.service().provision_book(KP.ss58_address, signer=KP)
    backup._keys.pop(dep.before)
    hm.adopt_successor(dep.stack(backup), home, **WHO)
    assert backup.key_for(dep.before) == new and backup.key_for(later) == key
    assert _pq_opens(dep, home)["keys"][dep.before] == new


def test_a_successor_whose_key_leaked_to_the_old_home_is_refused(dep):
    home = hm.create_successor(dep.s, **WHO)
    key = hm.open_successor(dep.s, home, **WHO)
    ring = KeyRing.load(dep.ring)
    ring.set(home[1], key)                                     # as an operator's own keyring rebuild might
    leak = dep.stack(ring)
    leak.keyring_paths = []
    leak.provision_book(KP.ss58_address, signer=KP)
    assert home[1] in dep.entries(dep.old)
    s = dep.service()
    s.keyring_paths = []
    with pytest.raises(hm.HomeMoveError, match="exposed and must not be used"):
        hm.adopt_successor(s, home, **WHO)


def _file_raw(dep, path, record):
    from content.escrow import ESCROWED_KEY_TYPE_DOC
    book = dep.s.open_book(dep.old[1], dep.old[0])
    book.load(dep.chain.custodian_metadata[dep.old[0]])
    book.define_type(ESCROWED_KEY_TYPE_DOC, signer=KP)
    book.file_record(record, path, signer=KP, ytype=record["ytype"], public=True)
    book.anchor(signer=KP, committed_at="t")


def test_junk_named_after_the_successor_is_called_junk_and_unfiled(dep):
    from content.escrow import escrow_key_yobj, escrow_leaf_path
    home = hm.create_successor(dep.s, **WHO)
    path = escrow_leaf_path(home[1])
    _file_raw(dep, path, escrow_key_yobj(home[1], bytes(32), home_book_uuid=dep.old[1], home_key=bytes(32)))
    with pytest.raises(hm.HomeMoveError, match="filed junk there"):
        hm.adopt_successor(dep.s, home, **WHO)
    book = dep.s.open_book(dep.old[1], dep.old[0])
    book.load(dep.chain.custodian_metadata[dep.old[0]])
    book.unfile_records([path])
    book.anchor(signer=KP, committed_at="t")
    hm.adopt_successor(dep.s, home, **WHO)


def test_a_home_key_that_leaks_after_adopting_stops_the_switch(dep):
    from content.escrow import escrow_key_yobj, escrow_leaf_path
    home = dep.move(link=False)
    _file_raw(dep, escrow_leaf_path(home[1]), escrow_key_yobj(
        home[1], dep.s.escrow_home_key(home[1]), home_book_uuid=dep.old[1], home_key=dep.s.key_for(dep.old[1])))
    with pytest.raises(hm.HomeMoveError, match="exposed and must not be used"):
        dep.link(home)
    assert not hm.escrow_moved(dep.s, dep.old)


def test_a_key_filed_in_the_old_home_during_the_switch_is_not_called_done(dep, monkeypatch):
    home = dep.move(link=False)
    other = dep.stack(KeyRing({b: k for b, k in KeyRing.load(dep.ring)._keys.items() if not b.startswith(PIN_PREFIX)}))
    other.keyring_paths, real, minted = [], dep.s.mnembook.add_arikuri, []
    from content.home_successor import moved_marker_kuri
    marker = moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1])

    def add(kuri, *a, **k):
        if kuri == marker and not minted:
            minted.append(other.provision_book(KP.ss58_address, signer=KP)[1])
        return real(kuri, *a, **k)
    monkeypatch.setattr(dep.s.mnembook, "add_arikuri", add)
    with pytest.raises(hm.HomeMoveError, match="Run the move again"):
        dep.link(home)
    assert not other.escrow_pending
    s = dep.service()
    hm.adopt_successor(s, home, **WHO)
    s.save_keyring(dep.ring)
    dep.link(home, s)
    assert _pq_opens(dep, home)["keys"][minted[0]] == other.key_for(minted[0])


def test_a_dead_key_for_a_book_only_the_old_home_names_is_not_filed(dep):
    from content.escrow import escrow_key_yobj, escrow_leaf_path
    home = dep.move()
    s = dep.service()
    s.keyring_paths = []
    cfg, s.escrow = s.escrow, False                            # a key nobody filed
    _c, bk, _dead = s.provision_book(KP.ss58_address, signer=KP)
    s.escrow = cfg
    _file_raw(dep, escrow_leaf_path(bk), escrow_key_yobj(bk, bytes(32 * [5]), home_book_uuid=dep.old[1],
                                                         home_key=s.key_for(dep.old[1])))
    with pytest.raises(hm.HomeMoveError, match="never filed"):
        hm.adopt_successor(s, home, **WHO)


def test_a_move_interrupted_under_a_false_marker_resumes(dep):
    from content.home_successor import moved_marker_kuri
    dep.s.mnembook.add_arikuri(moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1]), dep.old[0], signer=KP)
    home = hm.create_successor(dep.s, **WHO)                   # and the process dies here
    s = dep.service()
    assert hm.linked_successor(s, KP.ss58_address)["successor_book_uuid"] == home[1]
    assert not hm.switched(s, home, dep.old)
    hm.adopt_successor(s, home, **WHO)
    s.save_keyring(dep.ring)
    assert dep.link(home, s) is True and dep.link(home, s) is False


def test_a_switch_during_a_filing_makes_no_key(dep, monkeypatch):
    from content.databook import Databook
    from content.home_successor import moved_marker_kuri
    svc, real = dep.service(), Databook.anchor
    svc.keyring_paths = []
    marker = moved_marker_kuri(svc.mnembook.genesis_hash(), dep.old[1])

    def anchor(book, *a, **k):          # checked already; the switch lands just before the anchor
        if book.channel_id == dep.old[0]:
            svc.mnembook.add_arikuri(marker, dep.old[0], signer=KP, idempotent=True)
        return real(book, *a, **k)
    monkeypatch.setattr(Databook, "anchor", anchor)
    held = svc.keyring.book_uuids()
    with pytest.raises(SuccessorError, match="for a successor"):
        svc.provision_book(KP.ss58_address, signer=KP)
    assert svc.keyring.book_uuids() == held                    # what the old home got is a key nobody has


def test_a_switch_interrupted_before_the_marker_records_the_root_again(dep, monkeypatch):
    from content.home_successor import moved_marker_kuri
    home = dep.move(link=False)
    with monkeypatch.context() as mp:
        real, marker = dep.s.mnembook.add_arikuri, moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1])

        def add(kuri, *a, **k):
            if kuri == marker:
                raise OSError("rpc")
            return real(kuri, *a, **k)
        mp.setattr(dep.s.mnembook, "add_arikuri", add)
        with pytest.raises(OSError):
            dep.link(home)
    assert hm.open_public(dep.s, home).has_path(SWITCH_PATH) and not hm.escrow_moved(dep.s, dep.old)
    other = dep.stack(KeyRing({b: k for b, k in KeyRing.load(dep.ring)._keys.items() if not b.startswith(PIN_PREFIX)}))
    other.keyring_paths = []
    other.provision_book(KP.ss58_address, signer=KP)           # legitimate: the escrow has not moved yet
    hm.adopt_successor(dep.s, home, **WHO)
    dep.s.save_keyring(dep.ring)
    dep.link(home)
    assert hm.escrowed_since_the_switch(dep.s, home, dep.old) == []


def test_two_successors_and_a_dropped_link_are_settled(dep, monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(hm, "prepared_successors", lambda *a, **k: [])
        spare = hm.create_successor(dep.s, **WHO)
        home = dep.move()
    dep.drop_link()
    assert hm.linked_successor(dep.service(), KP.ss58_address)["successor_book_uuid"] == home[1] != spare[1]
    ring = KeyRing.load(dep.ring)
    ring._keys = {b: k for b, k in ring._keys.items() if not b.startswith(PIN_PREFIX)}
    assert hm.linked_successor(dep.stack(ring), KP.ss58_address)["successor_book_uuid"] == home[1]   # it has the record
    ring.set(pin_name(spare[1]), bytes(32))                    # and a keyring that pins the spare does not change that
    assert hm.linked_successor(dep.stack(ring), KP.ss58_address)["successor_book_uuid"] == home[1]
    monkeypatch.setattr(hm, "switched", lambda *a: False)      # neither recorded a switch: the pin chooses
    assert hm.linked_successor(dep.stack(ring), KP.ss58_address)["successor_book_uuid"] == spare[1]
    ring._keys.pop(pin_name(spare[1]))
    with pytest.raises(SuccessorError, match="more than one"):
        hm.linked_successor(dep.stack(ring), KP.ss58_address)


def test_a_false_marker_stops_the_escrow_and_says_so(dep):
    from content.home_successor import moved_marker_kuri
    dep.s.mnembook.add_arikuri(moved_marker_kuri(dep.s.mnembook.genesis_hash(), dep.old[1]), dep.old[0], signer=KP)
    svc = dep.service()
    with pytest.raises(SuccessorError, match="for a successor"):
        svc.provision_book(KP.ss58_address, signer=KP)
    with pytest.raises(NoSuccessor, match="never moved"):
        hm.linked_successor(svc, KP.ss58_address)
    home = dep.move()                                          # the way out: the move makes the marker true
    svc = dep.service()
    svc.provision_book(KP.ss58_address, signer=KP)
    assert not svc.escrow_pending and hm.switched(dep.s, home, dep.old)


def test_wrong_words_are_refused(dep):
    with pytest.raises(ValueError):
        hm.create_successor(dep.s, signer=KP, pq_seed=seed_of(KP))        # the account's own seed
    channels = dep.s.mnembook.total_channels()
    home = hm.create_successor(dep.s, **WHO)
    assert dep.s.mnembook.total_channels() == channels + 1
    with pytest.raises(SuccessorError):
        hm.open_successor(dep.s, home, signer=KP, pq_seed=PQ2)


def test_an_empty_channel_from_an_interrupted_run_can_be_reused_and_a_used_one_cannot(dep):
    cid, _bk = dep.s.create_book(KP.ss58_address, signer=KP)
    for used in (dep.old[0], dep.s.mnembook.channel_for_book(dep.before)):
        with pytest.raises(hm.HomeMoveError, match="not an empty"):
            hm.create_successor(dep.s, **WHO, channel=used)
    assert hm.create_successor(dep.s, **WHO, channel=cid)[0] == cid


def test_no_key_is_made_on_a_channel_someone_else_can_write(dep):
    cid, _bk = dep.s.create_book(KP.ss58_address, signer=KP)
    dep.chain.actants[cid].add(OTHER.ss58_address)
    with pytest.raises(hm.HomeMoveError, match="no key was made"):
        hm.create_successor(dep.s, **WHO, channel=cid)
    assert not dep.s.mnembook.channel_custodian_metadata(cid)


def test_a_home_key_that_does_not_reopen_from_the_pq_words_stops_the_move(dep, monkeypatch):
    monkeypatch.setattr(hm, "open_successor", lambda *a, **k: bytes(32))
    with pytest.raises(hm.HomeMoveError, match="did not reopen"):
        hm.create_successor(dep.s, **WHO)
    assert pinned_home(dep.s.keyring) is None and hm.linked_successor(dep.s, KP.ss58_address) is None


def test_no_new_key_bytes_reach_the_store_in_clear(dep):
    home = dep.move()
    key = dep.s.escrow_home_key(home[1])
    for f in (dep.tmp / "store").rglob("*"):
        if f.is_file():
            data = f.read_bytes()
            assert key not in data and key.hex().encode() not in data


def _native(tmp_path):
    return Dep(tmp_path, escrow=EscrowConfig.from_pq_seed(KP, PQ))


def _file(dep, home, path, yobj=None, key=None):
    """File (or, without `yobj`, remove) one public leaf of a home, as a writer with its key could."""
    from content.keygrants import KEYGRANTS_TYPE_DOC
    book = dep.s.open_book(home[1], home[0], key=key or dep.s.escrow_home_key(home[1]))
    book.load(dep.chain.custodian_metadata[home[0]])
    if yobj is None:
        book.unfile_records([path])
    else:
        book.define_type(KEYGRANTS_TYPE_DOC, signer=KP)
        book.file_record(yobj, path, signer=KP, ytype=KEYGRANTS_YTYPE, public=True)
    book.anchor(signer=KP, committed_at="t")


def _classical(dep, home):
    return home_grant_yobj(home[1], dep.s.escrow_home_key(home[1]), recovery_keypair_from_seed(seed_of(KP))[1])


def _live(dep, home, path):
    return json.loads(hm.open_public(dep.s, home).read_public(path))


def test_an_archive_founded_post_quantum_is_ready_and_stays_so(tmp_path):
    dep = _native(tmp_path)
    assert hm.home_not_post_quantum(dep.s) is None
    dep.s.provision_book(KP.ss58_address, signer=KP)
    assert hm.home_not_post_quantum(dep.s) is None


def test_an_archive_is_post_quantum_at_home_only_after_the_move(dep):
    assert "sealed the classical way" in hm.home_not_post_quantum(dep.s)
    dep.move()
    dep.s.provision_book(KP.ss58_address, signer=KP)
    assert hm.home_not_post_quantum(dep.s) is None


@pytest.mark.parametrize("where", ["/keyring/{}.yobj", "/keyring/self/old.yobj", "/keyring/deep/er/x.yobj", "/keyring/self/{}.yobj"])
def test_a_classical_grant_of_the_home_key_counts_wherever_it_is_and_after_it_is_gone(tmp_path, where):
    dep = _native(tmp_path)
    path = where.format(dep.old[1])
    good = _live(dep, dep.old, path) if path == home_grant_path(dep.old[1]) else None
    _file(dep, dep.old, path, _classical(dep, dep.old))
    assert "sealed the classical way" in hm.home_not_post_quantum(dep.s)
    _file(dep, dep.old, path, good)
    assert "sealed the classical way" in hm.home_not_post_quantum(dep.s)


def test_a_grant_of_another_books_key_is_not_the_homes(tmp_path):
    dep = _native(tmp_path)
    other = home_grant_yobj(dep.before, dep.s.key_for(dep.before), recovery_keypair_from_seed(seed_of(KP))[1])
    _file(dep, dep.old, f"/keyring/{dep.before}.yobj", other)
    assert hm.home_not_post_quantum(dep.s) is None
    good = _live(dep, dep.old, home_grant_path(dep.old[1]))
    _file(dep, dep.old, home_grant_path(dep.old[1]), other)
    _file(dep, dep.old, home_grant_path(dep.old[1]), good)
    assert "is not a grant of the home key" in hm.home_not_post_quantum(dep.s)


@pytest.mark.parametrize("how", ["no documents", "no previous link"])
def test_a_history_that_hides_a_classical_grant_is_not_taken_for_whole(tmp_path, monkeypatch, how):
    import content.commit as cc
    dep, path = _native(tmp_path), None
    path, build = home_grant_path(dep.old[1]), cc.build_commit
    good = _live(dep, dep.old, path)

    def lossy(**kw):
        kw.update({"documents": []} if how == "no documents" else {"previous_commit_kuri": None})
        return build(**kw)
    with monkeypatch.context() as m:
        if how == "no documents":
            m.setattr(cc, "build_commit", lossy)
        _file(dep, dep.old, path, _classical(dep, dep.old))
    with monkeypatch.context() as m:
        if how != "no documents":
            m.setattr(cc, "build_commit", lossy)
        _file(dep, dep.old, path, good)
    why = hm.home_not_post_quantum(dep.s)
    assert ("sealed the classical way" if how == "no documents" else "does not reach back") in why


def test_a_version_no_commit_records_is_a_gap(tmp_path, monkeypatch):
    import content.commit as cc
    dep, build = _native(tmp_path), cc.build_commit
    with monkeypatch.context() as m:
        m.setattr(cc, "build_commit", lambda **kw: build(**{**kw, "from_root": "blake3://" + "0" * 64}))
        _file(dep, dep.old, "/keyring/x.yobj", _live(dep, dep.old, home_grant_path(dep.old[1])))
    assert "has a gap" in hm.home_not_post_quantum(dep.s)


@pytest.mark.parametrize("when,ready", [("2020-01-01T00:00:00Z", True), ("2020-01-01", True), (None, False), ("t", False)])
def test_damage_in_the_old_home_counts_only_from_when_the_new_key_was_made(dep, monkeypatch, when, ready):
    import content.commit as cc
    build = cc.build_commit
    with monkeypatch.context() as m:
        m.setattr(cc, "build_commit", lambda **kw: build(**{**kw, "from_root": "blake3://" + "0" * 64,
                                                            "committed_at": when or hm._now()}))
        _file(dep, dep.old, "/keyring/x.yobj", _live(dep, dep.old, home_grant_path(dep.old[1])))
    dep.move()
    why = hm.home_not_post_quantum(dep.s)
    assert why is None if ready else "has a gap" in why


@pytest.mark.parametrize("error,ready", [("ContentMissing", True), ("OSError", False)])
def test_only_a_version_that_is_gone_is_excused_not_a_store_that_does_not_answer(dep, monkeypatch, error, ready):
    import content.commit as cc
    from content.store import ContentMissing
    real, made = cc.walk_commit_chain, {"ContentMissing": ContentMissing, "OSError": OSError}[error]("x")
    dep.move()
    old_head, raised = dep.s.mnembook.channel_commit_head(dep.old[0]), []

    def walk(store, head):
        for kuri, commit in real(store, head):
            if head == old_head and not commit.get("from_root_kuri"):
                yield kuri, {**commit, "committed_at": "2020-01-01T00:00:00Z", "from_root_kuri": "blake3://" + "0" * 64}
                raised.append(1)
                raise made
            yield kuri, commit
    monkeypatch.setattr(cc, "walk_commit_chain", walk)
    why = hm.home_not_post_quantum(dep.s)
    assert raised and (why is None if ready else "could not be read (OSError" in str(why))


def test_a_path_listed_without_its_slash_is_the_same_leaf(tmp_path, monkeypatch):
    import content.commit as cc
    dep, build = _native(tmp_path), cc.build_commit
    with monkeypatch.context() as m:
        m.setattr(cc, "build_commit", lambda **kw: build(**{**kw, "documents": [
            {**d, "path": d["path"].lstrip("/")} for d in kw["documents"]]}))
        _file(dep, dep.old, "/keyring/old.yobj", _classical(dep, dep.old))
        _file(dep, dep.old, "/keyring/old.yobj")
    assert "sealed the classical way" in hm.home_not_post_quantum(dep.s)


def test_an_old_home_whose_later_history_is_cut_is_not_taken_for_whole(dep, monkeypatch):
    import content.commit as cc
    build = cc.build_commit
    dep.move()
    with monkeypatch.context() as m:
        m.setattr(cc, "build_commit", lambda **kw: build(**{**kw, "previous_commit_kuri": None}))
        _file(dep, dep.old, "/keyring/x.yobj", _live(dep, dep.old, home_grant_path(dep.old[1])), key=dep.s.key_for(dep.old[1]))
    assert "does not reach back" in hm.home_not_post_quantum(dep.s)


def test_a_save_that_lands_while_the_history_is_read_is_not_a_gap(tmp_path, monkeypatch):
    dep = _native(tmp_path)
    read, before = dep.s.mnembook.channel_custodian_metadata, dep.chain.custodian_metadata[dep.old[0]]
    _file(dep, dep.old, "/keyring/x.yobj", _live(dep, dep.old, home_grant_path(dep.old[1])))
    stale = [before]
    monkeypatch.setattr(dep.s.mnembook, "channel_custodian_metadata", lambda c: stale.pop() if stale else read(c))
    got = hm._ever_filed(dep.s, dep.old, lambda p: p == "/keyring/x.yobj")
    assert not stale and [p for p, _raw in got] == ["/keyring/x.yobj"]


@pytest.mark.parametrize("wrong", ["a later commit", "the exposing commit", "the record"])
def test_a_wrong_date_hides_nothing(dep, monkeypatch, wrong):
    import content.commit as cc
    from content.escrow import escrow_key_yobj, escrow_leaf_path
    build, now, old_key = cc.build_commit, hm._now(), dep.s.key_for(dep.old[1])
    if wrong == "the record":
        with monkeypatch.context() as m:
            m.setattr(hm, "_now", lambda: "2999-01-01T00:00:00Z")
            home = dep.move()
    else:
        home = dep.move()
    path = escrow_leaf_path(home[1])

    def dated(at, *args):
        with monkeypatch.context() as m:
            m.setattr(cc, "build_commit", lambda **kw: build(**{**kw, "committed_at": at}))
            _file(dep, dep.old, *args, key=old_key)
    dated("2020-01-01T00:00:00Z" if wrong == "the exposing commit" else now, path, escrow_key_yobj(
        home[1], dep.s.escrow_home_key(home[1]), home_book_uuid=dep.old[1], home_key=old_key))
    dated(now, path)
    if wrong == "a later commit":
        dated("2020-01-01T00:00:00Z", "/keyring/x.yobj", _live(dep, dep.old, home_grant_path(dep.old[1])))
    assert "it is exposed" in hm.home_not_post_quantum(dep.s)


@pytest.mark.parametrize("gone", [False, True])
def test_a_new_home_key_ever_filed_under_the_old_home_is_exposed(dep, gone):
    from content.escrow import escrow_key_yobj, escrow_leaf_path
    home = dep.move()
    old_key = dep.s.key_for(dep.old[1])
    path = escrow_leaf_path(home[1])
    _file(dep, dep.old, path, escrow_key_yobj(home[1], bytes(32), home_book_uuid=dep.old[1], home_key=old_key), key=old_key)
    assert hm.home_not_post_quantum(dep.s) is None                # junk of that name opens nothing
    _file(dep, dep.old, path, escrow_key_yobj(home[1], bytes(32), home_book_uuid=dep.old[1], home_key=b"z" * 32), key=old_key)
    assert hm.home_not_post_quantum(dep.s) is None                # nor does what no key here opens
    _file(dep, dep.old, path, escrow_key_yobj(home[1], dep.s.escrow_home_key(home[1]), home_book_uuid=dep.old[1],
                                              home_key=old_key), key=old_key)
    if gone:
        _file(dep, dep.old, path, key=old_key)
    assert "it is exposed" in hm.home_not_post_quantum(dep.s)


def test_a_home_the_escrow_itself_refuses_is_not_ready(tmp_path):
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    dep = Dep(tmp_path / "a")
    home = dep.move()
    dep.chain.actants[home[0]].add(OTHER.ss58_address)
    assert hm.home_not_post_quantum(dep.s)
    half = Dep(tmp_path / "b")
    half.move(link=False)
    assert "not finished" in hm.home_not_post_quantum(half.s)


@pytest.mark.parametrize("name", ["open_public", "_ever_filed"])
def test_a_home_that_cannot_be_read_is_not_ready(tmp_path, monkeypatch, name):
    dep = _native(tmp_path)
    monkeypatch.setattr(hm, name, lambda *_a: (_ for _ in ()).throw(OSError("node")))
    assert "could not be read" in hm.home_not_post_quantum(dep.s)
