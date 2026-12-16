#!/usr/bin/env python3
"""Prove a cloud content node's DURABLE WRITE PATH end to end — the "we cannot lose data" guard.

The failure this exists to catch: a git-over-books / remote-actant push that lands sealed bytes on a
gateway's ephemeral local disk (or nowhere) instead of the authoritative object store — so the bytes are
readable from the writing node yet ABSENT from the bucket every other reader/deployer pulls from. PR #158
added the fix (the index mints a signed PUT straight into the private bucket via `POST /authorize-write`),
but the path has three independent things that can each silently break it:

  1. the runtime never wired `write_url_minter`      -> `/authorize-write` 404s (route missing) or 403s
  2. `INDEX_CLOUD_STORE_REF` unset                    -> minter is None -> 403 (no bucket to PUT into)
  3. the index SA lacks storage.objects.create       -> mint succeeds, the PUT itself 403s at GCS

Each leaves reads working, so nothing looks wrong until a real writer loses data. This canary drives the
WHOLE path — R3-sign a write, mint a PUT, PUT unique bytes, read them back through the read path, then
delete the canary — and FAILS LOUD with the specific cause. Run it post-deploy (a deploy gate) and on a
supervision cadence (arann). Idempotent + self-cleaning: the canary object is deleted on success.

  MNEM_OPERATOR_MNEMONIC=… ops/verify-durable-write.py --index https://index.mnem.com \
      --book a09d6ede-39a2-5501-beb9-c35b796a6174 --store-ref gs://<bucket>
      [--keyfile ~/Projects/mnemchain/keys/mnem-archivist-scribe.json]

The signer must be an ACTANT of the book's channel (writes gate on the actant set) — the custodian on its
own request book (ch4) is the natural canary identity. Exit 0 = the durable path round-trips; non-zero =
broken, with the cause named.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "services", "content"))

from content import reqauth  # noqa: E402
from content.store import blake3_kuri  # noqa: E402


def _post(url: str, body: dict, timeout: int = 15) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {"detail": e.read().decode(errors="replace")[:300]}


def _put(url: str, data: bytes, timeout: int = 30) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:300]


def _get(url: str, timeout: int = 30) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]


def _load_mnemonic(keyfile: str | None) -> str:
    if os.environ.get("MNEM_OPERATOR_MNEMONIC"):
        return os.environ["MNEM_OPERATOR_MNEMONIC"]
    if not keyfile:
        raise SystemExit("no key: set MNEM_OPERATOR_MNEMONIC or pass --keyfile")
    d = json.load(open(os.path.expanduser(keyfile)))
    for path in (("mnemonic",), ("sr25519_mnemonic",), ("secretPhrase",), ("sudo", "secretPhrase")):
        cur = d
        try:
            for k in path:
                cur = cur[k]
            if isinstance(cur, str):
                return cur
        except (KeyError, TypeError):
            continue
    raise SystemExit(f"no mnemonic found in {keyfile}")


def fail(step: str, detail: str) -> int:
    print(f"\n❌ DURABLE WRITE BROKEN at: {step}\n   {detail}", file=sys.stderr)
    return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Prove the cloud durable-write path (R3 mint -> PUT -> readback).")
    ap.add_argument("--index", required=True, help="index origin, e.g. https://index.mnem.com")
    ap.add_argument("--book", required=True, help="a book whose channel the signer is an ACTANT of (e.g. ch4)")
    ap.add_argument("--store-ref", default=os.environ.get("MNEM_CLOUD_STORE_REF"),
                    help="gs://bucket[/prefix] — for canary cleanup + a direct bucket check (optional)")
    ap.add_argument("--keyfile", default=None, help="json holding the signer mnemonic (or MNEM_OPERATOR_MNEMONIC)")
    ap.add_argument("--keep", action="store_true", help="don't delete the canary object (debug)")
    args = ap.parse_args(argv)

    from substrateinterface import Keypair  # lazy heavyweight dep
    kp = Keypair.create_from_mnemonic(_load_mnemonic(args.keyfile), ss58_format=42)
    requester = kp.ss58_address
    index = args.index.rstrip("/")

    # unique canary bytes -> a fresh content-addressed kuri (write-once won't skip it)
    canary = f"mnem-durable-write-canary {requester} {time.time()} {os.urandom(8).hex()}".encode()
    kuri = blake3_kuri(canary)
    body = reqauth.authorize_request_body(requester, lambda m: kp.sign(m).hex(), args.book, kuri,
                                          now=int(time.time()), nonce=os.urandom(8).hex())

    print(f"canary: book={args.book} kuri={kuri} bytes={len(canary)} signer={requester}")

    # 1. MINT a signed PUT
    st, out = _post(f"{index}/authorize-write", body)
    if st == 404:
        return fail("mint (POST /authorize-write -> 404)",
                    "route missing — the index runtime did not wire write_url_minter (pre-#158 or main() not wired). "
                    "Redeploy current main; verify INDEX_CLOUD_STORE_REF is set.")
    if st == 403:
        return fail("mint (POST /authorize-write -> 403)",
                    "no PUT URL minted. Causes: INDEX_CLOUD_STORE_REF unset (no bucket -> minter None), or the "
                    f"signer {requester} is not an ACTANT of book {args.book}'s channel.")
    if st != 200 or not out.get("put_url"):
        return fail(f"mint (POST /authorize-write -> {st})", json.dumps(out)[:300])
    put_url = out["put_url"]
    print("  ✓ minted signed PUT")

    # 2. PUT the bytes durably into the bucket
    st, err = _put(put_url, canary)
    if st == 403:
        return fail("durable PUT (signed URL -> 403 at the object store)",
                    "the index SA can mint but cannot CREATE objects — grant roles/storage.objectAdmin (objects.create) "
                    f"on the content bucket to the index service account. GCS said: {err}")
    if st not in (200, 201):
        return fail(f"durable PUT (-> {st})", err)
    print("  ✓ PUT landed in the bucket")

    # 3. READ IT BACK through the read path (proves it's actually in the authoritative store, keyed where reads look)
    st, out = _post(f"{index}/authorize-request", body)
    if st != 200:
        return fail(f"read-back mint (POST /authorize-request -> {st})", json.dumps(out)[:300])
    get_url = out.get("redirect_url")
    if not get_url:
        return fail("read-back", "no redirect_url — url_minter (read side) not wired despite cloud mode")
    st, data = _get(get_url)
    if st != 200:
        return fail(f"read-back GET (-> {st})", str(data)[:300])
    if data != canary:
        return fail("read-back integrity", f"bytes differ (got {len(data)}B, expected {len(canary)}B) — "
                    "the PUT key and the read key DIVERGE (per-book prefix mismatch).")
    print("  ✓ read back the exact bytes (PUT key == read key)")

    # 4. cleanup — the canary is orphaned (no tree references it); delete it so production stays clean
    if not args.keep and args.store_ref:
        try:
            sys.path.insert(0, os.path.join(ROOT, "services", "content"))
            from content.cloud_store import GcsObjectStoreClient, object_key
            bucket, _, prefix = args.store_ref.removeprefix("gs://").partition("/")
            prefix = (prefix + "/") if prefix and not prefix.endswith("/") else prefix
            key = object_key(kuri, prefix=f"{prefix}{args.book}/")
            GcsObjectStoreClient(bucket).delete_object(key)
            print("  ✓ canary deleted")
        except Exception as e:  # noqa: BLE001 — cleanup is best-effort, never fails the verdict
            print(f"  ! canary NOT deleted ({e}); harmless orphan at {args.book}/…/{kuri}", file=sys.stderr)

    print("\n✅ DURABLE WRITE OK — mint → PUT → read-back round-trips into the authoritative store.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
