#!/usr/bin/env python3
"""Pack the index watcher for a self-hosted chain node (Debian 12, Python 3.11, x86_64). Cloud Build runs this.

`arann.nodewatcher.stage` lays out the source folder; this turns it into ONE file, <sha256>.tar.gz:

  MANIFEST.json                 what it holds and the Python and machine it is for
  watcher-launch.py             reads the key, starts the watcher
  push-watcher.py               the watcher
  mnem-index-push-node.service  its systemd unit
  lib/                          content, mnembook, index, the pinned mnem-core, and every third-party library

Every library is installed by hash and as a ready-made wheel (`watcher-deps.lock`, `_wheels/`): nothing is compiled,
and nothing outside the locks can get in. The layout is reproducible: sorted names, no times, no owners, no
bytecode, and none of the files pip writes about the install itself.

  build-watcher-bundle.py <source> <out> [--upload gs://<bucket>/watcher]

The sha256 is printed, and written to Cloud Build's own result (`$BUILDER_OUTPUT/output`), where arann reads it. The
upload only ever creates: a bundle that is already there is checked, never replaced.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

FORMAT = "mnem-watcher-bundle/1"
PYTHON, MACHINE = "3.11", "x86_64"
PACKAGES = ("content", "mnembook", "index")
FILES = ("watcher-launch.py", "push-watcher.py", "mnem-index-push-node.service")
#: written by pip about this install, not part of the library
PIP_NOTES = ("RECORD", "INSTALLER", "REQUESTED", "direct_url.json")
METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
SMOKE = ("import sys; sys.path.insert(0, sys.argv[1])\n"
         "import substrateinterface, content.reqauth, content.store, content.tree, mnembook.client, "
         "index.acl_projection, blake3\n"
         "substrateinterface.Keypair.create_from_uri('//smoke').sign(b'x'); blake3.blake3(b'x').hexdigest()")


def pip_install(src: Path, lib: Path) -> None:
    pip = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-cache-dir",
           "--no-compile", "--only-binary", ":all:", "--require-hashes", "--target", str(lib)]
    subprocess.run([*pip, "-r", str(src / "watcher-deps.lock")], check=True)
    subprocess.run([*pip, "--no-index", "--find-links", str(src / "_wheels"), "--no-deps", "-r",
                    str(src / "_wheels" / "mnem-core.txt")], check=True)


def smoke(lib: Path) -> None:
    """Everything the watcher imports is there and runs, on the same Debian and Python as the node."""
    subprocess.run([sys.executable, "-I", "-B", "-c", SMOKE, str(lib)], check=True)


def assemble(src: Path, app: Path, *, install=pip_install, check=smoke) -> None:
    lib = app / "lib"
    lib.mkdir(parents=True)
    install(src, lib)
    for name in PACKAGES:
        if (lib / name).exists():
            raise SystemExit(f"a library brought its own `{name}` package; refusing to mix it with ours")
        shutil.copytree(src / name, lib / name)
    for name in FILES:
        shutil.copyfile(src / name, app / name)
    check(lib)
    shutil.rmtree(lib / "bin", ignore_errors=True)
    for p in list(lib.rglob("__pycache__")):
        shutil.rmtree(p)
    for info in lib.glob("*.dist-info"):
        for note in PIP_NOTES:
            (info / note).unlink(missing_ok=True)
    installed = sorted(p.name[:-len(".dist-info")] for p in lib.glob("*.dist-info"))
    (app / "MANIFEST.json").write_text(json.dumps(
        {"format": FORMAT, "python": PYTHON, "machine": MACHINE, "libraries": installed}, indent=1, sort_keys=True)
        + "\n")


def pack(app: Path, out: Path) -> str:
    """One tar.gz of `app` that depends on nothing but its files' names and bytes. Returns its sha256."""
    with open(out, "wb") as raw, gzip.GzipFile("", "wb", 9, raw, mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for p in sorted(app.rglob("*"), key=lambda p: p.relative_to(app).as_posix()):
            if p.is_symlink() or not (p.is_file() or p.is_dir()):
                raise SystemExit(f"{p.relative_to(app)} is neither a file nor a folder; refusing to pack it")
            info = tarfile.TarInfo(p.relative_to(app).as_posix())
            if p.is_dir():
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            else:
                info.size, info.mode = p.stat().st_size, 0o644
                with open(p, "rb") as f:
                    tar.addfile(info, f)
    return hashlib.sha256(out.read_bytes()).hexdigest()


def _call(req: urllib.request.Request) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(req, timeout=300) as r:  # noqa: S310 — Google's own addresses
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except urllib.error.URLError:
        return 0, b""


def upload(bundle: Path, digest: str, dest: str, *, call=_call, sleep=time.sleep) -> None:
    """Create gs://…/<sha256>.tar.gz. The build's account may create and read there, and nothing else, so an object
    that exists is read back and compared. A grant made a moment ago can take a minute to work: hence the retries."""
    bucket, prefix = re.fullmatch(r"gs://([a-z0-9._-]+)/([a-z0-9/_-]+)", dest).groups()
    name = urllib.parse.quote(f"{prefix}/{digest}.tar.gz", safe="")
    data, codes = bundle.read_bytes(), []
    for _ in range(10):
        st, body = call(urllib.request.Request(METADATA, headers={"Metadata-Flavor": "Google"}))
        if st == 200:
            auth = {"Authorization": f"Bearer {json.loads(body)['access_token']}"}
            st, _body = call(urllib.request.Request(
                f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media&ifGenerationMatch=0"
                f"&name={name}", data=data, method="POST", headers={**auth, "Content-Type": "application/gzip"}))
            if st == 200:
                return
            got, there = call(urllib.request.Request(
                f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{name}?alt=media", headers=auth))
            if got == 200:
                if hashlib.sha256(there).hexdigest() == digest:
                    print("this bundle is already in the bucket", flush=True)
                    return
                raise SystemExit(f"{dest}/{digest}.tar.gz exists but holds something else. Look at it, delete it, "
                                 f"and build again")
            codes.append(f"{st}/{got}")
        else:
            codes.append(f"token {st}")
        sleep(15)
    raise SystemExit(f"could not put the bundle in {dest} (answers: {', '.join(codes)})")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("source", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--upload")
    a = ap.parse_args(argv)
    here = f"{sys.version_info[0]}.{sys.version_info[1]}"
    if here != PYTHON or os.uname().machine != MACHINE or sys.platform != "linux":
        raise SystemExit(f"this must run on Linux {MACHINE} with Python {PYTHON}, as the node does")
    app = a.out / "app"
    assemble(a.source, app)
    bundle = a.out / "bundle.tar.gz"
    digest = pack(app, bundle)
    print(f"watcher bundle sha256 {digest} ({bundle.stat().st_size} bytes)", flush=True)
    if a.upload:
        upload(bundle, digest, a.upload)
    result = os.environ.get("BUILDER_OUTPUT")
    if result:                                         # last: a build that did not upload reports no bundle
        Path(result, "output").write_text(digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
