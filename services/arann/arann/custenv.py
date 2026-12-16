"""The custodian environment on this machine (plan §6B, row E2): create, list, check, restore, delete. PRESET 2 ONLY.

An environment is an address and its keys on a machine. For the optional local custodian (preset 2) that is one folder,

    <home>/<archive>/            0700   home = $MNEM_ARCHIVES_HOME (default ~/mnem-archives)
        environment.json         0600   the NON-SECRET sidecar the Reading Room reads: schema `mnem.environment/1`, kind
                                        `custodian-env`; never a key; `package_fingerprint` = the package header's
        <archive>.sealed         0600   the BACKUP: the Reading Room's one sealed package (kind `custodian-env`)
        vault/                   0700
            custodian.key        0600   the LIVE key, plain (plan §6B.4): the custodian's child phrase

The key is held plain here BY THE PERSON'S DECISION (§6B.4); the sealed package is only the backup and the move form.

A create or restore BUILDS the folder as a sibling `.<archive>.partial-<random>` (0700) and renames it into place last: the
environment's name never holds a key without its sidecar. A kill part way leaves only the `.partial-` folder, which is never
taken for an environment, is reported by `list` (not ok) and `check` (a note), blocks nothing, and is removed by `delete`.

THE SEALED PACKAGE IS NOT FORKED. The format's one implementation is the Reading Room's `readingroom/sealed_package.py`
(Argon2id + ChaCha20-Poly1305, a header-bound tag, `kind: custodian-env`). The archivist has no copy; this module imports the
room's (an installed `readingroom`, or the checkout named by `$MNEM_READING_ROOM_DIR`) and refuses, saying so, when neither is
there. Vendoring a copy is a licensing choice left to the person (the room's licence is not the archivist's). The package's
inner backup is the room's `mnem-identity-backup` file (`keyfile.js`: PBKDF2-SHA256 + AES-256-GCM, the header bound as the tag's
additional data), written here to the same byte rules.

KEYS. The phrase is a function argument and lives in memory for the call. It is never printed, logged, put in an error, an
argv or an environment variable; no function here returns it. The only file it is written to is `vault/custodian.key` (0600,
created exclusively, in a folder already 0700). A refusal names what is wrong, never a value.

Refusals (each has a test): a folder that already exists; a SECOND environment for the same address; an address that is not the
phrase's; a folder, vault or file with wrong modes or the wrong owner; a symlink or special file in `vault/` or as the folder, the sidecar or the package; a sidecar that is
malformed, has key-shaped content, names another archive or folder, or whose `package_fingerprint` differs from its package's
header; more than one environment when none is named; a delete of a folder that is not an environment.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
from typing import Callable, Optional

from . import tenantenv

SCHEMA = tenantenv.CUSTODIAN_SCHEMA
KIND = tenantenv.CUSTODIAN_KIND
SIDECAR = tenantenv.SIDECAR
VAULT = tenantenv.VAULT
KEY_FILE = "custodian.key"
#: a create or restore builds the environment in a sibling `.<archive>.partial-<random>` folder and renames it into place,
#: so a kill part way leaves a leftover that `list`/`check` report and `delete` removes, never a half folder under the name
PARTIAL = ".partial-"
_PARTIAL_RE = re.compile(r"\.(" + tenantenv.ARCHIVE_RE.pattern + r")" + re.escape(PARTIAL) + r"[0-9a-f]{16}")
HOME_ENV = "MNEM_ARCHIVES_HOME"
ROOM_ENV = "MNEM_READING_ROOM_DIR"
PBKDF2_ITERATIONS = 600000          # keyfile.js's own
PBKDF2_MIN = 100000                 # keyfile.js refuses fewer (tests use this)


class EnvError(RuntimeError):
    """A refusal. The message names what is wrong, never a value that could be a key."""


# ── the Reading Room's sealed package (imported, not copied) ─────────────────────────────────────────────────

_PRIVATE_NAME = "_mnem_room_sealed_package"


def sealed_package():
    """The room's `sealed_package` module. An installed `readingroom` first; otherwise the file
    `$MNEM_READING_ROOM_DIR/readingroom/sealed_package.py`, loaded BY FILE under a private module name: the room's root is
    never put on `sys.path` (its own `tests` package would hide this repo's). The file imports only the standard library and
    `cryptography`. Raises `EnvError` when neither is there. A SCHEDULED RUN needs this importable from the agent's own Python
    (the environment variable set, or the room installed there)."""
    try:
        return importlib.import_module("readingroom.sealed_package")
    except ImportError:
        pass
    if _PRIVATE_NAME in sys.modules:
        return sys.modules[_PRIVATE_NAME]
    root = os.environ.get(ROOM_ENV)
    path = os.path.join(root, "readingroom", "sealed_package.py") if root else None
    if path and os.path.isfile(path):

        spec = importlib.util.spec_from_file_location(_PRIVATE_NAME, path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[_PRIVATE_NAME] = mod          # a dataclass in the file looks its module up here
            try:
                spec.loader.exec_module(mod)
                return mod
            except Exception:  # noqa: BLE001
                sys.modules.pop(_PRIVATE_NAME, None)
    raise EnvError(f"the Reading Room's sealed package code is not available: install the Reading Room, or set {ROOM_ENV} "
                   "to its checkout (the archivist does not carry a second copy of the format)")


# ── paths ────────────────────────────────────────────────────────────────────────────────────────────────────

def archives_home(home: Optional[str] = None) -> str:
    return os.path.abspath(os.path.expanduser(home or os.environ.get(HOME_ENV) or "~/mnem-archives"))


def folder_for(archive: str, home: Optional[str] = None) -> str:
    if not tenantenv.valid_archive(archive):
        raise EnvError("the archive must be named (a valid archive name)")
    return os.path.join(archives_home(home), archive)


def package_name(archive: str) -> str:
    return f"{archive}.sealed"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ── addresses ────────────────────────────────────────────────────────────────────────────────────────────────

def derive_address(phrase: str) -> str:
    """The public ss58 address of a phrase (sr25519). Needs substrate-interface; the caller may inject another function."""
    try:
        from substrateinterface import Keypair
    except ImportError as e:
        raise EnvError("substrate-interface is not installed here: the address of a phrase cannot be derived") from e
    return Keypair.create_from_mnemonic(phrase).ss58_address


# ── the inner backup: the room's `mnem-identity-backup` file, to keyfile.js's byte rules ────────────────────────

def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _backup_aad(h: dict) -> bytes:
    """JSON.stringify of the header fields in keyfile.js's one fixed order."""
    arr = [h["format"], h["version"], h["archive"], h["label"], h["address"], h["enc_public_hex"], h["created_at"],
           h["kdf"]["name"], h["kdf"]["hash"], h["kdf"]["iterations"], h["kdf"]["salt"], h["cipher"]["name"],
           h["cipher"]["iv"]]
    return json.dumps(arr, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _backup_key(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, 32)


def make_backup(phrase: str, address: str, archive: str, password: str, *, iterations: int = PBKDF2_ITERATIONS,
                created_at: Optional[str] = None) -> dict:
    """The encrypted identity backup file (keyfile.js's format): the phrase sealed under `password`."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not isinstance(password, str) or len(password) < 10:
        raise EnvError("use a password of at least 10 characters")
    if not PBKDF2_MIN <= iterations <= 10000000:
        raise EnvError("the key stretching count is outside the backup file format's range")
    salt, iv = os.urandom(16), os.urandom(12)
    h = {"format": "mnem-identity-backup", "version": 1, "archive": archive, "label": "custodian", "address": address,
         "enc_public_hex": "", "created_at": created_at or _now(),
         "kdf": {"name": "PBKDF2", "hash": "SHA-256", "iterations": iterations, "salt": _b64(salt)},
         "cipher": {"name": "AES-GCM", "iv": _b64(iv)}}
    plain = json.dumps({"sr25519_mnemonic": phrase, "enc_private_hex": ""}, separators=(",", ":")).encode("utf-8")
    ct = AESGCM(_backup_key(password, salt, iterations)).encrypt(iv, plain, _backup_aad(h))
    return {**h, "ciphertext": _b64(ct)}


def open_backup(backup: dict, password: str) -> str:
    """The phrase out of a backup file. A wrong password and an edited file fail the same way."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        it = backup["kdf"]["iterations"]
        if not (type(it) is int and PBKDF2_MIN <= it <= 10000000):
            raise EnvError("the backup file asks for settings that are not accepted")
        key = _backup_key(password, base64.b64decode(backup["kdf"]["salt"], validate=True), it)
        pt = AESGCM(key).decrypt(base64.b64decode(backup["cipher"]["iv"], validate=True),
                                 base64.b64decode(backup["ciphertext"], validate=True), _backup_aad(backup))
        return json.loads(pt.decode("utf-8"))["sr25519_mnemonic"]
    except EnvError:
        raise
    except (InvalidTag, KeyError, ValueError, TypeError):
        raise EnvError("the passphrase is wrong, or the package was changed: it does not open") from None


# ── files ────────────────────────────────────────────────────────────────────────────────────────────────────

def _write_new(path: str, data: bytes) -> None:
    """Create `path` exclusively, owner-only from the first byte, and flush it."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _write_atomic(path: str, data: bytes) -> None:
    """Write `path` through a temp file beside it and rename. The temp name is random (a stale one a killed writer left can
    never collide with it), and it is removed on any failure."""
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        _write_new(tmp, data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def sidecar_for(archive: str, address: str, folder: str, *, package: Optional[str], fingerprint: Optional[str],
                port: Optional[int] = None, now: Optional[str] = None) -> dict:
    sc = {"schema": SCHEMA, "kind": KIND, "address": address, "archive": archive, "folder": folder,
          "last_seen": now or _now(), "package_fingerprint": fingerprint}
    if package:
        sc["package"] = package
    if port is not None:
        sc["port"] = port
    bad = tenantenv.validate_sidecar(sc, KIND)
    if bad:
        raise EnvError("the sidecar would not be valid: " + "; ".join(bad))
    return sc


def _fsync_dir(path: str) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _lay_out(folder: str, *, phrase: str, package_bytes: bytes, archive: str, address: str, fingerprint: str,
             port: Optional[int], now: Optional[str]) -> None:
    """Make the folder, the vault, the key, the package and the sidecar. They are written into a sibling
    `.<archive>.partial-<random>` folder (0700) and that folder is RENAMED into place last, so the environment's name never
    holds a half environment (a key with no sidecar). On any failure the partial folder is removed; a KILL part way leaves
    it, and `list`/`check` report it and `delete` removes it."""
    parent = os.path.dirname(folder)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    work = os.path.join(parent, f".{archive}{PARTIAL}{secrets.token_hex(8)}")
    os.mkdir(work, 0o700)
    try:
        os.chmod(work, 0o700)
        os.mkdir(os.path.join(work, VAULT), 0o700)
        os.chmod(os.path.join(work, VAULT), 0o700)
        _write_new(os.path.join(work, VAULT, KEY_FILE), phrase.encode("utf-8"))
        _write_new(os.path.join(work, package_name(archive)), package_bytes)
        sc = sidecar_for(archive, address, folder, package=package_name(archive), fingerprint=fingerprint, port=port, now=now)
        _write_new(os.path.join(work, SIDECAR), (json.dumps(sc, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        _fsync_dir(work)
        if os.path.lexists(folder):          # rename() would replace an EMPTY folder of that name: refuse instead
            raise EnvError("an environment folder for that archive already exists here")
        os.rename(work, folder)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    _fsync_dir(parent)


def partial_leftovers(home: Optional[str] = None, archive: Optional[str] = None) -> list:
    """The `.<archive>.partial-<random>` folders an interrupted create or restore left under the home (of one archive when
    named). Never listed as environments; `delete` removes them."""
    h = archives_home(home)
    try:
        names = sorted(os.listdir(h))
    except OSError:
        return []
    out = []
    for n in names:
        m = _PARTIAL_RE.fullmatch(n)
        if m and (archive is None or m.group(1) == archive):
            out.append(os.path.join(h, n))
    return out


LEFTOVER_NOTE = "an unfinished environment folder was left here by an interrupted create or restore: delete removes it"


# ── finding environments ─────────────────────────────────────────────────────────────────────────────────────

def _read_sidecar_light(folder: str) -> Optional[dict]:
    """The sidecar's address and archive, for finding duplicates. A bounded read of a plain file; None when it is not one."""
    p = os.path.join(folder, SIDECAR)
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > tenantenv.MAX_SIDECAR_BYTES:
            return None
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or fst.st_nlink != 1 or not stat.S_ISREG(fst.st_mode):
                return None
            d = json.loads(f.read(tenantenv.MAX_SIDECAR_BYTES).decode("utf-8"), object_pairs_hook=tenantenv.no_repeated_fields)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def environment_folders(home: Optional[str] = None) -> list:
    """The folders directly under the home that hold an `environment.json` (a symlinked folder is listed too: `check` refuses it)."""
    h = archives_home(home)
    try:
        names = sorted(os.listdir(h))
    except OSError:
        return []
    out = []
    for n in names:
        p = os.path.join(h, n)
        if _PARTIAL_RE.fullmatch(n):
            continue                       # an interrupted create's leftover: reported by `listing`, not an environment
        if os.path.lexists(os.path.join(p, SIDECAR)) or os.path.islink(p):
            out.append(p)
    return out


def folders_with_address(address: str, home: Optional[str] = None) -> list:
    return [f for f in environment_folders(home)
            if isinstance(sc := _read_sidecar_light(f), dict) and sc.get("address") == address]


def resolve(name: Optional[str] = None, home: Optional[str] = None) -> str:
    """The folder an action is for. An action names its environment; with more than one and none named, it is refused (§4.4)."""
    if name is not None:
        return folder_for(name, home)
    found = environment_folders(home)
    if not found:
        raise EnvError("there is no environment on this machine")
    if len(found) > 1:
        raise EnvError("there is more than one environment here and none was named: name one")
    return found[0]


# ── create / restore ─────────────────────────────────────────────────────────────────────────────────────────

def _refuse_taken(archive: str, address: str, home: Optional[str]) -> str:
    folder = folder_for(archive, home)
    if os.path.lexists(folder):
        raise EnvError("an environment folder for that archive already exists here")
    if folders_with_address(address, home):
        raise EnvError("an environment for that address already exists on this machine (one environment per address)")
    return folder


def create(archive: str, phrase: str, passphrase: str, *, home: Optional[str] = None, address: Optional[str] = None,
           derive: Callable[[str], str] = derive_address, port: Optional[int] = None, now: Optional[str] = None,
           params: Optional[dict] = None, pbkdf2_iterations: int = PBKDF2_ITERATIONS) -> dict:
    """Make the environment: the folder, the plain key in its vault, the sealed backup package, the sidecar. `phrase` is the
    custodian's child phrase (from `found.child_phrase`), in memory; `passphrase` is the one the person CHOSE for the package.
    Returns the public facts (never the phrase)."""
    sp = sealed_package()
    if not isinstance(phrase, str) or not phrase.strip():
        raise EnvError("there is no key to put in the environment")
    derived = derive(phrase)
    if address is not None and address != derived:
        raise EnvError("the address is not the one this key belongs to")
    address = derived
    folder = _refuse_taken(archive, address, home)
    backup = make_backup(phrase, address, archive, passphrase, iterations=pbkdf2_iterations)
    manifest = {"custodian": address, "environment": archive}
    try:
        container = sp.seal(KIND, manifest, backup, passphrase, params=params)
    except sp.PackageError as e:
        raise EnvError(f"the package was not sealed: {type(e).__name__}") from None
    raw = (json.dumps(container, sort_keys=True) + "\n").encode("utf-8")
    fp = sp.peek_header(container)["package_fingerprint"]
    _lay_out(folder, phrase=phrase, package_bytes=raw, archive=archive, address=address, fingerprint=fp, port=port, now=now)
    return {"archive": archive, "address": address, "folder": folder, "package": package_name(archive),
            "package_fingerprint": fp}


def restore(package_path: str, passphrase: str, *, home: Optional[str] = None, archive: Optional[str] = None,
            derive: Callable[[str], str] = derive_address, port: Optional[int] = None, now: Optional[str] = None) -> dict:
    """Open a package (the passphrase is typed by the person, on their own screen) and recreate the plain environment on this
    machine. The restored address is the package's address: it is derived from the opened phrase and must equal the one the
    package and its backup name. The package file is copied BYTE FOR BYTE, so its fingerprint is unchanged."""
    sp = sealed_package()
    try:
        st = os.lstat(package_path)
        if not stat.S_ISREG(st.st_mode):
            raise EnvError("the package is not a plain file")
        fd = os.open(package_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISREG(fst.st_mode):
                raise EnvError("the package changed while it was opened")
            raw = f.read(sp.MAX_CONTAINER_BYTES + 1)
        opened = sp.open_package(raw, passphrase, door=KIND)         # parsed from the very bytes that are copied
    except EnvError:
        raise
    except sp.PackageError as e:
        raise EnvError(f"the package did not open: {type(e).__name__}") from None
    except OSError:
        raise EnvError("the package cannot be read") from None
    m, b = opened.manifest, opened.backup
    name = m.get("environment")
    if archive is not None and archive != name:
        raise EnvError("the package is for a different archive than the one named")
    phrase = open_backup(b, passphrase)
    addr = derive(phrase)
    if not (addr == b.get("address") == m.get("custodian")):
        raise EnvError("the key in the package does not belong to the address the package names")
    folder = _refuse_taken(name, addr, home)
    _lay_out(folder, phrase=phrase, package_bytes=raw, archive=name, address=addr, fingerprint=opened.fingerprint,
             port=port, now=now)
    return {"archive": name, "address": addr, "folder": folder, "package": package_name(name),
            "package_fingerprint": opened.fingerprint}


# ── check / list ─────────────────────────────────────────────────────────────────────────────────────────────

def _package_name_of(sc: dict) -> Optional[str]:
    """The package a sidecar is checked against: the one it names, or, when it names none but carries a fingerprint, the
    default `<archive>.sealed` beside it (a fingerprint with no package to compare it with is never accepted)."""
    name = sc.get("package")
    if name is None and sc.get("package_fingerprint") is not None and tenantenv.valid_archive(sc.get("archive")):
        return package_name(sc["archive"])
    return name


def _package_fingerprint(folder: str, sc: dict) -> tuple:
    """(fingerprint of the package the sidecar names, problem). The package must be a plain file beside the sidecar.
    Raises `EnvError` (not a package problem) when the room's sealed package code is not available."""
    name = _package_name_of(sc)
    if name is None:
        return None, None
    sp = sealed_package()                      # before the try: a missing room is said so, not called a bad package
    p = os.path.join(folder, name)
    try:
        st = os.lstat(p)
    except OSError:
        return None, "the package the sidecar names is missing"
    if not stat.S_ISREG(st.st_mode):
        return None, "the package is not a plain file"
    if stat.S_IMODE(st.st_mode) & 0o177 or st.st_uid != os.geteuid() or st.st_nlink != 1:
        return None, "the package is not owner-only (0600), ours, with one link"
    try:
        hdr = sp.peek_header(sp.read_container(p))
    except Exception:  # noqa: BLE001  (a package that does not parse is a refusal, never a crash)
        return None, "the package cannot be read as a sealed package"
    if not isinstance(hdr, dict) or hdr.get("kind") != KIND:
        return None, f"the package is not a {KIND} package"
    return hdr.get("package_fingerprint"), None


def check(folder: str, archive: Optional[str] = None, *, require_key: bool = True) -> tenantenv.Report:
    """Stat-only check of a custodian environment (never opens the key), plus the sidecar's fingerprint against its package's
    header. Refuses a second environment for the same address."""
    folder = os.path.abspath(os.path.expanduser(str(folder)))
    sc = _read_sidecar_light(folder)
    fp, pkg_problem = (None, None)
    nm = _package_name_of(sc) if isinstance(sc, dict) else None
    if isinstance(nm, str) and tenantenv._PKG.fullmatch(nm) and ".." not in nm:
        try:
            fp, pkg_problem = _package_fingerprint(folder, sc)
        except EnvError as e:
            pkg_problem = str(e)
    rep = tenantenv.check(folder, archive, kind=KIND, require_vault_file=KEY_FILE if require_key else None,
                          package_fingerprint=fp if fp is not None else None, name_files=False)
    if pkg_problem:
        rep.problems.append(pkg_problem)
    if isinstance(sc, dict) and isinstance(sc.get("address"), str):
        others = [f for f in folders_with_address(sc["address"], os.path.dirname(folder))
                  if os.path.realpath(f) != os.path.realpath(folder)]
        if others:
            rep.problems.append("a second environment on this machine has the same address")
    name = archive if archive is not None else os.path.basename(folder)
    if tenantenv.valid_archive(name) and partial_leftovers(os.path.dirname(folder), name):
        rep.warnings.append(LEFTOVER_NOTE)
    return rep


def listing(home: Optional[str] = None) -> list:
    """Every environment under the home: archive, address, folder, last_seen, present and ok (stat only; no passphrase, no key)."""
    out = []
    for f in environment_folders(home):
        sc = _read_sidecar_light(f) or {}
        rep = check(f, sc.get("archive") if tenantenv.valid_archive(sc.get("archive")) else None)
        out.append({"archive": sc.get("archive"), "kind": sc.get("kind"), "address": sc.get("address"), "folder": f,
                    "last_seen": sc.get("last_seen"), "package": sc.get("package"), "ok": rep.ok,
                    "problems": list(rep.problems), "warnings": list(rep.warnings)})
    for f in partial_leftovers(home):
        out.append({"archive": _PARTIAL_RE.fullmatch(os.path.basename(f)).group(1), "kind": None, "address": None,
                    "folder": f, "last_seen": None, "package": None, "ok": False, "partial": True,
                    "problems": [LEFTOVER_NOTE], "warnings": []})
    return out


# ── delete ───────────────────────────────────────────────────────────────────────────────────────────────────

def delete(archive: str, *, home: Optional[str] = None, confirm: str = "") -> str:
    """Remove the WHOLE environment (the key, the package, the sidecar, the runs) from this machine. Needs the archive's name
    typed again; refuses a symlink, and a folder that is not an environment of that archive (it never removes an
    arbitrary folder)."""
    folder = folder_for(archive, home)
    if confirm != archive:
        raise EnvError("say the archive's name again to delete its environment")
    leftovers = partial_leftovers(home, archive)
    try:
        st = os.lstat(folder)
    except OSError:
        if not leftovers:
            raise EnvError("there is no environment of that name here") from None
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise EnvError("that is not a plain environment folder: nothing was removed")
        sc = _read_sidecar_light(folder)
        if not (isinstance(sc, dict) and sc.get("archive") == archive and sc.get("kind") == KIND):
            raise EnvError("that folder is not the custodian environment of that archive: nothing was removed")
    for p in leftovers:                    # an interrupted create's or restore's `.<archive>.partial-*` folder (it may hold a key)
        lst = os.lstat(p)
        if stat.S_ISDIR(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
            shutil.rmtree(p)
        else:
            os.unlink(p)                   # a link or a file under that name: the name itself goes, nothing is followed
    if st is not None:
        shutil.rmtree(folder)
    if os.path.lexists(folder) or any(os.path.lexists(p) for p in leftovers):
        raise EnvError("the environment could not be removed completely")
    return folder


# ── CLI: python -m arann.custenv list|check|restore|delete ───────────────────────────────────────────────────

def main(argv: Optional[list] = None) -> int:
    import argparse
    import getpass
    ap = argparse.ArgumentParser(prog="python -m arann.custenv", description="custodian environments on this machine (preset 2)")
    ap.add_argument("--home", help=f"the environments' home (default ${HOME_ENV} or ~/mnem-archives)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    c = sub.add_parser("check")
    c.add_argument("archive", nargs="?")
    r = sub.add_parser("restore")
    r.add_argument("package")
    d = sub.add_parser("delete")
    d.add_argument("archive")
    d.add_argument("--confirm", default="", help="the archive's name again")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "list":
            rows = listing(a.home)
            print(json.dumps(rows, indent=2) if rows else "no environments here")
            return 0
        if a.cmd == "check":
            rep = check(resolve(a.archive, a.home), a.archive)
            print(("ok" if rep.ok else "REFUSED: " + "; ".join(rep.problems)) + "".join(f"\nnote: {w}" for w in rep.warnings))
            return 0 if rep.ok else 1
        if a.cmd == "restore":
            if not sys.stdin.isatty():
                print("restore asks for the package passphrase on your own screen: run it in a terminal")
                return 1
            out = restore(a.package, getpass.getpass("package passphrase: "), home=a.home)
            print(json.dumps(out, indent=2))
            return 0
        print("removed " + delete(a.archive, home=a.home, confirm=a.confirm))
        return 0
    except EnvError as e:
        print(f"REFUSED: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
