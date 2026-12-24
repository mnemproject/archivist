"""ops/request-book-wraps.py: which wraps of the request-book key are v1, over a real founded archive on the faithful
MetariumFake. Every encryption key is a throwaway made here; accounts are stand-ins with an injected signature check, so
the file needs no substrate-interface and is never skipped."""
import hashlib
import importlib.util
import json
import os
import pathlib
import sys

import pytest

from _metarium_fake import MetariumFake
from bootstrap.plan import default_config
from bootstrap.stack import build_stack
from content.book_id import book_uuid

REPO = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ops_request_book_wraps", REPO / "ops" / "request-book-wraps.py")
ops = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ops)

AT = "2026-12-22T10:00:00Z"


class Account:
    """A signer the fake chain accepts. Its "signature" is a hash the injected `_verify` recomputes."""

    def __init__(self, name):
        self.ss58_address = f"5{name}{os.urandom(8).hex()}"

    def sign(self, msg):
        return hashlib.sha256(self.ss58_address.encode() + msg).digest()


def _verify(address, msg, sig):
    return sig == hashlib.sha256(address.encode() + msg).hexdigest()


KP = Account("Custodian")


class World:
    """A custodian with a principal book and a request book, and operators seated on both as `join_accept` seats them:
    a private principal book, the verified principal at its fixed path, and the ch1 seating record."""

    def __init__(self, tmp):
        self.tmp, self.chain = tmp, MetariumFake()
        self.keyring = tmp / "dep-book-keyring.json"
        cfg = default_config("local", storage_dir=str(tmp / "store"), index_db_path=str(tmp / "i.db"),
                             inventory_channel_id=1)
        self.s = build_stack(cfg, chain_client=self.chain, content_key=os.urandom(32),
                             keyring_paths=[str(self.keyring), str(tmp / "dep-book-keyring.backup.json")], escrow=False)
        made = self.s.provision_principal(KP.ss58_address, governs=True, role="custodian", committed_at=AT,
                                          sudo_signer=KP, addr_signer=KP)
        self.home = int(self.s.mnembook.principal_channel_of(KP.ss58_address))
        self.rb, self.rb_book = int(made["req_cid"]), made["req_book_uuid"]
        from custodian_toolbox.livestack import LiveStack
        self.live = LiveStack(self.s, KP)
        self.responses = tmp / "responses"
        self.responses.mkdir()

    def seat(self, *, enc_keys=None, enc_key=None, record=True, listener=True):
        """One operator. Returns (address, principal channel)."""
        from content.keywrap import generate_recipient_keypair
        from content.principal import _claim_msg, build_principal
        from custodian_toolbox.seat_record import recorded_principal_path
        from physical.app_role import build_operator_seat
        kp = Account("Operator")
        addr = kp.ss58_address
        enc_key = enc_key or generate_recipient_keypair()[1].hex()
        cid, bk, key = self.s.provision_book(KP.ss58_address, signer=KP, committed_at=AT, writers=[addr],
                                             readers=[addr])
        sig = kp.sign(_claim_msg(addr)).hex()
        principal = build_principal(addr, "person", {addr: sig}, algo="sr25519", enc_key=enc_key, enc_keys=enc_keys)
        self.file(cid, bk, recorded_principal_path(addr), principal)
        self.chain.inventory_channel[addr] = cid
        self.s.mnembook.add_actant(self.rb, addr, signer=KP)
        if listener:
            self.s.mnembook.add_listener(self.rb, addr, signer=KP)
        if record:
            self.live.file_operator_seat(book_uuid(self.s.mnembook.genesis_hash(), self.home), self.home,
                                         build_operator_seat(addr, "reader", cid, seated_at=AT, enc_key=enc_key),
                                         signer=KP, committed_at=AT)
        return addr, cid

    def file(self, cid, bk, path, yobj, *, public=False):
        from content.escrow import ESCROWED_KEY_TYPE_DOC
        from content.keygrants import KEYGRANTS_TYPE_DOC
        key = self.s.key_for(bk)
        for doc in (ESCROWED_KEY_TYPE_DOC, KEYGRANTS_TYPE_DOC):
            if yobj["ytype"] == f"/ytypes/{doc['name']}/":
                self.live.define_type(bk, cid, key, doc, signer=KP)
        self.live.file_yobj(bk, cid, key, yobj, path, signer=KP, ytype=yobj["ytype"], public=public)
        self.live.anchor(bk, cid, key, signer=KP, committed_at=AT)

    def packet(self, name, cid, *entries, join=True, folder="responses"):
        d = self.responses / folder
        d.mkdir(exist_ok=True)
        (d / f"{name}.json").write_text(json.dumps(
            {"status": "accepted", "principal_channel": cid, "keyring": list(entries),
             "first_acts": [{"act": "set_principal_channel", "channel": cid}] if join else []}))

    def grant(self, cid, of_book, pub, *, hybrid=None):
        """A `/keyring/` grant leaf in the principal book on `cid`, wrapping `of_book`'s key."""
        from content.keygrants import add_grant, empty_grants, flat_keyring_leaf_path
        leaf = add_grant(empty_grants(of_book), self.s.key_for(of_book), bytes.fromhex(pub),
                         hybrid_public=bytes.fromhex(hybrid) if hybrid else None)
        self.file(cid, self.book(cid), flat_keyring_leaf_path(of_book), leaf, public=True)

    def book(self, cid):
        return book_uuid(self.s.mnembook.genesis_hash(), cid)

    def entry(self, *, pub=None, record=None):
        from custodian_toolbox.tools.onboarding import seal_book_key_entry
        key = self.s.key_for(self.rb_book)
        if record:
            return seal_book_key_entry(self.rb_book, self.rb, record["enc_key"], key, recipient=record)
        return seal_book_key_entry(self.rb_book, self.rb, pub, key, classical=True)

    def run(self, capsys, *, responses=True, channel=None, extra=()):
        argv = ["--rpc", "ws://fake", "--store", str(self.tmp / "store"), "--keyring", str(self.keyring),
                "--custodian", KP.ss58_address, "--request-channel", str(channel or self.rb),
                "--index-db", str(self.tmp / "scratch.db"), *extra]
        if responses:
            argv += ["--responses", str(self.responses)]
        capsys.readouterr()
        rc = ops.main(argv, chain_client=self.chain, verify=_verify)
        out = capsys.readouterr()
        return rc, (json.loads(out.out) if out.out else None), out

    def escrow(self, *, v2, this_book=True, grant=True):
        """Escrow every book key under the home key, and grant the home key v1 or v2 to a throwaway recipient."""
        from content.escrow import escrow_key_yobj, escrow_leaf_path, home_grant_path
        from content.keygrants import add_grant, empty_grants
        from content.keywrap import generate_recipient_keypair, generate_recipient_keypair_v2
        home_bk = book_uuid(self.s.mnembook.genesis_hash(), self.home)
        home_key = self.s.key_for(home_bk)
        if this_book:
            self.file(self.home, home_bk, escrow_leaf_path(self.rb_book),
                      escrow_key_yobj(self.rb_book, self.s.key_for(self.rb_book), home_book_uuid=home_bk,
                                      home_key=home_key), public=True)
        if not grant:
            return
        if v2:
            hybrid = generate_recipient_keypair_v2()[1]
            leaf = add_grant(empty_grants(home_bk), home_key, hybrid[:32], hybrid_public=hybrid)
        else:
            leaf = add_grant(empty_grants(home_bk), home_key, generate_recipient_keypair()[1])
        self.file(self.home, home_bk, home_grant_path(home_bk), leaf, public=True)


def _pq_record():
    from content.keywrap import ENC_KEY_SCHEME_HYBRID
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    ident = derive_pq_identity(os.urandom(32))
    return {"enc_key": ident.x25519_public.hex(),
            "enc_keys": [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                          "derivation": ENC_DERIVATION_PQ_SEED}]}


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def _only(r):
    assert len(r["seats"]) == 1
    return r["seats"][0]


def test_a_pq_seat_with_a_v2_packet_and_a_v2_home_grant_is_the_only_clean_report(w, capsys):
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, w.entry(record=rec))
    rc, r, _ = w.run(capsys)
    s = _only(r)
    assert (s["wrap"], s["basis"], s["publishes"]) == ("v2", "observed", "pq_seed"), s
    assert r["escrow"]["wrap"] == "v2" and r["verdict"] == "v2" and rc == 0


def test_a_v1_packet_to_a_seat_that_publishes_a_pq_key_now_is_v1(w, capsys):
    """Sealed before the key was published: what the seat publishes today says nothing about the wrap it was given."""
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, w.entry(pub=rec["enc_key"]))
    rc, r, _ = w.run(capsys)
    assert (_only(r)["wrap"], _only(r)["basis"]) == ("v1", "observed") and rc == 1


def test_a_classical_seat_is_inferred_v1_without_any_packet(w, capsys):
    w.escrow(v2=True)
    w.seat()
    rc, r, _ = w.run(capsys, responses=False)
    assert (_only(r)["wrap"], _only(r)["basis"]) == ("v1", "inferred") and rc == 1
    assert r["summary"]["v1_inferred"] == 1


def test_a_pq_seat_whose_packet_was_not_read_is_unknown_never_v2(w, capsys):
    w.escrow(v2=True)
    w.seat(**_pq_record())
    rc, r, _ = w.run(capsys, responses=False)
    assert _only(r)["wrap"] == "unknown" and r["verdict"] == "unknown" and rc == 3


def test_a_v2_grant_leaf_does_not_stand_in_for_the_packet(w, capsys):
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.grant(cid, w.rb_book, rec["enc_key"], hybrid=rec["enc_keys"][0]["key"])
    rc, r, _ = w.run(capsys)
    assert [x["scheme"] for x in _only(r)["wraps"]] == ["v2"]
    assert _only(r)["wrap"] == "unknown" and rc == 3


def test_a_v1_grant_leaf_beside_a_v2_packet_is_v1(w, capsys):
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, w.entry(record=rec))
    w.grant(cid, w.rb_book, rec["enc_key"])
    rc, r, _ = w.run(capsys)
    assert _only(r)["wrap"] == "v1" and rc == 1


def _clean(w):
    """The one arrangement that reports clean; each test below breaks one thing in it."""
    w.escrow(v2=True)
    rec = _pq_record()
    addr, cid = w.seat(**rec)
    w.packet("one", cid, w.entry(record=rec))
    return rec, addr, cid


def test_a_v2_restore_answer_does_not_stand_in_for_the_join_answer(w, capsys):
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, w.entry(record=rec), join=False, folder="restore-responses")
    rc, r, _ = w.run(capsys)
    assert _only(r)["wraps"][0]["source"] == "restore" and _only(r)["wrap"] == "unknown" and rc == 3


def test_a_v1_answer_counts_even_when_the_seat_is_held(w, capsys):
    from content.keywrap import generate_recipient_keypair
    w.escrow(v2=True)
    pub = generate_recipient_keypair()[1].hex()
    _a, cid = w.seat(enc_key=pub, record=False)
    w.packet("one", cid, w.entry(pub=pub))
    rc, r, _ = w.run(capsys)
    assert (_only(r)["wrap"], _only(r)["basis"], _only(r)["why"]) == ("v1", "observed", "no_seat_on_record") and rc == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_a_folder_that_cannot_be_read_is_counted(w, capsys):
    _clean(w)
    locked = w.responses / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        rc, r, _ = w.run(capsys)
    finally:
        locked.chmod(0o700)
    assert r["packet2_files"]["unreadable"] == 1 and rc == 3


def test_a_linked_folder_is_not_followed_and_is_counted(w, capsys):
    _clean(w)
    (w.tmp / "elsewhere").mkdir()
    (w.responses / "link").symlink_to(w.tmp / "elsewhere")
    rc, r, _ = w.run(capsys)
    assert r["packet2_files"]["unreadable"] == 1 and rc == 3


def test_an_outage_never_exits_as_a_v1_finding(w, capsys, monkeypatch):
    rc, r, out = w.run(capsys, extra=["--keyring", str(w.tmp / "missing.json")])
    assert rc == 2 and r is None and "FileNotFoundError" in out.err
    _clean(w)
    rc, r, out = w.run(capsys, extra=["--store", str(w.tmp / "empty-store")])
    assert rc == 2 and r is None and "CANNOT RUN" in out.err


def test_a_wrap_of_the_wrong_size_or_the_wrong_hash_is_unknown(w, capsys):
    import base64
    rec, _addr, cid = _clean(w)
    good = w.entry(record=rec)
    cut = base64.b64encode(base64.b64decode(good["sealed_key_b64"])[:120]).decode()
    w.packet("one", cid, {**good, "sealed_key_b64": cut, "sha256": None})
    rc, r, _ = w.run(capsys)
    assert _only(r)["wrap"] == "unknown" and rc == 3
    w.packet("one", cid, {**good, "sha256": "00" * 32})
    rc, r, _ = w.run(capsys)
    assert _only(r)["wrap"] == "unknown" and rc == 3


def test_a_v1_wrap_of_the_home_key_anywhere_makes_the_book_v1(w, capsys):
    rec, _addr, cid = _clean(w)
    home = w.book(w.home)
    w.grant(cid, home, rec["enc_key"])                                    # in a seat's keyring
    rc, r, _ = w.run(capsys)
    assert _only(r)["wrap"] == "v2" and r["escrow"]["wrap"] == "v1" and rc == 1


def test_a_v1_wrap_of_the_home_key_in_an_answer_or_the_home_book_counts(w, capsys):
    from custodian_toolbox.tools.onboarding import seal_book_key_entry
    rec, _addr, cid = _clean(w)
    home = w.book(w.home)
    w.packet("two", cid, seal_book_key_entry(home, w.home, rec["enc_key"], w.s.key_for(home), classical=True))
    rc, r, _ = w.run(capsys)
    assert r["escrow"]["wrap"] == "v1" and rc == 1
    (w.responses / "responses" / "two.json").unlink()
    assert w.run(capsys)[0] == 0
    w.grant(w.home, home, rec["enc_key"])
    rc, r, _ = w.run(capsys)
    assert r["escrow"]["wrap"] == "v1" and rc == 1


def test_a_seats_own_channel_is_not_accepted_as_the_request_book(w, capsys):
    _rec, _addr, cid = _clean(w)
    rc, r, out = w.run(capsys, channel=cid)
    assert rc == 2 and r is None and "not a request book" in out.err


def test_no_answers_given_is_never_clean_even_with_no_seats(w, capsys):
    w.escrow(v2=True)
    assert w.run(capsys, responses=False)[0] == 3
    assert w.run(capsys)[0] == 3                       # an empty folder is a failed copy, not an answer
    (w.responses / "other.json").write_text("{}")
    assert w.run(capsys)[0] == 0


@pytest.mark.parametrize("where", ["home", "request"])
def test_a_v1_grant_of_the_book_kept_in_the_home_or_the_request_book_counts(w, capsys, where):
    rec, _addr, _cid = _clean(w)
    w.grant(w.home if where == "home" else w.rb, w.rb_book, rec["enc_key"])
    rc, r, _ = w.run(capsys)
    assert r["escrow"]["wrap"] == "v1" and rc == 1


def test_the_other_spelling_of_the_book_field_is_read_too(w, capsys):
    rec, _addr, cid = _clean(w)
    old = w.entry(pub=rec["enc_key"])
    old["book_uuid"] = old.pop("bookUUID")
    w.packet("one", cid, w.entry(record=rec), old)
    assert w.run(capsys)[0] == 1


def test_an_answer_that_names_no_channel_still_counts(w, capsys):
    rec, _addr, _cid = _clean(w)
    w.packet("two", None, w.entry(pub=rec["enc_key"]))
    rc, r, _ = w.run(capsys)
    assert r["packet2_files"]["no_principal_channel"] == 1 and rc == 1


def test_a_strange_scheme_label_is_a_mismatch_not_a_crash(w, capsys):
    rec, _addr, cid = _clean(w)
    w.packet("one", cid, {**w.entry(record=rec), "scheme": ["v2"]})
    _rc, r, _ = w.run(capsys)
    assert _only(r)["wraps"] == [{"source": "join", "scheme": "v2", "scheme_mismatch": True}]


@pytest.mark.parametrize("broken", [{}, {"grants": {}}, {"grants": {"aa": "zz"}}, {"grants": {"aa": 7}}, [], None])
def test_a_grant_leaf_with_nothing_readable_is_one_unknown(broken):
    assert [x["scheme"] for x in ops.grants_in(broken, "keyring")] == ["unknown"]


def _break_reads(monkeypatch, w, part):
    """Every public leaf whose path contains `part` fails to read."""
    from content.databook import Databook
    real = Databook.read_public

    def read(self, path, *a, **k):
        if part in path:
            raise OSError("gone")
        return real(self, path, *a, **k)
    monkeypatch.setattr(Databook, "read_public", read)


def test_an_unreadable_keyring_leaf_is_unknown_not_absent(w, capsys, monkeypatch):
    rec, _addr, cid = _clean(w)
    w.grant(cid, w.rb_book, rec["enc_key"], hybrid=rec["enc_keys"][0]["key"])
    _break_reads(monkeypatch, w, w.rb_book)
    rc, r, _ = w.run(capsys)
    assert _only(r)["wrap"] == "unknown" and rc == 3


def test_an_unreadable_home_grant_is_unknown_and_the_seats_survive(w, capsys, monkeypatch):
    _clean(w)
    _break_reads(monkeypatch, w, "/keyring/self/")
    rc, r, _ = w.run(capsys)
    assert _only(r)["wrap"] == "v2" and r["escrow"]["wrap"] == "unknown" and rc == 3


def test_an_escrowed_book_with_no_home_grant_is_unknown(w, capsys):
    w.escrow(v2=True, grant=False)
    rc, r, _ = w.run(capsys)
    assert r["escrow"]["escrowed"] is True and r["escrow"]["why"] == "no home grant on chain" and rc == 3


def test_a_garbled_home_grant_is_unknown(w, capsys):
    from content.escrow import home_grant_path
    from content.keygrants import empty_grants
    _clean(w)
    home = w.book(w.home)
    w.file(w.home, home, home_grant_path(home), {**empty_grants(home), "grants": {"aa" * 32: "bb" * 40}}, public=True)
    rc, r, _ = w.run(capsys)
    assert r["escrow"]["wrap"] == "unknown" and rc == 3


def test_the_retired_hybrid_label_is_not_called_classical(w, capsys):
    from content.keywrap import ENC_DERIVATION_MLKEM
    w.escrow(v2=True)
    rec = _pq_record()
    rec["enc_keys"][0]["derivation"] = ENC_DERIVATION_MLKEM
    w.seat(**rec)
    rc, r, _ = w.run(capsys)
    assert _only(r)["publishes"] == "own_seed" and _only(r)["wrap"] == "unknown" and rc == 3


def test_a_v1_home_grant_alone_makes_the_book_v1(w, capsys):
    w.escrow(v2=False)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, w.entry(record=rec))
    rc, r, _ = w.run(capsys)
    assert _only(r)["wrap"] == "v2" and r["escrow"]["wrap"] == "v1" and r["verdict"] == "v1" and rc == 1


def test_no_escrow_on_chain_is_unknown_not_clean(w, capsys):
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, w.entry(record=rec))
    rc, r, _ = w.run(capsys)
    assert r["escrow"]["escrowed"] is False and r["verdict"] == "unknown" and rc == 3


def test_a_v2_home_grant_says_nothing_about_a_book_it_does_not_escrow(w, capsys):
    w.escrow(v2=True, this_book=False)
    rc, r, _ = w.run(capsys)
    assert r["escrow"]["escrowed"] is False and r["escrow"]["wrap"] == "unknown" and rc == 3


def test_a_seat_whose_book_cannot_be_read_is_unknown_and_the_others_are_still_listed(w, capsys, monkeypatch):
    from custodian_toolbox import seat_record
    w.escrow(v2=True)
    bad, _ = w.seat()
    good, _ = w.seat()
    real = seat_record.seat_verdict

    def broken(**kw):
        if kw["address"] == bad:
            raise ConnectionError("store unreachable")
        return real(**kw)
    monkeypatch.setattr(seat_record, "seat_verdict", broken)
    rc, r, _ = w.run(capsys, responses=False)
    got = {s["address"]: (s["wrap"], s.get("why")) for s in r["seats"]}
    assert got == {bad: ("unknown", "unreadable (ConnectionError)"), good: ("v1", None)} and rc == 1


def test_the_scheme_is_read_from_the_wrap_not_from_its_label(w, capsys):
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, {**w.entry(pub=rec["enc_key"]), "scheme": "x25519+ml-kem-1024/v2"})
    rc, r, _ = w.run(capsys)
    assert _only(r)["wraps"] == [{"source": "join", "scheme": "v1", "scheme_mismatch": True}] and rc == 1


def test_a_seat_with_no_seating_record_is_unknown_and_named(w, capsys):
    w.escrow(v2=True)
    addr, _cid = w.seat(record=False)
    rc, r, _ = w.run(capsys, responses=False)
    assert _only(r)["address"] == addr and _only(r)["why"] == "no_seat_on_record" and rc == 3


def test_a_write_only_seat_and_a_seat_with_no_principal_are_both_listed(w, capsys):
    w.escrow(v2=True)
    a, _ = w.seat(listener=False)
    b = Account("Stranger").ss58_address
    w.s.mnembook.add_listener(w.rb, b, signer=KP)
    _rc, r, _ = w.run(capsys, responses=False)
    got = {s["address"]: (s["seat"], s.get("why")) for s in r["seats"]}
    assert got == {a: ("write", None), b: ("read", "no_principal_channel")}


def test_an_answer_for_an_address_no_longer_seated_still_counts(w, capsys):
    from content.keywrap import generate_recipient_keypair
    w.escrow(v2=True)
    w.packet("gone", 99, w.entry(pub=generate_recipient_keypair()[1].hex()))
    rc, r, _ = w.run(capsys)
    assert r["seats"] == [] and [x["principal_channel"] for x in r["packet2_without_a_seat"]] == [99] and rc == 1


def test_an_unreadable_answer_file_is_counted_and_never_clean(w, capsys):
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, w.entry(record=rec))
    (w.responses / "bad.json").write_text("{not json")
    rc, r, _ = w.run(capsys)
    assert r["packet2_files"]["unreadable"] == 1 and rc == 3


def test_a_truncated_wrap_is_unknown(w, capsys):
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    w.packet("one", cid, {**w.entry(record=rec), "sealed_key_b64": "TUtXAg=="})      # the v2 magic and nothing else
    rc, r, _ = w.run(capsys)
    assert _only(r)["wrap"] == "unknown" and rc == 3


def test_it_refuses_a_channel_that_is_not_this_custodians_request_book(w, capsys):
    rc, r, out = w.run(capsys, channel=w.home)
    assert rc == 2 and r is None and "principal book" in out.err
    rc, r, out = w.run(capsys, channel=9999)
    assert rc == 2 and r is None and "not configured by" in out.err


def test_it_writes_nothing_and_prints_no_key_or_wrap(w, capsys, monkeypatch):
    w.escrow(v2=True)
    rec = _pq_record()
    _a, cid = w.seat(**rec)
    entry = w.entry(record=rec)
    w.packet("one", cid, entry)
    from content.store import LocalDirBackend

    def refuse(*_a, **_k):
        raise AssertionError("the report wrote something")
    monkeypatch.setattr(w.chain, "submit_extrinsic", refuse)
    monkeypatch.setattr(LocalDirBackend, "write", refuse)
    before = (json.dumps(w.chain.custodian_metadata, sort_keys=True), w.keyring.read_bytes(),
              sorted(str(p) for p in (w.tmp / "store").rglob("*")))
    _rc, _r, out = w.run(capsys)
    after = (json.dumps(w.chain.custodian_metadata, sort_keys=True), w.keyring.read_bytes(),
             sorted(str(p) for p in (w.tmp / "store").rglob("*")))
    assert before == after
    text = out.out + out.err
    for b in w.s.keyring.book_uuids():
        assert w.s.key_for(b).hex() not in text
    assert entry["sealed_key_b64"][:24] not in text and rec["enc_key"] not in text


def test_the_script_runs_from_any_folder_without_the_test_paths(tmp_path):
    import subprocess
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    p = subprocess.run([sys.executable, str(REPO / "ops" / "request-book-wraps.py"), "--help"], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0 and "--request-channel" in p.stdout
