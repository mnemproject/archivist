"""The restore drill: prove a backup can be restored and opens (docs/handover-2026-12-08/s4-console-backups-handover.md).

    arann backup <dep> drill [--snapshot STAMP] [--scratch DIR] [--keep-temp] [--json]

A backup nobody has restored is a hope. The drill takes the backup the deployment's target holds (the one
`status` calls the data backup when there is one, else `latest`, or `--snapshot`), RESTORES it into a temporary
deployment folder, runs read-only checks on what it restored, writes a report, and removes the folder.

WHAT IT DOES, in order:
  1. holds `now.lock`, so a `backup now` cannot rotate the snapshot away under it;
  2. re-hashes the snapshot against its MANIFEST (`backup.verify_dir`);
  3. copies every file into `<scratch>/<dep>/arann` (the layout of a live data folder) and `<scratch>/vaults/`
     (the vaults): the same moves a person makes by hand to restore, nothing is written anywhere else;
  4. READS BACK the restored files from the disk, hashes them, and compares each with the MANIFEST and the
     custody fingerprint with the one the backup recorded (the copy is checked where it landed, not as written);
  5. opens what it can open without running anything: the manifest parses as an arann manifest, `founding.json`
     and the raw chainspec parse, the archive identity (genesis, chainspec, custodian) is the one the backup
     recorded, each SQLite file of the data part passes `PRAGMA integrity_check` (opened read-only), and the
     chain's database folder is a RocksDB (its `CURRENT` names a MANIFEST that is there) or a ParityDB;
  6. says whether the custody the restored copy holds is the custody on this machine now (a hash compare:
     a difference is not a failure, the custody may have changed since the backup);
  7. removes the temporary folder (it holds copies of the keys) and writes `<data>/backup/drill.json`.

WHAT IT NEVER DOES: start a service, a node or anything that listens; open a network connection; touch the
live chain, the live data folder or the vaults (it only hashes the custody for step 6); print or log a file's
content (the report holds names, counts and verdicts). It does NOT boot the restored node: that node would
carry the validator's session keys and could author blocks next to the live one. The report lists what was
not done, so a pass is never read as more than it proves.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

from . import backup as bk
from .backup import BackupError

OK, WARN, FAIL = "ok", "warn", "fail"
SPACE_MARGIN = 16 * 1024 * 1024
#: restoring onto the disk the live data is on: the node must keep its room, so the drill leaves at least this
#: (or 10% of the disk, whichever is more) free, checked before and after every file
SAME_DISK_FLOOR = 5 * 1024 ** 3
SAME_DISK_FRACTION = 0.10
_SQLITE_MAGIC = b"SQLite format 3\x00"
_VAULT_PARTS = ("vault", "operator-vault", "vault-recorded", "operator-vault-recorded")

#: what a pass does not prove: in every report, so it is never read as more
NOT_DONE = (
    "the restored node was not started (it holds the validator's session keys and could author blocks next to "
    "the live one); the chain database is checked by its files, not by opening it in a node",
    "no service was started and no connection was made; nothing was written to the live chain, the live data "
    "folder or the vaults",
    "the object store's and the Datastore emulator's files are counted and hashed, not opened by their services",
)

_DATA_REL = {name: rel for rel, _service, name, _label in bk.DATA_FOLDERS}


def restore_path(dest: str, data: Path, vaults: Path) -> Optional[Path]:
    """Where a file of a backup (`<part>/<rel>`, as in the MANIFEST) goes in the restored tree; None for a part
    this drill does not know (said, never skipped). Refuses a path that climbs out."""
    segs = dest.split("/")
    if os.path.isabs(dest) or any(s in ("", "..") for s in segs):
        return None
    head, rest = segs[0], segs[1:]
    if not rest:
        return None
    if head in _VAULT_PARTS or head.startswith("recorded-keyring-"):
        return vaults.joinpath(head, *rest)
    if head in ("keys", "secrets"):
        return data.joinpath(head, *rest)
    if head == "founding":
        return data / "founding.json"
    if head == "chainspec":
        return data / "chain" / "spec.raw.json"
    if head == "manifest":
        return data / "arann.yaml"
    if head == "node" and len(rest) >= 3:                       # node/<chain id>/<keystore|network>/<file>
        return data.joinpath("chain", "chains", *rest)
    if head == "data" and len(rest) >= 2 and rest[0] in _DATA_REL:
        rel = _DATA_REL[rest[0]]
        return data / rel if "." in rel else data.joinpath(rel, *rest[1:])      # a file part, or a folder part
    return None


def _split(dest: str, parts: set) -> tuple[str, str]:
    """(part, rel) of a MANIFEST path, by the longest part name that fits (node/x/keystore and data/chain
    hold slashes)."""
    best = max((p for p in parts if dest.startswith(p + "/")), key=len, default=None)
    if best is None:
        part, _, rel = dest.partition("/")
        return part, rel
    return best, dest[len(best) + 1:]


def _counts(part: str, rel: str) -> bool:
    """Does the file count toward the custody fingerprint? The rule `custody_parts` / `data_parts` use."""
    if part.startswith("data/"):
        return False
    if part in ("operator-vault", "operator-vault-recorded"):
        return bk._operator_keys_only(rel)
    return True


def _chain_db(chain: Path) -> tuple[str, str]:
    """(status, sentence) for the chain's database folder inside the restored data part."""
    rocks, parity, files, other = 0, 0, 0, 0
    for root, _dirs, fns in os.walk(chain):
        rootp = Path(root)
        rel = rootp.relative_to(chain).parts
        if rel and rel[:1] == ("chains",) and rel[2:3] in (("keystore",), ("network",)):
            continue
        for fn in fns:
            files += 1
            if rootp == chain and fn in ("spec.raw.json", "spec.json", "genesis-hash", "keys.public.json"):
                continue
            other += 1
        if "CURRENT" in fns:
            try:
                name = (rootp / "CURRENT").read_text().strip()
            except OSError:
                return FAIL, f"{rootp.relative_to(chain)}/CURRENT cannot be read"
            if not name.startswith("MANIFEST") or not (rootp / name).is_file():
                return FAIL, (f"RocksDB folder {rootp.relative_to(chain)}: CURRENT names a MANIFEST that is not "
                              f"there")
            rocks += 1
        elif "metadata" in fns and any(f.startswith("index_") for f in fns):
            parity += 1
    if rocks or parity:
        return OK, f"{rocks} RocksDB and {parity} ParityDB folder(s), CURRENT and MANIFEST consistent ({files} files)"
    if other == 0:
        return FAIL, "the chain's database is not in this backup (only its spec and genesis record)"
    return WARN, f"no RocksDB or ParityDB folder recognised among {files} files; the database is not proven"


def _sqlite_checks(root: Path) -> list[tuple[str, str, str]]:
    out = []
    if not root.exists():
        return out
    walk = [root] if root.is_file() else [Path(d) / f for d, _x, fs in os.walk(root) for f in fs]
    for p in sorted(walk):
        try:
            with open(p, "rb") as fh:
                if fh.read(16) != _SQLITE_MAGIC:
                    continue
        except OSError:
            continue
        name = p.name
        try:
            con = sqlite3.connect(f"file:{quote(str(p))}?mode=ro&immutable=1", uri=True)
            try:
                res = [r[0] for r in con.execute("PRAGMA integrity_check")]
            finally:
                con.close()
            out.append((name, OK if res == ["ok"] else FAIL,
                        "integrity_check ok" if res == ["ok"] else f"integrity_check: {len(res)} problem(s)"))
        except sqlite3.Error as e:
            out.append((name, FAIL, f"does not open ({type(e).__name__})"))
    return out


def _pick(dep_dir: Path, data: Path, want: Optional[str]) -> tuple[Path, str]:
    """(the snapshot to drill, why): `--snapshot`, else the data backup `status` follows, else `latest`."""
    if want:
        if not bk.STAMP.match(want) or not (dep_dir / want).is_dir() or (dep_dir / want).is_symlink():
            raise BackupError(f"{want} is not a backup on the target ({dep_dir})")
        return dep_dir / want, "named"
    rec = (bk._read_json(bk.backup_dir(data) / "last.json") or {}).get("data")
    ds = rec.get("snapshot") if isinstance(rec, dict) else None
    if isinstance(ds, str) and bk.STAMP.match(ds) and (dep_dir / ds).is_dir():
        if (dep_dir / ds).is_symlink():
            raise BackupError(f"{dep_dir / ds} is a link, not a backup folder; arann restores only real ones")
        return dep_dir / ds, "the last data backup"
    snap, _note = bk.latest_info(dep_dir)
    if snap is None:
        raise BackupError(f"no backup on {dep_dir.parent} for {dep_dir.name} (is the disk attached?)")
    if snap.is_symlink():
        raise BackupError(f"{snap} is a link, not a backup folder; arann restores only real ones")
    return snap, "the latest backup"


def drill(*, data: Path, deployment: str, snapshot: Optional[str] = None, scratch: Optional[Path] = None,
          keep_temp: bool = False, env: Optional[dict] = None, clock: Callable[[], float] = time.time,
          run_lock_held: bool = False, probe: bk.Probe = bk.os_probe, device: Callable[[Path], int] = bk._dev,
          home: Optional[Path] = None) -> dict:
    """Restore a backup into a temporary deployment folder, check it, report. {ok, snapshot, checks, ...};
    BackupError when there is nothing to drill (no target, no backup) or it cannot start (no room)."""
    data = Path(data)
    target = bk.read_target(data)
    if target is None:
        raise BackupError(f"no backup target yet: arann backup {deployment} target <folder>")
    if not target.is_dir():
        raise BackupError(f"the backup target is not attached ({target})")
    lock = None if run_lock_held else bk.hold_run_lock(data, deployment)
    # a closed terminal (SIGHUP) or a kill (SIGTERM) must still remove the copies of the keys: it ends the run
    # THROUGH `finally`
    import signal
    olds = {}

    def end(signum, _frame):
        raise SystemExit(128 + signum)
    try:
        for sg in (signal.SIGTERM, signal.SIGHUP):
            try:
                if signal.getsignal(sg) == signal.SIG_IGN:      # `nohup`: stays ignored
                    continue
                olds[sg] = signal.signal(sg, end)
            except ValueError:                       # not the main thread: nothing to install
                break
        base = Path(os.path.abspath(os.path.expanduser(str(scratch)))) if scratch else None
        _sweep(base, deployment)
        return _drill(data=data, deployment=deployment, target=target, snapshot=snapshot, scratch=base,
                      keep_temp=keep_temp, env=env, clock=clock, probe=probe, device=device, home=home)
    finally:
        for sg, h in olds.items():
            signal.signal(sg, h if h is not None else signal.SIG_DFL)
        if lock is not None:
            lock.release()


def _sweep(base: Optional[Path], deployment: str) -> None:
    """Remove the restored folders of drills whose process is gone (SIGKILL, a power cut): they hold copies of
    the keys. A folder is named `arann-drill-<deployment>-<pid>-<random>`; one whose pid is alive is left."""
    root = base if base is not None and base.is_dir() else Path(tempfile.gettempdir())
    try:
        for p in root.glob(f"arann-drill-{deployment}-*"):
            parts = p.name[len(f"arann-drill-{deployment}-"):].split("-", 1)
            if not (len(parts) == 2 and parts[0].isdigit() and "-" not in parts[1] and p.is_dir()
                    and not p.is_symlink()):
                continue
            try:
                os.kill(int(parts[0]), 0)
                continue                             # alive (or not ours to signal): leave it
            except ProcessLookupError:
                shutil.rmtree(p, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        pass


def _drill(*, data: Path, deployment: str, target: Path, snapshot, scratch, keep_temp, env, clock, probe, device,
           home) -> dict:
    from . import manifest as mf
    dep_dir = target / deployment
    snap, why = _pick(dep_dir, data, snapshot)
    man = bk._read_json(snap / bk.MANIFEST)
    checks: list[dict] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    report = {"deployment": deployment, "snapshot": snap.name, "picked": why, "when": bk._iso(clock()),
              "checks": checks, "not_done": list(NOT_DONE), "temp": None, "cleaned": None}
    v = bk.verify_dir(snap)
    if v["problems"]:
        add("backup", FAIL, f"{len(v['problems'])} problem(s) against the MANIFEST: " + "; ".join(v["problems"][:5]))
        return _finish(report, data, man={})
    add("backup", OK, f"{snap.name}: {v['files']} file(s) match the MANIFEST")
    files = man["files"]
    has_data = bool(man.get("has_data"))
    parts = set((man.get("parts") or {}).keys())
    need = sum(int(f.get("size", 0)) for f in files.values())

    base = _scratch_ok(scratch, explicit=scratch is not None, data=data, target=target, env=env, probe=probe,
                       device=device, home=home)
    tmp = Path(tempfile.mkdtemp(prefix=f"arann-drill-{deployment}-{os.getpid()}-", dir=base))
    report["temp"] = str(tmp)
    got_signal = None
    try:
        os.chmod(tmp, 0o700)
        floor = _floor(tmp, data, device)
        room = shutil.disk_usage(tmp).free
        if need + floor > room:
            raise BackupError(f"not enough room to restore into {tmp.parent}: it needs {need:,} bytes and the drill "
                              f"leaves {floor:,} free ({'the disk the live data is on: ' if floor > SPACE_MARGIN else ''}"
                              f"{room:,} are free); use --scratch <a folder on another disk>")
        rdata, vaults = tmp / deployment / "arann", tmp / "vaults"
        rdata.mkdir(parents=True, mode=0o700)
        vaults.mkdir(mode=0o700)
        try:
            _restore_and_check(report, add, snap=snap, man=man, files=files, parts=parts, has_data=has_data,
                               rdata=rdata, vaults=vaults, tmp=tmp, deployment=deployment, data=data, env=env,
                               mf=mf, floor=floor)
        except (BackupError, OSError) as e:
            # a result, not a crash: the record must not keep an older pass for this snapshot
            msg = (str(e).replace("; nothing was backed up", "; the restore stopped")
                   if isinstance(e, BackupError) else f"{e.strerror}: {e.filename}")
            add("restore", FAIL, msg)
    finally:
        if keep_temp:
            report["cleaned"] = False
            add("temp folder", WARN, f"kept at {tmp} (--keep-temp): it holds COPIES OF THE KEYS; remove it "
                                     f"when done")
        else:
            got_signal = _remove(tmp)
            report["cleaned"] = not tmp.exists()
            if not report["cleaned"]:
                add("temp folder", FAIL, f"{tmp} could not be removed; it holds copies of the keys: remove it")
    if got_signal is not None:
        add("restore", FAIL, f"interrupted by signal {got_signal}; the restored folder was removed")
        _finish(report, data, man=man)               # the record must not keep an older pass
        raise SystemExit(128 + got_signal)
    return _finish(report, data, man=man)


def _floor(tmp: Path, data: Path, device: Callable[[Path], int]) -> int:
    """What the restore leaves free: a margin, or, on the disk the live data is on, 10% of it (5 GiB at least)."""
    try:
        same = device(tmp.resolve()) == device(Path(data))
    except OSError:
        same = True                                   # cannot tell: treat it as the live disk
    if not same:
        return SPACE_MARGIN
    return max(SAME_DISK_FLOOR, int(shutil.disk_usage(tmp).total * SAME_DISK_FRACTION))


def _remove(tmp: Path) -> Optional[int]:
    """Remove the restored folder (copies of the keys) with SIGTERM/SIGHUP/SIGINT only RECORDED meanwhile: a
    signal must not leave it half removed. The first one caught is returned, to be raised after."""
    import signal
    got: list[int] = []
    olds = {}
    for sg in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        try:
            if signal.getsignal(sg) == signal.SIG_IGN:
                continue
            olds[sg] = signal.signal(sg, lambda n, _f: got.append(n))
        except ValueError:                            # not the main thread
            break
    try:
        shutil.rmtree(tmp, ignore_errors=True)
    finally:
        for sg, h in olds.items():
            signal.signal(sg, h if h is not None else signal.SIG_DFL)
    return got[0] if got else None


def _scratch_ok(scratch: Optional[Path], *, explicit: bool, data: Path, target: Path, env, probe, device,
                home) -> Optional[Path]:
    """The folder to restore in (None: the system's temporary folder), refused unless it is a fit place for
    plaintext copies of every key: not iCloud-synced, not inside the target, the live data, a vault or a keyring,
    and (for --scratch) on the data's own disk or an ENCRYPTED volume. Resolved, so a link cannot hide it."""
    base = scratch if explicit else Path(tempfile.gettempdir())
    real = base.resolve()
    if bk.icloud_synced(base, home) or bk.icloud_synced(real, home):
        raise BackupError(f"{base} is under an iCloud-synced folder; the drill's copies of the keys must not sync")
    roots = [("the backup target", target), ("the live data folder", data)]
    try:
        roots += [(p.label, p.source) for p in bk.custody_parts(Path(data), env)]
    except BackupError:
        pass
    for what, root in roots:
        r = Path(root).resolve()
        if real == r or r in real.parents:
            raise BackupError(f"--scratch {base} is inside {what} ({root}); the drill restores somewhere else"
                              if explicit else f"the temporary folder {base} is inside {what}")
    if not explicit:
        return None
    probe_at = real
    while not probe_at.exists() and probe_at != probe_at.parent:
        probe_at = probe_at.parent
    try:
        same = device(probe_at) == device(Path(data))
    except OSError:
        same = False
    if not same:
        ok, why = probe(probe_at)
        if not ok:
            raise BackupError(f"--scratch {base}: {why}; the drill puts plaintext copies of the keys there. Use a "
                              f"folder on an encrypted volume (or on the disk the data is on)")
    real.mkdir(parents=True, exist_ok=True)
    return real


def _restore_and_check(report, add, *, snap, man, files, parts, has_data, rdata, vaults, tmp, deployment, data,
                       env, mf, floor: int = 0) -> None:
    # -- restore: the same moves as by hand ---------------------------------------------------------------
    restored: dict[str, tuple[Path, str, int]] = {}          # dest -> (path, sha, size)
    unknown, clash = [], []
    for dest in sorted(files):
        to = restore_path(dest, rdata, vaults)
        if to is None:
            unknown.append(dest)
            continue
        if to.exists():
            # custody and the data part both hold chain/spec.raw.json and the node's keys: one file
            sha, n = bk._sha256_file(to)
            if sha != files[dest]["sha256"]:
                clash.append(dest)
            restored[dest] = (to, sha, n)
            continue
        to.parent.mkdir(parents=True, exist_ok=True)
        sha, n = bk._copy_hashed(snap / dest, to)
        restored[dest] = (to, sha, n)
        left = shutil.disk_usage(tmp).free
        if left < floor:                 # re-checked as it goes: the copy must never eat the node's room
            raise BackupError(f"the disk is down to {left:,} bytes free (the drill leaves {floor:,}); the restore "
                              f"stopped. Use --scratch <a folder on another disk>")
    for dest, (to, _sha, _n) in list(restored.items()):        # read back what landed on the disk
        restored[dest] = (to, *bk._sha256_file(to))
    size = sum(n for _p, _s, n in restored.values())
    if unknown or clash:
        add("restore", FAIL, (f"{len(unknown)} file(s) of a part this arann does not know how to restore "
                              f"({', '.join(sorted({d.split('/')[0] for d in unknown}))}); " if unknown else "")
            + (f"{len(clash)} path(s) restore onto a file with different content" if clash else ""))
    else:
        add("restore", OK, f"{len(restored)} file(s), {size:,} bytes, restored into a temporary deployment folder")

    # -- the restored files are the files that were read --------------------------------------------------
    differ = [d for d, (_p, sha, n) in restored.items() if (sha, n) != (files[d]["sha256"], files[d]["size"])]
    rows = [(*_split(d, parts), n, sha) for d, (_p, sha, n) in restored.items()]
    rows = [(p, r, n, s) for p, r, n, s in rows if _counts(p, r)]
    fp, _entries = bk.fingerprint_of(rows)
    if differ:
        add("restored files", FAIL, f"{len(differ)} restored file(s) differ from the MANIFEST")
    elif man.get("fingerprint") and fp != man["fingerprint"]:
        add("restored files", FAIL, "the custody fingerprint of the restored tree is not the one the backup recorded")
    else:
        add("restored files", OK, f"every restored file matches the MANIFEST; the custody fingerprint "
                                  f"({fp[:12]}…) is the one the backup recorded")

    # -- what the custody holds: counts, never content ----------------------------------------------------
    cust = {k: v for k, v in (man.get("parts") or {}).items() if not k.startswith("data/")}
    add("custody parts", OK if cust else FAIL,
        ", ".join(f"{k} {v}" for k, v in sorted(cust.items())) if cust else "no custody part in this backup")

    # -- it opens: read-only ------------------------------------------------------------------------------
    mp = rdata / "arann.yaml"
    if mp.is_file():
        try:
            import yaml
            parsed = mf.parse(yaml.safe_load(mp.read_text()), deployment=deployment, data=rdata,
                              tools_dir=tmp / "tools")
            add("manifest opens", OK, f"arann.yaml parses as the manifest of {parsed.deployment}")
        except Exception as e:  # noqa: BLE001 — any parse error is the verdict
            add("manifest opens", FAIL, f"arann.yaml does not parse ({type(e).__name__})")
    else:
        add("manifest opens", WARN, "no arann.yaml in this backup")
    import json
    for label, p in (("founding.json", rdata / "founding.json"), ("chainspec", rdata / "chain" / "spec.raw.json")):
        if not p.is_file():
            add(f"{label} opens", WARN, f"no {label} in this backup")
            continue
        try:
            ok = isinstance(json.loads(p.read_text()), dict)
        except (OSError, ValueError):
            ok = False
        add(f"{label} opens", OK if ok else FAIL, "parses as JSON" if ok else "does not parse as a JSON object")
    ident_then = man.get("archive") if isinstance(man.get("archive"), dict) else {}
    same = bk.same_archive(bk.archive_identity(rdata), ident_then)
    add("archive identity", WARN if same is None else OK if same else FAIL,
        "the backup recorded no identity to compare" if same is None else
        "the restored genesis, chainspec and custodian are the ones the backup recorded" if same else
        "the restored archive is NOT the archive the backup recorded")

    # -- the data part ------------------------------------------------------------------------------------
    if not has_data:
        add("data part", WARN, "this backup holds no data part (custody only): the chain database was not drilled; "
                               "drill a backup made with --data")
    else:
        dparts = {k: v for k, v in (man.get("parts") or {}).items() if k.startswith("data/")}
        short = []
        for part, n in sorted(dparts.items()):
            got = sum(1 for d in restored if d.startswith(part + "/"))
            if got != n:
                short.append(f"{part} {got}/{n}")
        add("data part", FAIL if short else OK,
            f"files short: {', '.join(short)}" if short else
            ", ".join(f"{k.split('/', 1)[1]} {v}" for k, v in sorted(dparts.items())) + " file(s) restored")
        gen = (man.get("data") or {}).get("genesis")
        have = (rdata / "chain" / "genesis-hash")
        if gen:
            try:
                same_gen = have.read_text().strip() == gen
            except OSError:
                same_gen = False
            add("chain genesis", OK if same_gen else FAIL,
                "the restored chain's genesis is the one the backup recorded" if same_gen else
                "the restored chain's genesis differs from (or is missing against) the one the backup recorded")
        if "data/chain" in dparts:
            st, sentence = _chain_db(rdata / "chain")
            add("chain database", st, sentence)
        for part in ("data/processor", "data/watcher"):
            if part not in dparts:
                continue
            for name, st, sentence in _sqlite_checks(rdata / _DATA_REL[part.split("/", 1)[1]]):
                add(f"sqlite {part.split('/', 1)[1]}/{name}", st, sentence)
        fin = (man.get("data") or {}).get("finalized")
        if isinstance(fin, int):
            add("chain height", OK, f"finalized block {fin:,} when it was copied")

    # -- against the live custody (a hash compare; never printed) ------------------------------------------
    try:
        live = bk.custody_now(data, env)["fingerprint"]
        add("live custody", OK if live == fp else WARN,
            "the custody on this machine now is the custody in this backup" if live == fp else
            "the custody on this machine has changed since this backup (a new backup captures it)")
    except BackupError as e:
        add("live custody", WARN, f"not compared: {e}")


def _finish(report: dict, data: Path, man: dict) -> dict:
    bad = [c for c in report["checks"] if c["status"] == FAIL]
    report["ok"] = not bad
    report["failed"] = [c["name"] for c in bad]
    report["warnings"] = [c["name"] for c in report["checks"] if c["status"] == WARN]
    report["scope"] = "custody and data" if (man or {}).get("has_data") else "custody only"
    try:        # names and verdicts only, no content; not <data> itself (a deleted deployment stays deleted)
        bk._write_json(bk.backup_dir(data) / "drill.json",
                       {k: report[k] for k in ("when", "snapshot", "ok", "failed", "warnings", "scope")})
    except (OSError, BackupError):
        report["record_error"] = "the report could not be written to <data>/backup/drill.json"
    return report


def last_drill(data: Path) -> Optional[dict]:
    return bk._read_json(bk.backup_dir(data) / "drill.json")
