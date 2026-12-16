"""The device-ingest surface — R3 WRITE-side auth (device key + delegation, token bound to the exact
payload), publish-first 202 + ticket, poll via the status endpoint. Signature/binding failures are
uniform 403s. Covers BOTH the generic `/books/{book}/ingest` surface and the timeline wrapper."""
import base64
import json
import time

from fastapi.testclient import TestClient

from content import reqauth
from content.inbox import Spool
from index.app import create_app
from index.uploads import ingest_payload_kuri, payload_kuri

BOOK = "TLBK"


def _client_and_keys(tmp_path):
    # the device key signs requests; the "chain key" (ed25519 stand-in) signs one delegation
    chain_key = reqauth.new_device_key()
    chain_addr = reqauth.device_pub_hex(chain_key)
    device = reqauth.new_device_key()
    delegation = reqauth.make_delegation(chain_addr, reqauth.device_pub_hex(device),
                                         int(time.time()) + 3600,
                                         chain_sign=lambda m: chain_key.sign(m).hex())

    def chain_verify(address, message, signature):  # the injected scheme glue (ed25519 here)
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(address)).verify(
                bytes.fromhex(signature), message)
            return True
        except Exception:
            return False

    def authorize_upload(token, delegation):
        try:
            reqauth.authorize_write(token, delegation, chain_verify=chain_verify,
                                    is_actant=lambda book, addr: addr == chain_addr,
                                    now=int(time.time()))
            return True
        except reqauth.AuthError:
            return False

    spool = Spool(str(tmp_path / "spool"))
    app = create_app(authorizer=None, resolver=None, upload_spool=spool,
                     upload_authorizer=authorize_upload)
    return TestClient(app), device, delegation, spool


def _signed_body(device, delegation, post, photos):
    kuri = payload_kuri(post, photos)
    tok = reqauth.sign_request(device, BOOK, kuri, int(time.time()), "n-1")
    return {"token": {"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                      "signature": tok.signature},
            "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                           "expiry": delegation.expiry, "signature": delegation.signature},
            "post": post, "photos": photos}


def test_signed_post_is_spooled_and_pollable(tmp_path):
    client, device, delegation, spool = _client_and_keys(tmp_path)
    photos = [{"b64": base64.b64encode(b"png-bytes").decode(), "mime_type": "image/png", "alt": "a"}]
    post = {"posted_at": "2026-07-01T10:00:00Z", "caption": "hello"}
    r = client.post(f"/timeline/{BOOK}/posts", json=_signed_body(device, delegation, post, photos))
    assert r.status_code == 202
    ticket = r.json()["ticket"]
    assert r.json()["status"] == "spooled"
    assert client.get(f"/timeline/{BOOK}/posts/{ticket}").json()["status"] == "pending"
    # ...and the spool really holds the decoded bytes + envelope for the drain worker
    assert spool.pending() and spool.status(ticket)["status"] == "pending"


def test_token_is_bound_to_the_exact_payload(tmp_path):
    client, device, delegation, _spool = _client_and_keys(tmp_path)
    photos = [{"b64": base64.b64encode(b"png-bytes").decode(), "mime_type": "image/png"}]
    body = _signed_body(device, delegation, {"caption": "hello"}, photos)
    body["post"]["caption"] = "tampered"                      # content changed after signing
    assert client.post(f"/timeline/{BOOK}/posts", json=body).status_code == 403
    body2 = _signed_body(device, delegation, {"caption": "x"}, photos)
    assert client.post("/timeline/OTHER/posts", json=body2).status_code == 403   # wrong book


def test_unauthorized_device_and_bad_encoding(tmp_path):
    client, device, delegation, _spool = _client_and_keys(tmp_path)
    rogue = reqauth.new_device_key()                          # signs fine, but no delegation covers it
    photos = [{"b64": base64.b64encode(b"png-bytes").decode(), "mime_type": "image/png"}]
    body = _signed_body(rogue, delegation, {"caption": "x"}, photos)
    assert client.post(f"/timeline/{BOOK}/posts", json=body).status_code == 403
    bad = _signed_body(device, delegation, {"caption": "y"},
                       [{"b64": "!!not-base64!!", "mime_type": "image/png"}])
    assert client.post(f"/timeline/{BOOK}/posts", json=bad).status_code == 400


# --- the generic surface -------------------------------------------------------------------------

def _signed_ingest(device, delegation, items, *, filer="default", params=None, book=BOOK):
    params = params or {}
    kuri = ingest_payload_kuri(filer, params, items)
    tok = reqauth.sign_request(device, book, kuri, int(time.time()), "n-1")
    return {"token": {"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                      "signature": tok.signature},
            "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                           "expiry": delegation.expiry, "signature": delegation.signature},
            "filer": filer, "params": params, "items": items}


def test_generic_ingest_is_spooled_with_filer_and_pollable(tmp_path):
    client, device, delegation, spool = _client_and_keys(tmp_path)
    items = [{"b64": base64.b64encode(b"notes").decode(), "mime_type": "text/plain",
              "path": "/field/notes.txt"}]
    r = client.post(f"/books/{BOOK}/ingest", json=_signed_ingest(device, delegation, items))
    assert r.status_code == 202
    ticket = r.json()["ticket"]
    assert client.get(f"/books/{BOOK}/ingest/{ticket}").json()["status"] == "pending"
    # the spooled envelope really carries the filer + the item's destination path for the drain,
    # AND the edge-verified chain address (`by`) — server-stamped, so an author-binding filer
    # (e.g. `request`) enforces against what was actually proven, never a client claim
    import json
    with open(spool.pending()[0]) as fh:
        env = json.load(fh)
    assert env["filer"] == "default" and env["items"][0]["path"] == "/field/notes.txt"
    assert env["by"] == delegation.address


def test_generic_ingest_token_binds_filer_params_and_items(tmp_path):
    client, device, delegation, _spool = _client_and_keys(tmp_path)
    items = [{"b64": base64.b64encode(b"x").decode(), "mime_type": "text/plain", "path": "/a.txt"}]
    body = _signed_ingest(device, delegation, items)
    body["items"][0]["path"] = "/elsewhere.txt"               # content changed after signing
    assert client.post(f"/books/{BOOK}/ingest", json=body).status_code == 403
    body2 = _signed_ingest(device, delegation, items, filer="timeline")
    body2["filer"] = "default"                                # filer swapped after signing
    assert client.post(f"/books/{BOOK}/ingest", json=body2).status_code == 403
    body3 = _signed_ingest(device, delegation, items)
    assert client.post("/books/OTHER/ingest", json=body3).status_code == 403   # wrong book


def test_generic_ingest_unknown_filer_is_400_after_auth(tmp_path):
    client, device, delegation, _spool = _client_and_keys(tmp_path)
    items = [{"b64": base64.b64encode(b"x").decode(), "mime_type": "text/plain", "path": "/a.txt"}]
    body = _signed_ingest(device, delegation, items, filer="mystery")   # signed over the bad filer
    assert client.post(f"/books/{BOOK}/ingest", json=body).status_code == 400


# --- the book-level API deposit lane (write-only, mail-only) --------------------------------------


class _FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass


def _api_client(tmp_path):
    """A client whose ingest surface has BOTH lanes: substrate (always-deny here) and the book-level
    API lane wired to a real mailbox book carrying one minted `newsletter-bot` participant."""
    from content import api_participant as ap
    from content import mail
    from content.archiver import Archiver
    from content.book_local_types import define_local_type
    from content.store import ContentStore, LocalDirBackend
    from content.treebook import TreeBook

    mail.register_mail_filer()                              # so "mail" ∈ FILERS (the edge's fast check)
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "store")), _FakeMnembook()),
                    channel_id=7, book_uuid=BOOK)
    ckey = b"k" * 32
    define_local_type(book, ap.API_PARTICIPANT_LOCAL_TYPE, key=ckey, signer="owner")
    secret, key_id, yobj = ap.mint_api_participant("newsletter-bot")
    ap.file_api_participant(book, yobj, key=ckey, signer="owner")

    def authorize_api_deposit(book_uuid, kid, sec, require_scope="deposit"):
        if book_uuid != BOOK:
            return None
        rec = ap.verify_api_key(book, kid, sec, key=ckey, require_scope=require_scope)
        return rec["participant_id"] if rec else None

    spool = Spool(str(tmp_path / "spool"))
    app = create_app(authorizer=None, resolver=None, upload_spool=spool,
                     upload_authorizer=lambda *a: False,   # substrate lane denies — isolate the API lane
                     api_deposit_authorizer=authorize_api_deposit)
    return TestClient(app), key_id, secret, spool


def _mail_item():
    fields = {"sender": "api:newsletter-bot", "recipients": ["5Bob"], "created_at": "2026-07-05T09:00:00Z",
              "sealed_body": "c2VhbGVk", "wrapped_keys": {"5Bob": "d3JhcHBlZA=="}}
    return {"b64": base64.b64encode(json.dumps(fields).encode()).decode(), "mime_type": "application/json"}


def test_api_key_mail_deposit_is_spooled_and_stamped(tmp_path):
    client, key_id, secret, spool = _api_client(tmp_path)
    body = {"api_key": {"key_id": key_id, "secret": secret}, "filer": "mail", "items": [_mail_item()]}
    r = client.post(f"/books/{BOOK}/ingest", json=body)
    assert r.status_code == 202
    import json as _json
    with open(spool.pending()[0]) as fh:
        env = _json.load(fh)
    assert env["filer"] == "mail" and env["by"] == "api:newsletter-bot"   # stamped, not client-claimed


def test_api_key_is_deposit_only_no_other_filer(tmp_path):
    client, key_id, secret, _spool = _api_client(tmp_path)
    item = {"b64": base64.b64encode(b"x").decode(), "mime_type": "text/plain", "path": "/a.txt"}
    body = {"api_key": {"key_id": key_id, "secret": secret}, "filer": "default", "items": [item]}
    assert client.post(f"/books/{BOOK}/ingest", json=body).status_code == 403   # the write-only wall


def test_api_key_bad_secret_is_denied(tmp_path):
    client, key_id, _secret, _spool = _api_client(tmp_path)
    body = {"api_key": {"key_id": key_id, "secret": "wrong"}, "filer": "mail", "items": [_mail_item()]}
    assert client.post(f"/books/{BOOK}/ingest", json=body).status_code == 403


def test_api_lane_unavailable_when_not_wired(tmp_path):
    client, _device, _delegation, _spool = _client_and_keys(tmp_path)   # no api_deposit_authorizer
    body = {"api_key": {"key_id": "k", "secret": "s"}, "filer": "mail", "items": [_mail_item()]}
    assert client.post(f"/books/{BOOK}/ingest", json=body).status_code == 403


def test_no_auth_lane_presented_is_denied(tmp_path):
    client, _device, _delegation, _spool = _client_and_keys(tmp_path)
    body = {"filer": "mail", "items": [_mail_item()]}       # neither token/delegation nor api_key
    assert client.post(f"/books/{BOOK}/ingest", json=body).status_code == 403
