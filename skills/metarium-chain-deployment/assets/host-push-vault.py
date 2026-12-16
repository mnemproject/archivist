#!/usr/bin/env python3
"""Materialise a THROWAWAY operator vault for the archive node's host-chain seat, from Secret Manager.

Run by `/opt/mnem-host-push/host-push` (installed by `install-host-pusher.sh`) at EVERY push, never by hand:

    <venv>/bin/python -I host-push-vault.py --vault <private dir>/vault --deployment <host> \
        --seat-address <ss58> --book <data book uuid>   < <Secret Manager versions/latest:access response>

The access RESPONSE arrives on STDIN (never argv, never a file outside the private dir). Its payload is a
`mnem-node-seat/1` bundle — what `ops/node-seat-bundle.py` writes from the operator's own vault:

    {"format": "mnem-node-seat/1", "deployment": "<host>", "deployment_json": {index, media, relay_url, …},
     "identity": {"label", "ss58", "enc_public_hex"}, "join_keys": {join-request.py's schema},
     "relay_token": "<bearer>", "keyring": {"<book uuid>": "<hex>"}}

The vault is written through `content.operator_vault` (the one model of its layout), with ONLY the pushed
book's key in the keyring, so `ops/chain-book.py --vault <dir> --deployment … --identity <ss58>` binds it
exactly as it binds an operator's own vault.

REFUSES (exit 2, nothing written, no secret value in any message) when: the response is not a Secret
Manager access response, its payload's CRC32C does not match, the bundle is not `mnem-node-seat/1`, it is
for another deployment, its address is not `--seat-address`, its mnemonic does not derive to that address
(a secret NAME pointing at the wrong key is caught here, not at the first wrong signature), it holds no
key for `--book`, its deployment record lacks index / media / relay_url (the node pushes node-less, over
the gateway and the relay), or the vault dir is not an EMPTY, owner-only (0700) directory of this user.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import stat
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "services", "content"), os.path.join(_HERE, "ops")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

FORMAT = "mnem-node-seat/1"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_HEX32 = re.compile(r"^[0-9a-fA-F]{64}$")
EXIT_REFUSED = 2


class Refused(Exception):
    pass


def _crc32c(data: bytes) -> int:
    """CRC32C (Castagnoli), what Secret Manager's `dataCrc32c` carries. Pure Python: the bundle is small."""
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 & -(crc & 1))
    return crc ^ 0xFFFFFFFF


def payload_of(response_text: str) -> bytes:
    """The secret's bytes out of a `versions/latest:access` response, CRC-checked when the response carries one."""
    try:
        resp = json.loads(response_text)
        data = base64.b64decode(resp["payload"]["data"], validate=True)
    except (ValueError, KeyError, TypeError, binascii.Error):
        raise Refused("the Secret Manager response is not an access response with a payload "
                      "(is the secret name right, and does the VM's service account hold secretAccessor on it?)")
    crc = (resp.get("payload") or {}).get("dataCrc32c")
    if crc is not None:
        try:
            want = int(crc)
        except (TypeError, ValueError):
            raise Refused("the Secret Manager response carries an unreadable dataCrc32c")
        if _crc32c(data) != want:
            raise Refused("the secret's payload does not match its CRC32C — refusing a corrupted secret")
    return data


def check_bundle(raw: bytes, *, deployment: str, seat_address: str, book: str, address_of, same_account) -> dict:
    try:
        b = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused(f"the secret is not a {FORMAT} bundle (not JSON) — a bare mnemonic is not enough to push: "
                      f"the node also needs the relay token and the data book's key (ops/node-seat-bundle.py)")
    if not isinstance(b, dict) or b.get("format") != FORMAT:
        raise Refused(f"the secret is not a {FORMAT} bundle (make one with ops/node-seat-bundle.py)")
    if b.get("deployment") != deployment:
        raise Refused(f"the bundle is for deployment {b.get('deployment')!r}, this pusher is configured for "
                      f"{deployment!r}")
    ident = b.get("identity") if isinstance(b.get("identity"), dict) else {}
    jk = b.get("join_keys") if isinstance(b.get("join_keys"), dict) else {}
    if ident.get("ss58") != seat_address:
        raise Refused(f"the bundle's identity is {ident.get('ss58')!r}, this pusher is configured for the seat "
                      f"{seat_address} — refusing to push as another seat")
    if jk.get("sr25519_address") != seat_address:
        raise Refused(f"the bundle's join keys are {jk.get('sr25519_address')!r}'s, not the seat {seat_address}'s")
    mnemonic = jk.get("sr25519_mnemonic")
    if not isinstance(mnemonic, str) or not mnemonic.strip():
        raise Refused("the bundle's join keys hold no mnemonic")
    if not same_account(address_of(mnemonic), seat_address):
        raise Refused(f"the bundle's mnemonic does not derive to the seat {seat_address} — refusing to sign with it")
    if not isinstance(b.get("relay_token"), str) or not b["relay_token"].strip():
        raise Refused("the bundle holds no relay token (the node anchors over the keyless relay)")
    ring = b.get("keyring") if isinstance(b.get("keyring"), dict) else {}
    key = ring.get(book)
    if not isinstance(key, str) or not _HEX32.match(key):
        raise Refused(f"the bundle holds no key for the data book {book}")
    dj = b.get("deployment_json") if isinstance(b.get("deployment_json"), dict) else {}
    missing = [k for k in ("index", "media", "relay_url") if not isinstance(dj.get(k), str) or not dj.get(k)]
    if missing:
        raise Refused(f"the bundle's deployment record has no {', '.join(missing)} (the node pushes over the "
                      f"media gateway and the relay)")
    return b


def check_vault_dir(path: str) -> None:
    try:
        st = os.lstat(path)
    except OSError:
        raise Refused(f"{path} does not exist; the wrapper creates it (mode 0700) before calling this")
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise Refused(f"{path} is not a directory")
    if st.st_uid != os.getuid():
        raise Refused(f"{path} is not owned by this user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise Refused(f"{path} is mode {oct(stat.S_IMODE(st.st_mode))}, not 0700")
    if os.listdir(path):
        raise Refused(f"{path} is not empty; a throwaway vault is built into an empty dir only")


def materialise(b: dict, *, vault: str, deployment: str, book: str) -> str:
    """Write the vault through content.operator_vault. Returns the identity dir name."""
    from content import operator_vault as ov

    ov.init_vault(vault)
    dj = {k: v for k, v in b["deployment_json"].items() if k != "relay_token"}
    ov.init_deployment(vault, deployment, dj)
    ident = b["identity"]
    name = ov.init_identity(vault, deployment, label=str(ident.get("label") or "node-seat"), ss58=ident["ss58"],
                            enc_public_hex=ident.get("enc_public_hex") or b["join_keys"].get("enc_public_hex"))
    ov.write_join_keys(vault, deployment, name, b["join_keys"])
    ov.write_relay_token(vault, deployment, name, b["relay_token"])
    ov.write_keyring(vault, deployment, name, {"default": None, "keys": {book: b["keyring"][book]}, "single": False})
    return name


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="materialise the node seat's throwaway vault (stdin: the access response)")
    ap.add_argument("--vault", required=True)
    ap.add_argument("--deployment", required=True)
    ap.add_argument("--seat-address", required=True)
    ap.add_argument("--book", required=True)
    a = ap.parse_args(argv)
    try:
        if not _UUID.match(a.book):
            raise Refused(f"--book {a.book!r} is not a book uuid")
        check_vault_dir(a.vault)
        raw = payload_of(sys.stdin.read())
        import _vault_cli as vcli   # its _address_of / _same_account: the custodian_env check, reused
        try:
            b = check_bundle(raw, deployment=a.deployment, seat_address=a.seat_address, book=a.book,
                             address_of=vcli._address_of, same_account=vcli._same_account)
        except vcli.Refusal:
            raise Refused("the bundle's mnemonic is not a valid mnemonic")
        del raw
        name = materialise(b, vault=a.vault, deployment=a.deployment, book=a.book)
    except Refused as e:
        print(f"host-push-vault: REFUSED: {e}", file=sys.stderr)
        return EXIT_REFUSED
    print(f"host-push-vault: vault ready for {a.deployment}/{name} ({a.seat_address}), keyring = 1 book")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
