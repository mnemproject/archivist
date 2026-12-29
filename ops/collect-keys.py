#!/usr/bin/env python3
"""Collect a delivered content key — the GUEST side of `content.keydelivery` (self-serve, no custodian step).

When a custodian grants you a book, it seals that book's content key to your X25519 enc_key and files a
`keygrants` leaf — role-LABELLED + project-grouped (B10) at
`/keyring/<role>/<aa>/<bb>/<project_uuid>/<book_uuid>.yobj`, with the legacy flat `/keyring/<book>.yobj`
still a live write target for any writer without the label resolvers wired — in YOUR principal book, filed
PUBLIC (unsealed), because the payload is already per-recipient sealed and you don't hold your
principal-book content key. The `<role>` segment is a cleartext label, NOT authority and NOT a partition.
This tool finds EVERY such leaf and unwraps the content key with your enc_private:

  1. resolve your principal book (from `principal_channel_of(you)` over --rpc, or pass --principal-book);
  2. walk the /keyring subtree over the index's public folder listing and collect EVERY leaf for the book —
     both layouts, every role — because two writers can legitimately have filed different homes and picking
     one would hide the other's grant (see `content.keygrants.select_grants_paths`);
  3. get a read capability for each kuri via the SIGNED `/authorize-request` endpoint — you authenticate
     by KEY POSSESSION (a device token vouched for by a chain-key delegation), not an unsigned self-claim;
  4. fetch the leaves RAW from the media gateway (public bytes → no book key needed);
  5. MERGE their grants (`keygrants.merge_grants`) and `unwrap_content_key` with your enc_private.

Why `/authorize-request` and NOT the path-based `/authorize`: the index's `/authorize` TRUSTS its
`principal` field (an unsigned claim) and is only safe behind the host's OWN boundary — see the docstring
of `AuthorizingResolver.authorize_read` in services/index/index/authz.py. A remote guest must instead prove
key possession, exactly like the streamer's `ops/request-capability.py` flow: a fresh ephemeral device key
signs the request, and the chain key (used ONCE, cold) signs a delegation vouching for that device. The
index verifies both signatures + the on-chain read ACL — no unsigned principal is honored over the wire.
This is a hygiene fix, not a content-key fix: the grants leaf is world-readable by design (the inner
X25519 seal + book-context AAD hold), so switching endpoints just stops the capability-mint gate from
honouring an unsigned `principal:<any address>` self-claim to enumerate already-public grant metadata.

No content key in, one content key out — the bootstrap that lets a guest read/write a granted book (run the
app locally, or configure the runtime). Requires your chain key (`sr25519_mnemonic`) to sign the request.

  ops/collect-keys.py --index https://index.mnem.com --book <granted-book-uuid> \
      --keyfile ~/.mnem-archivist/loops/join-keys.json [--rpc wss://rpc.mnemchain.net] \
      [--principal-book <uuid>] [--media https://media.mnem.com] \
      [--out ~/.mnem-archivist/loops/loops-keyring.json]

`--out` refuses a GENERIC filename (`keyring.json`, …) — the write-time gate
(content.artifact_naming.require_locatable_name): name the collected ring for its deployment,
e.g. `loops-keyring.json`, so the file stays locatable after it's copied around.

THE OPERATOR VAULT (vault V2) is the default destination and the default source of everything else: bind an
identity (`--deployment`/`--identity`) and the collected key is merged into ITS
`keys/content-keyring.json`, with the index/media, the principal book and the chain+enc keys all coming
from the same identity. The vault keyring is written through `operator_vault.write_keyring`, not the
`--out` path — the naming gate exists because a FLAT file's name is all the context it has, and here the
path already carries deployment + identity + address. A deployment holding two identities REFUSES: the key
would otherwise land in whichever ring the tool guessed, and half a keyring in each is a book that opens
from neither.

  ops/collect-keys.py --deployment <name> [--identity <who>] --book <granted-book-uuid>

THE RAW KEY IS NEVER PRINTED BY DEFAULT. A saved key is confirmed on stderr by book uuid, a short
fingerprint (the first 12 hex of sha256(key) — enough to tell two keys apart, useless for decrypting) and
the path it landed at. It used to ALSO `print(key_hex)` to stdout even when it was saved, and on
2026-10-14 that put two books' decryption keys into an agent transcript: anything that captures stdout —
a terminal log, CI, an agent — then holds the book. `--print-key` is the explicit opt-in for the rare
pipe; with no destination AND no `--print-key` the tool refuses rather than unwrap a key it would only
print or drop.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))
sys.path.insert(0, _OPS)

import _vault_cli as vcli   # noqa: E402 — the ONE door into the operator vault
from content import operator_vault as ov  # noqa: E402

# The signed request's freshness/delegation lifetime. The index re-checks freshness (max_age 300s) on its
# own clock; the delegation only has to outlive the round-trip. 3600s matches ops/request-capability.py.
_DELEGATION_TTL_S = 3600


def key_fingerprint(key: bytes) -> str:
    """The non-secret handle a confirmation line names a key by: the first 12 hex of sha256(key). Lets an
    operator check that two copies are the same key (or that a rotation took) without the key itself ever
    reaching a terminal, a log or a transcript."""
    return hashlib.sha256(key).hexdigest()[:12]


def _post(url: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:  # noqa: S310 — operator-provided index URL
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {"detail": e.read().decode(errors="replace")}


def _misdirect_hint(out: dict) -> None:
    """The index's 421 (misdirected — this index does not serve the book's channel) carries the endpoint
    that DOES, in its body. This is a keyless box: print the operator the one-line fix (retry against the
    advertised index) and let the caller exit non-zero. The 421 body arrives as raw text in `detail`."""
    body = out
    if isinstance(out.get("detail"), str):
        try:
            body = json.loads(out["detail"])
        except (ValueError, TypeError):
            body = out
    endpoint = body.get("index_endpoint") if isinstance(body, dict) else None
    print(f"this index does not serve this book — its channel is published to {endpoint}; "
          f"retry with --index {endpoint}", file=sys.stderr)


def _get_json(url: str, headers: "dict | None" = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req) as r:  # noqa: S310 — operator-provided index URL
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {"detail": e.read().decode(errors="replace")}


def _get(url: str, headers: dict) -> bytes:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req) as r:      # 302→signed URL is followed transparently by urllib
        return r.read()


def _default_media(index_url: str) -> str:
    # index.<domain> → media.<domain> by convention; override with --media
    return index_url.replace("//index.", "//media.", 1) if "//index." in index_url else index_url


def _list_folder(index_url: str, book_uuid: str, folder: str, sign=None) -> list:
    """Every direct child of `folder` in `book_uuid` (`GET /books/{book}/list`), following `next_cursor` so a
    paginated folder returns in full. `sign()` gives the headers of one signed listing: an index may ask for
    them. Returns [] on error, and says when the index refused, which is not the same as nothing delivered."""
    out_all: list = []
    cursor = None
    while True:
        q = {"folder": folder}
        if cursor:
            q["cursor"] = cursor
        status, out = _get_json(f"{index_url.rstrip('/')}/books/{book_uuid}/list?{urllib.parse.urlencode(q)}",
                                sign() if sign is not None else None)
        if status != 200:
            if status in (401, 403):
                print(f"the index refused the listing of {folder} ({status}): is this seat a reader of "
                      f"{book_uuid}?", file=sys.stderr)
            return out_all
        out_all.extend(out.get("entries", []))
        cursor = out.get("next_cursor")
        if not cursor:
            return out_all


def _find_grants_leaves(index_url: str, book_uuid: str, granted_book: str, sign=None) -> "list[tuple[str, str]]":
    """EVERY grants leaf for `granted_book` in the principal book `book_uuid`, as `[(path, kuri), …]` in
    `content.keygrants.select_grants_paths` MERGE ORDER. The leaf is role-labelled + project-grouped (B10):
    `/keyring/<role>/<aa>/<bb>/<project_uuid>/<granted_book>.yobj` — the guest does NOT know the role or
    project, so we WALK the `/keyring/` subtree (folder-by-folder, the only listing the index offers) and
    collect every `.yobj` leaf, INCLUDING any legacy flat `/keyring/<granted_book>.yobj`.

    We return them ALL rather than picking one. Both layouts are live write targets (a writer with the label
    resolvers wired files grouped; mnem-cloud's console hand files flat), and `role` is recomputed per
    delivery, so several leaves for one book coexist by design — each a full snapshot. Picking one (by
    layout OR by sort order) would hide whatever the other holds, which for a rotated enc_key is exactly a
    grant that exists on the book and cannot be unwrapped. Returns [] if the book has no leaf yet."""
    from content.keygrants import select_grants_paths

    kuri_by_path: dict = {}
    frontier = ["/keyring"]
    while frontier:
        folder = frontier.pop()
        for entry in _list_folder(index_url, book_uuid, folder, sign):
            path = entry.get("path")
            if not path:
                continue
            if entry.get("is_folder"):
                frontier.append(path)
            elif path.endswith(".yobj"):
                kuri_by_path[path] = entry.get("kuri")
    return [(p, kuri_by_path[p]) for p in select_grants_paths(list(kuri_by_path), granted_book)
            if kuri_by_path.get(p)]


def authorize_request_body(requester: str, chain_sign, book_uuid: str, kuri: str, *, now: int,
                           nonce: str, ttl_seconds: int = _DELEGATION_TTL_S, device=None) -> dict:
    """The `/authorize-request` body: a fresh ephemeral device key, a chain-key delegation vouching for it
    (signed ONCE by `chain_sign`, the cold chain key), and a device-signed request token over (book, kuri).
    NO unsigned `principal` field — the requester is PROVEN by two signatures, not claimed. Scheme-agnostic
    (`chain_sign(message_bytes) -> hex`), so it is unit-tested with an ed25519 stand-in chain key exactly as
    `content.reqauth` is, without substrate or a network."""
    from content import reqauth

    device = device or reqauth.new_device_key()
    delegation = reqauth.make_delegation(requester, reqauth.device_pub_hex(device), now + ttl_seconds,
                                         chain_sign=chain_sign)
    tok = reqauth.sign_request(device, book_uuid, kuri, now, nonce)
    return {"token": {"book": tok.book, "kuri": tok.kuri, "ts": tok.ts, "nonce": tok.nonce,
                      "signature": tok.signature},
            "delegation": {"address": delegation.address, "device_pub": delegation.device_pub,
                           "expiry": delegation.expiry, "signature": delegation.signature}}


def build_signed_authorize_request(mnemonic: str, book_uuid: str, kuri: str, *, now: int,
                                   nonce: str, ttl_seconds: int = _DELEGATION_TTL_S,
                                   device=None) -> "tuple[dict, str]":
    """`authorize_request_body` over the real chain key: derive the requester ss58 address from the
    `sr25519_mnemonic` and sign the delegation with it (the cold key's one use). Returns (body, requester).
    Mirrors ops/request-capability.py's `cmd_file` signing shape, so the same R3 verifier on the index
    authenticates both. The substrate dependency lives ONLY here; the core stays testable."""
    from substrateinterface import Keypair

    chain_kp = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)
    requester = chain_kp.ss58_address
    body = authorize_request_body(requester, lambda m: chain_kp.sign(m).hex(), book_uuid, kuri,
                                  now=now, nonce=nonce, ttl_seconds=ttl_seconds, device=device)
    return body, requester


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Collect + unwrap a delivered book content key (guest side).")
    ap.add_argument("--index", default=None,
                    help="the index origin, e.g. https://index.mnem.com (default: the bound identity's)")
    ap.add_argument("--book", required=True, help="the GRANTED book's uuid (whose key you're collecting)")
    ap.add_argument("--keyfile", default=None,
                    help="join-keys.json (enc_private_hex, enc_public_hex, sr25519_mnemonic). Default: the "
                         "bound identity's keys/join-keys.json in the operator vault.")
    ap.add_argument("--rpc", default=None, help="chain RPC to resolve your principal book (or pass --principal-book)")
    ap.add_argument("--principal-book", default=None, help="your principal book uuid (skips the chain lookup)")
    ap.add_argument("--media", default=None, help="the media gateway (default: index host with media.)")
    ap.add_argument("--out", default=None, help="append the key to this local keyring JSON ({book: hex}). "
                                                "Default when bound: the identity's content-keyring.json.")
    ap.add_argument("--print-key", action="store_true",
                    help="ALSO print the RAW content key (hex) to stdout. THIS PRINTS A SECRET — the book's "
                         "decryption key — into whatever captures stdout (terminal scrollback, CI logs, an "
                         "agent transcript). Only for piping straight into another tool; prefer the vault "
                         "or --out.")
    vcli.add_vault_args(ap)
    args = ap.parse_args(argv)

    # VALIDATE THE UUID BEFORE ANYTHING IS WRITTEN. `write_keyring` lands the entry under the raw `--book`
    # string and only `write_book` gates it, so a traversing or malformed uuid used to leave a junk entry
    # in the ring and THEN traceback — a keyring the operator now has to hand-repair.
    try:
        ov.check_name(args.book, what="book uuid")
    except ov.UnsafeName as e:
        print(str(e), file=sys.stderr)
        return 2

    ctx = None
    if args.deployment or args.identity or not (args.index and args.keyfile):
        # a --keyfile names its own seat: its index/principal book must be that seat's, not the active one's
        ctx = vcli.bind(args, required=bool(args.deployment or args.identity),
                        seat=vcli.seat_of_keyfile(args.keyfile), seat_source=f"--keyfile {args.keyfile}",
                        follow_active=not args.keyfile)
    if ctx is not None:
        print(vcli.describe(ctx), file=sys.stderr)
        eps = vcli.endpoints(ctx)
        args.index = vcli.fill(args.index, eps.get("index"))
        args.media = vcli.fill(args.media, eps.get("media"))
        args.principal_book = vcli.fill(args.principal_book, vcli.principal_book(ctx))
    # NOWHERE TO PUT IT → REFUSE, before any network round-trip. Unwrapping a key only to print it (the old
    # silent default) is how a raw key ends up in a transcript; unwrapping it only to drop it is a run that
    # did nothing. The operator picks: a destination (the vault, or --out), or --print-key for a pipe.
    if ctx is None and not args.out and not args.print_key:
        print("nowhere to save the collected key — bind an identity (--deployment/--identity) to merge it into "
              "the operator vault, or pass --out <deployment>-keyring.json. (--print-key writes the RAW key to "
              "stdout instead — a secret; only for piping.)", file=sys.stderr)
        return 2
    if not args.index:
        print("need an index origin — pass --index, or bind an identity whose deployment.json records it "
              "(--deployment/--identity).", file=sys.stderr)
        return 2

    if args.keyfile:
        with open(os.path.expanduser(args.keyfile)) as fh:
            kf = json.load(fh)
    else:
        kf = (ctx.join_keys() if ctx is not None else None) or {}
    if not kf.get("enc_private_hex") or not kf.get("enc_public_hex"):
        print("no X25519 keypair to unwrap the grant with — pass --keyfile, or bind an identity holding "
              "keys/join-keys.json.", file=sys.stderr)
        return 2
    _ops = os.path.dirname(os.path.abspath(__file__))
    if _ops not in sys.path:
        sys.path.insert(0, _ops)
    from _pq_publish import ReaderRefused, reader_private
    try:    # a born-native identity: the PQ-seed bundle (fail closed); else the account-seed hybrid key, as before
        bound = os.path.join(ctx.keys_dir, "join-keys.json") if ctx is not None else None
        enc_priv = reader_private(kf, keyfile=args.keyfile or bound, also_keyfiles=[bound] if args.keyfile and bound else None)
    except ReaderRefused as e:
        print(str(e), file=sys.stderr)
        return 2
    enc_pub = bytes.fromhex(kf["enc_public_hex"])

    # The guest authenticates by KEY POSSESSION — we need the chain key (mnemonic) to sign the request, not
    # just its address (an unsigned address is exactly the self-claim the signed endpoint rejects).
    mnemonic = kf.get("sr25519_mnemonic")
    if not mnemonic:
        print("keyfile has no sr25519_mnemonic — the guest self-serve path signs its request with your "
              "chain key (the unsigned `/authorize` path is host-boundary-only). Provide the mnemonic.",
              file=sys.stderr)
        return 2
    from content import reqauth
    from substrateinterface import Keypair
    my_kp = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)
    my_addr = my_kp.ss58_address

    # 1 · resolve MY principal book (where the grants leaf was filed)
    principal_book = args.principal_book
    if not principal_book:
        if not args.rpc:
            print("need --principal-book or --rpc to resolve your principal book", file=sys.stderr)
            return 2
        from substrateinterface import SubstrateInterface
        from content.book_id import book_uuid as _book_uuid
        from mnembook.client import MnembookClient
        si = SubstrateInterface(url=args.rpc)
        mb = MnembookClient(si)
        pc = mb.principal_channel_of(my_addr)
        if not pc:
            print(f"{my_addr} has no principal channel (set_principal_channel not done?)", file=sys.stderr)
            return 1
        principal_book = _book_uuid(mb.genesis_hash(), pc)

    # 2 · resolve EVERY grants leaf's path + kuri (signed listings — the read endpoint is kuri-based). The
    #     leaf is role-labelled + project-grouped (B10) and both layouts are live write targets, so we walk
    #     the /keyring subtree and take them all, in merge order — never one.
    delegate = reqauth.signer_delegate(my_kp)
    leaves = _find_grants_leaves(args.index, principal_book, args.book, lambda: reqauth.list_request_headers(
        my_addr, delegate, principal_book, route="list", now=int(time.time()), nonce=os.urandom(8).hex()))
    if not leaves:
        print(f"no grants leaf for {args.book} under /keyring in {principal_book} — has the custodian "
              f"delivered your key yet?", file=sys.stderr)
        return 1

    media = args.media or _default_media(args.index)
    fetched = []
    for path, kuri in leaves:
        # 3 · a read capability for THIS kuri via the SIGNED endpoint (device token + chain-key delegation)
        body, _requester = build_signed_authorize_request(mnemonic, principal_book, kuri,
                                                         now=int(time.time()), nonce=os.urandom(8).hex())
        status, grant = _post(f"{args.index.rstrip('/')}/authorize-request", body)
        if status == 421:
            _misdirect_hint(grant)
            return 1
        if status != 200:
            print(f"authorize-request failed for {path} ({status}): {grant.get('detail')}", file=sys.stderr)
            return 1

        # 4 · fetch the PUBLIC leaf RAW from the media gateway (no book key — bytes are plaintext)
        headers = {"x-mnem-capability": grant["capability"]}
        if grant.get("redirect_url"):
            headers["x-mnem-redirect"] = grant["redirect_url"]
        fetched.append(json.loads(_get(f"{media.rstrip('/')}/{principal_book}/objects{path}", headers)))

    # 5 · MERGE the leaves (a grant filed by any writer, under either layout, counts) and unwrap the content
    #     key with my enc_private (the inner per-recipient seal — the whole security boundary, untouched:
    #     merging cleartext maps can only add entries, and an entry not sealed to me simply fails to unwrap).
    from content.keygrants import merge_grants, unwrap_content_key
    grants = merge_grants(fetched, args.book)
    if grants is None:
        print(f"the keyring leaves under /keyring in {principal_book} carry no grants for {args.book}",
              file=sys.stderr)
        return 1
    key = unwrap_content_key(grants, enc_priv, enc_pub)
    key_hex = key.hex()
    # NEVER echoed by default: the confirmation below names the key by fingerprint only (2026-10-14).
    confirm = f"collected key for book {args.book} (sha256:{key_fingerprint(key)}…)"

    if not args.out and ctx is not None:
        # VAULT-NATIVE: merge into the bound identity's own ring. `write_keyring` accepts the flat
        # `{uuid: hex}` shape this tool has always appended and normalises it to the canonical
        # `{default, keys, single}`, so `KeyRing.load` reads it unchanged. No `require_locatable_name`
        # gate: that gate exists because a flat file's NAME is all the locating information it has, and
        # this path carries deployment + identity + address — strictly more.
        existing = (ov.read_keyring(ctx.root, ctx.deployment, ctx.identity) or {}).get("keys") or {}
        existing[args.book] = key_hex
        out = ov.write_keyring(ctx.root, ctx.deployment, ctx.identity, existing)
        # a coords stub so the book is VISIBLE in the tree walk — merged over whatever is already recorded
        # (a refresh may have landed its channel_id; this call knows only that the key arrived).
        stub = dict(ctx.book(args.book) or {})
        stub.setdefault("purpose", "granted")
        stub["source"] = "collect-keys"
        ov.write_book(ctx.root, ctx.deployment, ctx.identity, args.book, stub)
        print(f"{confirm} saved to {out} (vault: {ctx.deployment}/{ctx.identity})", file=sys.stderr)
    elif args.out:
        from content.artifact_naming import require_locatable_name
        out = require_locatable_name(os.path.expanduser(args.out), kind="keyring")   # no generic names
        store = {}
        if os.path.exists(out):
            store = json.load(open(out))
        store[args.book] = key_hex
        # ATOMIC — this is a read-modify-write of EVERY key collected so far, so a truncate-in-place that
        # died mid-dump would lose them all, not just this one (see content.keyring.atomic_write_text).
        from content.keyring import atomic_write_text
        # make_parents=False: an explicit --out under a directory that does not exist must ERROR (as the
        # old open(out, "w") did), not silently mkdir the tree — the destination is chosen by hand here.
        atomic_write_text(out, json.dumps(store, indent=1), make_parents=False)   # temp + fsync + rename, 0600
        import stat as _stat
        print(f"{confirm} saved to {out} ({oct(_stat.S_IMODE(os.stat(out).st_mode))})", file=sys.stderr)
    else:
        # no destination: only reachable with --print-key (the refusal above guards the rest)
        print(f"{confirm} NOT saved — printed to stdout (--print-key)", file=sys.stderr)
    if args.print_key:
        # the explicit opt-in (--print-key): the raw key to stdout, nothing else, so a pipe reads one line.
        print(key_hex)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
