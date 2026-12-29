"""K2 keyring escrow, end to end over the faithful MetariumFake: every key a stack mints is sealed under the
custodian principal book's own key and filed there on chain, and the custodian's 12 words (or that one home
key) open the whole keyring from the chain alone. docs/k2-keyring-escrow-build-plan.md."""
import ast
import json
import logging
import os
import pathlib

import pytest

from _metarium_fake import MetariumFake
from bootstrap.plan import default_config
from bootstrap.stack import EscrowRefused, build_stack
from content.escrow import (EscrowConfig, escrow_leaf_path, home_grant_path, home_grant_yobj, open_keyring,
                            recovery_keypair_from_seed)

CUST = "5Custodian"
SUDO = "5Sudo"
SEED = bytes(range(32))
PRIV, PUB = recovery_keypair_from_seed(SEED)
REPO = pathlib.Path(__file__).resolve().parents[1]


def _stack(tmp_path, *, escrow="default", custodian=CUST, paths=True):
    cfg = default_config("local", storage_dir=str(tmp_path / "store"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1)
    if escrow == "default":
        escrow = EscrowConfig(custodian=custodian, signer=custodian, recovery_public=PUB)
    kp = [str(tmp_path / "dep-book-keyring.json"), str(tmp_path / "dep-book-keyring.backup.json")] if paths else []
    return build_stack(cfg, chain_client=MetariumFake(), content_key=bytes(32 * [7]), keyring_paths=kp,
                       escrow=escrow)


def _found(s, addr=CUST):
    return s.provision_principal(addr, governs=True, role="custodian", committed_at="t",
                                 sudo_signer=addr, addr_signer=addr)


def _home(s, cid, bk):
    b = s.open_book(bk, cid)
    b.load(s.mnembook.channel_custodian_metadata(cid))
    return b


def _open_with_words(s, cid, bk):
    return open_keyring(_home(s, cid, bk), home_book_uuid=bk, recovery_private=PRIV, recovery_public=PUB)


def _lose_key(s, book_uuid):
    """The crash these tests replay: the first key never reached the keyring, in memory OR on disk. The stack
    saves with merge=True, so a key popped from memory alone is read back from the file and a re-mint is
    (rightly) refused as a conflict; the files must lose it too."""
    s.keyring._keys.pop(book_uuid)
    for p in s.keyring_paths:
        if os.path.exists(p):
            disk = type(s.keyring).load(p)
            disk._keys.pop(book_uuid, None)
            disk.save(p)


def test_single_authority_founding_escrows_both_books_and_the_words_alone_open_them(tmp_path):
    s = _stack(tmp_path)
    r = _found(s)
    assert s.escrow_pending == []
    out = _open_with_words(s, r["inv_cid"], r["inv_book_uuid"])
    assert out["failed"] == {}
    assert out["keys"] == {r["inv_book_uuid"]: r["inv_key"], r["req_book_uuid"]: r["req_key"]}


def test_the_home_key_alone_opens_everything_too(tmp_path):
    """The off-system backup path: that one key (already on the SanDisk) is enough, no words needed."""
    s = _stack(tmp_path)
    r = _found(s)
    cid, bk, key = s.provision_book(CUST, signer=CUST)
    out = open_keyring(_home(s, r["inv_cid"], r["inv_book_uuid"]), home_book_uuid=r["inv_book_uuid"],
                       home_key=r["inv_key"])
    assert out["keys"][bk] == key and out["keys"][r["req_book_uuid"]] == r["req_key"]


def test_two_authority_founding_escrows_all_four_under_the_custodians_own_book(tmp_path):
    """sudo's ch1/ch2 are minted BEFORE the custodian's home exists: they wait in escrow_pending and land
    when the custodian's principal book is set — so the home is the custodian's inventory (ch5 under /system
    since NS6), and it holds all six (the four authority books and the two namespace books)."""
    from bootstrap.founding import found_deployment
    s = _stack(tmp_path)
    r = found_deployment(s, sudo=SUDO, custodian=CUST, sudo_signer=SUDO, custodian_signer=CUST, committed_at="t")
    assert s.escrow_pending == []
    home_cid, home_bk = r["custodian"]["inv_cid"], r["custodian"]["inv_book_uuid"]
    out = _open_with_words(s, home_cid, home_bk)
    want = {r[a][k]: r[a][k.replace("book_uuid", "key")] for a in ("sudo", "custodian")
            for k in ("inv_book_uuid", "req_book_uuid")}
    # NS6: on a namespace chain founding also makes /system and /directory, each with its own book and key —
    # minted before the home exists, escrowed with the rest
    assert len(r["namespaces"]) == 2
    want.update({ns["book_uuid"]: s.key_for(ns["book_uuid"]) for ns in r["namespaces"]})
    assert out["keys"] == want and out["failed"] == {}
    # nothing was filed into sudo's books: the escrow lives with the keyring's holder
    assert not s.mnembook.channel_custodian_metadata(r["sudo"]["inv_cid"]) or not any(
        p.startswith("/keyring/") for p in _home(s, r["sudo"]["inv_cid"], r["sudo"]["inv_book_uuid"]).leaf_map())


def test_create_project_escrows_the_forked_code_book_and_the_data_book(tmp_path):
    from bootstrap.app_setup import setup_bootstrap_template
    from bootstrap.project_flow import create_project
    s = _stack(tmp_path)
    r = _found(s)
    inv = s.conversation_book(r["inv_book_uuid"], r["inv_cid"])
    setup_bootstrap_template(s, template_id="starter", display_name="Starter", configurator=CUST, signer=CUST,
                             committed_at="t1", inventory=inv,
                             skills=[{"name": "dev", "entrypoint": "SKILL.md", "role": "produce"}])
    p = create_project(s, project_id="proj-a", owner=None, custodian=CUST, signer=CUST, committed_at="t2",
                       codebook_source="template", template_id="starter", inventory=inv)
    out = _open_with_words(s, r["inv_cid"], r["inv_book_uuid"])
    for coords in (p["code_book"], p["data_book"]):
        assert out["keys"][coords["book_uuid"]] == s.key_for(coords["book_uuid"])
    # and every key in the keyring that belongs to this chain is now on it
    assert set(s._escrow_candidates(r["inv_book_uuid"])) | {r["inv_book_uuid"]} == set(out["keys"])


def test_a_custodian_change_is_one_new_grant_and_no_escrow_entry_moves(tmp_path):
    s = _stack(tmp_path)
    r = _found(s)
    s.provision_book(CUST, signer=CUST)
    home_cid, home_bk = r["inv_cid"], r["inv_book_uuid"]
    before = {p: k for p, k in _home(s, home_cid, home_bk).leaf_map().items() if p.startswith("/keyring/escrow/")}
    priv2, pub2 = recovery_keypair_from_seed(bytes(32 * [5]))
    b = _home(s, home_cid, home_bk)
    g = json.loads(b.read_public(home_grant_path(home_bk)))
    b.file_record(home_grant_yobj(home_bk, s.key_for(home_bk), pub2, existing=g), home_grant_path(home_bk),
                  signer=CUST, ytype="/ytypes/keygrants/", public=True)
    b.anchor(signer=CUST, committed_at="t3", from_root=s.mnembook.channel_custodian_metadata(home_cid))
    after = {p: k for p, k in _home(s, home_cid, home_bk).leaf_map().items() if p.startswith("/keyring/escrow/")}
    assert after == before and len(before) == 2
    out = open_keyring(_home(s, home_cid, home_bk), home_book_uuid=home_bk, recovery_private=priv2,
                       recovery_public=pub2)
    assert out["failed"] == {} and len(out["keys"]) == 3


def test_a_keyring_mode_stack_without_escrow_refuses_before_minting(tmp_path):
    s = _stack(tmp_path, escrow=None)
    cid, bk = s.create_book(CUST, signer=CUST)
    with pytest.raises(ValueError, match="no keyring ESCROW configured"):
        s.mint_book_key(bk)
    assert not s.keyring.has(bk) or s.key_for(bk) == bytes(32 * [7])      # nothing was minted for it
    (tmp_path / "off").mkdir()
    off = _stack(tmp_path / "off", escrow=False)
    cid, bk = off.create_book(CUST, signer=CUST)
    assert len(off.mint_book_key(bk)) == 32                                # the named opt-out mints


def test_a_single_key_scratch_stack_without_escrow_still_mints(tmp_path):
    """content_key= (a single-key ring) and no keyring_paths = a scratch stack; nothing per-book to lose."""
    s = _stack(tmp_path, escrow=None, paths=False)
    cid, bk = s.create_book(CUST, signer=CUST)
    assert len(s.mint_book_key(bk)) == 32


def test_a_per_book_ring_persisted_out_of_band_refuses_without_escrow(tmp_path):
    """The provisioner's forker / the cloud toolbox / the autoapprover: a PER-BOOK KeyRing, no keyring_paths
    (keys are pushed to Secret Manager afterwards). That shape must not mint silently without escrow."""
    from content.keyring import KeyRing
    cfg = default_config("local", storage_dir=str(tmp_path / "store"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="inv")
    s = build_stack(cfg, chain_client=MetariumFake(), keyring=KeyRing({"inv": bytes(32 * [1])}))
    assert s.keyring.per_book and not s.keyring_paths
    cid, bk = s.create_book(CUST, signer=CUST)
    with pytest.raises(ValueError, match="no keyring ESCROW configured"):
        s.mint_book_key(bk)
    assert bk not in s.keyring.book_uuids()                           # refused BEFORE anything was minted


def test_a_filing_that_fails_makes_no_key_and_says_what_is_left_and_the_next_run_finishes(tmp_path, monkeypatch):
    from content.databook import Databook
    s = _stack(tmp_path)
    r = _found(s)
    cid, bk = s.create_book(CUST, signer=CUST)
    with monkeypatch.context() as m:
        m.setattr(Databook, "anchor", lambda self, **kw: (_ for _ in ()).throw(RuntimeError("simulated CAS loss")))
        with pytest.raises(LookupError, match="simulated CAS loss.*not kept and nothing is sealed.*again finishes"):
            s.mint_book_key(bk)
    assert bk not in s.keyring.book_uuids() and s.escrow_pending == []
    assert escrow_leaf_path(bk) not in _home(s, r["inv_cid"], r["inv_book_uuid"]).leaf_map()
    key = s.mint_book_key(bk)
    assert _open_with_words(s, r["inv_cid"], r["inv_book_uuid"])["keys"][bk] == key == s.key_for(bk)


def test_an_entry_dropped_by_a_stale_writer_is_refiled_on_the_next_flush(tmp_path):
    """A writer from a release before `Databook.anchor` kept its base, holding an older handle on the home book,
    anchors over the live root and drops an escrow leaf filed after it loaded. The next flush converges the escrow back to the keyring."""
    s = _stack(tmp_path)
    r = _found(s)
    home_cid, home_bk = r["inv_cid"], r["inv_book_uuid"]
    stale = _home(s, home_cid, home_bk)                           # loaded BEFORE the next mint
    stale._ensured = True
    cid, bk, key = s.provision_book(CUST, signer=CUST)
    assert escrow_leaf_path(bk) in _home(s, home_cid, home_bk).leaf_map()
    stale.file_record({"ytype": "/ytypes/keygrants/", "ytype_label": "Key Grants", "name": "x", "label": "x",
                       "description": "x", "uuid": home_bk, "graph": [], "book_uuid": home_bk, "grants": {}},
                      "/keyring/other.yobj", signer=CUST, ytype="/ytypes/keygrants/", public=True)
    stale.anchor(signer=CUST, committed_at="t9",                  # what the unpinned anchor used to do: the clobber
                 from_root=s.mnembook.channel_custodian_metadata(home_cid))
    assert escrow_leaf_path(bk) not in _home(s, home_cid, home_bk).leaf_map()
    out = s.flush_escrow()
    assert bk in out["filed"]
    assert _open_with_words(s, home_cid, home_bk)["keys"][bk] == key


def test_a_book_whose_key_was_never_saved_gets_the_same_key_again(tmp_path):
    """project_flow's adopt-or-complete repair mints for a book whose first key was lost before the keyring was saved. The
    first mint already escrowed it, so the repair takes that one: a book never gets a second key."""
    s = _stack(tmp_path)
    r = _found(s)
    cid, bk, first = s.provision_book(CUST, signer=CUST)
    _lose_key(s, bk)                                      # the crash: the key never reached the keyring
    at = s.mnembook.channel_custodian_metadata(r["inv_cid"])
    assert s.mint_book_key(bk) == first == s.key_for(bk) and s.escrow_pending == []
    assert s.mnembook.channel_custodian_metadata(r["inv_cid"]) == at              # and nothing was written


def test_a_flush_never_replaces_an_entry(tmp_path, caplog):
    s = _stack(tmp_path)
    r = _found(s)
    _cid, bk, first = s.provision_book(CUST, signer=CUST)
    s.keyring.set(bk, b"x" * 32)
    s.escrow_pending = [bk]
    with caplog.at_level(logging.ERROR, logger="mnem.stack"):
        s.flush_escrow()
    assert s.escrow_pending == [bk] and "ANOTHER key" in caplog.text
    assert _open_with_words(s, r["inv_cid"], r["inv_book_uuid"])["keys"][bk] == first
    with pytest.raises(ValueError, match="keyring conflict"):
        s.mint_book_key(bk)


def test_a_filing_planned_on_an_empty_home_is_refused_when_there_is_a_root_after_all(tmp_path):
    from content.escrow import ESCROWED_KEY_YTYPE, escrow_key_yobj
    s = _stack(tmp_path)
    r = _found(s)
    home = (r["inv_cid"], r["inv_book_uuid"])
    leaf = escrow_key_yobj("bk", b"k" * 32, home_book_uuid=home[1], home_key=r["inv_key"])
    with pytest.raises(Exception, match="Mismatch"):
        s.apply_escrow(home, "", {escrow_leaf_path("bk"): (leaf, ESCROWED_KEY_YTYPE, "bk")})


def test_a_key_the_keyring_never_got_is_taken_from_the_escrow(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    _cid, bk, key = s.provision_book(CUST, signer=CUST)
    assert s.take_escrowed_key(bk) == key                         # held already: nothing to do
    _lose_key(s, bk)
    saved = []
    monkeypatch.setattr(s, "keyring_paths", ("a", "b"))
    monkeypatch.setattr(s, "save_keyring", lambda *p, **k: saved.append((p, bk in s.keyring.book_uuids())))
    assert s.take_escrowed_key(bk) == key == s.key_for(bk) and saved == [(("a", "b"), True)]
    assert s.take_escrowed_key("no-such-book") is None and "no-such-book" not in s.keyring.book_uuids()
    s.keyring.set(bk, b"x" * 32)
    with pytest.raises(ValueError, match="different keys"):
        s.take_escrowed_key(bk)
    assert s.key_for(bk) == b"x" * 32


def test_the_first_key_filed_is_everybodys(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    r = _found(s)
    ours, theirs, apply, root = b"o" * 32, b"t" * 32, type(s).apply_escrow, s.mnembook.channel_custodian_metadata
    raced = []

    def racing(self, home, base, want, **k):
        if not raced:                                             # another process files between our look and our write
            raced.append(1)
            assert self.settle_escrow("bk", theirs) == theirs
        return apply(self, home, base, want, **k)
    with monkeypatch.context() as m:
        m.setattr(type(s), "apply_escrow", racing)
        assert s.settle_escrow("bk", ours) == theirs == s.escrowed_key("bk")
    at = root(r["inv_cid"])
    assert s.settle_escrow("bk", ours) == theirs and root(r["inv_cid"]) == at        # settled: nothing more is written
    assert "bk" not in s.keyring.book_uuids()                     # settling hands nobody a key
    key = s.mint_book_key_once("new")
    assert key == s.key_for("new") == s.escrowed_key("new") == s.mint_book_key_once("new")


def test_a_key_that_landed_before_the_error_is_settled(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    apply = type(s).apply_escrow
    monkeypatch.setattr(type(s), "apply_escrow",
                        lambda self, *a, **k: (apply(self, *a, **k), (_ for _ in ()).throw(OSError("index down")))[1])
    assert s.settle_escrow("bk", b"o" * 32) == b"o" * 32


def test_a_save_that_is_refused_leaves_no_key_behind_and_other_books_can_be_saved(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    _cid, bk = s.create_book(CUST, signer=CUST)
    with monkeypatch.context() as m:
        m.setattr(type(s), "save_keyring", lambda self, *a, **k: (_ for _ in ()).throw(ValueError("refused")))
        with pytest.raises(ValueError, match="refused"):
            s.mint_book_key(bk)
    assert bk not in s.keyring.book_uuids()
    _cid, _other, key = s.provision_book(CUST, signer=CUST)
    assert key and s.mint_book_key(bk) == s.escrowed_key(bk)          # the one that was filed


def test_a_saved_keyring_that_cannot_be_read_makes_nothing(tmp_path):
    s = _stack(tmp_path)
    _found(s)
    with open(s.keyring_paths[0], "w") as f:
        f.write("{")
    before = s.mnembook._client._cid
    with pytest.raises(LookupError, match="saved keyring could not be read"):
        s.provision_book(CUST, signer=CUST)
    assert s.mnembook._client._cid == before


def test_a_key_that_cannot_be_settled_is_in_no_keyring(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    with monkeypatch.context() as m:
        m.setattr(type(s), "apply_escrow", lambda *a, **k: (_ for _ in ()).throw(OSError("no node")))
        with pytest.raises(LookupError, match="no node"):
            s.mint_book_key_once("bk")
    assert "bk" not in s.keyring.book_uuids() and s.escrowed_key("bk") is None
    monkeypatch.setattr(s.mnembook, "principal_channel_of", lambda *_a: None)
    with pytest.raises(LookupError, match="cannot be read"):
        s.settle_escrow("bk", b"o" * 32)
    with pytest.raises(LookupError, match="holds escrow records, so there may be one"):
        s.escrowed_key("bk")                                      # never "there is none"


def test_no_key_bytes_reach_any_stored_blob_or_the_index(tmp_path):
    s = _stack(tmp_path)
    r = _found(s)
    s.provision_book(CUST, signer=CUST)
    keys = [s.key_for(b) for b in s.keyring.book_uuids()]
    needles = [n for k in keys for n in (k, k.hex().encode(), k.hex().upper().encode())]
    blobs = [p.read_bytes() for p in (tmp_path / "store").rglob("*") if p.is_file()]
    blobs += [p.read_bytes() for p in tmp_path.glob("i.db*") if p.is_file()]
    assert blobs and len(blobs) > 5
    for blob in blobs:
        for n in needles:
            assert n not in blob


def test_key_delivery_refuses_the_home_key_to_anyone_but_the_custodian(tmp_path, caplog):
    from custodian_toolbox.deliverers import KeyDeliverer
    s = _stack(tmp_path)
    r = _found(s)
    d = KeyDeliverer(s, CUST, verify=lambda *a: True)
    with caplog.at_level(logging.ERROR):
        assert d.try_deliver(r["inv_book_uuid"], "5Stranger") is False
    assert "escrow home key" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        d.try_deliver(r["req_book_uuid"], "5Stranger")           # another book: not refused by THIS guard
    assert "escrow home key" not in caplog.text


def test_every_production_key_mint_goes_through_mint_book_key():
    """`keyring.set(...)` is how a key enters a keyring; escrow hooks `Stack.mint_book_key`. So a production
    call of `.keyring.set(` anywhere else would mint a key the chain never sees. Parsed, not grepped."""
    offenders = []
    for path in (REPO / "services").rglob("*.py"):
        if "/tests/" in str(path) or "/.venv/" in str(path) or "_deploy" in str(path):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "set"
                        and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "keyring"):
                    offenders.append(f"{path.relative_to(REPO)}::{fn.name}")
    # PQ4: `adopt_successor` pins the NEW HOME KEY, which is no book key to escrow: it is granted v2 to the PQ seed and
    # reopened from the chain before it is set. `merge_escrowed` sets keys it has just read from the escrow, so each is
    # escrowed already (tests of both in services/bootstrap/tests/test_home_successor.py). `_hold_key` keeps what
    # `mint_book_key` settled or `take_escrowed_key` read; `refresh_keyring` takes keys another process saved.
    assert sorted(set(offenders)) == ["services/bootstrap/bootstrap/home_move.py::adopt_successor",
                                      "services/bootstrap/bootstrap/home_move.py::merge_escrowed",
                                      "services/bootstrap/bootstrap/stack.py::_hold_key",
                                      "services/bootstrap/bootstrap/stack.py::refresh_keyring"], offenders


def test_build_live_stack_escrows_by_default_from_its_signer(monkeypatch):
    import sys
    import types
    from custodian_toolbox import livestack
    seen = {}
    monkeypatch.setitem(sys.modules, "mnembook.client", types.SimpleNamespace(dial_substrate=lambda url: None))
    monkeypatch.setitem(sys.modules, "bootstrap.stack",
                        types.SimpleNamespace(build_stack=lambda cfg, **kw: seen.update(kw) or
                                              types.SimpleNamespace(inventory=None)))
    monkeypatch.setitem(sys.modules, "bootstrap.plan", types.SimpleNamespace(default_config=lambda *a, **k: 0))
    monkeypatch.setitem(sys.modules, "content.index_sync", types.SimpleNamespace(pusher_from_env=lambda **k: None))
    monkeypatch.setitem(sys.modules, "content.keyring",
                        types.SimpleNamespace(KeyRing=types.SimpleNamespace(load=lambda p: None)))
    signer = types.SimpleNamespace(ss58_address=CUST, seed_hex=SEED, sign=lambda m: b"")
    for var in ("MNEM_OPERATOR_PQ_NATIVE_SINCE", "MNEM_OPERATOR_PQ_WORDS", "MNEM_OPERATOR_PQ_WORDS_FILE"):
        monkeypatch.delenv(var, raising=False)
    livestack.build_live_stack(rpc="ws://node:9944", signer=signer)
    assert seen["escrow"].custodian == CUST and seen["escrow"].recovery_public == PUB
    livestack.build_live_stack(rpc="ws://node:9944",               # a dev-URI signer: builds, escrow UNSET
                               signer=types.SimpleNamespace(ss58_address=CUST, seed_hex=None, sign=lambda m: b""))
    assert seen["escrow"] is None                                     # → any per-book mint refuses (D3)
    livestack.build_live_stack(rpc="ws://node:9944", signer=signer, escrow=False)
    assert seen["escrow"] is False


def test_build_live_stack_escrows_a_born_native_custodian_to_its_pq_seed(monkeypatch):
    """Build plan N2: a custodian born post-quantum native gets the PQ-seed config (home grant v2), and one without
    its PQ seed is REFUSED, never quietly given the account-seed config."""
    import sys
    import types
    sub = pytest.importorskip("substrateinterface")
    from content.escrow import recovery_keypair_from_pq_seed
    from custodian_toolbox import livestack
    seen = {}
    monkeypatch.setitem(sys.modules, "mnembook.client", types.SimpleNamespace(dial_substrate=lambda url: None))
    monkeypatch.setitem(sys.modules, "bootstrap.stack",
                        types.SimpleNamespace(build_stack=lambda cfg, **kw: seen.update(kw) or
                                              types.SimpleNamespace(inventory=None)))
    monkeypatch.setitem(sys.modules, "bootstrap.plan", types.SimpleNamespace(default_config=lambda *a, **k: 0))
    monkeypatch.setitem(sys.modules, "content.index_sync", types.SimpleNamespace(pusher_from_env=lambda **k: None))
    monkeypatch.setitem(sys.modules, "content.keyring",
                        types.SimpleNamespace(KeyRing=types.SimpleNamespace(load=lambda p: None)))
    for var in ("MNEM_OPERATOR_PQ_NATIVE_SINCE", "MNEM_OPERATOR_PQ_WORDS", "MNEM_OPERATOR_PQ_WORDS_FILE"):
        monkeypatch.delenv(var, raising=False)
    kp = sub.Keypair.create_from_mnemonic(sub.Keypair.generate_mnemonic(), ss58_format=42)
    pq = sub.Keypair.generate_mnemonic(words=24)
    livestack.build_live_stack(rpc="ws://node:9944", signer=kp, pq_seed=pq, pq_native_since="2026-12-17T00:00:00Z")
    assert seen["escrow"].recovery_public == recovery_keypair_from_pq_seed(pq)[1]
    assert seen["escrow"].recovery_hybrid_public is not None
    with pytest.raises(ValueError, match="born post-quantum native"):
        livestack.build_live_stack(rpc="ws://node:9944", signer=kp, pq_native_since="2026-12-17T00:00:00Z")
    livestack.build_live_stack(rpc="ws://node:9944", signer=kp, pq_seed=pq)      # no marker: account-seed config
    assert seen["escrow"].recovery_hybrid_public is None
    # the caller passes nothing: the environment's wiring is read, as ops/app.py and the autoapprover read it
    monkeypatch.setenv("MNEM_OPERATOR_PQ_NATIVE_SINCE", "2026-12-17T00:00:00Z")
    monkeypatch.setenv("MNEM_OPERATOR_PQ_WORDS", pq)
    livestack.build_live_stack(rpc="ws://node:9944", signer=kp)
    assert seen["escrow"].recovery_hybrid_public is not None
    monkeypatch.delenv("MNEM_OPERATOR_PQ_WORDS")
    with pytest.raises(ValueError, match="born post-quantum native"):
        livestack.build_live_stack(rpc="ws://node:9944", signer=kp)


# ---- gate round 1 (#938 review) -------------------------------------------------------------------------

def test_a_copied_escrow_leaf_does_not_open_as_another_books_key(tmp_path):
    """Replay: B1's entry copied verbatim to B2's path must NOT open as B2's key."""
    s = _stack(tmp_path)
    r = _found(s)
    _c1, b1, k1 = s.provision_book(CUST, signer=CUST)
    _c2, b2, _k2 = s.provision_book(CUST, signer=CUST)
    home = (r["inv_cid"], r["inv_book_uuid"])
    b = _home(s, *home)
    leaf = json.loads(b.read_public(escrow_leaf_path(b1)))
    s.apply_escrow(home, s.mnembook.channel_custodian_metadata(home[0]),
                   {escrow_leaf_path(b2): (leaf, "/ytypes/escrowed_key/", b2)})
    out = _open_with_words(s, *home)
    assert b2 in out["failed"] and out["keys"].get(b2) != k1


def test_the_escrow_anchor_is_pinned_and_never_clobbers_another_writer(tmp_path):
    s = _stack(tmp_path)
    r = _found(s)
    home = (r["inv_cid"], r["inv_book_uuid"])
    s.escrow = False
    _c, bk, _k = s.provision_book(CUST, signer=CUST)            # minted, not escrowed
    s.escrow = EscrowConfig(custodian=CUST, signer=CUST, recovery_public=PUB)
    base, want = s.plan_escrow(home)
    other = _home(s, *home)                                     # another writer moves the home book
    other.file_record({"ytype": "/ytypes/keygrants/", "ytype_label": "Key Grants", "name": "o", "label": "o",
                       "description": "o", "uuid": home[1], "graph": [], "book_uuid": home[1], "grants": {}},
                      "/keyring/other.yobj", signer=CUST, ytype="/ytypes/keygrants/", public=True)
    other.anchor(signer=CUST, committed_at="t7", from_root=base)
    with pytest.raises(Exception, match="Mismatch"):
        s.apply_escrow(home, base, want)
    assert "/keyring/other.yobj" in _home(s, *home).leaf_map()  # the other writer's leaf survived


def test_a_read_back_that_does_not_match_makes_no_key(tmp_path, monkeypatch):
    from content.databook import Databook
    s = _stack(tmp_path)
    _found(s)
    real = Databook.read_public

    def lying(self, path):
        raw = real(self, path)
        if "/keyring/escrow/" in path:
            y = json.loads(raw)
            y["sealed"] = f"{int(y['sealed'][:2], 16) ^ 0xff:02x}" + y["sealed"][2:]     # always another byte
            return json.dumps(y).encode()
        return raw

    monkeypatch.setattr(Databook, "read_public", lying)
    held = s.keyring.book_uuids()
    with pytest.raises(Exception, match="does not open with this home key"):
        s.provision_book(CUST, signer=CUST)
    assert s.keyring.book_uuids() == held


def test_an_unreachable_home_refuses_before_a_channel_is_made(tmp_path):
    s = _stack(tmp_path)
    r = _found(s)
    s.mnembook._client.actants[r["inv_cid"]].discard(CUST)      # the custodian lost its seat in its own book
    before = s.mnembook._client._cid
    with pytest.raises(LookupError, match="custodian-not-seated"):
        s.provision_book(CUST, signer=CUST)
    assert s.mnembook._client._cid == before


def test_a_book_the_chain_does_not_show_gets_no_key_while_founding(tmp_path):
    s = _stack(tmp_path)                                         # a node that is behind, or another chain's book
    with pytest.raises(LookupError, match="may be behind"):
        s.mint_book_key("not-a-chain-book")
    assert s.keyring.book_uuids() == [] and s.escrow_pending == []


def test_d3_refuses_before_any_channel_is_created(tmp_path):
    s = _stack(tmp_path, escrow=None)
    chain = s.mnembook._client
    before = chain._cid
    with pytest.raises(ValueError, match="no keyring ESCROW configured"):
        s.provision_book(CUST, signer=CUST)
    assert chain._cid == before                                 # no half-made book


def test_join_accept_existing_refuses_the_home_book_through_the_production_LiveStack(tmp_path):
    """Gate round 2: production hands the tools a LiveStack ADAPTER, which has no escrow surface; the D5 guard
    must reach the raw Stack or it never fires."""
    from custodian_toolbox.livestack import LiveStack
    from custodian_toolbox.tools.onboarding import refuse_escrow_home
    s = _stack(tmp_path)
    r = _found(s)
    live = LiveStack(s, CUST)
    assert not hasattr(live, "escrow_home_book")                # the adapter really lacks it
    with pytest.raises(ValueError, match="escrow home"):
        refuse_escrow_home(live, r["inv_book_uuid"], where="join_accept")
    refuse_escrow_home(live, r["req_book_uuid"], where="join_accept")      # another book: allowed
    s.mnembook._client.inventory_channel.pop(CUST)              # the home can no longer be resolved...
    s.escrow_home_book = lambda: (_ for _ in ()).throw(RuntimeError("rpc down"))
    with pytest.raises(ValueError, match="cannot resolve"):     # ...so it fails CLOSED
        refuse_escrow_home(live, r["req_book_uuid"], where="join_accept")


def test_join_accept_uses_the_guard_on_its_existing_path():
    """The guard is CALLED from join_accept's `existing` branch (an invocation, not just a definition)."""
    import inspect

    from custodian_toolbox.tools import onboarding
    # join_accept is a thin wrapper (it holds the SeatTrace) over _join_accept, which carries the body: the
    # wrapper must delegate to it, and the body must call the guard in the `existing` branch itself
    assert "_join_accept(" in inspect.getsource(onboarding.join_accept)
    src = inspect.getsource(onboarding._join_accept)
    branch = src[src.index("if existing:"):src.index("else:", src.index("if existing:"))]
    assert 'refuse_escrow_home(stack, book_uuid, where="join_accept")' in branch


def test_a_key_saved_in_one_place_only_is_saved_in_all_before_it_is_used(tmp_path, monkeypatch):
    from content.keyring import KeyRing
    s = _stack(tmp_path)
    _found(s)
    first, second = str(tmp_path / "one-test-keyring.json"), str(tmp_path / "two-test-keyring.json")
    s.keyring.save(first)
    s.keyring.save(second)
    s.keyring_paths = (first, second)
    _cid, bk = s.create_book(CUST, signer=CUST)
    real = KeyRing.save

    def save(self, path, *a, **k):
        if path == second:
            raise OSError("the backup is not there")
        return real(self, path, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(KeyRing, "save", save)
        for ask in (s.mint_book_key, s.mint_book_key, s.find_book_key, lambda b: (s.refresh_keyring(), s.mint_book_key(b))):
            with pytest.raises(OSError):
                ask(bk)
            assert bk not in s.keyring.book_uuids()
        s.keyring.save(first, merge=True)                         # takes the key in from the file, by the side door
        assert bk in s.keyring.book_uuids()
        for ask in (s.find_book_key, s.mint_book_key):
            with pytest.raises(OSError):
                ask(bk)
    key = s.find_book_key(bk)
    assert key == s.escrowed_key(bk) and all(KeyRing.load(p).key_for(bk) == key for p in (first, second))


def test_a_refused_save_while_founding_leaves_nothing_pending(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(type(s), "save_keyring", lambda self, *a, **k: (_ for _ in ()).throw(ValueError("refused")))
        with pytest.raises(ValueError, match="refused"):
            s.mint_book_key(s.create_book(CUST, signer=CUST)[1])
    assert s.escrow_pending == []
    _found(s)
    assert s.escrow_pending == []


def test_a_book_with_content_gets_no_key_while_the_escrow_home_is_not_found(tmp_path):
    s = _stack(tmp_path)
    r = _found(s)
    _cid, bk, _k = s.provision_book(CUST, signer=CUST)
    book = s.open_book(bk, _cid, key=s.key_for(bk))
    book.file_leaf("/a.txt", b"x", signer=CUST)
    book.anchor(signer=CUST, committed_at="t")
    _lose_key(s, bk)
    s.escrow = EscrowConfig(custodian="5somebodyelse", signer=CUST, recovery_public=PUB)
    with pytest.raises(LookupError, match="No key was made"):
        s.mint_book_key(bk)


def test_a_failed_filing_of_a_key_in_use_says_to_keep_it(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    s.escrow, cfg = False, s.escrow
    _cid, bk, key = s.provision_book(CUST, signer=CUST)
    s.escrow = cfg
    monkeypatch.setattr(type(s), "apply_escrow", lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    with pytest.raises(LookupError, match="still holds the key: keep it"):
        s.mint_book_key(bk)
    assert s.key_for(bk) == key


def test_an_unfinished_book_never_takes_the_rings_shared_key(tmp_path):
    from content.keyring import KeyRing
    s = _stack(tmp_path)
    _found(s)
    s.keyring = KeyRing(dict(s.keyring._keys), default=b"d" * 32)
    cid, bk = s.create_book(CUST, signer=CUST)
    key = s.finish_book_key(bk, cid)
    assert key != b"d" * 32 and key == s.key_for(bk) == s.escrowed_key(bk)


def test_a_mark_left_by_a_refused_save_never_makes_the_shared_key_a_books_own(tmp_path):
    from content.keyring import KeyRing
    s = _stack(tmp_path)
    _found(s)
    s.keyring = KeyRing(dict(s.keyring._keys), default=b"d" * 32)
    _cid, bk = s.create_book(CUST, signer=CUST)
    s.half_saved.add(bk)
    s.find_book_key(bk)
    assert bk not in s.keyring.book_uuids()


# ---- no principal book on the chain: an archive without an escrow home, or a home that was not found ----

def _no_pointer(s, monkeypatch):
    monkeypatch.setattr(s.mnembook, "principal_channel_of", lambda *_a: None)


def _refused(s, monkeypatch, match):
    """No key, and nothing written: no channel, no key in the ring, no file changed, no filing. By every way in."""
    _cid, bk = s.create_book(CUST, signer=CUST)
    chain, held = s.mnembook._client, s.keyring.book_uuids()
    channels, roots = chain._cid, dict(chain.custodian_metadata)
    files = {p: open(p).read() for p in s.keyring_paths if os.path.exists(p)}
    for ask in (lambda: s.provision_book(CUST, signer=CUST), lambda: s.mint_book_key(bk), lambda: s.find_book_key(bk),
                lambda: s.finish_book_key(bk, _cid)):
        with pytest.raises(LookupError, match=match):
            ask()
    assert chain._cid == channels and dict(chain.custodian_metadata) == roots and s.keyring.book_uuids() == held
    assert {p: open(p).read() for p in files} == files and s.escrow_pending == []


def test_a_home_that_is_not_found_but_was_filed_in_refuses(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    _no_pointer(s, monkeypatch)
    _refused(s, monkeypatch, "holds escrow records, so there may be one")


def test_the_refusal_says_how_the_custodian_gets_its_own_home_back_and_that_works(tmp_path):
    s = _stack(tmp_path)
    home = _found(s)["inv_cid"]
    s.mnembook._client.inventory_channel.pop(CUST)
    with pytest.raises(LookupError) as exc:
        s.provision_book(CUST, signer=CUST)
    said = str(exc.value)
    assert said.index("ask again first") < said.index("and you are sure that it is the home")
    assert f"{CUST} points itself at it: set_principal_channel({home})" in said
    assert "nobody else was ever given its key (the chain shows only who is seated now)" in said
    s.mnembook.set_principal_channel(channel_id=home, signer=CUST)
    _cid, bk, key = s.provision_book(CUST, signer=CUST)
    assert s.escrowed_key(bk) == key


def test_the_refusal_tells_another_custodians_home_from_ones_own(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    home = _found(s)["inv_cid"]
    _no_pointer(s, monkeypatch)
    real = s.mnembook.channel_configurator
    monkeypatch.setattr(s.mnembook, "channel_configurator", lambda c: "5Other" if c == home else real(c))
    with pytest.raises(LookupError, match="if it is another custodian's, take this one's seat on it away") as exc:
        s.provision_book(CUST, signer=CUST)
    assert "set_principal_channel" not in str(exc.value)             # never: point at somebody else's book


def test_the_refusal_never_points_the_custodian_at_the_book_the_escrow_moved_to(tmp_path, monkeypatch):
    from content.home_successor import PREDECESSOR_PATH
    s = _stack(tmp_path)
    r = _found(s)
    book = _home(s, r["inv_cid"], r["inv_book_uuid"])
    book.file_leaf(PREDECESSOR_PATH, b"{}", signer=CUST)
    book.anchor(signer=CUST, committed_at="t1")
    _no_pointer(s, monkeypatch)
    with pytest.raises(LookupError, match="Load the current keyring") as exc:
        s.provision_book(CUST, signer=CUST)
    assert "set_principal_channel" not in str(exc.value)


def shown_whole(said):
    """A hosted toolbox cuts an error at 600 characters, and takes a long run of plain words for a seed phrase."""
    import re
    longest = re.sub(r"(ch|channel\()\d+", r"\g<1>12345", said.replace(CUST, "5" + "x" * 47))
    assert len(longest) <= 550, (len(longest), longest)
    run = re.search(r"(?<![A-Za-z])[A-Za-z]{3,8}(?:[\s,;.:!?'-]{1,6}[A-Za-z]{3,8}){11,}(?![A-Za-z])", longest)
    assert run is None, run[0]


@pytest.mark.parametrize("state", ["own", "member", "other", "successor", "pinned", "unseated", "moved"])
def test_every_refusal_fits_where_it_is_shown(tmp_path, monkeypatch, state):
    from content.home_successor import PREDECESSOR_PATH, pin_name
    s = _stack(tmp_path)
    if state == "member":
        _member_book(s)
    else:
        r = _found(s)
        home = r["inv_cid"]
        if state == "successor":
            book = _home(s, home, r["inv_book_uuid"])
            book.file_leaf(PREDECESSOR_PATH, b"{}", signer=CUST)
            book.anchor(signer=CUST, committed_at="t1")
        if state in ("pinned", "moved"):
            s.keyring.set(pin_name(r["inv_book_uuid"]), b"p" * 32)
        if state in ("unseated", "moved"):
            s.mnembook.remove_actant(home, CUST, signer=CUST)
        else:
            _no_pointer(s, monkeypatch)
        if state == "other":
            real = s.mnembook.channel_configurator
            monkeypatch.setattr(s.mnembook, "channel_configurator", lambda c: "5Other" if c == home else real(c))
    with pytest.raises(EscrowRefused) as exc:
        s.require_escrow("own request book")
    shown_whole(str(exc.value))


def _member_book(s):
    """A member's principal book as `join_accept` makes it, on an archive older than the escrow."""
    from content.escrow import ESCROWED_KEY_TYPE_DOC, ESCROWED_KEY_YTYPE, escrow_key_yobj, escrow_leaf_path
    s.escrow, cfg = False, s.escrow
    cid, bk, key = s.provision_book(CUST, signer=CUST, writers=("5Member",), readers=("5Member",))
    some = "00000000-0000-4000-8000-000000000001"
    book = s.open_book(bk, cid, key=key)
    book.define_type(ESCROWED_KEY_TYPE_DOC, signer="5Member")
    book.file_record(escrow_key_yobj(some, b"z" * 32, home_book_uuid=bk, home_key=key), escrow_leaf_path(some),
                     signer="5Member", ytype=ESCROWED_KEY_YTYPE, public=True)
    book.anchor(signer="5Member", committed_at="t")
    s.escrow = cfg
    return cid


def test_a_members_book_with_an_escrow_record_is_never_named_as_the_home(tmp_path):
    s = _stack(tmp_path)
    _member_book(s)
    with pytest.raises(LookupError, match="must not point at it. It is not the custodian's alone") as exc:
        s.require_escrow("x")
    assert "set_principal_channel" not in str(exc.value)


@pytest.mark.parametrize("why", ["a writer", "a reader", "no seat of its own", "no key here", "another book has its key", "the default key",
                                 "another configurator"])
def test_a_book_others_can_open_is_not_fit_for_the_escrow_home(tmp_path, monkeypatch, why):
    s = _stack(tmp_path)
    s.escrow, cfg = False, s.escrow
    cid, bk, key = s.provision_book(CUST, signer=CUST)
    s.escrow = cfg
    assert s.fit_for_escrow_home(cid)
    if why == "a writer":
        s.mnembook.add_actant(cid, "5Member", signer=CUST)
    elif why == "a reader":
        s.mnembook.add_listener(cid, "5Member", signer=CUST)
    elif why == "no seat of its own":
        s.mnembook.remove_actant(cid, CUST, signer=CUST)
    elif why == "no key here":
        s.keyring._keys.pop(bk)
    elif why == "another book has its key":
        s.keyring.set("00000000-0000-4000-8000-000000000001", key)
    elif why == "the default key":
        s.keyring._default = key
    else:
        monkeypatch.setattr(s.mnembook, "channel_configurator", lambda _c: "5Other")
    assert not s.fit_for_escrow_home(cid)


def test_a_record_that_only_names_a_predecessor_makes_no_escrow_home(tmp_path):
    from content.home_successor import PREDECESSOR_PATH
    s = _stack(tmp_path)
    s.escrow, cfg = False, s.escrow
    cid, bk, key = s.provision_book(CUST, signer=CUST)
    book = s.open_book(bk, cid, key=key)
    book.file_leaf(PREDECESSOR_PATH, b"{}", signer=CUST)
    book.anchor(signer=CUST, committed_at="t")
    s.escrow = cfg
    s.require_escrow("x")


def test_after_a_move_the_refusal_names_the_book_the_seat_is_needed_on(tmp_path):
    from content.book_id import book_uuid
    from content.home_successor import pin_name
    s = _stack(tmp_path)
    old = _found(s)["inv_cid"]
    cid = s.mnembook.create_channel(CUST, signer=CUST)
    bk = book_uuid(s.mnembook.genesis_hash(), cid)
    s.mnembook.set_book_uuid(cid, bk, signer=CUST)
    s.keyring.set(pin_name(bk), b"p" * 32)
    with pytest.raises(EscrowRefused, match=f"ask again first. The escrow moved to {bk}: that is the book") as exc:
        s.require_escrow("x")
    assert f"ch{old}" not in str(exc.value) and "set_principal_channel" not in str(exc.value)


def test_a_principal_book_pointer_that_was_moved_away_is_named(tmp_path):
    s = _stack(tmp_path)
    home = _found(s)["inv_cid"]
    other = s.mnembook.create_channel("5Other", signer="5Other")
    s.mnembook.set_principal_channel(channel_id=other, signer=CUST)
    with pytest.raises(LookupError, match=f"{CUST} points at ch{other} as its principal book"):
        s.provision_book(CUST, signer=CUST)
    s.mnembook.set_principal_channel(channel_id=home, signer=CUST)
    s.provision_book(CUST, signer=CUST)


def test_a_home_that_is_not_found_but_is_pinned_refuses(tmp_path, monkeypatch):
    from content.home_successor import pin_name
    s = _stack(tmp_path)
    s.keyring.set(pin_name("0b1f3c55-1111-5222-8333-444455556677"), b"p" * 32)      # it names no book on this chain
    _refused(s, monkeypatch, "pins an escrow home, so there is one")


def test_a_book_that_may_be_the_home_and_cannot_be_read_refuses(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    _no_pointer(s, monkeypatch)
    real = type(s).open_book

    def broken(self, *a, **k):
        book = real(self, *a, **k)
        book.load = lambda *_a, **_k: (_ for _ in ()).throw(OSError("store down"))
        return book
    monkeypatch.setattr(type(s), "open_book", broken)
    _refused(s, monkeypatch, "could not be read")


def test_a_chain_read_that_fails_is_never_no_home(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    _cid, bk = s.create_book(CUST, signer=CUST)
    monkeypatch.setattr(s.mnembook, "principal_channel_of", lambda *_a: (_ for _ in ()).throw(OSError("node down")))
    held = s.keyring.book_uuids()
    for ask in (s.mint_book_key, s.find_book_key):
        with pytest.raises(Exception, match="node down"):
            ask(bk)
    assert s.keyring.book_uuids() == held


def test_an_archive_that_never_had_a_home_goes_by_its_saved_keyring(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    s.escrow, cfg = False, s.escrow
    _cid, old, _key = s.provision_book(CUST, signer=CUST)                             # from before the escrow, in use
    book = s.open_book(old, _cid, key=s.key_for(old))
    book.file_leaf("/a.txt", b"x", signer=CUST)
    book.anchor(signer=CUST, committed_at="t")
    s.escrow = cfg
    _cid, bk, key = s.provision_book(CUST, signer=CUST)
    s.keyring._keys.pop(bk)                                                          # another process: only the files have it
    assert s.finish_book_key(bk, _cid) == s.mint_book_key(bk) == key
    cid, unborn = s.create_book(CUST, signer=CUST)
    assert s.escrowed_key(unborn) is None
    assert s.finish_book_key(unborn, cid) == s.key_for(unborn) and unborn in s.keyring.book_uuids()
    reads = []
    real = type(s).open_book
    monkeypatch.setattr(type(s), "open_book", lambda self, *a, **k: reads.append(a) or real(self, *a, **k))
    s.provision_book(CUST, signer=CUST)
    assert reads == []                                                               # a root is looked at once


def _in_escrow_only(s):
    """A book with nothing in it yet whose key is in the escrow, and in no keyring this hand can read."""
    from content.keyring import KeyRing
    cid, bk, _key = s.provision_book(CUST, signer=CUST)
    s.keyring = KeyRing({b: s.keyring.key_for(b) for b in s.keyring.book_uuids() if b != bk})
    for p in s.keyring_paths:
        if os.path.exists(p):
            os.unlink(p)
            s.keyring.save(p)
    return cid, bk


@pytest.mark.parametrize("why", ["another custodian is set up", "no seat on the home", "only its home grant is left"])
def test_a_key_in_a_home_this_hand_does_not_recognise_is_never_made_twice(tmp_path, monkeypatch, why):
    from content.escrow import escrow_paths
    s = _stack(tmp_path)
    home = _found(s)["inv_cid"]
    cid, bk = _in_escrow_only(s)
    if why == "another custodian is set up":
        s.escrow = EscrowConfig(custodian="5Second", signer="5Second", recovery_public=PUB)
    else:
        _no_pointer(s, monkeypatch)
    if why == "no seat on the home":
        real = s.mnembook.channel_actants
        monkeypatch.setattr(s.mnembook, "channel_actants", lambda c: [] if c == home else real(c))
        monkeypatch.setattr(s.mnembook, "channel_configurator", lambda _c: "5Other")
    if why == "only its home grant is left":
        book = _home(s, home, s.mnembook.channel_book_uuid(home) if hasattr(s.mnembook, "channel_book_uuid") else _uuid_of(s, home))
        book.unfile_records(list(escrow_paths(book.leaf_map()).values()))
        book.anchor(signer=CUST, committed_at="t9", from_root=s.mnembook.channel_custodian_metadata(home))
    held = s.keyring.book_uuids()
    for ask in (lambda: s.find_book_key(bk), lambda: s.finish_book_key(bk, cid), lambda: s.mint_book_key(bk)):
        with pytest.raises(LookupError, match="No key was made"):
            ask()
    assert s.keyring.book_uuids() == held


def _uuid_of(s, cid):
    from content.book_id import book_uuid
    return book_uuid(s.mnembook.genesis_hash(), cid)


def test_a_book_whose_key_is_lost_or_a_members_keyring_does_not_stop_an_archive_without_a_home(tmp_path):
    from content.keyring import KeyRing
    s = _stack(tmp_path)
    s.escrow, cfg = False, s.escrow
    cid, bk, key = s.provision_book(CUST, signer=CUST)
    book = s.open_book(bk, cid, key=key)
    book.file_leaf("/a.txt", b"x", signer=CUST)
    book.file_leaf("/keyring/some-book.yobj", b"{}", signer=CUST)                      # where a member's keys are delivered
    book.anchor(signer=CUST, committed_at="t")
    s.escrow = cfg
    s.keyring = KeyRing({"0b1f3c55-1111-5222-8333-444455556699": b"q" * 32})
    s.keyring_paths = (str(tmp_path / "new-dep-keyring.json"),)
    s.provision_book(CUST, signer=CUST)
    assert _found(s) and s.escrow_home() is not None and s.escrow_pending == []


def test_a_second_custodian_can_found(tmp_path):
    s = _stack(tmp_path)
    _found(s)
    s.escrow = EscrowConfig(custodian="5Second", signer="5Second", recovery_public=PUB)
    assert _found(s, "5Second") and s.escrow_pending == []
