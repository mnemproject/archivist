"""Copies of a cloud archive on the person's own hard disks: `arann copies <dep> [status|connect|setup|copy <disk>]`.

The copying itself is the tapping engine (`ops/shelf.py`, `services/physical/physical/tapper.py`): an encrypted disk,
registered once, that takes what is new each time and carries on where it stopped. This module points it at an archive
arann made, runs it as one action of that archive, and says how it stands. `status` answers `arann-disk-copies/1`,
described field by field in `checklistformat.py`.

WHAT A COPY READS. The content bucket (sealed files) and the artifacts bucket (the chain's exported block ranges), with
the person's own Google sign-in, read only; and the chain itself, without a key, through the tunnel `arann up` keeps open.
The engine asks the chain which files belong to it, so a paused archive cannot be copied.

THE CHAIN'S HISTORY comes from the artifacts bucket too (`blocks/ranges/`), and the chain node saves it there first, as part of
each copy (`chainexport`). That stops the chain for a moment, so `before_yes` says so. When it cannot be saved the files are
copied all the same, and `status` says why the copy is not complete. When the chain does not come back, nothing is copied.

`complete` MEANS: the last copy of the disk's series ended, and every object that the archive's bucket listed for its books when
that copy began is on the series, each read back from the disk and hashed to its own name; and so is the chain's history up
to the block saved then. It is a comparison with the bucket, made without a key: what the bucket itself had lost, or holds in
folders of no book, it cannot tell. It is a fact of the whole series, never of one disk of it.
The engine ends a tap that had to skip an object as complete, and then looks only at channels that moved. So each copy
compares first (`tapper.unheld`), and mirrors every channel again until one run leaves nothing out.

WHAT ERASES A DISK IS NEVER RUN HERE. `setup` prints the commands for the disks it finds. The person runs them.

`status` WRITES NOTHING and asks neither Google nor the chain. It reads the shelf's records, this archive's own, and which
disks are attached. Anything it cannot know that way (how far the chain is, how much there is to copy) is what the last
look recorded: `connect`, a copy, or `status --check`.

THE LOCKS. A copy holds the checklist's one-action lock and the upgrade lock (which `arann pause` takes) until it ends.
"""
from __future__ import annotations

import contextlib
import functools
import glob
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from . import autopause, backup as bk, chainexport as cx, chainnode as cn, chainupgrade as cu, checklist as cl, checklistrun as cr, gcppause, gcpplace, upgrade as up
from .checklist import ChecklistError, clean
from .checklistformat import COPIES
from .manifest import REPO_ROOT

#: US$ for each GiB read from Cloud Storage over the internet: "General network usage", the first 10 TiB of a month, to Asia
#: and to the rest of the world, as https://cloud.google.com/storage/pricing said on 2026-12-27. Australia is 0.19 and China
#: 0.23 there, and larger months cost less, so it is an estimate; the project's bill is the truth.
EGRESS_USD_PER_GIB = 0.12
GIB, GB = 1 << 30, 10 ** 9
LOCAL_TIMEOUT = 15
PAUSES = ("Your chain stops for a moment first, while its history is saved, and starts again by itself. The first time can take "
          "some minutes.")
SAFE = "Nothing is lost. Your archive is only read, and what is already on the disk stays there."

VERACRYPT = {"darwin": "FUSE-T (www.fuse-t.org), then the FUSE-T version of VeraCrypt (www.veracrypt.fr), into Applications",
             "linux": "VeraCrypt (www.veracrypt.fr) and your system's exfatprogs package"}
LUKS = "cryptsetup, e2fsprogs and util-linux (on Debian or Ubuntu: sudo apt install cryptsetup e2fsprogs util-linux)"


def _local(argv, stdin=None) -> "tuple[int, str]":
    """One question to this computer (which disks are attached, which process holds a lock). It changes nothing."""
    try:
        p = subprocess.run(list(argv), input=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=LOCAL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return p.returncode, p.stdout.decode("utf-8", "replace")


@functools.lru_cache(maxsize=1)
def shelf_tool():
    """`ops/shelf.py`, loaded from beside this arann: the one way into the tapping engine."""
    file = REPO_ROOT / "ops" / "shelf.py"
    spec = importlib.util.spec_from_file_location("arann_ops_shelf", file)
    try:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except (ImportError, OSError) as e:
        raise ChecklistError(f"the part of the Archivist that copies to disks is not installed ({clean(e, 160)}). Install it "
                             f"with: {shlex.quote(str(REPO_ROOT / 'ops' / 'setup.sh'))} --deps") from None
    return mod


@contextlib.contextmanager
def _as_this_archive(project: str):
    """Google's own library, on this archive's project and the person's sign-in: a shell that still has another
    deployment's exports (an emulator, a throwaway signer) must not decide what is read."""
    names = ("GOOGLE_CLOUD_PROJECT", "STORAGE_EMULATOR_HOST", "GOOGLE_APPLICATION_CREDENTIALS")
    had = {k: os.environ.pop(k, None) for k in names}
    os.environ["GOOGLE_CLOUD_PROJECT"] = project
    try:
        yield
    finally:
        for k, v in had.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


@contextlib.contextmanager
def _ends_cleanly():
    """A polite kill ends a copy as Ctrl-C does: what was copied is recorded, and the disk is let go of."""
    def stop(*_):
        raise KeyboardInterrupt
    try:
        had = signal.signal(signal.SIGTERM, stop)
    except ValueError:                                       # not the main thread
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, had)


def explain(error, *, dep: str, volume: str, there: bool) -> dict:
    """A copy that stopped, as the person should read it. `there`: is the disk still attached and open?"""
    text = clean(error, 2000)
    again = f"arann copies {dep} copy {volume} --yes"
    if isinstance(error, _CheckFirst):
        return cl.problem(f"{volume} was pulled out, or this computer stopped, in the middle of a copy.", SAFE,
                          "Check the disk first (on a Mac: Disk Utility, First Aid). When it is fine, copy again.",
                          f"{again} --disk-checked", "check")
    if not there:
        return cl.problem(f"{volume} is no longer connected.", SAFE,
                          "Connect and unlock it, then copy again. It carries on from where it stopped.",
                          f"arann copies {dep} setup", "gone")
    if gcpplace.signin_hint(text) or re.search(r"DefaultCredentialsError|default credentials|RefreshError|Reauthenticat|"
                                               r"HTTPError 401|Unauthorized", text, re.I):
        return cl.problem("Google asks you to sign in again.", SAFE, "Sign in, then copy again.", cl.SIGN_IN, "signin")
    if re.search(r"Forbidden|HTTPError 403|does not have storage", text, re.I):
        return cl.problem("Google says your account may not read this archive's files.", SAFE,
                          "Sign in with the account that owns the project, then copy again.", cl.SIGN_IN, "permission")
    if re.search(r"No space left|ENOSPC", text):
        return cl.problem(f"{volume} is full.", SAFE, "Set up the next disk, then copy to it.", f"arann copies {dep} setup", "full")
    if re.search(r"Connection (refused|reset|aborted)|ConnectionRefused|WebSocket|Broken pipe|timed? ?out|Errno (54|60|61|104|"
                 r"110|111)|Max retries|Name or service not known|nodename nor servname", text, re.I):
        return cl.problem("This computer lost its line to your archive.", SAFE,
                          "Check your internet connection and open the line again. Then copy again.", f"arann up {dep}", "net")
    if "wrong endpoint" in text:
        return cl.problem("Another chain answered where this archive's chain should be, so nothing was copied.", SAFE,
                          "Start this archive's own line, then copy again.", f"arann up {dep}", "chain")
    return cl.problem(f"The copy onto {volume} stopped: {clean(text, 200)}", SAFE,
                      "Copy again. It carries on from where it stopped.", again, "other")


class _CheckFirst(ChecklistError):
    """The disk was left in the middle of a copy, and its filesystem keeps no journal."""


class Copies:
    """One archive's disks. `run` asks this computer (tests give a double); `say` is the person's terminal."""

    def __init__(self, name: str, *, seams: Optional[cl.Seams] = None, run: Callable = _local, platform: Optional[str] = None,
                 say: Optional[Callable[[str], None]] = None, gcloud: Callable = cx.gcloud,
                 look: Optional[Callable[[], cn.Live]] = None, sleep=time.sleep, clock=time.monotonic):
        out = sys.stdout
        self.name, self.run, self.say = name, run, say or (lambda s: print(s, file=out, flush=True))
        self.platform = "linux" if (platform or sys.platform).startswith("linux") else platform or sys.platform
        self.gcloud, self.sleep, self.clock = gcloud, sleep, clock
        self.a = cl.Archive.open(name, seams)
        self.look_at_chain = look or (lambda: cn.live(self._where_from()["rpc"].replace("ws://", "http://", 1)))
        self.tool = shelf_tool()
        self.sh, self.t, self.tp, self.sf = self.tool.sh, self.tool.t, self.tool.tp, self.tool.sf

    # -- the records -------------------------------------------------------------------------------------------------
    @property
    def rec(self) -> cl.Records:
        return self.a.records

    def mine(self) -> dict:
        got = self.rec.read().get("copies")
        return got if isinstance(got, dict) else {}

    def _note(self, **fields) -> None:
        def edit(b):
            b["copies"] = {**(b.get("copies") if isinstance(b.get("copies"), dict) else {}), **fields}
        self.rec.change(edit)

    @property
    def genesis(self) -> Optional[str]:
        return self.a.founding.get("genesis") if self.a.founding.get("committed_at") else None

    def row(self):
        """This archive on the shelf, or None. It is matched by its genesis, never by a name."""
        return next((c for c in self.sh.load_chains().values() if self.genesis and c.genesis == self.genesis), None)

    def _paused(self) -> Optional[str]:
        got = gcppause.state(self.a.data)
        return got and str(got["state"])

    def _upgrading(self) -> bool:
        """Has a chain upgrade begun and not ended? A record that cannot be read counts as one."""
        root = self.a.data / "chain"
        try:
            return bool(cu.begun(root)) or (root / cn.MOVING).exists()
        except (cu.ChainUpgradeError, cn.ChainNodeError):
            return True

    def _where_from(self) -> dict:
        n = cl.gr.names(self.name, self.a.settings)
        bucket = (self.a.placement or {}).get("content_bucket") or n["content"]
        return {"rpc": self.a.manifest.exports.get("MNEM_RPC", "ws://127.0.0.1:9944"), "store_ref": f"gs://{bucket}",
                "artifacts_bucket": n["artifacts"]}

    def ready(self) -> bool:
        row = self.row()
        return row is not None and self.tp.load_access(row.code).__dict__ == self._where_from()

    # -- connect -----------------------------------------------------------------------------------------------------
    def _connect(self):
        """Tell the shelf about this archive, from arann's own records. Run again, it changes nothing."""
        if not self.genesis:
            raise ChecklistError(f"{self.name} is not founded yet, so there is nothing to copy. See what comes next with: arann "
                                 f"checklist {self.name}")
        sh, row = self.sh, self.row()
        channel = int(self.a.founding["books"]["custodian"]["inv_cid"])
        try:
            if row is None:
                row = sh.ChainConfig(code=self._code(), name=self.name, genesis=self.genesis, inventory_channel=str(channel),
                                     deployment=self.name, inventory_channel_id=channel)
                sh.add_chain(row)
            elif row.inventory_channel_id is None:
                sh.set_inventory_channel_id(row.code, channel)
            if not self.ready():
                self.tp.set_access(row.code, **self._where_from())
        except ValueError as e:
            raise ChecklistError(f"the list of disks on this computer refused {self.name}: {clean(e)}") from None
        return self.row()

    def _code(self) -> str:
        """Three capital letters no other archive of this computer has. They are printed on the disk's label."""
        taken = set(self.sh.load_chains()) | set(self.t.CHAIN_CODES)
        letters = re.sub("[^A-Z]", "", self.name.upper()) + "XYZ"
        tries = [letters[0] + letters[i] + letters[j] for i in range(1, len(letters)) for j in range(i + 1, len(letters))]
        tries += [letters[0] + x + y for x in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" for y in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
        code = next((c for c in tries if c not in taken), None)
        if code is None:
            raise ChecklistError("no three-letter name is free on this computer for this archive's disks")
        return code

    def connect(self) -> int:
        with cr.one_action(self.rec):
            was = self.ready()
            row = self._connect()
            if not was:
                self.rec.say("This computer now knows where to copy your archive from")
            self.say(f"{self.name}'s disks are named {row.code}. Nothing was changed on any disk.")
            if not self._paused():
                try:
                    self._look()
                except Exception as e:  # noqa: BLE001 — connected all the same; how much there is can be asked later
                    self.say(f"How much there is to copy is not known yet: {self._why(e)['what']}")
        self.say(render(self.status()))
        return cr.DONE

    # -- looking at the archive --------------------------------------------------------------------------------------
    def look(self) -> None:
        """How far the chain is and how much there is to copy, read from the archive and recorded."""
        with cr.one_action(self.rec):
            self._may_read()
            try:
                self._look()
            except Exception as e:  # noqa: BLE001
                p = self._why(e)
                raise ChecklistError(f"{p['what']} {p['next']}" + (f" $ {p['command']}" if p["command"] else "")) from None

    def _why(self, e, volume: str = "the disk") -> dict:
        return explain(e if isinstance(e, ChecklistError) else f"{type(e).__name__}: {e}", dep=self.name, volume=volume, there=True)

    def _may_read(self) -> None:
        paused = self._paused()
        if paused:
            raise ChecklistError(f"this archive is {paused}, and a copy asks its chain what belongs to it. Resume the archive first: "
                                 f"arann resume {self.name} --target gcp")
        if not self.ready():
            raise ChecklistError(f"this computer does not know where to copy from yet: arann copies {self.name} connect")

    def _look(self) -> dict:
        here = self._where_from()
        with _as_this_archive(self.a.settings.project):
            height = int(self.tp.rpc_view(here["rpc"]).finalized_head()[0])
            sizes = self.tool._gcs_sizes()
            total = sum(int(n or 0) for _, n in sizes(here["store_ref"][len("gs://"):] + "/"))
            total += sum(int(n or 0) for _, n in sizes(f"{here['artifacts_bucket']}/{self.tp.GcsRanges.PREFIX}"))
        seen = {"height": height, "bytes": total, "at": cl._iso_now()}
        had = self.mine().get("problem") or {}
        # it was about not knowing this, or about a chain that has just answered
        self._note(seen=seen, **({"problem": None} if had.get("size") or had.get("code") == "chain-down" else {}))
        return seen

    # -- the disks ---------------------------------------------------------------------------------------------------
    def volumes(self, row) -> list:
        """[(volume ID, its record)] of this archive's disks, as registered on this computer."""
        return [(v, r) for v, r in self.sh.staged_volumes() if row and self.t.parse_volume_id(v).chain_code == row.code]

    def mounted(self) -> dict:
        """{volume ID: where it is open}. A disk of another chain is never one of ours, whatever it is called."""
        return {m["volume_id"]: mount for mount, m in self.tp.connected_volumes() if m.get("chain_genesis") == self.genesis}

    def attached(self) -> list:
        """The external disks this computer reports, as [(path, bytes)]. A question it cannot answer is no disks."""
        try:
            if self.platform == "darwin":
                import plistlib
                rc, out = self.run(["diskutil", "list", "-plist", "external", "physical"])
                rows = plistlib.loads(out.encode()).get("AllDisksAndPartitions", []) if rc == 0 else []
                return [("/dev/" + d["DeviceIdentifier"], int(d.get("Size") or 0)) for d in rows]
            if self.platform == "linux":
                rc, out = self.run(["lsblk", "-J", "-b", "-d", "-o", "PATH,TYPE,TRAN,SIZE"])
                rows = json.loads(out).get("blockdevices") or [] if rc == 0 else []
                return [(d["path"], int(d.get("size") or 0)) for d in rows
                        if d.get("type") == "disk" and str(d.get("tran")).lower() in self.sf.EXTERNAL_TRANSPORTS]
        except Exception:  # noqa: BLE001 — an answer of another shape
            pass
        return []

    def locked(self, vols: list, opened: dict) -> dict:
        """{volume ID: device, or container file} of the disks that are attached and not open: the same size and, when it is
        told, serial."""
        want, out = [(v, r) for v, r in vols if v not in opened], {}
        for vid, r in want:                                  # a file on some other disk that is open now
            name = str(r.get("serial_number") or "").rpartition(":")[2]
            if name.endswith(".hc") and "/" not in name:
                for f in (f for root in self.tp.mount_roots() for deep in ("*", "*/*")
                          for f in glob.glob(os.path.join(glob.escape(root), deep, glob.escape(name)))):
                    with contextlib.suppress(OSError):
                        if os.path.getsize(f) == int(r.get("capacity_bytes") or -1):
                            out[vid] = f
        for path, size in self.attached() if want else ():
            for vid, r in want:
                if vid in out or int(r.get("capacity_bytes") or -1) != size:
                    continue
                with contextlib.suppress(ValueError):
                    self.sf.check_registered_disk(self.sf.probe_device(path, run=self.run, platform=self.platform), r)
                    out[vid] = path
                    break
        return out

    def _full(self, vid: str, mount: Optional[str] = None) -> bool:
        sid = self.t.parse_volume_id(vid).series_id
        notes = [*self.tp.staged_taps(sid), *self.tp.staged_progress(sid).values()]
        if any(vid in (r.get("sealed_volumes") or ()) for r in notes):
            return True
        with contextlib.suppress(Exception):
            return bool(mount and self.tp.te.Volume(mount).sealed_by())
        return False

    def _disk(self, vid: str, r: dict, *, mount: Optional[str], locked: bool, mine: dict, height: int) -> dict:
        import shutil
        sid = self.t.parse_volume_id(vid).series_id
        taps = [x for x in self.tp.staged_taps(sid) if x.get("status") == "complete"]
        fr = self.tp.series_frontier(sid)
        last = max((x for x in taps if vid in (x.get("volumes") or ())), key=lambda x: x["tap_seq"], default=None)
        open_ = bool(fr.progress) or (mine.get("problem") or {}).get("volume") == vid or (mine.get("now") or {}).get("volume") == vid
        room = {"free_gb": None, "used_gb": None}
        if mount:
            with contextlib.suppress(Exception):
                open_ = open_ or bool(set(self.tp.te._unfinished_taps(mount)) - fr.complete)
            with contextlib.suppress(OSError):
                u = shutil.disk_usage(mount)
                room = {"free_gb": round(u.free / GB, 1), "used_gb": round(u.used / GB, 1)}
        files_ok = last is not None and all(f.get("complete") for f in (last.get("fixity") or {}).get("files") or ()
                                            if f.get("checked"))
        make = " ".join(str(r[k]) for k in ("make", "model") if r.get(k))
        size = f"{int(r['capacity_bytes']) / 1e12:.2f} TB" if r.get("capacity_bytes") else ""
        return {"volume": vid, "label": clean(f"{vid}" + (f" ({', '.join(x for x in (make, size) if x)})" if make or size else "")),
                "state": "connected" if mount else "locked" if locked else "away",
                "last_copy": last.get("finished_at") if last else None,
                "complete": bool(files_ok and self._has_history(sid, fr, mine) and not open_
                                 and self._lacks(sid, fr, mine) == []),
                "behind_blocks": max(0, height - fr.blocks_to) if last and fr.blocks_to and height else None,
                **room, "actions": []}

    @staticmethod
    def _lacks(sid: str, fr, mine: dict) -> Optional[list]:
        """What the last copy of the series left out, in words. None: that copy was not compared with the bucket."""
        said = (mine.get("compared") or {}).get(sid) or {}
        return said.get("lacks") if said.get("tap") == fr.last_seq and fr.last_seq else None

    @staticmethod
    def _shared_only(un) -> Optional[str]:
        """What is missing, as one hash, when all of it is in the shared folder (a file that only a sealed record names is
        in no walk). None when nothing is, or something else is too."""
        if set(un.objects) != {None}:
            return None
        return hashlib.sha256(json.dumps(sorted(map(list, un.objects[None]))).encode()).hexdigest()

    def _in_words(self, un, warnings: list) -> list:
        """What a comparison found missing. The page shows it, so it names no object."""
        def files(n):
            return f"{n:,} file{'' if n == 1 else 's'}"
        out = [f"{files(len(got))} of channel {c}" for c, got in sorted((k, v) for k, v in un.objects.items() if k is not None)]
        if un.objects.get(None):
            out.append(f"{files(len(un.objects[None]))} shared between books")
        out += [f"{files(n)} of {'the shared folder' if c is None else f'channel {c}'} in a form a copy does not know"
                for c, n in sorted(un.odd.items(), key=lambda x: (x[0] is None, x[0] or 0))]
        out += [f"{files(n)} of channel {c}, whose records are not on the chain yet" for c, n in sorted(un.rootless.items())]
        out += [f"channel {c} ({why})" for c, why in un.channels]
        if warnings and not un.objects:
            out.append(f"{len(warnings):,} thing{'' if len(warnings) == 1 else 's'} the copy could not finish "
                       f"({clean(warnings[0], 160)})")
        return [clean(x, 300) for x in out]

    @staticmethod
    def _has_history(sid: str, fr, mine: dict) -> bool:
        """Did the last copy start by saving the history, and does the disk hold all that was saved?"""
        saved = ((mine.get("history") or {}).get(sid) or {}).get("to")
        return bool(saved) and fr.blocks_to >= saved

    # -- how it stands -----------------------------------------------------------------------------------------------
    def status(self) -> dict:
        mine, row, paused, ready = self.mine(), self.row(), self._paused(), self.ready()
        vols, opened = self.volumes(row), self.mounted() if row else {}
        locked, seen = self.locked(vols, opened), mine.get("seen") or {}
        backed = cl._last_backup(self.a).get("finalized")
        height = max(seen.get("height") or 0, backed if isinstance(backed, int) else 0)
        disks = [self._disk(v, r, mount=opened.get(v), locked=v in locked, mine=mine, height=height) for v, r in vols]
        now, trouble = self._now(mine, [d["volume"] for d in disks]), mine.get("problem")
        if mine.get("now") and now is None:
            trouble = self._cut_off(mine["now"]["volume"])
        if trouble and trouble.get("code") == "signin" and cl._signin_again({"problems": [trouble]}, self.a.who) is None:
            trouble = None                                   # they signed in since
        full = [d["volume"] for d in disks if self._full(d["volume"], opened.get(d["volume"]))]
        upgrading = self._upgrading()
        if ready and not paused and not upgrading and now is None and not cl.held(self.rec.lock):
            for d in disks:
                if d["state"] == "connected" and d["volume"] not in full:
                    d["actions"] = ["copy"]
        first = not any(d["last_copy"] for d in disks)
        cost = round(seen["bytes"] / GIB * EGRESS_USD_PER_GIB, 2) if first and seen.get("bytes") is not None else None
        return {"format": COPIES, "deployment": self.name, "ready": ready, "disks": disks, "now": now,
                "problem": None if now else cl._public(trouble), "your_turn": None if now else self._turn(disks, full),
                "note": self._says(disks, ready=ready, paused=paused, upgrading=upgrading, cost=cost, seen=seen, mine=mine),
                "before_yes": PAUSES if any(d["actions"] for d in disks) else None, "cost_usd_estimate": cost}

    def _now(self, mine: dict, known: list) -> Optional[dict]:
        """The copy that is running. How far it is comes from the engine's own progress file."""
        now = mine.get("now")
        if not (now and cl._alive(now.get("pid")) and cl.held(self.rec.lock) and now["volume"] in known):
            return None
        out = {"volume": now["volume"], "doing": now.get("doing") or "Looking at what is new", "done": 0, "of": 0,
               "started_at": now["started_at"]}
        from physical import tap_progress as tpg
        try:
            p = json.loads(Path(tpg.latest_progress() or "").read_text())
            if p["pid"] != now["pid"] or p["volume_id"] != now["volume"]:
                return out
            done, of = int(p["done"]["bytes"]), int(p["total"]["bytes"])
            phase = p["phase"]
        except (OSError, ValueError, KeyError, TypeError):
            return out
        words = {"copy": "Copying your files", "blocks": "Copying your chain's history", "verify": "Checking the copy",
                 "completeness": "Checking the copy", "stage": "Writing down what was copied"}
        return {**out, "doing": words.get(phase, out["doing"]), "done": done, "of": max(of, done) if of else 0}

    def _cut_off(self, volume: str) -> dict:
        return cl.problem(f"The copy onto {volume} was cut off before it finished.", SAFE,
                          "Copy again. It carries on from where it stopped.", f"arann copies {self.name} copy {volume} --yes",
                          "interrupted")

    def _turn(self, disks: list, full: list) -> Optional[dict]:
        setup = f"arann copies {self.name} setup"
        if not self.genesis:
            return None
        if not disks:
            return cl._turn("Set up a hard disk of yours. This only shows the disks it finds and the commands to run; it erases "
                            "nothing by itself. Setting up a disk does erase it, so you run that yourself.", setup)
        for sid in sorted({self.t.parse_volume_id(v).series_id for v in full}):
            newest = self.sh.staged_volume_ids(sid)[-1]
            if newest in full:
                return cl._turn(f"{newest} is full. Set up one more disk, and the copy goes on there.", setup)
        shut = [d["volume"] for d in disks if d["state"] == "locked"]
        if shut and not any(d["state"] == "connected" for d in disks):
            return cl._turn(f"{shut[0]} is connected but locked. This shows the command that unlocks it; nothing on it is "
                            "erased.", setup)
        return None

    def _says(self, disks, *, ready, paused, upgrading, cost, seen, mine) -> str:
        if not self.genesis:
            return "Your archive is not founded yet. Copies on your own disks start after that."
        if paused:
            return f"Your archive is {clean(paused)}, so nothing can be copied now. Resume it first."
        if not ready:
            return "This computer does not know yet where to copy your archive from. Connecting it changes nothing on any disk."
        if upgrading:
            return "Your chain is in the middle of an upgrade. Finish that first; then you can copy."
        if cost is not None:
            return (f"The first copy is about {seen['bytes'] / GB:,.1f} GB. Google charges for reading it out, about "
                    f"US${cost:,.2f}. Copies after it take only what is new.")
        copied = [d for d in disks if d["last_copy"]]
        if not copied:
            return "How much there is to copy, and what Google charges for reading it, is not known yet."
        lacking = next((d for d in copied if not d["complete"]), None)
        if lacking is None:
            apart = {x for d in copied for x in ((mine.get("compared") or {}).get(
                self.t.parse_volume_id(d["volume"]).series_id) or {}).get("folders") or ()}
            return ("Each disk is encrypted, and holds your files and your chain's history as they were at its last copy. Keep it "
                    "somewhere else, and unlock it only to copy." + (
                        f" Not copied, because they belong to no book: {', '.join(sorted(apart)[:5])}"
                        f"{' and more' if len(apart) > 5 else ''}." if apart else ""))
        sid = self.t.parse_volume_id(lacking["volume"]).series_id
        fr = self.tp.series_frontier(sid)
        if not self._has_history(sid, fr, mine):
            why = ((mine.get("history") or {}).get(sid) or {}).get("why")
            return ("Your files are on your disk, but " + (f"your chain's own history is there only up to block {fr.blocks_to:,}"
                                                           if fr.blocks_to else "your chain's own history is not")
                    + (f": {clean(why, 300)}." if why else ". Copy again to save it too.")
                    + ("" if fr.blocks_to else " Do not treat this as your only backup."))
        lacks = self._lacks(sid, fr, mine)
        if lacks:
            return (f"Not everything is on your disk. Missing: {'; '.join(lacks[:4])}{'; and more' if len(lacks) > 4 else ''}. " + (
                        "A copy cannot take these as they are now, so copying again does not add them. Everything else is there."
                        if ((mine.get("compared") or {}).get(sid) or {}).get("stuck") else "Copy again to try once more."))
        if lacks is None and not fr.progress:
            return "The last copy was not compared with your archive. Copy again to make sure that nothing is missing."
        return "The last copy did not finish. What is on the disk is safe; copy again to finish it."

    # -- copy --------------------------------------------------------------------------------------------------------
    def copy(self, vid: str, *, yes: bool = False, checked: bool = False) -> int:
        with cr.one_action(self.rec), contextlib.ExitStack() as held:
            try:
                held.enter_context(up.upgrade_lock(self.a.data))
            except up.Locked:
                raise cr.Busy("an update or a pause of this archive is running; let it finish first") from None
            self.a = cl.Archive.open(self.name, self.a.seams)     # as it is now that nothing else can change it
            self._may_read()
            if self._upgrading():
                raise ChecklistError("your chain is in the middle of an upgrade, and a copy stops the chain for a moment. Finish "
                                     f"the upgrade first; see how with: arann checklist {self.name}")
            mount = self._open_disk(vid)
            first = not any(self.tp.staged_taps(self.t.parse_volume_id(v).series_id) for v, _ in self.volumes(self.row()))
            if not yes or (first and not self.mine().get("seen")):
                try:
                    self._look()                                  # the price is shown before the first copy, always
                except Exception as e:  # noqa: BLE001
                    self._ended(vid, {**self._why(e, vid), "size": True})
                    self.say(self._why(e, vid)["what"])
                    return cr.FAILED
                if yes:                                           # said on the page, which shows nothing of what is printed here
                    self._ended(vid, {**cl.problem(
                        "Nothing was copied yet. How much there is to copy was not known when you said yes, so you had not seen "
                        "what Google charges for it.", "Nothing is lost.", "It is known now, and shown here. Look at it, then "
                        "choose copy once more.", f"arann copies {self.name} copy {vid} --yes", "price"), "size": True})
                self.say(f"{self.status()['note']}\n{PAUSES}\nNothing was copied. Say yes to it with: "
                         f"arann copies {self.name} copy {vid} --yes")
                return 2
            return self._copy(vid, mount, checked)

    def _open_disk(self, vid: str) -> str:
        known = [v for v, _ in self.volumes(self.row())]
        if vid not in known:
            raise ChecklistError(f"there is no disk called {clean(vid, 40)!r} here. " + (
                f"One of: {', '.join(known)}" if known else f"Set one up with: arann copies {self.name} setup"))
        mount = self.mounted().get(vid)
        if mount is None:
            raise ChecklistError(f"{vid} is not open on this computer. Connect it, then see how to unlock it with: arann copies "
                                 f"{self.name} setup")
        if self._full(vid, mount):
            raise ChecklistError(f"{vid} is full. Set up the next disk with: arann copies {self.name} setup")
        return mount

    def _let_go(self, vid: str, mount: str, checked: bool) -> None:
        """The mark a copy leaves on a disk while it runs. One that a dead copy left is taken away: at once on a disk whose
        filesystem keeps a journal, and else only once the person says the disk was checked."""
        lock = Path(mount) / "taps" / self.tp.te.LOCK_NAME
        try:
            who = lock.read_text(errors="replace")
        except FileNotFoundError:
            return
        m = re.search(r" pid (\d+)", who)
        if m and int(m.group(1)) != os.getpid() and cl._alive(int(m.group(1))):
            rc, said = self.run(["ps", "-p", m.group(1), "-o", "command="])
            if rc != 0 or re.search(r"shelf\.py|arann", said):
                raise ChecklistError(f"another copy onto {vid} is running; let it finish first")
        marker = self.sh.read_marker(mount) or {}
        if marker.get("filesystem") != "ext4" and not checked:
            raise _CheckFirst(f"{vid} was left in the middle of a copy")
        lock.unlink()

    def _history(self, vid: str) -> dict:
        """Have the chain node save its history. `{to, why, command}`; `cx.NodeDown` goes on up: nothing is copied then."""
        place = cx.Place.of(self.name, self.a.settings)
        self.say("Saving your chain's history first. Your chain stops for a moment and starts again")
        try:
            to = cx.save(place, look=self.look_at_chain, run=self.gcloud, sleep=self.sleep, clock=self.clock)
            self._chain_row(None)                                 # it was seen working after
            return {"to": to, "why": None, "command": None}
        except cx.ExportError as e:
            self.say(f"The history was not saved: {clean(e, 300)}. Your files are copied all the same")
            return {"to": None, "why": clean(e, 300), "command": e.command or f"arann copies {self.name} copy {vid} --yes"}

    def _chain_row(self, trouble: Optional[dict]) -> None:
        """Say on the chain node's own row that it may be stopped (as a look that finds it silent does), or that it answers."""
        if trouble:
            self.rec.put("problems", "chain-node", {**trouble, "code": "quiet", "verb": "install", "at": cl._iso_now()})
        elif (self.rec.of("problems", "chain-node") or {}).get("code") == "quiet":
            self.rec.put("problems", "chain-node", None)

    def _tap(self, vid: str, mount: str) -> "tuple[Optional[dict], dict]":
        """The tap, between two looks at what the series lacks. (its summary, what to record of the comparison)."""
        sid, here, mine = self.t.parse_volume_id(vid).series_id, self._where_from(), self.mine()
        before = self.tp.series_frontier(sid)
        index = self.tp.open_index(sid)
        try:
            un = self.tp.unheld(here["store_ref"], view=self.tp.rpc_view(here["rpc"]), sizes=self.tool._gcs_sizes(), index=index)
        finally:
            index.close()
        # an object skipped once is on no moved channel later: only a full mirror asks for it again
        lacks = self._lacks(sid, before, mine)
        prior = (mine.get("compared") or {}).get(sid) or {}
        known = lacks and prior.get("stuck")                  # nothing a copy could take was missing
        asked = bool(prior.get("shared")) and self._shared_only(un) == prior["shared"]     # a whole mirror did not bring these
        again = bool(before.last_seq and ((un.objects and not asked) or (lacks != [] and not known)))
        out = self.tool.run_tap(mount, next_volume=lambda _full: None, remirror=again)
        index = self.tp.open_index(sid)
        try:
            un.recheck(index)
        finally:
            index.close()
        warned = out["warnings"] if out else []
        shared = self._shared_only(un) if (again or asked) and not warned else None
        return out, {"tap": self.tp.series_frontier(sid).last_seq, "folders": [clean(x, 80) for x in un.folders[:20]],
                     "stuck": not warned and (not un.objects or bool(shared)), "shared": shared,
                     "lacks": self._in_words(un, warned)}

    def _copy(self, vid: str, mount: str, checked: bool) -> int:
        t0 = time.monotonic()
        now = {"volume": vid, "started_at": cl._iso_now(), "pid": os.getpid()}
        self._note(now={**now, "doing": "Saving your chain's history (the chain stops for a moment)"}, problem=None)
        self.say(f"Copying {self.name} onto {vid}. It can be stopped and carried on. See how far it is with: arann copies {self.name}")
        try:
            with _ends_cleanly(), _as_this_archive(self.a.settings.project), contextlib.redirect_stdout(io.StringIO()):
                self._let_go(vid, mount, checked)
                with autopause.keep_awake(self.a, "a copy onto one of your disks is running", run=self.gcloud, say=self.say,
                                          sleep=self.sleep):
                    history = self._history(vid)
                    self._note(now=now)
                    out, compared = self._tap(vid, mount)
        except KeyboardInterrupt:
            self._ended(vid, self._cut_off(vid))
            self.rec.say(f"The copy onto {vid} was stopped before it finished", ok=False)
            raise
        except (Exception, SystemExit) as e:  # noqa: BLE001 — every failure becomes words on the page
            there = vid in self.mounted()
            if isinstance(e, cx.NodeDown):
                p = cl.problem(f"YOUR CHAIN MAY BE STOPPED. Its history was being saved, and then {clean(e, 200)}.",
                               "Nothing is lost, and nothing was copied. The chain's own disk was only read.",
                               "Start the chain again with this, wait two minutes, then copy again.", e.command, "chain-down")
            else:
                p = explain(e if isinstance(e, ChecklistError) else f"{type(e).__name__}: {e}", dep=self.name, volume=vid,
                            there=there)
            self._ended(vid, p)
            if isinstance(e, cx.NodeDown):                        # without what it said, which could hold anything
                self._chain_row(cl.problem(
                    "YOUR CHAIN MAY BE STOPPED. A copy onto your disk had it save its history, and it was not seen working after "
                    "that.", "Nothing is lost, but nobody can add records until the chain runs again.",
                    "Start the chain again with this, wait two minutes, then choose Try again.", e.command))
            self.rec.say(p["what"], ok=False)
            self.say(f"{p['what']} {p['lost']} {p['next']}" + (f"\n  $ {p['command']}" if p["command"] else ""))
            return cr.FAILED
        return self._copied(vid, mount, out, history, compared, cr.took(time.monotonic() - t0))

    def _copied(self, vid: str, mount: str, out: Optional[dict], history: dict, compared: dict, took: str) -> int:
        mine, sid = self.mine(), self.t.parse_volume_id(vid).series_id
        saved = {"history": {**(mine.get("history") or {}), sid: {k: history[k] for k in ("to", "why")}},
                 "compared": {**(mine.get("compared") or {}), sid: compared}}
        lacks = cl.problem(f"Your files are copied, but not all of your chain's history: {clean(history['why'], 300)}.", SAFE,
                           "Do this, then copy again.", history["command"], "history") if history["why"] else None
        if out is None:
            self._ended(vid, lacks, **saved)
            text = f"{vid} already has everything there is to copy"
        elif out["status"] != "complete":
            self._ended(vid, None)
            self.rec.say(f"{vid} is full. The copy goes on when you set up the next disk")
            self.say(f"{vid} is full, and what it holds is safe. Set up the next disk, and the copy goes on there:\n"
                     f"  $ arann copies {self.name} setup")
            return cr.YOUR_TURN
        else:
            seen = dict(mine.get("seen") or {})
            seen.update(height=max(int(out["finalized"]), int(seen.get("height") or 0)), at=cl._iso_now())
            self._ended(vid, lacks, **saved, seen=seen)
            text = f"Your archive was copied onto {vid}, {out['written_bytes'] / GB:,.1f} GB new, {took}"
        if compared["lacks"]:
            text += f". Not copied: {'; '.join(compared['lacks'][:3])}"
        if lacks:
            text += ", without all of your chain's history"
        self.rec.say(text, ok=not (lacks or compared["lacks"]))
        self.say(f"{text}.\nBefore you unplug it, close it:\n  $ {self._shelf('close', mount)}")
        if lacks:
            self.say(f"{lacks['what']} {lacks['next']}\n  $ {lacks['command']}")
        return cr.YOUR_TURN if lacks else cr.DONE

    def _ended(self, vid: str, trouble: Optional[dict], **more) -> None:
        if trouble and cl.keyscan.scan_value(list(trouble.values())):
            trouble = cl.problem(f"The copy onto {vid} stopped. The reason is not kept here, because it could have held a key.",
                                 SAFE, "Copy again.", code="other")
        self._note(now=None, problem=trouble and {**trouble, "volume": vid, "at": cl._iso_now()}, **more)

    # -- setting up a disk: words and commands, nothing run ------------------------------------------------------------
    def _shelf(self, *words: str) -> str:
        """A command of ops/shelf.py for the person's own terminal, with the folders this archive's keys are kept in: the
        disk's passphrase then lands where `arann backup` copies from."""
        env = []
        vault = bk.key_vault_root(self.a.data)
        if vault != Path("~/mnem").expanduser():
            env.append(f"MNEM_VAULT={shlex.quote(str(vault))}")
        if os.environ.get(self.sh.SHELF_ENV):
            env.append(f"{self.sh.SHELF_ENV}={shlex.quote(self.sh.shelf_dir())}")
        return " ".join([*env, shlex.join([sys.executable, str(REPO_ROOT / "ops" / "shelf.py"), *words])])

    def _next(self, row) -> "tuple[int, str]":
        """(the series a new disk goes to, "new" | "next" | "spare"). A series is one whole copy; its next disk carries on
        when the one before is full. Series 1 can be made on Linux only (LUKS2)."""
        order = (1, 2) if self.platform == "linux" else (2,)
        for n in order:
            ids = self.sh.staged_volume_ids(self.t.series_id(row.code, n))
            if not ids:
                return n, "new"
            if self._full(ids[-1], self.mounted().get(ids[-1])):
                return n, "next"
        return order[-1], "spare"

    def missing(self, series: int, which: Optional[Callable] = None) -> list:
        import shutil
        need = (["wipefs", "cryptsetup", "mkfs.ext4", "lsblk"] if series == 1 else [self.sf.VERACRYPT_BIN[self.platform]]
                + (["wipefs", "lsblk"] if self.platform == "linux" else []))
        return [x for x in need if not (os.path.exists(x) if os.path.isabs(x) else (which or shutil.which)(x))]

    def setup(self) -> int:
        """Print, for each disk found, the commands that set it up. None of them is run from here, least of all --apply."""
        if self.platform not in ("darwin", "linux"):
            raise ChecklistError("a disk can be set up on a Mac or a Linux computer")
        with cr.one_action(self.rec):
            row = self._connect()
        vols, opened = self.volumes(row), self.mounted()
        locked = self.locked(vols, opened)
        for vid, device in locked.items():
            self.say(f"{vid} is one of this archive's disks, and it is locked. This unlocks it and erases nothing:\n"
                     f"  $ {self._shelf('open', vid, '--container' if device.endswith('.hc') else '--device', device)}\n")
        series, why = self._next(row)
        gone = self.missing(series)
        if gone:
            self.say(f"To set up a disk, this computer first needs {LUKS if series == 1 else VERACRYPT[self.platform]}. Missing: "
                     f"{', '.join(gone)}. Install that, then run this again.")
            return cr.YOUR_TURN
        if importlib.util.find_spec("qrcode") is None:
            self.say("To set up a disk, this computer first needs a small package that draws the disk's label. Run this, then run "
                     f"setup again:\n  $ {shlex.join([sys.executable, '-m', 'pip', 'install', 'qrcode[pil]>=7'])}")
            return cr.YOUR_TURN
        # A disk that may be one of ours is left out while another is not needed. Once one is, it is listed with a warning.
        found = [(p, n) for p, n in self.attached() if not self._is_open(n, opened) and (why != "spare" or p not in locked.values())]
        if not found:
            self.say("No other external disk is connected. Connect the one to set up, then run this again.")
            return cr.YOUR_TURN if not locked else cr.DONE
        if why == "spare":
            self.say("You already have a disk with room for this archive. One more would only be used once that one is full.\n")
        self.say(f"Setting up a disk ERASES it. Choose one of the {len(found)} found here.\n" if len(found) > 1 else
                 "Setting up a disk ERASES it.\n")
        for path, size in found:
            self._one_disk(row, series, path, size)
        return cr.DONE

    def _is_open(self, size: int, opened: dict) -> bool:
        """Is every attached disk of this size one of ours that is open now? Then it is never offered for erasing."""
        recs = dict(self.sh.staged_volumes())
        ours = sum(int((recs.get(v) or {}).get("capacity_bytes") or -1) == size for v in opened)
        return 0 < sum(n == size for _, n in self.attached()) <= ours

    def _one_disk(self, row, series: int, path: str, size: int) -> None:
        try:
            d = self.sf.probe_device(path, run=self.run, platform=self.platform)
        except ValueError as e:
            self.say(f"{path} ({size / 1e12:.2f} TB): {clean(e)}\n")
            return
        sid = self.t.series_id(row.code, series)
        vid = self.t.volume_id(row.code, series, self.sh.next_volume_seq(sid))
        on_it = "; ".join(clean(x, 80) for x in d.contents) or "nothing this computer recognises"
        head = f"{clean(d.model) or 'A disk'}, {d.size_bytes / 1e12:.2f} TB, {d.path}. On it now: {on_it}."
        why = ("it is in use: " + "; ".join(d.in_use)) if d.in_use else "it is inside this computer" if d.internal or d.system else None
        twins = []                                           # of any archive on this computer: an encrypted disk looks empty
        for v, r in self.sh.staged_volumes():
            serial = str(r.get("serial_number") or "").split(":")[0]
            if d.serial and serial == d.serial:
                why = f"it is already {v}"
            elif int(r.get("capacity_bytes") or -1) == d.size_bytes and not (d.serial and serial):
                twins.append(f"{v} (serial number {clean(serial, 60) or 'not known'})")
        if why:
            self.say(f"{head}\n  This one cannot be used: {clean(why)}.\n")
            return
        words = ["register", row.code, "--series", str(series), "--device", d.path, "--mount",
                 os.path.join(self.sh.shelf_dir(), "mnt", vid)]
        if self.sh.read_staged(self.t.series_path(sid)) is None:
            words += ["--site", "home"]
        if not d.serial:
            words += ["--serial", "SERIAL-ON-THE-DISK"]
        spec = self.a.data / "chain" / "spec.raw.json"
        if spec.exists():                                    # public: with it, the chain can be started again from the disk
            words += ["--chainspec", str(spec)]
        steps = []
        if d.mountpoints:
            free = ["diskutil", "unmountDisk", d.path] if self.platform == "darwin" else ["sudo", "umount", *d.mountpoints]
            steps.append(("It is open on this computer. When you need nothing on it, let go of it:", shlex.join(free)))
        steps += [("See what would happen. This changes nothing:", self._shelf(*words)),
                  (f"ERASE it and make it {vid}. It asks you to type both names first:", self._shelf(*words, "--apply")),
                  ("Copy its passphrase onto paper. Without it nobody can open the disk:", self._shelf("passphrase-show", sid)),
                  ("Back up your keys again, so that the backup holds the passphrase too:", f"arann backup {self.name} now")]
        note = ("  This computer cannot read its serial number: put the one printed on the disk in place of SERIAL-ON-THE-DISK.\n"
                if not d.serial else "")
        if twins:
            note += (f"  STOP AND LOOK: it is exactly as big as a disk that already holds a copy: {', '.join(twins)}. An encrypted "
                     "disk looks empty. Read the serial number on the case, and do not erase it if it is that one.\n")
        self.say(f"{head}\n{note}" + "\n".join(f"  {i}. {w}\n     $ {c}" for i, (w, c) in enumerate(steps, 1)) + "\n")


# ---- the terminal's view ------------------------------------------------------------------------------------------------

def render(s: dict) -> str:
    out = [f"{s['deployment']}: copies on your own disks", ""]
    for d in s["disks"]:
        when = f"last copy {d['last_copy']}" if d["last_copy"] else "nothing copied yet"
        out.append(f"  {d['label']}: {d['state']}, {when}" + ("" if d["complete"] or not d["last_copy"] else ", not complete")
                   + (f", {d['behind_blocks']:,} blocks behind" if d["behind_blocks"] else "")
                   + (f", {d['free_gb']:,.0f} GB free" if d["free_gb"] is not None else ""))
    if s["now"]:
        n = s["now"]
        out.append(f"  Now: {n['doing']}, onto {n['volume']}"
                   + (f" ({n['done'] / GB:,.1f} of {n['of'] / GB:,.1f} GB)" if n["of"] else ""))
    for p in (s["problem"], s["your_turn"]):
        if p:
            out += [f"  {p.get('why') or ' '.join((p['what'], p['lost'], p['next']))}"] + (
                [f"  $ {p['command']}"] if p["command"] else [])
    return "\n".join([*out, "", s["note"]])
