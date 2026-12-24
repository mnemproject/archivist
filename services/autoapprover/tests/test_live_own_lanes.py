"""The REAL `live_app`, assembled offline over a real stack, the chain double and a real keyring file, driven through /tick:
an operator's own request book (docs/design/request-books-post-quantum.md, RB2d) reaches the loop as it is wired live."""
import json
import os
import sys
from pathlib import Path

import pytest
from bootstrap.plan import default_config
from content.book_id import book_uuid
from content.keyring import KeyRing
from fastapi.testclient import TestClient
from physical.app_role import build_operator_seat
from physical.requests import build_request

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _metarium_fake import MetariumFake  # noqa: E402

NOW = "2026-12-22T00:00:00Z"


class World:
    def __init__(self, tmp_path, monkeypatch):
        import bootstrap.stack
        import mnembook.client
        from autoapprover import api
        from substrateinterface import Keypair
        words = Keypair.generate_mnemonic()                                       # throwaway, for this test alone
        self.cust = Keypair.create_from_mnemonic(words, ss58_format=42)
        self.alice = Keypair.create_from_mnemonic(Keypair.generate_mnemonic(), ss58_format=42)
        chain, self.keyring, db = MetariumFake(), str(tmp_path / "loop-keyring.json"), str(tmp_path / "i.db")
        monkeypatch.setattr(mnembook.client, "dial_substrate", lambda _url: chain)
        monkeypatch.setattr(api, "_today", lambda: "2026-12-22")
        cfg = default_config("local", storage_dir=str(tmp_path / "store"), index_db_path=db, inventory_channel_id=2,
                             inventory_book_uuid="x")
        self.st = bootstrap.stack.build_stack(cfg, chain_client=chain, keyring=KeyRing({"x": b"0" * 32}))
        mb = self.st.mnembook
        self.ch1, self.shared, self.policy, self.own = (
            mb.create_channel(self.cust.ss58_address, signer=self.cust) for _ in range(4))
        for c in (self.ch1, self.shared, self.policy, self.own):
            mb.set_book_uuid(c, self.uuid(c), signer=self.cust)
            mb.add_actant(c, self.cust.ss58_address, signer=self.cust)
            self.st.keyring.set(self.uuid(c), bytes([c]) * 32)
        mb.add_actant(self.own, self.alice.ss58_address, signer=self.cust)
        mb.set_principal_channel(channel_id=self.ch1, signer=self.cust)
        self.seats = self.st.conversation_book(self.uuid(self.ch1), self.ch1)
        self.seats.define_operator_seat_type(signer=self.cust, committed_at=NOW)
        self.save_keys(self.ch1, self.shared, self.policy)
        for k in list(os.environ):
            if k.startswith(("MNEM_", "AUTOAPPROVER_", "INTAKE_", "POSTOFFICE_")):
                monkeypatch.delenv(k)
        for k, v in {
            "MNEM_RPC": "ws://x", "MNEM_OPERATOR_MNEMONIC": words, "MNEM_KEYRING_PATH": self.keyring,
            "MNEM_STORE_DIR": str(tmp_path / "store"), "MNEM_INDEX_DB": db,
            "AUTOAPPROVER_REQUEST_CHANNEL": str(self.shared), "AUTOAPPROVER_REQUEST_BOOK_UUID": self.uuid(self.shared),
            "AUTOAPPROVER_POLICY_CHANNEL": str(self.policy), "AUTOAPPROVER_POLICY_BOOK_UUID": self.uuid(self.policy),
            "AUTOAPPROVER_STATE_DIR": str(tmp_path / "state"), "AUTOAPPROVER_SEAT_REGISTRY": self.registry(self.ch1),
        }.items():
            monkeypatch.setenv(k, v)
        self.app = lambda: TestClient(api.live_app(cursor_db_path=str(tmp_path / "c.sqlite")))

    def uuid(self, channel):
        return book_uuid(self.st.mnembook.genesis_hash(), channel)

    def registry(self, channel):
        return json.dumps({"custodian_principal_book": self.uuid(channel), "custodian_principal_channel": channel})

    def save_keys(self, *channels):
        KeyRing({self.uuid(c): bytes([c]) * 32 for c in channels}).save(self.keyring, merge=os.path.exists(self.keyring))

    def seat_alice(self):
        self.seats.file_operator_seat(
            build_operator_seat(self.alice.ss58_address, "writer", 77, seated_at=NOW, request_book=self.uuid(self.own),
                                request_channel=self.own), signer=self.cust, committed_at=NOW)

    def ask(self):
        who = self.alice.ss58_address
        book = self.st.conversation_book(self.uuid(self.own), self.own)
        book.define_request_type(signer=self.cust, committed_at=NOW)
        r = build_request("message", who, who, created_at=NOW, params={"body": "hello"})
        book.file_request(r, signer=self.alice, committed_at=NOW)
        return r


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_an_own_book_made_while_the_service_runs_is_read(w):
    app = w.app()
    assert app.post("/tick").json()["errors"] == []                       # nobody has one
    w.seat_alice()
    (error,) = app.post("/tick").json()["errors"]
    assert w.uuid(w.own) in error["error"] and "its asks wait" in error["error"]
    w.save_keys(w.own)                                                    # the toolbox saved its key since
    assert app.post("/tick").json()["errors"] == []                       # never anchored: empty, not a fault
    ask = w.ask()
    report = app.post("/tick").json()
    assert (report["seen"], report["routed"], report["errors"]) == (1, 1, [])
    (routed,) = app.get("/routed").json()
    assert (routed["uuid"], routed["request_book"]) == (ask["uuid"], w.uuid(w.own))
    assert w.uuid(w.own) in json.dumps(app.get("/healthz").json())


def test_a_named_ch1_the_chain_does_not_point_at_is_reported(w, monkeypatch):
    monkeypatch.setenv("AUTOAPPROVER_SEAT_REGISTRY", w.registry(w.policy))
    (error,) = w.app().post("/tick").json()["errors"]
    assert "the list of request books could not be read (LookupError)" in error["error"]


def test_the_live_loop_can_tell_a_requester_where_a_namespace_is(w, monkeypatch):
    from autoapprover import execute
    from bootstrap.correspondence_delivery import ResponseDeliverer
    made, real = [], execute.Executor
    monkeypatch.setattr(execute, "Executor", lambda **kw: made.append(kw) or real(**kw))
    w.app()
    assert isinstance(made[0]["deliver_response"].__self__, ResponseDeliverer)
