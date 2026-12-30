"""Expiring-invite gating: the join skill + deposit require a valid, unexpired invite; the cold surface
is a cacheable gate page; minting is custodian-gated; the door runs OPEN only when no secret is set."""
from fastapi.testclient import TestClient

from intake.app import create_app, mint_invite, verify_invite
from intake.store import InMemoryStore

DIRECTORY = {"mnembyte": {"genesis": "0x5082aad3", "ss58_format": 42}}
SECRET = "invite-hmac-secret"
NOW = 1_000_000


def _app(secret=SECRET):
    return create_app(InMemoryStore(), custodian_token="cap", invite_secret=secret,
                      now=lambda: NOW, directory=DIRECTORY)


def _valid_invite(ttl=3600):
    return mint_invite(SECRET, "mnembyte", ttl_seconds=ttl, now=NOW, jti="jti1")


# ---- pure crypto -------------------------------------------------------------------------------
def test_invite_roundtrip_and_failures():
    t = mint_invite(SECRET, "mnembyte", ttl_seconds=3600, now=NOW, jti="j")
    assert verify_invite(SECRET, t, "mnembyte", now=NOW + 10)[0] is True
    assert verify_invite(SECRET, t, "mnembyte", now=NOW + 99999)[0] is False   # expired
    assert verify_invite(SECRET, t, "other", now=NOW + 10)[0] is False         # wrong archive
    assert verify_invite("wrong", t, "mnembyte", now=NOW + 10)[0] is False     # forged/other secret
    assert verify_invite(SECRET, "", "mnembyte", now=NOW + 10)[0] is False     # missing


# ---- the join surface is invite-gated ----------------------------------------------------------
def test_join_page_without_invite_is_a_gate_page():
    r = TestClient(_app()).get("/join/mnembyte")
    assert r.status_code == 403
    assert "invite" in r.text.lower()
    assert "cache-control" in {k.lower() for k in r.headers}     # cold surface is cacheable


def test_join_page_with_valid_invite_serves_the_skill():
    inv = _valid_invite()
    r = TestClient(_app()).get(f"/join/mnembyte?invite={inv}", headers={"accept": "text/markdown"})
    assert r.status_code == 200
    assert 'pip install substrate-interface "cryptography>=50"' in r.text      # ML-KEM for the PQ seed (N2)
    assert inv in r.text                                          # invite woven into the deposit call
    assert "mnem-join/v2:" in r.text and "mnem-principal:" in r.text   # join_request 1.2.0's claim (N2)


def test_join_page_with_expired_invite_is_gated():
    inv = mint_invite(SECRET, "mnembyte", ttl_seconds=10, now=NOW - 100, jti="old")
    r = TestClient(_app()).get(f"/join/mnembyte?invite={inv}")
    assert r.status_code == 403 and "expired" in r.text.lower()


# ---- the deposit is invite-gated (the key control) ---------------------------------------------
def test_deposit_without_invite_is_403_before_any_work():
    r = TestClient(_app()).post("/join/mnembyte", json={"address": "5x", "enc_key": "ab", "created_at": "2026-07-22T00:00:00Z"})
    assert r.status_code == 403 and "invite" in r.text.lower()


def test_deposit_with_valid_invite_passes_the_gate():
    # with a valid invite the deposit is ACCEPTED (200 + a poll token) — the gate let it through. No
    # `verify` is injected here, so the packet isn't signature-checked; the point is the invite gate.
    # The invite may ride the query OR the X-Mnem-Invite header.
    pkt = {"address": "5x", "enc_key": "ab", "created_at": "2026-07-22T00:00:00Z"}
    r = TestClient(_app()).post(f"/join/mnembyte?invite={_valid_invite()}", json=pkt)
    assert r.status_code == 200 and "uuid" in r.json() and "poll_token" in r.json()
    r2 = TestClient(_app()).post("/join/mnembyte", json=pkt, headers={"x-mnem-invite": _valid_invite()})
    assert r2.status_code == 200


def test_deposit_gate_precedes_body_read_and_parse():
    # DDoS shape (the O(1) bounce): an un-invited request is refused on the invite gate BEFORE the body is
    # read or JSON-parsed. Malformed JSON with NO invite → 403 (the gate), NOT 422/400 — a 422 would mean
    # the parser ran on unauthenticated input (the pre-fix behavior). A large body with no invite likewise
    # never reaches the byte cap (413) — it bounces on the hash compare first.
    c = TestClient(_app())
    bad = c.post("/join/mnembyte", content=b"{ not json at all",
                 headers={"content-type": "application/json"})
    assert bad.status_code == 403 and "invite" in bad.text.lower()      # never parsed
    big = c.post("/join/mnembyte", content=b"x" * (128 * 1024))
    assert big.status_code == 403                                       # gate precedes the byte cap


def test_deposit_with_invite_byte_caps_before_parse():
    # WITH a valid invite, an oversize RAW body is 413'd on the byte cap (pre-parse), before storage —
    # and malformed JSON is a clean 400, not a 500.
    c = TestClient(_app())
    big = c.post(f"/join/mnembyte?invite={_valid_invite()}", content=b"x" * (128 * 1024),
                 headers={"content-type": "application/json"})
    assert big.status_code == 413
    bad = c.post(f"/join/mnembyte?invite={_valid_invite()}", content=b"{ nope",
                 headers={"content-type": "application/json"})
    assert bad.status_code == 400


# ---- minting is custodian-gated ----------------------------------------------------------------
def test_mint_requires_custodian_token():
    assert TestClient(_app()).post("/invites/mnembyte", json={}).status_code == 401


def test_mint_returns_an_expiring_url_that_the_join_page_accepts():
    c = TestClient(_app())
    r = c.post("/invites/mnembyte", json={"ttl_seconds": 3600}, headers={"x-custodian-token": "cap"})
    assert r.status_code == 200
    body = r.json()
    assert "/join/mnembyte?invite=" in body["invite_url"] and body["ttl_seconds"] == 3600
    inv = body["invite_url"].split("invite=")[1]
    assert c.get(f"/join/mnembyte?invite={inv}", headers={"accept": "text/markdown"}).status_code == 200


def test_mint_unknown_deployment_404():
    assert TestClient(_app()).post("/invites/nope", json={}, headers={"x-custodian-token": "cap"}).status_code == 404


# ---- open mode (no secret) — backward compatible for dev/tests ---------------------------------
def test_open_mode_deposit_accepted_without_an_invite():
    # no invite_secret → the door is OPEN (dev/tests): a deposit with no invite is NOT 403-gated.
    r = TestClient(create_app(InMemoryStore(), custodian_token="cap", directory=DIRECTORY)).post(
        "/join/mnembyte", json={"address": "5x", "enc_key": "ab", "created_at": "2026-07-22T00:00:00Z"})
    assert r.status_code == 200   # accepted (no gate); would be 403 only if invite_secret were set


# ---- A3: which invite a join came through (for the custodian's sealed prefill) ----------------------------
def test_mint_returns_the_invite_id_the_token_carries():
    from intake.app import invite_id_of
    r = TestClient(_app()).post("/invites/mnembyte", json={}, headers={"x-custodian-token": "cap"})
    body = r.json()
    assert body["invite_id"] and invite_id_of(body["invite_url"].split("invite=")[1]) == body["invite_id"]


def test_a_deposit_records_its_invite_beside_the_packet_and_pending_reports_it():
    c = TestClient(_app())
    pkt = {"address": "5x", "enc_key": "ab", "created_at": "2026-07-22T00:00:00Z"}
    uuid = c.post(f"/join/mnembyte?invite={_valid_invite()}", json=pkt).json()["uuid"]
    body = c.get("/pending/mnembyte", headers={"x-custodian-token": "cap"}).json()
    # `received_at` is the INTAKE's own clock, never the packet's `created_at` (the depositor's claim)
    assert body["invites"][uuid].pop("received_at") != "2026-07-22T00:00:00Z"
    assert body["invites"] == {uuid: {"invite_id": "jti1", "first_use": True, "machine": None, "machine_is_hint": True, "deposits": 1}}
    assert all("invite" not in str(k) for p in body["pending"] for k in p)      # never inside the packet


def test_the_open_dev_door_records_no_invite():
    c = TestClient(create_app(InMemoryStore(), custodian_token="cap", directory=DIRECTORY))
    c.post("/join/mnembyte", json={"address": "5x", "enc_key": "ab", "created_at": "2026-07-22T00:00:00Z"})
    assert c.get("/pending/mnembyte", headers={"x-custodian-token": "cap"}).json()["invites"] == {}


def test_a_second_join_through_the_same_link_is_flagged_as_not_its_first_use():
    c = TestClient(_app())
    inv = _valid_invite()
    first = c.post(f"/join/mnembyte?invite={inv}", json={"address": "5alice", "enc_key": "ab",
                                                        "created_at": "2026-07-22T00:00:00Z"}).json()["uuid"]
    second = c.post(f"/join/mnembyte?invite={inv}", json={"address": "5bob", "enc_key": "cd",
                                                         "created_at": "2026-07-22T00:00:01Z"}).json()["uuid"]
    invites = c.get("/pending/mnembyte", headers={"x-custodian-token": "cap"}).json()["invites"]
    assert invites[first].pop("received_at") and invites[second].pop("received_at")
    assert invites[first] == {"invite_id": "jti1", "first_use": True, "machine": None, "machine_is_hint": True, "deposits": 2}
    assert invites[second] == {"invite_id": "jti1", "first_use": False, "machine": None, "machine_is_hint": True, "deposits": 2}


# ---- PR C2: the machine fingerprint and the deposit count, listed in /pending -------------------------
FP_A, FP_B = "a1" * 32, "b2" * 32


def _deposit(c, invite, address, fp=None, created="2026-07-22T00:00:00Z"):
    headers = {"X-Mnem-Machine": fp} if fp is not None else {}
    return c.post(f"/join/mnembyte?invite={invite}", headers=headers,
                  json={"address": address, "enc_key": "ab", "created_at": created}).json()


def test_the_fingerprint_and_the_deposit_count_are_stored_per_invite_and_listed_in_pending():
    store = InMemoryStore()
    c = TestClient(create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: NOW,
                              directory=DIRECTORY))
    first = _deposit(c, _valid_invite(), "5alice", FP_A)["uuid"]
    second = _deposit(c, _valid_invite(), "5bob", FP_B, created="2026-07-22T00:00:01Z")["uuid"]
    other = _deposit(c, mint_invite(SECRET, "mnembyte", ttl_seconds=3600, now=NOW, jti="jti2"), "5carol", FP_A,
                     created="2026-07-22T00:00:02Z")["uuid"]
    assert store.count_invite_deposits("mnembyte", "jti1") == 2 and store.count_invite_deposits("mnembyte", "jti2") == 1
    assert store.get_machine("mnembyte", first) == FP_A
    body = c.get("/pending/mnembyte", headers={"x-custodian-token": "cap"}).json()
    inv = body["invites"]
    assert (inv[first]["machine"], inv[first]["deposits"]) == (FP_A, 2)
    assert (inv[second]["machine"], inv[second]["deposits"]) == (FP_B, 2)      # a forwarded link: two machines
    assert (inv[other]["machine"], inv[other]["deposits"]) == (FP_A, 1)
    assert FP_A not in str(body["pending"])                                    # beside the packet, never inside it


def test_a_header_that_is_not_a_fingerprint_is_dropped_not_stored():
    store = InMemoryStore()
    c = TestClient(create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: NOW,
                              directory=DIRECTORY))
    for bad in ("not-a-fingerprint", FP_A.upper(), FP_A + "00", "<script>alert(1)</script>", "alice@example.org"):
        uuid = _deposit(c, _valid_invite(), "5x" + str(len(bad)), bad)["uuid"]
        assert store.get_machine("mnembyte", uuid) is None, bad
    body = c.get("/pending/mnembyte", headers={"x-custodian-token": "cap"}).json()
    assert all(v["machine"] is None for v in body["invites"].values())
    assert "alice@example.org" not in str(body) and "<script>" not in str(body)


def test_nothing_of_it_reaches_the_joiner_poll_or_is_stored_in_a_response():
    c = TestClient(_app())
    r = _deposit(c, _valid_invite(), "5alice", FP_A)
    poll = c.get(f"/join/mnembyte/{r['uuid']}", params={"token": r["poll_token"]}).json()
    assert FP_A not in str(poll) and "deposits" not in poll
    # the listing is the custodian's: without the capability token it is refused
    assert c.get("/pending/mnembyte").status_code in (401, 403)


def test_a_door_with_no_header_lists_a_null_machine_and_the_count_still_counts():
    c = TestClient(_app())
    u = _deposit(c, _valid_invite(), "5alice")["uuid"]
    row = c.get("/pending/mnembyte", headers={"x-custodian-token": "cap"}).json()["invites"][u]
    assert row["machine"] is None and row["deposits"] == 1


def test_a_storage_error_while_recording_never_fails_the_deposit():
    class Flaky(InMemoryStore):
        def put_machine(self, *a):
            raise RuntimeError("gcs down")

        def note_invite_deposit(self, *a):
            raise RuntimeError("gcs down")
    store = Flaky()
    c = TestClient(create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: NOW,
                              directory=DIRECTORY))
    r = c.post(f"/join/mnembyte?invite={_valid_invite()}", headers={"X-Mnem-Machine": FP_A},
               json={"address": "5alice", "enc_key": "ab", "created_at": "2026-07-22T00:00:00Z"})
    assert r.status_code == 200 and r.json()["poll_token"] and store.get_request("mnembyte", r.json()["uuid"])


def test_the_open_dev_door_lists_the_fingerprint_it_stored():
    c = TestClient(create_app(InMemoryStore(), custodian_token="cap", directory=DIRECTORY))
    u = c.post("/join/mnembyte", headers={"X-Mnem-Machine": FP_A},
               json={"address": "5x", "enc_key": "ab", "created_at": "2026-07-22T00:00:00Z"}).json()["uuid"]
    row = c.get("/pending/mnembyte", headers={"x-custodian-token": "cap"}).json()["invites"][u]
    assert row["machine"] == FP_A and row["machine_is_hint"] is True and row["first_use"] is None


def test_a_back_dated_deposit_is_still_received_when_the_intake_says_it_was():
    """The packet's `created_at` is the depositor's claim (the intake accepts any 10+ character string): the receipt
    time a lane orders by is the intake's own, and a re-deposit never moves it."""
    import intake.app as appmod
    clock = {"t": 1_000_000}
    from intake.store import InMemoryStore
    store = InMemoryStore()
    app = appmod.create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: clock["t"],
                            directory=DIRECTORY, new_token=iter(f"t{i}" for i in range(99)).__next__)
    c = TestClient(app)
    old = {"address": "5x", "enc_key": "ab", "created_at": "1999-01-01T00:00:00Z"}
    first = c.post(f"/join/mnembyte?invite={_valid_invite()}", json=old).json()["uuid"]
    clock["t"] += 600
    again = c.post(f"/join/mnembyte?invite={_valid_invite()}", json=old).json()["uuid"]
    inv = c.get("/pending/mnembyte", headers={"x-custodian-token": "cap"}).json()["invites"]
    assert first == again and inv[first]["received_at"] == "1970-01-12T13:46:40Z"
    assert store.get_received("mnembyte", first) == "1970-01-12T13:46:40Z"


def test_a_file_store_records_the_receipt_first_write_wins_without_google(tmp_path):
    from intake.store import FileStore
    fs = FileStore(str(tmp_path / "intake"))
    fs.put_received("mnembyte", "u1", "2026-12-12T10:00:00Z")
    fs.put_received("mnembyte", "u1", "2030-01-01T00:00:00Z")             # a re-deposit never moves it
    assert fs.get_received("mnembyte", "u1") == "2026-12-12T10:00:00Z"


def test_a_storage_error_on_the_receipt_time_does_not_skip_the_machine_or_the_deposit_note():
    import intake.app as appmod
    from intake.store import InMemoryStore

    class Flaky(InMemoryStore):
        def put_received(self, *a):
            raise OSError("disk")
    store = Flaky()
    app = appmod.create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: NOW, directory=DIRECTORY,
                            new_token=iter(f"t{i}" for i in range(99)).__next__)
    c = TestClient(app)
    fp = "ab" * 32
    r = c.post(f"/join/mnembyte?invite={_valid_invite()}", headers={"X-Mnem-Machine": fp},
               json={"address": "5x", "enc_key": "ab", "created_at": "2026-12-12T10:00:00Z"})
    assert r.status_code == 200
    assert store.get_machine("mnembyte", r.json()["uuid"]) == fp


def test_a_redeposit_of_an_accepted_seat_changes_none_of_its_bookkeeping():
    store = InMemoryStore()
    c = TestClient(create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: NOW,
                              directory=DIRECTORY))
    uuid = _deposit(c, _valid_invite(), "5alice", FP_A)["uuid"]
    resp = {"ytype": "/ytypes/join_response/", "ytype_label": "Join Response", "name": "r", "label": "r",
            "description": "r", "uuid": "resp-1", "graph": [], "request_uuid": uuid, "deployment": "mnembyte",
            "status": "accepted", "created_at": "2026-07-22T00:00:05Z", "rpc": "wss://x", "channels": [6]}
    assert c.post("/respond/mnembyte", json=resp, headers={"x-custodian-token": "cap"}).status_code == 200
    jti2 = mint_invite(SECRET, "mnembyte", ttl_seconds=3600, now=NOW, jti="jti2")
    again = _deposit(c, jti2, "5alice", FP_B)
    assert again["uuid"] == uuid and again["status"] == "accepted"
    assert store.get_invite_ref("mnembyte", uuid) == "jti1"                   # still the invite it came through
    assert store.get_machine("mnembyte", uuid) == FP_A                        # fingerprint not overwritten
    assert store.count_invite_deposits("mnembyte", "jti2") == 0               # the second invite saw no deposit
    assert store.invite_first_use("mnembyte", "jti2") is None                 # and was not used up


def test_a_decline_is_kept_for_its_address_and_an_automatic_answer_never_replaces_it():
    from content.joinpackets import build_join_response
    store, clock = InMemoryStore(), [NOW]
    c = TestClient(create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: clock[0], directory=DIRECTORY))
    head = {"x-custodian-token": "cap"}
    inv = _valid_invite()
    uuid = _deposit(c, inv, "5alice")["uuid"]

    def says(status, **q):
        extra = {"principal_channel": 7} if status == "accepted" else {"reason": "no"}
        return c.post("/respond/mnembyte", params=q, headers=head, json=build_join_response(
            uuid, "mnembyte", status=status, created_at="2026-07-22T00:00:02Z", **extra))

    def count():
        return c.get(f"/declined/mnembyte/{uuid}", headers=head).json()["declines"]
    assert c.get(f"/declined/mnembyte/{uuid}", headers=head).json() == {
        "declines": 0, "status": "pending", "seating": False, "invite_id": store.get_invite_ref("mnembyte", uuid), "answer": None}
    assert c.get(f"/declined/mnembyte/{uuid}").status_code in (401, 403)
    assert c.get("/declines/mnembyte", params={"address": "5alice"}).status_code in (401, 403)
    assert c.get("/declined/mnembyte/nobody", headers=head).status_code == 404
    assert says("rejected").status_code == 200 and count() == 1
    assert c.get("/declines/mnembyte", params={"address": "5alice"}, headers=head).json() == {"declines": 1}
    assert c.get("/declines/mnembyte", params={"address": "5bob"}, headers=head).json() == {"declines": 0}
    assert _deposit(c, inv, "5alice")["status"] == "pending" and count() == 1             # a new deposit hides nothing
    for seen in (0, 2):                                     # approved before the decline, or a count that was lost
        clock[0] = NOW + (seen - 1) * 3600                  # whatever the clock says
        assert says("accepted", if_declines=seen).status_code == 409, seen
    assert says("accepted", if_declines=1).json()["declined"] is False                    # approved after the decline
    clock[0] = NOW + 5
    r = says("rejected")
    assert r.status_code == 409 and "revoke_access" in r.text and store.get_request("mnembyte", uuid)["status"] == "accepted"


def test_a_decline_that_cannot_be_kept_is_an_error_not_a_lost_no():
    from content.joinpackets import build_join_response

    class Broken(InMemoryStore):
        def note_declined(self, *_a):
            raise OSError("down")
    store = Broken()
    c = TestClient(create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: NOW, directory=DIRECTORY),
                   raise_server_exceptions=False)
    uuid = _deposit(c, _valid_invite(), "5alice")["uuid"]
    r = c.post("/respond/mnembyte", headers={"x-custodian-token": "cap"}, json=build_join_response(
        uuid, "mnembyte", status="rejected", created_at="2026-07-22T00:00:02Z", reason="no"))
    assert r.status_code == 500 and store.get_request("mnembyte", uuid)["status"] == "pending"


def test_the_lanes_notes_are_the_custodians_and_last(tmp_path):
    from intake.store import FileStore
    head = {"x-custodian-token": "cap"}
    for store in (InMemoryStore(), FileStore(str(tmp_path / "intake"))):
        c = TestClient(create_app(store, custodian_token="cap", invite_secret=SECRET, now=lambda: NOW, directory=DIRECTORY))
        key = "given~0000-1~a_b-C"
        assert c.get("/lane/mnembyte").status_code in (401, 403) and c.put(f"/lane/mnembyte/{key}", json={}).status_code in (401, 403)
        assert c.delete(f"/lane/mnembyte/{key}").status_code in (401, 403)
        assert c.put(f"/lane/mnembyte/{key}", headers=head, json={"joiner": "5a"}).status_code == 200
        assert c.get("/lane/mnembyte", headers=head).json() == {"notes": {key: {"joiner": "5a"}}}
        assert c.get("/lane/other", headers=head).json() == {"notes": {}}
        assert c.put(f"/lane/mnembyte/{key}", headers=head, params={"only_new": True}, json={"joiner": "other"}).json() == {
            "ok": True, "created": False}                   # there was one: it stays, and the sender is told
        assert c.get("/lane/mnembyte", headers=head).json() == {"notes": {key: {"joiner": "5a"}}}
        for new in ("listener-making~u~i", "listener-book~u", "answer~u~i~" + "a" * 64):
            assert c.put(f"/lane/mnembyte/{new}", headers=head, params={"only_new": True}, json={}).json()["created"] is True
            assert c.delete(f"/lane/mnembyte/{new}", headers=head).status_code == 200
        for bad in ("requests~x", "given", "given~..", "given~a~b~c", "answer~a~b", "listener-given~a"):
            assert c.put(f"/lane/mnembyte/{bad}", headers=head, json={}).status_code == 400, bad
        assert c.put(f"/lane/mnembyte/{key}", headers=head, json={"x": "y" * 2000}).status_code == 413
        for _ in range(2):                                  # gone already is gone
            assert c.delete(f"/lane/mnembyte/{key}", headers=head).status_code == 200
        assert c.get("/lane/mnembyte", headers=head).json() == {"notes": {}}
