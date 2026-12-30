#!/usr/bin/env python3
"""EXAMPLE — connect to your application's DATABOOK and read/write records.

A mnem application owns (at least) two books: a CODEBOOK holding its source tree (updated
with kilai — see examples/kilai_code_update.py) and a DATABOOK holding its typed, mutable
state (accounts, notes, check-ins — `content.databook.Databook`). This script is the
minimal connection: build a stack from the app's config, open the databook, read a folder,
write a leaf, anchor.

RUN IT (from a repo checkout, with the bootstrap venv):

    services/bootstrap/.venv/bin/python examples/databook_connect.py \
        --book <databook-uuid> --channel <N> --list /

    services/bootstrap/.venv/bin/python examples/databook_connect.py \
        --book <databook-uuid> --channel <N> \
        --write notes/2026-09/hello.md --data "hello" -m "first note"

INSIDE A SERVICE the archive deployed from a code book you need none of this: `book.save("report.json", data)` in
apps/starter-fastapi/book.py finds the service's own key and data book by itself.

THE RUNTIME KEY. A deployed application does not hold an operator's mnemonic. It holds its
own low-privilege sr25519 identity — the RUNTIME KEY — minted and scribe'd by the custodian
at app creation and seated as the ACTANT on the app's databook. The custodian injects it at
deploy time as the MNEM_RUNTIME_MNEMONIC secret (never baked into the image). The runtime
key signs every commit the app anchors; the app's users have no chain seat — per-user
attribution lives inside the records, the chain signature attests "these writes passed my
gates". This script prefers MNEM_RUNTIME_MNEMONIC (how it runs inside an app) and falls
back to MNEM_OPERATOR_MNEMONIC (a developer at a shell).

CONNECTION — the same environment contract as kilai (docs/kilai-quickstart.md §2):
content over MNEM_STORE_DIR / MNEM_CLOUD_STORE_REF (gs:// bucket, or https://media
gateway + MNEM_INDEX_URL), anchor over MNEM_RPC or MNEM_RELAY_URL, book key from
MNEM_KEYRING_PATH or MNEM_CONTENT_KEY_HEX. `bootstrap.kilai.build_stacks` handles every
mode; a databook connection uses only the ORIGIN stack it returns (the local worktree
stack is kilai's — pass a scratch dir and ignore it). For the direct in-process
construction a serving app uses (SubstrateInterface + HttpGatewayBackend), read
apps/starter-fastapi/server.py:_new_stack — the canonical wired example.

WRITE DISCIPLINE. Anchoring inline (as this script does) is right for a CLI, a batch job,
or an operator script. A SERVING app must never anchor on the request path — a chain
round-trip takes seconds — and adopts the 18-second group-commit session-write pattern
instead: stage now, ack, anchor the window in one batch (docs/app-session-write-pattern.md;
apps/starter-fastapi demonstrates it end to end). Reads in a serving app go through the
deployment's INDEX (path -> kuri), never a tree walk (docs/mnem-application-pattern.md).
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    _p = os.path.join(_ROOT, "services", _s)
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _signer() -> Optional[Any]:
    """The app's RUNTIME KEY when present; None lets build_stacks fall back to
    MNEM_OPERATOR_MNEMONIC (the developer-shell case)."""
    mnem = os.environ.get("MNEM_RUNTIME_MNEMONIC")
    if not mnem:
        return None
    from substrateinterface import Keypair
    return Keypair.create_from_mnemonic(mnem.strip(), ss58_format=42)


def open_databook(book_uuid: str, channel_id: int, *, signer: Any = None,
                  scratch_dir: Optional[str] = None) -> tuple[Any, Any]:
    """Open `content.databook.Databook` over (book_uuid, channel_id) using the env-driven
    connection. Returns (databook, signer). An application calls this once at boot and
    keeps both."""
    from bootstrap.kilai import build_stacks
    scratch = scratch_dir or tempfile.mkdtemp(prefix="databook-connect-")
    origin_stack, _local, _key, kp = build_stacks(scratch, book_uuid, channel_id,
                                                  signer=signer or _signer())
    book = origin_stack.open_book(book_uuid, channel_id)
    # Load the anchored root BEFORE reading: resume() replays the local projection when one
    # exists; in gateway/remote-actant mode the scratch index is empty, so refresh() reads
    # the live root from the chain. Without this, list()/read_record() see an empty tree.
    if not book.resume():
        book.refresh()
    return book, kp


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--book", required=True, help="the databook uuid")
    ap.add_argument("--channel", type=int, required=True, help="its channel id")
    ap.add_argument("--list", dest="list_folder", help="list a folder, e.g. /")
    ap.add_argument("--read", dest="read_path", help="read one record (a .yobj path)")
    ap.add_argument("--write", dest="write_path", help="file a leaf at this path")
    ap.add_argument("--data", help="content for --write")
    ap.add_argument("-m", "--message", default=None, help="anchor summary for --write")
    a = ap.parse_args()

    book, signer = open_databook(a.book, a.channel)
    print(f"databook open — ch{a.channel} {a.book}  root={book.root_kuri}")

    if a.list_folder:
        for entry in book.list(a.list_folder):
            print(f"  {entry}")

    if a.read_path:
        import json
        print(json.dumps(book.read_record(a.read_path), indent=2))

    if a.write_path:
        if a.data is None:
            ap.error("--write needs --data")
        # Pin the CAS base to the root observed BEFORE our write ("" = an unborn book) so a
        # concurrent writer makes the anchor halt-and-retry instead of being clobbered.
        base = book.root_kuri or ""
        # file_leaf = opaque bytes. Typed records instead go through define_type (once,
        # registers the book-local yType) + file_record (strict-validated at the gate).
        kuri, path = book.file_leaf(a.write_path, a.data.encode(), signer=signer)
        commit = book.anchor(signer=signer, committed_at=_now_iso(), from_root=base,
                             summary=a.message or f"write {path}")
        print(f"filed {path}  kuri={kuri}\nanchored commit={commit}  new root={book.root_kuri}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
