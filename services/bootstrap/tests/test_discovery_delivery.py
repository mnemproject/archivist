"""bootstrap.correspondence_delivery.DiscoveryDeliverer — the custodian seals a CURATED share of project /
book coordinates into the OPERATOR's own principal book.

Over a REAL `content.Databook` (temp store + the same chain fake the response-lane suite uses): a verified
principal → the share is filed PUBLIC at the date-sharded `/discovery/<YYYY-MM>/<DD>/<uuid>.yobj`,
`open_discovery_leaf` recovers the SAME curated list, and the book-local type-def leaf rides the SAME
anchor's commit `documents`. Defers (files nothing, no new anchor) when the operator has no principal
channel, the principal is not verified, or the share record is unusable — a False must leave the ask open,
because a closed ask whose share never landed is undiagnosable from the operator's side.
"""
import json

import pytest

from bootstrap.correspondence_delivery import DiscoveryDeliverer
from content.book_local_types import local_type_path
from content.correspondence import discovery_path, discovery_share, open_discovery_leaf
from content.keywrap import generate_recipient_keypair

from test_correspondence_delivery import NOW, OPERATOR, PC, _principal, _Stack, _verify  # noqa: F401

UUID = "d4e5f601-2a3b-4c5d-8e9f-0a1b2c3d4e5f"
CREATED_AT = "2026-08-05T09:30:00Z"
AT = "2026-08-06T12:00:00Z"
PUUID = "9f2b1c30-0000-5000-8000-000000000001"

PROJECTS = [{"project_id": "proj-alpha", "project_uuid": PUUID, "display": "Alpha"}]
BOOKS = [{"book_uuid": "bk-1", "channel_id": 12, "purpose": "data"}]


def _share(**over):
    kw = {"request_uuid": UUID, "requester": OPERATOR, "created_at": CREATED_AT, "scope": "projects",
          "shared": PROJECTS, "shared_at": AT}
    kw.update(over)
    return discovery_share(**kw)


def _deliverer(tmp_path, principal_leaf, *, principal_channels=None):
    stack = _Stack(tmp_path, principal_channels if principal_channels is not None else {OPERATOR: PC})
    if principal_leaf is not None:
        stack.seed_principal(principal_leaf)
    return DiscoveryDeliverer(stack, signer="custodian-signer", verify=_verify), stack


def _latest_commit(stack):
    return json.loads(stack._archiver.store.get(stack.mnembook.head))


def test_delivers_a_curated_share_the_operator_can_read(tmp_path):
    enc_priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    seed_head = stack.mnembook.head

    assert deliverer.try_deliver(_share()) is True
    assert stack.mnembook.head != seed_head                  # anchored a NEW commit

    path = discovery_path(UUID, CREATED_AT)
    assert path == f"/discovery/2026-08/05/{UUID}.yobj"      # its OWN root, date-sharded on created_at
    got = open_discovery_leaf(json.loads(stack.book.read_public(path)), enc_priv)  # PUBLIC leaf, raw read
    assert got["shared"] == PROJECTS and got["scope"] == "projects" and got["request_uuid"] == UUID

    # the book-local type-def leaf rides the SAME anchor's commit documents as the share leaf.
    docs = {d["path"] for d in _latest_commit(stack)["documents"]}
    assert local_type_path("discovery_response") in docs and path in docs


def test_books_scope_delivery_carries_the_owning_project(tmp_path):
    enc_priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    assert deliverer.try_deliver(_share(scope="books", shared=BOOKS, project_uuid=PUUID)) is True
    got = open_discovery_leaf(json.loads(stack.book.read_public(discovery_path(UUID, CREATED_AT))),
                              enc_priv)
    assert got["project_uuid"] == PUUID and got["shared"] == BOOKS


def test_the_curated_coords_are_not_readable_from_the_public_leaf(tmp_path):
    # the leaf is served PUBLIC — the curation only holds because the payload is sealed to one operator.
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    assert deliverer.try_deliver(_share(scope="books", shared=BOOKS, project_uuid=PUUID)) is True
    raw = stack.book.read_public(discovery_path(UUID, CREATED_AT)).decode()
    assert "bk-1" not in raw and PUUID not in raw and "data" not in raw


def test_a_re_share_supersedes_the_same_leaf(tmp_path):
    enc_priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    assert deliverer.try_deliver(_share()) is True
    wider = PROJECTS + [{"project_id": "proj-beta", "project_uuid": "9f2b1c30-0000-5000-8000-000000000002"}]
    assert deliverer.try_deliver(_share(shared=wider)) is True
    got = open_discovery_leaf(json.loads(stack.book.read_public(discovery_path(UUID, CREATED_AT))),
                              enc_priv)
    assert got["shared"] == wider                            # same path, superseded in place


def test_defers_when_the_operator_has_no_principal_channel(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()), principal_channels={})
    head = stack.mnembook.head
    assert deliverer.try_deliver(_share()) is False
    assert stack.mnembook.head == head                       # nothing filed/anchored


def test_defers_when_the_principal_does_not_verify(tmp_path):
    _, enc_pub = generate_recipient_keypair()
    bad = _principal(enc_pub.hex())
    bad["proof"] = []
    deliverer, stack = _deliverer(tmp_path, bad)
    head = stack.mnembook.head
    assert deliverer.try_deliver(_share()) is False
    assert stack.mnembook.head == head


def test_defers_when_there_is_no_principal_leaf(tmp_path):
    deliverer, stack = _deliverer(tmp_path, None)
    assert deliverer.try_deliver(_share()) is False
    assert stack.mnembook.head is None


@pytest.mark.parametrize("bad", [
    None, "not-a-share", {}, {"request_uuid": UUID, "requester": OPERATOR, "created_at": "2026-08"},
])
def test_defers_on_a_record_that_is_not_a_share(tmp_path, bad):
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    head = stack.mnembook.head
    assert deliverer.try_deliver(bad) is False
    assert stack.mnembook.head == head


def test_defers_on_a_share_whose_payload_is_malformed(tmp_path):
    # a hand-built record that never went through `discovery_share` — the seal re-validates, and a raise
    # there must defer rather than escape the deliverer.
    _, enc_pub = generate_recipient_keypair()
    deliverer, stack = _deliverer(tmp_path, _principal(enc_pub.hex()))
    head = stack.mnembook.head
    assert deliverer.try_deliver({"request_uuid": UUID, "requester": OPERATOR, "created_at": CREATED_AT,
                                  "scope": "books", "shared": [{"book_uuid": "b"}], "shared_at": AT,
                                  "project_uuid": PUUID}) is False
    assert stack.mnembook.head == head
