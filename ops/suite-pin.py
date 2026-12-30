#!/usr/bin/env python3
"""ops/suite-pin.py — the suite pin: one release names every piece an Archivist installs (S6 U1,
docs/selfhost-mnem-cloud-plan.md §7).

A release of the Archivist is the whole installation, not just its code. The nightly (`ops/codebook-nightly.py`)
writes, for each release, a `release.json` (schema `mnem-suite/v1`):

    {"schema": "mnem-suite/v1", "product": "mnem-archivist", "version": "0.4.0", "commit": "<sha>",
     "created_at": "…", "breaking": false, "chain_write": false, "migrations": ["v0.4.0/01-move-x"],
     "sources": {
        "archivist": {"repo": "mnem-archivist", "commit": "<sha>"},
        "console":   {"repo": "mnem-cloud", "url": "…", "commit": "<sha>"},       # when the nightly knows it
        "binary:metarium-node": {"version": "0.4.0", "platforms": {"linux-x86_64": {"asset": "…", "sha256": "…",
                                                                                   "bin_sha256": "…"}}},
        "binary:mnem-media-server": {…, "required": true}                        # only when a commit says so
     },
     "services": {"index": "archivist", "auth": "console", "chain": "binary:metarium-node", …}}

and, for a person who runs the DOWNLOADED zip (no git, no tags to read):

     "line": "nightly",
     "download": {"name": "archivist-0.4.0.zip", "size": 14166987, "sha256": "<sha256 of the zip>"},
     "metarium": {"commit": "<the Metarium commit this release builds its chain node from>"},
     "history": {"complete": false, "releases": [{"version": "0.3.0", "commit": "<sha>", "breaking": false,
                 "chain_write": false, "migrations": [], "sources": {…}, "metarium": {…}}, …]}}

`download` is the ONLY thing that makes a zip trustworthy: arann (services/arann/arann/zipinstall.py) opens a
downloaded zip only when its size and sha256 are the ones a verified pin names. `history` is what the tags are to a
clone: the releases before this one, newest first, so an update that crosses several sees every breaking change. A
reader never takes `complete` at its word: it wants a row for the version it runs, or an older one.

A binary marked `required` is one this release's code cannot do without (a commit line `PROGRAM-REQUIRED: <name>`). A
downloaded copy cannot fetch a program: without the mark it updates the rest and keeps the program it runs, with the mark it
refuses the release. Never the chain's node: that is the chain's own step.

`services` says which source each installable service deploys from, so an installation (`installed.json`, U2)
knows which of its services a release moves. A source that is absent from a release (no binary built that night)
means "unchanged by this release", never "remove".

THE SIGNATURE. The pin is signed Ed25519 over its canonical JSON (sorted keys, no spaces, UTF-8) by the nightly's
key: a keychain item on the nightly's machine that the PERSON makes (`keygen`, which prints only the public half);
nothing else reads it. Its public half is pinned in `ops/release-pins.json`, so a clone checks the pin it received
against the key its own code names. The signed envelope rides in the release's ANNOTATED TAG MESSAGE, between
BEGIN/END lines (so a private clone reads it offline after `git fetch --tags`), and as the `release.json` asset.

    ops/suite-pin.py show TAG [--repo DIR] [--json]   the pin in a release tag, and whether its signature checks
    ops/suite-pin.py verify FILE                      check a release.json envelope against ops/release-pins.json
    ops/suite-pin.py keygen                           make the nightly's signing key in the keychain (the person's step)

The keychain item is readable by /usr/bin/security without a prompt (the nightly runs unattended at night): any process
running as the person can read it, as with the Reading Room nightly's download key.

Signing and verifying need the `cryptography` package (arann's venv has it); reading a pin needs nothing beyond the
standard library.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = "mnem-suite/v1"
PINS = ROOT / "ops" / "release-pins.json"
BEGIN = "-----BEGIN MNEM SUITE PIN-----"
END = "-----END MNEM SUITE PIN-----"
KEYCHAIN_SERVICE = "com.mnem.archivist-nightly"
KEYCHAIN_ACCOUNT = "suite-pin"

#: every service an Archivist installs, and the source it deploys from (the release adds binaries when it has them)
SERVICES = {
    # arann's local services (services/arann/arann/local.yaml) and the archive half on GCP (arann apply)
    "object-store": "archivist", "datastore": "archivist", "index": "archivist", "intake": "archivist",
    "toolbox": "archivist", "door": "archivist", "processor": "archivist", "ticker": "archivist",
    "watcher": "archivist",
    "chain": "binary:metarium-node", "media": "binary:mnem-media-server",
    # the console half (mnem-cloud ops/selfhost/deploy.py)
    "auth": "console", "console": "console", "custodian-session": "console", "selfhost-toolbox": "console",
    "selfhost-keeper": "console",
}

#: a commit line that says the release writes to a chain when applied (a migration that signs, say). Like BREAKING,
#: it can sit in any commit of the range; `auto_update` never applies such a release.
_CHAIN_LINE_RE = re.compile(r"^\s*CHAIN-WRITE:\s*(.+)$", re.MULTILINE)

#: a commit line that says the release's code needs the new build of one of its programs (a name as in `binary:<name>`)
_PROGRAM_LINE_RE = re.compile(r"^PROGRAM-REQUIRED:[ \t]*(\S+)", re.MULTILINE)

#: by absolute path: a `security` earlier on PATH (a folder repo code could write) would be handed the key
SECURITY = "/usr/bin/security"


class PinError(RuntimeError):
    pass


def canonical(pin: dict) -> bytes:
    return json.dumps(pin, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def key_id(public_raw: bytes) -> str:
    """A lookup handle (64 bits), never the identity: the pinned PUBLIC key is what the signature is checked with."""
    return hashlib.sha256(public_raw).hexdigest()[:16]


def _git(repo: Path, *args: str, env: Optional[dict] = None) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    if p.returncode != 0:
        raise PinError(f"git {' '.join(args[:3])}: {(p.stderr or p.stdout).strip()[-300:]}")
    return p.stdout.strip()


def migrations_at(repo: Path, sha: str, version: str) -> list[str]:
    """The migration steps this release ships for its own version (`ops/migrations/v<version>/`)."""
    d = f"ops/migrations/v{version}"
    out = subprocess.run(["git", "-C", str(repo), "ls-tree", "--name-only", f"{sha}:{d}"], capture_output=True,
                         text=True)
    if out.returncode != 0:
        return []
    return [f"v{version}/{n}" for n in sorted(out.stdout.split())
            if n and not n.startswith(".") and not n.upper().startswith("README")]


def chain_writes(repo: Path, since: Optional[str], sha: str) -> list[str]:
    return _said(repo, since, sha, _CHAIN_LINE_RE)


def required(binaries: dict, repo: Path, since: Optional[str], sha: str) -> dict:
    """`binaries`, with the ones a commit since the last release calls required marked so."""
    out = {k: dict(v) for k, v in binaries.items()}
    for name in _said(repo, since, sha, _PROGRAM_LINE_RE):
        if name == "metarium-node":
            raise PinError("PROGRAM-REQUIRED: metarium-node: an update never moves the chain's node; it is the chain's own step")
        if f"binary:{name}" not in out:
            raise PinError(f"PROGRAM-REQUIRED: {name}: this release has no build of it")
        out[f"binary:{name}"]["required"] = True
    return out


def _said(repo: Path, since: Optional[str], sha: str, what: re.Pattern) -> list[str]:
    rng = f"{since}..{sha}" if since else sha
    raw = _git(repo, "log", "--format=%B%x1e", rng)
    found: list[str] = []
    for body in raw.split("\x1e"):
        for line in what.findall(body):
            if line.strip() not in found:
                found.append(line.strip())
    return found


def console_commit(url: str, ref: str = "main", env: Optional[dict] = None) -> str:
    """The console's commit at release time: `git ls-remote` of mnem-cloud's main (read only)."""
    p = subprocess.run(["git", "ls-remote", url, f"refs/heads/{ref}"], capture_output=True, text=True, env=env,
                       timeout=300)
    line = p.stdout.strip().splitlines()[0] if p.returncode == 0 and p.stdout.strip() else ""
    if not re.fullmatch(r"[0-9a-f]{40}\trefs/heads/\S+", line):
        raise PinError(f"could not read {ref} of the console's repo: {(p.stderr or p.stdout).strip()[-200:]}")
    return line.split("\t")[0]


#: platform words normalised to arann's own (`manifest.host_platform`): what a deployment looks itself up by
PLATFORM_WORDS = {"amd64": "x86_64", "aarch64": "arm64"}


def platform_name(plat: str) -> str:
    os_, _, machine = plat.partition("-")
    return f"{os_}-{PLATFORM_WORDS.get(machine, machine)}"


def tar_member_sha(path: Path) -> str:
    """sha256 of the one regular file inside a .tar.gz asset: the binary a deployment will run and record."""
    import tarfile
    with tarfile.open(path, "r:gz") as t:
        files = [m for m in t.getmembers() if m.isfile()]
        if len(files) != 1:
            raise PinError(f"{path.name}: a binary asset must hold exactly one file (it holds {len(files)})")
        return hashlib.sha256(t.extractfile(files[0]).read()).hexdigest()


def binaries_from(out_dir: Path, version: str) -> dict:
    """`binary:<name>` sources from what the build left in the release's asset folder: each
    `<name>-<version>-<platform>[.tar.gz]` with a `.sha256` beside it (U5). `sha256` is the asset's (what is
    downloaded), `bin_sha256` the binary's own (what runs, and what installed.json records); for a raw binary they
    are the same. Platforms are named as arann names them (linux-x86_64, darwin-arm64)."""
    found: dict = {}
    pat = re.compile(rf"^(?P<name>[a-z][a-z0-9-]*)-{re.escape(version)}-(?P<plat>[a-z0-9]+-[a-z0-9_]+)"
                     r"(?P<ext>\.tar\.gz|)$")
    for f in sorted(out_dir.iterdir()) if out_dir.is_dir() else []:
        m = pat.match(f.name)
        if not m or not f.is_file():
            continue
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        side = f.with_name(f.name + ".sha256")
        if side.exists() and side.read_text().split()[0] != digest:
            raise PinError(f"{f.name}: its .sha256 does not match the file")
        src = found.setdefault(f"binary:{m.group('name')}", {"version": version, "platforms": {}})
        src["platforms"][platform_name(m.group("plat"))] = {
            "asset": f.name, "sha256": digest,
            "bin_sha256": tar_member_sha(f) if m.group("ext") else digest}
    return found


DOWNLOAD_NAME = "archivist-{version}.zip"
#: how many earlier releases a pin describes. An older copy still updates, but by the person's hand: what lies between
#: is not described, so it is treated as breaking (`arann.upgrade`)
HISTORY_MAX = 60
#: what the first nightly tags (ops/version.py)
FIRST_RELEASE = (0, 1, 0)


def download_from(out_dir: Path, version: str) -> Optional[dict]:
    """The `download` block for the release zip the build left in `out_dir` (ops/release-zip.py), or None: these exact
    bytes are what the public feed must serve under this name."""
    f = out_dir / DOWNLOAD_NAME.format(version=version)
    if not f.is_file() or f.is_symlink():
        return None
    data = f.read_bytes()
    return {"name": f.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def prints_from(out_dir: Path, version: str) -> dict:
    """Each service's fingerprint in the release zip (ops/_service_prints.py `of_zip`), or {} without one. The rule is the
    release's own, read as data: none of the release's code runs beside the signing key."""
    f = out_dir / DOWNLOAD_NAME.format(version=version)
    if not f.is_file() or f.is_symlink():
        return {}
    import importlib.util
    spec = importlib.util.spec_from_file_location("mnem_ops_service_prints", Path(__file__).resolve().parent / "_service_prints.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    try:
        return mod.of_zip(f)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise PinError(f"the services' fingerprints cannot be worked out from {f.name} ({e})") from None


def kit_commit(out_dir: Path, version: str) -> Optional[str]:
    """The mnem-cloud commit of the console kit inside the release zip (KIT.json's `source_commit`), or None."""
    import zipfile
    f = out_dir / DOWNLOAD_NAME.format(version=version)
    if not f.is_file():
        return None
    try:
        with zipfile.ZipFile(f) as z:
            name = f"archivist-{version}/services/_cloudkit/KIT.json"
            if name not in z.namelist():
                return None
            commit = json.loads(z.read(name))["source_commit"]
    except (zipfile.BadZipFile, ValueError, KeyError, TypeError) as e:
        raise PinError(f"{f.name}: its console kit cannot be read ({type(e).__name__})") from None
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise PinError(f"{f.name}: its console kit names no commit")
    return commit


def metarium_in(manifest_text: str) -> Optional[str]:
    """The Metarium commit in arann's deployment template (local.yaml: toolchain `metarium-node`, `version`)."""
    m = re.search(r"^([ \t]*)metarium-node:[ \t]*\n((?:\1[ \t]+.*\n|[ \t]*\n)*)", manifest_text + "\n", re.MULTILINE)
    v = re.search(r"^[ \t]+version:[ \t]*([0-9a-f]{40})[ \t]*$", m.group(2), re.MULTILINE) if m else None
    return v.group(1) if v else None


def metarium_at(repo: Path, sha: str) -> Optional[str]:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:services/arann/arann/local.yaml"], capture_output=True,
                       text=True)
    return metarium_in(p.stdout) if p.returncode == 0 else None


def history(repo: Path, version: str, sha: str, pins: Optional[list] = None) -> dict:
    """The releases before `version` that `sha` contains, newest first, from their tags here. A release whose tag holds
    no pin that verifies is described by what is certain (its version and commit) and marked breaking and
    chain-writing: unknown is never "safe". `complete` is said only when every earlier release tag here is in `sha` and
    listed, and with no tag at all only for the first release: a clone that has no tags has not seen them."""
    V = _version()
    tags = [(v, t) for v, t in V.release_tags(repo, merged_into=sha) if v < V.parse(version)]
    known = [(v, t) for v, t in V.release_tags(repo) if v < V.parse(version)]
    complete = len(tags) <= HISTORY_MAX and tags == known and (bool(tags) or V.parse(version) == FIRST_RELEASE)
    rows = []
    for v, tag in reversed(tags[-HISTORY_MAX:]):
        commit = _git(repo, "rev-parse", f"{tag}^{{commit}}")
        env = from_tag(repo, tag)
        ok = bool(env) and verify(env, pins, tag_version=V.fmt(v), tag_commit=commit)[0]
        pin = env["pin"] if ok else {"breaking": True, "chain_write": True}
        met = metarium_at(repo, commit)
        rows.append({"version": V.fmt(v), "commit": commit, "breaking": bool(pin.get("breaking")),
                     "chain_write": bool(pin.get("chain_write")), "migrations": list(pin.get("migrations") or []),
                     "sources": pin.get("sources") or {}, **({"metarium": {"commit": met}} if met else {})})
    return {"complete": complete, "releases": rows}


def build(*, product: str, version: str, commit: str, breaking: bool, chain_write: list,
          migrations: list, console: Optional[dict] = None, binaries: Optional[dict] = None,
          when: Optional[datetime] = None, repo: Optional[str] = None, line: Optional[str] = None,
          download: Optional[dict] = None, metarium: Optional[str] = None, history: Optional[dict] = None,
          prints: Optional[dict] = None) -> dict:
    sources: dict = {"archivist": {"repo": product, "commit": commit}}
    if console:
        sources["console"] = console
    sources.update(binaries or {})
    return {
        "schema": SCHEMA, "product": product, "version": version, "commit": commit,
        **({"repo": repo} if repo else {}),               # owner/name on GitHub: where the binaries are downloaded
        "created_at": (when or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "breaking": bool(breaking), "chain_write": bool(chain_write), "chain_writes": list(chain_write),
        "migrations": list(migrations), "sources": sources, "services": dict(SERVICES),
        **({"line": line} if line else {}), **({"download": download} if download else {}),
        **({"metarium": {"commit": metarium}} if metarium else {}), **({"history": history} if history else {}),
        **({"prints": prints} if prints else {}),          # {service: fingerprint}: which services this release changes
    }


# ---- signing ----------------------------------------------------------------------------------------------

def _ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        raise PinError("the cryptography package is needed to sign or verify a suite pin (run with arann's venv: "
                       "services/arann/.venv/bin/python)") from None
    return ed25519, serialization


def _raw_public(pub) -> bytes:
    _, ser = _ed25519()
    return pub.public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)


def sign(pin: dict, seed: bytes) -> dict:
    """The envelope: the pin and its Ed25519 signature. `seed` is the 32-byte private key (never stored here)."""
    ed, _ = _ed25519()
    priv = ed.Ed25519PrivateKey.from_private_bytes(seed)
    pub = _raw_public(priv.public_key())
    return {"pin": pin, "sig": {"alg": "ed25519", "key_id": key_id(pub),
                                "value": base64.b64encode(priv.sign(canonical(pin))).decode()}}


def unsigned(pin: dict) -> dict:
    return {"pin": pin, "sig": None}


def load_pins(path: Path = PINS) -> list[dict]:
    try:
        return list(json.loads(path.read_text()).get("keys", []))
    except FileNotFoundError:
        return []


def _b64(value: str) -> bytes:
    return base64.b64decode("".join(value.split()), validate=True)


def verify(env: dict, pins: Optional[list] = None, *, tag_version: Optional[str] = None,
           tag_commit: Optional[str] = None, product: Optional[str] = None) -> tuple[bool, str]:
    """(signed and valid, why). A pin is trusted only under a key in ops/release-pins.json, and, given the tag it
    came in (`tag_version`, `tag_commit`, `product`), only when it names THAT release: a genuinely signed pin of
    another release copied into a new tag's message is not this release's pin."""
    if not isinstance(env, dict) or not isinstance(env.get("pin"), dict):
        return False, "not a suite pin envelope"
    pin = env["pin"]
    if pin.get("schema") != SCHEMA:
        return False, f"unknown schema {pin.get('schema')!r}"
    if tag_version is not None and pin.get("version") != tag_version:
        return False, f"the pin is for version {pin.get('version')!r}, not this release ({tag_version})"
    if tag_commit is not None and pin.get("commit") != tag_commit:
        return False, f"the pin is for commit {str(pin.get('commit'))[:12]}, not this release's {tag_commit[:12]}"
    if product is not None and pin.get("product") != product:
        return False, f"the pin is for {pin.get('product')!r}, not {product}"
    sig = env.get("sig")
    if not sig:
        return False, "unsigned"
    if not isinstance(sig, dict) or not isinstance(sig.get("key_id"), str) or not isinstance(sig.get("value"), str):
        return False, "a malformed signature"
    if sig.get("alg") != "ed25519":
        return False, f"unknown signature algorithm {sig.get('alg')!r}"
    keys = {k["key_id"]: k for k in (pins if pins is not None else load_pins())
            if isinstance(k, dict) and isinstance(k.get("key_id"), str)}
    k = keys.get(sig["key_id"])
    if not k:
        return False, f"signed by key {sig.get('key_id')}, which ops/release-pins.json does not pin"
    ed, _ = _ed25519()
    try:
        raw = _b64(k["public"])
    except (ValueError, TypeError):
        return False, f"ops/release-pins.json: key {k['key_id']} has a malformed public half"
    if key_id(raw) != k["key_id"]:
        return False, f"ops/release-pins.json: key {k['key_id']} does not match its public half"
    try:
        ed.Ed25519PublicKey.from_public_bytes(raw).verify(_b64(sig["value"]), canonical(pin))
    except Exception:  # noqa: BLE001 — InvalidSignature, a malformed value: either way it does not check
        return False, "the signature does not match the pin"
    return True, f"signed by {k.get('name', k['key_id'])}"


def keychain_seed() -> bytes:  # pragma: no cover — macOS keychain
    p = subprocess.run([SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise PinError(f"no signing key in the keychain ({KEYCHAIN_SERVICE}); the person makes it with "
                       "`ops/suite-pin.py keygen`")
    seed = _b64(p.stdout.strip())
    if len(seed) != 32:
        raise PinError("the keychain's signing key is not a 32-byte Ed25519 seed")
    return seed


def keygen() -> dict:  # pragma: no cover — macOS keychain; the person's step
    if subprocess.run([SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT],
                      capture_output=True).returncode == 0:
        raise PinError(f"a signing key already exists ({KEYCHAIN_SERVICE}); it is never replaced from here")
    ed, _ = _ed25519()
    seed = os.urandom(32)
    pub = _raw_public(ed.Ed25519PrivateKey.from_private_bytes(seed).public_key())
    # the seed reaches `security` on its stdin (`security -i`, as the Reading Room's nightly keygen), never in argv
    p = subprocess.run([SECURITY, "-i"], capture_output=True, text=True,
                       input=(f"add-generic-password -s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT} -T /usr/bin/security "
                              f"-w {base64.b64encode(seed).decode()}\n"))
    seed = b""
    if p.returncode != 0:          # its stderr could echo the line it was given, which holds the seed: never shown
        raise PinError(f"security add-generic-password failed (exit {p.returncode}); nothing was pinned")
    return {"name": "archivist-nightly", "key_id": key_id(pub), "public": base64.b64encode(pub).decode()}


# ---- the tag message --------------------------------------------------------------------------------------

def embed(message: str, env: dict) -> str:
    body = base64.b64encode(json.dumps(env, sort_keys=True).encode()).decode()
    return message.rstrip("\n") + "\n\n" + BEGIN + "\n" + "\n".join(textwrap.wrap(body, 76)) + "\n" + END + "\n"


def extract(message: str) -> Optional[dict]:
    """The envelope a tag message carries, or None (a release cut before U1 has none, or a block that is not one).
    Exactly one block: a message with two is ambiguous and carries none."""
    if message.count(BEGIN) != 1:
        return None
    try:
        body = message.split(BEGIN, 1)[1].split(END, 1)[0]
        env = json.loads(_b64(body))
    except (ValueError, IndexError):
        return None
    return env if isinstance(env, dict) and isinstance(env.get("pin"), dict) else None


def strip(message: str) -> str:
    """The tag message without its pin block (for showing the notes)."""
    while BEGIN in message:
        head, rest = message.split(BEGIN, 1)
        message = head.rstrip("\n") + "\n" + (rest.split(END, 1)[1] if END in rest else "")
    return message.rstrip("\n") + "\n"


def from_tag(repo: Path, tag: str) -> Optional[dict]:
    return extract(_git(repo, "tag", "--list", "--format=%(contents)", tag))


def _source_view(v) -> object:
    if not isinstance(v, dict):
        return str(v)[:80]
    if isinstance(v.get("commit"), str):
        return v["commit"]
    plats = v.get("platforms")
    return {str(p): (d.get("sha256") if isinstance(d, dict) else None) for p, d in plats.items()} \
        if isinstance(plats, dict) else None


def summary(env: Optional[dict], pins: Optional[list] = None, **tag) -> Optional[dict]:
    """What a checker shows: the pin's sources, and whether its signature checks for this tag (`tag_version`,
    `tag_commit`, `product`), or why not. Never raises on a pin someone crafted."""
    if not isinstance(env, dict) or not isinstance(env.get("pin"), dict):
        return None
    try:
        ok, why = verify(env, pins, **tag)
    except PinError as e:
        ok, why = False, f"not checked: {e}"
    except Exception as e:  # noqa: BLE001 — a crafted pin must never stop a check
        ok, why = False, f"unreadable pin ({type(e).__name__})"
    pin = env["pin"]
    sources = pin.get("sources") if isinstance(pin.get("sources"), dict) else {}
    return {"version": pin.get("version"), "signed": ok, "signature": why, "breaking": pin.get("breaking"),
            "chain_write": pin.get("chain_write"), "migrations": pin.get("migrations", []),
            "sources": {str(k): _source_view(v) for k, v in sources.items()}}


def _version():
    if "mnem_ops_version" in sys.modules:
        return sys.modules["mnem_ops_version"]
    import importlib.util
    spec = importlib.util.spec_from_file_location("mnem_ops_version", Path(__file__).with_name("version.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mnem_ops_version"] = mod
    spec.loader.exec_module(mod)
    return mod


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show")
    s.add_argument("tag")
    s.add_argument("--repo", type=Path, default=ROOT)
    s.add_argument("--json", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("file", type=Path)
    sub.add_parser("keygen")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "show":
            env = from_tag(a.repo, a.tag)
            if not env:
                print(f"{a.tag} carries no suite pin (cut before U1, or not a release)")
                return 1
            V = _version()
            out = summary(env, tag_version=V.fmt(V.parse(a.tag)),
                          tag_commit=_git(a.repo, "rev-parse", f"{a.tag}^{{commit}}"))
            print(json.dumps(out if not a.json else env, indent=2))
            return 0 if out["signed"] else 1
        if a.cmd == "verify":
            ok, why = verify(json.loads(a.file.read_text()))
            print(("ok: " if ok else "NOT VERIFIED: ") + why)
            return 0 if ok else 1
        if a.cmd == "keygen":  # pragma: no cover
            k = keygen()
            print("made the nightly's signing key in the keychain. Pin its PUBLIC half in ops/release-pins.json "
                  "(a PR), then set \"sign\": true in the nightly's config:\n" + json.dumps(k, indent=2))
            print("note: the item lets /usr/bin/security read it without a prompt (the nightly runs unattended), so "
                  "any process running as you can read it too; keep this machine's account to yourself")
            return 0
    except (PinError, ValueError) as e:      # ValueError: a tag name that is not a version (version.parse)
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
