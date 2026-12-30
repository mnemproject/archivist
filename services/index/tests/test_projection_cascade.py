"""The projection cascade — watcher → index → task → adopt (root-last), + the ACL push (body-bound).

`project_delta`/`full_projection` are INJECTED, so these tests use a fake delta (no real content store):
the cascade's control flow (enqueue, root-last apply, self-heal, cold/warm, ACL digest-binding + monotonic
cursor, auth, task-gating) is what's under test.
"""
import time

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from content import reqauth
from content.index_sync import acl_heartbeat_kuri, acl_snapshot_kuri
from index.repository import InMemoryRepository
from index.projection_cascade import (
    ACL_ROUTE, ADOPT_ROUTE, EVENT_ROUTE, HEARTBEAT_ROUTE, PAUSE_ROUTE, REPROJECT_ROUTE,
    InProcessEnqueuer, add_cascade_routes,
)

BOOK = "BK1"
ROOT = "blake3://root2"


class FakeRepo:
    """Root + accumulated paths, honoring root-last: refresh_paths(root_kuri=None) applies paths WITHOUT
    touching the root; set_root stamps it. Tracks ACL snapshots + cursor for the monotonic check."""

    def __init__(self):
        self.roots: dict[str, str] = {}
        self.paths: dict[str, dict[str, str]] = {}
        self.removed: list[str] = []
        self.acl_snapshots: list[dict] = []
        self._acl_cursor = None
        self.heads = None
        self._alarms = InMemoryRepository()                   # the real table: what was reported and is not filed yet
        self.raise_integrity_alarm = self._alarms.raise_integrity_alarm
        self.clear_integrity_alarms = self._alarms.clear_integrity_alarms
        self.integrity_alarms = self._alarms.integrity_alarms

    def root_kuri(self, book):
        return self.roots.get(book)

    def refresh_paths(self, book, *, root_kuri, upserts, removals, ytypes=None, sizes=None):
        m = self.paths.setdefault(book, {})
        for p in removals:
            m.pop(p, None)
        m.update(upserts)
        if root_kuri is not None:          # None → paths only (root-last)
            self.roots[book] = root_kuri

    def set_root(self, book, root_kuri):
        self.roots[book] = root_kuri

    def remove_book(self, book):
        self.removed.append(book)
        self.paths.pop(book, None)
        self.roots.pop(book, None)

    def acl_cursor(self):
        return self._acl_cursor

    def apply_acl_snapshot(self, *, channels, books, cursor):
        self.acl_snapshots.append({"channels": channels, "books": books, "cursor": cursor})
        self._acl_cursor = dict(cursor)

    def record_acl_heads(self, *, finalized_head, chain_head, updated_at):
        self.heads = {"finalized_head": finalized_head, "chain_head": chain_head}
        # heads-only: refresh finalized/chain + clear pause, but NEVER touch block_number (fail-stop)
        self._acl_cursor = {**(self._acl_cursor or {"block_number": -1}),
                            "finalized_head": finalized_head, "chain_head": chain_head, "paused": False}

    def advance_acl_cursor(self, *, cursor):
        self._acl_cursor = dict(cursor)                       # whole row (no `paused` key → pause cleared)

    def set_acl_paused(self, paused=True):
        self._acl_cursor = {**(self._acl_cursor or {}), "paused": bool(paused)}


def _chain_verify(address, message, signature):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(address)).verify(bytes.fromhex(signature), message)
        return True
    except Exception:
        return False


def _harness(*, delta=None, full=None, actant_ok=True, store_factory=None):
    chain_key = reqauth.new_device_key()
    chain_addr = reqauth.device_pub_hex(chain_key)
    device = reqauth.new_device_key()
    delegation = reqauth.make_delegation(chain_addr, reqauth.device_pub_hex(device),
                                         int(time.time()) + 3600, chain_sign=lambda m: chain_key.sign(m).hex())

    def authorize_event(token, deleg, book, kuri):
        if not actant_ok:
            return False
        try:
            reqauth.authorize_write(token, deleg, chain_verify=_chain_verify,
                                    is_actant=lambda b, a: a == chain_addr, now=int(time.time()))
            return True
        except reqauth.AuthError:
            return False

    repo = FakeRepo()
    app = FastAPI()
    enq = InProcessEnqueuer()
    add_cascade_routes(app, repository=repo, store_factory=(store_factory or (lambda b: object())),
                       enqueuer=enq,
                       authorize_event=authorize_event,
                       project_delta=(delta or (lambda store, frm, to: ({"/": to}, []))),
                       full_projection=(full or (lambda store, root: {"/": root})))
    client = TestClient(app)
    enq._client = client
    return client, repo, enq, device, delegation


def _tok(device, book, kuri):
    t = reqauth.sign_request(device, book, kuri, int(time.time()), "n1")
    return {"book": t.book, "kuri": t.kuri, "ts": t.ts, "nonce": t.nonce, "signature": t.signature}


def _deleg(d):
    return {"address": d.address, "device_pub": d.device_pub, "expiry": d.expiry, "signature": d.signature}


def _event_body(device, delegation, changes):
    c = changes[0]
    return {"token": _tok(device, c["book_uuid"], c["to_root"]), "delegation": _deleg(delegation),
            "changes": changes}


# ---- adopt (root-last) --------------------------------------------------------------------------
def test_cold_book_uses_full_projection():
    full = {"/": ROOT, "/a.txt": "blake3://a", "/b.txt": "blake3://b"}
    client, repo, enq, device, deleg = _harness(
        full=lambda s, root: dict(full),
        delta=lambda s, f, t: (_ for _ in ()).throw(AssertionError("delta must NOT run on a cold book")))
    r = client.post(EVENT_ROUTE, json=_event_body(device, deleg,
                    [{"channel_id": 2, "book_uuid": BOOK, "to_root": ROOT}]))
    assert r.status_code == 200, r.text
    assert repo.roots[BOOK] == ROOT and repo.paths[BOOK] == full


def test_warm_commit_incremental_root_last():
    upserts = {"/c.txt": "blake3://c"}
    client, repo, enq, device, deleg = _harness(delta=lambda s, f, t: (dict(upserts), ["/old.txt"]))
    repo.roots[BOOK] = "blake3://oldroot"; repo.paths[BOOK] = {"/old.txt": "x", "/keep": "k"}
    r = client.post(EVENT_ROUTE, json=_event_body(device, deleg,
                    [{"channel_id": 2, "book_uuid": BOOK, "to_root": ROOT}]))
    assert r.status_code == 200, r.text
    assert [c[0] for c in enq.calls] == [ADOPT_ROUTE]        # no fan-out
    assert repo.roots[BOOK] == ROOT
    assert repo.paths[BOOK] == {"/keep": "k", "/c.txt": "blake3://c"}   # removal + upsert applied


def test_adopt_current_is_noop():
    client, repo, enq, device, deleg = _harness()
    repo.roots[BOOK] = ROOT
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": ROOT},
                    headers={"X-AppEngine-QueueName": "q"})
    assert r.status_code == 200 and r.json()["status"] == "current"


def test_adopt_stamps_root_last_paths_before_root():
    """The failure the reviewer flagged: root must not advance before paths land. We assert the ORDER via
    a repo that records the sequence of writes."""
    order = []
    full = {"/": ROOT, "/x": "blake3://x"}
    client, repo, enq, device, deleg = _harness(full=lambda s, root: dict(full))
    orig_refresh, orig_set = repo.refresh_paths, repo.set_root
    repo.refresh_paths = lambda *a, **k: (order.append("paths"), orig_refresh(*a, **k))[1]
    repo.set_root = lambda *a, **k: (order.append("root"), orig_set(*a, **k))[1]
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": ROOT},
                    headers={"X-AppEngine-QueueName": "q"})
    assert r.status_code == 200
    assert order == ["paths", "root"]                        # paths THEN root (root-last)


def test_adopt_unreadable_base_falls_back_to_full():
    """Finding 2: a warm book whose delta raises (pruned base) rebuilds from full_projection, not 500."""
    def _delta(s, f, t):
        raise RuntimeError("base tree unreadable")
    full = {"/": ROOT, "/z": "blake3://z"}
    client, repo, enq, device, deleg = _harness(delta=_delta, full=lambda s, root: dict(full))
    repo.roots[BOOK] = "blake3://oldroot"; repo.paths[BOOK] = {"/stale": "s"}
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": ROOT},
                    headers={"X-AppEngine-QueueName": "q"})
    assert r.status_code == 200, r.text
    assert BOOK in repo.removed and repo.roots[BOOK] == ROOT and repo.paths[BOOK] == full


class _FakeStore:
    """Minimal content store for the unserved-adopt pin: only `has` matters (metadata HEAD)."""
    def __init__(self, present=frozenset()):
        self._present = set(present)

    def has(self, kuri):
        return kuri in self._present


def test_adopt_of_an_unserved_book_acks_the_task_instead_of_storming():
    """Incident 2026-08-31: the watcher pushed a projection-event for a book this content plane does not
    hold; adopt's full_projection hit ContentError('unknown kuri <root>'), the generic except 500'd, and
    Cloud Tasks retried ~100x for days. The fix: on a ContentError whose ROOT is absent from the store
    (HEAD-checked), ACK the task (2xx, non-retryable) and leave the book untouched; a book we DO serve
    (root present) stays fail-closed. Mutation-verified by the two asserts below (absent -> unserved;
    present -> 500)."""
    from content.store import ContentError

    def _full_absent(store, root):
        raise ContentError(f"unknown kuri {root}")

    # root ABSENT from the store -> unserved ack, root NOT stamped (a cold book: no base -> full runs)
    client, repo, enq, device, deleg = _harness(
        full=_full_absent, store_factory=lambda b: _FakeStore(present=frozenset()))
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": ROOT},
                    headers={"X-AppEngine-QueueName": "q"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "unserved"
    assert BOOK not in repo.roots, "an unserved ack must not stamp a root"

    # root PRESENT but the walk still raises -> a book we serve, momentarily unreadable -> fail-closed 500
    client2, repo2, *_ = _harness(
        full=_full_absent, store_factory=lambda b: _FakeStore(present=frozenset([ROOT])))
    r2 = client2.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": ROOT},
                      headers={"X-AppEngine-QueueName": "q"})
    assert r2.status_code == 500, r2.text


def test_reproject_clears_then_rebuilds_root_last():
    full = {"/": ROOT, "/x": "blake3://x", "/y": "blake3://y"}
    client, repo, enq, device, deleg = _harness(full=lambda s, root: dict(full))
    repo.paths[BOOK] = {"/stale": "blake3://old"}
    r = client.post(REPROJECT_ROUTE, json={"book_uuid": BOOK, "root_kuri": ROOT},
                    headers={"X-AppEngine-QueueName": "q"})
    assert r.status_code == 200, r.text
    assert BOOK in repo.removed and repo.paths[BOOK] == full and repo.roots[BOOK] == ROOT


# ---- ACL push (Finding 1: body-bound + monotonic) -----------------------------------------------
def _acl_body(device, deleg, channels, books, cursor):
    kuri = acl_snapshot_kuri(channels, books, cursor)
    return {"token": _tok(device, "acl", kuri), "delegation": _deleg(deleg),
            "channels": channels, "books": books, "cursor": cursor}


def test_acl_push_applies_when_body_bound():
    client, repo, enq, device, deleg = _harness()
    ch = {"1": {"actants": ["a"], "listeners": ["a"]}}
    r = client.post(ACL_ROUTE, json=_acl_body(device, deleg, ch, {"bk": 1}, {"block_number": 5}))
    assert r.status_code == 200, r.text
    assert repo.acl_snapshots and repo.acl_snapshots[-1]["channels"] == {1: {"actants": ["a"], "listeners": ["a"]}}


def test_acl_push_rejects_body_tamper():
    """A token bound to body A cannot push a swapped (attacker) body B — the digest won't match → 403."""
    client, repo, enq, device, deleg = _harness()
    good = {"1": {"actants": ["a"], "listeners": ["a"]}}
    body = _acl_body(device, deleg, good, {"bk": 1}, {"block_number": 5})
    body["channels"] = {"1": {"actants": ["attacker"], "listeners": ["attacker"]}}   # tamper AFTER signing
    r = client.post(ACL_ROUTE, json=body)
    assert r.status_code == 403 and not repo.acl_snapshots


def test_acl_push_rejects_stale_cursor():
    client, repo, enq, device, deleg = _harness()
    ch = {"1": {"actants": ["a"], "listeners": ["a"]}}
    assert client.post(ACL_ROUTE, json=_acl_body(device, deleg, ch, {"bk": 1}, {"block_number": 10})).status_code == 200
    r = client.post(ACL_ROUTE, json=_acl_body(device, deleg, ch, {"bk": 1}, {"block_number": 9}))
    assert r.status_code == 409   # monotonic: an older snapshot is refused


# ---- auth + task-gating -------------------------------------------------------------------------
def test_event_rejects_unauthorized():
    client, repo, enq, device, deleg = _harness(actant_ok=False)
    r = client.post(EVENT_ROUTE, json=_event_body(device, deleg,
                    [{"channel_id": 2, "book_uuid": BOOK, "to_root": ROOT}]))
    assert r.status_code == 403


def test_task_routes_refuse_public_traffic():
    client, repo, enq, device, deleg = _harness()
    assert client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": ROOT}).status_code == 403
    assert client.post(REPROJECT_ROUTE, json={"book_uuid": BOOK, "root_kuri": ROOT}).status_code == 403


def _hb_body(device, deleg, *, finalized_head, chain_head, block_number=None):
    kuri = acl_heartbeat_kuri(finalized_head, chain_head, block_number)
    body = {"token": _tok(device, "acl", kuri), "delegation": _deleg(deleg),
            "finalized_head": finalized_head, "chain_head": chain_head}
    if block_number is not None:
        body["block_number"] = block_number
    return body


def _apply_base(client, device, deleg, *, block_number=10):
    """Land an applied snapshot so a heartbeat has a base to refresh (else it refuses)."""
    ch = {"1": {"actants": ["a"], "listeners": ["a"]}}
    r = client.post(ACL_ROUTE, json=_acl_body(device, deleg, ch, {"bk": 1},
                    {"block_number": block_number, "finalized_head": block_number, "chain_head": block_number}))
    assert r.status_code == 200, r.text


def test_heartbeat_advances_cursor_on_quiet_chain():
    """THE FIX: a heartbeat carrying the confirmed block advances the cursor, so a live-but-quiet chain
    keeps finalized_head − block_number ≈ 0 and the gate stays open (the freeze bug this replaces)."""
    client, repo, enq, device, deleg = _harness()
    _apply_base(client, device, deleg, block_number=10)
    r = client.post(HEARTBEAT_ROUTE, json=_hb_body(device, deleg,
                    finalized_head=20, chain_head=21, block_number=20))
    assert r.status_code == 200 and r.json()["status"] == "advanced"
    assert repo._acl_cursor["block_number"] == 20 and repo._acl_cursor["finalized_head"] == 20


def test_heartbeat_heads_only_does_not_advance_block():
    """Fail-stop preserved: a heads-only heartbeat (no block_number — a halt, or cursor-current) refreshes
    liveness but NEVER advances the block, so a halted projector's lag grows and authorize fails closed."""
    client, repo, enq, device, deleg = _harness()
    _apply_base(client, device, deleg, block_number=10)
    r = client.post(HEARTBEAT_ROUTE, json=_hb_body(device, deleg, finalized_head=25, chain_head=26))
    assert r.status_code == 200 and r.json()["status"] == "heads"
    assert repo._acl_cursor["block_number"] == 10        # block frozen → lag = 25 − 10 grows, fail closed
    assert repo._acl_cursor["finalized_head"] == 25 and repo._acl_cursor.get("paused") is False


def test_heartbeat_block_is_monotonic():
    client, repo, enq, device, deleg = _harness()
    _apply_base(client, device, deleg, block_number=20)
    r = client.post(HEARTBEAT_ROUTE, json=_hb_body(device, deleg,
                    finalized_head=15, chain_head=16, block_number=15))    # stale/replayed lower value
    assert r.status_code == 200
    assert repo._acl_cursor["block_number"] == 20        # never regresses


def test_heartbeat_refuses_without_applied_base():
    """A heartbeat NEVER fabricates a cursor — with no applied snapshot the gate stays fail-closed."""
    client, repo, enq, device, deleg = _harness()
    r = client.post(HEARTBEAT_ROUTE, json=_hb_body(device, deleg,
                    finalized_head=5, chain_head=6, block_number=5))
    assert r.status_code == 200 and r.json()["status"] == "no_base"
    assert repo._acl_cursor is None                      # no cursor created out of nothing


def test_heartbeat_rejects_wrong_body_binding():
    """A heartbeat token bound to different heads can't be replayed onto other values (uniform 403)."""
    client, repo, enq, device, deleg = _harness()
    _apply_base(client, device, deleg, block_number=10)
    body = _hb_body(device, deleg, finalized_head=20, chain_head=21, block_number=20)
    body["finalized_head"] = 999                          # tamper AFTER signing → digest mismatch
    assert client.post(HEARTBEAT_ROUTE, json=body).status_code == 403


def test_heartbeat_clears_pause():
    client, repo, enq, device, deleg = _harness()
    _apply_base(client, device, deleg, block_number=10)
    repo.set_acl_paused(True)
    r = client.post(HEARTBEAT_ROUTE, json=_hb_body(device, deleg, finalized_head=12, chain_head=13))
    assert r.status_code == 200 and repo._acl_cursor.get("paused") is False   # a heartbeat = alive


def test_pause_route_marks_paused():
    client, repo, enq, device, deleg = _harness()
    body = {"token": _tok(device, "acl", "p"), "delegation": _deleg(deleg), "paused": True}
    r = client.post(PAUSE_ROUTE, json=body)
    assert r.status_code == 200 and repo._acl_cursor.get("paused") is True


def test_adopt_will_not_delta_into_a_repository_that_cannot_fan_one_out():
    """The adopt is the third `refresh_paths` caller, and the same capability rule binds it: a repository
    can be a WRAPPER (a tee over a push mirror) that defines `refresh_paths` because it can route one,
    while a backend behind it has no delta endpoint and raises — which the tee logs and swallows, so the
    delta reports success and the mirror freezes. A backend that declares it cannot take a delta sends
    this route to the full rebuild, which every backend can take.

    Pinned here because the adopt reaches `refresh_paths` on its own, so the write-through's and
    `refresh_tree`'s tests say nothing about it."""
    delta_calls = []
    full = {"/": ROOT, "/x": "blake3://x"}
    client, repo, enq, device, deleg = _harness(
        delta=lambda s, f, t: (delta_calls.append((f, t)), ({"/x": "blake3://x"}, []))[1],
        full=lambda s, root: dict(full))
    repo.supports_incremental_refresh = False           # a tee whose mirror cannot take a delta
    repo.roots[BOOK] = "blake3://oldroot"               # WARM: there is a base to diff from
    repo.paths[BOOK] = {"/stale": "s"}
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": ROOT},
                    headers={"X-AppEngine-QueueName": "q"})
    assert r.status_code == 200, r.text
    assert delta_calls == [], "a warm book must NOT be diffed into a repository that cannot fan it out"
    assert BOOK in repo.removed and repo.paths[BOOK] == full and repo.roots[BOOK] == ROOT


def test_adopt_still_deltas_a_warm_book_on_a_delta_capable_repository():
    """The converse: the guard is a capability check, not a retreat from the delta."""
    delta_calls = []
    client, repo, enq, device, deleg = _harness(
        delta=lambda s, f, t: (delta_calls.append((f, t)), ({"/x": "blake3://x"}, ["/stale"]))[1],
        full=lambda s, root: {"/": ROOT})
    repo.roots[BOOK] = "blake3://oldroot"
    repo.paths[BOOK] = {"/stale": "s"}
    r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": ROOT},
                    headers={"X-AppEngine-QueueName": "q"})
    assert r.status_code == 200, r.text
    assert delta_calls == [("blake3://oldroot", ROOT)]
    assert BOOK not in repo.removed and repo.paths[BOOK] == {"/x": "blake3://x"}


# ---- the keeper's mark (docs/design/auto-pause.md) -----------------------------------------------
KEEPER_ENV = {"INDEX_KEEPER_SA": "selfhost-keeper@example-studio.iam.gserviceaccount.com", "GOOGLE_CLOUD_PROJECT": "example-studio"}
CLAIMS = {"email": KEEPER_ENV["INDEX_KEEPER_SA"], "email_verified": True, "aud": "https://index-dot-example-studio.appspot.com"}


def _keeper_client(claims):
    from fastapi import FastAPI

    from index.projection_cascade import add_cascade_routes
    from index.runtime import keeper_check

    class Repo:
        paused = None

        def set_acl_paused(self, paused=True):
            self.paused = paused

    def verify(token):
        if isinstance(claims, Exception):
            raise claims
        return claims
    app, repo = FastAPI(), Repo()
    add_cascade_routes(app, repository=repo, store_factory=None, enqueuer=None, authorize_event=lambda *a: False,
                       project_delta=None, full_projection=None, is_keeper=keeper_check(KEEPER_ENV, verify))
    return TestClient(app), repo


def test_the_keeper_marks_the_chain_as_asleep_and_awake():
    c, repo = _keeper_client(CLAIMS)
    for paused in (True, False):
        r = c.post("/acl/keeper-pause", json={"paused": paused}, headers={"Authorization": "Bearer t"})
        assert r.status_code == 200 and repo.paused is paused
    assert c.post("/acl/keeper-pause", json={"paused": "yes"}, headers={"Authorization": "Bearer t"}).status_code == 422


@pytest.mark.parametrize("claims", [
    {**CLAIMS, "email": "arann-processor@example-studio.iam.gserviceaccount.com"}, {**CLAIMS, "email_verified": False},
    {**CLAIMS, "aud": "https://index-dot-example-studio-2.appspot.com"}, {**CLAIMS, "aud": "https://index-dot-example-studio.evil.example.org"},
    {**CLAIMS, "aud": "https://example-studio.appspot.com"}, {**CLAIMS, "aud": "https://other-dot-example-studio.appspot.com"},
    {}, None, ValueError("bad signature")])
def test_nobody_else_can_set_the_mark(claims):
    c, repo = _keeper_client(claims)
    assert c.post("/acl/keeper-pause", json={"paused": True}, headers={"Authorization": "Bearer t"}).status_code == 403
    assert repo.paused is None


def test_the_longer_form_of_its_own_address_is_its_own_too():
    c, _ = _keeper_client({**CLAIMS, "aud": "https://index-dot-example-studio.as.r.appspot.com"})
    assert c.post("/acl/keeper-pause", json={"paused": True}, headers={"Authorization": "Bearer t"}).status_code == 200


def test_without_a_token_or_a_named_keeper_there_is_no_way_in():
    from index.runtime import keeper_check
    c, repo = _keeper_client(CLAIMS)
    for h in ({}, {"Authorization": "t"}, {"Authorization": "Bearer "}):
        assert c.post("/acl/keeper-pause", json={"paused": True}, headers=h).status_code == 403
    assert repo.paused is None and keeper_check({}) is None and keeper_check({"INDEX_KEEPER_SA": "a@b"}) is None
