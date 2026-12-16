"""build.repro: the zip is built twice, in two clean trees, to the same sha256.

Each build gets its own fresh `git clone --shared --no-checkout` of the repo, checked out detached at the commit
(so neither sees the working tree, an untracked file or a different path of the other), then `build()` writes a zip.
A difference is `fail` and names the first differing member. The build used is release_checks.buildzip (a
deterministic zip of the tracked files) until `ops/ship.py export` is on main (#1442); swap `build` then.
Evidence: member count, size, a short hash prefix, never file content."""
import hashlib
import os
import subprocess
import zipfile

from release_checks import buildzip
from release_checks.core import error, fail, ok


def build(tree, out_path):
    """Replaced in tests. Must write a zip of the tree at out_path."""
    buildzip.build_zip(tree, out_path)


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_tree(root, commit, dest, env):
    for args in (["clone", "-q", "--shared", "--no-checkout", root, dest],
                 ["-C", dest, "checkout", "-q", "--detach", commit]):
        p = subprocess.run(["git"] + args, capture_output=True, env=env, timeout=600)
        if p.returncode != 0:
            raise RuntimeError("git %s failed" % args[0] if args[0] != "-C" else "git checkout failed")


def first_difference(a, b):
    """Name of the first member that differs between two zips (by order, name, bytes or recorded metadata)."""
    with zipfile.ZipFile(a) as za, zipfile.ZipFile(b) as zb:
        ia, ib = za.infolist(), zb.infolist()
        for x, y in zip(ia, ib):
            if (x.filename, x.CRC, x.file_size, x.date_time, x.external_attr, x.compress_type) != \
               (y.filename, y.CRC, y.file_size, y.date_time, y.external_attr, y.compress_type):
                return x.filename if x.filename == y.filename else "%s (other build has %s)" % (x.filename,
                                                                                                 y.filename)
        if len(ia) != len(ib):
            longer = ia if len(ia) > len(ib) else ib
            return longer[min(len(ia), len(ib))].filename
    return None


def run(ctx):
    sums, zips = [], []
    for n in (1, 2):
        tree = os.path.join(ctx.scratch, "tree-%d" % n)
        out = os.path.join(ctx.scratch, "build-%d.zip" % n)
        try:
            _clean_tree(ctx.root, ctx.commit, tree, ctx.env)
            build(tree, out)
            sums.append(_sha(out))
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
            return error("build %d did not complete (%s)" % (n, type(e).__name__ if not isinstance(e, RuntimeError)
                                                              else e))
        zips.append(out)
    with zipfile.ZipFile(zips[0]) as z:
        members = len(z.infolist())
    size = os.path.getsize(zips[0])
    if sums[0] == sums[1]:
        return ok("two clean builds agree: %d members, %d bytes, sha256 %s...; builder is buildzip, not ship.py export"
                  % (members, size, sums[0][:12]))
    try:
        diff = first_difference(zips[0], zips[1])
    except (zipfile.BadZipFile, OSError):
        diff = None
    return fail("builds differ (sha256 %s... vs %s...); first differing member: %s" % (
        sums[0][:12], sums[1][:12], diff or "none by metadata, the archive bytes themselves differ"))
