"""The JOINER flow, end-to-end over real seams — the protocol a remote member (no infra) drives:

    R3-sign (device key + chain-key delegation)
      → POST /books/{request-book}/ingest  (the real HTTP app; signature + actant gate verified)
      → 202 + ticket (publish-first)
      → the custodian drains (ops/ingest.py cmd_drain — the REAL CLI entrypoint)
      → poll: done + the shard path
      → the custodian's request loop: list_requests(status="pending") SEES the create_book ask.

Negatives: a non-actant joiner is a uniform 403 at the edge; an imposter (requester != the
authenticated address) spools (the edge can't see inside items) but SETTLES FAILED at the drain."""
import base64
import importlib.util
import json
import os
import sys
import time

from fastapi.testclient import TestClient

_SERVICES = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REPO = os.path.dirname(_SERVICES)
for _p in [os.path.join(_SERVICES, s) for s in ("physical", "bootstrap")] + \
          [os.path.join(_REPO, "tests")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from content import reqauth  # noqa: E402
from content.inbox import Spool  # noqa: E402
from index.app import create_app  # noqa: E402
from index.uploads import ingest_payload_kuri  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

REQ_BOOK, REQ_CHANNEL = "REQBK", 4
NOW = "2026-07-04T09:00:00Z"


def _ed25519_verify(address, message, signature):
    """The injected chain-key scheme (ed25519 stand-in for sr25519, as in test_uploads)."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(address)).verify(
            bytes.fromhex(signature), message)
        return True
    except Exception:
        return False


def _deployment(tmp_path):
    """The custodian side: a stack whose inventory IS the ch4 request book (request yType defined),
    and the index HTTP app whose write gate is the REAL authorize_write over the chain's actant set."""
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=REQ_CHANNEL, inventory_book_uuid=REQ_BOOK)
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[REQ_CHANNEL] = {"custodian"}
    stack.inventory.define_request_type(signer="custodian", committed_at=NOW)

    def authorize_upload(token, delegation):
        def is_actant(book_uuid, address):
            return book_uuid == REQ_BOOK and address in chain.actants.get(REQ_CHANNEL, set())
        try:
            reqauth.authorize_write(token, delegation, chain_verify=_ed25519_verify,
                                    is_actant=is_actant, now=int(time.time()))
            return True
        except reqauth.AuthError:
            return False

    from physical.requests import register_ingest_filer
    register_ingest_filer()
    spool = Spool(str(tmp_path / "spool"))
    app = create_app(authorizer=None, resolver=None, upload_spool=spool,
                     upload_authorizer=authorize_upload)
    return TestClient(app), stack, chain


def _joiner(chain, *, seated=True):
    """The joiner side: a chain key (its ss58 stand-in = the ed25519 pub hex) + a device key it
    delegates to — seated as an actant of the request book's channel iff `seated`."""
    chain_key = reqauth.new_device_key()
    addr = reqauth.device_pub_hex(chain_key)
    device = reqauth.new_device_key()
    delegation = reqauth.make_delegation(addr, reqauth.device_pub_hex(device),
                                         int(time.time()) + 3600,
                                         chain_sign=lambda m: chain_key.sign(m).hex())
    if seated:
        chain.actants[REQ_CHANNEL].add(addr)
    return addr, device, delegation


def _ingest_body(device, delegation, fields, *, book=REQ_BOOK):
    items = [{"b64": base64.b64encode(json.dumps(fields).encode()).decode(),
              "mime_type": "application/json"}]
    kuri = ingest_payload_kuri("request", {}, items)
    tok = reqauth.sign_request(device, book, kuri, int(time.time()), "n-1")
    return {"token": {"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                      "signature": tok.signature},
            "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                           "expiry": delegation.expiry, "signature": delegation.signature},
            "filer": "request", "params": {}, "items": items}


def _drain(stack, tmp_path) -> int:
    """The custodian's drain, through the REAL CLI entrypoint (ops/ingest.py cmd_drain) — WITH the stack so
    it ANCHORS the batch's root (the lost-write fix: a `done` ticket now means reachable from the live chain
    root, not merely filed onto the local projection)."""
    spec = importlib.util.spec_from_file_location("ops_ingest", os.path.join(_REPO, "ops", "ingest.py"))
    ops = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ops)
    book = stack._book(REQ_BOOK, REQ_CHANNEL)
    args = ops.build_parser().parse_args(["drain", "--book-uuid", REQ_BOOK, "--channel",
                                          str(REQ_CHANNEL), "--spool", str(tmp_path / "spool")])
    return ops.cmd_drain(book, stack.key_for(REQ_BOOK), "custodian", args, stack=stack)


def test_joiner_files_create_book_request_end_to_end(tmp_path):
    client, stack, chain = _deployment(tmp_path)
    addr, device, delegation = _joiner(chain)

    # a create_book names its owning PROJECT in params (physical.requests) — the joiner created or
    # joined one (new_project / join_project) before asking for a book under it.
    fields = {"kind": "create_book", "target": "field-notes", "requester": addr, "created_at": NOW,
              "params": {"project_id": "loops"}}
    r = client.post(f"/books/{REQ_BOOK}/ingest", json=_ingest_body(device, delegation, fields))
    assert r.status_code == 202
    ticket = r.json()["ticket"]
    assert client.get(f"/books/{REQ_BOOK}/ingest/{ticket}").json()["status"] == "pending"

    assert _drain(stack, tmp_path) == 0                # a green drain ⟺ the anchor landed (done ⟺ landed)

    done = client.get(f"/books/{REQ_BOOK}/ingest/{ticket}").json()
    assert done["status"] == "done" and done["path"].startswith("/requests/2026-07/04/")

    # the drain ANCHORED (the lost-write fix): the request is reachable from the LIVE CHAIN root, not just
    # the local projection. A reader pinned to the on-chain custodian metadata sees it — the guarantee that
    # `drained ⟺ landed`. (Pre-fix the drain filed but never anchored; this chain root stayed None.)
    book = stack._book(REQ_BOOK, REQ_CHANNEL)
    assert stack.mnembook.channel_custodian_metadata(REQ_CHANNEL) == book.root_kuri

    # ...and the custodian's request loop actually SEES it, pending, in the joiner's own name.
    # The loop opens the book FRESH each cycle (`stack.conversation_book` — the request-loop opener).
    loop_reader = stack.conversation_book(REQ_BOOK, REQ_CHANNEL)
    pending = loop_reader.list_requests(status="pending")
    assert [(p["kind"], p["target"], p["requester"]) for p in pending] == \
        [("create_book", "field-notes", addr)]
    assert pending[0]["params"] == {"project_id": "loops"}   # the owning project survived the drain


def test_non_actant_joiner_is_403_at_the_edge(tmp_path):
    client, _stack, chain = _deployment(tmp_path)
    addr, device, delegation = _joiner(chain, seated=False)
    fields = {"kind": "create_book", "target": "x", "requester": addr, "created_at": NOW}
    r = client.post(f"/books/{REQ_BOOK}/ingest", json=_ingest_body(device, delegation, fields))
    assert r.status_code == 403


def test_imposter_requester_settles_failed_at_the_drain(tmp_path):
    client, stack, chain = _deployment(tmp_path)
    addr, device, delegation = _joiner(chain)
    fields = {"kind": "create_book", "target": "x", "requester": "5SomeoneElse", "created_at": NOW}
    r = client.post(f"/books/{REQ_BOOK}/ingest", json=_ingest_body(device, delegation, fields))
    assert r.status_code == 202                       # the edge can't see inside items — the drain is the wall
    ticket = r.json()["ticket"]
    _drain(stack, tmp_path)
    failed = client.get(f"/books/{REQ_BOOK}/ingest/{ticket}").json()
    assert failed["status"] == "failed" and "one's own name" in failed["error"]
    assert stack.conversation_book(REQ_BOOK, REQ_CHANNEL).list_requests(status="pending") == []
