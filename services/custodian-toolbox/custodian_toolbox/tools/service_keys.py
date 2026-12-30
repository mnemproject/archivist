"""A deployed service's OWN key, in Secret Manager (actants-and-invites design §9, Q22; PR I).

A Cloud Run or App Engine service has no lasting disk, so a service that signs keeps its own key in Secret Manager:
the third kind of secret the rule allows (`custodian_toolbox/gcp_secret_checks.py`, which `arann/gcpkeys.py` uses
too). This module is the only place that mints one.

WHAT GOES. Only that service's own key: one raw 32-byte seed, written `0x` + 64 hex. Never a BIP-39 phrase, never a
person's key, a sudo key, a mnemonic or the book keyring. The shared `check_payload(SERVICE_KEY, …)` refuses every
shape of those the bytes can show, and the key is MADE here (`keygen`), never read from anywhere.

WHO MINTS IT, AND WHERE IT LIVES. `mint_service_key` generates the key and sends it over STDIN straight into a new
version of the service's secret, in the service's own project. The key is held in this process's memory for that
moment only (Python cannot wipe bytes: the name is DROPPED after the send, and the memory is freed when the
garbage collector frees it): never on argv (where `ps` shows it), never in an environment variable, a file, a log or the returned
answer, which carries the secret's NAME, its version, an 8-hex fingerprint and the service's public address.

REFUSED, BEFORE ANYTHING IS WRITTEN TO GCP (the payload's shape and the project's wide readers are checked before the
secret is even created; the secret's own policy, which needs the secret to exist, right before the send):
  - no service account, or one that is not DEDICATED to this service: the project's default accounts (Compute,
    App Engine), an account in another project, or one any OTHER deployed service already runs as (the inventory
    says so). A service key readable by a shared account is readable by every service that runs as it.
    WHAT "DEDICATED" CAN SEE: the inventory's `cloudrun_service` records only. Those stamp `service_account` for
    Cloud Run, from `cloudrun_service` 1.7.0 on. So it does NOT see an account shared with an App Engine service,
    with a record older than 1.7.0, or with any workload the toolbox never deployed; and it does not check who may
    IMPERSONATE the account (`iam.serviceAccountUser` / `iam.serviceAccountTokenCreator` on it), which reaches the
    key as surely as a reader binding does. A first wall, not a proof: a live read of the project's services and the
    account's own IAM policy is a follow-up;
  - every refusal of the shared pre-send check: the payload's shape, anyone able to read every secret in the
    project (on it or inherited), and anyone on the secret's own policy the plan does not name.

WHO CAN READ IT. One binding: `roles/secretmanager.secretAccessor` for that one account, on that one secret. On Cloud
Run the binding is made here, after the send; on App Engine it is RENDERED for the operator to run (as App Engine
grants are today), and the service reads the secret from Secret Manager at start through its account.

NOT EVERY SERVICE KEY IS HERE. A person's service deployed from a code book gets a key that writes one book, as a setting of the
service and with no secret (`custodian_toolbox/service_identity.py`, 2026-12-30). This module is for a service with an account
of its own.

HOW THE SERVICE READS IT. Cloud Run: a MOUNTED FILE only (`--update-secrets=/secrets/service-key=<secret>:latest`).
`refuse_service_key_in_env` is the wall `deploy_argv` calls: a service key named in the env form is refused.

RECOVERY: none. A service key is never recovered; it is replaced (a new key, the new address seated, the old one
retired and its secret destroyed).

IF IT IS STOLEN (design §9, "If the service key is stolen"). The thief can do what the service address can: sign as it
on the chain, write its own data book, read what that book's content key opens, and file requests as it. They cannot
govern the namespace, seat anyone, read other books, or act as a person or the custodian. The response: retire the
address, mint a new key and seat the new address, destroy the old secret, rotate the data book's content key. Keys
already delivered are not taken back.

NOT HERE (PR I3 is the mint only): `deploy_service` minting the key itself and recording the service's address, and
the writing service asking for its data book's content keys with its own address (`request_keys`, in memory only).
The design's build order (§10) gives neither a row yet; they are named as follow-ups.
"""
from __future__ import annotations

import re
import secrets as _secrets
import subprocess  # noqa: S404 — the live gcloud runner; argv is a fixed list, never shell=True
from typing import Any, Callable, Iterable, Optional

from .. import gcp_secret_checks as sc
from ..registry import tool

Run = Callable[[list], "tuple[int, str]"]
RunStdin = Callable[[list, bytes], "tuple[int, str]"]
KeyGen = Callable[[], "tuple[bytes, str]"]

#: every service key's secret is named with this prefix, so a deploy can tell one from any other secret
SECRET_PREFIX = "svc-key-"
#: where Cloud Run mounts it, by default
MOUNT_PATH = "/secrets/service-key"
PLATFORMS = ("cloud_run", "app_engine")

_SA = re.compile(r"^([a-z][a-z0-9-]{4,28}[a-z0-9])@([a-z][a-z0-9-]{4,28}[a-z0-9])\.iam\.gserviceaccount\.com$")
_SERVICE = re.compile(r"^[a-z][a-z0-9-]{0,48}[a-z0-9]$")


class ServiceKeyRefused(sc.SecretCheckError):
    """A service key cannot be minted as asked; nothing was sent."""


def secret_name(service: str) -> str:
    return SECRET_PREFIX + service


def mount_arg(service: str, path: str = MOUNT_PATH) -> str:
    """The ONE form a service key reaches a Cloud Run service in: a mounted file."""
    if not path.startswith("/"):
        raise ServiceKeyRefused("a service key is mounted as a file (an absolute path), never an env var")
    return f"{path}={secret_name(service)}:latest"


def refuse_service_key_in_env(secrets: Optional[dict]) -> None:
    """`--update-secrets` takes `ENV=secret:v` (an env var) or `/path=secret:v` (a mounted file). A service key in the
    env form is refused: an env var is in every crash dump, `/proc`, and the revision's own description."""
    for target, ref in (secrets or {}).items():
        # `--update-secrets` is ONE map gcloud splits on `,` (pairs) and `=` (target from ref): a key or value
        # carrying either could smuggle another pair past this check, so neither is allowed in any secret
        for what, text in (("target", target), ("secret", ref)):
            if any(c in str(text) for c in ",="):
                raise ServiceKeyRefused(f"secret {what} {str(text)!r} holds ',' or '=', which gcloud would read as "
                                        f"another secret pair; refused, nothing was deployed")
            if text is None or not str(text).strip():
                raise ServiceKeyRefused(f"a secret {what} is empty ({target!r}={ref!r}); refused, nothing was deployed")
        # a LEADING `^` is gcloud's alternate-delimiter prefix (`^:^A=x:B=y`): it would change how the whole map is
        # split, so no target may start with it
        if str(target).lstrip().startswith("^"):
            raise ServiceKeyRefused(f"secret target {target!r} starts with '^', gcloud's alternate-delimiter prefix; "
                                    f"refused, nothing was deployed")
        # the secret's NAME is the last path segment: `svc-key-x:v` and `projects/<p>/secrets/svc-key-x:v` alike
        name = str(ref).split(":", 1)[0].rstrip("/").rsplit("/", 1)[-1].strip().lower()
        if name.startswith(SECRET_PREFIX) and not str(target).startswith("/"):
            raise ServiceKeyRefused(f"service key {ref!r} is asked as the env var {target!r}; a service key is read "
                                    f"only as a mounted file (e.g. {MOUNT_PATH}). Refused; nothing was deployed")


def refuse_unless_dedicated(*, service: str, project: str, service_account: Optional[str],
                            others: Iterable[dict]) -> str:
    """The account the key is readable by must be this service's own. Returns `serviceAccount:<email>`."""
    if not service_account:
        raise ServiceKeyRefused(f"{service!r} has no service account of its own; a service key needs a DEDICATED "
                                f"one (deploy it with its own account first). Nothing was sent")
    sa = str(service_account).strip().lower()
    m = _SA.match(sa)
    if not m:
        raise ServiceKeyRefused(f"{sa!r} is not a user-made service account (`name@project.iam.gserviceaccount.com`):"
                                f" the default Compute and App Engine accounts are shared by every service in the "
                                f"project. Nothing was sent")
    if m.group(2) != project:
        raise ServiceKeyRefused(f"{sa!r} belongs to project {m.group(2)!r}, not {project!r}; the key is minted for an "
                                f"account of the service's own project. Nothing was sent")
    shared = sorted({str(r.get("service") or r.get("provider_ref") or r.get("name") or r.get("uuid"))
                     for r in others
                     if str(r.get("service_account") or "").strip().lower() == sa
                     and (r.get("service") or r.get("provider_ref") or r.get("name")) != service
                     and r.get("status") != "retired"})
    if shared:
        raise ServiceKeyRefused(f"{sa!r} is also the account of {', '.join(shared)}; a service key must be readable by "
                                f"this service alone. Give {service!r} a dedicated account. Nothing was sent")
    return f"serviceAccount:{sa}"


def default_keygen() -> tuple:  # pragma: no cover — the real thing; the mint body is tested with a double
    """A fresh raw seed and its sr25519 address. The seed lives in memory only."""
    from substrateinterface import Keypair  # noqa: PLC0415 — live-only
    seed = "0x" + _secrets.token_hex(32)
    return seed.encode(), Keypair.create_from_seed(seed).ss58_address


def mint_service_key(*, run: Run, run_stdin: RunStdin, project: str, service: str,
                     service_account: Optional[str], platform: str = "cloud_run",
                     others: Iterable[dict] = (), keygen: KeyGen = default_keygen) -> dict:
    """Mint `service`'s own key into Secret Manager (see the module). Checks first, sends last. Returns the secret's
    name, version, fingerprint, the service's address, the binding made (Cloud Run) or rendered (App Engine), and the
    mount arg; never the key."""
    if platform not in PLATFORMS:
        raise ServiceKeyRefused(f"platform {platform!r} not in {PLATFORMS}")
    if not (isinstance(service, str) and _SERVICE.match(service)):
        raise ServiceKeyRefused(f"{service!r} is not a service name")
    if not project:
        raise ServiceKeyRefused("name the service's project (never the ambient gcloud project)")
    member = refuse_unless_dedicated(service=service, project=project, service_account=service_account,
                                     others=others)
    secret = secret_name(service)
    P = ["--project", project]
    payload, address = keygen()
    try:
        return _mint(run=run, run_stdin=run_stdin, project=project, service=service, platform=platform,
                     member=member, secret=secret, P=P, payload=payload, address=address)
    finally:
        payload = b""                                  # noqa: F841 — the name dropped (bytes cannot be wiped)


def _mint(*, run: Run, run_stdin: RunStdin, project: str, service: str, platform: str, member: str, secret: str,
          P: list, payload: bytes, address: str) -> dict:
    # THE CHECKS THAT NEED NO SECRET come first, before any GCP write: the shared pre-send check's own first two steps
    sc.check_payload(sc.SERVICE_KEY, payload)
    sc.refuse_project_wide_readers(run, project)
    rc, _ = run(["gcloud", "secrets", "describe", secret, *P, "--format=value(name)"])
    created = False
    if rc != 0:
        rc, out = run(["gcloud", "secrets", "create", secret, "--replication-policy=automatic", *P])
        if rc != 0:
            raise ServiceKeyRefused(f"could not create secret {secret}: "
                                    f"{(out.strip().splitlines() or ['exit ' + str(rc)])[-1]}; nothing was sent")
        created = True
    else:
        rc, out = run(["gcloud", "secrets", "versions", "list", secret, "--filter=-state:DESTROYED",
                       "--format=value(name)", *P])
        if rc != 0 or out.strip():
            raise ServiceKeyRefused(f"{secret} already holds a key{'' if rc == 0 else ' (or cannot be listed)'}; a "
                                    f"service key is never overwritten: replace it (a new key, seat the new address, "
                                    f"retire the old one, destroy its secret). Nothing was sent")
    # the whole shared pre-send check again, now that the secret exists (its own policy is readable): THE one check
    sc.presend(run, kind=sc.SERVICE_KEY, payload=payload, project=project, secret=secret, planned={member})
    rc, out = run_stdin(["gcloud", "secrets", "versions", "add", secret, "--data-file", "-", *P], payload)
    if rc != 0:
        raise ServiceKeyRefused(f"gcloud refused the new version of {secret}: "
                                f"{(out.strip().splitlines() or ['exit ' + str(rc)])[-1]}")
    found = re.search(r"Created version \[(\d+)\]", out or "")
    fp = sc.fingerprint(payload)
    grant = ["gcloud", "secrets", "add-iam-policy-binding", secret, "--member", member,
             "--role", sc.ACCESSOR, *P]
    ans: dict = {"tool": "mint_service_key", "service": service, "project": project, "platform": platform,
                 "secret": secret, "created": created, "version": found.group(1) if found else None,
                 "fingerprint": fp, "address": address, "reader": member}
    if platform == "cloud_run":
        rc, said = run(grant)
        if rc != 0:
            ans["status"] = "sent, not granted"
            ans["grant_to_run"] = grant
            ans["note"] = (f"the key is in {secret}, but the reader binding failed "
                           f"({(said.strip().splitlines() or ['exit ' + str(rc)])[-1]}); run the grant, then deploy")
        else:
            ans["status"] = "done"
            ans["granted"] = grant
        ans["mount"] = mount_arg(service)
    else:
        ans["status"] = "sent, grant rendered"
        ans["grant_to_run"] = grant
        ans["note"] = ("App Engine has no secret mount: run the grant, and the service reads "
                       f"{secret} from Secret Manager at start through {member.split(':', 1)[1]}")
    return ans


def _live_run(argv: list) -> tuple:  # pragma: no cover — the real gcloud
    p = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _live_run_stdin(argv: list, data: bytes) -> tuple:  # pragma: no cover — the real gcloud
    p = subprocess.run(argv, input=data, capture_output=True, timeout=120)
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


@tool("mint_service_key")
def _mint_service_key_tool(ctx: Any, *, project: str, service: str, service_account: Optional[str] = None,
                           platform: str = "cloud_run") -> dict:  # pragma: no cover — live wiring
    from .deploy import _deploy_cfg, live_fleet  # noqa: PLC0415 — deploy imports this package's siblings
    others = list(live_fleet(_deploy_cfg(ctx), ctx).raw_records())
    try:
        return mint_service_key(run=_live_run, run_stdin=_live_run_stdin, project=project, service=service,
                                service_account=service_account, platform=platform, others=others)
    except sc.SecretCheckError as e:
        return {"tool": "mint_service_key", "status": "refused", "reason": str(e)}
