"""`arann launch <deployment> <service>` — what every launchd/systemd unit (and session process) runs.

The unit file carries only this command. The launcher builds the service's environment itself and then
exec()s the service, so:
  - no environment value ever appears in a unit file or in a process's argv (where `ps` shows it to
    every user on the machine);
  - SECRETS are read at start time from owner-only files — the capability key arann generated, the
    custodian's words from the operator vault the founding recorded — and live only in the service's own
    process environment;
  - FOUNDING values (book ids, channels, the custodian's address) are filled in from founding.json, which
    does not exist when the manifest is first read.

Placeholders resolved here: `{founding:<dotted.path>}` and `{secret:<name>}`.
"""
from __future__ import annotations

import json
import os
import re
import secrets as _secrets
from pathlib import Path
from typing import Mapping, Optional

from .manifest import Manifest, Service

_DEFERRED = re.compile(r"\{(founding|secret):([A-Za-z0-9_.-]+)\}")


class LaunchError(RuntimeError):
    pass


KEY_HEX = re.compile(r"[0-9a-f]{64}")


def capability_key(data: Path) -> str:
    """The HMAC key the index mints read capabilities with and the media server checks them with: 32
    random bytes, made once per deployment, owner-only.

    Made ATOMICALLY (written and fsynced under a temporary name, then hard-linked into place, which fails
    if another `up` got there first), so no reader ever sees an empty or half-written key. Read
    STRICTLY: a regular file owned by this user, mode 0600 (no group/other bits), exactly 64 lowercase hex
    characters. The media server takes any key it is handed, so a truncated key must stop the launch here."""
    path = data / "secrets" / "capability-key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        tmp = path.with_name(f".capability-key.{os.getpid()}.{_secrets.token_hex(4)}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(_secrets.token_hex(32))
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass                                   # another launch made it first; use theirs
            except OSError:
                # a filesystem without hard links (exFAT): rename is still atomic, it just cannot refuse
                # an existing name, so check first (two `up`s racing here is the only loser)
                if not path.exists():
                    os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return read_key_file(path)


def intake_token(data: Path) -> str:
    """The bearer the archive's own intake takes for its custodian routes (/invites, /pending, /respond):
    made once per deployment like the capability key, owner-only. Only arann (invite, admit) and the console
    on this machine use it; the intake's public routes need none."""
    # `.key`: a name a person's own secret cannot take (secret names have no '.'), so `arann secrets set
    # intake-token …` made before this arann is never read as the intake's bearer
    path = data / "secrets" / "intake-token.key"
    if not path.exists():
        _make_key_file(path)
    return read_key_file(path, "the intake token")


def custodian_recovery_public(m: Manifest) -> str:
    """The key escrow's recovery PUBLIC key (hex), derived here from the custodian's stored seat, so the toolbox
    gets the public key and never the words. The stored seat must be this archive's custodian. For a custodian
    founded post-quantum native it is the X25519 half of its PQ seed's hybrid key (the key its v2 home grant is
    keyed by; `custodian_recovery_hybrid_public` is the whole hybrid key)."""
    from substrateinterface import Keypair

    from content.escrow import recovery_public_from_seed, seed_of
    rec = founding_record(m.data)
    if rec.get("authority", "split") != "split":        # its key is never read here; founding recorded the public half
        public = str(rec.get("custodian_pq_public") or "")
        if len(public) != 64:
            raise LaunchError("the founding record does not hold the custodian's recovery public key")
        return public
    kp = Keypair.create_from_mnemonic(custodian_mnemonic(m), ss58_format=42)
    if kp.ss58_address != founding_record(m.data).get("custodian_addr"):
        raise LaunchError("the stored custodian seat is not this archive's custodian")
    hybrid = custodian_recovery_hybrid_public(m)
    if hybrid:
        return hybrid[:64]
    return recovery_public_from_seed(seed_of(kp)).hex()


def custodian_pq_words(m: Manifest) -> str:
    """The PQ words of a custodian founded post-quantum native (its vault seat's `keys/pq-words.json`), else "".
    Refuses a post-quantum founding whose seat holds no PQ words: its escrow must never fall back to v1."""
    from content import operator_vault as ov
    rec = founding_record(m.data)
    if not rec.get("pq_native_since"):
        return ""
    ident, root = rec.get("vault_identity"), rec.get("operator_vault")
    try:
        held = ov.read_pq_words(root, m.deployment, ident) if ident and root else None
    except (ov.VaultError, OSError, ValueError) as e:
        raise LaunchError(f"cannot read the custodian's PQ words in the operator vault ({type(e).__name__})") from None
    words = " ".join(str((held or {}).get("pq_mnemonic") or "").split())
    if not words:
        raise LaunchError("this archive's custodian is post-quantum native, but its vault seat holds no PQ words; "
                          "run: arann begin <dep> --existing (it re-derives them from the root words)")
    return words


def custodian_pq_native_since(m: Manifest) -> str:
    """The custodian's born-native marker (`pq_native_since` in founding.json), or "" for an older founding."""
    return str(founding_record(m.data).get("pq_native_since") or "")


def custodian_recovery_hybrid_public(m: Manifest) -> str:
    """The escrow's recovery HYBRID public key (1600 bytes, hex) of a post-quantum native custodian, from its PQ
    words, else "" (no hybrid key: an older founding keeps its v1 recovery key)."""
    words = custodian_pq_words(m)
    if not words:
        return ""
    from content.escrow import recovery_hybrid_public_from_pq_seed
    return recovery_hybrid_public_from_pq_seed(words).hex()


def toolbox_token(data: Path) -> str:
    """The bearer the archive's toolbox takes (L2): only arann's own `tool` commands use it."""
    path = data / "secrets" / "toolbox-token.key"         # `.key`: no person's own secret can take the name
    if not path.exists():
        _make_key_file(path)
    return read_key_file(path, "the toolbox token")


def _make_key_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{_secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(_secrets.token_hex(32))
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        except OSError:
            if not path.exists():
                os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_key_file(path: Path, what: str = "the capability key") -> str:
    try:
        st = os.lstat(path)
    except OSError as e:
        raise LaunchError(f"cannot read {what} {path}: {e}") from None
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode):
        raise LaunchError(f"{what} {path} is not a regular file")
    if st.st_uid != os.getuid():
        raise LaunchError(f"{what} {path} is not owned by this user")
    if st.st_mode & 0o077:
        raise LaunchError(f"{what} {path} is readable by others (mode {st.st_mode & 0o777:o}); "
                          f"it must be 0600")
    raw = path.read_bytes().strip()
    try:
        key = raw.decode("ascii")
    except UnicodeDecodeError:
        key = ""
    if not KEY_HEX.fullmatch(key):
        raise LaunchError(f"{what} {path} is damaged (not 64 hex characters); move it aside and "
                          f"run arann up to make a new one")
    return key


def founding_record(data: Path) -> dict:
    try:
        return json.loads((data / "founding.json").read_text())
    except (OSError, ValueError):
        raise LaunchError("this service needs the founded archive (founding.json); run arann found") from None


def custodian_mnemonic(m: Manifest) -> str:
    from content import operator_vault as ov
    rec = founding_record(m.data)
    if rec.get("authority", "split") != "split":       # every service here that gets the key gets it here
        raise LaunchError("this archive's custodian key is also its chain's sudo, so no service on this machine is "
                          "given it: its processor and console run on Google Cloud")
    ident, root = rec.get("vault_identity"), rec.get("operator_vault")
    if not ident or not root:
        raise LaunchError("the founding record names no vault seat; run: arann begin <dep> --existing")
    try:
        keys = ov.read_join_keys(root, m.deployment, ident) or {}
    except (ov.VaultError, OSError, ValueError) as e:
        raise LaunchError(f"cannot read the custodian's key in the operator vault at {root} ({ident}): "
                          f"{type(e).__name__}") from None
    words = keys.get("sr25519_mnemonic")
    if not words:
        raise LaunchError(f"no custodian key in the operator vault at {root} ({ident})")
    return words


def _secret(m: Manifest, name: str) -> str:
    """The built-in secrets, then the person's own from the deployment's secret store (F6)."""
    if name == "capability-key":
        return capability_key(m.data)
    if name == "custodian-mnemonic":
        return custodian_mnemonic(m)
    if name == "intake-token":
        return intake_token(m.data)
    if name == "toolbox-token":
        return toolbox_token(m.data)
    if name == "custodian-recovery-public":
        return custodian_recovery_public(m)
    if name == "custodian-recovery-hybrid-public":
        return custodian_recovery_hybrid_public(m)
    if name == "custodian-pq-words":
        return custodian_pq_words(m)
    if name == "custodian-pq-native-since":
        return custodian_pq_native_since(m)
    from .secretstore import FileStore, SecretError
    try:
        return FileStore(m.data).get(name)
    except SecretError as e:
        raise LaunchError(str(e)) from None


def _founding(rec: dict, dotted: str) -> str:
    cur = rec
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise LaunchError(f"founding.json has no {dotted!r}")
        cur = cur[part]
    if isinstance(cur, (dict, list)):
        raise LaunchError(f"founding.json {dotted!r} is not a single value")
    return str(cur)


def resolve(m: Manifest, value: str, *, secrets: bool = True) -> str:
    """Fill in `{founding:…}` and `{secret:…}`. `secrets=False` for argv and workdir: a secret there would
    be visible to every user on the machine through `ps`, so it is refused, not resolved."""
    rec_cache: dict = {}

    def one(match: re.Match) -> str:
        kind, arg = match.group(1), match.group(2)
        if kind == "secret":
            if not secrets:
                raise LaunchError(f"{{secret:{arg}}} may appear only in a service's env, never in its command "
                                  f"or workdir (where ps shows it)")
            return _secret(m, arg)
        if "rec" not in rec_cache:
            rec_cache["rec"] = founding_record(m.data)
        return _founding(rec_cache["rec"], arg)
    return _DEFERRED.sub(one, value)


PAUSED = "paused"


def paused_marker(data: Path, service: str) -> Path:
    """`{data}/paused/<service>`: while it exists, the service is not started (A8.5b: the new side's
    processor until the switch-over, the old side's writers from it). `up` reports it as waiting."""
    return Path(data) / PAUSED / service


def prepared(m: Manifest, svc: Service, base_env: Mapping[str, str]) -> tuple[list[str], dict, str]:
    """(argv, env, workdir) for a service, everything resolved."""
    if svc.where != "local":
        raise LaunchError(f"{svc.name} runs on {svc.where.upper()} now; it is not started on this machine")
    marker = paused_marker(m.data, svc.name)
    if marker.exists():
        why = marker.read_text().strip() or "paused"
        raise LaunchError(f"{svc.name} is paused ({why}); it starts again when the pause is lifted")
    from .controller import service_env
    env = {k: resolve(m, v) for k, v in service_env(m, svc, base_env).items()}
    token = Path(env.get("MNEM_SESSION_TOKEN_FILE") or "/")
    if token.parent == m.data / "secrets" and not token.exists():
        _make_key_file(token)            # a console installed before it had one; whichever service starts first makes it
    if svc.name == "console-session":
        # which book the people directory is: made at founding, or later by the toolbox, so it is read at each start. An
        # archive without one starts as before, and its console says that it has none
        from .found import local_directory
        people = local_directory(m.data)
        if people:
            env.update(SESSION_DIRECTORY_BOOK_UUID=people["uuid"], SESSION_DIRECTORY_CHANNEL=str(people["channel"]),
                       SESSION_DIRECTORY_MODEL="identity")
    ours = builds_here(m, svc)
    if ours:
        # what build it runs (auto-update S2): `exec_service` writes this file just before exec(); the service's
        # /version reads it (content.build_info). The arann-set names win over any the manifest gives.
        from .installed import build_file
        env["MNEM_BUILD_FILE"] = str(build_file(m.data, svc.name))
        env["MNEM_BUILD_SERVICE"] = svc.name
    argv = [resolve(m, a, secrets=False) for a in svc.process]
    if ours:
        # S5: a service moved on its own runs its pinned release's tree, not this checkout's
        from .svccode import active_pin, launch_env
        pin = active_pin(m.data, svc.name)
        if pin:
            env, argv = launch_env(env, argv, pin)
    if svc.name == "gcp-p2p-tunnel":                      # the H3b tunnel: never start it onto a port someone holds
        from .health import port_in_use
        if svc.ports and port_in_use(svc.ports[0]):
            raise LaunchError(f"something already listens on 127.0.0.1:{svc.ports[0]}, so the tunnel to the cloud node "
                              f"could not bind it. Stop that, or `arann chain link {m.deployment} --local-port N`")
    if svc.name == "chain":
        from .gcpkeys import node_one_on_gcp
        from .joinnode import node_args
        gone = node_one_on_gcp(m.data / "chain")
        if gone is not None and _local_validator_node(m.data / "chain") == 1:
            raise LaunchError(f"node 1 of this chain runs on GCP (project {gone.get('project', '?')}): its keys "
                              f"went to {gone.get('keystore_secret', 'Secret Manager')}. Starting it here too "
                              f"would author with the same key and fork the chain, so it stays stopped")
        argv = node_args(argv, m.data / "chain")          # a node that JOINED a chain (A8.2)
        from .gcplink import node_args as link_args
        argv = link_args(argv, m.data)                    # a cloud node of this chain to keep dialing (H3b)
    workdir = resolve(m, svc.workdir, secrets=False) if svc.workdir else str(m.data)
    return argv, env, workdir


def _local_validator_node(chain_root: Path) -> int:
    """The validator node number this machine's chain folder authors as: 1 for a chain `arann chain init` made
    here; a joined node's own number (A8.2's node.json)."""
    import json as _json
    try:
        rec = _json.loads((Path(chain_root) / "node.json").read_text())
    except (OSError, ValueError):
        return 1
    n = rec.get("validator_node") if isinstance(rec, dict) else None
    return n if isinstance(n, int) and not isinstance(n, bool) else 1


def not_ready(m: Manifest, svc: Service, base_env: Mapping[str, str]) -> str | None:
    """Why `arann launch` would refuse this service right now, or None if it can start. `up` asks this
    before starting a unit, so a service whose founding values or secrets are not there yet WAITS instead
    of being started and crash-looping under KeepAlive. Nothing resolved here is kept."""
    try:
        prepared(m, svc, base_env)
    except LaunchError as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 — anything else the launcher would die on is also a wait
        return f"it cannot launch yet ({type(e).__name__}; run arann launch {m.deployment} {svc.name} to see why)"
    return None


def builds_here(m: Manifest, svc: Service) -> bool:
    """Does arann record what build this service starts as? The Archivist's own code (suite pin source "archivist"),
    run from this checkout: never a toolchain binary (the object store and Datastore emulators are pinned third-party
    tools), never a binary or the console, which record their versions their own way."""
    from .installed import suite_pin
    # named in the suite pin as the Archivist's (an operator's own extra service is not ours to describe)
    if suite_pin().SERVICES.get(svc.name) != "archivist" or not svc.process:
        return False
    try:
        Path(svc.process[0]).resolve().relative_to(Path(m.tools_dir).resolve())
        return False                                     # a toolchain binary
    except ValueError:
        return True


def record_start(m: Manifest, svc: Service, env: Mapping[str, str]) -> Optional[Path]:
    """Write the BUILD.json this start reads (the pid is this process's: exec() keeps it). Never stops a start: a
    record that cannot be made leaves the service reporting "unknown", which is the truth."""
    if "MNEM_BUILD_FILE" not in env:
        return None
    from .installed import build_record, write_build
    from .svccode import active_pin
    try:
        pin = active_pin(m.data, svc.name)
        rec = (build_record(svc.name, root=Path(pin["root"]), release={"version": pin["version"],
                                                                         "commit": pin["commit"]})
               if pin else build_record(svc.name))
        return write_build(m.data, svc.name, rec)
    except Exception:  # noqa: BLE001
        return None


def exec_service(m: Manifest, svc: Service) -> None:   # pragma: no cover — replaces the process
    argv, env, workdir = prepared(m, svc, os.environ)
    record_start(m, svc, env)
    Path(workdir).mkdir(parents=True, exist_ok=True)
    os.chdir(workdir)
    os.execvpe(argv[0], argv, env)
