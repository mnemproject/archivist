"""Scheduled backups: `arann backup <dep> schedule on|off|status` (and the timer's own `tick`).

A per-user timer (launchd `StartInterval`, a systemd timer; the same machinery as keep-healthy, `keep.Keeper`)
runs `arann backup <dep> schedule tick` every interval. A tick is the data backup the person would run by
hand, `arann backup <dep> now --data` (add `--stop` when scheduled with it), through the SAME code path
(`cli._backup_now`): the target is checked before anything stops, an interrupted copy is put back first, the
gate and the copy lock are taken, the deployment is stopped and started again only with `--stop`, and the
state it had before is written back whatever happens (a crash, a SIGTERM, a hangup). Nothing here stops or
starts a service itself.

What the tick adds, and only this:
  - the SETTINGS (`<data>/backup/schedule.json`: interval, whether it may stop the deployment, how many to
    keep) live in a file, not in the unit, so the unit never changes and no secret or path is in it;
  - it does nothing, and says so, when it is not due (the last data backup is younger than 90% of the
    interval: a timer fires after a sleep or a boot too), when the cloud side is paused on purpose, or
    when a console change is running;
  - it never passes `--allow-missing` or `--allow-older-chain`: a refusal stays a refusal, is written to the
    log, makes the tick exit 1, and `backup status` shows the backup as stale. Those are the person's word.

`--stop` needs a RESIDENT deployment: a session deployment's processes belong to a terminal, and a timer job
cannot start them again. Without `--stop`, a running deployment gets the custody part and the tick says the
data part was not copied (the chain's database is copied only at rest), exit 1.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Mapping, Optional

from . import backup as bk
from . import keep
from .backup import BackupError

DEFAULT_EVERY_H = 24.0
TICK_S = 3600                  # the timer fires hourly; `due` decides (a long interval would barely run)
MIN_EVERY_H = 1.0
DUE_FRACTION = 0.9
CONFIG = "schedule.json"


def label(deployment: str) -> str:
    # not under `.svc.` (a service unit) and not `.keep` (keep-healthy's)
    return f"com.mnem.arann.{deployment}.backup"


def argv(arann_bin: str, deployment: str) -> list[str]:
    return [arann_bin, "backup", deployment, "schedule", "tick"]


def config_path(data: Path) -> Path:
    return bk.backup_dir(data) / CONFIG


def read_config(data: Path) -> Optional[dict]:
    rec = bk._read_json(config_path(data))
    if not rec or not isinstance(rec.get("every_s"), int) or rec["every_s"] < int(MIN_EVERY_H * 3600):
        return None
    return {"every_s": rec["every_s"], "stop": rec.get("stop") is True,
            "keep": rec["keep"] if isinstance(rec.get("keep"), int) and rec["keep"] >= 1 else bk.DEFAULT_KEEP,
            "keep_data": rec["keep_data"] if isinstance(rec.get("keep_data"), int) and rec["keep_data"] >= 1
            else bk.DEFAULT_KEEP_DATA,
            "since": rec.get("since"),
            "vaults": ({k: v for k, v in rec["vaults"].items()
                        if k in ("key", "operator", "founding_key", "founding_operator") and isinstance(v, str)}
                       if isinstance(rec.get("vaults"), dict) else None)}


def write_config(data: Path, *, every_h: float, stop: bool, keep_n: int, keep_data: int, now_iso: str,
                 vaults: Optional[dict] = None) -> dict:
    if not (every_h >= MIN_EVERY_H):
        raise BackupError(f"--every must be at least {MIN_EVERY_H:g} hour (a data backup copies the whole chain)")
    if keep_n < 1 or keep_data < 1:
        raise BackupError("--keep and --keep-data must be at least 1")
    rec = {"every_s": int(every_h * 3600), "stop": bool(stop), "keep": keep_n, "keep_data": keep_data,
           "since": now_iso}
    if vaults:
        rec["vaults"] = vaults
    bk._write_json(config_path(data), rec)
    return rec


def remove_config(data: Path) -> None:
    config_path(data).unlink(missing_ok=True)


def due(cfg: dict, last: Optional[dict], now_t: float) -> tuple[bool, str]:
    """(run now?, why). The timer fires hourly, so a backup runs at the first tick after the interval less 10%: an
    interval is effectively rounded up to whole hours. Due when there is no data backup yet, or the last one is at least 90% of the interval old.
    (The data backup carries the custody part too, so its age is the one that counts.)"""
    d = (last or {}).get("data")
    at = d.get("at") if isinstance(d, dict) else None
    if not isinstance(at, (int, float)):
        return True, "no data backup yet"
    age = now_t - at
    if age >= cfg["every_s"] * DUE_FRACTION:
        return True, f"the last data backup is {int(age // 60)} min old"
    return False, (f"not due: the last data backup is {int(age // 60)} min old, the interval is "
                   f"{cfg['every_s'] // 60} min")


def next_due(cfg: dict, last: Optional[dict]) -> Optional[str]:
    d = (last or {}).get("data")
    at = d.get("at") if isinstance(d, dict) else None
    if not isinstance(at, (int, float)):
        return None
    return bk._iso(at + cfg["every_s"] * DUE_FRACTION)


class Scheduler(keep.Keeper):
    """The timer for `backup schedule`: keep-healthy's machinery, another label, another command, another
    interval. `on` takes the interval; the unit never holds a setting beyond it."""

    def __init__(self, deployment: str, **kw):
        super().__init__(deployment, **kw)
        self.label = label(deployment)
        self.what = "scheduled backup"
        self.calendar = "hourly"          # systemd; launchd's StartInterval is TICK_S

    def on(self, backend_name: Optional[str], interval: Optional[int] = None) -> None:
        """The timer fires every TICK_S whatever the setting: how often a backup is made is `due`'s decision."""
        super().on(backend_name, interval=TICK_S)

    def _argv(self) -> list[str]:
        return argv(self._arann(), self.deployment)

    def _check_backend(self, backend_name: Optional[str]) -> None:
        return None            # a custody-only schedule needs no resident deployment; `--stop` is checked by the caller


def resident_ok(state: Mapping) -> tuple[bool, str]:
    backend = state.get("backend")
    if backend in ("launchd", "systemd"):
        return True, "resident"
    return False, (f"it runs as {backend or 'nothing yet'}, not resident: a timer job cannot start a session "
                   f"deployment again after stopping it. Start it with `arann up <deployment> --resident`, "
                   f"or schedule without --stop (the data part is then copied only while it is down)")


def vault_paths(data: Path, env: Mapping[str, str]) -> dict:
    """What `schedule on` records: the vaults in force now (key, operator) and the ones the FOUNDING RECORD names
    (empty when it names none), so a tick can tell the record moved."""
    rec = bk.founding_record(data)
    fk, fo = bk.recorded_key_vault(rec), bk._recorded_operator_vault(rec)
    return {"key": str(bk.key_vault_root(data, dict(env))), "operator": str(bk.operator_vault_root(data, dict(env))),
            "founding_key": str(fk) if fk else "", "founding_operator": str(fo) if fo else ""}


def founding_moved(data: Path, cfg: dict) -> Optional[str]:
    """A sentence when the founding record names other vaults than it did at `schedule on` (a vault was moved or
    the archive re-founded): the recorded ones would keep being backed up, so the tick refuses."""
    v = cfg.get("vaults") or {}
    if "founding_key" not in v:                         # a setting from before this was recorded
        return None
    now = vault_paths(data, {})
    for k, what in (("founding_key", "key vault"), ("founding_operator", "operator vault")):
        if now[k] != v.get(k, ""):
            return f"the founding record's {what} is now {now[k] or 'none'}, it was {v.get(k) or 'none'}"
    return None


def vault_env(cfg: dict, env: Mapping[str, str]) -> dict:
    """The vault variables a tick must run with: the ones recorded when `schedule on` ran, for a variable the
    timer's clean environment lacks. {} when nothing was recorded (an older setting)."""
    v = cfg.get("vaults") or {}
    out = {}
    for var, key in (("MNEM_VAULT", "key"), ("MNEM_OPERATOR_VAULT", "operator")):
        if v.get(key) and not env.get(var):
            out[var] = v[key]
    return out


def now_t() -> float:
    return time.time()
