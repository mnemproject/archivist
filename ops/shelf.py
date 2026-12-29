#!/usr/bin/env python3
"""The shelf of tap disks — configure chains, register a disk into a series, recognise a disk, labels.
(docs/chain-tapping-plan.md §7, §10, decisions D1–D13.)

  ops/shelf.py chain-add ACM --deployment acme --inventory-channel <channel name>
                                              # name + genesis from the vault; permalinks https://acme.local/…
  ops/shelf.py chain-set ACM --inventory-channel-id <n>   # the inventory channel's NUMBER (the labels' QR link)
  ops/shelf.py chains                         # the configured chains
  ops/shelf.py register ACM --series 1 --device /dev/sdb --mount /mnt/ACM-S1 [--site home] [--serial …] \
      [--chainspec chainspec-raw.json]        # DRY RUN: probes the disk, prints the volume ID and every command
  ops/shelf.py register … --apply             # erase + encrypt + format + skeleton + stage + labels
  ops/shelf.py recognise /mnt/ACM-S1          # which volume is this, of which chain
  ops/shelf.py volumes                        # every volume staged on this machine
  ops/shelf.py labels ACM-S1-V001             # (re)write a volume's face + spine SVGs
  ops/shelf.py passphrase-show ACM-S1         # print a series passphrase to copy onto PAPER (terminal only)
  ops/shelf.py open ACM-S2-V001 --device /dev/disk4   # unlock + mount a registered volume from the vault
  ops/shelf.py register WID --series 2 --container /Volumes/LaCie/mnem-shelf/WID-S2-V001.hc --size 20G \
      --mount ~/mnem-shelf/mnt/WID-S2-V001 --site home --serial <case serial>   # a volume in a FILE
  ops/shelf.py open WID-S2-V001 --container /Volumes/LaCie/mnem-shelf/WID-S2-V001.hc
  ops/shelf.py close ~/mnem-shelf/mnt/ACM-S2-V001     # unmount and lock it

  ops/shelf.py access ACM --rpc ws://127.0.0.1:9944 --store-ref gs://<content bucket> \
      --artifacts-bucket <artifacts bucket>   # where the tapper reads the chain from (no secrets)
  ops/shelf.py scan [--notify]                # which registered volumes are connected now
  ops/shelf.py status /Volumes/ACM-S1         # what a tap of that volume would copy (read-only)
  ops/shelf.py tap /Volumes/ACM-S1 [--yes]    # run the tap, then STAGE its record (filing waits for your word)
  ops/shelf.py disk-state ACM-S2              # re-stage each volume record: how it filled, which books (backfill)
  ops/shelf.py watch [--interval 30]          # notify when a registered volume is connected
  ops/shelf.py watcher-unit                   # print the launchd / systemd unit that runs scan/watch
  ops/shelf.py file ACM                       # what would be filed into the custodian's inventory (read-only)
  ops/shelf.py file ACM --stage --room <room> --archive <a>    # seal the bundle in YOUR principal book
  ops/shelf.py file ACM --request --room <room> --archive <a>  # after the push: ask the custodian (console)

TAPPING. The tapper reads the chain keylessly over RPC and the content read-only from GCS (this
machine's gcloud login). A tenant whose node RPC is private is reached through a tunnel you
open, e.g. `gcloud compute ssh mnem-node --project <tenant gcp project> --tunnel-through-iap -- -N -L
9944:localhost:9944`, with `--rpc ws://127.0.0.1:9944`. A tap that stops because a volume filled up
resumes when you run `tap` again on the next volume.

SAFETY. `register` without --apply touches nothing. With --apply it refuses system, internal or mounted
disks, members of RAID/LVM/ZFS/APFS sets and unknown serials; checks every tool it needs first; asks you
to TYPE the volume ID and the device at an interactive terminal (a pipe is refused); and probes the disk
again right before erasing, so a disk swapped during the prompt is not touched. The series passphrase is minted once
into the key vault ($MNEM_VAULT) and piped on stdin only; it is never printed (except by
passphrase-show, on a terminal), never written to the disk, and never staged.

RECORDS. The series and volume records are STAGED under $MNEM_SHELF_DIR/staged (default ~/mnem-shelf) at
the paths they take in the inventory book. Filing them into the book signs with the custodian's key and
waits for the custodian's word.

S1 volumes (LUKS2 + ext4) are registered on Linux; S2 volumes (VeraCrypt + exFAT) on Linux or macOS.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _svc in ("content", "physical", "mnembook"):
    sys.path.insert(0, os.path.join(_REPO, "services", _svc))

from content import tapping as t  # noqa: E402
from physical import shelf as sh  # noqa: E402
from physical import shelf_filing as shf  # noqa: E402
from physical import shelf_format as sf  # noqa: E402
from physical import tapper as tp  # noqa: E402


def _run(argv, stdin):
    """Run a command; stdout captured (for probes), stderr straight to the person's terminal."""
    p = subprocess.run(list(argv), input=stdin, stdout=subprocess.PIPE, check=False)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def _chain(code: str) -> sh.ChainConfig:
    chains = sh.load_chains()
    if code not in chains:
        raise sh.ShelfError(f"chain {code} is not configured; run `ops/shelf.py chain-add {code} …` first")
    return chains[code]


def cmd_chain_add(a) -> int:
    name, genesis = sh.from_vault(a.deployment, name=a.name, genesis=a.genesis)
    path = sh.add_chain(sh.ChainConfig(code=a.code, name=name, genesis=genesis,
                                       inventory_channel=a.inventory_channel, deployment=a.deployment,
                                       inventory_channel_id=a.inventory_channel_id))
    print(f"chain {a.code} configured in {path}")
    return 0


def cmd_chain_set(a) -> int:
    path = sh.set_inventory_channel_id(a.code, a.inventory_channel_id)
    print(f"chain {a.code}: inventory channel {a.inventory_channel_id} (labels link "
          f"{sh.load_chains()[a.code].room_link('/storage/volumes/')}…) in {path}")
    print(f"rewrite a volume's labels with `ops/shelf.py labels <volume id>`")
    return 0


def cmd_chains(_a) -> int:
    for c in sh.load_chains().values():
        link = c.room_link("/") if c.inventory_channel_id is not None else "inventory channel number not set"
        print(f"{c.code}  {c.name:<22} genesis {c.genesis[:12]}…  {link}  vault deployment {c.deployment}")
    return 0


def cmd_register(a) -> int:
    chain = _chain(a.code)
    if a.container and not a.size:
        raise sh.ShelfError("a container volume needs --size (e.g. 20G)")
    if a.size and not a.container:
        raise sh.ShelfError("--size is for a container volume (--container)")
    reg = sf.prepare(chain, a.series, device=a.device, mountpoint=a.mount, run=_run, site=a.site,
                     serial=a.serial, make=a.make, model=a.model,
                     container=os.path.abspath(os.path.expanduser(a.container)) if a.container else None,
                     container_size=sf.parse_size(a.size) if a.container else None)
    print(f"{reg.volume_id}: volume {t.parse_volume_id(reg.volume_id).volume_seq} of series "
          f"{reg.series['series_id']} ({reg.series['role']}, {reg.series['site']})"
          + ("  — a NEW series" if reg.series_is_new else ""))
    print(reg.plan.describe())
    if not a.apply:
        print("\nDry run: nothing was touched. Re-run with --apply at a terminal to "
              + ("create and register the container." if a.container else "erase and register the disk."))
        return 0
    chainspec = open(a.chainspec, "rb").read() if a.chainspec else None
    out = sf.apply(reg, run=_run, sudo=(hasattr(os, "geteuid") and os.geteuid() != 0), chainspec=chainspec)
    print(f"\n{out['volume_id']} is registered and mounted at {out['mountpoint']}.")
    print(f"Series passphrase: in the vault at {out['passphrase_vault_file']}"
          + (" (minted now: copy it onto paper with `ops/shelf.py passphrase-show "
             f"{reg.series['series_id']}`)" if out["passphrase_minted_now"] else ""))
    print("Staged for the inventory book (filing waits for your word):")
    for p in out["staged"]:
        print(f"  {p}")
    print("Labels to print:")
    for p in out["labels"]:
        print(f"  {p}")
    print("To unmount and lock:")
    for c in out["close"]:
        print(f"  $ {c}")
    return 0


def cmd_recognise(a) -> int:
    m, chain = sh.recognise(a.mount)
    print(json.dumps({"volume_id": m["volume_id"], "series_id": m["series_id"], "chain": chain.name,
                      "role": m["role"], "permalink": m["permalink"]}, indent=2))
    return 0


def cmd_volumes(_a) -> int:
    for vid, rec in sh.staged_volumes():
        ref = t.parse_volume_id(vid)
        print(f"{vid}  shelf {ref.series_id} slot {ref.volume_seq}  serial {rec.get('serial_number')}  "
              f"{rec.get('filesystem')}/{rec.get('encryption')}  {rec.get('status')}")
    return 0


def cmd_locations(a) -> int:
    files = tp.series_manifest_files(a.series_id)
    if not files:
        print(f"no staged manifests for {a.series_id}; nothing to stage")
        return 1
    warn: list = []
    changed = tp.stage_locations(a.series_id, warnings=warn)
    where = tp.locations_staged_path(t.parse_series_id(a.series_id)[0], "/")
    print(f"{len(files)} manifest(s) of {a.series_id}: {len(changed)} newly staged for the tapping book "
          f"under {where}")
    for w in warn:
        print(f"  ! {w}")
    return 0


def cmd_disk_state(a) -> int:
    """Backfill: each volume record of the series gets how it filled and which books are on it, from the staged
    taps (a tap does this itself from now on). Stages only; filing waits for the custodian's word."""
    warn: list = []
    changed = tp.stage_disk_states(a.series_id, warnings=warn)
    for vid in sh.staged_volume_ids(a.series_id):
        rec = sh.read_staged(t.volume_path(vid)) or {}
        f = rec.get("filling") or {}
        if f:
            print(f"{vid}: {len(f['taps'])} tap(s) {f['first_tap_at']} → {f['last_tap_at']}, "
                  f"{f['bytes']:,} bytes, {len(rec.get('books') or [])} book(s)")
        else:
            print(f"{vid}: no complete tap yet")
    print(f"{len(changed)} volume record(s) re-staged for the inventory book (filing waits for your word)")
    for w in warn:
        print(f"  ! {w}")
    return 0


def cmd_labels(a) -> int:
    ref = t.parse_volume_id(a.volume_id)
    chain = _chain(ref.chain_code)
    series = sh.read_staged(t.series_path(ref.series_id))
    volume = sh.read_staged(t.volume_path(a.volume_id))
    if not series or not volume:
        raise sh.ShelfError(f"{a.volume_id} is not staged on this machine")
    for p in sf.write_labels(chain, series, volume):
        print(p)
    return 0


def cmd_passphrase_show(a) -> int:
    code, _ = t.parse_series_id(a.series_id)
    sh.reveal_passphrase(_chain(code), a.series_id)
    return 0


def _default_mount(vid: str) -> str:
    return os.path.join(sh.shelf_dir(), "mnt", vid)


def cmd_open(a) -> int:
    mount = os.path.abspath(os.path.expanduser(a.mount or _default_mount(a.volume_id)))
    out = sf.open_volume(a.volume_id, device=a.device, mountpoint=mount, run=_run,
                         sudo=(hasattr(os, "geteuid") and os.geteuid() != 0),
                         container=os.path.abspath(os.path.expanduser(a.container)) if a.container else None)
    print(f"{out['volume_id']} ({out['device']}) is open at {out['mountpoint']}.")
    print("To unmount and lock: " + "; ".join(f"$ {c}" for c in out["close"]))
    return 0


def cmd_close(a) -> int:
    mount = os.path.abspath(os.path.expanduser(a.mount))
    marker, _ = sh.recognise(mount)
    vol = sh.read_staged(t.volume_path(marker["volume_id"])) or {}
    sudo = hasattr(os, "geteuid") and os.geteuid() != 0
    for s in sf.close_steps(vol.get("encryption", ""), mount):
        argv = ["sudo", *s.argv] if (sudo and s.privileged) else list(s.argv)
        rc, _ = _run(argv, None)
        if rc != 0:
            raise sh.ShelfError(f"step failed (exit {rc}): {s.says}")
    print(f"{marker['volume_id']} is unmounted and locked; you can unplug it.")
    return 0


def cmd_access(a) -> int:
    acc = tp.set_access(a.code, rpc=a.rpc, store_ref=a.store_ref, artifacts_bucket=a.artifacts_bucket)
    print(json.dumps(acc.__dict__, indent=2))
    return 0


def cmd_scan(a) -> int:
    vols = tp.connected_volumes()
    if not vols:
        print("no registered volume is connected")
    for mount, m in vols:
        line = f"{m['volume_id']} connected at {mount} — `ops/shelf.py status {mount}` / `tap {mount}`"
        print(tp.notify("mnem shelf", line) if a.notify else line)
    return 0


def _key_for(keyring_path):
    """`book_uuid -> content key | None` from the custodian's keyring file, for the post-tap file check
    (docs/flat-commit-fee-plan.md 3b). Read once; the keys stay in this process and are never printed."""
    if not keyring_path:
        return None
    from content.keyring import KeyRing
    ring = KeyRing.load(os.path.expanduser(keyring_path))

    def key_for(book):
        try:
            return ring.key_for(book)
        except Exception:  # noqa: BLE001 — a book the keyring lacks: that channel's files are not checked
            return None
    return key_for


def _plan(mount, rpc_override=None, remirror=False, keyring=None):
    marker, chain = sh.recognise(mount)
    acc = tp.load_access(chain.code)
    rpc = rpc_override or acc.rpc
    if not rpc or not acc.store_ref:
        raise sh.ShelfError(f"chain {chain.code} has no rpc/store_ref; run `ops/shelf.py access {chain.code} …`")
    sid = marker["series_id"]
    index = tp.open_index(sid)
    ranges = tp.GcsRanges(acc.artifacts_bucket) if acc.artifacts_bucket else None
    plan = tp.plan_tap(mount, view=tp.rpc_view(rpc), make_source=tp.source_factory(acc.store_ref),
                       ranges=ranges, index=index, remirror=remirror,
                       storage_folders=tp.storage_folders(acc.store_ref), key_for=_key_for(keyring))
    return plan, index


def cmd_status(a) -> int:
    plan, _ = _plan(a.mount, a.rpc)
    print(plan.describe())
    return 0


def _next_volume_prompt(series_id):
    def next_volume(full):
        print(f"\n{full.vid} is full and sealed. Connect the next volume of {series_id} and press Enter "
              f"(or type q to stop; the tap resumes next time).")
        try:
            if input().strip().lower() == "q":
                return None
        except EOFError:
            return None
        cands = sorted(((t.parse_volume_id(m["volume_id"]).volume_seq, mount) for mount, m in tp.connected_volumes()
                        if m["series_id"] == series_id and m["volume_id"] != full.vid
                        and t.parse_volume_id(m["volume_id"]).volume_seq > full.ref.volume_seq))
        for _seq, mount in cands:                   # the lowest-numbered unsealed volume after the full one
            vol = tp.te.Volume(mount)
            if not vol.sealed_by():
                print(f"continuing on {vol.vid}")
                return vol
        print("no unsealed volume of the series is connected; stopping (run tap again later)")
        return None
    return next_volume


def _plan_summary(plan) -> dict:
    """What the live view shows about the plan (no secrets: channel numbers, roots, block heights)."""
    chans = [{"channel": c.channel, "from_root": c.from_root, "to_root": c.to_root,
              "namespace": c.source.own_ns} for c in plan.channels]
    b = plan.blocks
    return {"channels": chans, "finalized": getattr(plan, "finalized", None),
            "on_chain": getattr(plan, "on_chain", None), "coverage": plan.coverage(),
            "blocks_from": getattr(b, "after", None) if b else None,
            "describe": plan.describe().splitlines()[:40]}


def _gcs_sizes():
    """(key, size) of every object under a `<bucket>/<prefix>` namespace, read-only (ADC)."""
    from google.cloud import storage  # noqa: PLC0415
    client = storage.Client()

    def sizes(ns: str):
        bucket, _, prefix = ns.partition("/")
        for b in client.list_blobs(bucket, prefix=prefix):
            yield b.name, b.size
    return sizes


def run_tap(mount, *, rpc=None, remirror=False, keyring=None, file_manifests=True, manifests_note=None, next_volume=None,
            agree=lambda: True):
    """Plan a tap of the volume at `mount`, run it when `agree()` says so, and stage its records. Returns
    `tapper.run_and_stage`'s summary with the finalized height it was planned at, or None when nothing was tapped
    (`cmd_tap` for a terminal, `arann copies` for an archive arann looks after)."""
    plan, index = _plan(mount, rpc, remirror=remirror, keyring=keyring)
    print(plan.describe())
    if (not plan.channels and plan.blocks is None) or not agree():
        return None
    from physical import tap_progress as tpg  # noqa: PLC0415
    marker, chain = sh.recognise(mount)
    tid = t.tap_id(*t.parse_series_id(plan.series_id), plan.tap_seq)
    prog = tpg.ProgressWriter(
        tid, series_id=plan.series_id, mount=os.path.abspath(mount), volume_id=marker["volume_id"],
        chain=chain.name, plan=_plan_summary(plan))
    print(f"live view: {sys.executable} {os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tap-tui.py')}")
    prog.phase("survey")
    try:
        prog.totals(tpg.survey(plan.channels, index, _gcs_sizes()))
    except Exception as e:  # noqa: BLE001 — totals are for the view only; the tap does not need them
        prog.log(f"survey failed ({type(e).__name__}); totals unknown")
    from physical import tap_resources as tr  # noqa: PLC0415
    applied = tr.lower_priority()
    prog.log("priority: " + (", ".join(applied) if applied else "unchanged"))
    guard = tr.MemoryGuard(on_pause=lambda m: (prog.log(m), prog.flush(force=True)))
    out = tp.run_and_stage(plan, index=index, volume=tp.te.Volume(mount),
                           next_volume=next_volume or _next_volume_prompt(plan.series_id), progress=prog, throttle=guard,
                           file_manifests=file_manifests, manifests_note=manifests_note)
    return {**out, "finalized": plan.finalized[0]}


def _agree_at_terminal() -> bool:
    try:
        answer = input("Tap now? [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    if answer != "y":
        print("nothing was done")
    return answer == "y"


def cmd_tap(a) -> int:
    out = run_tap(a.mount, rpc=a.rpc, remirror=a.remirror, keyring=a.keyring, file_manifests=a.file_manifests,
                  manifests_note=a.manifests_note, agree=(lambda: True) if a.yes else _agree_at_terminal)
    if out is None:
        return 0
    print(f"\n{out['tap_id']}: {out['status']} — {out['written']} blobs, {out['written_bytes']} bytes written")
    for p in out["staged"]:
        print(f"  staged {p}")
    for w in out["warnings"]:
        print(f"  ! {w}")
    if out.get("locations"):
        print(f"  staged {len(out['locations'])} location manifest(s) for the tapping book")
    for n in out.get("notes") or ():
        print(f"  {n}")
    if out["status"] == "complete" and not a.file_manifests:
        print("Staged for the inventory book only; this tap's manifests are NOT for the tapping book "
              "(do not run stage-locations for it).")
    elif out["status"] == "complete":
        print("Staged for the inventory and tapping books; filing them waits for your word.")
    return 0


def cmd_watch(a) -> int:
    import time  # noqa: PLC0415
    seen = set()
    while True:
        now = {m["volume_id"]: mount for mount, m in tp.connected_volumes()}
        for vid, mount in now.items():
            if vid not in seen:
                print(tp.notify("mnem shelf", f"{vid} connected at {mount} — run `ops/shelf.py tap {mount}`"),
                      flush=True)
        seen = set(now)
        if a.once:
            return 0
        time.sleep(a.interval)


def cmd_watcher_unit(a) -> int:
    script = os.path.abspath(__file__)
    if (a.platform or sys.platform) == "darwin":
        print("# save as ~/Library/LaunchAgents/net.mnem.shelf.plist, then: launchctl load <that file>")
        print(tp.launchd_plist(sys.executable, script, sh.shelf_dir()))
    else:
        for name, body in tp.systemd_user_units(sys.executable, script, sh.shelf_dir()).items():
            print(f"# save as ~/.config/systemd/user/{name}, then: systemctl --user enable --now {name}")
            print(body)
    return 0


# ---- file: the shelf records into the custodian's inventory, through the console (physical.shelf_filing) -----

def _staged_shelf_records(code: str, only_series=None) -> dict:
    """{series ID: {inventory path: staged yobj}} for chain `code` — its series, volumes and taps."""
    root = sh.staged_path("/storage")
    out: dict = {}
    for dirpath, _, files in os.walk(root):
        for name in sorted(files):
            if not name.endswith(".yobj") or name.startswith("._"):
                continue
            path = "/storage/" + os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
            sids = shf.series_ids([path])
            if len(sids) != 1:
                continue
            sid = sids.pop()
            if t.parse_series_id(sid)[0] != code or (only_series and sid != only_series):
                continue
            try:
                shf.record_kind(path, sid)
            except ValueError:
                continue                                  # not a shelf record (e.g. a manifest)
            out.setdefault(sid, {})[path] = sh.read_staged(path)
    return out


def _room(method: str, url: str, *, origin: str, fields=None, files=None, target=None) -> dict:
    """One call to the running Reading Room (the one writer). Raises ShelfError with the room's own words."""
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415
    import uuid as _uuid  # noqa: PLC0415
    body, headers = None, {}
    if method == "POST":
        boundary = _uuid.uuid4().hex
        parts = []
        for k, v in (fields or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for k, (fname, data) in (files or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                         f'Content-Type: application/octet-stream\r\n\r\n'.encode() + data + b"\r\n")
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers = {"Origin": origin, "Content-Type": f"multipart/form-data; boundary={boundary}"}
        if target:
            headers["X-Mnem-Target"] = target
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise sh.ShelfError(f"the room refused ({e.code}): {e.read().decode(errors='replace')[:400]}") from None


def cmd_file(a) -> int:
    """File a chain's staged shelf records into the custodian's inventory book, in three steps, each its own
    command so the person sees every chain write before it happens:
      (default)  print what would be filed, and the public request it would make;
      --stage    seal the bundle in YOUR principal book through the room (then push it on your word);
      --request  file the `file_shelf_records` request (pointer-only) for the custodian to approve."""
    code = a.code.upper()
    by_series = _staged_shelf_records(code, a.series)
    if not by_series:
        print(f"no shelf records are staged for chain {code}")
        return 1
    room, origin = (a.room or "").rstrip("/"), (a.room or "").rstrip("/")
    for sid, records in sorted(by_series.items()):
        saved = os.path.join(sh.shelf_dir(), "filing", f"{sid}.json")
        if a.request:
            if not os.path.exists(saved):
                raise sh.ShelfError(f"no bundle of {sid} was staged from this machine; run --stage first")
            with open(saved, "rb") as f:
                raw = f.read()
            bundle = json.loads(raw)
        else:
            bundle = shf.build_bundle(code, sid, records)
            raw = shf.bundle_bytes(bundle)
        params = shf.request_params(bundle, raw)
        print(f"{sid}: {len(bundle['records'])} record(s) for the custodian's inventory book")
        for p in params["paths"]:
            y = bundle["records"][p]
            print(f"  {p}  ({y.get('ytype')}, {y.get('name')})")
        print(f"  bundle {shf.bundle_path(sid)} in your principal book · sha256 {params['bundle_sha256'][:16]}…")
        if not (a.stage or a.request):
            print(f"  the public request: kind {shf.KIND}, target {sid}, params {sorted(params)} "
                  f"({len(params['paths'])} paths) — nothing about the disks rides it")
            continue
        if not room or not a.archive:
            raise sh.ShelfError("--stage and --request go through the running room: pass --room and --archive")
        # The room-wide route names each archive with its active identity and principal book (the per-archive
        # one answers the conversation folder only).
        where = _room("GET", f"{room}/api/conversation/where", origin=origin)
        here = next((c for c in where.get("chains") or ()
                     if c.get("archive") == a.archive and c.get("principal_book")), None)
        if not here:
            raise sh.ShelfError(f"the room knows no principal book for {a.archive}")
        pb, identity = here["principal_book"], here.get("identity") or ""
        base = f"{room}/api/archives/{a.archive}/books/{pb}"
        meta_path = saved[:-len(".json")] + ".staged-by.json"
        if a.stage:
            _room("POST", f"{base}/file", origin=origin, fields={"path": shf.bundle_path(sid)},
                  files={"file": (os.path.basename(shf.bundle_path(sid)), raw)}, target=a.target)
            os.makedirs(os.path.dirname(saved), exist_ok=True)
            with open(saved, "wb") as f:
                f.write(raw)
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({"archive": a.archive, "identity": identity, "principal_book": pb}, f)
            rows = _room("GET", f"{base}/pending", origin=origin).get("rows", [])
            print(f"  staged in your principal book {pb}; its batch now holds {len(rows)} row(s) — push it on "
                  f"your word, then run --request")
        else:
            with open(meta_path, encoding="utf-8") as f:
                staged_by = json.load(f)
            if (staged_by.get("identity"), staged_by.get("principal_book")) != (identity, pb):
                raise sh.ShelfError(f"the bundle of {sid} was staged as {staged_by.get('identity')} in "
                                    f"{staged_by.get('principal_book')}, and the room now acts as {identity} — "
                                    f"switch back, or --stage again as this identity")
            rows = _room("GET", f"{base}/pending", origin=origin).get("rows", [])
            if any(r.get("path") == shf.bundle_path(sid) for r in rows):
                raise sh.ShelfError(f"the bundle of {sid} is staged but not pushed yet; push your principal book "
                                    f"first (the custodian reads it from the chain)")
            label = f"File shelf records of {sid}"
            desc = (f"Please file the shelf records of disk series {sid} (" + ", ".join(
                os.path.basename(p)[:-5] for p in params["paths"]) + ") into the inventory book. "
                "The records are sealed in my principal book at " + shf.bundle_path(sid) + ".")
            out = _room("POST", f"{room}/api/archives/{a.archive}/requests", origin=origin,
                        fields={"kind": shf.KIND, "target": sid, "params": json.dumps(params),
                                "label": label, "description": desc, "identity": identity})
            print(f"  filed: {json.dumps(out)[:400]}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chain-add")
    c.add_argument("code")
    for f in ("--inventory-channel", "--deployment"):
        c.add_argument(f, required=True)
    # the vault's deployments/<deployment>/ already names the chain and its genesis; these only confirm them
    c.add_argument("--name", help="the chain name (default: the vault deployment's folder name)")
    c.add_argument("--genesis", help="the genesis hash (default: the vault deployment's deployment.json)")
    c.add_argument("--inventory-channel-id", type=int, help="the inventory book's channel NUMBER (the labels' QR)")
    c.set_defaults(fn=cmd_chain_add)
    cs = sub.add_parser("chain-set", help="set a configured chain's inventory channel NUMBER (the labels' QR link)")
    cs.add_argument("code")
    cs.add_argument("--inventory-channel-id", type=int, required=True)
    cs.set_defaults(fn=cmd_chain_set)
    sub.add_parser("chains").set_defaults(fn=cmd_chains)
    r = sub.add_parser("register")
    r.add_argument("code")
    r.add_argument("--series", type=int, required=True)
    rw = r.add_mutually_exclusive_group(required=True)
    rw.add_argument("--device", help="the WHOLE disk, e.g. /dev/sdb or /dev/disk4")
    rw.add_argument("--container", help="a NEW VeraCrypt container file (…/<VID>.hc) on an external disk; "
                                        "nothing else on that disk is touched (macOS, S2)")
    r.add_argument("--size", help="the container's size, e.g. 20G (with --container)")
    r.add_argument("--mount", required=True, help="where to mount the new volume")
    r.add_argument("--site", help="where the series' shelf is (required for a new series)")
    r.add_argument("--serial", help="the disk's serial, when the OS does not report it")
    r.add_argument("--make")
    r.add_argument("--model")
    r.add_argument("--chainspec", help="the chain's raw chainspec, copied onto the disk")
    r.add_argument("--apply", action="store_true", help="ERASE the disk and register it (asks you first)")
    r.set_defaults(fn=cmd_register)
    g = sub.add_parser("recognise")
    g.add_argument("mount")
    g.set_defaults(fn=cmd_recognise)
    sub.add_parser("volumes").set_defaults(fn=cmd_volumes)
    lb = sub.add_parser("labels")
    lb.add_argument("volume_id")
    lb.set_defaults(fn=cmd_labels)
    ps = sub.add_parser("passphrase-show")
    ps.add_argument("series_id")
    ps.set_defaults(fn=cmd_passphrase_show)
    op = sub.add_parser("open", help="unlock and mount a registered volume with its series passphrase")
    op.add_argument("volume_id")
    ow = op.add_mutually_exclusive_group(required=True)
    ow.add_argument("--device", help="the WHOLE disk, e.g. /dev/disk4")
    ow.add_argument("--container", help="the volume's container file (…/<VID>.hc)")
    op.add_argument("--mount", help="where to mount it (default ~/mnem-shelf/mnt/<volume id>)")
    op.set_defaults(fn=cmd_open)
    cl = sub.add_parser("close", help="unmount and lock a volume")
    cl.add_argument("mount")
    cl.set_defaults(fn=cmd_close)
    ac = sub.add_parser("access")
    ac.add_argument("code")
    ac.add_argument("--rpc")
    ac.add_argument("--store-ref")
    ac.add_argument("--artifacts-bucket")
    ac.set_defaults(fn=cmd_access)
    sc = sub.add_parser("scan")
    sc.add_argument("--notify", action="store_true")
    sc.set_defaults(fn=cmd_scan)
    st = sub.add_parser("status")
    st.add_argument("mount")
    st.add_argument("--rpc", help="override the chain's configured rpc (e.g. a tunnel)")
    st.set_defaults(fn=cmd_status)
    lq = sub.add_parser("locations", help="stage a series' manifests for the tapping book, where they are the blob locations (backfill)")
    lq.add_argument("series_id")
    lq.set_defaults(fn=cmd_locations)
    dq = sub.add_parser("disk-state", help="re-stage a series' volume records with how each filled and which "
                                           "books are on it, from the staged taps (backfill)")
    dq.add_argument("series_id")
    dq.set_defaults(fn=cmd_disk_state)
    tq = sub.add_parser("tap")
    tq.add_argument("mount")
    tq.add_argument("--rpc", help="override the chain's configured rpc (e.g. a tunnel)")
    tq.add_argument("--yes", action="store_true", help="do not ask before tapping")
    tq.add_argument("--remirror", action="store_true",
                    help="also mirror the GCS prefix of channels whose root has not moved (a catch-up)")
    tq.add_argument("--keyring", default=os.environ.get("MNEM_TAP_KEYRING"),
                    help="the custodian's content keyring (JSON); with it every tap ENDS by checking that every "
                         "file — each object, each declared manifest and its chunks — is on the series, and a "
                         "tap missing any is recorded partial. Default $MNEM_TAP_KEYRING. Without it the tap "
                         "record says files were not checked.")
    tq.add_argument("--no-file-manifests", dest="file_manifests", action="store_false",
                    help="chain sleep's FINAL tap: record `manifests_filed: false` in the tap record and stage NO "
                         "locations for the tapping book (filing them would be a write after the final block)")
    tq.add_argument("--manifests-note", default=None,
                    help="with --no-file-manifests: the record's manifests_note (default: where the manifests are)")
    tq.set_defaults(fn=cmd_tap)
    fl = sub.add_parser("file", help="file a chain's shelf records into the custodian's inventory (console)")
    fl.add_argument("code")
    fl.add_argument("--series", help="only this series (default: every staged series of the chain)")
    fl.add_argument("--room", help="the running Reading Room, e.g. http://127.0.0.1:8378")
    fl.add_argument("--archive", help="the archive's name in the room")
    fl.add_argument("--target", help="the principal book's target-card fingerprint (X-Mnem-Target)")
    step = fl.add_mutually_exclusive_group()
    step.add_argument("--stage", action="store_true", help="seal the bundle in your principal book (stage only)")
    step.add_argument("--request", action="store_true", help="file the pointer-only request for the custodian")
    fl.set_defaults(fn=cmd_file)
    w = sub.add_parser("watch")
    w.add_argument("--interval", type=int, default=30)
    w.add_argument("--once", action="store_true")
    w.set_defaults(fn=cmd_watch)
    wu = sub.add_parser("watcher-unit")
    wu.add_argument("--platform")
    wu.set_defaults(fn=cmd_watcher_unit)
    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except (sh.ShelfError, tp.te.TapError, ValueError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nstopped; whatever was checkpointed stays valid — run the same command again to resume",
              file=sys.stderr)
        return 130
    except Exception as e:  # noqa: BLE001 — a closed tunnel, a 403 from GCS, a missing blob: say it plainly
        print(f"failed: {type(e).__name__}: {e}\n(whatever was checkpointed stays valid; fix the cause and run "
              f"the same command again)", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
