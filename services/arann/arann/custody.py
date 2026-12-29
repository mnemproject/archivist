"""A cloud archive's custody keys, sent to the person's own Secret Manager (the local Archivist plan, A3).

ONLY for an archive made with one key (`authority: single`): its custodian is also the chain's sudo and its toolbox
runs in the cloud, as a hosted tenant's does. Any other archive is refused here, so its keys stay on the machine
(`gcpkeys.py` has the rule for those). Four secrets, each for named readers only:

  custodian-key         the custodian's own 24 words (a child of the root)      the toolbox
  custodian-pq-words    its post-quantum words (another child)                  the toolbox
  session-runtime-key   the low-privilege key: two seats, never sudo            session, processor, watcher
  book-keyring          the archive's book keys                                 toolbox, session, processor

THE ROOT WORDS CANNOT GO. No function here takes a phrase from a person. Each value is read from where founding put
it and must BE the key the founding record names: the words must derive the recorded address (or, for the
post-quantum words, the vault seat's encryption key), and the keyring must be book ids and 32-byte keys and nothing
else. The root derives none of those, so it fails every check.

REFUSED, BEFORE ANYTHING IS SENT: a founding record that says "one key" while the chain or the addresses say otherwise
(so an edited founding.json cannot send a local archive's key); no finished `arann backup` holding these very key files; a value that is not the recorded key; anyone who
could read every secret in the project, or this secret beyond the plan (the shared checks); a secret that already
holds something else. The keyring in the cloud grows (the toolbox adds a version for each new book), so one that
already holds all of ours is left alone and never replaced by this machine's older copy.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Optional

from custodian_toolbox import gcp_secret_checks as sc

from . import chain as ch
from . import found as fnd
from .keys import SINGLE, authority_of

CUSTODIAN_KEY = "custodian-key"
PQ_WORDS = "custodian-pq-words"
RUNTIME_KEY = "session-runtime-key"
KEYRING = "book-keyring"
KINDS = (CUSTODIAN_KEY, PQ_WORDS, RUNTIME_KEY, KEYRING)

CustodyError = sc.SecretCheckError
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_KEY = re.compile(r"[0-9a-f]{64}")


def _record(data: Path) -> dict:
    record = fnd.Places(Path(data)).record()
    if not record:
        raise CustodyError("this archive is not founded yet, so it has no keys to send")
    try:
        single = authority_of(record) == SINGLE
    except ValueError as e:
        raise CustodyError(str(e)) from None
    if not single:
        raise CustodyError("this archive keeps its custodian key on your machine (it was not made with one key for "
                           "the cloud); nothing was sent")
    # founding.json is a file anyone at this machine can edit: the chain this archive was made with must say the same
    public = ch.public_record(ch.Paths(Path(data) / "chain")) or {}
    cust = record.get("custodian_addr")
    try:
        chain_single = authority_of(public) == SINGLE
    except ValueError as e:
        raise CustodyError(str(e)) from None
    if not cust or record.get("sudo_addr") != cust or not chain_single or public.get("sudo") != cust:
        raise CustodyError("the founding record says one key, but this archive's chain was not made with its custodian "
                           "as sudo; nothing was sent")
    return record


def require_backup(data: Path) -> None:
    """The last `arann backup` holds THESE key files, as they are now. `arann backup` itself writes only to an encrypted
    disk that is not this one, and reads its copy back before it records it, so its record is the evidence. A promise
    made while planning (`archconfig`'s `key_backup`) is not: it is given before any key exists."""
    from . import backup as bk
    data = Path(data)
    record = _record(data)
    dep, ident = record["deployment"], record.get("vault_identity")
    make = f"Make one first: arann backup {dep} now. Nothing was sent"
    entries = (bk._read_json(bk.backup_dir(data) / "last.json") or {}).get("entries")
    if not isinstance(entries, dict) or not entries:
        raise CustodyError(f"no backup of this archive's keys is recorded. {make}")
    seat = f"deployments/{dep}/identities/{ident}/"
    try:
        items = [i for i in bk.custody_items(bk.custody_parts(data))
                 if i.counts and (i.part == "keys" or (i.part.startswith("operator-vault") and i.rel.startswith(seat)))]
        now = {bk._entry_key(i.part, i.rel): bk._entry_val(i.rel, n, sha)
               for i in items for sha, n in [bk._hash_source(i.src)]}
    except bk.BackupError as e:
        raise CustodyError(f"cannot compare the keys with their backup ({e}); nothing was sent") from None
    if not {"keys", "seat"} <= {"keys" if i.part == "keys" else "seat" for i in items}:
        raise CustodyError("this archive's key files are not where founding put them; nothing was sent")
    if any(entries.get(k) != v for k, v in now.items()):
        raise CustodyError(f"the last backup does not hold this archive's keys as they are now. {make}")


def _address(words: str) -> str:
    from substrateinterface import Keypair
    try:
        return Keypair.create_from_mnemonic(words, ss58_format=42).ss58_address
    except Exception:  # noqa: BLE001 — never echo what was being read
        raise CustodyError("a key file does not hold recovery words; nothing was sent") from None


def _words(value: Any) -> str:
    words = " ".join(str(value or "").split())
    if len(words.split()) != 24:
        raise CustodyError("a custody key is 24 words; nothing was sent")
    return words


def _ring(doc: Any) -> dict:
    """The {book: key} map of a keyring document, refused unless it is exactly that."""
    keys = doc.get("keys") if isinstance(doc, dict) else None
    if (not isinstance(keys, dict) or not keys or set(doc) - {"keys", "default", "single"}
            or doc.get("default") is not None or doc.get("single") not in (None, False)
            or not all(isinstance(b, str) and _UUID.fullmatch(b) and isinstance(k, str) and _KEY.fullmatch(k)
                       for b, k in keys.items())):
        raise CustodyError("the keyring is not a list of book ids and their keys; nothing was sent")
    return keys


def payload(kind: str, data: Path, *, vault: Any = None) -> bytes:
    """The value of `kind`, read from where founding put it and shown to be this archive's. Never the root words."""
    if kind not in KINDS:
        raise CustodyError(f"{kind!r} is not a custody key (only {', '.join(KINDS)}); nothing was sent")
    record = _record(data)
    if vault is None:
        from content import operator_vault as vault
    dep, ident, root = record["deployment"], record.get("vault_identity"), record.get("operator_vault")
    if not (ident and root):
        raise CustodyError(f"the vault seat is not written yet: run arann begin {dep} --existing")
    if kind == RUNTIME_KEY:
        path = fnd.Places(Path(data)).runtime_key(dep)
        try:
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise CustodyError(f"{path.name} is a link or readable by others; nothing was sent")
            words = _words(path.read_text())
        except OSError as e:
            raise CustodyError(f"cannot read the runtime key ({type(e).__name__}); nothing was sent") from None
        if _address(words) != record.get("runtime_addr") or record.get("runtime_addr") == record["custodian_addr"]:
            raise CustodyError("the runtime key on this machine is not the one this archive was founded with; "
                               "nothing was sent")
        return words.encode()
    if kind == KEYRING:
        # exactly the founding's own books: whatever else this machine's vault gathered since is not sent
        try:
            founded = _ring(json.loads(Path(record["keyring"]).read_text()))
        except (OSError, ValueError, KeyError) as e:
            raise CustodyError(f"cannot read the founding's keyring ({type(e).__name__}); nothing was sent") from None
        held = _ring(vault.read_keyring(root, dep, ident))
        books = (record.get("books") or {}).get("custodian") or {}
        need = {books.get("inv_book_uuid"), books.get("req_book_uuid"),
                *(n.get("book_uuid") for n in record.get("namespaces") or []),
                *(b.get("book_uuid") for b in (record.get("chain_books") or {}).values())}
        if fnd.needs_directory(record):          # sent once and never replaced: the copy in the cloud would lack its key
            raise CustodyError(f"the archive's people directory is not made yet: run arann begin {dep} --existing. Nothing "
                               "was sent")
        if record.get("directory"):
            need.add(record["directory"].get("book_uuid"))
        if not need <= set(founded) or any(held.get(b) != k for b, k in founded.items()):
            raise CustodyError("the keyring is not this archive's: a founding book's key is missing or differs; nothing "
                               "was sent")
        return json.dumps({"default": None, "keys": {b: founded[b] for b in need}, "single": False},
                          sort_keys=True).encode()
    seat = vault.read_join_keys(root, dep, ident) or {}
    if kind == CUSTODIAN_KEY:
        words = _words(seat.get("sr25519_mnemonic"))
        if _address(words) != record["custodian_addr"]:
            raise CustodyError("the vault's key is not this archive's custodian; nothing was sent")
        return words.encode()
    from mnem_core.pq_seed import derive_pq_identity
    words = _words((vault.read_pq_words(root, dep, ident) or {}).get("pq_mnemonic"))
    try:
        gives = derive_pq_identity(words).x25519_public.hex()
    except Exception as e:  # noqa: BLE001 — never echo what was being read
        raise CustodyError(f"the post-quantum words cannot be read ({type(e).__name__}); nothing was sent") from None
    if gives != str(record.get("custodian_pq_public") or "").lower() or gives != str(seat.get("enc_public_hex")).lower():
        raise CustodyError("the vault's post-quantum words are not this custodian's; nothing was sent")
    return words.encode()


def _covers(kind: str, held: str, ours: bytes) -> bool:
    if kind != KEYRING:
        return held.strip().encode() == ours
    try:
        theirs = _ring(json.loads(held))
    except (ValueError, CustodyError):
        return False
    return all(theirs.get(b) == k for b, k in _ring(json.loads(ours)).items())


def send(kind: str, *, data: Path, project: str, secret: str, planned: Iterable[str],
         run: Callable[[list], "tuple[int, str]"], run_stdin: Callable[[list, bytes], "tuple[int, str]"],
         vault: Optional[Any] = None) -> dict:
    """Send one custody key over stdin, once. Returns {"secret", "version", "fingerprint"}; never the value."""
    if secret != kind:
        raise CustodyError(f"{kind} goes only into the secret of that name, not {secret}; nothing was sent")
    require_backup(data)
    value = payload(kind, data, vault=vault)
    sc.refuse_project_wide_readers(run, project)
    sc.refuse_foreign_readers(run, project, secret, planned)
    rc, out = run(["gcloud", "secrets", "versions", "list", secret, "--filter=-state:DESTROYED",
                   "--format=value(name)", "--project", project])
    if rc != 0:
        raise CustodyError(f"cannot list {secret}'s versions, so nothing was sent")
    if out.strip():
        rc, held = run(["gcloud", "secrets", "versions", "access", "latest", f"--secret={secret}", "--project",
                        project])
        if rc == 0 and _covers(kind, held, value):
            return {"secret": secret, "version": "already there", "fingerprint": sc.fingerprint(value)}
        raise CustodyError(f"{secret} already holds {'something else' if rc == 0 else 'a version that cannot be read'}; "
                           f"arann never replaces a key in the cloud. Nothing was sent")
    rc, out = run_stdin(["gcloud", "secrets", "versions", "add", secret, "--data-file", "-", "--project", project],
                        value)
    if rc != 0:
        raise CustodyError(f"gcloud refused the new version of {secret} (exit {rc})")
    got = re.search(r"Created version \[(\d+)\]", out)
    return {"secret": secret, "version": got.group(1) if got else None, "fingerprint": sc.fingerprint(value)}
