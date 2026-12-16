"""Chain tapping, T2 — encrypting and formatting a disk for a series (D5, D12). THE DESTRUCTIVE PART.

Everything here erases a whole device, so every path is guarded, in this order:

1. **probe** the device with the OS's own tool (`lsblk` on Linux, `diskutil` on macOS) and read its
   serial, model, size, transport and mount points;
2. **refuse** a system disk, an internal disk, a disk with anything mounted, or a device the probe
   cannot describe (`check_device`);
3. **plan** the exact commands (`format_plan`) — printed in full before anything runs. The series
   passphrase is never an argument: it goes on stdin only (argv is visible to every process);
4. **confirm** at an interactive terminal by typing the volume ID AND the device path (`confirm`). A
   pipe is refused. (`isatty` can be faked by a determined script; the typed ID + device are what stop
   an accidental or unattended erase);
5. **probe again** after the confirmation: the disk at that path must still be the one confirmed;
6. **run** the plan step by step, stopping at the first failure and unmounting/locking (`run_plan`).

A volume can also be a VeraCrypt **container file** on an external disk that holds other things (macOS,
S2 only): `register … --container <file.hc> --size 20G`. Nothing on that disk is erased; the guards are
the same, applied to the disk that holds the file, and the record's serial is `<disk serial>:<file name>`.

Schemes (D12): S1 = LUKS2 around ext4 (Linux only — macOS and Windows have no native LUKS, so S1 disks
are registered on a Linux machine), S2 = a VeraCrypt volume holding exFAT (Linux and macOS).
The commands follow the cryptsetup / mkfs.ext4 / VeraCrypt CLIs; the first real registration is a
supervised run (plan §12, T2).
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import sys
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

from content import tapping as t

from .shelf import ShelfError

#: Mount points that mean "this is the machine's own disk".
SYSTEM_MOUNTS = frozenset({"/", "/boot", "/boot/efi", "/usr", "/var", "/home", "[SWAP]", "/System/Volumes/Data"})
EXTERNAL_TRANSPORTS = frozenset({"usb", "thunderbolt"})
VERACRYPT_BIN = {"linux": "veracrypt", "darwin": "/Applications/VeraCrypt.app/Contents/MacOS/VeraCrypt"}

#: run(argv, stdin_bytes_or_None) -> (returncode, stdout_text). Injected so tests never touch a disk.
Runner = Callable[[Sequence[str], Optional[bytes]], tuple]


@dataclass(frozen=True)
class DeviceInfo:
    path: str
    serial: str
    model: str
    size_bytes: int
    transport: str
    removable: bool
    internal: bool
    mountpoints: tuple = ()
    #: Reasons the disk is in use that a mount point does not show: a RAID/LVM/ZFS/btrfs/LUKS member,
    #: a kernel holder, an APFS container store, a virtual disk. Any entry refuses the disk.
    in_use: tuple = ()
    #: What is on it now (partition: fstype label), shown in the plan before anything is erased.
    contents: tuple = ()
    #: For a container volume: the container file (then `path` is that file, and serial / model /
    #: transport / internal describe the disk that holds it). Empty for a whole-disk volume.
    container: str = ""

    @property
    def system(self) -> bool:
        return any(m in SYSTEM_MOUNTS for m in self.mountpoints)

    def same_disk(self, other: "DeviceInfo") -> bool:
        return (self.path, self.serial, self.size_bytes, self.model) == \
            (other.path, other.serial, other.size_bytes, other.model)


@dataclass(frozen=True)
class Step:
    says: str                       # one line for the person: what this step does
    argv: tuple                     # the exact command; NEVER contains the passphrase
    secret_stdin: bool = False      # pipe the series passphrase on stdin
    #: whether that stdin ends in a newline. cryptsetup `--key-file=-` reads EVERY byte (a newline would
    #: become part of the key, and the passphrase typed from paper would never open the disk);
    #: VeraCrypt `--stdin` reads one line.
    stdin_newline: bool = False
    destructive: bool = False       # erases data
    privileged: bool = False        # needs root (the CLI prefixes sudo when not root)


@dataclass
class FormatPlan:
    device: DeviceInfo
    volume_id: str
    encryption: str
    filesystem: str
    mountpoint: str
    steps: list = field(default_factory=list)
    close_steps: list = field(default_factory=list)

    def describe(self) -> str:
        d = self.device
        if d.container:
            lines = [f"CREATE the container file {d.container} ({d.size_bytes / 1e9:.1f} GB) on the disk "
                     f"{d.model or 'unknown model'} (serial {d.serial or '?'}, {d.transport}) and make it "
                     f"{self.volume_id}:",
                     f"  {self.encryption} + {self.filesystem}, mounted at {self.mountpoint}",
                     "  Nothing else on that disk is touched."]
            for i, s in enumerate(self.steps, 1):
                flags = " ".join(f for f, on in (("[passphrase on stdin]", s.secret_stdin), ("[root]", s.privileged)) if on)
                lines.append(f"  {i}. {s.says} {flags}".rstrip())
                lines.append(f"     $ {' '.join(s.argv)}")
            return "\n".join(lines)
        lines = [f"ERASE {d.path} ({d.model or 'unknown model'}, serial {d.serial or '?'}, "
                 f"{d.size_bytes / 1e12:.2f} TB, {d.transport}) and make it {self.volume_id}:",
                 f"  {self.encryption} + {self.filesystem}, mounted at {self.mountpoint}",
                 "  On it now (ALL of this will be gone): "
                 + ("; ".join(d.contents) if d.contents else "nothing the OS recognises")]
        for i, s in enumerate(self.steps, 1):
            flags = " ".join(f for f, on in (("[ERASES]", s.destructive), ("[passphrase on stdin]", s.secret_stdin),
                                             ("[root]", s.privileged)) if on)
            lines.append(f"  {i}. {s.says} {flags}".rstrip())
            lines.append(f"     $ {' '.join(s.argv)}")
        return "\n".join(lines)


# ── probe ────────────────────────────────────────────────────────────────────────────────────────────

def _platform(platform: Optional[str]) -> str:
    p = platform or sys.platform
    return "linux" if p.startswith("linux") else p


def probe_device(device: str, *, run: Runner, platform: Optional[str] = None) -> DeviceInfo:
    plat = _platform(platform)
    if plat == "linux":
        return _probe_linux(device, run)
    if plat == "darwin":
        return _probe_darwin(device, run)
    raise ShelfError(f"registering a disk is not supported on {plat} yet (use Linux, or macOS for S2)")


def _ok(run: Runner, argv: Sequence[str]) -> str:
    rc, out = run(list(argv), None)
    if rc != 0:
        raise ShelfError(f"`{' '.join(argv)}` failed (exit {rc}); cannot describe the device, refusing")
    return out


#: Filesystem signatures that mean the disk (or a partition) is a member of something bigger. lsblk shows
#: no mount point for these, so they must be refused on their own.
MEMBER_FSTYPES = frozenset({"zfs_member", "linux_raid_member", "lvm2_member", "crypto_luks", "btrfs",
                            "veracrypt", "bcache", "ceph", "ddf_raid_member", "isw_raid_member"})


def _probe_linux(device: str, run: Runner) -> DeviceInfo:
    out = _ok(run, ["lsblk", "-J", "-b", "-o",
                    "NAME,PATH,TYPE,RM,TRAN,SIZE,SERIAL,MODEL,FSTYPE,LABEL,MOUNTPOINTS", device])
    devs = json.loads(out).get("blockdevices") or []
    if len(devs) != 1 or devs[0].get("type") != "disk":
        raise ShelfError(f"{device} is not a whole disk (give /dev/sdX, not a partition)")
    d = devs[0]
    mounts: list = []
    in_use: list = []
    contents: list = []

    def walk(node):
        if "mountpoints" not in node:          # an lsblk that cannot report mounts can't clear the disk
            raise ShelfError("lsblk did not report mount points (util-linux >= 2.37 needed); refusing")
        mounts.extend(m for m in (node.get("mountpoints") or []) if m)
        fstype = str(node.get("fstype") or "").lower()
        if fstype in MEMBER_FSTYPES:
            in_use.append(f"{node.get('path') or node.get('name')} is a {fstype}")
        if node is not d or fstype:
            contents.append(f"{node.get('path') or node.get('name')}: {fstype or 'no filesystem'}"
                            + (f" '{node['label']}'" if node.get("label") else ""))
        holders = f"/sys/block/{node.get('name')}/holders"
        if node.get("name") and os.path.isdir(holders) and os.listdir(holders):
            in_use.append(f"{node.get('path')} is held by {', '.join(sorted(os.listdir(holders)))}")
        for c in node.get("children") or []:
            walk(c)
    walk(d)
    tran = str(d.get("tran") or "").lower()
    return DeviceInfo(path=d.get("path") or device, serial=str(d.get("serial") or "").strip(),
                      model=str(d.get("model") or "").strip(), size_bytes=int(d.get("size") or 0),
                      transport=tran, removable=bool(d.get("rm")),
                      internal=tran not in EXTERNAL_TRANSPORTS, mountpoints=tuple(mounts),
                      in_use=tuple(in_use), contents=tuple(contents))


def _plist(run: Runner, argv: Sequence[str]) -> dict:
    return plistlib.loads(_ok(run, argv).encode("utf-8"))


def _probe_darwin(device: str, run: Runner) -> DeviceInfo:
    info = _plist(run, ["diskutil", "info", "-plist", device])
    ident = str(info.get("DeviceIdentifier") or "")
    if not info.get("WholeDisk") or not ident:
        raise ShelfError(f"{device} is not a whole disk (give /dev/diskN, not a partition)")
    in_use: list = []
    if str(info.get("VirtualOrPhysical") or "").lower() != "physical":
        in_use.append(f"{ident} is not a physical disk ({info.get('VirtualOrPhysical') or 'unknown'})")
    # APFS: a physical disk's volumes live on a SYNTHESIZED disk, so neither `diskutil list diskN` nor the
    # boot volume's ParentWholeDisk names this disk. Any APFS container stored on it refuses it outright
    # (erase it in Disk Utility first if it really is free) — that also catches booting from it.
    for c in _plist(run, ["diskutil", "apfs", "list", "-plist"]).get("Containers", []):
        stores = [str(ps.get("DeviceIdentifier") or "") for ps in c.get("PhysicalStores", [])]
        if any(st == ident or st.startswith(ident + "s") for st in stores):
            in_use.append(f"{ident} stores APFS container {c.get('ContainerReference')}")
    lst = _plist(run, ["diskutil", "list", "-plist", device])
    mounts, contents = [], []
    for dk in lst.get("AllDisksAndPartitions", []):
        for part in [dk, *dk.get("Partitions", []), *dk.get("APFSVolumes", [])]:
            if part.get("MountPoint"):
                mounts.append(part["MountPoint"])
            if part is not dk:
                contents.append(f"{part.get('DeviceIdentifier')}: {part.get('Content') or '?'}"
                                + (f" '{part['VolumeName']}'" if part.get("VolumeName") else ""))
    proto = str(info.get("BusProtocol") or "").lower()
    internal = info.get("Internal")
    return DeviceInfo(path=f"/dev/{ident}", serial=str(info.get("MediaSerialNumber") or "").strip(),
                      model=str(info.get("MediaName") or "").strip(),
                      size_bytes=int(info.get("TotalSize") or info.get("Size") or 0),
                      transport=proto, removable=bool(info.get("RemovableMedia") or info.get("Removable")
                                                      or info.get("Ejectable")),
                      # fail closed: unknown internality or a non-external bus counts as internal
                      internal=(internal is not False) or proto not in EXTERNAL_TRANSPORTS,
                      mountpoints=tuple(mounts), in_use=tuple(in_use), contents=tuple(contents))


#: The smallest container worth making (VeraCrypt + exFAT overhead, and a tap's tiny-object clusters).
MIN_CONTAINER_BYTES = 1 << 30


def parse_size(text: str) -> int:
    """`20G`, `500M`, `2T` or a plain byte count → bytes (powers of 1024), rounded UP to whole 512-byte
    sectors — VeraCrypt rounds a container up the same way, and the record must hold the file's real size."""
    m = re.fullmatch(r"\s*(\d+)\s*([KMGT]?)i?B?\s*", str(text or ""), re.I)
    if not m:
        raise ShelfError(f"size {text!r} is not like 20G, 500M or a byte count")
    n = int(m.group(1)) * (1024 ** "BKMGT".index((m.group(2) or "B").upper()))
    return -(-n // 512) * 512


def _mount_of(path: str) -> str:
    p = os.path.realpath(path)          # a symlink must not put the file on another disk than the probe saw
    while not os.path.ismount(p):
        p = os.path.dirname(p)
    return p


def probe_container(path: str, *, run: Runner, size_bytes: Optional[int] = None, must_exist: bool = False,
                    platform: Optional[str] = None, mount_of: Callable[[str], str] = _mount_of,
                    exists: Callable[[str], bool] = os.path.exists,
                    getsize: Callable[[str], int] = os.path.getsize) -> DeviceInfo:
    """Describe a container volume's file and the disk that holds it. To register one the file must NOT
    exist yet (`size_bytes` says how big to make it); to open one it must, and its size is read."""
    plat = _platform(platform)
    if plat != "darwin":
        raise ShelfError(f"container volumes are made and opened on macOS for now, not {plat}")
    if not os.path.isabs(path) or not path.endswith(".hc"):
        raise ShelfError(f"{path}: give the container's absolute path, ending in .hc")
    if must_exist:
        if not exists(path):
            raise ShelfError(f"{path} does not exist (is the disk that holds it plugged in?)")
        size = int(getsize(path))
    else:
        if exists(path):
            raise ShelfError(f"{path} already exists; a container is never written over")
        if not exists(os.path.dirname(path)):
            raise ShelfError(f"{os.path.dirname(path)} does not exist; make the folder first")
        size = int(size_bytes or 0)
        if size % 512:
            raise ShelfError(f"a container's size must be whole 512-byte sectors (got {size})")
        if size < MIN_CONTAINER_BYTES:
            raise ShelfError(f"a container needs --size of at least 1G (got {size} bytes)")
    mount = mount_of(os.path.dirname(path))
    if mount in SYSTEM_MOUNTS or not mount.startswith("/Volumes/"):
        raise ShelfError(f"{path} is on {mount}, not on an external disk under /Volumes; refusing")
    in_use: list = []
    vol = _plist(run, ["diskutil", "info", "-plist", mount])
    whole = str(vol.get("ParentWholeDisk") or "")
    if not whole:
        raise ShelfError(f"cannot tell which disk holds {mount}; refusing")
    host = _plist(run, ["diskutil", "info", "-plist", f"/dev/{whole}"])
    if str(host.get("VirtualOrPhysical") or "").lower() != "physical":
        in_use.append(f"{whole} is not a physical disk ({host.get('VirtualOrPhysical') or 'unknown'})")
    proto = str(host.get("BusProtocol") or "").lower()
    internal = host.get("Internal")
    return DeviceInfo(path=path, serial=str(host.get("MediaSerialNumber") or "").strip(),
                      model=str(host.get("MediaName") or "").strip(), size_bytes=size, transport=proto,
                      removable=bool(host.get("RemovableMedia") or host.get("Removable") or host.get("Ejectable")),
                      internal=(internal is not False) or proto not in EXTERNAL_TRANSPORTS,
                      in_use=tuple(in_use), container=path,
                      contents=(f"{os.path.basename(path)}: a new file on {mount} (/dev/{whole})",))


def container_serial(disk_serial: str, container: str) -> str:
    """The serial a container volume records: the holding disk's serial and the file's name."""
    return f"{disk_serial}:{os.path.basename(container)}"


def check_device(dev: DeviceInfo, *, serial_override: Optional[str] = None) -> str:
    """Refuse anything but an external, unmounted, unclaimed whole disk. Returns the serial to record (the
    probe's, or `serial_override` when the OS does not report one — macOS often doesn't for USB bridges)."""
    if dev.system:
        raise ShelfError(f"{dev.path} holds this machine's system ({', '.join(dev.mountpoints)}); refusing")
    if dev.internal:
        raise ShelfError(f"{dev.path} is an internal disk ({dev.transport or 'unknown bus'}); "
                         "tap volumes are external USB/Thunderbolt disks only")
    if dev.mountpoints:
        raise ShelfError(f"{dev.path} has mounted filesystems ({', '.join(dev.mountpoints)}); "
                         "unmount them first, after checking nothing on it is needed")
    if dev.in_use:
        raise ShelfError(f"{dev.path} is in use: {'; '.join(dev.in_use)}; refusing")
    if dev.size_bytes <= 0:
        raise ShelfError(f"{dev.path} reports no size; refusing")
    serial = (dev.serial or serial_override or "").strip()
    if not serial:
        raise ShelfError(f"{dev.path} reports no serial number; read it off the disk's case and pass --serial")
    if dev.serial and serial_override and dev.serial != serial_override.strip():
        raise ShelfError(f"--serial {serial_override} does not match the disk's own serial {dev.serial}")
    return serial


# ── plan ─────────────────────────────────────────────────────────────────────────────────────────────

def format_plan(dev: DeviceInfo, *, volume_id: str, encryption: str, filesystem: str, mountpoint: str,
                platform: Optional[str] = None) -> FormatPlan:
    """The exact commands, in order. The mount point is made BEFORE anything is erased, so the only
    steps after the erase are the scheme's own; every root step is marked so the runner can sudo it."""
    ref = t.parse_volume_id(volume_id)
    pair = (encryption, filesystem)
    if pair not in (("luks2", "ext4"), ("veracrypt", "exfat")):
        raise ShelfError(f"{encryption} + {filesystem} is not a tap volume scheme (D12: luks2+ext4, veracrypt+exfat)")
    plat = _platform(platform)
    plan = FormatPlan(device=dev, volume_id=volume_id, encryption=encryption, filesystem=filesystem,
                      mountpoint=mountpoint)
    if dev.container:
        if encryption != "veracrypt" or plat != "darwin":
            raise ShelfError("a container volume is VeraCrypt + exFAT (S2), made on macOS")
        vc = VERACRYPT_BIN[plat]
        common = ("--text", "--non-interactive", "--pim=0", "--keyfiles=", "--stdin")
        plan.steps = [
            Step("create the mount point (a folder you own)", ("mkdir", "-p", mountpoint)),
            Step("create the VeraCrypt container file, exFAT inside (series passphrase)",
                 (vc, *common, "--create", dev.container, f"--size={dev.size_bytes}", "--volume-type=normal",
                  "--encryption=AES", "--hash=SHA-512", "--filesystem=exFAT", "--random-source=/dev/urandom"),
                 secret_stdin=True, stdin_newline=True),
            Step("mount it", (vc, *common, "--protect-hidden=no", "--mount", dev.container, mountpoint),
                 secret_stdin=True, stdin_newline=True),
        ]
        plan.close_steps = [Step("unmount and lock", (vc, "--text", "--dismount", mountpoint))]
        return plan
    mkdir = Step("create the mount point", ("mkdir", "-p", mountpoint), privileged=True)
    # every old signature, including the backup GPT at the END of the disk: a tool that later "repairs"
    # a stale GPT would write over the start of the disk, where the LUKS2 headers live
    wipe = Step("wipe every old partition table and filesystem signature", ("wipefs", "-a", dev.path),
                destructive=True, privileged=True)
    if encryption == "luks2":
        if plat != "linux":
            raise ShelfError(f"S{ref.series_seq} volumes (LUKS2 + ext4) are registered on a Linux machine; "
                             f"{plat} has no native LUKS")
        mapper = f"mnem-{volume_id.lower()}"
        plan.steps = [
            mkdir, wipe,
            Step("encrypt the whole disk with LUKS2 (series passphrase)",
                 ("cryptsetup", "luksFormat", "--type", "luks2", "--batch-mode", "--key-file=-", dev.path),
                 secret_stdin=True, destructive=True, privileged=True),
            Step("unlock it", ("cryptsetup", "open", "--key-file=-", dev.path, mapper),
                 secret_stdin=True, privileged=True),
            Step("make an ext4 filesystem inside (no reserved blocks)",
                 ("mkfs.ext4", "-m", "0", "-L", volume_id[:16], f"/dev/mapper/{mapper}"),
                 destructive=True, privileged=True),
            Step("mount it", ("mount", f"/dev/mapper/{mapper}", mountpoint), privileged=True),
            Step("let you write to it", ("chown", f"{_uid()}:{_gid()}", mountpoint), privileged=True),
        ]
        plan.close_steps = [Step("unmount", ("umount", mountpoint), privileged=True),
                            Step("lock", ("cryptsetup", "close", mapper), privileged=True)]
        return plan
    vc = VERACRYPT_BIN.get(plat)
    if not vc:
        raise ShelfError(f"VeraCrypt volumes are registered on Linux or macOS, not {plat}")
    common = ("--text", "--non-interactive", "--pim=0", "--keyfiles=", "--stdin")
    create_args = ("--create", dev.path, "--volume-type=normal", "--encryption=AES", "--hash=SHA-512",
                   "--filesystem=exFAT", "--quick", "--random-source=/dev/urandom")
    if plat == "darwin":
        # macOS: VeraCrypt (FUSE-T build) runs AS THE PERSON — a root mount would leave the volume
        # unwritable for them. The one root step lends them this disk's device nodes (macOS resets
        # the ownership when the disk is reconnected); the mount point must be a folder they own,
        # because /Volumes is root's.
        raw = dev.path.replace("/dev/disk", "/dev/rdisk", 1)
        lend = Step("let you open this disk's device (until it is reconnected)",
                    ("chown", str(_uid()), dev.path, raw), privileged=True)
        plan.steps = [
            lend,
            # VeraCrypt refuses a device that still has partitions (seen on the first real run); clear
            # both partition tables the way wipefs does — `short` zeroes only the start and the end
            Step("wipe the old partition tables (start and end of the disk)",
                 ("diskutil", "zeroDisk", "short", dev.path), destructive=True),
            lend,                                      # macOS may re-create the device nodes as root
            Step("create the mount point (a folder you own)", ("mkdir", "-p", mountpoint)),
            Step("create a VeraCrypt volume over the whole disk, exFAT inside (series passphrase)",
                 (vc, *common, *create_args), secret_stdin=True, stdin_newline=True, destructive=True),
            Step("mount it", (vc, *common, "--protect-hidden=no", "--mount", dev.path, mountpoint),
                 secret_stdin=True, stdin_newline=True),
        ]
        plan.close_steps = [Step("unmount and lock", (vc, "--text", "--dismount", mountpoint))]
        return plan
    # Linux: exFAT has no owners — mounted by root it is root's unless the mount says otherwise
    owner = (f"--fs-options=uid={_uid()},gid={_gid()}",)
    plan.steps = [
        mkdir, wipe,
        Step("create a VeraCrypt volume over the whole disk, exFAT inside (series passphrase)",
             (vc, *common, *create_args), secret_stdin=True, stdin_newline=True, destructive=True, privileged=True),
        Step("mount it", (vc, *common, "--protect-hidden=no", *owner, "--mount", dev.path, mountpoint),
             secret_stdin=True, stdin_newline=True, privileged=True),
    ]
    plan.close_steps = [Step("unmount and lock", (vc, "--text", "--dismount", mountpoint), privileged=True)]
    return plan


def open_steps(dev: DeviceInfo, *, encryption: str, mountpoint: str,
               platform: Optional[str] = None) -> tuple[list, list]:
    """(open steps, close steps) to unlock and mount an ALREADY registered volume — the mount half of
    `format_plan`, with nothing destructive in it. The passphrase goes on stdin, as at registration."""
    plat = _platform(platform)
    if encryption == "luks2":
        if plat != "linux":
            raise ShelfError(f"a LUKS2 volume is opened on Linux, not {plat}")
        mapper = f"mnem-{os.path.basename(mountpoint).lower()}"
        return ([Step("create the mount point", ("mkdir", "-p", mountpoint), privileged=True),
                 Step("unlock it (series passphrase)", ("cryptsetup", "open", "--key-file=-", dev.path, mapper),
                      secret_stdin=True, privileged=True),
                 Step("mount it", ("mount", f"/dev/mapper/{mapper}", mountpoint), privileged=True)],
                [Step("unmount", ("umount", mountpoint), privileged=True),
                 Step("lock", ("cryptsetup", "close", mapper), privileged=True)])
    if encryption != "veracrypt":
        raise ShelfError(f"{encryption} is not a tap volume encryption")
    vc = VERACRYPT_BIN.get(plat)
    if not vc:
        raise ShelfError(f"VeraCrypt volumes are opened on Linux or macOS, not {plat}")
    common = ("--text", "--non-interactive", "--pim=0", "--keyfiles=", "--stdin", "--protect-hidden=no")
    if dev.container:
        if plat != "darwin":
            raise ShelfError(f"a container volume is opened on macOS, not {plat}")
        return ([Step("create the mount point (a folder you own)", ("mkdir", "-p", mountpoint)),
                 Step("unlock and mount it (series passphrase)", (vc, *common, "--mount", dev.container, mountpoint),
                      secret_stdin=True, stdin_newline=True)],
                [Step("unmount and lock", (vc, "--text", "--dismount", mountpoint))])
    if plat == "darwin":
        raw = dev.path.replace("/dev/disk", "/dev/rdisk", 1)
        return ([Step("let you open this disk's device (until it is reconnected)",
                      ("chown", str(_uid()), dev.path, raw), privileged=True),
                 Step("create the mount point (a folder you own)", ("mkdir", "-p", mountpoint)),
                 Step("unlock and mount it (series passphrase)", (vc, *common, "--mount", dev.path, mountpoint),
                      secret_stdin=True, stdin_newline=True)],
                [Step("unmount and lock", (vc, "--text", "--dismount", mountpoint))])
    owner = (f"--fs-options=uid={_uid()},gid={_gid()}",)
    return ([Step("create the mount point", ("mkdir", "-p", mountpoint), privileged=True),
             Step("unlock and mount it (series passphrase)", (vc, *common, *owner, "--mount", dev.path, mountpoint),
                  secret_stdin=True, stdin_newline=True, privileged=True)],
            [Step("unmount and lock", (vc, "--text", "--dismount", mountpoint), privileged=True)])


def close_steps(encryption: str, mountpoint: str, platform: Optional[str] = None) -> list:
    """Unmount and lock an open volume (no device needed)."""
    dummy = DeviceInfo(path="/dev/disk0", serial="", model="", size_bytes=1, transport="", removable=True,
                       internal=False)
    return open_steps(dummy, encryption=encryption, mountpoint=mountpoint, platform=platform)[1]


def check_registered_disk(dev: DeviceInfo, volume: dict) -> None:
    """The disk at this path must be the staged volume: external, nothing mounted from it, the same size,
    and the same serial when the OS reports one (macOS often does not for USB bridges). Refuses otherwise,
    so the passphrase is never offered to some other disk."""
    vid = volume.get("name") or volume.get("label") or "the volume"
    if dev.system or dev.internal:
        raise ShelfError(f"{dev.path} is a system or internal disk; {vid} is an external disk")
    if dev.mountpoints:
        raise ShelfError(f"{dev.path} already has mounted filesystems ({', '.join(dev.mountpoints)})")
    if dev.in_use:
        raise ShelfError(f"{dev.path} is in use: {'; '.join(dev.in_use)}")
    if int(volume.get("capacity_bytes") or -1) != dev.size_bytes:
        raise ShelfError(f"{dev.path} is {dev.size_bytes} bytes; {vid} is {volume.get('capacity_bytes')}: "
                         "not this disk")
    want = str(volume.get("serial_number") or "").strip()
    if dev.container:
        if not want.endswith(":" + os.path.basename(dev.container)):
            raise ShelfError(f"{dev.container} is not the file {vid} was made as ({want}): not this disk")
        want = want[: -len(os.path.basename(dev.container)) - 1]
    if dev.serial and want and dev.serial != want:
        raise ShelfError(f"{dev.path} has serial {dev.serial}; {vid} has {want}: not this disk")


def open_volume(volume_id: str, *, device: Optional[str] = None, mountpoint: str, run: Runner,
                sudo: bool = False, platform: Optional[str] = None, shelf_root: Optional[str] = None,
                is_mounted: Callable[[str], bool] = os.path.ismount, container: Optional[str] = None,
                probe_kw: Optional[dict] = None) -> dict:
    """Unlock and mount a registered volume with its series passphrase from the vault (never printed),
    then check the marker on it names `volume_id` — a mismatch locks it again. Secret-free summary."""
    from . import shelf as sh  # noqa: PLC0415
    ref = t.parse_volume_id(volume_id)
    volume = sh.read_staged(t.volume_path(volume_id), shelf_root)
    if not volume:
        raise ShelfError(f"{volume_id} is not staged on this machine")
    chains = sh.load_chains(shelf_root)
    if ref.chain_code not in chains:
        raise ShelfError(f"chain {ref.chain_code} is not configured")
    if is_mounted(mountpoint):
        raise ShelfError(f"{mountpoint} is already a mount point")
    if bool(device) == bool(container):
        raise ShelfError("give the disk (--device) or the container file (--container), one of them")
    dev = (probe_container(container, run=run, must_exist=True, platform=platform, **(probe_kw or {}))
           if container else probe_device(device, run=run, platform=platform))
    check_registered_disk(dev, volume)
    steps, close = open_steps(dev, encryption=volume.get("encryption", ""), mountpoint=mountpoint,
                              platform=platform)
    run_plan(steps, passphrase=sh.load_series_passphrase(chains[ref.chain_code], ref.series_id), run=run,
             sudo=sudo, cleanup=close)
    close_cmds = [" ".join((["sudo"] if sudo and s.privileged else []) + list(s.argv)) for s in close]
    try:
        marker, _ = sh.recognise(mountpoint, shelf_root)
        if marker["volume_id"] != volume_id:
            raise ShelfError(f"the disk opened, but its marker says {marker['volume_id']}, not {volume_id}")
    except Exception:
        for s in close:
            run(["sudo", *s.argv] if (sudo and s.privileged) else list(s.argv), None)
        raise
    return {"volume_id": volume_id, "device": dev.path, "mountpoint": mountpoint, "close": close_cmds}


def missing_tools(plan: FormatPlan, *, which: Callable[[str], Optional[str]] = shutil.which) -> list:
    """The commands a plan needs that this machine does not have — checked BEFORE anything is erased."""
    out = []
    for s in [*plan.steps, *plan.close_steps]:
        tool = s.argv[0]
        found = os.path.exists(tool) if os.path.isabs(tool) else which(tool)
        if not found and tool not in out:
            out.append(tool)
    return out


def _uid() -> int:
    import os  # noqa: PLC0415
    return os.getuid() if hasattr(os, "getuid") else 0


def _gid() -> int:
    import os  # noqa: PLC0415
    return os.getgid() if hasattr(os, "getgid") else 0


# ── confirm + run ────────────────────────────────────────────────────────────────────────────────────

def confirm(plan: FormatPlan, *, ask: Callable[[str], str] = input, tty: Optional[bool] = None) -> None:
    """The person types the volume ID and the device path. Refused when stdin/stdout are not a terminal
    (a pipe, a log, an agent's shell)."""
    is_tty = (sys.stdin.isatty() and sys.stdout.isatty()) if tty is None else tty
    if not is_tty:
        raise ShelfError("erasing a disk needs a person at an interactive terminal; refusing")
    if ask(f"Type the volume ID ({plan.volume_id}) to confirm: ").strip() != plan.volume_id:
        raise ShelfError("volume ID not confirmed; nothing was done")
    if plan.device.container:
        if ask(f"Type the container file ({plan.device.container}) to CREATE it: ").strip() != plan.device.container:
            raise ShelfError("container file not confirmed; nothing was done")
        return
    if ask(f"Type the device ({plan.device.path}) to ERASE it: ").strip() != plan.device.path:
        raise ShelfError("device not confirmed; nothing was done")


def run_plan(steps: Sequence[Step], *, passphrase: bytes, run: Runner, sudo: bool = False,
             cleanup: Sequence[Step] = ()) -> list:
    """Run each step, piping the passphrase on stdin where marked; stop at the first failure, then run
    `cleanup` (unmount / lock) best-effort so a re-run doesn't meet an open mapper or a busy mount. The
    error names the step, never the stdin. Returns the commands run (secret-free by construction)."""
    if not passphrase:
        raise ShelfError("empty passphrase; refusing")
    done = []
    for s in steps:
        if any(passphrase.decode("utf-8", "replace") in a for a in s.argv):
            raise ShelfError("a command line would carry the passphrase; refusing")
        argv = ["sudo", *s.argv] if (sudo and s.privileged) else list(s.argv)
        rc, _ = run(argv, (passphrase + (b"\n" if s.stdin_newline else b"")) if s.secret_stdin else None)
        if rc != 0:
            for c in cleanup:
                try:
                    run(["sudo", *c.argv] if (sudo and c.privileged) else list(c.argv), None)
                except Exception:  # noqa: BLE001 — best effort; the real error is the one below
                    pass
            raise ShelfError(f"step failed (exit {rc}): {s.says}. Steps done before it: {len(done)}. "
                             "Nothing after it ran.")
        done.append(argv)
    return done


# ── the whole registration: prepare (read-only) → apply (confirmed, destructive) ─────────────────────

@dataclass
class Registration:
    chain: object                 # shelf.ChainConfig
    series: dict
    series_is_new: bool
    volume: dict
    volume_id: str
    plan: FormatPlan
    marker: dict
    platform: str = ""
    serial_override: Optional[str] = None
    probe_kw: dict = field(default_factory=dict)


def prepare(chain, series_seq: int, *, device: Optional[str] = None, mountpoint: str, run: Runner,
            site: Optional[str] = None, serial: Optional[str] = None, platform: Optional[str] = None,
            registered_at: Optional[str] = None, shelf_root: Optional[str] = None, make: Optional[str] = None,
            model: Optional[str] = None, which: Optional[Callable[[str], Optional[str]]] = None,
            container: Optional[str] = None, container_size: Optional[int] = None,
            probe_kw: Optional[dict] = None) -> Registration:
    """Everything up to (not including) touching the disk: the series (staged, or new), the next volume
    ID, the probed + checked device, the records, the marker and the command plan — and a preflight of
    everything the apply needs (the tools, the QR library), so nothing fails AFTER the erase. Read-only.

    Volume numbers and the reused-disk check come from THIS machine's staged records until filing into
    the inventory book exists; register a series' disks from one machine until then."""
    from . import shelf as sh  # noqa: PLC0415
    sid = t.series_id(chain.code, series_seq)
    series = sh.read_staged(t.series_path(sid), shelf_root)
    is_new = series is None
    if is_new:
        if not site:
            raise ShelfError(f"{sid} is a new series: pass --site (where its shelf is)")
        series = t.build_series(chain.code, series_seq, chain_genesis=chain.genesis, site=site,
                                shelf=t.shelf_path(sid), chain_name=chain.name)
    elif site and site != series["site"]:
        raise ShelfError(f"{sid} is kept at {series['site']!r}, not {site!r}")
    if series["chain_genesis"] != chain.genesis:
        raise ShelfError(f"staged {sid} has a different genesis from chain {chain.code}")
    if bool(device) == bool(container):
        raise ShelfError("give the disk (--device) or the container file (--container), one of them")
    probe_kw = dict(probe_kw or {})
    dev = (probe_container(container, run=run, size_bytes=container_size, platform=platform, **probe_kw)
           if container else probe_device(device, run=run, platform=platform))
    override = serial
    serial = check_device(dev, serial_override=override)
    if container:
        serial = container_serial(serial, container)
    for vid, rec in sh.staged_volumes(shelf_root):
        got = str(rec.get("serial_number") or "")
        if got == serial:
            raise ShelfError(f"the disk with serial {serial} is already {vid}; IDs are never reused")
        if not container and got.startswith(serial + ":"):
            raise ShelfError(f"the disk with serial {serial} holds the container volume {vid}; erasing it "
                             "would destroy that volume")
    vid = t.volume_id(chain.code, series_seq, sh.next_volume_seq(sid, shelf_root))
    when = registered_at or sh.now_utc()
    volume = t.build_volume(chain.code, series_seq, t.parse_volume_id(vid).volume_seq,
                            serial_number=serial, shelf=t.shelf_path(sid), filesystem=series["filesystem"],
                            encryption=series["encryption"], capacity_bytes=dev.size_bytes or None,
                            make=make, model=model or dev.model or None,
                            connection_interface=dev.transport.upper() or None, accessioned_at=when,
                            container=container or None)
    plan = format_plan(dev, volume_id=vid, encryption=series["encryption"], filesystem=series["filesystem"],
                       mountpoint=mountpoint, platform=platform)
    marker = sh.volume_marker(chain, series, vid, registered_at=when)
    missing = missing_tools(plan, which=which or shutil.which)
    if missing:
        raise ShelfError(f"this machine lacks {', '.join(missing)}; install it before registering")
    try:
        import qrcode  # noqa: F401, PLC0415 — the labels are written after the erase; fail before it
    except ModuleNotFoundError as exc:
        raise ShelfError("the label needs the 'qrcode' package (pip install 'qrcode[pil]')") from exc
    chain.room_link("/")                    # the label's QR needs the inventory channel's number: fail before the erase
    return Registration(chain=chain, series=series, series_is_new=is_new, volume=volume, volume_id=vid,
                        plan=plan, marker=marker, platform=_platform(platform), serial_override=override,
                        probe_kw=probe_kw)


def label_paths(vid: str, shelf_root: Optional[str] = None) -> tuple[str, str]:
    import os  # noqa: PLC0415
    from . import shelf as sh  # noqa: PLC0415
    d = os.path.join(shelf_root or sh.shelf_dir(), "labels")
    return os.path.join(d, f"{vid}-face.svg"), os.path.join(d, f"{vid}-spine.svg")


def write_labels(chain, series: dict, volume: dict, shelf_root: Optional[str] = None) -> tuple[str, str]:
    from content.keyring import atomic_write_bytes  # noqa: PLC0415
    from .labels import volume_face_svg, volume_spine_svg  # noqa: PLC0415
    vid = volume["volume_label"]
    face, spine = label_paths(vid, shelf_root)
    atomic_write_bytes(face, volume_face_svg(
        volume_id=vid, chain_name=chain.name, role=series["role"], registered=volume.get("accessioned_at", ""),
        capacity_bytes=volume.get("capacity_bytes"), permalink=chain.room_link(t.volume_path(vid))
    ).encode("utf-8"), mode=0o644)
    atomic_write_bytes(spine, volume_spine_svg(volume_id=vid, role=series["role"]).encode("utf-8"), mode=0o644)
    return face, spine


def apply(reg: Registration, *, run: Runner, ask: Callable[[str], str] = input, tty: Optional[bool] = None,
          sudo: bool = False, chainspec: Optional[bytes] = None, shelf_root: Optional[str] = None,
          is_mounted: Callable[[str], bool] = os.path.ismount) -> dict:
    """Confirm at the terminal → probe the device AGAIN (the disk at that path must still be the one the
    person confirmed: same serial, size, model, nothing mounted) → the series passphrase (minted once, in
    the vault) → wipe + encrypt + format + mount → the skeleton → stage the records → write the labels.
    Returns a secret-free summary."""
    from . import shelf as sh  # noqa: PLC0415
    confirm(reg.plan, ask=ask, tty=tty)
    d = reg.plan.device
    again = (probe_container(d.container, run=run, size_bytes=d.size_bytes, platform=reg.platform, **reg.probe_kw)
             if d.container else probe_device(d.path, run=run, platform=reg.platform))
    check_device(again, serial_override=reg.serial_override)
    if not again.same_disk(reg.plan.device):
        raise ShelfError(f"the disk at {again.path} changed since it was confirmed "
                         f"(now serial {again.serial or '?'}, {again.size_bytes} bytes); nothing was done")
    sid = reg.series["series_id"]
    vault_file, minted = sh.ensure_series_passphrase(reg.chain, sid)
    run_plan(reg.plan.steps, passphrase=sh.load_series_passphrase(reg.chain, sid), run=run, sudo=sudo,
             cleanup=reg.plan.close_steps)
    mp = reg.plan.mountpoint
    if not is_mounted(mp) or not os.access(mp, os.W_OK):
        raise ShelfError(f"{mp} is not a writable mounted volume after the format; the disk is encrypted "
                         f"but has no skeleton yet — mount it writable and re-run the skeleton step")
    written = sh.write_skeleton(mp, reg.marker, chainspec=chainspec)
    staged = []
    if reg.series_is_new:
        staged.append(sh.stage_record(t.series_path(sid), reg.series, shelf_root))
    staged.append(sh.stage_record(t.volume_path(reg.volume_id), reg.volume, shelf_root))
    face, spine = write_labels(reg.chain, reg.series, reg.volume, shelf_root)
    return {"volume_id": reg.volume_id, "mountpoint": reg.plan.mountpoint, "skeleton": written,
            "staged": staged, "labels": [face, spine], "passphrase_vault_file": vault_file,
            "passphrase_minted_now": minted,
            "close": [" ".join((["sudo"] if sudo and s.privileged else []) + list(s.argv))
                      for s in reg.plan.close_steps]}
