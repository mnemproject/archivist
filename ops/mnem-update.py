#!/usr/bin/env python3
"""mnem-update — see a new release of mnem's code, and install it only after the operator says yes.

docs/code-distribution-build-plan.md D4. Two products, each installed from a get.mnem.com link:

    ~/Projects/.releases/<product>/<version>/    one folder per installed version (its own venvs)
    ~/Projects/<product>                         a SYMLINK to the current version
    ~/.mnem/code.json                            per product: deployment, the PINNED publisher, the code
                                                 channel, what is installed (and the previous version), the link

    mnem-update check [--product P]              chain read: has a release landed since mine? (no link needed)
    mnem-update install P --yes                  download, verify, set up, switch; keeps the previous version
    mnem-update rollback P --yes                 back to the previous version (local; refuses across a data_schema)
    mnem-update adopt …  --link-stdin            the FIRST install, from the prompt a link came with
    mnem-update link --product P --link-stdin    store a renewed link
    mnem-update status                           what is installed (links redacted)

WHAT IS VERIFIED BEFORE ANYTHING IS WRITTEN (install and adopt):
1. `latest.json`'s sr25519 signature, against the publisher address PINNED in code.json at first install
   (never the address the document names for itself), over every field but `signature`;
2. the version is strictly newer than the installed one, compared as (date, n) — going back is `rollback`;
3. the zip's SHA-256 and size against the signed `latest.json`;
4. THE CHAIN'S PROOF: the zip's kuri (`blake3://…`, recomputed from the bytes) equals the signed `kuri` and is
   an ARIKURI on the code channel the deployment advertises (`deployment.json` `code`), and the publisher
   still holds write there. With no public RPC an update refuses unless the operator accepts
   `--signature-only`; the first install says it could not check;
5. every file's blake3 and mode against `MANIFEST.json`; any file not in the manifest, any symlink, any
   absolute or `..` path refuses the whole release.
The chain's ROOT kuri only signals that a release landed. The proofs are the signature and the arikuri.

NEVER: a git checkout at `~/Projects/<product>` (clean or dirty) is never replaced — the operator chooses;
the link is never printed whole; nothing is installed without `--yes`, which the mnem-update skill passes
only after the operator's yes. `installed.root` moves only when an install completes.

Supported on macOS and Linux. Windows is not supported (WSL only).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)
sys.path.insert(0, os.path.join(_REPO, "services", "content"))


def should_reexec(*, prefix: str, venv_root: str, venv_exists: bool, already: bool) -> bool:
    """Decided by sys.prefix, never by the interpreter's path: a venv's bin/python is a SYMLINK to the very
    python3 it was built from, so both resolve to the same file while only the venv has the packages."""
    return venv_exists and not already and os.path.realpath(prefix) != os.path.realpath(venv_root)


def _reexec_with_deps() -> None:
    """Verifying needs blake3 and substrate-interface. A bare `python3` has neither, so re-run under this
    install's own index venv (made by ops/setup.sh), which carries both."""
    try:
        import blake3  # noqa: F401,PLC0415
        import substrateinterface  # noqa: F401,PLC0415
        return
    except ImportError:
        pass
    root = os.path.join(_REPO, "services", "index", ".venv")
    venv = os.path.join(root, "bin", "python")  # ship-closure: optional (the index venv under the checkout; an absent venv is handled (should_reexec))
    if should_reexec(prefix=sys.prefix, venv_root=root, venv_exists=os.path.exists(venv),
                     already=bool(os.environ.get("MNEM_UPDATE_REEXEC"))):
        os.environ["MNEM_UPDATE_REEXEC"] = "1"            # once: a venv that also lacks them must not loop
        os.execv(venv, [venv, os.path.abspath(__file__), *sys.argv[1:]])
    raise SystemExit("mnem-update needs blake3 and substrate-interface: run this install's ops/setup.sh first")


if __name__ == "__main__":
    _reexec_with_deps()

from content import code_release as cr  # noqa: E402

SKIPPED = "skipped (no public RPC on this deployment)"


#: `install --exit-code` when nothing was newer: the same number ops/update.py and arann use
NOTHING_APPLIED = 3


class Refused(SystemExit):
    """The install or rollback must not happen. The message says why, in the operator's words."""

    def __init__(self, msg: str):
        super().__init__(f"REFUSED: {msg}")


# ---- places --------------------------------------------------------------------------------------------------

def mnem_home() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("MNEM_UPDATE_HOME") or "~/.mnem"))


def projects_dir() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("MNEM_PROJECTS") or "~/Projects"))


def product_link(product: str) -> str:
    return os.path.join(projects_dir(), product)


def releases_dir(product: str) -> str:
    return os.path.join(projects_dir(), ".releases", product)


def version_dir(product: str, version: str) -> str:
    cr.parse_version(version)
    return os.path.join(releases_dir(product), version)


def now() -> int:
    return int(time.time())


# ---- code.json -----------------------------------------------------------------------------------------------

def config_path() -> str:
    return os.path.join(mnem_home(), "code.json")


def load_config() -> dict:
    try:
        with open(config_path(), encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        return {"products": {}}
    except ValueError:
        raise SystemExit(f"{config_path()} is not valid JSON; repair it before updating") from None
    if not isinstance(cfg.get("products"), dict):
        raise SystemExit(f"{config_path()} has no products map")
    return cfg


def save_config(cfg: dict) -> None:
    """Atomic, owner-only: `~/.mnem` 0700, `code.json` 0600 (it holds a capability)."""
    home = mnem_home()
    os.makedirs(home, mode=0o700, exist_ok=True)
    os.chmod(home, 0o700)
    fd, tmp = tempfile.mkstemp(dir=home, prefix=".code-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=1, sort_keys=True)
            f.write("\n")
        os.replace(tmp, config_path())
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def entry(cfg: dict, product: str) -> dict:
    cr.check_product(product)
    e = cfg["products"].get(product)
    if not e:
        raise SystemExit(f"{product} is not installed from a release on this machine (no entry in "
                         f"{config_path()}); the first install comes from a link's prompt")
    return e


# ---- the link ------------------------------------------------------------------------------------------------

def parse_link(url: str) -> tuple:
    """`(base, token, exp)` from a link `https://<host>/d/<token>`. The expiry is read from the token's own
    payload (no secret is needed to READ it; the service checks the HMAC)."""
    url = (url or "").strip()
    head, sep, token = url.rpartition("/d/")
    parsed = urllib.parse.urlparse(head)
    if not sep or parsed.scheme != "https" or not parsed.netloc or parsed.path not in ("", "/"):
        raise SystemExit("that is not a get.mnem.com link (https://<host>/d/<token>)")
    try:
        version, payload, _sig = token.split(".")
        body = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        exp = int(body["exp"])
        if version != "v1":
            raise ValueError
    except Exception:  # noqa: BLE001 — every malformed token is the same refusal
        raise SystemExit("that link's token is malformed") from None
    return head.rstrip("/"), token, exp


def read_link_stdin() -> str:
    link = sys.stdin.readline().strip()
    if not link:
        raise SystemExit("--link-stdin: no link on stdin")
    return link


def redact(link) -> str:
    if not link:
        return "none"
    head, _, token = str(link).rpartition("/d/")
    return f"{head}/d/{token[:8]}…"


def link_state(e: dict) -> str:
    if not e.get("link"):
        return "none"
    return "valid" if int(e.get("link_expires") or 0) > now() else "expired"


# ---- the service ---------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None                                   # surface the 3xx; never re-send the bearer elsewhere


def http_get(url: str, *, bearer=None, timeout=60) -> tuple:
    """`(status, headers, body)`. A redirect is RETURNED, not followed, so the link token goes only to the
    host it belongs to. Transport errors name their type, never their text."""
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as r:  # noqa: S310
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read() or b""
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SystemExit(f"could not reach the download service: {type(e).__name__}") from None


def fetch_latest(e: dict) -> dict:
    if link_state(e) != "valid":
        raise SystemExit(link_message(e))
    base, token, _ = parse_link(e["link"])
    status, _, body = http_get(f"{base}/v1/latest.json", bearer=token)
    if status == 401:
        raise SystemExit("the download service refused the link (revoked or expired): ask your custodian for "
                         "a new one, then `mnem-update link --product … --link-stdin`")
    if status != 200:
        raise SystemExit(f"the download service answered HTTP {status} for latest.json")
    try:
        return json.loads(body)
    except ValueError:
        raise Refused("latest.json is not JSON") from None


def fetch_zip(e: dict, expect_size: int) -> bytes:
    base, token, _ = parse_link(e["link"])
    status, headers, _ = http_get(f"{base}/v1/download", bearer=token)
    if status == 401:
        raise SystemExit("the download service refused the link (revoked or expired)")
    location = headers.get("Location") or headers.get("location")
    if status != 302 or not location or not location.startswith("https://"):
        raise SystemExit(f"the download service answered HTTP {status} without an https redirect")
    status, _, body = http_get(location, timeout=600)            # no bearer: storage gets the signed URL only
    if status != 200:
        raise SystemExit(f"the release download answered HTTP {status}")
    if len(body) != expect_size:
        raise Refused(f"the download is {len(body)} bytes; latest.json says {expect_size}")
    return body


def link_message(e: dict) -> str:
    return ("the update link has expired. Ask your custodian for a new get.mnem.com link (they mint it with "
            "ops/getmnem-link.py), then: mnem-update link --product <product> --link-stdin")


# ---- the chain -----------------------------------------------------------------------------------------------

def deployment_rpc(deployment: str):
    """The public RPC from the operator vault's `deployment.json` (never `MNEM_RPC`), or None."""
    try:
        from content import operator_vault as ov  # noqa: PLC0415
        dep = ov.read_deployment(ov.vault_root(), deployment) or {}
    except Exception:  # noqa: BLE001 — no vault: no RPC
        return None
    rpc = dep.get("rpc")
    return rpc if isinstance(rpc, str) and rpc.startswith(("wss://", "ws://")) else None


def chain_root(rpc: str, channel: int):
    """The codebook channel's anchored root kuri — public custodian metadata, no key."""
    from substrateinterface import SubstrateInterface  # noqa: PLC0415
    sys.path.insert(0, os.path.join(_REPO, "services", "mnembook"))
    from mnembook.client import MnembookClient  # noqa: PLC0415
    return MnembookClient(SubstrateInterface(url=rpc)).channel_custodian_metadata(int(channel))


def chain_has_arikuri(rpc: str, channel: int, kuri: str) -> bool:
    """Is `kuri` an arikuri on the channel, and not a tombstone? Public `Arikuris(channel, kuri)`, no key."""
    sys.path.insert(0, os.path.join(_REPO, "services", "mnembook"))
    from substrateinterface import SubstrateInterface  # noqa: PLC0415
    from mnembook.client import MnembookClient  # noqa: PLC0415
    return bool(MnembookClient(SubstrateInterface(url=rpc)).has_arikuri(kuri, int(channel)))


def chain_is_writer(rpc: str, channel: int, publisher: str) -> bool:
    """Does the publisher still hold WRITE (actant) on the codebook channel? Public `ChannelMembership`."""
    from substrateinterface import SubstrateInterface  # noqa: PLC0415
    si = SubstrateInterface(url=rpc)
    res = si.query("Metarium", "ChannelMembership", ["0x" + cr.public_key_of(publisher).hex(), int(channel)])
    role = getattr(res, "value", res)
    return has_actant_role(role)


#: The pallet's `ChannelMembership` value is a u8 ROLE BITMASK (`ROLE_ACTANT = 0b0000_1000`; a channel's
#: custodian reads 15), never a role name. An account holds several roles in one channel.
ROLE_ACTANT = 0b0000_1000


def has_actant_role(role) -> bool:
    if isinstance(role, bool) or not isinstance(role, int):
        return False
    return bool(role & ROLE_ACTANT)


# ---- setup, the room, the switch -----------------------------------------------------------------------------

def run_setup(product: str, path: str) -> None:
    """The release's own setup, run from its version folder so each version's venvs are its own."""
    script = os.path.join(path, "ops", "setup.sh") if product == "mnem-archivist" else os.path.join(path, "setup.sh")
    rc = subprocess.run([script], cwd=path).returncode
    if rc != 0:
        raise SystemExit(f"{product} setup failed (exit {rc}); nothing was switched")


def install_skills() -> None:
    """`install-skills.sh` THROUGH the symlink, so the skill links follow every later switch."""
    script = os.path.join(product_link("mnem-archivist"), "ops", "install-skills.sh")
    rc = subprocess.run([script]).returncode
    if rc != 0:
        raise SystemExit(f"install-skills.sh failed (exit {rc}) after the switch; run it again by hand")


class RoomCheckUnavailable(Exception):
    """lsof could not answer: whether the room runs is unknown, which is never read as "not running"."""


def _ancestors() -> set:
    """This process and every ancestor (the shell, the Claude Code session that ran it): never "the room"."""
    out, pid = {os.getpid()}, os.getppid()
    while pid > 1 and pid not in out:
        out.add(pid)
        try:
            ppid = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True,
                                  timeout=10).stdout.strip()
            pid = int(ppid or 0)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            break
    return out


#: What a running room is called by the kernel. macOS names a script's process after its interpreter
#: (`Python`); Linux names it after the file passed to execve, so the room's console scripts
#: (`.venv/bin/readingroom serve`, the `mnem` CLI, `oar-serve`: the room's [project.scripts]) appear under
#: their own names. lsof truncates the command (9 characters on macOS, 15 on Linux), hence prefixes.
#: Compared case-insensitively.
_ROOM_COMMANDS = ("python", "readingro", "mnem", "oar-serve")


def is_room_command(cmd: str) -> bool:
    c = (cmd or "").lower()
    return any(c.startswith(p) for p in _ROOM_COMMANDS)


def parse_lsof_rooms(out: str, roots: set, exclude: set) -> list:
    """PIDs from `lsof -d cwd -Fpcn` output: a room process (`is_room_command`: python, or the room's own
    console scripts) whose working directory resolves under one of `roots`, never one of `exclude`."""
    pids, pid, cmd = [], None, ""
    for line in out.splitlines():
        if line.startswith("p"):
            pid, cmd = int(line[1:]), ""
        elif line.startswith("c"):
            cmd = line[1:]
        elif line.startswith("n") and pid is not None:
            if pid in exclude or not is_room_command(cmd):
                continue
            cwd = os.path.realpath(line[1:])
            if any(cwd == r or cwd.startswith(r + os.sep) for r in roots):
                pids.append(pid)
    return sorted(set(pids))


def running_rooms() -> list:
    """PIDs of a Reading Room: python processes whose working directory is under ~/Projects/mnem-reading-room
    (or its releases), excluding this process and its ancestors. `RoomCheckUnavailable` when lsof cannot say."""
    roots = {os.path.realpath(product_link("mnem-reading-room")), os.path.realpath(releases_dir("mnem-reading-room"))}
    try:
        # no `-c python` filter (lsof's -c is case-sensitive); the command field is filtered in parse_lsof_rooms
        res = subprocess.run(["lsof", "-d", "cwd", "-Fpcn"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RoomCheckUnavailable(type(e).__name__) from None
    if res.returncode not in (0, 1) or (res.returncode == 1 and res.stdout.strip() == "" and res.stderr.strip()):
        raise RoomCheckUnavailable(f"lsof exit {res.returncode}")
    return parse_lsof_rooms(res.stdout, roots, _ancestors())


def guard_not_a_checkout(product: str) -> None:
    p = product_link(product)
    if os.path.lexists(p) and not os.path.islink(p):
        git = " (a git checkout)" if os.path.exists(os.path.join(p, ".git")) else ""
        raise Refused(f"{p} is a folder{git}, not a release symlink. A release never replaces it; move it "
                      f"aside yourself if you want release installs")
    if os.path.islink(p):
        target = os.path.realpath(p)
        rel = os.path.realpath(releases_dir(product))
        if not target.startswith(rel + os.sep):
            raise Refused(f"{p} is a symlink to {target}, which is not a release install. A release never "
                          f"replaces it; the operator chooses")


def switch(product: str, path: str):
    """Point ~/Projects/<product> at `path` atomically; return the previous target (or None)."""
    link = product_link(product)
    guard_not_a_checkout(product)
    previous = os.path.realpath(link) if os.path.islink(link) else None
    tmp = f"{link}.switch-{os.getpid()}"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(path, tmp)
    os.replace(tmp, link)
    return previous


def prune(product: str, keep: set) -> None:
    base = releases_dir(product)
    for name in os.listdir(base) if os.path.isdir(base) else ():
        full = os.path.join(base, name)
        if os.path.realpath(full) not in {os.path.realpath(k) for k in keep if k}:
            shutil.rmtree(full, ignore_errors=True)


# ---- verification and unpacking ------------------------------------------------------------------------------

def verify_release(e: dict, latest: dict, blob: bytes) -> tuple:
    """Everything the docstring lists, on bytes held in memory. Returns `(files, modes, version_json)`."""
    if cr.sha256_hex(blob) != latest["sha256"] or len(blob) != latest["size"]:
        raise Refused("the zip's SHA-256 or size does not match the signed latest.json")
    try:
        files = cr.read_zip(blob)
        modes = cr.check_tree_against_manifest(files, product=latest["product"], version=latest["version"])
        vj = json.loads(files[cr.VERSION_NAME])
    except cr.ReleaseError as err:
        raise Refused(str(err)) from None
    return files, modes, vj


def unpack(product: str, version: str, files: dict, modes: dict) -> str:
    """Write the verified files into `.releases/<product>/<version>/` through a staging folder, restoring
    each file's mode from the manifest (Python's zipfile does not). Returns the version folder."""
    dest = version_dir(product, version)
    os.makedirs(releases_dir(product), exist_ok=True)
    stage = tempfile.mkdtemp(dir=releases_dir(product), prefix=f".staging-{version}-")
    try:
        for path, data in files.items():
            full = os.path.join(stage, *path.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "xb") as f:
                f.write(data)
            os.chmod(full, modes.get(path, 0o644))
        if os.path.lexists(dest):
            shutil.rmtree(dest)                   # an interrupted earlier attempt at this version
        os.rename(stage, dest)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return dest


def check_requires(cfg: dict, vj: dict) -> None:
    for other, spec in (vj.get("requires") or {}).items():
        have = ((cfg["products"].get(other) or {}).get("installed") or {}).get("version")
        if not cr.requirement_met(spec, have):
            raise Refused(f"{vj['product']} {vj['version']} requires {other} {spec}; installed: "
                          f"{have or 'none'}. Install or update {other} first")


def advertised_channel(e: dict, product: str):
    """The code channel the DEPLOYMENT advertises for this product (`deployment.json` `code`, which the
    custodian's whoami carries), falling back to the one the prompt recorded in code.json. Two that disagree
    refuse: an install never checks the chain against a channel the deployment does not stand behind."""
    try:
        from content import operator_vault as ov  # noqa: PLC0415
        dep = ov.read_deployment(ov.vault_root(), e["deployment"]) or {}
    except Exception:  # noqa: BLE001 — no vault on this machine: only the recorded channel
        dep = {}
    adv = (((dep.get("code") or {}).get(product) or {}).get("codebook") or {}).get("channel")
    rec = (e.get("codebook") or {}).get("channel")
    if adv is not None and rec is not None and int(adv) != int(rec):
        raise Refused(f"the deployment advertises code channel {adv} for {product}, but this install recorded "
                      f"{rec}; ask your custodian which is right")
    return int(adv) if adv is not None else (int(rec) if rec is not None else None)


def chain_proof(e: dict, product: str, latest: dict, blob: bytes, *, signature_only: bool, first: bool) -> str:
    """The chain's own authorization of these exact bytes (the operator, 2026-11-03): the zip's kuri, recomputed
    here, must be the signed `kuri` AND an arikuri on the advertised code channel, and the publisher must still
    hold write there. Returns what was checked, for the report."""
    kuri = cr.release_kuri(blob)
    if kuri != latest["kuri"]:
        raise Refused("the zip's kuri is not the kuri latest.json signed")
    rpc = deployment_rpc(e["deployment"])
    channel = advertised_channel(e, product)
    if not rpc or channel is None:
        if first:
            return "not checked on chain (no public RPC or code channel known yet on this machine)"
        if signature_only:
            return "SIGNATURE ONLY, accepted by the operator (no public RPC to check the arikuri on)"
        raise Refused("this deployment has no public RPC (or no advertised code channel), so the release's arikuri "
                      "cannot be checked on chain. Install anyway only if the operator explicitly accepts the "
                      "publisher's signature alone: re-run with --signature-only")
    if not chain_has_arikuri(rpc, channel, kuri):
        raise Refused(f"the release's kuri is not an arikuri on code channel {channel}: the chain has not "
                      f"authorized these bytes")
    if not chain_is_writer(rpc, channel, e["publisher"]):
        raise Refused("the publisher no longer holds write on this deployment's code channel; ask your custodian")
    return f"arikuri on channel {channel} and the publisher's write: ok"


# ---- commands ------------------------------------------------------------------------------------------------

def check_one(product: str, e: dict) -> dict:
    inst = e.get("installed") or {}
    rep = {"product": product, "installed": inst.get("version"), "link": link_state(e)}
    rpc = deployment_rpc(e["deployment"])
    channel = advertised_channel(e, product)
    root = None
    if rpc and channel is not None:
        try:
            root = chain_root(rpc, channel)
        except Exception as err:  # noqa: BLE001 — a chain that cannot be read is reported, never "no update"
            rep["chain"] = f"unreadable ({type(err).__name__})"
    else:
        rep["chain"] = SKIPPED
    rep["chain_root"] = root
    if root is not None and root == inst.get("root"):
        rep["update"] = False
        return rep
    if rep["link"] != "valid":
        rep["update"] = None
        rep["message"] = link_message(e)
        return rep
    latest = cr.verify_latest(fetch_latest(e), publisher=e["publisher"], product=product)
    if latest["product"] != product:
        raise Refused("latest.json is for another product")
    rep.update(available=latest["version"], notes=latest["notes"],
               update=cr.is_newer(latest["version"], inst.get("version")))
    signed_root = latest["roots"].get(e["deployment"])
    if root is not None and signed_root != root:
        rep["message"] = "release in progress, or the codebook was written since"
    return rep


def cmd_check(args) -> int:
    cfg = load_config()
    products = [args.product] if args.product else sorted(cfg["products"])
    reports = [check_one(p, entry(cfg, p)) for p in products]
    for r in reports:
        if r.get("update"):
            print(f"{r['product']}: {r['installed']} → {r['available']} available. Notes: "
                  + "; ".join(r.get("notes") or ["(none)"]))
        elif r.get("update") is False and str(r.get("chain", "")).startswith("unreadable"):
            # never a bare "current" over a chain that could not be read
            print(f"{r['product']}: {r['installed']} matches latest.json, but the chain could not be read "
                  f"({r['chain']}); try again later")
        elif r.get("update") is False:
            print(f"{r['product']}: {r['installed']} is current")
        else:
            print(f"{r['product']}: {r.get('message') or 'could not tell'}")
        if r.get("message") and r.get("update"):
            print(f"  note: {r['message']}")
    print(json.dumps(reports, indent=1, sort_keys=True), file=sys.stderr)
    return 0


def _install(cfg: dict, product: str, e: dict, latest: dict, blob: bytes, *, adopting: bool, stop_room: bool,
             setup_done: bool = False) -> dict:
    """Verified bytes → unpacked, set up, switched, recorded. The caller verified `latest`."""
    guard_not_a_checkout(product)
    files, modes, vj = verify_release(e, latest, blob)
    check_requires(cfg, vj)
    if setup_done:
        # the prompt unpacked this version and ran its setup HERE (it needed the venv to reach this installer):
        # keep what setup made (.venv, egg-info, __pycache__), and hold every RELEASE file to the verified bytes
        dest = adopt_set_up_folder(product, latest["version"], files, modes)
    else:
        dest = unpack(product, latest["version"], files, modes)
        run_setup(product, dest)
    stop_running_room(product, stop_room, "the new version is unpacked and set up, nothing was switched")
    old = e.get("installed") or None
    previous_path = switch(product, dest)
    e["previous"] = ({"version": old["version"], "path": old["path"], "root": old.get("root"),
                      "data_schema": old.get("data_schema")} if old and not adopting else None)
    e["installed"] = {"version": latest["version"], "path": dest, "root": latest["roots"][e["deployment"]],
                      "data_schema": vj.get("data_schema")}
    cfg["products"][product] = e
    save_config(cfg)                    # recorded BEFORE install-skills, so code.json always names the live target
    if product == "mnem-archivist":
        install_skills()
    prune(product, {dest, (e["previous"] or {}).get("path"), previous_path if adopting else None})
    return e["installed"]


def adopt_set_up_folder(product: str, version: str, files: dict, modes: dict) -> str:
    """The version folder the prompt unpacked and set up: every release file must be there with exactly the
    verified bytes (its mode restored from the manifest). Files setup ADDED are kept."""
    dest = version_dir(product, version)
    if not os.path.isdir(dest) or os.path.islink(dest):
        raise Refused(f"--setup-done, but {dest} is not an unpacked release folder")
    for path, data in files.items():
        full = os.path.join(dest, *path.split("/"))
        if os.path.islink(full) or not os.path.isfile(full):
            raise Refused(f"{dest} is missing the release file {path}")
        with open(full, "rb") as f:
            if f.read() != data:
                raise Refused(f"{dest}/{path} differs from the verified release")
        os.chmod(full, modes.get(path, 0o644))
    return dest


def stop_running_room(product: str, stop_room: bool, what: str) -> None:
    """Never switch the room under a live process: stop it only on the operator's word (`--stop-room`)."""
    if product != "mnem-reading-room":
        return
    try:
        pids = running_rooms()
    except RoomCheckUnavailable as e:
        if not stop_room:
            raise SystemExit(f"could not tell whether the Reading Room is running (lsof: {e}). Stop it yourself, "
                             f"then re-run with --stop-room; {what}") from None
        return                                        # the operator said it is stopped; nothing we can signal
    if pids and not stop_room:
        raise SystemExit(f"the Reading Room is running (pid {', '.join(map(str, pids))}). Stop it, or re-run "
                         f"with --stop-room; {what}")
    for pid in pids:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass                                      # it exited on its own between the check and the signal


def cmd_install(args) -> int:
    if not args.yes:
        raise SystemExit("install runs only after the operator's yes: pass --yes")
    cfg = load_config()
    e = entry(cfg, args.product)
    latest = cr.verify_latest(fetch_latest(e), publisher=e["publisher"], product=args.product)
    if latest["product"] != args.product:
        raise Refused("latest.json is for another product")
    if e["deployment"] not in latest["roots"]:
        raise Refused(f"this release has not landed on {e['deployment']!r}'s chain yet")
    have = (e.get("installed") or {}).get("version")
    if not cr.is_newer(latest["version"], have):
        if args.exit_code:
            print(f"{args.product}: already on {have}, and the newest release is {latest['version']}; nothing to install")
            return NOTHING_APPLIED
        raise Refused(f"{latest['version']} is not newer than the installed {have}; going back is `rollback`")
    blob = fetch_zip(e, latest["size"])
    chain = chain_proof(e, args.product, latest, blob, signature_only=args.signature_only, first=False)
    installed = _install(cfg, args.product, e, latest, blob, adopting=False, stop_room=args.stop_room)
    print(f"{args.product} {installed['version']} installed (chain: {chain}); {have} kept for rollback")
    if args.product == "mnem-archivist" and "mnem-reading-room" in cfg["products"]:
        print("restart the Reading Room so it runs on the new archivist")
    return 0


def cmd_rollback(args) -> int:
    if not args.yes:
        raise SystemExit("rollback runs only after the operator's yes: pass --yes")
    cfg = load_config()
    e = entry(cfg, args.product)
    prev, cur = e.get("previous"), e.get("installed") or {}
    if not prev or not os.path.isdir(prev.get("path") or ""):
        raise Refused("there is no previous version on this machine to roll back to")
    if prev.get("data_schema") != cur.get("data_schema"):
        raise Refused(f"{prev['version']} uses data schema {prev.get('data_schema')}, the installed "
                      f"{cur.get('version')} uses {cur.get('data_schema')}; rolling back would cross a data format change")
    guard_not_a_checkout(args.product)
    stop_running_room(args.product, args.stop_room, "nothing was switched")
    switch(args.product, prev["path"])
    e["installed"], e["previous"] = prev, cur
    save_config(cfg)
    if args.product == "mnem-archivist":
        install_skills()
    print(f"{args.product} rolled back to {prev['version']}; {cur.get('version')} kept")
    return 0


def cmd_adopt(args) -> int:
    """The first install, from a link's prompt: the zip and latest.json are already downloaded."""
    cr.check_product(args.product)
    cfg = load_config()
    if args.product in cfg["products"]:
        raise SystemExit(f"{args.product} is already installed from a release; use `install` or `link`")
    link = read_link_stdin()
    _, _, exp = parse_link(link)
    with open(os.path.expanduser(args.latest), "rb") as f:
        try:
            raw_latest = json.loads(f.read())
        except ValueError:
            raise Refused("latest.json is not JSON") from None
    latest = cr.verify_latest(raw_latest, publisher=args.publisher, product=args.product)
    if latest["product"] != args.product:
        raise Refused("latest.json is for another product")
    if args.deployment not in latest["roots"]:
        raise Refused(f"this release has not landed on {args.deployment!r}'s chain")
    codebook = None
    if args.codebook_uuid or args.codebook_channel is not None:
        if not (args.codebook_uuid and args.codebook_channel is not None):
            raise SystemExit("--codebook-uuid and --codebook-channel go together")
        codebook = {"uuid": args.codebook_uuid, "channel": int(args.codebook_channel)}
    e = {"deployment": args.deployment, "publisher": args.publisher, "codebook": codebook, "installed": None,
         "previous": None, "link": link, "link_expires": exp}
    with open(os.path.expanduser(args.zip), "rb") as f:
        blob = f.read()
    if cr.sha256_hex(blob) != latest["sha256"] or len(blob) != latest["size"]:
        raise Refused("the zip's SHA-256 or size does not match the signed latest.json")
    chain = chain_proof(e, args.product, latest, blob, signature_only=False, first=True)
    installed = _install(cfg, args.product, e, latest, blob, adopting=True, stop_room=args.stop_room,
                         setup_done=args.setup_done)
    print(f"{args.product} {installed['version']} installed for {args.deployment} (chain: {chain}); publisher "
          f"{args.publisher} pinned; link stored ({redact(link)}, expires {time.strftime('%Y-%m-%d', time.gmtime(exp))})")
    return 0


def cmd_link(args) -> int:
    cfg = load_config()
    e = entry(cfg, args.product)
    link = read_link_stdin()
    _, _, exp = parse_link(link)
    if exp <= now():
        raise SystemExit("that link has already expired")
    e["link"], e["link_expires"] = link, exp
    save_config(cfg)
    print(f"{args.product}: link stored ({redact(link)}, expires {time.strftime('%Y-%m-%d', time.gmtime(exp))})")
    return 0


def cmd_status(args) -> int:
    cfg = load_config()
    out = {p: {**e, "link": redact(e.get("link")), "link_state": link_state(e)} for p, e in cfg["products"].items()}
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="mnem-update", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--product", choices=cr.PRODUCTS)
    for name in ("install", "rollback"):
        p = sub.add_parser(name)
        p.add_argument("product", choices=cr.PRODUCTS)
        p.add_argument("--yes", action="store_true", help="the operator said yes")
        p.add_argument("--stop-room", action="store_true", help="stop a running Reading Room before the switch")
        if name == "install":
            p.add_argument("--signature-only", action="store_true",
                           help="no public RPC: accept the publisher's signature without the chain's arikuri "
                                "(only on the operator's explicit word)")
            p.add_argument("--exit-code", action="store_true",
                           help=f"exit {NOTHING_APPLIED} when there is nothing newer to install, so a caller does not undo "
                                "what this did not do")
    a = sub.add_parser("adopt")
    a.add_argument("--product", required=True, choices=cr.PRODUCTS)
    a.add_argument("--deployment", required=True)
    a.add_argument("--publisher", required=True, help="the address the prompt states; pinned from now on")
    a.add_argument("--zip", required=True)
    a.add_argument("--latest", required=True)
    a.add_argument("--codebook-uuid")
    a.add_argument("--codebook-channel", type=int)
    a.add_argument("--link-stdin", action="store_true", required=True)
    a.add_argument("--stop-room", action="store_true")
    a.add_argument("--setup-done", action="store_true",
                   help="the prompt already ran this version's setup from its folder (the archivist's first install)")
    k = sub.add_parser("link")
    k.add_argument("--product", required=True, choices=cr.PRODUCTS)
    k.add_argument("--link-stdin", action="store_true", required=True)
    sub.add_parser("status")
    return ap


def main(argv=None) -> int:
    if sys.platform.startswith("win"):
        raise SystemExit("mnem-update supports macOS and Linux (Windows: WSL only)")
    args = build_parser().parse_args(argv)
    try:
        return {"check": cmd_check, "install": cmd_install, "rollback": cmd_rollback, "adopt": cmd_adopt,
                "link": cmd_link, "status": cmd_status}[args.cmd](args)
    except cr.ReleaseError as err:
        raise Refused(str(err)) from None


if __name__ == "__main__":
    raise SystemExit(main())
