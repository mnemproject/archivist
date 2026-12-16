"""A deterministic zip of a git tree, used by build.repro.

`ops/ship.py export` is not on main yet (#1442); until it is, the build under test is: every tracked file of the
commit, regular files and symlinks, sorted by name, fixed timestamp, fixed modes (0644, or 0755 when the owner
execute bit is set), no extra fields, deflate level 6. Nothing about the build directory, the user or the clock
may reach the zip: that is what build.repro checks."""
import os
import stat
import subprocess
import zipfile

FIXED_TIME = (2020, 1, 1, 0, 0, 0)


def tracked(tree):
    out = subprocess.run(["git", "-C", tree, "ls-files", "-z"], capture_output=True, check=True).stdout
    return sorted(p for p in out.decode("utf-8", "surrogateescape").split("\0") if p)


def build_zip(tree, out_path):
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for rel in tracked(tree):
            full = os.path.join(tree, rel)
            st = os.lstat(full)
            info = zipfile.ZipInfo(rel, FIXED_TIME)
            info.create_system = 3
            if stat.S_ISLNK(st.st_mode):
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                z.writestr(info, os.readlink(full))
            elif stat.S_ISREG(st.st_mode):
                mode = 0o755 if st.st_mode & stat.S_IXUSR else 0o644
                info.external_attr = (stat.S_IFREG | mode) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(full, "rb") as f:
                    z.writestr(info, f.read())
