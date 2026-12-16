"""The tenant-kind environment: its `environment.json` sidecar and a STAT-ONLY check (SA4).

A tenant archive's environment on this machine is a folder (`~/mnem-archives/<archive>/`, mode 0700) holding a plain
`vault/` and one NON-SECRET sidecar, `environment.json`, which the Reading Room reads too (room row E1). This module
holds the sidecar's schema and the check that a scheduled run must pass before it does anything.

THE SIDECAR is ONE schema shared with the Reading Room (room row E1, `readingroom/environment_sidecar.py`), with the room's
as the base. Exactly these fields (anything else is refused; a field NAME that says "key" or a VALUE that is key-shaped is
refused loudly, without echoing it or an unknown field's name; every field is a single value, never an object or list):

  common    schema ("mnem.tenant-environment/1": the file name `environment.json` is shared by three schemas, told apart by
            this string), kind (agent|person|tenant|custodian-env; THIS check requires `tenant`), address
            (public ss58), archive, folder, last_seen (`2026-12-14T08:00:00Z` or null), package_fingerprint (64 lowercase
            hex, what `sealed_package.peek_header(...)["package_fingerprint"]` returns, or null while no package is sealed:
            a warning, not a refusal); optional: port (1..65535), package (the sealed package's file name: no `/`, no `..`, no leading dot)
  tenant    tenant_url (https, required), principal_book (a book id, or null), genesis (0x + 64 hex, or null)

The tenant check is stricter than the room's on archive (`^[a-z][a-z0-9-]{1,38}[a-z0-9]$`) and folder (absolute, no `..`,
and the folder this sidecar sits in): a superset of the room's rules.

THE CHECK reads `environment.json` (public by construction; opened without following a link, refused if it has more than one
hard link, so it cannot be a key file under another name) and otherwise only `lstat`s: the folder is 0700 and ours, no
symlink anywhere, every file under `vault/` is 0600 (owner-only) with one link, the sidecar holds no key material, the URL is https, the
fingerprint field is present, and the sidecar names THIS archive and THIS folder. It never opens a file in `vault/`: a
key is not read, printed or copied here. `require_ok` raises, so a run refuses on any mismatch.
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit

SCHEMA = "mnem.tenant-environment/1"
KIND = "tenant"
#: the kinds the Reading Room's sidecar (room row E1, `readingroom/environment_sidecar.py`) knows; THIS check accepts `tenant`
KINDS = ("agent", "person", "tenant", "custodian-env")
SIDECAR = "environment.json"
VAULT = "vault"
MAX_SIDECAR_BYTES = 16 * 1024
#: ONE schema shared with the Reading Room's sidecar. Common fields (as the room's): the first seven are required,
#: `port` and `package` (the sealed package's file name beside it) are optional. Tenant-only fields: `tenant_url`
#: (required for kind tenant), `principal_book` and `genesis` (optional).
COMMON_REQUIRED = ("schema", "kind", "address", "archive", "folder", "last_seen", "package_fingerprint")
COMMON_OPTIONAL = ("port", "package")
TENANT_REQUIRED = ("tenant_url",)
TENANT_OPTIONAL = ("principal_book", "genesis")
REQUIRED = COMMON_REQUIRED + TENANT_REQUIRED
FIELDS = COMMON_REQUIRED + COMMON_OPTIONAL + TENANT_REQUIRED + TENANT_OPTIONAL
#: the CUSTODIAN environment (preset 2, rows E2/E3): the room's `mnem.environment/1`, kind `custodian-env`: the common fields
#: and `principal_book` and `genesis`, never `tenant_url`. `_SPEC` maps a kind to (schema, required, allowed fields).
CUSTODIAN_SCHEMA = "mnem.environment/1"
CUSTODIAN_KIND = "custodian-env"
_SPEC = {KIND: (SCHEMA, REQUIRED, FIELDS),
         CUSTODIAN_KIND: (CUSTODIAN_SCHEMA, COMMON_REQUIRED,
                          COMMON_REQUIRED + COMMON_OPTIONAL + TENANT_OPTIONAL)}
#: fields whose VALUE is public by shape and is not scanned for key material (a 64-hex fingerprint looks like a hex seed)
_VALUE_EXEMPT = ("package_fingerprint", "genesis")

ARCHIVE_RE = re.compile(r"[a-z][a-z0-9-]{1,38}[a-z0-9]")
_SS58 = re.compile(r"[1-9A-HJ-NP-Za-km-z]{46,48}")
_FP = re.compile(r"[0-9a-f]{64}")
_GENESIS = re.compile(r"0x[0-9a-f]{64}")
_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
_BOOK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_PKG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_B64_32 = re.compile(r"[A-Za-z0-9+/]{43}=?|[A-Za-z0-9_-]{43}")
#: a field NAME that says it holds a key, whatever it is nested under (the room's list, plus `private`)
_KEYISH = re.compile(r"key|seed|mnemonic|secret|token|passw|phrase|words|grant|credential|private", re.I)


class EnvCheckError(RuntimeError):
    """A run is refused. The message names what is wrong, never a value that could be a key."""


@dataclass
class Report:
    folder: str
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    sidecar: Optional[dict] = None

    @property
    def ok(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict:
        return {"folder": self.folder, "ok": self.ok, "problems": list(self.problems), "warnings": list(self.warnings)}


def valid_archive(name: object) -> bool:
    return isinstance(name, str) and ARCHIVE_RE.fullmatch(name) is not None


# ── the sidecar ──────────────────────────────────────────────────────────────────────────────────────────────

def key_shaped(text: str) -> bool:
    """True when `text` could be key material: 32 bytes as hex or base64, or a recovery phrase (12 or more short lowercase words)."""
    t = text.strip()
    if _HEX64.search(t) or _B64_32.fullmatch(t):
        return True
    words = t.split()
    return len(words) >= 12 and all(re.fullmatch(r"[a-z]{3,8}", w) for w in words)


KEY_PROBLEM = "the sidecar has key material (a sidecar holds NO key) at: "


class RepeatedField(ValueError):
    """A sidecar names one field twice: JSON would keep the last silently, so it is refused (never naming the field)."""


def no_repeated_fields(pairs: list) -> dict:
    """`json.loads(..., object_pairs_hook=no_repeated_fields)`: a field named twice is refused, not last-wins."""
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise RepeatedField("a field is named more than once")
        out[k] = v
    return out


def _scalar(v: Any) -> bool:
    return v is None or isinstance(v, (bool, int, float, str))


def _content_problems(sc: dict, fields: tuple = FIELDS) -> list:
    """Key material and shape-of-value problems, built so that NO problem text repeats a value or an unknown field's name
    (a planted name or value must not travel into a log): an unknown field is named by its position only."""
    out = []
    for i, (k, v) in enumerate(sc.items()):
        known = isinstance(k, str) and k in fields
        label = k if known else f"field #{i}"
        if not known:
            if not isinstance(k, str) or _KEYISH.search(k):
                out.append(KEY_PROBLEM + label + " (its name)")
            else:
                out.append(f"unknown {label}")
        if not _scalar(v):
            out.append(f"{label} must be a single value (text, number or null), never an object or a list")
        elif isinstance(v, str) and k not in _VALUE_EXEMPT and key_shaped(v):
            out.append(KEY_PROBLEM + label + " (its value)")
    return out


def validate_sidecar(sc: object, kind: str = KIND) -> list:
    """The problems with a parsed sidecar (empty when it is sound). Pure: no file is touched. `kind` is `tenant` (the
    default) or `custodian-env`."""
    if not isinstance(sc, dict):
        return ["environment.json is not a JSON object"]
    schema, required, fields = _SPEC[kind]
    p = _content_problems(sc, fields)
    for f in required:
        if f not in sc:
            p.append(f"missing field {f!r}")
    if "schema" in sc and sc["schema"] != schema:
        p.append(f"schema must be {schema!r}")
    if "kind" in sc and sc["kind"] != kind:
        p.append(f"kind must be {kind!r} (this check is for a {kind} environment)")
    if "address" in sc and not (isinstance(sc["address"], str) and _SS58.fullmatch(sc["address"])):
        p.append("address is not a public ss58 address")
    if "archive" in sc and not valid_archive(sc["archive"]):
        p.append("archive is not a valid archive name")
    f = sc.get("folder")
    if "folder" in sc and not (isinstance(f, str) and os.path.isabs(f) and "\x00" not in f and ".." not in f.split(os.sep)):
        p.append("folder must be an absolute path with no '..'")
    if "port" in sc and not (type(sc["port"]) is int and 1 <= sc["port"] <= 65535):
        p.append("port is not a port (1..65535)")
    if "package" in sc and not (isinstance(sc["package"], str) and _PKG.fullmatch(sc["package"])
                                and ".." not in sc["package"]):
        p.append("package must be a plain file name (no '/', no '..', no leading dot)")
    if "tenant_url" in sc:
        p.extend(_url_problems(sc["tenant_url"]))
    if "principal_book" in sc and sc["principal_book"] is not None and not (
            isinstance(sc["principal_book"], str) and _BOOK.fullmatch(sc["principal_book"])):
        p.append("principal_book must be a book id (letters, digits, . _ : / -) or null")
    if "genesis" in sc and sc["genesis"] is not None and not (
            isinstance(sc["genesis"], str) and _GENESIS.fullmatch(sc["genesis"])):
        p.append("genesis must be 0x and 64 lowercase hex, or null")
    if "last_seen" in sc and sc["last_seen"] is not None and not (
            isinstance(sc["last_seen"], str) and _ISO.fullmatch(sc["last_seen"])):
        p.append("last_seen must look like 2026-12-14T08:00:00Z, or be null")
    fp = sc.get("package_fingerprint")
    if "package_fingerprint" in sc and fp is not None and not (isinstance(fp, str) and _FP.fullmatch(fp)):
        p.append("package_fingerprint must be 64 lowercase hex, or null")
    return p


def _url_problems(url: object) -> list:
    if not isinstance(url, str):
        return ["tenant_url must be a string"]
    try:
        u = urlsplit(url)
    except ValueError:
        return ["tenant_url does not parse"]
    if u.scheme != "https":
        return ["tenant_url must be https"]
    if not u.hostname:
        return ["tenant_url has no host"]
    if "@" in u.netloc:
        return ["tenant_url must not carry a user or password"]
    if u.query or u.fragment:
        return ["tenant_url must not carry a query or fragment"]
    return []


# ── the stat-only check ──────────────────────────────────────────────────────────────────────────────────────

def _mode(st: os.stat_result) -> int:
    return stat.S_IMODE(st.st_mode)


def check(folder: str, archive: Optional[str] = None, *, package_fingerprint: Optional[str] = None,
          require_vault_file: Optional[str] = None, kind: str = KIND, name_files: bool = True) -> Report:
    """Check the environment at `folder`. Reads `environment.json` and `lstat`s; never opens a vault file.

    `archive`: the archive this run is FOR; the sidecar must name the same one. `package_fingerprint`: what a backup
    package's header says (`peek_header`), compared with the sidecar's (a swapped sidecar is noticed).
    `require_vault_file`: a name that must exist directly under `vault/` (present and 0600), checked by stat."""
    rep = Report(folder=str(folder))
    P = rep.problems
    folder = os.path.abspath(os.path.expanduser(str(folder)))
    try:
        st = os.lstat(folder)
    except OSError:
        P.append("the environment folder does not exist")
        return rep
    if stat.S_ISLNK(st.st_mode):
        P.append("the environment folder is a symlink")
        return rep
    if not stat.S_ISDIR(st.st_mode):
        P.append("the environment folder is not a folder")
        return rep
    if st.st_uid != os.geteuid():
        P.append("the environment folder is not owned by this user")
    if _mode(st) != 0o700:
        P.append(f"the environment folder is mode {_mode(st):04o}, not 0700")

    sc_path = os.path.join(folder, SIDECAR)
    try:
        sst = os.lstat(sc_path)
        if not stat.S_ISREG(sst.st_mode):
            P.append("environment.json is not a plain file")
        elif sst.st_nlink != 1:
            P.append("environment.json has more than one hard link (it may be a key file under another name)")
        elif _mode(sst) & 0o177:
            P.append(f"environment.json is mode {_mode(sst):04o}, not owner-only (0600)")
        elif sst.st_size > MAX_SIDECAR_BYTES:
            P.append("environment.json is too large")
        else:
            fd = os.open(sc_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)   # a FIFO swapped in never blocks the open
            with os.fdopen(fd, "rb") as f:
                fst = os.fstat(f.fileno())
                if fst.st_nlink != 1 or (fst.st_ino, fst.st_dev) != (sst.st_ino, sst.st_dev):
                    raise OSError("changed while opening")
                sc = json.loads(f.read(MAX_SIDECAR_BYTES + 1).decode("utf-8"), object_pairs_hook=no_repeated_fields)
            found = validate_sidecar(sc, kind)
            P.extend(found)
            if not found:                  # a sidecar with ANY problem (key material above all) is not handed on
                rep.sidecar = sc
    except FileNotFoundError:
        P.append("environment.json is missing")
    except RepeatedField:
        P.append("environment.json names a field more than once")
    except (OSError, ValueError, RecursionError):
        P.append("environment.json cannot be read as JSON")
    sc = rep.sidecar
    if isinstance(sc, dict):
        if archive is not None and sc.get("archive") != archive:
            P.append("the sidecar names a different archive than this run's")
        if isinstance(sc.get("folder"), str) and os.path.realpath(sc["folder"]) != os.path.realpath(folder):
            P.append("the sidecar names a different folder than this one")
        fp = sc.get("package_fingerprint")
        if "package_fingerprint" in sc and fp is None:
            rep.warnings.append("no backup package is recorded yet (package_fingerprint is null)")
        if package_fingerprint is not None and fp != package_fingerprint:
            P.append("the sidecar's package_fingerprint does not match the backup package's header")
    _check_vault(folder, P, require_vault_file, name_files)
    return rep


def _check_vault(folder: str, P: list, require: Optional[str], name_files: bool = True) -> None:
    vault = os.path.join(folder, VAULT)
    try:
        vst = os.lstat(vault)
    except OSError:
        P.append("vault/ is missing")
        return
    if not stat.S_ISDIR(vst.st_mode):                      # lstat: a symlink is not a folder
        P.append("vault/ is not a plain folder")
        return
    if vst.st_uid != os.geteuid() or _mode(vst) != 0o700:
        P.append(f"vault/ is mode {_mode(vst):04o}, not 0700 (or not ours)")
    walk: list = []                       # the problems of the entries inside vault/ (counted, not named, when name_files is False)
    for root, dirs, files in os.walk(vault, followlinks=False, onerror=lambda e: walk.append("vault/ cannot be listed")):
        for name in dirs + files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, folder) if name_files else "a vault entry"
            try:
                s = os.lstat(full)
            except OSError:
                walk.append(f"{rel} vanished during the check")
                continue
            if stat.S_ISLNK(s.st_mode):
                walk.append(f"{rel} is a symlink")
            elif stat.S_ISDIR(s.st_mode):
                if _mode(s) != 0o700:
                    walk.append(f"{rel}/ is mode {_mode(s):04o}, not 0700")
            elif not stat.S_ISREG(s.st_mode):
                walk.append(f"{rel} is not a plain file")
            elif _mode(s) != 0o600 or s.st_uid != os.geteuid():
                walk.append(f"{rel} is mode {_mode(s):04o}, not 0600 (or not ours)")
            elif s.st_nlink != 1:
                walk.append(f"{rel} has more than one hard link")
    if name_files:
        P.extend(walk)
    else:                                  # the room's rule: never name a key file; say how many instead
        for msg in dict.fromkeys(walk):
            n = walk.count(msg)
            P.append(msg if n == 1 else f"{msg} (x{n})")
    if require is not None:
        if os.sep in require or require in ("", ".", ".."):
            P.append("the required vault file name is not a plain name")
        elif not os.path.isfile(os.path.join(vault, require)) or os.path.islink(os.path.join(vault, require)):
            P.append(f"vault/{require} is missing")


def require_ok(folder: str, archive: str, **kw) -> dict:
    """The gate a run passes first. Returns the sidecar; raises `EnvCheckError` naming every problem. `archive` is required:
    a run for no named archive is refused."""
    if not valid_archive(archive):
        raise EnvCheckError("the archive must be named (a valid archive name)")
    rep = check(folder, archive, **kw)
    if not rep.ok:
        raise EnvCheckError("environment refused: " + "; ".join(rep.problems))
    return rep.sidecar


def main(argv: Optional[list] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m arann.tenantenv", description="stat-only check of a tenant environment")
    ap.add_argument("folder")
    ap.add_argument("--archive", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rep = check(a.folder, a.archive) if valid_archive(a.archive) else Report(a.folder, ["the archive must be named"])
    print(json.dumps(rep.as_dict(), indent=2) if a.json else
          ("ok" if rep.ok else "REFUSED: " + "; ".join(rep.problems)) + "".join(f"\nnote: {w}" for w in rep.warnings))
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
