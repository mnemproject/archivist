#!/usr/bin/env python3
"""The lean, creds-free, ON-NODE ACL/projection push-watcher (docs/projection-cascade.md).

This is the node's thin detector that keeps a CHAIN-FREE App-Engine master index warm WITHOUT giving the
node any index DB or Datastore credentials — it signs as the deployment RUNTIME key (a trusted pusher + a
ch2 actant, NEVER sudo) and POSTs to the index over HTTPS. It is deliberately a small POLL loop (not the
full block-digest listener) so it stays cheap and PAUSES WITH THE NODE — which is what makes the dynamic
pause→snapshot chain lifecycle work: a paused node emits no heartbeat, and the index serves the last-good
ACL because the chain is frozen (see `/acl/pause` below).

Each cycle (`PUSH_INTERVAL`, default 30s):

  1. ACL — `AclProjector.apply_once()` over a `RemoteAclRepo`. The projector's THREE outcomes map to three
     posts, and the split is the whole correctness of the fail-closed gate:
       - membership CHANGED           → `apply_acl_snapshot`  → POST /acl/projection (full table + cursor)
       - membership CONFIRMED same    → `advance_acl_cursor`  → POST /acl/heartbeat WITH block_number
                                        (the cursor advances to the confirmed block, so `finalized_head −
                                         block_number` stays 0 on a live-but-quiet chain and the gate stays
                                         OPEN — the freeze this watcher's predecessor caused)
       - cursor current, or a HALT    → `record_acl_heads`    → POST /acl/heartbeat WITHOUT block_number
                                        (refresh liveness only; a halt MUST let lag grow → fail closed)
  2. PROJECTION — for every book ON A SERVED CHANNEL whose on-chain `custodian_metadata` root CHANGED
     since last cycle, POST /projection-event → the index enqueues a Cloud Task adopt (path→kuri delta
     from the content store). SERVED = the channels whose data CUSTODIAN is this
     deployment's custodian (`MNEM_CUSTODIAN_SS58`, the one the console shows) or which it is an ACTANT on.
     The custodian field serves a book provisioned for a person (only the person is its actant). A book
     the custodian merely governs is served too; the index acks such an adopt `unserved` (no retry), so it
     costs one no-op per root change (incident 2026-08-31 was the retry storm before that ack existed).
     `last_roots` is in memory: a restart re-sends one event per served channel.

Env: INDEX_URL, MNEM_RPC (default ws://127.0.0.1:9944), MNEM_CUSTODIAN_SS58 (projection scope, repeatable
via comma), MNEM_PUSH_MNEMONIC (runtime key, resolved from Secret Manager at boot), PUSH_INTERVAL,
PUSH_ONCE (1 → one cycle then exit). MNEM_PUSH_MNEMONIC_FD, when set, wins over MNEM_PUSH_MNEMONIC: the number
of an open pipe the runtime key is read from, so the key is in no environment (watcher-launch.py uses it).

Lifecycle one-shots (for the chain pauser — metarium-chain-operator's pause→snapshot tooling; NOT wired to
SIGTERM, so a plain restart/deploy never falsely pauses the gate):
  push-watcher.py --pause     mark the ACL paused BEFORE stopping the node (gate serves last-good ACL)
  push-watcher.py --resume    clear the pause explicitly (the next heartbeat/apply also clears it on wake)
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

from substrateinterface import Keypair

from content import reqauth
from mnembook.client import connect
from index.acl_projection import AclProjector, AclProjectionHalted

INDEX = os.environ["INDEX_URL"].rstrip("/")
RPC = os.environ.get("MNEM_RPC", "ws://127.0.0.1:9944")
CUSTODIANS = [c.strip() for c in os.environ.get("MNEM_CUSTODIAN_SS58", "").split(",") if c.strip()]
INTERVAL = float(os.environ.get("PUSH_INTERVAL", "30"))
ONCE = os.environ.get("PUSH_ONCE") == "1"


def _signer() -> Keypair:
    fd = os.environ.pop("MNEM_PUSH_MNEMONIC_FD", None)
    if fd is None:
        words = os.environ["MNEM_PUSH_MNEMONIC"]
    else:
        with os.fdopen(int(fd), "r", encoding="utf-8") as pipe:
            words = pipe.read()
    try:
        return Keypair.create_from_mnemonic(words.strip(), ss58_format=42)
    except Exception:  # noqa: BLE001 — never echo what was being read
        raise SystemExit("the runtime key is not valid recovery words") from None


_KP = _signer()


def _mk_auth():
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_KP.ss58_address, reqauth.device_pub_hex(device),
                                    int(time.time()) + 3600, chain_sign=lambda m: _KP.sign(m).hex())
    return device, deleg


def _deleg_json(d):
    return {"address": d.address, "device_pub": d.device_pub, "expiry": d.expiry, "signature": d.signature}


def _tok_json(device, book, kuri):
    t = reqauth.sign_request(device, book, kuri, int(time.time()), os.urandom(8).hex())
    return {"book": t.book, "kuri": t.kuri, "ts": t.ts, "nonce": t.nonce, "signature": t.signature}


def _post(path, body):
    req = urllib.request.Request(INDEX + path, data=json.dumps(body, default=str).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:  # noqa: S310 — our own index URL
            return r.status, r.read().decode(errors="replace")[:200]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:200]


# The binding digests, computed INLINE from the primitives the image ships (blake3_kuri + canonical_json)
# so this watcher never depends on the deployed image's `content` version carrying a new symbol. They MUST
# match content.index_sync.acl_snapshot_kuri / acl_heartbeat_kuri byte-for-byte (the index recomputes +
# compares; a mismatch is a uniform 403).
def _acl_snapshot_kuri(channels, books, cursor):
    from content.store import blake3_kuri
    from content.tree import canonical_json
    body = {"channels": {str(k): channels[k] for k in channels}, "books": dict(books), "cursor": dict(cursor)}
    return blake3_kuri(canonical_json(body).encode("utf-8"))


def _acl_heartbeat_kuri(finalized_head, chain_head, block_number):
    from content.store import blake3_kuri
    from content.tree import canonical_json
    body = {"finalized_head": int(finalized_head), "chain_head": int(chain_head),
            "block_number": (None if block_number is None else int(block_number))}
    return blake3_kuri(canonical_json(body).encode("utf-8"))


def _heartbeat(finalized_head, chain_head, block_number):
    """POST /acl/heartbeat. `block_number` SET = the confirmed-unchanged advance path (cursor moves to it);
    None = heads-only (cursor current, or a halt — never advance the block). token.kuri binds to the claim
    so a captured heartbeat can't be repurposed; the route's monotonic guard neutralizes replays."""
    kuri = _acl_heartbeat_kuri(finalized_head, chain_head, block_number)
    device, deleg = _mk_auth()
    body = {"token": _tok_json(device, "acl", kuri), "delegation": _deleg_json(deleg),
            "finalized_head": int(finalized_head), "chain_head": int(chain_head)}
    if block_number is not None:
        body["block_number"] = int(block_number)
    st, out = _post("/acl/heartbeat", body)
    if st != 200:
        raise RuntimeError(f"heartbeat {st}: {out}")
    return st


class RemoteAclRepo:
    """`AclProjector`-facing repo backed by the remote index. `apply_acl_snapshot` POSTs the full snapshot
    (/acl/projection) — the projector fires it only when membership CHANGES. `advance_acl_cursor` (the
    unchanged fast path) POSTs a heartbeat WITH the confirmed block, so the cursor tracks the finalized head
    on a quiet chain. `record_acl_heads` (cursor-current / fail-stop) POSTs a heads-only heartbeat, so a
    halt keeps the gate honestly fail-closed. `acl_cursor` returns None so the projector always fetches +
    compares against its in-memory `_last_applied` (the dedup lives there)."""

    def __init__(self):
        self._n = 0

    def acl_cursor(self):
        return None

    def acl_channel_count(self):
        return self._n

    def record_acl_heads(self, *, finalized_head, chain_head, updated_at):
        _heartbeat(finalized_head, chain_head, None)

    def advance_acl_cursor(self, *, cursor):
        _heartbeat(cursor.get("finalized_head", 0), cursor.get("chain_head", 0),
                   cursor.get("block_number"))

    def apply_acl_snapshot(self, *, channels, books, cursor):
        # canonicalize to the EXACT JSON-safe form we POST so the index's recomputed digest matches, then
        # bind token.kuri to that digest (the ACL table is the chain-free index's ONLY authoritative source).
        core = json.loads(json.dumps({"channels": {str(c): v for c, v in channels.items()},
                                      "books": dict(books), "cursor": dict(cursor)}, default=str))
        kuri = _acl_snapshot_kuri(core["channels"], core["books"], core["cursor"])
        device, deleg = _mk_auth()
        body = {"token": _tok_json(device, "acl", kuri), "delegation": _deleg_json(deleg), **core}
        st, out = _post("/acl/projection", body)
        if st != 200:
            raise RuntimeError(f"acl push {st}: {out}")
        self._n = len(channels)


def _set_paused(paused: bool) -> int:
    """One-shot /acl/pause (the chain pauser's hook). Signs as the runtime key; book/kuri are inert here
    (the route only trusted-pusher-auths), so bind kuri to a stable label."""
    device, deleg = _mk_auth()
    body = {"token": _tok_json(device, "acl", "pause"), "delegation": _deleg_json(deleg), "paused": paused}
    st, out = _post("/acl/pause", body)
    print(f"{'pause' if paused else 'resume'}: {st} {out}", flush=True)
    return 0 if st == 200 else 1


def _served_channels(channels: dict, actors) -> set:
    """The channels this deployment's CUSTODIAN (`actors`, the custodian ss58s) serves: the ones it is the
    data CUSTODIAN of (the same custodian the console shows for a book), or an ACTANT on.

    Why the custodian field: a book the custodian provisions for a person seats only the person as actant,
    so the actant rule alone never served it and the index never learned it (mnembyte ch48, 2026-12-12).
    The cost: the field is the same on every channel of a deployment, so a book it merely governs (the
    b0273ce6/ch23 case, Incident 2026-08-31) is served too. That is now safe: the adopt acks a book whose
    root this index does not hold (`unserved`, no retry), so it is one acked no-op per root change, never
    a retry storm. Two older mistakes stay pinned in the tests: the push SIGNER (`_KP`) is a narrow runtime
    key, and filtering on it drops every authored channel (`served_channels=2`)."""
    actors = set(actors or [])
    return {int(cid) for cid, m in (channels or {}).items()
            if (m or {}).get("custodian") in actors or actors & set((m or {}).get("actants") or [])}


def _events_to_push(books: dict, served, channel_root, last_roots: dict) -> list:
    """The (book_uuid, channel_id, to_root) projection events to POST this cycle — pure, so the loop is
    just `POST each; on 200 advance last_roots`. A book qualifies when its channel is SERVED (`served`
    is None → filtering disabled, e.g. a membership-read blip → the index's unserved-ack guard backstops)
    AND its channel root is non-empty AND CHANGED since last cycle. One event per channel per cycle
    (channels hold one book here; deduped so a shared channel can't double-post the same root)."""
    out, seen = [], set()
    for book, cid in books.items():
        cid = int(cid)
        if cid in seen:
            continue
        if served is not None and cid not in served:
            continue
        root = channel_root(cid)
        if not root or last_roots.get(cid) == root:
            continue
        out.append((book, cid, root))
        seen.add(cid)
    return out


def _change_for(client, book, cid, root):
    """The projection-event change for `book`'s new `root`, carrying the channel's commit head so the adopt
    stamps each row with the commit that changed it (IX1b) — or None when the head could not be READ.

    None means WAIT: the caller skips the event this cycle without advancing `last_roots`, so the next
    cycle (`PUSH_INTERVAL`) pushes it again, with its head. Pushing it unstamped instead (as this watcher
    did) left the rows with no `created_commit` for good: the adopt diffs from the index's new root next
    time and never revisits them, and the custodian console cannot decide a request whose row has no
    filing stamp (mnembyte request 614fc34f, 2026-12-02). A channel with no commit yet answers None from
    `channel_commit_head` — an answer, not a failure — and is pushed without one, as before."""
    change = {"channel_id": int(cid), "book_uuid": book, "to_root": root}
    try:
        head = client.channel_commit_head(int(cid))
    except Exception as e:  # noqa: BLE001 — RPC/socket: unreadable now, not absent
        print(f"commit-head read failed for ch{cid} ({type(e).__name__}: {e}); waiting for the next cycle "
              f"rather than projecting {book} unstamped", flush=True)
        return None
    if head:
        change["commit_kuri"] = head     # IX1b: the adopt stamps rows with their commits
    return change


def _run_loop() -> None:
    client = connect([RPC], auto_sign=True)
    # ONE long-lived projector: its in-memory dedup POSTs the full /acl/projection ONLY on a membership
    # change and the cheap heartbeat every other cycle. `custodians` scopes both the ACL projection and the
    # projection-event fan-out to this deployment's channels.
    proj = AclProjector(client, RemoteAclRepo(),
                        alarm=lambda m: print("ALARM:", m, flush=True),
                        custodians=CUSTODIANS or None)
    last_roots: dict = {}
    print(f"push-watcher up: index={INDEX} signer={_KP.ss58_address} scope={CUSTODIANS} "
          f"interval={INTERVAL}s", flush=True)
    while True:
        try:
            out = proj.apply_once()
            _fin_n, fin_hash = client.finalized_head()
            books = client.books_snapshot(block_hash=fin_hash)   # {book_uuid: channel}
            try:
                served = (_served_channels(client.channels_snapshot(block_hash=fin_hash), CUSTODIANS)
                          if CUSTODIANS else None)   # no custodian scope configured → don't filter
            except Exception as e:  # noqa: BLE001 — a membership-read blip must not stall projection
                print(f"served-scope read failed ({type(e).__name__}: {e}); not filtering this cycle",
                      flush=True)
                served = None        # unknown scope → don't filter (index unserved-ack guard backstops)
            events = _events_to_push(books, served, client.channel_custodian_metadata, last_roots)
            pushed = 0
            for book, cid, root in events:
                change = _change_for(client, book, cid, root)
                if change is None:
                    continue                         # head unreadable: retried next cycle, with its head
                device, deleg = _mk_auth()
                body = {"token": _tok_json(device, book, root), "delegation": _deleg_json(deleg),
                        "changes": [change]}
                st, msg = _post("/projection-event", body)
                if st == 200:
                    last_roots[int(cid)] = root
                    pushed += 1
                else:
                    print(f"projection-event {book} ch{cid}: {st} {msg}", flush=True)
            scope = "all" if served is None else len(served)
            print(f"cycle ok: acl={out.get('reason')} applied={out.get('applied')} "
                  f"block={out.get('block_number')} events_pushed={pushed}/{len(books)} "
                  f"served_channels={scope}", flush=True)
        except AclProjectionHalted as e:
            print("cycle HALTED (acl):", e, flush=True)
        except Exception as e:  # noqa: BLE001 — a resident loop never dies on a transient
            print("cycle error:", type(e).__name__, e, flush=True)
        if ONCE:
            break
        time.sleep(INTERVAL)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--pause" in argv:
        return _set_paused(True)
    if "--resume" in argv:
        return _set_paused(False)
    _run_loop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
