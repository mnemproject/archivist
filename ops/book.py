"""mnembook CLI — browse / show / census any book (the inventory is just one).

Replaces the per-deployment hand-rolled `browse-inventory.py`: the read primitives (`content.inspect`) +
the folder grouping + the census are a tool, not a script you re-author each session.

  ops/book.py browse  --content-dir … --index-db … --channel 1 --key-file …    # the 7-folder view
  ops/book.py show    --content-dir … --index-db … --channel 1 --key-file … --root          # root yObj (plaintext)
  ops/book.py show    … --path /devices/aa/bb/host-1.yobj                       # one sealed record, decrypted
  ops/book.py census  …                                                          # consistency of the catalogue

Structure (folder list yObjs) is plaintext; leaves are sealed and decrypted with the content key. Reads
the LOCAL store + index only — no chain, no signing.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook"):
    sys.path.insert(0, os.path.join(ROOT, "services", _s))

from content import inspect  # noqa: E402
from content.archiver import Archiver  # noqa: E402
from content.store import ContentStore, LocalDirBackend  # noqa: E402
from physical.inventory import FOLDERS, NON_INFRA_TOP, folder_for  # noqa: E402


class _ReadOnlyChain:
    """Reads never place arikuris; the book only needs the store + index to resume + walk."""
    def add_arikuri(self, *a, **k): raise RuntimeError("book.py is read-only")
    def list_arikuris(self, *a, **k): return []


def open_book(content_dir: str, *, channel: int, book_uuid: str, key: bytes, index_db: str | None):
    """A resumed (read-only) PrincipalBook over the local store + index."""
    from index.repository import SqliteRepository
    from physical.inventory import PrincipalBook
    archiver = Archiver(ContentStore(LocalDirBackend(content_dir)), _ReadOnlyChain())
    repo = SqliteRepository(index_db) if index_db else None
    book = PrincipalBook(archiver, channel_id=channel, book_uuid=book_uuid, key=key, repository=repo)
    book.resume()
    return book


def _label(y: dict) -> str:
    return y.get("display_name") or y.get("label") or y.get("name") or y.get("address") or y.get("uuid") or "?"


def _edges(y: dict) -> list[str]:
    return [f"{e['predicate']} -> {e.get('yobj_label') or e.get('yobj')}" for e in (y.get("graph") or [])]


def _walk_infra_records(book):
    """`inspect.walk_records`, minus the sanctioned NON-infra areas (`conversations/`, `agents/`,
    `requests/`, `directory/`, `policy/`, `.ytypes` — `physical.inventory.NON_INFRA_TOP`). Browse/census
    are about the CATALOGUE; those areas are kept out of the asset index for the same reason (`_reseed`),
    and a raw walk would count their leaves misfiled — or crash outright on a `.md` transcript. Filter by
    top-level path segment BEFORE decrypting, mirroring `_reseed`'s skip."""
    for path, _kuri in book._tree.walk():
        if path.strip("/").split("/")[0] in NON_INFRA_TOP:
            continue
        yield path, json.loads(book._tree.retrieve(path, key=book.key))


def render_browse(book) -> str:
    """The 7-folder view: every catalogued record grouped by its folder, with edges. Reads the sealed
    leaves (decrypted) + the plaintext root."""
    records: dict[str, list[dict]] = {f: [] for f in FOLDERS}
    for _path, y in _walk_infra_records(book):
        try:
            records.setdefault(folder_for(y), []).append(y)
        except ValueError:
            records.setdefault("(unfiled)", []).append(y)
    out = [f"book '{book.book_uuid}'  ·  channel {book.channel_id}",
           f"  root_kuri {book.root_kuri}", ""]
    total = 0
    for folder in FOLDERS:
        recs = records.get(folder, [])
        total += len(recs)
        out.append(f"{folder}/  ({len(recs)})")
        for y in recs:
            out.append(f"   - {_label(y)}  ({inspect_ytype(y)})")
            for e in _edges(y):
                out.append(f"        ↳ {e}")
    out.append("")
    out.append(f"{total} records across {len(FOLDERS)} folders")
    return "\n".join(out)


def inspect_ytype(y: dict) -> str:
    return (y.get("ytype") or "").strip("/").split("/")[-1]


def render_show(book, *, root: bool, path: str | None) -> str:
    if root:
        return json.dumps(inspect.read_root(book._tree), indent=2, sort_keys=True)   # plaintext, no key
    if not path:
        return "give --root (the structure) or --path <leaf path> (a sealed record)"
    return json.dumps(inspect.read_record(book._tree, path, key=book.key), indent=2, sort_keys=True)


def book_infrastructure(book) -> dict:
    """The operator panel's `infrastructure` input (folders + census verdict) read FROM the live inventory
    book — so OPERATOR_STATUS.md is GENERATED, not hand-assembled. This de-flakes the census: the verdict is
    computed over the book's own records (consistency: every edge resolves, every record rightly filed),
    not over a hand-typed 'live' list whose names can mismatch the records (the run's 'NOT accounted' bug).
    Shape matches `operator-status.build_infrastructure(folders, census)`."""
    from physical.census import census
    folders: dict[str, list] = {f: [] for f in FOLDERS}
    recs = []
    for _p, y in _walk_infra_records(book):
        try:
            f = folder_for(y)
        except ValueError:
            f = "(unfiled)"
        folders.setdefault(f, []).append(y)
        recs.append((f, y))
    rep = census(recs, {}, key_for=lambda f, y: y.get("address") if f == "addresses" else y.get("name"))
    return {"folders": folders, "census": rep.as_panel_census()}


def render_census(book) -> str:
    """Consistency of the catalogue (no live facts here): every record rightly-filed, edges to closed
    predicates. (Completeness vs the live deployment is the acceptance eval / the status panel.)"""
    from physical.census import census
    recs = []
    for _p, y in _walk_infra_records(book):
        try:
            recs.append((folder_for(y), y))
        except ValueError:
            recs.append(("(unfiled)", y))
    rep = census(recs, {}, key_for=lambda f, y: y.get("address") if f == "addresses" else y.get("name"))
    return rep.summary()


def _key(args) -> bytes:
    """The book's content key. `--key-file` points at the deployment's `content.key` — which is RAW 32
    bytes (how build_stack stores + reads it), so read it raw; fall back to hex for a `.hex` sidecar.
    Prefer `--key-file` — `--key-hex` puts the secret in argv (visible in `ps`)."""
    if args.key_file:
        raw = open(args.key_file, "rb").read()
        if len(raw) == 32:
            return raw                                   # the raw content.key — never strip (bytes may look like WS)
        try:
            return bytes.fromhex(raw.decode().strip())   # a hex sidecar (64 hex chars)
        except (ValueError, UnicodeDecodeError):
            raise SystemExit(f"--key-file {args.key_file}: expected the raw 32-byte content.key or a hex key")
    if args.key_hex:
        return bytes.fromhex(args.key_hex)
    raise SystemExit("need --key-file (the raw content.key) or --key-hex")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Browse / show / census a mnembook.")
    ap.add_argument("cmd", choices=["browse", "show", "census", "snapshot"])
    ap.add_argument("--content-dir", required=True)
    ap.add_argument("--index-db", default=None)
    ap.add_argument("--channel", type=int, required=True)
    ap.add_argument("--book-uuid", default="INV")
    ap.add_argument("--key-file", default=None,
                    help="the deployment's content.key (raw 32 bytes; a hex sidecar also works) — preferred")
    ap.add_argument("--key-hex", default=None, help="content key as hex (NOTE: visible in `ps` — prefer --key-file)")
    ap.add_argument("--root", action="store_true", help="show: the plaintext root folder yObj")
    ap.add_argument("--path", default=None, help="show: a sealed leaf path to decrypt")
    args = ap.parse_args(argv)
    book = open_book(args.content_dir, channel=args.channel, book_uuid=args.book_uuid,
                     key=_key(args), index_db=args.index_db)
    if args.cmd == "browse":
        print(render_browse(book))
    elif args.cmd == "show":
        print(render_show(book, root=args.root, path=args.path))
    elif args.cmd == "snapshot":
        print(json.dumps({"infrastructure": book_infrastructure(book)}, indent=2, sort_keys=True))
    else:
        print(render_census(book))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
