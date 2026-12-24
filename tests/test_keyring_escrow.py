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
from bootstrap.stack import build_stack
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


def test_a_failed_filing_keeps_the_book_and_the_pending_entry_and_the_next_mint_heals(tmp_path, monkeypatch,
                                                                                     caplog):
    from content.databook import Databook
    s = _stack(tmp_path)
    r = _found(s)
    real = Databook.anchor
    calls = {"n": 0}

    def flaky(self, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated CAS loss")
        return real(self, **kw)

    monkeypatch.setattr(Databook, "anchor", flaky)
    with caplog.at_level(logging.ERROR, logger="mnem.stack"):
        cid, bk, key = s.provision_book(CUST, signer=CUST)       # the BOOK is still created (D2)
    assert s.key_for(bk) == key and bk in s.escrow_pending
    assert "keyring escrow" in caplog.text and "FAILED" in caplog.text
    # the failure did not report success
    assert escrow_leaf_path(bk) not in _home(s, r["inv_cid"], r["inv_book_uuid"]).leaf_map()
    cid2, bk2, key2 = s.provision_book(CUST, signer=CUST)       # the next mint flushes BOTH
    assert s.escrow_pending == []
    keys = _open_with_words(s, r["inv_cid"], r["inv_book_uuid"])["keys"]
    assert keys[bk] == key and keys[bk2] == key2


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


def test_a_re_mint_supersedes_the_stale_escrow_entry(tmp_path):
    """project_flow's adopt-or-complete repair re-mints a book whose first key was lost before the keyring
    persisted. The first mint already escrowed key 1; the re-mint must REPLACE it, or a words-only recovery
    opens a key that seals nothing."""
    s = _stack(tmp_path)
    r = _found(s)
    cid, bk, first = s.provision_book(CUST, signer=CUST)
    _lose_key(s, bk)                                      # the crash: key 1 never reached the keyring
    second = s.mint_book_key(bk)                                 # the repair re-mint
    assert second != first and s.escrow_pending == []
    keys = _open_with_words(s, r["inv_cid"], r["inv_book_uuid"])["keys"]
    assert keys[bk] == second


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


def test_a_key_dropped_from_the_escrow_as_it_is_made_says_so(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    _found(s)
    monkeypatch.setattr(type(s), "settle_escrow", lambda self, uuid, key: key)
    with pytest.raises(LookupError, match="left the escrow"):
        s.mint_book_key_once("bk")
    assert "bk" not in s.keyring.book_uuids()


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
    with pytest.raises(LookupError, match="cannot be read"):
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
    # escrowed already (tests of both in services/bootstrap/tests/test_home_successor.py). So does `take_escrowed_key`.
    assert sorted(set(offenders)) == ["services/bootstrap/bootstrap/home_move.py::adopt_successor",
                                      "services/bootstrap/bootstrap/home_move.py::merge_escrowed",
                                      "services/bootstrap/bootstrap/stack.py::mint_book_key",
                                      "services/bootstrap/bootstrap/stack.py::take_escrowed_key"], offenders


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


def test_a_read_back_that_does_not_match_keeps_the_books_pending(tmp_path, monkeypatch, caplog):
    from content.databook import Databook
    s = _stack(tmp_path)
    _found(s)
    real = Databook.read_public

    def lying(self, path):
        raw = real(self, path)
        if "/keyring/escrow/" in path:
            y = json.loads(raw)
            y["sealed"] = "00" + y["sealed"][2:]
            return json.dumps(y).encode()
        return raw

    monkeypatch.setattr(Databook, "read_public", lying)
    with caplog.at_level(logging.ERROR, logger="mnem.stack"):
        _c, bk, _k = s.provision_book(CUST, signer=CUST)
    assert bk in s.escrow_pending and "did not read back" in caplog.text


def test_an_unreachable_home_is_logged_not_silent(tmp_path, caplog):
    s = _stack(tmp_path)
    r = _found(s)
    s.mnembook._client.actants[r["inv_cid"]].discard(CUST)      # the custodian lost its seat in its own book
    with caplog.at_level(logging.ERROR, logger="mnem.stack"):
        _c, bk, _k = s.provision_book(CUST, signer=CUST)
    assert bk in s.escrow_pending and "CANNOT FILE (custodian-not-seated)" in caplog.text


def test_a_minted_key_for_a_book_not_on_this_chain_stays_pending(tmp_path, caplog):
    s = _stack(tmp_path)
    _found(s)
    with caplog.at_level(logging.ERROR, logger="mnem.stack"):
        s.mint_book_key("not-a-chain-book")
    assert s.escrow_pending == ["not-a-chain-book"] and "not on this chain" in caplog.text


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
