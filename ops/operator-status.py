#!/usr/bin/env python3
"""Operator status panel — a refreshable, human-facing dashboard of a live deployment.

Probes the chain (RPC), the stack services (ports), and the deployment record, then renders a
graphical-ish **Markdown** dashboard (`OPERATOR_STATUS.md`) the operator can keep open in a docs/preview
panel. The archivist regenerates it after meaningful actions (provision, create book, grant, commit, add a
node, drain the outbox) so the operator always knows: their address + roles, what's running and where,
the block height, the books + how many copies exist, and what needs attention.

  live:   operator-status.py --rpc ws://127.0.0.1:9944 --name family-archive --mode local \
              --address 5Dhi... --media 127.0.0.1:8066 --index 127.0.0.1:8800 --out OPERATOR_STATUS.md
  demo:   operator-status.py --demo            # render a representative panel to stdout (no live probing)

`render_status(dict) -> str` is pure (stdlib only) and is what makes it "look good"; `collect_status(...)`
does the I/O and degrades gracefully (every probe is best-effort → "—" / "unreachable", never a crash)."""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import re
import socket
import sys

# Show at most this many of YOUR books. The chain may hold MILLIONS of channels — we never enumerate them;
# we read the per-account membership reverse-index (bounded to you) and still cap the displayed list. Per-book
# DETAIL (arikuris, the content tree, exact copy count) is loaded lazily when a book is opened, not here.
MAX_BOOKS_SHOWN = 50

# ---- Custody & Preservation (Phase 5) ----
# The closed-vocabulary edge predicates carried on a storage record (Phase 4). Inlined as strings so the
# panel stays stdlib-only (it must not import the content service).
STORED_ON = "custody:storedOn"        # storage record -> the book whose bytes the medium holds
SEALED_ON = "custody:sealedOn"        # credential record -> the device that seals/holds the secret
REPLICATES = "identity:replicates"    # replica record -> the source it copies
# Default media service-life by kind (years), OVERRIDDEN by an explicit `media_lifetime` (ISO-8601, "P5Y")
# on the record. Media degrades + interfaces go obsolete; these drive the migration-due alert.
MEDIA_LIFETIME_YEARS = {"harddisk": 5, "tape": 20, "vault": 10, "cloud_object_store": 5, "other": 5}
DEFAULT_LIFETIME_YEARS = 5
# A medium counts as a retained COPY in these states; decommissioned/lost are not copies.
COPY_STATUSES = ("online", "offline", "archived")
# Re-derive root_kuri from each medium at least this often (the fixity cadence) — twice a year by default.
FIXITY_CADENCE_DAYS = 180

# let `import mnembook` work when run from the repo (the typed chain-read client lives in services/mnembook)
_SVC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "services", "mnembook")
if os.path.isdir(_SVC) and _SVC not in sys.path:
    sys.path.insert(0, _SVC)


# ---------- presentation helpers ----------
def dot(state) -> str:
    """A status pip. True/'up'->green, False/'down'->red, None/'n/a'->grey, 'warn'->yellow."""
    if state in (True, "up"):
        return "🟢"
    if state in (False, "down"):
        return "🔴"
    if state in ("warn", "degraded"):
        return "🟡"
    return "⚪"


def _short(s, head=6, tail=4):
    """Abbreviate a long hash/address: 5DhiQjDR...VDsu."""
    if not s or not isinstance(s, str) or len(s) <= head + tail + 1:
        return s or "—"
    return f"{s[:head]}…{s[-tail:]}"


# ---------- Complete infrastructure (the inventory census, rendered) ----------
# The operator's WHOLE infrastructure lives in the seven inventory folders. The panel shows every folder
# (so nothing the operator runs is invisible) plus the census verdict — whether the inventory is a
# COMPLETE, CONSISTENT account of what's running. The verdict itself is computed by `physical.census`
# (single source of truth) and carried in the local inventory record; the panel only RENDERS it, staying
# stdlib-only and doing zero chain reads (same contract as the preservation section).
FOLDER_ORDER = ("principals", "addresses", "devices", "services", "locations", "storage", "credentials")
FOLDER_ICON = {"principals": "🪪", "addresses": "🔑", "devices": "💻", "services": "🧩",
               "locations": "📍", "storage": "💾", "credentials": "🔐"}
INFRA_CAP = 12  # items shown per folder before "… +N"


def _ytype_name(ytype) -> str:
    """`/ytypes/machine/` -> `machine` (stdlib-only; the panel must not import the content service)."""
    return (ytype or "").strip("/").split("/")[-1] if isinstance(ytype, str) else ""


def _infra_item(folder: str, y: dict) -> dict:
    """A display row for one catalogued record — a `label` + a short `detail`, picked by folder so each
    kind reads naturally (an address by its ss58 + class, a disk by kind + status, a service by what it
    runs on)."""
    join = lambda *xs: " · ".join(str(x) for x in xs if x)
    if folder == "principals":
        prof = y.get("profile") or {}                      # self-declared "who" (role/email/org)
        return {"label": y.get("display_name") or (prof.get("full_name")) or y.get("principal_id") or "—",
                "detail": join(y.get("principal_kind"), prof.get("role"), prof.get("email"),
                               prof.get("organization"), f"{len(y.get('proof', []))} keys")}
    if folder == "addresses":
        return {"label": _short(y.get("address")), "detail": join(y.get("key_class"), y.get("status"))}
    if folder == "devices":
        where = _edge_target(y, "spatial:within")          # "what is WHERE"
        return {"label": y.get("label") or y.get("name") or "—",
                "detail": join(y.get("device_kind"), y.get("os"), y.get("model"),
                               ("@ " + where) if where else None)}
    if folder == "services":
        return {"label": y.get("label") or y.get("name") or "—",
                "detail": join("runs on " + _edge_target(y, "custody:runsOn") if _edge_target(y, "custody:runsOn") else None)}
    if folder == "locations":
        return {"label": y.get("label") or y.get("name") or "—", "detail": y.get("place_kind") or ""}
    if folder == "storage":
        return {"label": y.get("label") or y.get("name") or "—",
                "detail": join(y.get("storage_kind"), y.get("status"))}
    if folder == "credentials":
        return {"label": y.get("label") or y.get("name") or "—", "detail": y.get("credential_kind") or ""}
    return {"label": y.get("label") or y.get("name") or _short(y.get("uuid")), "detail": _ytype_name(y.get("ytype"))}


def build_infrastructure(folders, census=None) -> dict:
    """Build the render-ready infrastructure view from the local inventory record's catalogued records.

    `folders`: folder-name -> list of catalogued yObjs (the seven inventory folders). `census`: the
    serialized `physical.census` verdict (`accounted`/`summary`/`missing`/`dangling`/`misfiled`) if it has
    been run, else None. Returns per-folder counts + display items (in canonical order), the total, and
    the census verdict pass-through."""
    folders = folders or {}
    view = {"folders": [], "total": 0, "accounted": None, "summary": None,
            "issues": {"missing": {}, "dangling": [], "misfiled": []}}
    for f in FOLDER_ORDER:
        recs = folders.get(f, []) or []
        view["folders"].append({"folder": f, "count": len(recs), "items": [_infra_item(f, r) for r in recs]})
        view["total"] += len(recs)
    if census is not None:
        view["accounted"] = bool(census.get("accounted"))
        view["summary"] = census.get("summary")
        view["issues"] = {"missing": census.get("missing") or {}, "dangling": census.get("dangling") or [],
                          "misfiled": census.get("misfiled") or []}
    return view


# ---------- Custody & Preservation (Phase 5): pure, inventory-sourced alert computation ----------
def _parse_date(d):
    """A date from a YYYY-MM-DD (or longer ISO) string, or a date passed through. None if unparseable."""
    if isinstance(d, _dt.date):
        return d
    if not isinstance(d, str) or not d:
        return None
    try:
        return _dt.date.fromisoformat(d[:10])
    except ValueError:
        return None


def _lifetime_years(rec) -> int:
    """The medium's service life in years — an explicit `media_lifetime` ("P5Y") wins, else the kind
    default, else `DEFAULT_LIFETIME_YEARS`."""
    m = rec.get("media_lifetime")
    if isinstance(m, str):
        mm = re.match(r"^P(\d+)Y$", m.strip())
        if mm:
            return int(mm.group(1))
    return MEDIA_LIFETIME_YEARS.get(rec.get("storage_kind"), DEFAULT_LIFETIME_YEARS)


def _edge_target(rec, predicate):
    """The `yobj` of the first `graph[]` edge with this predicate, or None."""
    for e in rec.get("graph", []) or []:
        if e.get("predicate") == predicate:
            return e.get("yobj")
    return None


def preservation_alerts(media, *, now, fixity_cadence_days: int = FIXITY_CADENCE_DAYS) -> dict:
    """Compute the Custody & Preservation alerts PURELY from inventory-sourced storage records (the Phase 4
    yObjs) — no chain reads. `media` is a list of storage-record dicts; `now` is the clock (a date or ISO
    string — the caller owns it, mirroring the Phase 4 ops). Returns per-medium + per-book annotations and
    the four alert lists:
      - **migration_due** (per medium): a live copy older than its service life.
      - **fixity_overdue** (per medium): a live copy whose last verify (or, until first verify, its
        accession) is older than the cadence.
      - **under_replicated** (per book): a book held by < 2 live copies.
      - **offline_only** (per book): a book with at least one copy but none ONLINE.
    plus human-readable `attention` lines."""
    today = _parse_date(now)
    annotated, migration_due, fixity_overdue = [], [], []
    groups: dict = {}
    for rec in media or []:
        uuid = rec.get("uuid")
        kind = rec.get("storage_kind")
        status = rec.get("status")
        is_copy = status in COPY_STATUSES
        book = _edge_target(rec, STORED_ON) or rec.get("fixity_anchor")
        anchor = rec.get("fixity_anchor")
        acc = _parse_date(rec.get("accessioned_at"))
        life = _lifetime_years(rec)
        age_years = round((today - acc).days / 365.25, 1) if (today and acc) else None
        m_due = bool(is_copy and age_years is not None and age_years > life)
        # the fixity baseline is the last explicit verify; until then, ingest (accession) proved the bytes
        baseline = _parse_date(rec.get("last_verified")) or acc
        f_over = bool(is_copy and today is not None
                      and (baseline is None or (today - baseline).days > fixity_cadence_days))
        if m_due:
            migration_due.append(uuid)
        if f_over:
            fixity_overdue.append(uuid)
        annotated.append({"uuid": uuid, "kind": kind, "status": status, "book": book, "anchor": anchor,
                          "age_years": age_years, "lifetime_years": life,
                          "last_verified": rec.get("last_verified"), "is_copy": is_copy,
                          "is_replica": _edge_target(rec, REPLICATES) is not None,
                          "migration_due": m_due, "fixity_overdue": f_over})
        if is_copy and anchor:
            g = groups.setdefault(anchor, {"anchor": anchor, "book": book, "replicas": 0, "online": 0})
            g["replicas"] += 1
            if status == "online":
                g["online"] += 1

    books, under, offline = [], [], []
    for g in groups.values():
        g["under_replicated"] = g["replicas"] < 2
        g["offline_only"] = g["replicas"] >= 1 and g["online"] == 0
        if g["under_replicated"]:
            under.append(g["book"])
        if g["offline_only"]:
            offline.append(g["book"])
        books.append(g)

    by_uuid = {m["uuid"]: m for m in annotated}
    attention = []
    for g in books:
        if g["under_replicated"]:
            attention.append(f"`{_short(g['book'], 14, 6)}` is under-replicated ({g['replicas']} copy) — "
                             f"replicate it (≥ 2; at least one online).")
        elif g["offline_only"]:
            attention.append(f"`{_short(g['book'], 14, 6)}` is offline-only ({g['replicas']} copies, none "
                             f"online) — bring a copy online or fetch the medium to serve.")
    for uuid in migration_due:
        m = by_uuid[uuid]
        attention.append(f"Medium `{_short(uuid, 8, 4)}` ({m['kind']}) is past its {m['lifetime_years']}y "
                         f"service life ({m['age_years']}y) — migrate to fresh media.")
    for uuid in fixity_overdue:
        m = by_uuid[uuid]
        last = m["last_verified"] or "never (since accession)"
        attention.append(f"Medium `{_short(uuid, 8, 4)}` ({m['kind']}) fixity overdue (last: {last}) — "
                         f"re-verify it re-derives the root.")

    return {"media": annotated, "books": books, "migration_due": migration_due,
            "fixity_overdue": fixity_overdue, "under_replicated": under, "offline_only": offline,
            "attention": attention}


# the credential kind that custodies a book's read/content (decryption) key — the seal of the read boundary
READ_KEY_KINDS = ("encryption_key",)
# the chain SIGNING/identity keys — lose them and you lose control of the chain + your books (can't sign,
# can't anchor, can't grant). Backing these up is as critical as the read key.
SUBSTRATE_KEY_KINDS = ("seed", "node_key", "grandpa_key", "session_keystore")


def _credential_has_custody(cred) -> bool:
    """True iff a credential records WHERE the secret is backed up — an off-system custody edge
    (`custody:sealedOn` a device, or `custody:storedOn` a storage vessel). A credential with no such edge is
    a PLACEHOLDER: it says the key EXISTS/was registered, not that it has been backed up. This is what gives
    the creation-time gate teeth — `found_deployment` registers per-book keys WITHOUT a location, so they
    read as PENDING until the operator confirms the backup by recording its custody edge."""
    for e in cred.get("graph", []) or []:
        if e.get("predicate") in (SEALED_ON, STORED_ON):
            return True
    return False


def key_custody_alerts(credentials, *, has_unsealed_master: bool) -> dict:
    """C7: the OFF-SYSTEM KEY-BACKUP warnings — PURE, inventory-sourced, no chain reads. These are
    INSISTENT and PERSISTENT by design: computed fresh every refresh, so a warning keeps firing on every
    panel until the backup is actually RECORDED in the inventory — it cannot be dismissed, only resolved.
    A machine loss with no off-system backup is unrecoverable, so the skill must keep raising these after
    every inventory write until clear. Two kinds of key, BOTH must be backed up:

    - **content read key** — content is sealed, so the read key IS the archive (no replica/fixity can bring
      it back). Backed up ⇔ an ACTIVE `credential` of kind `encryption_key` that records its off-system
      custody LOCATION (a `custody:sealedOn`/`storedOn` edge).
    - **substrate signing keys** — the chain keys (sudo/operator seed, validator/session/grandpa). Lose them
      and you lose control of the chain + every book (can't sign/anchor/grant). Backed up ⇔ an ACTIVE
      `credential` of a chain-key kind (`seed`/`node_key`/`grandpa_key`/`session_keystore`) with a location.
    - **unsealed physical master** (optional belt-and-suspenders) — a plaintext copy off-system, so even a
      TOTAL key loss is recoverable. `has_unsealed_master` is the operator's recorded yes/no.

    THREE states per key, because a mere credential ROW is not a backup (founding auto-registers a locationless
    placeholder the moment it mints a key): MISSING (no active credential) · PENDING (an active credential
    exists but records no off-system custody LOCATION — the key was minted/registered but the operator has not
    yet confirmed WHERE it's backed up) · BACKED-UP (active + a custody edge). Both PENDING and MISSING keep the
    ⛔ firing; only recording the custody location silences it. A credential records CUSTODY (where it's backed
    up, a fingerprint) — never the secret bytes. Returns `{has_key_escrow, has_substrate_backup,
    read_key_pending, substrate_pending, has_unsealed_master, backed_up, attention}`; `backed_up` is True only
    when BOTH keys record a location (the condition that finally silences the insistence)."""
    creds = list(credentials or [])

    def _active(kinds, *, located):
        return any(c.get("credential_kind") in kinds and c.get("status", "active") == "active"
                   and (not located or _credential_has_custody(c)) for c in creds)

    has_escrow = _active(READ_KEY_KINDS, located=True)
    has_substrate_backup = _active(SUBSTRATE_KEY_KINDS, located=True)
    # PENDING = an active credential exists but records no location yet (registered, not confirmed-backed-up).
    read_pending = not has_escrow and _active(READ_KEY_KINDS, located=False)
    substrate_pending = not has_substrate_backup and _active(SUBSTRATE_KEY_KINDS, located=False)
    attention = []
    if read_pending:
        attention.append("⛔ CONFIRM THE CONTENT READ KEY BACKUP — it is registered but records NO off-system "
                         "location. Back the key up off-system now, then record WHERE (a `custody:sealedOn`/"
                         "`storedOn` edge on its `encryption_key` credential). Until you do, losing this "
                         "machine makes every sealed byte permanently unrecoverable. This persists until recorded.")
    elif not has_escrow:
        attention.append("⛔ BACK UP THE CONTENT READ KEY off-system, now — it is NOT recorded as backed up "
                         "(`credential` of kind `encryption_key`). Until you do, losing this machine makes "
                         "every sealed byte permanently unrecoverable. This warning persists until recorded.")
    if substrate_pending:
        attention.append("⛔ CONFIRM THE SUBSTRATE KEY BACKUP — the chain seed / validator / session / grandpa "
                         "key is registered but records NO off-system location. Back it up off-system now, then "
                         "record WHERE (a `custody:sealedOn`/`storedOn` edge). Lose it and you lose control of "
                         "the chain and your books (can't sign, anchor, or grant). This persists until recorded.")
    elif not has_substrate_backup:
        attention.append("⛔ BACK UP THE SUBSTRATE KEYS off-system, now — the chain seed / validator / "
                         "session / grandpa keys are NOT recorded as backed up (a `seed`/`*_key` "
                         "`credential`). Lose them and you lose control of the chain and your books "
                         "(can't sign, anchor, or grant). This warning persists until recorded.")
    if not has_unsealed_master:
        attention.append("🗝️ No unsealed physical master recorded — a total key loss would be "
                         "unrecoverable. Keep a plaintext master copy off-system (design §10) and record it.")
    return {"has_key_escrow": has_escrow, "has_substrate_backup": has_substrate_backup,
            "read_key_pending": read_pending, "substrate_pending": substrate_pending,
            "has_unsealed_master": bool(has_unsealed_master),
            "backed_up": has_escrow and has_substrate_backup, "attention": attention}


# ---------- Stage 3 (Custodian Observability): services-health + index-load, pure inventory/gauge-sourced ----------
# The status vocabulary the prober's `service_health` records + the fleet rollup use (best→worst). Inlined as
# strings (the panel stays stdlib-only, never imports the physical service). `worst()` is re-implemented here
# so the render can compute its own headline pip without a cross-service import — one tiny ordering, no drift.
HEALTH_ORDER = {"down": 3, "degraded": 2, "unknown": 1, "up": 0}


def _worst_health(statuses) -> str:
    """The worst status across a set — down > degraded > unknown > up; empty (nothing to be unhealthy) = up.
    Mirrors `physical.service_health.worst` but stdlib-only, so the panel owns no cross-service import."""
    seen = [s for s in statuses if s in HEALTH_ORDER]
    return max(seen, key=lambda s: HEALTH_ORDER[s]) if seen else "up"


def _age_seconds(checked_at, now) -> Optional[float]:
    """Seconds between a record's `checked_at` (ISO) and `now` (epoch seconds OR an ISO string). Best-effort:
    an unparseable / absent timestamp yields None (rendered "—", never a crash) — the prober owns the format."""
    ts = _epoch(checked_at)
    n = now if isinstance(now, (int, float)) else _epoch(now)
    if ts is None or n is None:
        return None
    return n - ts


def _epoch(v) -> Optional[float]:
    """An epoch-seconds float from either an epoch number or an ISO-8601 string (the two the gauges emit)."""
    if isinstance(v, (int, float)):
        return float(v)
    if not isinstance(v, str) or not v:
        return None
    try:
        return _dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def services_health_view(health_records, fleet, *, now, stale_after_s: int = 3600) -> dict:
    """The 🩺 Services-health section, computed PURELY from the prober's `service_health` records + the fleet
    rollup — no chain, no probe (the prober did the probing; this is the render projection). `now` is the
    clock (epoch seconds or ISO — the caller owns it). Returns:

      {overall, rows: [{provider_ref, status, app_id, checked_at, age, stale, detail}, …],
       orphans, unattributed_books, attention}

    STALENESS is the load-bearing bit: a record whose `checked_at` is older than `stale_after_s` means the
    PROBER itself likely stopped filing — so its last-known `up` is no longer trustworthy. A stale row renders
    ⚪ (unknown) and raises an attention line ("the prober may be down"), because a health panel that silently
    shows stale greens is worse than one that admits it can't see. `overall` is worst-wins over the LIVE
    (non-stale) statuses, with stale rows counted as `unknown` (they degrade, never falsely pass)."""
    fleet = fleet or {}
    rows, effective = [], []
    for h in health_records or []:
        checked_at = h.get("checked_at")
        age = _age_seconds(checked_at, now)
        stale = age is not None and age > stale_after_s
        status = h.get("status", "unknown")
        rows.append({"provider_ref": h.get("provider_ref"), "status": status,
                     "app_id": h.get("app_id"), "checked_at": checked_at, "age": age,
                     "stale": stale, "detail": h.get("detail")})
        effective.append("unknown" if stale else status)   # a stale green must not count as up
    rows.sort(key=lambda r: (-HEALTH_ORDER.get("unknown" if r["stale"] else r["status"], 0),
                             r["provider_ref"] or ""))       # worst + stale first, so the eye lands on trouble
    orphans = list(fleet.get("orphan_services", []) or [])
    unattributed = list(fleet.get("unattributed_books", []) or [])
    overall = _worst_health(effective)

    attention = []
    for r in rows:
        if r["stale"]:
            age_h = f"{r['age'] / 3600:.1f}h" if r["age"] is not None else "unknown age"
            attention.append(f"🩺 `{r['provider_ref']}` health is stale ({age_h} old) — the prober itself may "
                             f"be down; its last status can't be trusted (`ops/infra-probe.py`).")
    for r in rows:
        if not r["stale"] and r["status"] in ("down", "degraded"):
            attention.append(f"{dot(r['status'])} `{r['provider_ref']}` is {r['status']}"
                             + (f" — {r['detail']}" if r.get("detail") else "") + ".")
    if orphans:
        attention.append(f"⚠️ {len(orphans)} orphan service(s) run outside supervision "
                         f"({', '.join(str(o) for o in orphans[:3])}) — attribute or stop them.")
    if unattributed:
        attention.append(f"⚠️ {len(unattributed)} book(s) with no backing application "
                         f"({', '.join(str(b) for b in unattributed[:3])}) — file the application record.")
    return {"overall": overall, "rows": rows, "orphans": orphans,
            "unattributed_books": unattributed, "attention": attention}


def index_metrics_view(metrics, acl_status, integrity_status, *, top_n: int = 5) -> dict:
    """The 📈 Index-load section, computed PURELY from the index's best-effort gauges (design §1.4 `/metrics`
    + `/acl/status` + `/integrity/status`). EVERY section/key is optional — the gauges are scraped best-effort
    and any of them can be absent — so this is defensively lenient: a missing section yields empty rows, never
    a KeyError. Returns:

      {top_channels: [{channel_id, total, read, write, list, deny}, …],   # top_n by total request count
       watcher: {last_sweep, slowest_channels: [top_n by avg_duration_s]},
       acl: {ok, reason, cursor_lag, heartbeat_age_seconds},
       integrity: {ok, alarm_count}, attention}

    ATTENTION fires on the postures the custodian must act on: ACL projection not ok (reads may misdirect),
    integrity not ok (a data-loss posture — the sev matters), and a high DENY share on a channel (an ACL or
    keying problem showing up as traffic that keeps getting refused).

    Source preference: the CUMULATIVE `persisted` section (flush table + live unflushed tail — totals
    across restarts) when the index has ever flushed, else the since-start `requests` section (a fresh
    node, flushing disabled, or a Datastore index — there the two are the same number). Rendering the
    since-last-flush window here would make the busiest channel look idle right after a flush."""
    metrics = metrics or {}
    channels = ((metrics.get("persisted") or {}).get("channels")
                or (metrics.get("requests") or {}).get("channels") or {})
    rows = []
    for cid, c in channels.items():
        c = c or {}
        rd, wr, ls = (c.get("read") or {}), (c.get("write") or {}), (c.get("list") or {})
        reads = rd.get("ok", 0) + rd.get("deny", 0)
        writes = wr.get("ok", 0) + wr.get("deny", 0)
        lists = ls.get("ok", 0) + ls.get("deny", 0)
        # every class: a closed index counts a refused unsigned listing as `list_unsigned` (resolve_, recent_)
        deny = sum(v.get("deny", 0) for v in c.values() if isinstance(v, dict))
        total = c.get("total", reads + writes + lists)
        rows.append({"channel_id": cid, "total": total, "read": reads, "write": writes,
                     "list": lists, "deny": deny})
    rows.sort(key=lambda r: (-r["total"], str(r["channel_id"])))   # busiest channel first
    top_channels = rows[:top_n]

    watcher = metrics.get("watcher") or {}
    wchans = watcher.get("channels") or []
    slowest = sorted(wchans, key=lambda w: -(w.get("avg_duration_s") or 0))[:top_n]
    slowest_rows = [{"channel_id": w.get("channel_id"), "book_uuid": w.get("book_uuid"),
                     "avg_duration_s": w.get("avg_duration_s"), "refresh_count": w.get("refresh_count"),
                     "last_outcome": w.get("last_outcome")} for w in slowest]

    acl_status = acl_status or {}
    acl = {"ok": acl_status.get("ok"), "reason": acl_status.get("reason"),
           "cursor_lag": acl_status.get("cursor_lag"),
           "heartbeat_age_seconds": acl_status.get("heartbeat_age_seconds")}
    integrity_status = integrity_status or {}
    alarms = integrity_status.get("alarms")
    alarm_count = (integrity_status.get("alarm_count")
                   if integrity_status.get("alarm_count") is not None
                   else (len(alarms) if isinstance(alarms, list) else 0))
    integrity = {"ok": integrity_status.get("ok"), "alarm_count": alarm_count}

    attention = []
    if acl_status and acl["ok"] is False:
        attention.append(f"🔴 ACL projection is NOT ok"
                         + (f" — {acl['reason']}" if acl.get("reason") else "")
                         + " — reads may misdirect until it recovers (`GET /acl/status`).")
    if integrity_status and integrity["ok"] is False:
        attention.append(f"🔴 Index integrity is NOT ok ({integrity['alarm_count']} alarm(s)) — a data-loss "
                         f"posture; inspect `GET /integrity/status` (a refresh dropped a path).")
    for r in top_channels:                                   # a channel whose traffic is mostly denied
        if r["total"] >= 20 and r["deny"] / r["total"] > 0.5:
            attention.append(f"🟡 channel `{r['channel_id']}` denies "
                             f"{r['deny']}/{r['total']} requests — likely an ACL / keying problem.")
    return {"top_channels": top_channels,
            "watcher": {"last_sweep": watcher.get("last_sweep"), "slowest_channels": slowest_rows},
            "acl": acl, "integrity": integrity, "attention": attention}


def reconcile_inventory(panel: dict, book: dict) -> dict:
    """A3: drift between the LOCAL panel and the on-chain inventory BOOK — PURE (stdlib; the panel never
    imports the content service). `panel` and `book` are `{folder: [asset id, …]}` (the panel's claimed
    records vs `PrincipalBook.assets_by_folder()`); compare by the same id (the asset stem). The book is the
    source of truth: an id in the panel but NOT the book = unfiled/unanchored growth (the run's failure mode
    — it grew the infra + updated the panel but left the book behind); an id in the book but not the panel =
    a stale panel. Returns `{divergent, folders:{folder:{only_in_panel, only_in_book}}, attention}`."""
    folders: dict = {}
    attention: list = []
    for f in sorted(set(panel) | set(book)):
        only_panel = sorted(set(panel.get(f, [])) - set(book.get(f, [])))
        only_book = sorted(set(book.get(f, [])) - set(panel.get(f, [])))
        if only_panel or only_book:
            folders[f] = {"only_in_panel": only_panel, "only_in_book": only_book}
            if only_panel:
                attention.append(f"⚠️ Inventory drift `{f}/`: {len(only_panel)} record(s) in the panel but "
                                 f"NOT on-chain ({only_panel[:3]}) — file + anchor them (record_growth), the "
                                 f"book is the source of truth.")
            if only_book:
                attention.append(f"Inventory drift `{f}/`: {len(only_book)} on-chain record(s) missing from "
                                 f"the panel ({only_book[:3]}) — refresh the panel from the book.")
    return {"divergent": bool(folders), "folders": folders, "attention": attention}


def render_status(s: dict) -> str:
    """Pure render: status dict -> Markdown dashboard. Stdlib only, safe to unit-test."""
    dep = s.get("deployment", {})
    you = s.get("you", {})
    ch = s.get("chain", {})
    overall = s.get("overall", "unknown")
    overall_label = {"healthy": "🟢 healthy", "degraded": "🟡 needs attention",
                     "down": "🔴 down", "unknown": "⚪ unknown"}.get(overall, overall)

    out = []
    w = out.append
    w(f"# 🗄️ {dep.get('name', 'archive')} — Operator Status")
    w("")
    w(f"**{overall_label}** · `{dep.get('mode', '—')}` · chain **{ch.get('name', '—')}** · "
      f"refreshed {dep.get('refreshed', '—')}")
    w("")

    # ---- You ----
    w("## 👤 You")
    w("")
    w("| | |")
    w("|---|---|")
    w(f"| **Address** | `{you.get('address', '—')}` |")
    if you.get("principal"):
        w(f"| Principal | {you['principal']} |")
    w(f"| Roles | {' · '.join(you.get('roles', [])) or '—'} |")
    w(f"| Balance | {you.get('balance', '—')} |")
    w(f"| Keys (custody, never the secret) | {you.get('keys_note', '—')} |")
    w("")

    # ---- Chain ----
    w(f"## ⛓️ Chain {dot(ch.get('rpc_up'))}")
    w("")
    w("| | |")
    w("|---|---|")
    w(f"| Name / id | {ch.get('name', '—')} (`{ch.get('id', '—')}`) |")
    rpc_state = "reachable" if ch.get("rpc_up") else "unreachable"
    topo = ch.get("rpc_topology")
    w(f"| RPC | `{ch.get('rpc', '—')}` — {dot(ch.get('rpc_up'))} {rpc_state}"
      + (f" · {topo}" if topo else "") + " |")
    adv = "advancing ✓" if ch.get("advancing") else "⚠️ not advancing"
    w(f"| Block | best **#{ch.get('best', '—')}** · finalized **#{ch.get('finalized', '—')}** ({adv}) |")
    sync = "syncing…" if ch.get("syncing") else "idle"
    w(f"| Sync | {sync} · {ch.get('peers', '—')} peers |")
    sudo = f"`{ch.get('sudo', '—')}`" + (" — **you**" if ch.get("sudo_is_you") else "")
    w(f"| Sudo | {sudo} |")
    nodes = ch.get("nodes", [])
    if nodes:
        node_str = "; ".join(f"{dot(n.get('up'))} {n['name']} ({n.get('role', '?')}"
                             + (", ⚠️ ephemeral" if n.get("ephemeral") else "") + ")" for n in nodes)
        validators = [n for n in nodes if n.get("role") == "validator"]
        redundancy = " · ⚠️ sole authority, no redundancy (add a node/replica)" if len(validators) == 1 else ""
        w(f"| Nodes | {len(nodes)} · {node_str}{redundancy} |")
    w(f"| Identity | genesis `{_short(ch.get('genesis'), 8, 4)}` · spec_version {ch.get('spec_version', '—')} |")
    w("")

    # ---- Services ----
    w("## 🧩 Services")
    w("")
    w("| service | status | endpoint | notes |")
    w("|---|---|---|---|")
    for svc in s.get("services", []):
        st = svc.get("status", "n/a")
        # "internal" = up but NOT reachable from where the panel runs (e.g. a VM-internal index bound to
        # localhost on the cloud box) — show it up, not a false red; a socket probe from here can't see it.
        label = {"up": "🟢 up", "down": "🔴 down", "n/a": "⚪ not deployed",
                 "internal": "🟢 up (internal — not probeable from here)"}.get(st, st)
        w(f"| {svc.get('name', '—')} | {label} | {svc.get('endpoint', '—')} | {svc.get('notes', '')} |")
    w("")

    # ---- Services health (Stage 3: the prober's per-service liveness + fleet rollup) ----
    sh = s.get("services_health")
    if sh:
        w(f"## 🩺 Services health {dot(sh.get('overall'))}")
        w("")
        w("_Last-observed liveness per service (from `ops/infra-probe.py`) + the per-app fleet rollup. A "
          "stale row means the prober itself may be down — its status can't be trusted._")
        w("")
        rows = sh.get("rows", [])
        if rows:
            w("| service | status | app | checked | detail |")
            w("|---|---|---|---|---|")
            for r in rows:
                st = "unknown (stale)" if r.get("stale") else r.get("status", "unknown")
                pip = dot("unknown" if r.get("stale") else r.get("status"))
                age = r.get("age")
                checked = (f"{age / 3600:.1f}h ago" if isinstance(age, (int, float))
                           else (r.get("checked_at") or "—"))
                w(f"| `{r.get('provider_ref', '—')}` | {pip} {st} | {r.get('app_id') or '—'} | "
                  f"{checked} | {r.get('detail') or ''} |")
        else:
            w("_No service_health records yet — the prober hasn't filed a cycle._")
        w("")
        n_orph, n_unatt = len(sh.get("orphans", [])), len(sh.get("unattributed_books", []))
        w(f"{dot(not n_orph)} **{n_orph}** orphan service(s) · {dot(not n_unatt)} **{n_unatt}** "
          f"unattributed book(s)")
        w("")

    # ---- Index load (Stage 3: the index's observability gauges) ----
    ix = s.get("index_metrics")
    if ix:
        w("## 📈 Index load")
        w("")
        acl, integ = ix.get("acl", {}), ix.get("integrity", {})
        acl_ok, integ_ok = acl.get("ok"), integ.get("ok")
        lag = acl.get("cursor_lag")
        acl_pip = f"{dot(acl_ok)} ACL projection {'ok' if acl_ok else ('not ok' if acl_ok is False else 'n/a')}" \
                  + (f" (lag {lag})" if lag is not None else "")
        integ_pip = f"{dot(integ_ok)} integrity {integ.get('alarm_count', 0)} alarm(s)"
        w(f"{acl_pip} · {integ_pip}")
        w("")
        top = ix.get("top_channels", [])
        if top:
            w("| channel | reads | writes | lists | denies |")
            w("|---|---|---|---|---|")
            for r in top:
                w(f"| `{r.get('channel_id', '—')}` | {r.get('read', 0)} | {r.get('write', 0)} | "
                  f"{r.get('list', 0)} | {r.get('deny', 0)} |")
            w("")
        watcher = ix.get("watcher", {})
        ls = watcher.get("last_sweep") or {}
        if ls:
            line = (f"last sweep {ls.get('duration_s', '—')}s / {ls.get('books_refreshed', '—')} books")
            slow = watcher.get("slowest_channels", [])
            if slow and slow[0].get("avg_duration_s") is not None:
                sc = slow[0]
                line += f"; slowest refresh: ch{sc.get('channel_id')} avg {sc.get('avg_duration_s')}s"
            w(f"_{line}_")
            w("")

    # ---- Infrastructure (the complete inventory census) ----
    infra = s.get("infrastructure")
    if infra:
        w("## 🏗️ Infrastructure")
        w("")
        w("_Everything you run, from your inventory's seven folders (no chain queries)._")
        w("")
        acc = infra.get("accounted")
        if acc is True:
            w(f"{dot(True)} **accounted** — {infra.get('total', 0)} records across 7 folders are a "
              f"complete, consistent census of the deployment.")
        elif acc is False:
            w(f"{dot(False)} **not accounted** — {infra.get('summary') or 'see ⚠️ Attention'}")
        else:
            w(f"⚪ {infra.get('total', 0)} records across 7 folders _(census not run — see "
              f"`ops/inventory-eval.py`)._")
        w("")
        w("| folder | count | items |")
        w("|---|---|---|")
        for fv in infra.get("folders", []):
            shown = fv.get("items", [])[:INFRA_CAP]
            cell = "; ".join(it["label"] + (f" ({it['detail']})" if it.get("detail") else "")
                             for it in shown) or "—"
            extra = fv["count"] - INFRA_CAP
            if extra > 0:
                cell += f" … +{extra}"
            w(f"| {FOLDER_ICON.get(fv['folder'], '')} {fv['folder']} | {fv['count']} | {cell} |")
        w("")

    # ---- Books ----
    tot = s.get("totals", {})
    w("## 📚 Books")
    w("")
    books = s.get("books", [])
    if books:
        w("_Only the books you're related to (from the on-chain membership reverse-index) — not all channels._")
        w("")
        w("| book | channel | your role | root_kuri | copies |")
        w("|---|---|---|---|---|")
        for b in books:
            copies = b.get("copies", "—")
            risk = " ⚠️ at risk" if b.get("at_risk") else (" ✓" if isinstance(copies, int) and copies >= 2 else "")
            w(f"| {b.get('name', '—')} | {b.get('channel', '—')} | {b.get('role', '—')} | "
              f"`{_short(b.get('root_kuri'), 10, 4)}` | {copies}{risk} |")
    else:
        w("_No books you're related to (or address not known)._")
    w("")
    w(f"**Totals:** {tot.get('books', '—')} books · {tot.get('channels', '—')} channels · "
      f"{tot.get('arikuris', '—')} arikuris · outbox {s.get('outbox_pending', '—')} pending")
    w("")

    # ---- Custody & Preservation ----
    pres = s.get("preservation")
    if pres:
        w("## 🛡️ Custody & Preservation")
        w("")
        w("_Responsibility at a glance — age + fixity + copies, read from your inventory's storage records "
          "(no chain queries)._")
        w("")
        n_ur, n_md = len(pres.get("under_replicated", [])), len(pres.get("migration_due", []))
        n_fo, n_oo = len(pres.get("fixity_overdue", [])), len(pres.get("offline_only", []))
        pip = lambda n: dot(not n)  # green when zero outstanding, red otherwise
        w(f"{pip(n_ur)} **{n_ur}** under-replicated · {pip(n_md)} **{n_md}** migration-due · "
          f"{pip(n_fo)} **{n_fo}** fixity-overdue · {pip(n_oo)} **{n_oo}** offline-only")
        w("")
        media = pres.get("media", [])
        if media:
            w("| medium | kind | status | book | age | last verified | flags |")
            w("|---|---|---|---|---|---|---|")
            for m in media:
                flags = []
                if m.get("migration_due"):
                    flags.append("⏳ migrate")
                if m.get("fixity_overdue"):
                    flags.append("🔁 verify")
                if m.get("is_replica"):
                    flags.append("🔗 replica")
                age = f"{m['age_years']}y" if m.get("age_years") is not None else "—"
                row_status = ("🟢 " if m.get("status") == "online" else "") + str(m.get("status", "—"))
                w(f"| `{_short(m.get('uuid'), 8, 4)}` | {m.get('kind', '—')} | {row_status} | "
                  f"`{_short(m.get('book'), 12, 6)}` | {age} | {m.get('last_verified') or '—'} | "
                  f"{' '.join(flags) or '✓'} |")
            w("")

    # ---- Attention ----
    att = s.get("attention", [])
    if att:
        w("## ⚠️ Attention")
        w("")
        for a in att:
            w(f"- {a}")
        w("")

    w("---")
    w(f"_Refresh: `ops/operator-status.py …` (the archivist re-runs this after provision / book / grant / "
      f"commit / node / drain). Generated {dep.get('refreshed', '—')}._")
    return "\n".join(out) + "\n"


# ---------- live probing (best-effort; never raises) ----------
def _port_up(endpoint: str, timeout=2.0) -> bool:
    try:
        host, _, port = endpoint.partition(":")
        with socket.create_connection((host or "127.0.0.1", int(port)), timeout=timeout):
            return True
    except Exception:  # noqa: BLE001 — a probe is best-effort
        return False


def _rpc_topology(url: str) -> str:
    """An HONEST label for the RPC endpoint: a LOCAL node the operator runs vs a REMOTE hosted RPC they only
    CONNECT to (a joiner runs no node — it fetches over the host's RPC + media gateway). Pure URL parsing — no
    probe, no chain read. Prevents the panel from implying you run a node you merely connect to."""
    from urllib.parse import urlparse
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost", "::1", "") or host.startswith("127."):
        return "local node (you run it)"
    return "hosted RPC (you connect; the host runs the node — you run none here)"


def collect_status(*, name, mode, rpc_url, inventory=None, rescan_books=False, refreshed=None) -> dict:
    """Build the render dict. LIGHT on the chain BY DESIGN: a fixed handful of status reads (O(1)) — never an
    enumeration, never per-book — so a refresh costs the same whether the chain has 3 channels or 3 million.
    SERVICES + BOOKS come from the local INVENTORY record (the skill maintains it as services/books are
    created; a commit updates a book's cached root_kuri/copies). Per-book chain DETAIL loads when a book is
    opened, not here. Pass rescan_books=True for an EXPLICIT, on-demand refresh of the book list from the
    bounded on-chain membership reverse-index (this address only, capped) — not the routine refresh. Every
    probe is guarded; missing data -> '—', never a crash."""
    inv = inventory or {}
    address = inv.get("address")
    s = {
        "deployment": {"name": name, "mode": mode, "refreshed": refreshed or "now"},
        "you": {"address": address or "—", "principal": inv.get("principal"),
                "roles": list(inv.get("roles", [])), "balance": "—", "keys_note": inv.get("keys_note", "—")},
        "chain": {"rpc": rpc_url, "rpc_up": False, "best": "—", "finalized": "—", "advancing": False,
                  "syncing": None, "peers": "—", "nodes": list(inv.get("nodes", []))},
        "services": list(inv.get("services", [])),   # from INVENTORY (local) — zero chain reads
        "books": list(inv.get("books", [])),          # from INVENTORY (local; cached root_kuri/copies)
        "totals": {"books": len(inv.get("books", []))},
        "outbox_pending": inv.get("outbox_pending", "—"), "attention": [], "overall": "unknown",
    }
    s["chain"]["rpc_topology"] = _rpc_topology(rpc_url)   # honest: a node YOU run vs a hosted RPC you connect to
    sub = None
    try:
        from substrateinterface import SubstrateInterface  # noqa: PLC0415 (lazy)
        sub = SubstrateInterface(url=rpc_url)
        s["chain"]["rpc_up"] = True
    except Exception as e:  # noqa: BLE001
        s["attention"].append(f"Chain RPC `{rpc_url}` unreachable — start the node ({e.__class__.__name__}).")
        s["overall"] = "down"
    if sub is not None:
        ch = s["chain"]
        # --- LIGHT status: a fixed O(1) set of reads, independent of #channels / #books ---
        ch["name"] = _try(lambda: sub.rpc_request("system_chain", [])["result"]) or "—"
        ch["best"] = _try(lambda: sub.get_block_number(sub.get_chain_head()))
        ch["finalized"] = _try(lambda: sub.get_block_number(sub.get_chain_finalised_head()))
        h = _try(lambda: sub.rpc_request("system_health", [])["result"]) or {}
        ch["peers"] = h.get("peers", "—")
        ch["syncing"] = h.get("isSyncing")
        ch["advancing"] = isinstance(ch["best"], int) and isinstance(ch["finalized"], int) and ch["finalized"] > 0
        ch["genesis"] = _try(lambda: sub.get_block_hash(0)) or "—"
        sudo = _try(lambda: str(sub.query("Sudo", "Key").value))
        if sudo:
            ch["sudo"] = sudo
            ch["sudo_is_you"] = (sudo == address)
        if address:
            bal = _try(lambda: sub.query("System", "Account", [address]).value["data"]["free"])
            if isinstance(bal, int):
                s["you"]["balance"] = f"{bal / 10**12:.3f} MAI"
        tc = _try(lambda: sub.query("Metarium", "TotalChannels").value)  # COUNTER — one read, for scale context
        if tc is not None:
            s["totals"]["channels"] = tc
        if ch["rpc_up"] and not ch["advancing"]:
            s["attention"].append("Chain reachable but finality isn't advancing — check validators / session keys.")
        # --- OPTIONAL, on-demand: refresh the book list from the BOUNDED membership reverse-index ---
        if rescan_books and address:
            mc = _try(lambda: _mnembook(sub))
            memberships = _try(lambda: mc.books_for_address(address)) if mc else None  # bounded to YOU
            if memberships is not None:
                s["totals"]["books"] = len(memberships)
                s["books"] = [{"name": _try(lambda c=ci: mc.book_uuid_of(c)) or "—", "channel": ci, "role": role,
                               "root_kuri": _try(lambda c=ci: mc.channel_commit_head(c)) or "—", "copies": "—"}
                              for ci, role in memberships[:MAX_BOOKS_SHOWN]]
                if len(memberships) > MAX_BOOKS_SHOWN:
                    s["attention"].append(f"You're related to {len(memberships)} books — showing "
                                          f"{MAX_BOOKS_SHOWN}; open a book for detail.")
    # --- service liveness: socket probes only (NO chain) ---
    # skip "n/a" (not deployed) and "internal" (up but not reachable from here, e.g. a VM-internal service);
    # an internal service keeps its recorded status rather than being falsely flipped to "down".
    for svc in s["services"]:
        ep = svc.get("endpoint", "")
        if svc.get("status") not in ("n/a", "internal") and ":" in ep:
            up = _port_up(ep)
            svc["status"] = "up" if up else "down"
            if not up:
                s["attention"].append(f"{svc['name']} is down ({ep}).")
    # --- risks from the inventory-cached copy counts ---
    for b in s["books"]:
        c = b.get("copies")
        if isinstance(c, int) and c < 2:
            b["at_risk"] = True
            s["attention"].append(f"`{b.get('name', 'book')}` has {c} copy — add a node/replica (2 = good, 3 = best).")
    # --- Infrastructure (the complete inventory census): folders + verdict from the local record ---
    infra_in = inv.get("infrastructure")
    if infra_in:
        s["infrastructure"] = build_infrastructure(infra_in.get("folders"), infra_in.get("census"))
        if s["infrastructure"]["accounted"] is False:
            iss = s["infrastructure"]["issues"]
            for folder, keys in (iss.get("missing") or {}).items():
                if keys:
                    s["attention"].append(
                        f"Inventory under-counts **{folder}**: {len(keys)} live item(s) not catalogued "
                        f"({', '.join(map(str, keys[:5]))}) — accession them so all infrastructure is accounted.")
            if iss.get("dangling"):
                s["attention"].append(
                    f"Inventory has {len(iss['dangling'])} dangling edge(s) — a pointer into nothing "
                    f"({', '.join(map(str, iss['dangling'][:5]))}).")
            if iss.get("misfiled"):
                s["attention"].append(f"Inventory has {len(iss['misfiled'])} mis-filed record(s) — "
                                      f"wrong folder for their function.")

    # --- Custody & Preservation (Phase 5): inventory-sourced storage records, no chain reads ---
    media = list(inv.get("media", []))
    if media:
        s["preservation"] = preservation_alerts(media, now=_dt.date.today())
        s["attention"].extend(s["preservation"]["attention"])
    # --- Key custody (C7): the read key IS the archive — warn when escrow / unsealed master is absent ---
    s["key_custody"] = key_custody_alerts(inv.get("credentials", []),
                                          has_unsealed_master=bool(inv.get("unsealed_master")))
    s["attention"].extend(s["key_custody"]["attention"])
    # --- Services health (Stage 3): the prober's per-service liveness + the per-app fleet rollup. Pure — the
    # prober did the probing; here we only project it, flag stale records (the prober itself may be down), and
    # surface orphans / unattributed books. Absent (no prober yet) => the section simply doesn't render. ---
    if inv.get("service_health") or inv.get("fleet"):
        s["services_health"] = services_health_view(inv.get("service_health", []), inv.get("fleet", {}),
                                                     now=_time_now())
        s["attention"].extend(s["services_health"]["attention"])
    # --- Index load (Stage 3): the index's best-effort observability gauges (/metrics + /acl + /integrity),
    # carried through the panel input. Every gauge is optional; a missing one just leaves its rows empty. ---
    if inv.get("index_metrics") or inv.get("acl_status") or inv.get("integrity_status"):
        s["index_metrics"] = index_metrics_view(inv.get("index_metrics", {}), inv.get("acl_status", {}),
                                                 inv.get("integrity_status", {}))
        s["attention"].extend(s["index_metrics"]["attention"])
    if s["overall"] != "down":
        s["overall"] = "degraded" if s["attention"] else "healthy"
    return s


def _try(fn):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return None


def _time_now() -> float:
    """Epoch-seconds clock for staleness comparison (the pure builders take `now` explicitly so they stay
    unit-testable; only the live `collect_status` reaches for the wall clock)."""
    import time  # noqa: PLC0415
    return time.time()


def _mnembook(sub):
    """The typed mnembook chain-read client over the live substrate connection (lazy import). Used ONLY for
    bounded, per-account reads (books_for_address / book_uuid_of / channel_commit_head) — never an enum."""
    from mnembook.client import MnembookClient  # noqa: PLC0415
    return MnembookClient(sub)


# ---------- demo data (so the panel can be seen without a live chain) ----------
def _demo() -> dict:
    inv_root = "blake3://adbc6415e2d1f0a9c3b7e8d4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a4"
    demo_media = [
        {"uuid": "4f9a1c2d-0001", "storage_kind": "harddisk", "status": "online",
         "accessioned_at": "2019-03-01", "media_lifetime": "P5Y", "fixity_anchor": inv_root,
         "graph": [{"predicate": STORED_ON, "yobj": "mnem://family/inventory/"}]},
        {"uuid": "8b021c77-0002", "storage_kind": "tape", "status": "offline",
         "accessioned_at": "2025-12-01", "media_lifetime": "P20Y", "last_verified": "2026-06-01",
         "fixity_anchor": inv_root,
         "graph": [{"predicate": STORED_ON, "yobj": "mnem://family/inventory/"},
                   {"predicate": REPLICATES, "yobj": "mnem://INV/objects/storage/4f/9a/4f9a1c2d-0001.yobj"}]},
    ]
    d = {
        "deployment": {"name": "family-archive", "mode": "local", "refreshed": "2026-06-26 18:40 UTC"},
        "you": {
            "address": "5DhiQjDRRJzhdHafjtZTZe5ekTootupNqLYaGCbmDTRzVDsu",
            "principal": "family",
            "roles": ["scribe ✓", "custodian ✓", "actant on ch 1"],
            "balance": "100.000 MAI",
            "keys_note": "actant signer + content key — `deployments/family-archive/keys/` (mode 600)",
        },
        "chain": {
            "name": "family-archive-chain", "id": "family-archive-chain",
            "rpc": "ws://127.0.0.1:9944", "rpc_up": True,
            "best": 142, "finalized": 140, "advancing": True, "syncing": False, "peers": 0,
            "sudo": "5DhiQjDRRJzhdHafjtZTZe5ekTootupNqLYaGCbmDTRzVDsu", "sudo_is_you": True,
            "nodes": [{"name": "local --dev", "role": "validator", "up": True, "ephemeral": True}],
            "genesis": "0x4e2b321ea509d94bb5aa4b9d192541ca047a903928e860c85d2325531f904df6",
            "spec_version": 1,
        },
        "services": [
            {"name": "Chain node (RPC)", "status": "up", "endpoint": "127.0.0.1:9944", "notes": "--dev"},
            {"name": "Index (lookup-path + outbox)", "status": "up", "endpoint": "127.0.0.1:8800",
             "notes": "0 pending writes"},
            {"name": "Media server", "status": "down", "endpoint": "127.0.0.1:8066",
             "notes": "not started — Workflow 2"},
            {"name": "Intelligence (doc analysis)", "status": "n/a", "endpoint": "—", "notes": ""},
            {"name": "Data backup", "status": "n/a", "endpoint": "—", "notes": ""},
        ],
        "books": [
            {"name": "inventory", "channel": 1, "role": "actant",
             "root_kuri": "blake3://adbc6415e2d1f0a9c3b7e8d4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d1e2f3a4",
             "copies": 1, "at_risk": True},
        ],
        "totals": {"books": 1, "channels": 1, "arikuris": 3},
        "outbox_pending": 0,
        "attention": [
            "**Media server down** — start it (Workflow 2) to serve content over `:8066`.",
            "**`inventory` has 1 copy** (at risk) — add a node / replica; 2 = good, 3 = best.",
            "**`--dev` chain is ephemeral** — it resets on restart. Migrate to a persistent chain when this archive is permanent.",
        ],
        "overall": "degraded",
    }
    d["preservation"] = preservation_alerts(demo_media, now=_dt.date(2026, 6, 26))
    demo_folders = {
        "principals": [{"display_name": "family", "principal_kind": "person", "proof": [{}, {}]}],
        "addresses": [
            {"address": "5DhiQjDRRJzhdHafjtZTZe5ekTootupNqLYaGCbmDTRzVDsu", "key_class": "control", "status": "active"},
            {"address": "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty", "key_class": "operational", "status": "active"},
        ],
        "devices": [{"name": "nas-1", "ytype": "/ytypes/machine/", "device_kind": "server"},
                    {"name": "yubikey-1", "ytype": "/ytypes/hardware_wallet/"}],
        "services": [{"name": "validator", "graph": [{"predicate": "custody:runsOn", "yobj": "nas-1"}]},
                     {"name": "index", "graph": [{"predicate": "custody:runsOn", "yobj": "nas-1"}]},
                     {"name": "media", "graph": [{"predicate": "custody:runsOn", "yobj": "nas-1"}]}],
        "locations": [{"label": "Home office", "place_kind": "room"}],
        "storage": [{"name": "disk-1", "storage_kind": "harddisk", "status": "online"},
                    {"name": "tape-1", "storage_kind": "tape", "status": "offline"}],
        "credentials": [{"name": "node-key", "credential_kind": "node_key"},
                        {"name": "gateway-tls", "credential_kind": "tls_key"}],
    }
    demo_census = {"accounted": True, "missing": {}, "dangling": [], "misfiled": [],
                   "summary": "accounted: inventory is a complete, consistent census of the deployment"}
    d["infrastructure"] = build_infrastructure(demo_folders, demo_census)
    return d


def main(argv=None):
    ap = argparse.ArgumentParser(description="Render the operator status panel (Markdown).")
    ap.add_argument("--demo", action="store_true", help="render representative data (no live probing)")
    ap.add_argument("--name", default="archive")
    ap.add_argument("--mode", default="local")
    ap.add_argument("--rpc", default="ws://127.0.0.1:9944")
    ap.add_argument("--address", default=None)
    ap.add_argument("--inventory", default=None,
                    help="path to the deployment's local inventory JSON (services, books, identity) — the "
                         "primary source; the chain is only read for light status")
    ap.add_argument("--media", default=None, help="media server host:port (fallback if no --inventory)")
    ap.add_argument("--index", default=None, help="index host:port (fallback if no --inventory)")
    ap.add_argument("--keys-note", default=None)
    ap.add_argument("--rescan-books", action="store_true",
                    help="ALSO refresh the book list from the on-chain membership index (bounded, on-demand)")
    ap.add_argument("--out", default=None, help="write to this file (default: stdout)")
    args = ap.parse_args(argv)

    if args.demo:
        s = _demo()
    else:
        # the local inventory is the primary source for services + books + identity (cheap, no chain)
        inv = {}
        if args.inventory:
            import json  # noqa: PLC0415
            inv = _try(lambda: json.load(open(args.inventory))) or {}
        inv.setdefault("address", args.address)
        if args.keys_note:
            inv.setdefault("keys_note", args.keys_note)
        if not inv.get("services"):  # fall back to args when there's no inventory record yet
            svcs = [{"name": "Chain node (RPC)", "status": "up", "endpoint": args.rpc.split("//", 1)[-1], "notes": ""}]
            if args.index:
                svcs.append({"name": "Index (lookup-path + outbox)", "status": "?", "endpoint": args.index, "notes": ""})
            if args.media:
                svcs.append({"name": "Media server", "status": "?", "endpoint": args.media, "notes": ""})
            inv["services"] = svcs
        s = collect_status(name=args.name, mode=args.mode, rpc_url=args.rpc, inventory=inv,
                           rescan_books=args.rescan_books)

    md = render_status(s)
    if args.out:
        with open(args.out, "w") as f:
            f.write(md)
        print(f"wrote {args.out}", file=sys.stderr)
    else:
        print(md)


if __name__ == "__main__":
    main()
