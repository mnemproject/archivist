#!/usr/bin/env python3
"""Accept a joiner (the HOST side) — assemble the two-level grant checklist + Packet 2 to send back.

Accepting is GATED on already having the joiner's package: you cannot start until you've received their
Packet 1 (their sr25519 address + X25519 enc_key, from `ops/join-request.py`). Run with no packet and this
tells you to receive it first and stops.

TWO-LEVEL (design: `docs/two-level-authority-and-per-book-keys.md`). The shaping rule: EVERY book under a
custodian is CREATED + CONFIGURED by the custodian — everyone else is only an actant (write) or listener
(read). A joiner cannot create ANY channel (`channel_added` needs scribe+custodian; a joiner is scribe-only):
  Level 1 — SUDO whitelists the joiner into the scribe set (the participation gate; + the custodian set ONLY
            if you are promoting them, `--promote-custodian`). Sudo is off-cloud; these are Root calls.
  Level 2 — the CUSTODIAN creates the joiner's principal book ITSELF (custodian signs `create_book`; it is the
            book's custodian + configurator), seats the joiner actant+listener on it, applies the tier ACL on
            the shared books, and seats the joiner in the custodian's REQUEST book (their mailbox up:
            grant_balance / create_book requests). NOT `provision_principal` — that signs with the joiner's
            own key (`addr_signer`), which a REMOTE joiner never sends (Packet 1 = address + enc_key only).
  Joiner  — TWO self-keyed acts stay theirs (Packet 2 names them as first acts): `set_principal_channel(cid)`
            (the PrincipalChannelOf pointer only their key can set) + seeding their own principal yObj (the
            book arrives empty; they are actant).
Every grant is a SIGNED extrinsic — an operator decision — so this script only PREPARES: it prints the exact
calls to sign (the skill submits them with your approval, directive 3a) and emits the Packet-2 skeleton.

THE CONTENT KEYS ARE NOT SEALED HERE. Per-book keys are sealed by the HUMAN-RUN `ops/seal-content-key.py`
(one per granted book) — the agent never seals a real key to an inbound pubkey. This script emits the Packet-2
keyring with the exact seal commands to run; paste each entry back in. (Or pass `--keyring-file` with entries
you already sealed, and they're embedded.)

  DEP=~/.mnem-archivist/<name>  ops/join-accept.py \
      --packet joiner-packet.md  --rpc <hosted-wss-rpc>  --genesis 0x…  --media <https media URL> \
      --books <chan,chan>  [--inventory-channel <joiner inv chan>]  [--keyring-file entries.json] \
      [--promote-custodian]  [--triage-agent 5…]
  # run with a venv that has the content deps, e.g. services/bootstrap/.venv/bin/python
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
from urllib.parse import urlparse

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))

_ADDR_RE = re.compile(r"sr25519 address[^`]*`([^`]+)`", re.I)
_ENC_RE = re.compile(r"(?:X25519 )?enc_key[^`]*`([0-9a-fA-F]+)`", re.I)


def _sr25519_verify(address: str, msg: bytes, sig: str) -> bool:
    """Verify an sr25519 signature by `address` (ss58) over `msg` — the trusted-side check for a joiner's
    Packet 1 `principal_signature`. Live-only (needs substrate-interface); returns False on any error."""
    from substrateinterface import Keypair  # live-only
    try:
        return Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig.removeprefix("0x")))
    except Exception:
        return False


def parse_join_packet(text: str) -> dict:
    """Pull the joiner's sr25519 address + X25519 enc_key (hex) out of their Packet 1 markdown. Returns
    `{}` if either is absent (→ the caller gates: receive a real package first)."""
    a = _ADDR_RE.search(text or "")
    e = _ENC_RE.search(text or "")
    if not (a and e):
        return {}
    return {"address": a.group(1).strip(), "enc_key": e.group(1).strip()}


def validate_media_url(url: str) -> None:
    """A joiner runs NO node — it fetches content over the media gateway — so the media URL MUST be a real,
    public, TLS endpoint. Reject the placeholder / non-TLS / unreachable-host cases BEFORE they ship in a
    package that would strand the joiner. Pure string validation, no network I/O. Raises ValueError naming the
    problem. An IP literal that is loopback / private / link-local / unspecified is rejected (a remote joiner
    can't reach any of those) — via `ipaddress`, so IPv6 + IPv4-mapped forms are normalized, not string-matched."""
    if not url or not url.strip():
        raise ValueError("media URL is empty — a joiner fetches content over the media gateway; give its public URL")
    u = url.strip()
    if "<" in u or ">" in u or "pending" in u.lower() or "todo" in u.lower() or "example.com" in u.lower():
        raise ValueError(f"media URL {u!r} looks like a placeholder — fill in the real public gateway URL")
    parsed = urlparse(u)
    if parsed.scheme != "https":
        raise ValueError(f"media URL {u!r} must be https:// (TLS) — a joiner fetches sealed content over it")
    host = (parsed.hostname or "").lower()   # urlparse strips [] for IPv6 literals + any user:pass@
    if not host:
        raise ValueError(f"media URL {u!r} has no host")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError(f"media URL {u!r} is localhost — a remote joiner can't reach it; use the public host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None                            # a DNS hostname — fine (can't validate reachability offline)
    if ip is not None:
        check = ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip
        if check.is_loopback or check.is_private or check.is_link_local or check.is_unspecified:
            raise ValueError(f"media URL {u!r} is a non-public IP ({host}) — a remote joiner can't reach it; "
                             f"use the public host")


_REQUIRED_ENTRY_KEYS = ("bookUUID", "channel", "sha256", "sealed_key_b64")


def _keyring_section(books: list[str], keyring: list[dict], *, enc_key: str | None = None,
                     request_book: str | None = None, inventory_channel: str | None = None) -> list[str]:
    """The Packet-2 keyring — a per-book sealed content key. If `keyring` entries were provided (already sealed
    by ops/seal-content-key.py), embed them (validated — a malformed entry fails loudly, not with a bare
    KeyError); otherwise emit a PLACEHOLDER per granted book plus the exact human-run seal command to fill it
    (the agent does not seal). Each key is bound to its book, so the joiner unseals with context
    `mnem-content-key:<bookUUID>` (the canonical read path does this automatically).

    `request_book` (the custodian's OWN request-book channel, when the joiner was seated in it) is treated as
    one more book whose key must be sealed: a request is SEALED content (file_request seals with the request
    book's key), so write-ACL alone is useless — the joiner ALSO needs this key to seal + validate a request.
    Emit its seal command in the unsealed branch (the operator supplies its sealed entry like any other)."""
    lines = ["## Content keyring (per-book — unseal each with your enc-private from join-keys.json, using "
             "context `mnem-content-key:<bookUUID>`; the canonical read path does this for you)"]
    if keyring:
        for e in keyring:
            missing = [k for k in _REQUIRED_ENTRY_KEYS if k not in e]
            if missing:
                raise ValueError(f"malformed keyring entry (missing {missing}; each needs "
                                 f"{list(_REQUIRED_ENTRY_KEYS)}) — re-run ops/seal-content-key.py for it")
            lines += [
                f"- book `{e.get('book_label', e['bookUUID'])}` (bookUUID `{e['bookUUID']}`, channel `{e['channel']}`)",
                f"  - sha256 (verify before use): `{e['sha256']}`",
                "  - sealed key (base64):", "    ```", f"    {e['sealed_key_b64']}", "    ```",
            ]
        return lines
    ek = enc_key or "<joiner enc_key>"
    lines += [
        "> NOT YET SEALED. For EACH granted book, the operator runs (a human step — the agent never seals):",
        "> ```",
    ]
    if inventory_channel:
        lines.append(f"> ops/seal-content-key.py --book-uuid <bookUUID> --channel {inventory_channel} "
                     f"--enc-key {ek} --recipient-json <the joiner's Packet 1 JSON> "
                     f"--key-file <the joiner's principal-book key>   # their OWN principal book")
    for b in (books or ["<channel>"]):
        lines.append(f"> ops/seal-content-key.py --book-uuid <bookUUID> --channel {b} "
                     f"--enc-key {ek} --recipient-json <the joiner's Packet 1 JSON> "
                     f"--key-file <that book's key>")
    if request_book:
        lines.append(f"> ops/seal-content-key.py --book-uuid <bookUUID> --channel {request_book} "
                     f"--enc-key {ek} --recipient-json <the joiner's Packet 1 JSON> "
                     f"--key-file <YOUR request book's key>   # REQUIRED to file requests up")
    lines += ["> ```", "> then paste each JSON entry's sealed key + sha256 here, one block per book."]
    return lines


def render_accept_packet(*, name: str, rpc: str, genesis: str, media: str, joiner_addr: str,
                         books: list[str], keyring: list[dict] | None = None,
                         inventory_channel: str | None = None, triage_agent: str | None = None,
                         enc_key: str | None = None, tier: str = "reader",
                         request_book: str | None = None, principal_prefiled: bool = False,
                         index: str | None = None) -> str:
    """Packet 2 — the one self-contained markdown doc the host sends back: public chain RPC + public media URL
    + the joiner's OWN inventory channel + the grants applied (at `tier` reader/writer) + a per-book content
    KEYRING (no single 'deployment content key' line — per-book keys)."""
    book_list = ", ".join(books) if books else "<the channels you granted>"
    grant = "listener (read)" if tier == "reader" else "actant (write) + listener (read)"
    lines = [
        f"# Join package — `{name}`",
        "",
        "You're in. This is everything you need; register it (your archivist's Workflow 1b step 2).",
        "",
        "## Hosted infrastructure — already running FOR you (spin up NOTHING yourself)",
        f"- **chain node** — hosted RPC: `{rpc}` (you run no node, sync nothing, need no chainspec);",
        f"  genesis (verify `chain_getBlockHash(0)` == this): `{genesis}`",
        f"- **media gateway** — `{media}`: serves every granted book's sealed bytes + stable permalinks/QRs "
        f"(you run no media server)",
        (f"- **index** — `{index}`: the deployment's lookup brain (path→kuri resolution + read "
         f"authorization) — runs host-side (you run no index), but you self-serve your content keys FROM it: "
         f"`ops/collect-keys.py --index {index} --book <bookUUID> ...`"
         if index else
         "- **index** — the deployment's lookup brain (path→kuri resolution + read authorization) runs "
         "host-side (you run no index), kept INTERNAL-only on this deployment — the custodian collects/delivers "
         "your keys for you rather than you self-serving; ask them if a key seems delivered but you can't read the book"),
        "- **Infra is a CUSTODIAN responsibility** — only custodians run infrastructure (node, media, index); "
        "as a member you are NOT EXPECTED to run any. Your whole client footprint = your keys + these "
        "endpoints; day-to-day file/retrieve is the `mnem-archivist-file` skill pointed at them. Missing "
        "anything (a grant, an endpoint, MAI)? File a request via the request book — never stand up your own "
        "infra for this archive.",
        "",
        "## Your grants (already applied on-chain to your address)",
        f"- address: `{joiner_addr}`",
        f"- {grant} on: {book_list}  (tier: **{tier}**)",
        f"- your OWN principal book (CREATED + CONFIGURED by the host custodian — every book under a custodian "
        f"is theirs to create; you are actant + listener on it): channel "
        f"`{inventory_channel or '<the custodian will fill this after creating your principal book>'}`",
        "",
        "## Your first act" + ("" if principal_prefiled else "s")
        + " (sign with YOUR join key — the pallet self-keys these; the host CANNOT do them)",
        "> ONE COMMAND does all of step-2: `DEP=~/.mnem-archivist/<name> ops/register-join.py` — "
        "set_principal_channel (below) + unwraps the INLINE keyring keys in this packet + reads/verifies your "
        "whoami + records the deployment. (The bootstrap key rides INLINE here, NOT an on-chain grants leaf — "
        "`ops/collect-keys.py` is for SUBSEQUENT grants only.)",
        f"1. `set_principal_channel({inventory_channel or '<your principal-book channel>'})` — points "
        f"`PrincipalChannelOf[you]` at your principal book. Only YOUR key can set this pointer; until you "
        f"sign it, `find_principal` cannot resolve you. (You are pre-funded, so you can.)",
    ]
    if principal_prefiled:
        lines += [
            "",
            "> ✅ Your principal is ALREADY FILED. Because your Packet 1 carried a `principal_signature`, the "
            "custodian built + filed your principal yObj into your principal book at seat time — so the moment "
            "you `set_principal_channel` above, `find_principal` resolves you and book keys auto-deliver. "
            "Nothing to hand back.",
        ]
    else:
        lines += [
            "2. Seed your principal yObj (your profile) into that book — it arrives EMPTY; you are its actant, "
            "so you author your own identity record, then hand it back for the custodian to file "
            "(`ops/seed-principal.py`). (This manual step only applies to OFFLINE seating without your "
            "deposited packet — the normal join.mnem.com path files your principal for you from Packet 1's "
            "`principal_signature`.)",
        ]
    lines += [
        "",
        "Need anything later (more balance, a new book)? File a request in the host's request book — new books "
        "are custodian-created, so you ASK; your actant seat there (+ its sealed key below) is your mailbox up.",
        "",
    ]
    lines += _keyring_section(books, keyring or [], enc_key=enc_key, request_book=request_book,
                              inventory_channel=inventory_channel)
    if triage_agent:
        lines += [
            "",
            "## chat_triage_agent (the shared-infra analysis agent — grant it read on your own books, if you consent)",
            f"- address: `{triage_agent}`",
        ]
    lines += ["", "_That's the whole handshake. Welcome aboard._", ""]
    return "\n".join(lines)


def _print_checklist(joiner: str, books: list[str], *, promote_custodian: bool, media: str,
                     tier: str = "reader", request_book: str | None = None,
                     principal_prefiled: bool = False, inventory_channel: str | None = None,
                     principal_file: str | None = None) -> None:
    """The two-level, operator-signed grant checklist (to stderr). Nothing is signed here — the skill submits
    these with the operator's approval (directive 3a). `tier` picks the per-book ACL: reader → listener only;
    writer → actant + listener (default reader = least privilege — a joiner is a reader unless you opt into
    write). `request_book` (the custodian's own request-book channel, if the joiner is seated in it) adds the
    request-book-key seal line — write-ACL there is useless without the key to seal/validate a request."""
    print("# accept OK — Packet 2 below. APPLY THE GRANTS FIRST (operator-signed), in two levels:", file=sys.stderr)
    print("#  LEVEL 1 — SUDO (off-cloud; Root calls):", file=sys.stderr)
    print(f"#    force_add_node_to_scribe_set({joiner})            # the participation gate", file=sys.stderr)
    if promote_custodian:
        print(f"#    force_add_node_to_custodian_set({joiner})         # ONLY because you're promoting them",
              file=sys.stderr)
    print(f"#    balances.transfer_keep_alive({joiner}, <small>)     # pre-fund (a transfer, NOT a mint)",
          file=sys.stderr)
    print(f"#  LEVEL 2 — CUSTODIAN (creates + configures EVERY book under it; a joiner is ONLY actant/listener):", file=sys.stderr)
    print(f"#    create_book(<custodian addr>, signer=<custodian>) ; mint_book_key(...)   # the JOINER'S principal", file=sys.stderr)
    print(f"#      book — CUSTODIAN-created (a joiner CANNOT create channels: channel_added needs scribe+custodian;", file=sys.stderr)
    print(f"#      a joiner is scribe-only). NOT provision_principal — that needs the joiner's own key.", file=sys.stderr)
    print(f"#    add_actant(<joiner principal chan>, {joiner}) ; add_listener(<joiner principal chan>, {joiner})", file=sys.stderr)
    print(f"#    add_actant(<joiner principal chan>, <custodian>)   # REQUIRED — create_book makes the custodian", file=sys.stderr)
    print(f"#      configurator, NOT an actant; without this actant seat file-principal / file-whoami / key", file=sys.stderr)
    print(f"#      delivery into the book the custodian just created fail NodeDoesNotExistInChannelActantSet.", file=sys.stderr)
    print(f"#    (the joiner's ONLY self-keyed act is theirs: set_principal_channel(<their principal chan>) — "
          f"Packet 2 names it as their first act; the operator NEVER signs it)", file=sys.stderr)
    if principal_prefiled:
        pf = principal_file or "<principal built from Packet 1>"
        print(f"#    FILE the joiner's principal (built from Packet 1's principal_signature) — you hold the "
              f"book key, so you file it now; the joiner hands back NOTHING (two-step onboarding):", file=sys.stderr)
        print(f"#      ops/file-principal.py --principal-file {pf} --channel {inventory_channel or '<inv chan>'} "
              f"--expect-address {joiner}   # arms auto key-delivery", file=sys.stderr)
        print(f"#    FILE the operator's whoami (SAME seat-time step — the durable self-serve identity + the "
              f"custodian correspondence (request_book, index_url) pair; operator-whoami.md):", file=sys.stderr)
        print(f"#      ops/file-whoami.py --book-uuid <their principal book> --channel {inventory_channel or '<inv chan>'} "
              f"--operator {joiner} --enc-key <their enc_key> \\", file=sys.stderr)
        print(f"#        --custodian <custodian ss58> --custodian-request-book <YOUR request book uuid> "
              f"--custodian-request-channel <n> --index https://index.<domain> \\", file=sys.stderr)
        print(f"#        --media https://media.<domain> --rpc <rpc> --genesis <0x…> --name <deployment>   "
              f"# PUBLIC leaf; NO builder existed before — do not skip (join gh-audit 2026-07-15)", file=sys.stderr)
        print(f"#      (someone with their OWN request book: ops/seed-whoami.py --operator {joiner} instead, which "
              f"takes it from their seat)", file=sys.stderr)
        print(f"#      (their ONLY self-keyed first act is set_principal_channel — Packet 2 reflects that)", file=sys.stderr)
    else:
        print(f"#      (OFFLINE seating without the deposited packet: the joiner's principal is hand-seeded "
              f"(ops/seed-principal.py) + handed back. The normal join.mnem.com path passes --packet-json and "
              f"files the principal here from its required principal_signature.)", file=sys.stderr)
    print(f"#    per-shared-book tier ACL (tier: {tier}):", file=sys.stderr)
    for b in (books or ["<channel>"]):
        acl = f"add_listener({b}, {joiner})" if tier == "reader" \
            else f"add_actant({b}, {joiner}) ; add_listener({b}, {joiner})"
        print(f"#    {acl}", file=sys.stderr)
    rb = request_book or "<YOUR request book channel>"
    print(f"#    add_actant({rb}, {joiner}) ; add_listener({rb}, {joiner})   # REQUIRED — the REQUEST seat: a "
          f"seated member files requests as an R3-signed ch4 ACTANT + reads status as a LISTENER", file=sys.stderr)
    if not request_book:
        print(f"#      (pass --request-book <your request-book channel> so this line names it — do NOT skip the "
              f"seat: without it the operator is a TIER-0 stranger, not a seated member)", file=sys.stderr)
    print(f"#  Then seal each granted book's key (HUMAN step): ops/seal-content-key.py … (media = {media})",
          file=sys.stderr)
    if request_book:
        print(f"#    …INCLUDING your request book (channel {request_book}) — REQUIRED so {joiner} can file "
              f"requests up (a request is sealed content; write-ACL alone can't seal or validate one)",
              file=sys.stderr)
    print("#  (the skill submits the signed calls with your approval — directive 3a).", file=sys.stderr)
    print("#  MASTER-INDEX WRITE-THROUGH: if you ran any of the above from a machine that is NOT the content", file=sys.stderr)
    print("#  node (an operator laptop against a cloud deployment), the create_book/principal-file/key-delivery", file=sys.stderr)
    print("#  writes land in the object store + on-chain but their path→kuri projection may NOT reach the master", file=sys.stderr)
    print("#  index — then the joiner's ops/collect-keys.py reports 'no grants leaf' for a key delivered fine.", file=sys.stderr)
    print("#  Wire MNEM_SHARED_INDEX_URL + index_pusher into the stack, OR backfill per channel afterwards:", file=sys.stderr)
    print("#    ops/sync-index-projection.py push --index https://index.<domain> --book-uuid <joiner principal book> --channel <inv chan>", file=sys.stderr)
    print("#  Then send the package:\n", file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Accept a joiner — two-level checklist + Packet 2 (host side).")
    ap.add_argument("--packet", help="path to the joiner's Packet 1 markdown, or '-' for stdin")
    ap.add_argument("--packet-json", help="path to the joiner's Packet 1 join_request yObj (JSON), or '-' for "
                                          "stdin — the intake/URL form. When it carries a valid "
                                          "principal_signature, the principal is built from it and filed at "
                                          "seat time (two-step onboarding), and Packet 2 drops the seed step.")
    ap.add_argument("--principal-out", default=None,
                    help="where to write the principal built from --packet-json (default: <DEP>/"
                         "<address>-principal.json). This is what you feed ops/file-principal.py.")
    ap.add_argument("--address", help="joiner sr25519 address (overrides/supplies if no --packet)")
    ap.add_argument("--enc-key", help="joiner X25519 enc_key hex (kept for the seal-content-key.py commands)")
    ap.add_argument("--rpc", required=True, help="the hosted chain RPC url to give the joiner")
    ap.add_argument("--genesis", required=True, help="the chain genesis hash (0x…)")
    ap.add_argument("--media", required=True, help="the PUBLIC https media gateway URL (a joiner runs no node)")
    ap.add_argument("--index", default=None,
                    help="the PUBLIC https index URL (e.g. https://index.<domain>) — REQUIRED for a remote "
                         "joiner to self-serve ops/collect-keys.py --index; without it they cannot mint the "
                         "read capability the media server demands, even after their content key is "
                         "auto-delivered. Omit only for a deployment that deliberately keeps the index "
                         "internal-only and does key collection custodian-side instead.")
    ap.add_argument("--name", default=os.environ.get("DEP", "archive").rstrip("/").split("/")[-1])
    ap.add_argument("--triage-agent", default=None)
    ap.add_argument("--books", default="", help="comma-separated channel ids the joiner is granted")
    ap.add_argument("--inventory-channel", default=None,
                    help="the joiner's principal-book channel — the book YOU created for them (custodian-created)."
                         " Fills Packet 2's first-act instruction and adds its key to the seal list.")
    ap.add_argument("--keyring-file", default=None, help="JSON list of already-sealed keyring entries (optional)")
    ap.add_argument("--promote-custodian", action="store_true", help="ALSO add the joiner to the custodian set")
    ap.add_argument("--request-book", default=None,
                    help="YOUR request-book channel, if you seated the joiner in it (grant_on_book "
                         "governor_req_cid). Adds its key to the seal step so the joiner can file requests up.")
    ap.add_argument("--tier", choices=("reader", "writer"), default="reader",
                    help="grant tier on the shared books: reader (listener, DEFAULT — least privilege) or "
                         "writer (actant+listener). Custodian is a separate PROMOTION "
                         "(stack.promote_to_governor), not a join tier.")
    args = ap.parse_args(argv)

    # --- media guard: fail BEFORE emitting a package that would strand the joiner ---
    try:
        validate_media_url(args.media)
    except ValueError as e:
        print(f"MEDIA URL REJECTED: {e}", file=sys.stderr)
        return 2

    # --- the GATE: you cannot accept until you have the joiner's package ---
    joiner = {}
    packet_json: dict = {}
    if args.packet_json:
        raw = sys.stdin.read() if args.packet_json == "-" else open(os.path.expanduser(args.packet_json)).read()
        packet_json = json.loads(raw)
        if packet_json.get("address") and packet_json.get("enc_key"):
            joiner = {"address": packet_json["address"], "enc_key": packet_json["enc_key"]}
    if args.packet:
        text = sys.stdin.read() if args.packet == "-" else open(os.path.expanduser(args.packet)).read()
        joiner = parse_join_packet(text) or joiner
    if args.address and args.enc_key:
        joiner = {"address": args.address, "enc_key": args.enc_key}
    if not joiner:
        print(
            "RECEIVE THE JOINER'S PACKAGE FIRST.\n"
            "Accepting can't start until the joiner sends you their join package (Packet 1 — their sr25519\n"
            "address + X25519 enc_key, from `ops/join-request.py`). Ask them to run it and send the package,\n"
            "then re-run:  ops/join-accept.py --packet <their-package.md> --rpc … --genesis … --media …\n"
            "(or pass --address and --enc-key directly).",
            file=sys.stderr)
        return 2

    keyring = json.load(open(os.path.expanduser(args.keyring_file))) if args.keyring_file else []
    books = [b.strip() for b in args.books.split(",") if b.strip()]

    # --- TWO-STEP: build + persist the joiner's principal from Packet 1 (when it carried a valid
    #     principal_signature). The custodian FILES this at seat time — the joiner hands back nothing. ---
    principal_prefiled, principal_file = False, None
    if packet_json:
        from content.joinpackets import principal_from_join_request
        principal = principal_from_join_request(packet_json, verify=_sr25519_verify)
        if principal is not None:
            principal_file = os.path.expanduser(
                args.principal_out or os.path.join(os.environ.get("DEP", "."),
                                                   f"{joiner['address']}-principal.json"))
            with open(principal_file, "w", encoding="utf-8") as f:
                json.dump(principal, f, indent=2)
            principal_prefiled = True
            print(f"# two-step: built + wrote the joiner's principal -> {principal_file} "
                  f"(file it with ops/file-principal.py; joiner hands back nothing)", file=sys.stderr)
        elif packet_json.get("principal_signature"):
            print("# WARNING: Packet 1 has a principal_signature but it did NOT verify — falling back to the "
                  "joiner-seeds-it path (they run ops/seed-principal.py + hand back).", file=sys.stderr)

    _print_checklist(joiner["address"], books, promote_custodian=args.promote_custodian, media=args.media,
                     tier=args.tier, request_book=args.request_book, principal_prefiled=principal_prefiled,
                     inventory_channel=args.inventory_channel, principal_file=principal_file)
    print("=" * 78, file=sys.stderr)
    print(render_accept_packet(name=args.name, rpc=args.rpc, genesis=args.genesis, media=args.media,
                               joiner_addr=joiner["address"], books=books, keyring=keyring,
                               inventory_channel=args.inventory_channel, triage_agent=args.triage_agent,
                               enc_key=joiner.get("enc_key"), tier=args.tier, request_book=args.request_book,
                               principal_prefiled=principal_prefiled, index=args.index))
    # --- FINAL SEAT STEP: every operator ends the intake in ≥1 PROJECT (docs/naming-and-taxonomy.md §2).
    #     The seat above provisioned their principal + correspondence books UNCHANGED; this last step assigns
    #     them a project — the one they named in Packet 1 (advisory `project_uuid`), else their PERSONAL
    #     default (`op-<addr8>`, created via the standard recipe). Reuses the Part-2 `ops/app.py join`. ---
    proj = (packet_json or {}).get("project_uuid")
    pc = args.inventory_channel or "<joiner-principal-channel>"
    print("=" * 78, file=sys.stderr)
    if proj:
        print(f"# FINAL SEAT STEP — assign {joiner['address'][:12]}… to their REQUESTED project (from Packet 1):\n"
              f"# ⚠ project_uuid below is JOINER-ASSERTED + UNVERIFIED — it is NOT covered by Packet 1's\n"
              f"#   signature. CONFIRM it names the project you intend (a wrong/substituted uuid would grant\n"
              f"#   this joiner a role — and data-book write — on someone else's project) before you run this.\n"
              f"#   ops/app.py join --custodian <you> --operator {joiner['address']} \\\n"
              f"#       --operator-principal-book <book_uuid(genesis, {pc})> --operator-principal-channel {pc} \\\n"
              f"#       --project-uuid {proj} [--role <standard role>]", file=sys.stderr)
    else:
        print(f"# FINAL SEAT STEP — the joiner named NO project; give them their PERSONAL default project\n"
              f"# (every operator ends the intake in ≥1 project — this CREATES op-<addr8> via the recipe):\n"
              f"#   ops/app.py join --custodian <you> --operator {joiner['address']} \\\n"
              f"#       --operator-principal-book <book_uuid(genesis, {pc})> --operator-principal-channel {pc} \\\n"
              f"#       --runtime-address <mint one> --template-id <your default template>", file=sys.stderr)

    if not args.index:
        print("# NOTE: no --index given — the joiner cannot self-serve ops/collect-keys.py; you'll need to "
              "collect+deliver custodian-side, or expose the index publicly and re-run with --index.",
              file=sys.stderr)
    print("=" * 78, file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
