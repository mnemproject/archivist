"""The audience-edge ingress lanes — the `follow` + `rsvp` FILERS (docs/naming-and-taxonomy.md §3/§7).
Builder shapes + closed vocab, the depositor-identity wall, self-provisioning of the book-local type, and
a real spool → drain round-trip through the FILERS registry."""
import json

import pytest

from content import audience, inbox
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

NOW = "2026-07-18"


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=9, book_uuid="CREATOR"), generate_key()


def _item(fields: dict) -> dict:
    return {"data": json.dumps(fields).encode(), "mime_type": "application/json"}


# ---- builders --------------------------------------------------------------------------------------

def test_build_follow_shape_vocab_and_supersede_key():
    f = audience.build_follow("5Fan", followed="5Creator", via="the-timeline", created_at=NOW)
    assert f["ytype"] == audience.FOLLOW_YTYPE and f["follower"] == "5Fan" and f["status"] == "active"
    assert f["followed"] == "5Creator" and f["via"] == "the-timeline"
    # keyed on (follower, followed): an unfollow supersedes the SAME leaf; another creator is distinct
    assert audience.build_follow("5Fan", followed="5Creator", status="unfollowed", created_at=NOW)["uuid"] == f["uuid"]
    assert audience.build_follow("5Fan", followed="5Other", created_at=NOW)["uuid"] != f["uuid"]
    with pytest.raises(ValueError, match="status"):
        audience.build_follow("5Fan", status="blocked", created_at=NOW)
    with pytest.raises(ValueError, match="follower"):
        audience.build_follow("", created_at=NOW)


def test_build_rsvp_shape_vocab_and_supersede_key():
    r = audience.build_rsvp("5Guest", "evt-1", response="going", created_at=NOW)
    assert r["ytype"] == audience.RSVP_YTYPE and r["attendee"] == "5Guest" and r["event"] == "evt-1"
    # keyed on (attendee, event): changing your response supersedes; another event is distinct
    assert audience.build_rsvp("5Guest", "evt-1", response="declined", created_at=NOW)["uuid"] == r["uuid"]
    assert audience.build_rsvp("5Guest", "evt-2", created_at=NOW)["uuid"] != r["uuid"]
    with pytest.raises(ValueError, match="response"):
        audience.build_rsvp("5Guest", "evt-1", response="perhaps", created_at=NOW)
    with pytest.raises(ValueError, match="event"):
        audience.build_rsvp("5Guest", "", created_at=NOW)


# ---- the filers: identity wall + self-provisioning -------------------------------------------------

def test_follow_filer_files_and_forces_depositor_identity(tmp_path):
    book, key = _book(tmp_path)
    # the filer self-provisions the book-local type (the creator's book need not carry it yet)
    out = audience.follow_filer(book, [_item({"follower": "5Fan", "followed": "5Creator",
                                              "created_at": NOW})], {}, key=key, signer="s", by="5Fan")
    assert out["path"].startswith(audience.FOLLOWS_PREFIX) and out["uuid"]
    # a follow filed in another's name is rejected
    with pytest.raises(ValueError, match="authenticated depositor"):
        audience.follow_filer(book, [_item({"follower": "5Impostor", "created_at": NOW})], {},
                              key=key, signer="s", by="5Fan")


def test_rsvp_filer_files_and_forces_depositor_identity(tmp_path):
    book, key = _book(tmp_path)
    out = audience.rsvp_filer(book, [_item({"attendee": "5Guest", "event": "evt-1", "created_at": NOW})],
                              {}, key=key, signer="s", by="5Guest")
    assert out["path"].startswith(audience.RSVPS_PREFIX)
    with pytest.raises(ValueError, match="authenticated depositor"):
        audience.rsvp_filer(book, [_item({"attendee": "5Other", "event": "evt-1", "created_at": NOW})],
                            {}, key=key, signer="s", by="5Guest")


# ---- registration + a real spool drain -------------------------------------------------------------

def test_register_and_spool_drain_routes_both_lanes(tmp_path):
    audience.register_audience_filers()
    assert inbox.FILERS["follow"] is audience.follow_filer and inbox.FILERS["rsvp"] is audience.rsvp_filer
    book, key = _book(tmp_path)
    spool = inbox.Spool(str(tmp_path / "spool"))
    spool.submit([_item({"follower": "5Fan", "followed": "5Creator", "created_at": NOW})],
                 filer="follow", now=0.0)
    spool.submit([_item({"attendee": "5Guest", "event": "evt-1", "created_at": NOW})],
                 filer="rsvp", now=0.0)
    results = inbox.process_pending(spool, book, key=key, signer="s")
    assert {r["status"] for r in results} == {"done"}
    paths = sorted(p for p, _k in book.walk())
    assert any(p.startswith(audience.FOLLOWS_PREFIX) for p in paths)
    assert any(p.startswith(audience.RSVPS_PREFIX) for p in paths)
