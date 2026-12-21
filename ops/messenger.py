#!/usr/bin/env python3
"""messenger client CLI (SRV-6) — send / read threaded, end-to-end-sealed messages over the messenger
service (docs/messenger-design.md §3, Layer 4). The MEMBER side: it proves the whole pipe headless.

Unlike post-office (`ops/send-mail.py`), a member holds NO seat on the messages book — they talk only to
the messenger SERVICE over a signed HTTP interface, and the service (its operator, the book's sole actant)
is the only writer. So there is nothing to R3-sign against a book; instead every request carries a detached
sr25519 signature over the canonical request string (`messenger.auth.canonical_request`), in three headers:

    X-Mnem-Address / X-Mnem-Timestamp / X-Mnem-Signature

Bodies stay end-to-end sealed: `send` resolves each recipient's X25519 enc_key from the service
(`GET /enc-key/{addr}`), seals the body client-side with a fresh per-message key (`content.message`,
reusing post-office's proven envelope crypto) BEFORE it touches the wire, and the service/book only ever
hold ciphertext. `thread` pulls the sealed messages back and decrypts locally with your X25519 private key.
We also seal a copy to YOURSELF so you can read your own sent messages (extra wrapped-key, `to` unchanged).

  ops/messenger.py --url https://messenger…:PORT --keyfile ~/.mnem-archivist/<name>/join-keys.json \
      send --to <recipient-ss58> [--to …] [--subject "hi"] --body "hello"
  ops/messenger.py --url … --keyfile … send --thread-id <T> --in-reply-to <parent-uuid> --body "reply"
  ops/messenger.py --url … --keyfile … inbox
  ops/messenger.py --url … --keyfile … thread --thread-id <T>
  ops/messenger.py --url … --keyfile … mark-read --thread-id <T> [--seq N]

`--keyfile` is your join-keys.json — it holds `sr25519_mnemonic` (the acting address + request signer) and
`enc_private_hex` / `enc_public_hex` (your X25519 keys, for sealing to yourself + decrypting on read). No
content key and no chain access on this side: the service mediates every read + write.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
sys.path.insert(0, os.path.join(_ROOT, "services", "content"))

from content import crypto, keywrap, message as msg  # noqa: E402


def _auth():
    """Load `messenger.auth` by file — the ONE source of the canonical-request string the service verifies.
    Imported directly (not `from messenger import auth`) so the client needs no fastapi: the messenger
    package `__init__` pulls in the HTTP app, but a member's machine only needs the pure signing envelope."""
    spec = importlib.util.spec_from_file_location(
        "messenger_auth", os.path.join(_ROOT, "services", "messenger", "messenger", "auth.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- pure helpers (testable without a live service) ------------------------------------------------

def signed_headers(sign, address: str, method: str, path: str, body: bytes, ts: int) -> dict:
    """The three signed-request headers for a request. `sign(message:str)->hex` is the sr25519 signer
    (real: `keypair.sign(m).hex()`); the signed message is EXACTLY `canonical_request(...)` so the service
    reconstructs and verifies it byte-for-byte. `ts` is unix seconds (freshness / anti-replay)."""
    canonical = _auth().canonical_request(method, path, str(ts), body)
    return {"X-Mnem-Address": address, "X-Mnem-Timestamp": str(ts),
            "X-Mnem-Signature": sign(canonical)}


def seal_send(sender: str, recipients: list, body: bytes, *, created_at: str, nonce: str,
              recipient_enc_keys: dict, subject=None, thread_id=None) -> dict:
    """Build the `/send` wire body — seal the body client-side, derive the deterministic ids the service
    re-derives. `recipient_enc_keys` maps every party we seal TO (the recipients AND the sender, so the
    sender can read their own message) → that party's RECORD (`{enc_key, enc_keys[]}`, as the service's
    `/enc-key` returns it; wrapped v2 to a PQ-seed hybrid key and never v1 to a party carrying a PQ-seed entry,
    `KeyDeliveryError` instead, build plan N3b; the wire then carries `schemes`) or raw X25519 bytes (v1). The message uuid is derived from the
    same wire fields the service uses (`content.message.message_uuid`) so our seal `context` matches what
    the recipient rebuilds from `msg["uuid"]`. A NEW thread mints its id here; a reply carries `thread_id`
    forward. `to` on the wire stays the true recipient list (sealing to self adds only a wrapped-key)."""
    uid = msg.message_uuid(sender, recipients, created_at, subject, nonce)
    tid = thread_id or msg.new_thread_id(sender, recipients, subject, nonce)
    env = msg.seal_message(body, recipient_enc_keys, context=msg.message_context(uid))
    wire = {"to": list(recipients), "thread_id": tid, "created_at": created_at, "nonce": nonce, **env}
    if subject is not None:
        wire["subject"] = subject
    return wire


def recipient_record(enc_key_answer: dict, *, classical: bool = False) -> dict:
    """The record `seal_send` seals by, from the service's `/enc-key/<address>` answer: `{enc_key, enc_keys[]}`, the
    address's verified principal's keys. A current service always answers `enc_keys` (`[]` for a classical member). A
    service older than build plan N3b leaves it out, so it does not say whether the member is post-quantum native:
    that answer is REFUSED unless `classical` (then sealed v1), never guessed."""
    keys = enc_key_answer.get("enc_keys")
    if not isinstance(keys, list):
        if not classical:
            raise SystemExit(f"the messenger did not say whether {enc_key_answer.get('address') or 'this member'} "
                             f"is post-quantum native (a service older than N3b); pass --classical to seal v1 anyway")
        return {"enc_key": enc_key_answer["enc_key"]}
    return {"enc_key": enc_key_answer["enc_key"], "enc_keys": keys}


def self_record(status: int, enc_key_answer: dict, my_pub: bytes, *, classical: bool = False) -> dict:
    """The record the sender's own copy (the self-wrap) is sealed by: the sender's OWN filed principal as the service
    resolves it, and only when its `enc_key` is the keyfile's. Never the bare `my_pub`: every wrap shares the one
    per-message key, so a v1 self-wrap of a post-quantum sender would expose the whole message. Refused otherwise
    (send with --no-self-copy to keep no copy)."""
    if status != 200 or not enc_key_answer.get("enc_key") or enc_key_answer.get("enc_key") != my_pub.hex():
        raise SystemExit("your own filed principal does not resolve to this keyfile's enc key, so your own copy "
                         "cannot be sealed by your record; send with --no-self-copy, or file your principal first")
    return recipient_record(enc_key_answer, classical=classical)


def open_for_me(record: dict, my_address: str, my_private: bytes):
    """Decrypt one thread message addressed to (or sent by, if self-sealed) me → plaintext bytes, or None
    if there is no wrapped key for me (not a recipient / not self-sealed). Unwrap/decrypt failures raise
    the `content.keywrap`/`content.crypto` errors the caller reports (never fatal to the whole thread)."""
    wrapped = (record.get("wrapped_keys") or {}).get(my_address)
    if not wrapped:
        return None
    return msg.open_message(record["sealed_body"], wrapped, my_private,
                            context=msg.message_context(record["uuid"]),
                            scheme=(record.get("schemes") or {}).get(my_address))   # message 1.1.0 `schemes`


# --- live HTTP (a member's calls to the service) ---------------------------------------------------

class _Client:  # pragma: no cover — exercised against a live service
    def __init__(self, url: str, sign, address: str):
        self._base = url.rstrip("/")
        self._sign = sign
        self._addr = address

    def _do(self, method: str, path: str, body: dict | None = None):
        raw = json.dumps(body).encode() if body is not None else b""
        headers = signed_headers(self._sign, self._addr, method, path, raw, int(time.time()))
        if body is not None:
            headers["content-type"] = "application/json"
        req = urllib.request.Request(self._base + path, data=(raw if body is not None else None),
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            except ValueError:
                return e.code, {"detail": "<non-JSON error>"}

    def enc_key(self, address: str):
        return self._do("GET", f"/enc-key/{address}")

    def send(self, wire: dict):
        return self._do("POST", "/send", wire)

    def inbox(self):
        return self._do("GET", "/inbox")

    def thread(self, thread_id: str):
        return self._do("GET", f"/thread/{thread_id}")

    def mark_read(self, thread_id: str, seq: int | None):
        return self._do("POST", "/mark-read",
                        {"thread_id": thread_id, **({"seq": seq} if seq is not None else {})})


_READER_REFUSAL: list = []


def _reader_private(keys: dict, keyfile: str):
    """The key messages are opened with: a born-native identity's PQ-seed bundle (fail closed), else as before."""
    _ops = os.path.dirname(os.path.abspath(__file__))
    if _ops not in sys.path:
        sys.path.insert(0, _ops)
    from _pq_publish import ReaderRefused, reader_private
    try:
        return reader_private(keys, keyfile=os.path.expanduser(keyfile))
    except ReaderRefused as e:
        _READER_REFUSAL.append(str(e))      # only `thread` needs the key: send / inbox / mark-read go on without it
        return None


def _load_identity(keyfile: str):  # pragma: no cover — reads a real keyfile
    """(sign, address, enc_public, enc_private) from a join-keys.json. `sign(msg)->hex` is the sr25519
    request signer; the X25519 keys seal to self + decrypt on read."""
    from substrateinterface import Keypair
    _READER_REFUSAL.clear()             # a refusal belongs to the identity loaded NOW, not an earlier one
    with open(os.path.expanduser(keyfile), encoding="utf-8") as f:
        s = json.load(f)
    kp = Keypair.create_from_mnemonic(s["sr25519_mnemonic"], ss58_format=42)
    priv = _reader_private(s, keyfile) if s.get("enc_private_hex") else None
    if s.get("enc_public_hex"):
        pub = bytes.fromhex(s["enc_public_hex"])
    elif priv is not None:                      # older keyfiles carry only the private key — derive the pub
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        pub = X25519PrivateKey.from_private_bytes(priv[:32]).public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    else:
        pub = None
    return (lambda m: kp.sign(m).hex()), kp.ss58_address, pub, priv


# --- subcommands (live) ----------------------------------------------------------------------------

def cmd_send(client, sender, my_pub, args) -> int:  # pragma: no cover — live wiring
    recipients = list(dict.fromkeys(args.to))       # de-dup, preserve order
    if not recipients:
        raise SystemExit("send needs at least one --to <ss58>")
    if bool(args.body) == bool(args.body_file):
        raise SystemExit("pass exactly one of --body <text> / --body-file <path>")
    body = (open(os.path.expanduser(args.body_file), "rb").read() if args.body_file
            else args.body.encode("utf-8"))

    # resolve every recipient's RECORD (enc_key + enc_keys[]) from the service; seal to self too (read your own
    # sent message), by your own filed record when the service has it, so a post-quantum sender's self-wrap is v2
    # and never the weak wrap of the message (every wrap shares one per-message key).
    enc_keys: dict = {}
    if my_pub and not args.no_self_copy:
        st, out = client.enc_key(sender)
        enc_keys[sender] = self_record(st, out, my_pub, classical=args.classical)
    for addr in recipients:
        st, out = client.enc_key(addr)
        if st != 200:
            raise SystemExit(f"enc-key lookup for {addr} failed ({st}): {out.get('detail')}")
        if not out.get("member"):
            raise SystemExit(f"{addr} is not a member of this messenger — cannot send to them")
        if not out.get("enc_key"):
            raise SystemExit(f"{addr} has no resolvable enc_key (no filed principal) — undeliverable")
        enc_keys[addr] = recipient_record(out, classical=args.classical)

    created_at = args.created_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    nonce = os.urandom(16).hex()
    from content.keydelivery import KeyDeliveryError
    try:
        wire = seal_send(sender, recipients, body, created_at=created_at, nonce=nonce,
                         recipient_enc_keys=enc_keys, subject=args.subject, thread_id=args.thread_id)
    except KeyDeliveryError as exc:
        raise SystemExit(f"refused: {exc}")
    if args.in_reply_to:
        wire["in_reply_to"] = args.in_reply_to
    st, out = client.send(wire)
    if st != 201:
        print(f"REJECTED ({st}): {out.get('detail')}", file=sys.stderr)
        return 1
    print(f"sent — thread {out['thread_id']} seq {out['seq']} ({out['uuid']})", file=sys.stderr)
    print(json.dumps(out, indent=2))
    return 0


def cmd_inbox(client, _sender, _pub, _args) -> int:  # pragma: no cover — live wiring
    st, out = client.inbox()
    if st != 200:
        print(f"inbox failed ({st}): {out.get('detail')}", file=sys.stderr)
        return 1
    threads = out.get("threads", [])
    for t in threads:
        flag = f"  ({t['unread']} unread)" if t.get("unread") else ""
        print(f"{t['thread_id']}  seq {t['head_seq']:>3}  {t.get('subject') or '(no subject)'}{flag}"
              f"   {t.get('updated_at', '')}")
    print(f"{len(threads)} thread(s) for {out.get('address')}", file=sys.stderr)
    return 0


def cmd_thread(client, sender, _pub, args) -> int:  # pragma: no cover — live wiring
    _sign, _addr, _pub2, priv = args._identity
    if not priv:
        raise SystemExit(_READER_REFUSAL[-1] if _READER_REFUSAL else
                         "your keyfile has no enc_private_hex — needed to open sealed messages")
    st, out = client.thread(args.thread_id)
    if st != 200:
        print(f"thread failed ({st}): {out.get('detail')}", file=sys.stderr)
        return 1
    for rec in out.get("messages", []):
        print("=" * 78)
        print(f"seq {rec['seq']}  from {rec['sender']}"
              + (f"  (reply to {rec['in_reply_to']})" if rec.get("in_reply_to") else ""))
        if rec.get("subject"):
            print(f"subject: {rec['subject']}")
        print(f"at {rec['created_at']}")
        print("-" * 78)
        try:
            pt = open_for_me(rec, sender, priv)
        except (keywrap.KeyUnwrapError, crypto.DecryptionError) as e:
            print(f"! could not open ({type(e).__name__})", file=sys.stderr)
            continue
        if pt is None:
            print("[not addressed to you]")
            continue
        try:
            print(pt.decode("utf-8"))
        except UnicodeDecodeError:
            print(f"[{len(pt)} bytes of non-text body]")
    print("=" * 78)
    return 0


def cmd_mark_read(client, _sender, _pub, args) -> int:  # pragma: no cover — live wiring
    st, out = client.mark_read(args.thread_id, args.seq)
    if st != 200:
        print(f"mark-read failed ({st}): {out.get('detail')}", file=sys.stderr)
        return 1
    print(f"thread {out['thread_id']}: read up to seq {out['last_seq_seen']} "
          f"({out['unread']} unread)", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="messenger client — send / read sealed, threaded messages.")
    ap.add_argument("--url", required=True, help="the messenger service origin, e.g. https://messenger…:PORT")
    ap.add_argument("--keyfile", required=True, help="your join-keys.json (sr25519 + X25519 keys)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("send", help="send a message (new thread, or a reply with --thread-id)")
    s.add_argument("--to", action="append", default=[], metavar="SS58", help="recipient address (repeatable)")
    s.add_argument("--subject", default=None, help="cleartext thread subject (set on the root)")
    s.add_argument("--body", default=None, help="the message body (plaintext)")
    s.add_argument("--body-file", default=None, help="read the body bytes from this file instead")
    s.add_argument("--thread-id", default=None, help="reply into this existing thread (else a new thread)")
    s.add_argument("--in-reply-to", default=None, help="parent message uuid (optional, for a reply)")
    s.add_argument("--created-at", default=None, help="ISO created_at (defaults to now, UTC)")
    s.add_argument("--classical", action="store_true",
                   help="seal v1 to a member the messenger does not say is post-quantum native (a service older "
                        "than N3b); refused otherwise")
    s.add_argument("--no-self-copy", action="store_true",
                   help="keep no copy for yourself (when your own principal does not resolve to your keyfile)")

    sub.add_parser("inbox", help="list your threads + unread counts")

    t = sub.add_parser("thread", help="read + decrypt a thread")
    t.add_argument("--thread-id", required=True)

    m = sub.add_parser("mark-read", help="advance your read cursor in a thread")
    m.add_argument("--thread-id", required=True)
    m.add_argument("--seq", type=int, default=None, help="mark read up to this seq (default: the head)")
    return ap


def main(argv=None) -> int:  # pragma: no cover — env/live-wired entrypoint
    args = build_parser().parse_args(argv)
    sign, address, pub, priv = _load_identity(args.keyfile)
    args._identity = (sign, address, pub, priv)
    client = _Client(args.url, sign, address)
    handler = {"send": cmd_send, "inbox": cmd_inbox, "thread": cmd_thread,
               "mark-read": cmd_mark_read}[args.cmd]
    return handler(client, address, pub, args)


if __name__ == "__main__":
    raise SystemExit(main())
