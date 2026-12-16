#!/usr/bin/env python3
"""Stage a chain's location manifests into its TAPPING book through a running Reading Room
(chain-tapping plan §4.3c). The room is the one writer for staged work; this is its client.

    ops/stage-locations.py ACM --room http://127.0.0.1:8378 --archive acme --book <tapping book uuid>

Since 2026-11-16 a tap's manifests ARE its blob locations: one small file per (tap, volume, book), at
`/<bucket>/<prefix><book>/manifests/<series>/T<tttt>-V<vvv>.bin` (sorted 32-byte digests; a lookup is a
binary search, `tapping.locate_in_manifests`). This uploads every manifest staged under
~/mnem-shelf/staged-locations/<CODE>/ that the book does not hold yet (a manifest never changes, so one
already in the book is skipped), then prints the batch. It never pushes: pushing (…/approve) signs with
the person's key, on their word.

The book's earlier `blob_locations` shard records stay valid and readable (`tapping.locate_blob` unites
both); shard files still staged from before are not uploaded — they are reported.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "services", d) for d in ("content", "physical")]

from content import tapping as t  # noqa: E402
from physical import shelf as sh  # noqa: E402
from physical import tapper as tp  # noqa: E402


def _req(method: str, url: str, *, origin: str, body: bytes = b"", ctype: str = "") -> tuple[int, bytes]:
    r = urllib.request.Request(url, data=body if method == "POST" else None, method=method)
    if method == "POST":
        r.add_header("Origin", origin)
        if ctype:
            r.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(r, timeout=300) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _multipart(fields: dict, filename: str, data: bytes, ctype: str = "application/octet-stream") -> tuple[bytes, str]:
    b = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    out.append(f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
               f"Content-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n")
    out.append(f"--{b}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={b}"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("chain_code")
    p.add_argument("--room", required=True)
    p.add_argument("--archive", required=True)
    p.add_argument("--book", required=True, help="the tapping book's uuid")
    a = p.parse_args(argv)
    room, origin = a.room.rstrip("/"), a.room.rstrip("/")
    base = f"{room}/api/archives/{urllib.parse.quote(a.archive)}/books/{a.book}"
    top = tp.locations_staged_path(a.chain_code, "/")
    files = sorted(os.path.join(d, f) for d, _, fs in os.walk(top) for f in fs)
    mans = [p for p in files if p.endswith(".bin") and "/manifests/" in p.replace(os.sep, "/")]
    legacy = [p for p in files if p.endswith(".yobj")]
    if legacy:
        print(f"note: {len(legacy)} blob_locations shard file(s) staged before 2026-11-16 are not uploaded "
              f"(manifests replace them); move them out of {top} to silence this")
    if not mans:
        print(f"no staged manifests under {top}")
        return 1

    staged, same = [], 0
    for path in mans:
        rel = "/" + os.path.relpath(path, top).replace(os.sep, "/")
        with open(path, "rb") as f:
            data = f.read()
        t.decode_manifest(data)                                   # never upload a torn file
        # the room files an uploaded file as the leaf `<name>.yobj`; either name means it is already filed
        filed = any(_req("GET", f"{base}/record?{urllib.parse.urlencode({'path': p})}", origin=origin)[0] == 200
                    for p in (rel, rel + ".yobj"))
        if filed:
            same += 1                                             # a manifest never changes: already filed
            continue
        folder, name = rel.rsplit("/", 1)
        form, ctype = _multipart({"folder": folder, "keep_case": "1"}, name, data)
        st, body = _req("POST", f"{base}/upload", origin=origin, body=form, ctype=ctype)
        if st != 200:
            print(f"refused {rel} ({st}): {body.decode(errors='replace')[:300]}")
            return 1
        staged.append(rel)
    print(f"staged {len(staged)} manifest(s); {same} already in the book")
    st, body = _req("GET", f"{base}/pending", origin=origin)
    rows = json.loads(body).get("rows", []) if st == 200 else []
    print(f"the book's batch now holds {len(rows)} row(s); push it only on the person's word")
    return 0


if __name__ == "__main__":
    sys.exit(main())
