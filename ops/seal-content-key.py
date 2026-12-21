#!/usr/bin/env python3
"""Seal ONE book's content key to a joiner's X25519 enc_key — the HUMAN-RUN half of the join handshake.

This is a DELIBERATE HUMAN STEP, split out of `join-accept.py` on purpose. Sealing a real deployment/book
content key to an inbound public key is exactly the read-a-secret-then-encrypt-it-to-a-stranger shape a data-
exfiltration guard blocks in-process — and rightly so. So the AGENT never seals: it assembles everything else
(the grant checklist, the Packet-2 skeleton with keyring placeholders) and hands YOU the exact commands; YOU
run this yourself, per granted book, where the book keys actually live, and paste each entry into Packet 2.

Per-book keys (the per-book-key model): a deployment has a KEYRING, not one master key — you seal each granted
book's OWN key. Revoking one reader later = rotate + re-seal THAT book only.

  ops/seal-content-key.py --book-uuid <bookUUID> --channel <id> \\
      --recipient-json <the joiner's Packet 1 (JSON)> \\
      --key-file <path-or-hex of THAT book's content key>  [--enc-key <their X25519 hex>] [--book-label <name>]
  ops/seal-content-key.py ... --principal-of <their ss58> [--seat-channel <ch1>]  ...   # a seated member: the
                                         #   principal the custodian's seating record vouches for (ch1 defaults to
                                         #   MNEM_INVENTORY_CHANNEL, the custodian's own principal channel)
  ops/seal-content-key.py ... --enc-key <their X25519 hex> --classical ...   # a recipient with NO hybrid key
  # run with a venv that has the content deps, e.g. services/bootstrap/.venv/bin/python

It prints ONE keyring entry (JSON) — `{bookUUID, channel, book_label, sealed_key_b64, sha256[, scheme]}` — to paste
into the Packet-2 keyring. The joiner unseals it with their enc-PRIVATE and recovers the exact key. The sealed blob +
its sha256 are all that leave this machine; the raw key never does.

THE SCHEME FOLLOWS THE RECIPIENT, AND FAILS CLOSED (post-quantum design PD1, build plan N2). The entry is built by
mnem-core's `keydelivery.join_keyring_entry`, the same rule every automated sealer follows: v2 (post-quantum) when the
recipient's record carries a PQ-seed `enc_keys[]` entry, and NEVER v1 to such a recipient (it refuses instead); v1
only to a recipient with no PQ-seed entry (v2 to an old-label entry [transition]). So the recipient's RECORD is what
this needs, not just its 32-byte `enc_key`. WHAT EACH SOURCE AUTHENTICATES:
  * `--recipient-json <Packet 1>` (the STRONG path): `check_join_request` verifies the joiner's own signature, which
    covers `enc_key` and, for a 1.2.0 packet, the SHA-256 of its 1,600-byte hybrid key. A swapped enc_key, a swapped
    or stripped ML-KEM half all fail it; a verified 1.1.0 packet is genuinely classical (a 1.2.0 signature never
    verifies as 1.1.0), so it is sealed v1.
  * `--principal-of <ss58> --seat-channel <ch1>`: the principal the custodian's SEATING RECORD vouches for, by the
    SAME checks the key deliverer runs before it seals (`custodian_toolbox.seat_record.seat_verdict`, as
    `KeyDeliverer._recipient` calls it), with the custodian's stack from the environment (as ops/seed-whoami.py:
    MNEM_RPC, MNEM_KEYRING_PATH, MNEM_INVENTORY_CHANNEL, MNEM_INVENTORY_BOOK, the store). It PROVES: the
    custodian's own `operator_seat` for the address (in its ch1 book, which only the custodian writes, at ch1's
    anchored root) names a principal channel, and the chain's `PrincipalChannelOf` (which the address sets itself)
    equals it; that channel is plainly the address's own private principal book (configured by the custodian,
    writers within {custodian, address}, the address seated on it); the principal is the leaf at its FIXED path
    `/principals/<uuid5(address)>.yobj` at that book's anchored root (never the first principal found), and it
    verifies for the address; and, where the seat RECORDS an enc_key (operator_seat 1.2.0 on), the principal's
    `enc_key` equals it. Any hold refuses, naming the reason. THE SEATING RECORD IS ch1 ITSELF, never a number
    taken on trust: `--seat-channel` defaults to MNEM_INVENTORY_CHANNEL (the custodian's principal channel, which
    the stack already needs) and must equal it when both are given, and ch1's configurator's own
    `PrincipalChannelOf` must be ch1. A book the custodian configured but members write (the request book, say)
    is refused as a seating record, so a seat a member filed there never vouches for anyone. It does NOT prove: the enc keys of a seat recorded
    without an enc_key (older seats; the deliverer accepts those too): the address writes its own principal book
    and a principal's signature covers only `mnem-principal:<id>`, so someone holding its sr25519 key could
    rewrite that leaf. With a recorded enc_key the X25519 half is pinned, and a v2 seal also needs that half's
    private key to open; the ML-KEM half itself is not recorded (binding the keys is design D-d, PQ6).
  * `--recipient-json <principal>`: the same record handed over as a file. It must be the principal AS FILED in
    their principal book, never one the requester hands over: its signature is checked, but nothing here can tell a
    file whose `enc_key` / `enc_keys` were changed after filing. What IS caught: a stripped PQ-seed entry (below),
    and a swapped `enc_key` whose PQ-seed entry no longer matches it (core refuses: no qualifying key). What is NOT:
    a file whose enc_key AND PQ-seed entry were both replaced by someone else's; use `--principal-of`.
  * For EITHER principal source, a record carrying NO PQ-seed entry is REFUSED unless `--classical` says the
    recipient publishes no hybrid key: a stripped entry cannot be told from a classical identity, and a v1 seal to
    a PQ-native recipient is what the fail-closed rule forbids.
  * `--enc-key` alone is REFUSED unless `--classical`, for the same reason. `--enc-key` with a record must equal the
    record's.
The autoapprover's seal queue (a delivery it deferred) names the requester, `--principal-of <requester>`, and
the custodian's real ch1 from its seat registry, `--seat-channel <N>`.

The entry's `channel` is a string, as this script always wrote it (core's `seal_keyring_entry` shape).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))
for _svc in ("physical", "custodian-toolbox"):     # the seating-record check (`--principal-of`) lives there
    if os.path.join(_REPO, "services", _svc) not in sys.path:
        sys.path.append(os.path.join(_REPO, "services", _svc))


class SealRefused(Exception):
    """The recipient cannot be sealed to as asked; nothing was sealed."""


def _load_key(spec: str) -> bytes:
    """A 32-byte content key from a file (raw 32 bytes OR 64 hex chars) or a literal hex string."""
    if os.path.exists(os.path.expanduser(spec)):
        raw = open(os.path.expanduser(spec), "rb").read().strip()
        return raw if len(raw) == 32 else bytes.fromhex(raw.decode("ascii").strip())
    return bytes.fromhex(spec.strip())


def seal_book_key_entry(book_uuid: str, channel: str, enc_key_hex: str, content_key: bytes,
                        *, book_label: str | None = None,
                        hybrid_public_hex: str | None = None) -> dict:
    """The MECHANICAL sealer: seal `content_key` to the joiner's X25519 `enc_key_hex` (v1), or v2 to
    `hybrid_public_hex` (the 1600-byte hybrid key whose X25519 half is `enc_key_hex`), and return the Packet-2
    keyring entry `{bookUUID, channel, book_label, sealed_key_b64, sha256[, scheme]}`. It does NOT choose the
    scheme: `seal_for_recipient` does, under the fail-closed rule. Delegates to mnem-core's
    `keygrants.seal_keyring_entry`, so it is byte-for-byte the shape `unwrap_keyring_entry` opens and seals under
    the same per-book context (`mnem-content-key:<bookUUID>`): a key sealed for book A cannot be unwrapped as B."""
    from content.keygrants import seal_keyring_entry
    hybrid = bytes.fromhex(hybrid_public_hex) if hybrid_public_hex is not None else None
    return seal_keyring_entry(book_uuid, channel, content_key, enc_key_hex, hybrid_public=hybrid,
                              book_label=book_label)


def _sr25519_verify(address: str, msg: bytes, sig_hex: str) -> bool:
    try:
        from substrateinterface import Keypair
        return Keypair(ss58_address=address).verify(msg, bytes.fromhex(str(sig_hex).removeprefix("0x")))
    except Exception:  # noqa: BLE001
        return False


def verified_recipient(record: dict, *, verify=_sr25519_verify) -> dict:
    """`{enc_key, enc_keys}` from a VERIFIED record: a Packet 1 (`/ytypes/join_request/`, `check_join_request`:
    its hybrid entry, if any, rebuilt from the signed values only) or a principal yObj (`verify_principal`: it must
    verify, and its `enc_key` is what it carries). Raises `SealRefused` for anything else."""
    if not isinstance(record, dict):
        raise SealRefused("the recipient record is not a JSON object")
    if record.get("ytype") == "/ytypes/principal/":
        from content.principal import verify_principal
        if not verify_principal(record, verify=verify):
            raise SealRefused("the recipient's principal does not verify; refusing to seal to it")
        return {"enc_key": record.get("enc_key"), "enc_keys": record.get("enc_keys") or [], "principal": True}
    if record.get("ytype") == "/ytypes/join_request/" or "self_signature" in record:
        from content.joinpackets import JoinPacketError, check_join_request
        try:
            entry = check_join_request(record, verify=verify)
        except JoinPacketError as exc:
            raise SealRefused(f"the recipient's join request does not verify: {exc}") from None
        return {"enc_key": record.get("enc_key"), "enc_keys": [entry] if entry else []}
    raise SealRefused("the recipient record is neither a join request (Packet 1) nor a principal yObj")


def filed_principal(stack, address: str, *, seat_registry: dict, verify=None) -> dict:
    """The principal the custodian's SEATING RECORD vouches for (module note): `seat_verdict` run exactly as
    `KeyDeliverer._recipient` runs it (`require_recorded_key=False`), refusing on any hold or `no_key`, and the
    verdict's FIXED-PATH principal, whose verified enc_key must equal the verdict's (the recorded one where the seat
    records one). Raises `SealRefused` naming the reason and no key; a read that fails is a refusal too."""
    from custodian_toolbox.seat_record import HOLD_REASONS, NoSeatRegistry, ch1_coords, seat_verdict
    from content.keydelivery import deliverable_enc_key
    verify = verify or _sr25519_verify
    m = stack.mnembook
    pc = m.principal_channel_of(address)
    if not pc:
        raise SealRefused(f"{address} has no principal channel on this chain")
    if not seat_registry:
        raise SealRefused("no seating record is configured (--seat-channel): the chain's principal pointer alone is "
                          "never trusted")
    try:
        _book, ch1 = ch1_coords(seat_registry, m.genesis_hash())
    except NoSeatRegistry as exc:
        raise SealRefused(f"the seating record is misconfigured: {exc}") from None
    try:                    # ch1 is the custodian's OWN principal book, not any book the custodian configured
        own = m.principal_channel_of(m.channel_configurator_of(int(ch1)))
    except Exception as exc:  # noqa: BLE001 — an unreadable ACL is a refusal, never a pass
        raise SealRefused(f"could not read who configured channel {ch1} ({type(exc).__name__})") from None
    if own is None or int(own) != int(ch1):
        raise SealRefused(f"channel {ch1} is not the custodian's own principal channel (its configurator's principal "
                          f"channel is {own}): it is not a seating record")
    try:
        verdict = seat_verdict(chain=m, stack=stack, address=address, principal_channel=int(pc),
                               deployment=seat_registry, verify=verify, require_recorded_key=False)
    except Exception as exc:  # noqa: BLE001 — a record or book that cannot be read is a refusal, never a pass
        raise SealRefused(f"could not check the seating record for {address} ({type(exc).__name__}); a human "
                          f"should look") from None
    if verdict["hold"] or verdict["no_key"]:
        raise SealRefused(f"{address}: " + HOLD_REASONS.get(verdict["hold"], "no principal that verifies at its "
                                                                           "fixed path in its principal book"))
    principal = verdict["principal"]
    enc_key = deliverable_enc_key(principal, address, verify=verify)
    if principal is None or enc_key is None or enc_key.lower() != verdict["enc_key"]:
        raise SealRefused(f"{address}: the principal at its fixed path does not carry the key the seating record "
                          f"vouches for")
    return principal


def _seat_channel(given, inventory_channel) -> int | None:
    """ch1 for `--principal-of`: `--seat-channel`, else MNEM_INVENTORY_CHANNEL (the custodian's principal channel,
    which the stack is built over); both set and different is a refusal, never a pick."""
    inv = None
    if inventory_channel not in (None, ""):
        try:
            inv = int(inventory_channel)
        except ValueError:
            raise SealRefused("MNEM_INVENTORY_CHANNEL is not a channel number") from None
    if given is None:
        return inv
    if inv is not None and int(given) != inv:
        raise SealRefused(f"--seat-channel {given} is not MNEM_INVENTORY_CHANNEL ({inv}), the custodian's principal "
                          f"channel: the seating record is ch1, and a number typed by hand is never taken over it")
    return int(given)


def _stack_from_env():
    """A READ-ONLY custodian stack from the environment ops/seed-whoami.py uses (no index write-through)."""
    from substrateinterface import SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.keyring import KeyRing
    missing = [v for v in ("MNEM_RPC", "MNEM_KEYRING_PATH", "MNEM_INVENTORY_CHANNEL", "MNEM_INVENTORY_BOOK")
               if not os.environ.get(v)]
    if missing:
        raise SealRefused(f"--principal-of reads the principal book through the custodian's stack; set {missing}")
    rpc, cloud = os.environ["MNEM_RPC"], os.environ.get("MNEM_CLOUD_STORE_REF")
    common = dict(index_db_path=os.environ.get("MNEM_INDEX_DB", "./index.db"),
                  inventory_channel_id=int(os.environ["MNEM_INVENTORY_CHANNEL"]),
                  inventory_book_uuid=os.environ["MNEM_INVENTORY_BOOK"])
    cfg = (default_config("cloud", chain_url=rpc, cloud_store_ref=cloud, **common) if cloud
           else default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./store"), **common))
    return build_stack(cfg, chain_client=SubstrateInterface(url=rpc),
                       keyring=KeyRing.load(os.environ["MNEM_KEYRING_PATH"]))


def _principal_recipient(principal: dict, *, classical: bool) -> dict:
    """A principal's `{enc_key, enc_keys}`, REFUSED when it carries no PQ-seed entry and `classical` is not set:
    a principal's signature does not cover its enc keys, so a stripped entry looks like a classical identity."""
    from content.keydelivery import carries_pq_seed_entry
    if not carries_pq_seed_entry(principal) and not classical:
        raise SealRefused("the principal carries no PQ-seed encryption entry, and a principal's signature does not "
                          "cover its enc keys, so a stripped entry cannot be told from a classical identity; pass "
                          "--classical only if they publish no hybrid key")
    return {"enc_key": principal.get("enc_key"), "enc_keys": principal.get("enc_keys") or []}


def seal_for_recipient(book_uuid: str, channel: str, content_key: bytes, recipient: dict, *,
                       book_label: str | None = None) -> dict:
    """The entry for a VERIFIED recipient (`verified_recipient`), by mnem-core's `keydelivery.join_keyring_entry`:
    v2 to a recipient carrying a PQ-seed entry (or `SealRefused`, never v1), v1 to one without."""
    from content.keydelivery import KeyDeliveryError, join_keyring_entry
    try:
        return join_keyring_entry(book_uuid, channel, content_key, recipient, book_label=book_label)
    except KeyDeliveryError as exc:
        raise SealRefused(str(exc)) from None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Seal ONE book's content key to a joiner (HUMAN-RUN).")
    ap.add_argument("--book-uuid", required=True, help="the granted book's bookUUID")
    ap.add_argument("--channel", required=True, help="the granted book's channel id")
    ap.add_argument("--recipient-json", default=None,
                    help="the recipient's Packet 1 (join_request), or their principal AS FILED in their principal "
                         "book, as a JSON file: verified here; the scheme follows its keys (v2 to a PQ recipient)")
    ap.add_argument("--principal-of", default=None,
                    help="a seated member's ss58: the principal the custodian's seating record vouches for (the "
                         "deliverer's checks), with the custodian's stack from the environment")
    ap.add_argument("--seat-channel", type=int, default=None,
                    help="with --principal-of: the custodian's ch1 channel (its seating record); defaults to "
                         "MNEM_INVENTORY_CHANNEL and must equal it when both are set")
    ap.add_argument("--enc-key", default=None, help="the joiner's X25519 enc_key (hex); with --recipient-json it "
                                                    "must match, alone it needs --classical")
    ap.add_argument("--classical", action="store_true",
                    help="with --enc-key alone: the recipient publishes NO hybrid key, seal v1")
    ap.add_argument("--key-file", required=True,
                    help="THAT book's content key (file: raw 32B / hex, or a literal hex string)")
    ap.add_argument("--book-label", default=None, help="a friendly label for the book (optional)")
    args = ap.parse_args(argv)

    try:
        if args.recipient_json and args.principal_of:
            raise SealRefused("pass --recipient-json or --principal-of, not both")
        if args.recipient_json or args.principal_of:
            if args.principal_of:
                stack = _stack_from_env()
                registry = None
                seat_channel = _seat_channel(args.seat_channel, os.environ.get("MNEM_INVENTORY_CHANNEL"))
                if seat_channel:
                    from content.book_id import book_uuid
                    registry = {"custodian_principal_channel": seat_channel,
                                "custodian_principal_book": book_uuid(stack.mnembook.genesis_hash(), seat_channel)}
                recipient = _principal_recipient(filed_principal(stack, args.principal_of, seat_registry=registry),
                                                 classical=args.classical)
            else:
                with open(os.path.expanduser(args.recipient_json), encoding="utf-8") as f:
                    recipient = verified_recipient(json.load(f))
                if recipient.pop("principal", False):
                    recipient = _principal_recipient(recipient, classical=args.classical)
            if args.enc_key and str(args.enc_key).lower() != str(recipient.get("enc_key") or "").lower():
                raise SealRefused("--enc-key is not the enc_key of the recipient's record")
        elif args.enc_key and args.classical:
            recipient = {"enc_key": str(args.enc_key).lower(), "enc_keys": []}
        else:
            raise SealRefused("pass --recipient-json <their Packet 1 JSON> or --principal-of <their ss58> so the seal "
                              "follows the keys they publish (a post-quantum recipient is never sealed v1); "
                              "--enc-key alone needs --classical, saying they publish no hybrid key")
        enc = str(recipient.get("enc_key") or "")
        print(f"# HUMAN STEP — sealing book {args.book_uuid} (ch {args.channel}) to enc_key "
              f"{enc[:12]}…  (the raw key never leaves this machine)", file=sys.stderr)
        entry = seal_for_recipient(args.book_uuid, args.channel, _load_key(args.key_file), recipient,
                                   book_label=args.book_label)
    except SealRefused as exc:
        print(f"REFUSED: {exc}. Nothing was sealed.", file=sys.stderr)
        return 1
    print(f"# scheme: {entry.get('scheme') or 'x25519/v1'}. Paste this entry into the Packet-2 keyring "
          f"(one per granted book):", file=sys.stderr)
    print(json.dumps(entry, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
