"""The portal on Cloud Run, configured by the PLATFORM — `uvicorn residents.platform:app` (R12a).

**THE GOVERNED DEPLOY CANNOT CARRY ENV OR SECRETS.** The custodian's `deploy_service` checks out a code book and runs
`gcloud run deploy --source <checkout>`; the ask is shaped by an allowlist (`DEPLOY_SERVICE_PARAM_KEYS`) with no `env`
and no `secrets`, and the tool sets no `--max-instances` or CPU flags. A revision that needed an env var to start
would be one the console could never bring up. So this entry needs NONE: it asks the platform (the OAR dashboard's
answer, `oar/serve.py` `_platform_project` / `_platform_secret`):

- the PROJECT from the metadata server (a short timeout: off Cloud Run there is no metadata server, and a hang there
  would be a revision that never answers its health check);
- every SECRET from that project's Secret Manager by a FIXED name (`SECRET_NAMES`), and the non-secret CONFIG from one
  more (`residents-config`, JSON `{tenant, origin, hands_url}`).

It REFUSES TO START — one clear log line naming what is wrong, then exit — when the project cannot be read, a secret
is missing, short or the same as another, or the config is malformed. Cloud Run then keeps the previous revision
serving. Secret VALUES are never logged, never echoed in an error, and never put in the environment.

`app` is built on first access (PEP 562 `__getattr__`), which is exactly what `uvicorn residents.platform:app` does;
importing this module does nothing on its own (the tests import it with fakes in place).
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Optional

_log = logging.getLogger("residents.platform")

#: The Secret Manager names the portal reads (each at least 32 characters, no two alike).
SECRET_NAMES = {
    "pepper": "residents-login-pepper",             # hashes sign-in codes
    "session_secret": "residents-session-secret",   # signs nothing a client holds; tags sessions
    "key_secret": "residents-key-secret",           # keys the code store by HMAC(email), never the address
    "hands_token": "residents-hands-token",         # the portal's bearer to the hands (= CONCIERGE_RESIDENTS_TOKEN)
}
#: The non-secret configuration, one JSON object: {"tenant", "origin", "hands_url"} (+ optional "proxy_hops", and
#: "hands_hosts" — an explicit list of hosts the hands may live at, when they are not on `*.run.app`).
CONFIG_NAME = "residents-config"
CONFIG_KEYS = frozenset({"tenant", "origin", "hands_url", "proxy_hops", "hands_hosts"})
#: The bearer goes to the hands only: a Cloud Run host, or a host the config names — never an IP literal, this
#: machine, or a platform-internal name (the metadata server above all).
HANDS_SUFFIX = ".run.app"
_DNS_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
_INTERNAL = (".internal", ".local", ".localhost", ".localdomain", ".home.arpa", ".svc", ".cluster.local")
MIN_SECRET = 32

METADATA_PROJECT_URL = "http://metadata.google.internal/computeMetadata/v1/project/project-id"
_PROJECT_ID = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_ORIGIN = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")


class PlatformError(RuntimeError):
    """Why this revision will not start. The message names WHAT is wrong (a secret's NAME, a config key), never a
    value."""


# ---- the platform's two sources -------------------------------------------------------------------------------

def metadata_project(*, get: Optional[Callable[[str, dict, float], str]] = None, timeout: float = 1.5) -> str:
    """The GCP project this container runs in, from the metadata server. `get(url, headers, timeout) -> text` is the
    seam (tests pass a fake)."""
    get = get or _urllib_get
    try:
        got = (get(METADATA_PROJECT_URL, {"Metadata-Flavor": "Google"}, timeout) or "").strip()
    except Exception as e:
        raise PlatformError(f"the metadata server did not answer ({type(e).__name__}); "
                            "this entry runs on Cloud Run only") from None
    if not _PROJECT_ID.fullmatch(got):
        raise PlatformError("the metadata server's project id is not one")
    return got


def _urllib_get(url: str, headers: dict, timeout: float) -> str:
    import urllib.request
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:        # noqa: S310 — the platform's fixed URL
        return r.read(256).decode("ascii", "replace")


def secret_manager_reader(project: str, *, timeout: float = 10.0) -> Callable[[str], str]:
    """`read(name) -> str`: the latest version of one secret of `project`, stripped (so a trailing newline from
    `gcloud secrets create --data-file=-` never makes two instances disagree)."""
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()

    def read(name: str) -> str:
        path = f"projects/{project}/secrets/{name}/versions/latest"
        return client.access_secret_version(name=path, timeout=timeout).payload.data.decode("utf-8").strip()

    return read


# ---- what the portal needs, checked -----------------------------------------------------------------------------

def load(read: Callable[[str], str]) -> dict:
    """Every secret and the config, CHECKED; PlatformError naming the first problem(s) otherwise."""
    problems, values = [], {}
    for field, name in SECRET_NAMES.items():
        try:
            v = read(name)
        except Exception as e:
            problems.append(f"secret {name} could not be read ({type(e).__name__})")
            continue
        if not isinstance(v, str) or len(v) < MIN_SECRET:
            problems.append(f"secret {name} is shorter than {MIN_SECRET} characters")
            continue
        values[field] = v
    seen: dict = {}
    for field, v in values.items():
        if v in seen:
            problems.append(f"secrets {SECRET_NAMES[seen[v]]} and {SECRET_NAMES[field]} are the same; each must be "
                            "its own")
        else:
            seen[v] = field
    try:
        config = _config(read(CONFIG_NAME))
    except PlatformError as e:
        problems.append(str(e))
        config = None
    except Exception as e:
        problems.append(f"secret {CONFIG_NAME} could not be read ({type(e).__name__})")
        config = None
    if problems:
        raise PlatformError("; ".join(problems))
    return {**values, "config": config}


def _config(raw: str) -> dict:
    try:
        cfg = json.loads(raw)
    except (TypeError, ValueError):
        raise PlatformError(f"{CONFIG_NAME} is not JSON") from None
    if not isinstance(cfg, dict):
        raise PlatformError(f"{CONFIG_NAME} is a JSON object")
    extra = set(cfg) - CONFIG_KEYS
    if extra:
        raise PlatformError(f"{CONFIG_NAME} has unknown keys {sorted(extra)}")
    tenant = cfg.get("tenant")
    if not isinstance(tenant, str) or not tenant.strip() or len(tenant) > 80 or re.search(r"[\x00-\x1f\x7f]", tenant):
        raise PlatformError(f"{CONFIG_NAME}: tenant is a name of at most 80 characters")
    origin = cfg.get("origin")
    if not isinstance(origin, str) or not _ORIGIN.fullmatch(origin):
        raise PlatformError(f"{CONFIG_NAME}: origin is https://<host>, nothing after the host")
    allowed = cfg.get("hands_hosts", [])
    if not isinstance(allowed, list) or len(allowed) > 8 or not all(isinstance(h, str) for h in allowed):
        raise PlatformError(f"{CONFIG_NAME}: hands_hosts is a short list of host names")
    for h in allowed:
        if not hands_host_ok(h):
            raise PlatformError(f"{CONFIG_NAME}: hands_hosts names {h!r}, which is not a public DNS name")
    hands = cfg.get("hands_url")
    if not isinstance(hands, str) or not _hands_url_ok(hands, allowed):
        raise PlatformError(f"{CONFIG_NAME}: hands_url is https://<host> on {HANDS_SUFFIX} or in hands_hosts — never "
                            "an IP, this machine, a port, or an internal name")
    hops = cfg.get("proxy_hops", 1)
    if isinstance(hops, bool) or not isinstance(hops, int) or not 0 <= hops <= 4:
        raise PlatformError(f"{CONFIG_NAME}: proxy_hops is 0–4")
    return {"tenant": tenant.strip(), "origin": origin, "hands_url": hands.rstrip("/"), "proxy_hops": hops,
            "hands_hosts": list(allowed)}


def hands_host_ok(host) -> bool:
    """A public DNS name: lower-case labels, a dotted name with an alphabetic TLD (so no IPv4 literal), no ':'
    (so no IPv6 literal or port), not localhost, nothing platform-internal (`*.internal` — the metadata server —
    `*.local`, …), and no label `metadata`."""
    if not isinstance(host, str) or len(host) > 253 or not _DNS_NAME.fullmatch(host):
        return False
    if host == "localhost" or host.endswith(_INTERNAL) or "metadata" in host.split("."):
        return False
    return True


def _hands_url_ok(url: str, allowed: list) -> bool:
    from urllib.parse import urlsplit
    if not url.startswith("https://") or any(c in url for c in "@?#\\ ") or len(url) > 300:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = parts.hostname or ""
    if port is not None or parts.netloc != host or not hands_host_ok(host):
        return False
    path = parts.path or ""
    if not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*/?", path) or any(seg in (".", "..") for seg in path.split("/")):
        return False
    return host.endswith(HANDS_SUFFIX) or host in allowed


def build(*, project: Optional[str] = None, read: Optional[Callable[[str], str]] = None,
          metadata_get: Optional[Callable[[str, dict, float], str]] = None) -> Any:
    """The online portal for the project this container runs in. Raises PlatformError when it must not start."""
    from .directory import HandsDirectory
    from .jobs import HandsJobs
    from .logo import HandsLogo
    from .mailer import HandsMailer
    from .serve import online_app

    project = project or metadata_project(get=metadata_get)
    got = load(read or secret_manager_reader(project))
    cfg = got["config"]
    try:
        directory = HandsDirectory(cfg["hands_url"], got["hands_token"])
        mailer = HandsMailer(cfg["hands_url"], got["hands_token"])
        jobs = HandsJobs(cfg["hands_url"], got["hands_token"])
        # The place's logo (R5c). `online_app` builds one itself only when it builds the directory too; this boot
        # passes its own directory, so it must pass the logo as well, or every page shows the wordmark for good.
        logo = HandsLogo(cfg["hands_url"], got["hands_token"])
        app = online_app(tenant=cfg["tenant"], origin=cfg["origin"], project=project,
                         pepper=got["pepper"].encode("utf-8"), session_secret=got["session_secret"].encode("utf-8"),
                         key_secret=got["key_secret"].encode("utf-8"), mailer=mailer, directory=directory,
                         proxy_hops=cfg["proxy_hops"], jobs=jobs, logo=logo)
    except PlatformError:
        raise
    except Exception as e:
        raise PlatformError(f"the portal could not be built ({type(e).__name__}: {_safe(str(e), got)})") from None
    _log.info("residents: serving %s at %s (project %s, hands %s)", cfg["tenant"], cfg["origin"], project,
              cfg["hands_url"])
    return app


def _safe(text: str, got: dict) -> str:
    """An error message with every secret value cut out (a library may quote what it was given)."""
    for k in SECRET_NAMES:
        v = got.get(k)
        if v:
            text = text.replace(v, "<secret>")
    return text[:300]


# ---- the ASGI entry ---------------------------------------------------------------------------------------------

_built: Any = None


def _app_or_exit() -> Any:
    global _built
    if _built is None:
        try:
            _built = build()
        except PlatformError as e:
            _log.critical("residents: refusing to start: %s", e)
            raise SystemExit(3) from None
    return _built


def __getattr__(name: str) -> Any:            # PEP 562: `uvicorn residents.platform:app` builds on first access
    if name == "app":
        return _app_or_exit()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
