"""The loops app's streamer WRITE lane — the ONE deliberate widening of the api_participant lane.

A streamer signs in with a password (no chain seat) and writes stream_session yObjs on their own book via
the api: deposit lane with the `stream` scope. This proves the scope↔filer binding is tight: a stream key
can't write mail, a mail key can't write a stream, and neither can ever read (reads stay chain-gated)."""
import json

from content import api_participant as ap
from content import inbox, stream
from content.archiver import Archiver
from content.crypto import generate_key
from content.inspect import read_record
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class _FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def test_filer_scope_binding_is_closed():
    assert ap.API_FILER_SCOPES == {"mail": "deposit", "stream": "stream"}
    assert set(ap.API_PARTICIPANT_SCOPES) == {"deposit", "stream"}


def test_check_api_key_requires_the_filer_matching_scope():
    # a STREAM-scoped key
    secret, _kid, streamkey = ap.mint_api_participant("acct-1", scopes=("stream",))
    assert ap.check_api_key(streamkey, secret, require_scope="stream") is streamkey  # its own scope
    assert ap.check_api_key(streamkey, secret, require_scope="deposit") is None       # can't do mail
    assert ap.check_api_key(streamkey, "wrong", require_scope="stream") is None        # wrong secret
    # a DEPOSIT (mail) key
    s2, _k2, mailkey = ap.mint_api_participant("acct-2", scopes=("deposit",))
    assert ap.check_api_key(mailkey, s2, require_scope="deposit") is mailkey
    assert ap.check_api_key(mailkey, s2, require_scope="stream") is None               # can't write a stream
    # default require_scope stays 'deposit' (backward compatible)
    assert ap.check_api_key(mailkey, s2) is mailkey


def test_stream_filer_registers_in_the_ingest_registry():
    stream.register_stream_filer()
    assert inbox.FILERS.get("stream") is stream.stream_filer


def test_stream_filer_rebuilds_server_side_and_drops_injected_fields(tmp_path):
    """The reviewer's HIGH #1: the filer must REBUILD the record (our ytype/name/structure), never file the
    client's yObj verbatim — a client can't inject extra fields or confuse the ytype."""
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()), channel_id=9)
    sid = "20260705T200000Z-deadbeef"
    payload = {"session_id": sid, "stream_id": "s1", "status": "live",
               "started_at": "2026-07-05T20:00:00Z", "policy": "EP-3",
               "ytype": "/ytypes/base/",        # client tries to confuse the type
               "name": "hacked-name",           # and the leaf name
               "evil_field": "pwned"}           # and inject an extra field
    items = [{"mime_type": "application/json", "data": json.dumps(payload)}]
    res = stream.stream_filer(book, items, {}, key=(k := generate_key()), signer="op", by="api:acct1")
    rec = read_record(book, res["path"], key=k)
    assert rec["ytype"] == stream.SESSION_YTYPE   # OUR ytype, not the client's /ytypes/base/
    assert rec["name"] == sid                     # OUR name (derived from sid), not "hacked-name"
    assert "evil_field" not in rec                # rebuilt from an allow-list — the extra is gone
    assert rec["status"] == "live" and rec["stream_id"] == "s1"
    assert res["path"].endswith(f"/{sid}/stream_session.yobj")  # path derived from the sid, not forgeable
