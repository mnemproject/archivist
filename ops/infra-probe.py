#!/usr/bin/env python3
"""The custodian infra PROBE — one deterministic entrypoint the infra loop runs each cycle, consolidating
the hand-run health checks of skills/mnem-arann/SKILL.md's "Infrastructure health" table into a single report +
a single act signal (the process exit code) + (optionally) a batch of `service_health` records filed into
the inventory book.

Why this exists: the loop's supervision was a prose checklist a human (or a prompt) executed by hand —
`df`, `systemctl is-active`, an RPC `system_health`, three curls at the index, three canaries — with no
machine-readable rollup and nothing recorded, so "is my custodian healthy?" had no answer that survived a
restart and the status panel could not roll health up per app. This script runs the SAME probes as pure,
injected-I/O check functions (the ops/rpc-pool-watch.py pattern — every external effect is a parameter, so
the logic is unit-testable with no network / no real launchctl), emits a `service_health`-shaped
`CheckResult` per check, and maps the worst status to an exit code the loop keys on:

    0  every check up
    1  any check degraded or unknown   (investigate; not yet an outage)
    2  any check down                  (act — a service / node / canary is broken)

Two modes:
  --json         key-less, safe to run ANYWHERE (default): print the report; no book, no signer.
  --file-health  open the custodian inventory book (the ops/build-panel.py env wiring) + a signer (the
                 ops/verify-durable-write.py mnemonic convention) and FILE one `service_health` yObj per
                 check — change-gated (only checks whose status differs from the book's last-observed get
                 re-filed), one anchor on the last record of the batch. `--refresh-all` forces a full
                 re-file (the loop passes it ~hourly so `checked_at` freshness stays provable).

The heavy canaries (durable-write, index-completeness, rpc-pool) are FLAG-GATED — they need
deployment-specific args (and a signing key, for the durable-write canary), so a bare `--json` run does the
cheap local checks and skips them silently. The per-check rows in SKILL.md remain the diagnosis manual;
this script is the consolidation + the record, not a replacement for reading them when something goes red.

  # cheap local report (no keys):
  ops/infra-probe.py --json --index http://127.0.0.1:8067 --media http://127.0.0.1:8066 \
      --processor http://127.0.0.1:8070 --rpc ws://127.0.0.1:9944 --deployment-name mnem-archives

  # the loop's line — full canaries + file the records:
  MNEM_RPC=… MNEM_INVENTORY_CHANNEL=4 MNEM_MODE=cloud MNEM_OPERATOR_MNEMONIC=… \
  ops/infra-probe.py --file-health --refresh-all --index https://index.mnem.com \
      --canary-durable-write --book <ch4 uuid> --store-ref gs://…-content \
      --canary-completeness --custodian 5Dhi… --rpc-pool wss://rpc.mnemchain.net
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OPS = os.path.join(ROOT, "ops")

# the status vocabulary — the SINGLE source is service_health.STATUSES; a CheckResult status is one of these
# and to_service_health() validates against it, so the probe can never emit a status the record rejects.
sys.path.insert(0, os.path.join(ROOT, "services", "physical"))
from physical.chain_health import verdict as chain_verdict  # noqa: E402
from physical.local_units import launchctl_units  # noqa: E402
from physical.service_health import (  # noqa: E402
    DEGRADED, DOWN, STATUSES, UNKNOWN, UP, build_service_health, worst,
)

APP_ID = "arann"   # every record the prober files is attributed to the custodian app for the fleet rollup


def _iso_now(clock: Callable[[], float] = time.time) -> str:
    return datetime.fromtimestamp(clock(), tz=timezone.utc).isoformat()


def _check(provider_ref: str, status: str, detail: str, *, kind: str,
           checked_at: str) -> dict:
    """One CheckResult. `kind` groups checks in the report (disk/node/chain/…); `status ∈ STATUSES`."""
    if status not in STATUSES:  # a probe bug must not smuggle an unknown status into the record layer
        status = UNKNOWN
    return {"provider_ref": provider_ref, "status": status, "detail": detail,
            "kind": kind, "checked_at": checked_at}


# ---- default injected I/O (real effects; every check takes these as parameters so tests stub them) --------

def _default_get(url: str, *, timeout: float = 10.0) -> tuple[int, Any]:
    """GET a JSON endpoint → (http_status, parsed_body_or_text). A transport failure returns (0, str(err)) —
    a probe never raises on an unreachable service; unreachable IS the gauge value."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw)
            except Exception:  # noqa: BLE001 — /health may return non-JSON; the status code still counts
                return r.status, raw.decode(errors="replace")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except Exception:  # noqa: BLE001
            body = None
        return e.code, body
    except Exception as e:  # noqa: BLE001 — connection refused / DNS / timeout
        return 0, str(e)


def _default_disk(mounts: list[str]) -> dict[str, tuple[int, int]]:
    """{mount: (used_bytes, total_bytes)} via shutil.disk_usage — the local-node variant (remote nodes parse
    `df -k` in a later revision; the pure check_disk takes the dict either way)."""
    out: dict[str, tuple[int, int]] = {}
    for m in mounts:
        try:
            u = shutil.disk_usage(m)
            out[m] = (u.used, u.total)
        except Exception:  # noqa: BLE001 — a bad mount is a check we simply can't make
            out[m] = (0, 0)
    return out


def _default_launchctl_units() -> dict[str, dict]:
    """Observed com.mnem.* launchd units → {label: {loaded, running, last_exit}} (macOS; {} elsewhere).
    The reader lives in physical.local_units, shared with the chain console."""
    return launchctl_units(("com.mnem.",))


def _default_ps() -> list[str]:
    """`ps -eo command` lines — the orphan scan filters these for the known long-running runners."""
    try:
        r = subprocess.run(["ps", "-eo", "command"], capture_output=True, text=True, timeout=10)
        return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    except Exception:  # noqa: BLE001
        return []


# ---- pure checks (all I/O injected) -----------------------------------------------------------------------

def check_disk(usages: dict[str, tuple[int, int]], *, warn: float = 0.80, act: float = 0.90,
               checked_at: str) -> list[dict]:
    """Host disk per mount (check #1). <warn=up · warn–act=degraded · >act=down. `usages` is
    {mount: (used, total)}; a (0, 0) total is an un-probeable mount → unknown."""
    out = []
    for mount in sorted(usages):
        used, total = usages[mount]
        ref = f"disk:{mount}"
        if not total:
            out.append(_check(ref, UNKNOWN, "disk usage unavailable", kind="disk", checked_at=checked_at))
            continue
        frac = used / total
        pct = round(frac * 100, 1)
        if frac > act:
            status, note = DOWN, f"{pct}% used (> {int(act * 100)}% — grow the disk NOW)"
        elif frac >= warn:
            status, note = DEGRADED, f"{pct}% used (>= {int(warn * 100)}% — plan to grow)"
        else:
            status, note = UP, f"{pct}% used"
        out.append(_check(ref, status, note, kind="disk", checked_at=checked_at))
    return out


def check_units(expected: list[str], observed: dict[str, dict], *, checked_at: str) -> list[dict]:
    """Supervised-unit scan (check #10). For each EXPECTED label:
      running (loaded + running, zero last-exit)   → up
      loaded but not running / nonzero last-exit    → down (crashed)
      not loaded at all                             → down (missing — supervision isn't running it)
    `observed` is {label: {loaded: bool, running: Optional[bool], last_exit: Optional[int]}}."""
    out = []
    for label in expected:
        ref = f"unit:{label}"
        info = observed.get(label)
        if not info or not info.get("loaded"):
            out.append(_check(ref, DOWN, "not loaded (missing from supervision)",
                              kind="unit", checked_at=checked_at))
            continue
        last_exit = info.get("last_exit")
        running = info.get("running")
        if running is False:
            out.append(_check(ref, DOWN, f"loaded but not running (last exit {last_exit})",
                              kind="unit", checked_at=checked_at))
        elif last_exit not in (None, 0):
            # the unit IS up right now (KeepAlive restarted it) — a prior crash is evidence to
            # investigate (possibly a crash loop), not a live outage; degraded, never down
            out.append(_check(ref, DEGRADED, f"running with a prior crash (last exit {last_exit})",
                              kind="unit", checked_at=checked_at))
        else:
            out.append(_check(ref, UP, "running", kind="unit", checked_at=checked_at))
    return out


def check_orphans(process_table: list[str], expected_units_running: set[str], *,
                  runners: Optional[dict[str, str]] = None, checked_at: str) -> list[dict]:
    """Orphan-process detection (check #11) — HEURISTIC, never auto-kills. A known long-running runner is
    seen in `ps` but its expected supervising unit is NOT running → it's an orphan (survives no reboot,
    restarts never). Emits `degraded` (a process running outside supervision is a risk, not a hard outage).
    `runners` maps a process-table substring → the unit label that SHOULD be supervising it."""
    runners = runners or {
        "watch-channels.py": "listener",
        "autoapprover": "processor",
    }
    out = []
    for needle, unit_key in sorted(runners.items()):
        seen = any(needle in line for line in process_table)
        if not seen:
            continue
        supervised = any(unit_key in u for u in expected_units_running)
        if not supervised:
            out.append(_check(f"orphan:{needle}", DEGRADED,
                              f"{needle} is running but no {unit_key} unit is supervising it "
                              f"(runs outside launchd/systemd — survives no reboot)",
                              kind="orphan", checked_at=checked_at))
    return out


def classify_acl_status(payload: Any) -> tuple[str, str]:
    """The index /acl/status gauge (part of check #5). `ok:false` (fail-closed) → degraded with the reason;
    an unreachable / non-dict payload → unknown."""
    if not isinstance(payload, dict):
        return UNKNOWN, "acl status unreadable"
    if payload.get("ok"):
        lag = payload.get("cursor_lag")
        return UP, f"acl ok (cursor_lag {lag})" if lag is not None else "acl ok"
    return DEGRADED, f"acl fail-closed: {payload.get('reason', 'unknown')}"


def classify_integrity_status(payload: Any) -> tuple[str, str]:
    """The index /integrity/status gauge (part of check #5). `ok:false` = anchored bytes missing =
    DATA-LOSS posture → DOWN with a SEV note + the alarm count/kinds (SKILL.md 'Content integrity' row).
    An unreachable / non-dict payload → unknown."""
    if not isinstance(payload, dict):
        return UNKNOWN, "integrity status unreadable"
    if payload.get("ok"):
        return UP, "integrity ok (0 alarms)"
    alarms = payload.get("alarms") or []
    kinds = sorted({a.get("kind", "?") for a in alarms if isinstance(a, dict)})
    count = payload.get("alarm_count", len(alarms))
    return DOWN, (f"SEV data-loss: {count} unresolved integrity alarm(s) "
                  f"({', '.join(kinds) if kinds else 'anchored bytes missing'})")


def check_http(name: str, url: Optional[str], *, kind: str,
               classify: Optional[Callable[[int, Any], tuple[str, str]]] = None,
               http_get: Callable[..., tuple[int, Any]] = _default_get,
               checked_at: str) -> Optional[dict]:
    """One HTTP liveness probe (checks #4, #6). `classify(status_code, body) -> (status, detail)` overrides
    the default 200=up / else=down mapping. Returns None when `url` is falsy (the endpoint wasn't configured
    for this deployment — skip, don't invent a check)."""
    if not url:
        return None
    ref = f"{kind}:{url}"
    code, body = http_get(url)
    if classify is not None:
        status, detail = classify(code, body)
    elif code == 200:
        status, detail = UP, "200"
    elif code == 0:
        status, detail = DOWN, f"unreachable ({body})"
    else:
        status, detail = DOWN, f"HTTP {code}"
    return _check(ref, status, detail, kind=kind, checked_at=checked_at)


def check_index(url: Optional[str], *, http_get: Callable[..., tuple[int, Any]] = _default_get,
                checked_at: str) -> list[dict]:
    """Index health + the two fail-closed gauges (check #5). Three sub-checks under `index:<host>`:
      /health        → up on 200, down otherwise (the process is answering at all)
      /acl/status    → classify_acl_status (ok:false → degraded)
      /integrity/status → classify_integrity_status (ok:false → DOWN, SEV)"""
    if not url:
        return []
    base = url.rstrip("/")
    host = base.split("://", 1)[-1]
    out = []

    code, _ = http_get(f"{base}/health")
    out.append(_check(f"index:{host}", UP if code == 200 else DOWN,
                      "200" if code == 200 else (f"unreachable" if code == 0 else f"HTTP {code}"),
                      kind="index", checked_at=checked_at))

    _, acl_body = http_get(f"{base}/acl/status")
    st, detail = classify_acl_status(acl_body)
    out.append(_check(f"index-acl:{host}", st, detail, kind="index", checked_at=checked_at))

    _, integ_body = http_get(f"{base}/integrity/status")
    st, detail = classify_integrity_status(integ_body)
    out.append(_check(f"index-integrity:{host}", st, detail, kind="index", checked_at=checked_at))
    return out


def check_chain(rpc: Optional[str], *, prev_head: Optional[int] = None,
                system_health: Optional[Callable[[str], dict]] = None,
                head_number: Optional[Callable[[str], int]] = None,
                checked_at: str) -> Optional[dict]:
    """Chain liveness (check #3). Compares the head height against `prev_head` (from --state) and folds in
    peers / isSyncing from `system_health`:
      advancing + peers >= 1                → up
      syncing (isSyncing true)              → degraded
      stuck (head <= prev_head) / 0 peers   → down
    Both RPC calls are injected; a raise on either → down (the node isn't answering). The observed head
    rides back on the result under `head` (popped by probe_all into the --state file) so persisting it
    costs no second RPC round-trip."""
    if not rpc:
        return None
    ref = f"chain:{rpc}"
    try:
        health = system_health(rpc) if system_health else {}
        head = head_number(rpc) if head_number else None
    except Exception as e:  # noqa: BLE001 — an unreachable node is a gauge value
        return _check(ref, DOWN, f"rpc error: {e}", kind="chain", checked_at=checked_at)
    peers = int(health.get("peers", 0)) if isinstance(health, dict) else 0
    syncing = bool(health.get("isSyncing")) if isinstance(health, dict) else False
    # the rule lives in physical.chain_health so the chain console judges a chain the same way
    status, detail = chain_verdict(peers=peers, syncing=syncing, head=head, prev_head=prev_head)
    c = _check(ref, status, detail, kind="chain", checked_at=checked_at)
    if head is not None:
        c["head"] = int(head)
    return c


def run_canary(name: str, argv: list[str], *, run: Callable[..., Any] = subprocess.run,
               checked_at: str) -> dict:
    """Run a verify-* script as a subprocess and map its exit code to a status (checks #7, #8). Exit 0 → up;
    non-zero → down, carrying the last non-empty stderr line as the detail (the script's named cause). A
    launch failure (script missing / not executable) → down with the OSError."""
    ref = f"canary:{name}"
    try:
        proc = run(argv, capture_output=True, text=True, timeout=180)
    except Exception as e:  # noqa: BLE001 — a launch failure is a down verdict, not a crash
        return _check(ref, DOWN, f"could not run canary: {e}", kind="canary", checked_at=checked_at)
    if proc.returncode == 0:
        return _check(ref, UP, "canary passed", kind="canary", checked_at=checked_at)
    stderr = (proc.stderr or "").strip().splitlines()
    last = stderr[-1] if stderr else (proc.stdout or "").strip().splitlines()[-1:] or ["(no output)"]
    detail = last[-1] if isinstance(last, list) else last
    return _check(ref, DOWN, f"exit {proc.returncode}: {detail}", kind="canary", checked_at=checked_at)


def run_rpc_pool(rpc_urls: list[str], *, run: Callable[..., Any] = subprocess.run,
                 checked_at: str) -> Optional[dict]:
    """RPC-pool gauge (check #9): drive ops/rpc-pool-watch.py --json and carry its recommendation. A
    `scale-up` recommendation (a node down/slow) → degraded (evidence to act, surfaced not auto-actioned);
    anything else → up. `rpc_urls` empty → skip (return None)."""
    if not rpc_urls:
        return None
    ref = "rpc-pool"
    argv = [sys.executable, os.path.join(_OPS, "rpc-pool-watch.py"), "--json"]
    for u in rpc_urls:
        argv += ["--rpc", u]
    try:
        proc = run(argv, capture_output=True, text=True, timeout=120)
    except Exception as e:  # noqa: BLE001
        return _check(ref, UNKNOWN, f"could not run rpc-pool-watch: {e}", kind="canary", checked_at=checked_at)
    action = None
    try:
        action = (json.loads(proc.stdout).get("recommendation") or {}).get("action")
    except Exception:  # noqa: BLE001 — fall back to the exit code below
        pass
    if action == "scale-up":
        return _check(ref, DEGRADED, "rpc-pool recommends scale-up (a node down/slow)",
                      kind="canary", checked_at=checked_at)
    if proc.returncode != 0:
        return _check(ref, DEGRADED, f"rpc-pool-watch exit {proc.returncode}",
                      kind="canary", checked_at=checked_at)
    return _check(ref, UP, f"rpc-pool healthy (recommendation: {action or 'hold'})",
                  kind="canary", checked_at=checked_at)


# ---- unit-label derivation --------------------------------------------------------------------------------

def expected_units(deployment_name: Optional[str], *, service_records: Optional[list[dict]] = None,
                   prefix: str = "com.mnem.arann") -> list[str]:
    """The set of launchd/systemd labels the deployment SHOULD have supervised — the arann-install.sh
    convention `com.mnem.arann.<deployment>.{listener,processor}` (ops/arann-install.sh) ∪ any unit named on
    an inventory `service` record (the `unit`/`label` field). Deterministic, de-duplicated, sorted."""
    labels: set[str] = set()
    if deployment_name:
        safe = "".join(c if (c.isalnum() or c == "-") else "-" for c in deployment_name)
        for role in ("listener", "processor"):
            labels.add(f"{prefix}.{safe}.{role}")
    for rec in (service_records or []):
        for field in ("unit", "label", "systemd_unit"):
            v = rec.get(field)
            if v:
                labels.add(str(v))
    return sorted(labels)


# ---- the report + the exit code ---------------------------------------------------------------------------

def probe_all(cfg: dict, *, http_get: Callable[..., tuple[int, Any]] = _default_get,
              disk: Callable[[list[str]], dict[str, tuple[int, int]]] = _default_disk,
              units_observed: Callable[[], dict[str, dict]] = _default_launchctl_units,
              process_table: Callable[[], list[str]] = _default_ps,
              run: Callable[..., Any] = subprocess.run,
              system_health: Optional[Callable[[str], dict]] = None,
              head_number: Optional[Callable[[str], int]] = None,
              clock: Callable[[], float] = time.time) -> dict:
    """Run every configured check and return the report:
        {checks: [CheckResult…], overall: status, heads: {rpc: head}, generated_at: iso}
    `cfg` keys (all optional): mounts, index_url, media, processor, dispatcher, coordinator, rpc,
    prev_heads (from --state), rpc_pool, canaries ([{name, argv}]), deployment_name, service_records."""
    at = _iso_now(clock)
    checks: list[dict] = []

    checks += check_disk(disk(cfg.get("mounts") or ["/"]), checked_at=at)

    checks += check_index(cfg.get("index_url"), http_get=http_get, checked_at=at)

    # media FIRST and on its own terms: the vendored Rust gateway (vendor/mnem-media-server http.rs
    # build_router) exposes NO health route — its surface is the permalink/stream routes only, so an
    # unmatched GET / answers 404 from a perfectly healthy process. Liveness there = "the socket answers
    # HTTP at all"; only a transport failure (code 0) is down. Probing /healthz would mark every healthy
    # media server down.
    media_url = cfg.get("media")
    c = check_http("media", media_url.rstrip("/") + "/" if media_url else None, kind="media",  # ship-closure: optional (a URL from the probe config, not a file path)
                   classify=lambda code, body: ((DOWN, f"unreachable ({body})") if code == 0
                                                else (UP, f"answering (HTTP {code})")),
                   http_get=http_get, checked_at=at)
    if c:
        checks.append(c)

    for kind, url in (("processor", cfg.get("processor")),
                      ("wake-dispatch", cfg.get("dispatcher")), ("coordinator", cfg.get("coordinator"))):
        c = check_http(kind, (url.rstrip("/") + "/healthz") if url else None,
                       kind=kind, http_get=http_get, checked_at=at)
        if c:
            checks.append(c)

    heads: dict[str, int] = {}
    prev_heads = cfg.get("prev_heads") or {}
    for rpc in (cfg.get("rpc") or []):
        c = check_chain(rpc, prev_head=prev_heads.get(rpc), system_health=system_health,
                        head_number=head_number, checked_at=at)
        if c:
            # the head check_chain already observed rides back on the result — persist it for the next
            # --state diff without a second RPC round-trip (pop: the CheckResult stays a pure status row)
            head = c.pop("head", None)
            if head is not None:
                heads[rpc] = head
            checks.append(c)

    # supervised-unit scan + orphan detection
    expected = expected_units(cfg.get("deployment_name"), service_records=cfg.get("service_records"))
    observed = units_observed()
    if expected:
        unit_checks = check_units(expected, observed, checked_at=at)
        checks += unit_checks
        running = {label.rsplit(".", 1)[-1] for label, info in observed.items()
                   if info.get("loaded") and info.get("running") is not False}
        checks += check_orphans(process_table(), running, checked_at=at)

    # flag-gated canaries
    for canary in (cfg.get("canaries") or []):
        checks.append(run_canary(canary["name"], canary["argv"], run=run, checked_at=at))
    pool = run_rpc_pool(cfg.get("rpc_pool") or [], run=run, checked_at=at)
    if pool:
        checks.append(pool)

    overall = worst(c["status"] for c in checks)
    return {"generated_at": at, "overall": overall, "heads": heads, "checks": checks}


def exit_code(report: dict) -> int:
    """0 all up · 1 any degraded/unknown · 2 any down (the loop's act signal)."""
    statuses = {c["status"] for c in report["checks"]}
    if DOWN in statuses:
        return 2
    if DEGRADED in statuses or UNKNOWN in statuses:
        return 1
    return 0


def to_service_health(check: dict) -> dict:
    """A CheckResult → a schema-valid `service_health` yObj (app_id='arann'). Deterministic uuid on
    provider_ref (build_service_health), so re-filing supersedes and a change-check is a trivial compare."""
    return build_service_health(check["provider_ref"], check["status"],
                                checked_at=check["checked_at"], detail=check.get("detail"),
                                app_id=APP_ID)


# ---- --state (previous head heights) + --file-health filing -----------------------------------------------

def _load_state(path: Optional[str]) -> dict:
    if not path or not os.path.exists(path):
        return {}
    try:
        return json.load(open(path))
    except Exception:  # noqa: BLE001 — a corrupt state file is a first-run, not a fatal
        return {}


def _save_state(path: Optional[str], heads: dict) -> None:
    if not path or not heads:
        return
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"heads": heads}, f)
    except Exception:  # noqa: BLE001 — losing the state file only costs one advancement diff
        pass


def changed_checks(checks: list[dict], last_by_ref: dict[str, str], *, refresh_all: bool) -> list[dict]:
    """The checks to FILE this cycle: with --refresh-all, all of them; otherwise only those whose status
    differs from the book's last-observed status for the same provider_ref (churn control — a 30-min cycle
    filing every check unconditionally is commit noise)."""
    if refresh_all:
        return list(checks)
    return [c for c in checks if last_by_ref.get(c["provider_ref"]) != c["status"]]


def file_health(report: dict, *, refresh_all: bool, keyfile: Optional[str]) -> int:
    """Open the inventory book (build-panel env wiring) + a signer (verify-durable-write mnemonic), then file
    the changed `service_health` records with ONE anchor on the last of the batch. Returns the count filed."""
    # local imports keep the pure/testable path free of substrate-interface
    import importlib.util

    bp_spec = importlib.util.spec_from_file_location("_build_panel", os.path.join(_OPS, "build-panel.py"))
    build_panel = importlib.util.module_from_spec(bp_spec)
    bp_spec.loader.exec_module(build_panel)
    inv = build_panel._build_stack_from_env()   # read wiring; we add a signer below

    from substrateinterface import Keypair  # noqa: PLC0415 — heavyweight, only on the write path

    # the durable-write signer convention: MNEM_OPERATOR_MNEMONIC or --keyfile's mnemonic
    mnemonic = os.environ.get("MNEM_OPERATOR_MNEMONIC")
    if not mnemonic and keyfile:
        d = json.load(open(os.path.expanduser(keyfile)))
        for path in (("mnemonic",), ("sr25519_mnemonic",), ("secretPhrase",), ("sudo", "secretPhrase")):
            cur = d
            try:
                for k in path:
                    cur = cur[k]
                if isinstance(cur, str):
                    mnemonic = cur
                    break
            except (KeyError, TypeError):
                continue
    if not mnemonic:
        raise SystemExit("--file-health needs a signer: set MNEM_OPERATOR_MNEMONIC or pass --keyfile")
    signer = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)

    last_by_ref = {r.get("provider_ref"): r.get("status")
                   for r in inv.list_service_health() if r.get("provider_ref")}
    to_file = changed_checks(report["checks"], last_by_ref, refresh_all=refresh_all)
    if not to_file:
        return 0
    committed_at = report["generated_at"]
    for i, check in enumerate(to_file):
        yobj = to_service_health(check)
        inv.file_service_health(yobj, signer=signer, committed_at=committed_at,
                                anchor=(i == len(to_file) - 1))   # one anchor on the last record
    return len(to_file)


def _render_text(report: dict) -> str:
    lines = [f"infra probe @ {report['generated_at']} — overall: {report['overall'].upper()}"]
    pip = {UP: "🟢", DEGRADED: "🟡", DOWN: "🔴", UNKNOWN: "⚪"}
    for c in report["checks"]:
        lines.append(f"  {pip.get(c['status'], '?')} {c['provider_ref']}: {c['status']} — {c['detail']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Consolidated custodian infra probe; files service_health + "
                                             "returns an exit code the loop acts on.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--deployment-name", default=None, help="derive the expected unit labels")
    ap.add_argument("--index-url", "--index", dest="index_url", default=None)
    ap.add_argument("--media", default=None)
    ap.add_argument("--processor", default=None)
    ap.add_argument("--dispatcher", default=None, help="wake-dispatch base url")
    ap.add_argument("--coordinator", default=None)
    ap.add_argument("--mount", action="append", default=None, dest="mounts", help="disk mount, repeatable")
    ap.add_argument("--rpc", action="append", default=None, help="chain rpc for liveness, repeatable")
    ap.add_argument("--state", default=None, help="json holding previous head heights (chain-advance diff)")
    # flag-gated canaries
    ap.add_argument("--canary-durable-write", action="store_true")
    ap.add_argument("--book", default=None, help="durable-write canary book (ch4 uuid)")
    ap.add_argument("--store-ref", default=os.environ.get("MNEM_CLOUD_STORE_REF"))
    ap.add_argument("--canary-completeness", action="store_true")
    ap.add_argument("--custodian", action="append", default=[], help="completeness-canary custodian ss58")
    ap.add_argument("--rpc-pool", action="append", default=[], help="rpc-pool endpoint, repeatable")
    # output / filing
    ap.add_argument("--json", action="store_true", help="print the report as JSON (default text)")
    ap.add_argument("--file-health", action="store_true", help="file service_health records into the book")
    ap.add_argument("--refresh-all", action="store_true", help="file every check (not just changed)")
    ap.add_argument("--keyfile", default=None, help="signer mnemonic json (or MNEM_OPERATOR_MNEMONIC)")
    args = ap.parse_args(argv)

    state = _load_state(args.state)
    canaries = []
    if args.canary_durable_write:
        cargv = [sys.executable, os.path.join(_OPS, "verify-durable-write.py"),
                 "--index", args.index_url or "", "--book", args.book or ""]
        if args.store_ref:
            cargv += ["--store-ref", args.store_ref]
        canaries.append({"name": "durable-write", "argv": cargv})
    if args.canary_completeness:
        cargv = [sys.executable, os.path.join(_OPS, "verify-index-completeness.py"),
                 "--index", args.index_url or "", "--quiet"]
        if args.rpc:
            cargv += ["--rpc", args.rpc[0]]
        for cu in args.custodian:
            cargv += ["--custodian", cu]
        canaries.append({"name": "index-completeness", "argv": cargv})

    cfg = {
        "mounts": args.mounts, "index_url": args.index_url, "media": args.media,
        "processor": args.processor, "dispatcher": args.dispatcher, "coordinator": args.coordinator,
        "rpc": args.rpc, "prev_heads": state.get("heads", {}), "rpc_pool": args.rpc_pool,
        "canaries": canaries, "deployment_name": args.deployment_name,
    }

    # chain liveness needs live RPC calls — wire them lazily so a --json run without --rpc imports nothing heavy.
    # peers/isSyncing come from the raw `system_health` JSON-RPC (not on the mnembook client surface); the head
    # number comes from the mnembook client (its finality-aware head reader).
    system_health = head_number = None
    if args.rpc:
        _si_cache: dict[str, Any] = {}

        def _si(url):
            if url not in _si_cache:
                from substrateinterface import SubstrateInterface  # noqa: PLC0415
                _si_cache[url] = SubstrateInterface(url=url)
            return _si_cache[url]

        def system_health(url):  # noqa: F811 — the live variant
            res = _si(url).rpc_request("system_health", [])
            return res.get("result", res) if isinstance(res, dict) else res

        def head_number(url):  # noqa: F811
            _mb = os.path.join(ROOT, "services", "mnembook")
            if _mb not in sys.path:
                sys.path.insert(0, _mb)
            from mnembook.client import MnembookClient  # noqa: PLC0415
            return MnembookClient(_si(url)).chain_head_number()

    report = probe_all(cfg, system_health=system_health, head_number=head_number)
    _save_state(args.state, report["heads"])

    if args.file_health:
        n = file_health(report, refresh_all=args.refresh_all, keyfile=args.keyfile)
        report["filed_health_records"] = n

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_render_text(report))
        if args.file_health:
            print(f"filed {report.get('filed_health_records', 0)} service_health record(s)")

    return exit_code(report)


if __name__ == "__main__":
    raise SystemExit(main())
