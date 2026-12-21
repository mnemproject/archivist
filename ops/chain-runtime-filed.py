#!/usr/bin/env python3
"""Is a runtime FILED in its chain's own DATA book? The gate every runtime upgrade passes before set_code.

THE RULE: every chain-specific file goes into that chain's own DATA book BEFORE a runtime is enacted.
A runtime that was enacted with nothing filed cannot be rebuilt or audited later: the manifest it was built
from, the exact Wasm that went on chain and the record of how it was checked are gone with the build VM.
So the data book must hold, before anyone signs `sudo(system.set_code)`:

    /runtime/manifest.toml                                    spec_version == N (and spec_name == the chain)
    /runtime/upgrades/<YYYY-MM-DD>-spec-<N>.compact.compressed.wasm   blake2-256 == the hash being enacted
    /runtime/upgrades/<YYYY-MM-DD>-spec-<N>.md                the pre-upgrade record, same date stem as the
                                                              Wasm, naming its code hash (build commit,
                                                              manifest, rehearsal result)

`check_filed` is the pure check: given the paths the book holds and a way to read one, it returns every
problem (empty = filed). `gate` runs it over an open book, refuses (`NotFiled`) naming exactly what is
missing, and returns the genesis of the chain hosting the book. `ops/chain-set-code.py` calls it after its
Wasm-hash and spec checks, then refuses unless that genesis is the upgraded chain's (`same_chain`), before
the sudo key is read or anything is signed.

A file may be a raw leaf at its path or, as the Reading Room files it, a `/ytypes/document/` record at
`<path>.yobj` whose `source.ypath` names the sealed content; the check reads the CONTENT either way (the
manifest's TOML, the record's text and the Wasm's blake2-256 are never taken from the record JSON).

    services/bootstrap/.venv/bin/python ops/chain-runtime-filed.py \
        --book <data book uuid> --channel <data book channel> --chain <spec_name> \
        [--deployment D] [--identity I] <spec N> <expected blake2-256>

THE READ IS `ops/chain-book.py`'s, reused: the operator vault binding (`_vault_cli`), the shallow
remote-actant worktree (content over the media gateway, the root over the keyless relay), the book key from
the bound identity's keyring. This script handles no key material of its own, prints none, and writes
nothing: it only lists /runtime and /runtime/upgrades and reads the manifest, the record's presence and the
Wasm candidates for spec N.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import re
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)

RUNTIME_DIR = "/runtime"
UPGRADES_DIR = "/runtime/upgrades"
MANIFEST = f"{RUNTIME_DIR}/manifest.toml"
WASM_SUFFIX = ".compact.compressed.wasm"
_HASH = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
RECORD_EXT = ".yobj"     # a file filed through the Reading Room: a document record beside its sealed content


class NotFiled(SystemExit):
    """The runtime is not filed in the data book: the upgrade must not go ahead. Carries the problems."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("refusing: this runtime is not filed in the chain's data book. File these first, "
                         "then run again:\n  " + "\n  ".join(self.problems))


def blake2_256(data: bytes) -> str:
    """`0x` + the blake2b-256 hex of `data` (the hash Substrate gives a runtime's :code)."""
    return "0x" + hashlib.blake2b(data, digest_size=32).hexdigest()


def _norm_hash(h: str) -> str:
    h = h.strip()
    if not _HASH.match(h):
        raise ValueError(f"not a blake2-256 hash: {h!r} (want 64 hex digits, 0x optional)")
    return "0x" + h.lower().removeprefix("0x")


def _name(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def wasm_paths(paths: Iterable[str], spec: int) -> list:
    """The book's `/runtime/upgrades/*-spec-<spec>.compact.compressed.wasm`, sorted."""
    suffix = f"-spec-{spec}{WASM_SUFFIX}"
    return sorted(p for p in paths if p.startswith(UPGRADES_DIR + "/") and _name(p).endswith(suffix)
                  and len(_name(p)) > len(suffix))


def record_paths(paths: Iterable[str], spec: int) -> list:
    """The book's `/runtime/upgrades/*-spec-<spec>.md`, sorted."""
    suffix = f"-spec-{spec}.md"
    return sorted(p for p in paths if p.startswith(UPGRADES_DIR + "/") and _name(p).endswith(suffix)
                  and len(_name(p)) > len(suffix))


_HEX64 = re.compile(r"(?<![0-9a-fA-F])(?:0[xX])?([0-9a-fA-F]{64})(?![0-9a-fA-F])")


def names_hash(text: str, code_hash: str) -> bool:
    """Does `text` name `code_hash` as a whole 64-hex token (0x optional, any case)?"""
    want = _norm_hash(code_hash)[2:]
    return any(m.group(1).lower() == want for m in _HEX64.finditer(text))


def check_filed(paths: Iterable[str], read: Callable[[str], bytes], spec: int, code_hash: str,
                chain: str | None = None, *, notes: list | None = None) -> list:
    """Every reason the runtime for `spec` (Wasm blake2-256 `code_hash`) is NOT filed; `[]` means it is.

    `paths` are the book's leaf paths (at least those under /runtime/ and /runtime/upgrades/); `read(path)`
    returns a leaf's bytes. `chain`, when given, must equal the manifest's spec_name. The record must be
    `<stem>.md` beside the matching `<stem>.compact.compressed.wasm` (same date stem) and name the code hash.
    `notes`, when given, collects what is worth saying on a pass (other spec-`spec` Wasm files)."""
    paths = set(paths)
    want = _norm_hash(code_hash)
    problems = []

    def read_or_note(path: str) -> bytes | None:
        try:
            return read(path)
        except Exception as e:  # noqa: BLE001 — an unreadable file is a refusal naming it, not a crash
            problems.append(f"{path} could not be read ({type(e).__name__}: {e})")
            return None

    if MANIFEST not in paths:
        problems.append(f"{MANIFEST} is missing (the Metarium manifest this runtime was built from)")
    else:
        raw = read_or_note(MANIFEST)
        try:
            manifest = None if raw is None else tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
            problems.append(f"{MANIFEST} is not valid TOML ({e})")
            manifest = None
        if manifest is not None:
            got = manifest.get("spec_version")
            if got != spec or isinstance(got, bool):
                problems.append(f"{MANIFEST} has spec_version = {got!r}, not {spec} "
                                f"(file the manifest this spec-{spec} runtime was built from)")
            if chain is not None and manifest.get("spec_name") != chain:
                problems.append(f"{MANIFEST} has spec_name = {manifest.get('spec_name')!r}, not {chain!r}")

    wasms = wasm_paths(paths, spec)
    seen = {p: blake2_256(b) for p in wasms if (b := read_or_note(p)) is not None}
    matching = [p for p, h in seen.items() if h == want]
    if not wasms:
        problems.append(f"{UPGRADES_DIR}/<YYYY-MM-DD>-spec-{spec}{WASM_SUFFIX} is missing (the Wasm being enacted)")
    elif seen and not matching:
        for p, h in seen.items():
            problems.append(f"{p} has blake2-256 {h}, not the {want} being enacted")

    if matching:
        records = [p[:-len(WASM_SUFFIX)] + ".md" for p in matching]
        present = [r for r in records if r in paths]
        if not present:
            problems.append(f"{records[0]} is missing (the pre-upgrade record, beside its Wasm with the same "
                            f"date stem: build commit, manifest, code hash, rehearsal result)")
        elif not any(b is not None and names_hash(b.decode("utf-8", "replace"), want)
                     for b in (read_or_note(r) for r in present)):
            problems.append(f"{present[0]} does not name the code hash {want} (write it as 0x + 64 hex)")
    elif not record_paths(paths, spec):
        problems.append(f"{UPGRADES_DIR}/<YYYY-MM-DD>-spec-{spec}.md is missing (the pre-upgrade record: build "
                        f"commit, manifest, code hash, rehearsal result)")

    if notes is not None and not problems:
        for p, h in seen.items():
            if h != want:
                notes.append(f"note: {p} is another spec-{spec} Wasm in the book (blake2-256 {h}), "
                             f"not the one being enacted")
    return problems


def same_chain(book_genesis: str, chain_genesis: str) -> str | None:
    """A problem sentence unless the data book's host chain IS the chain being upgraded (genesis, any case)."""
    a, b = str(book_genesis or "").strip().lower(), str(chain_genesis or "").strip().lower()
    if not a or not b:
        return f"cannot tie the data book to this chain: genesis unknown (book {a or '?'}, chain {b or '?'})"
    if a != b:
        return (f"the data book lives on the chain with genesis {a}, but the chain being upgraded has genesis "
                f"{b}: that is another chain's data book")
    return None


# ── over a real data book ──────────────────────────────────────────────────────────────────────────────────

def logical_paths(paths: Iterable[str]) -> dict:
    """`{logical path: stored path}`. A file filed through the Reading Room is a `/ytypes/document/` record
    at `<path>.yobj` whose `source.ypath` names the sealed content; it stands for the file `<path>`. A raw
    leaf at `<path>` stands for itself and wins over a record of the same name."""
    out: dict = {}
    for p in sorted(paths):
        if p.endswith(RECORD_EXT):
            out.setdefault(p[:-len(RECORD_EXT)], p)
    for p in paths:
        if not p.endswith(RECORD_EXT):
            out[p] = p
    return out


def document_content(record: bytes, read_kuri: Callable[[str], bytes], book_uuid: str) -> bytes:
    """The CONTENT bytes a document record names: follow its `source.ypath` (`/<book>/files/…/<kuri>.ydata`)
    and read that kuri. Refuses a record with no source, or one whose content lives in another book."""
    from content import navigate
    edge = navigate.leaf_source(record)
    if not edge:
        raise ValueError("the record names no source.ypath (no content to check)")
    src_book, kuri = edge
    if src_book != book_uuid:
        raise ValueError(f"the record's content lives in book {src_book}, not this book {book_uuid}")
    return read_kuri(kuri)


def book_reader(stored: Iterable[str], read_leaf: Callable[[str], bytes], read_kuri: Callable[[str], bytes],
                book_uuid: str) -> tuple[list, Callable[[str], bytes]]:
    """`(logical paths, read)` for `check_filed` over a book's stored leaves: `read(logical)` returns the
    file's CONTENT bytes, through its `.yobj` record when it was filed as one, so every hash and parse is of
    the file itself, never of the record JSON."""
    index = logical_paths(stored)

    def read(path: str) -> bytes:
        leaf = index[path]
        data = read_leaf(leaf)
        return document_content(data, read_kuri, book_uuid) if leaf.endswith(RECORD_EXT) else data
    return list(index), read


def book_runtime_paths(kl, root: str) -> list:
    """The STORED leaf paths under /runtime/ and /runtime/upgrades/ in the book at `root` (`[]` for an
    absent folder), `.yobj` records included. Through `content.navigate` over the shallow worktree's proxy
    store, as `ops/chain-book.py` lists its folder: only the folders along the path are pulled."""
    from content import navigate
    from content.navigate import NotInTree

    out = []
    for folder in (RUNTIME_DIR, UPGRADES_DIR):
        try:
            kids = navigate.list_folder(kl._proxy_store(), root, folder)
        except NotInTree:
            continue
        out += [f"{folder}/{_name(c.label)}" for c in kids if not c.is_folder and c.kuri]
    return out


def gate(kl, spec: int, code_hash: str, *, chain: str | None = None, out=print) -> str:
    """Refuse (`NotFiled`) unless the open data book `kl` holds the manifest, Wasm and record for `spec`.
    Every read is pinned to ONE root, so the check describes one tree. Returns the genesis hash of the
    chain that hosts the book, for the caller to compare with the chain being upgraded (`same_chain`)."""
    root = kl.root_kuri
    if not root:
        raise NotFiled([(f"the data book (channel {kl.origin.channel_id}) is empty: nothing is filed under "
                         f"{RUNTIME_DIR}/")])
    paths, read = book_reader(book_runtime_paths(kl, root), lambda p: kl.read_shallow(p, root=root),
                              kl.read_kuri, kl.origin.book_uuid)
    notes: list = []
    problems = check_filed(paths, read, spec, code_hash, chain=chain, notes=notes)
    if problems:
        raise NotFiled(problems)
    genesis = kl.origin_stack.mnembook.genesis_hash()
    out(f"filed  data book ch{kl.origin.channel_id} @ {root[:16]}… on genesis {genesis}: manifest spec {spec}, "
        f"Wasm {_norm_hash(code_hash)[:18]}…, record — all present")
    for n in notes:
        out(n)
    return genesis


def _chain_book():
    spec = importlib.util.spec_from_file_location("chain_book", os.path.join(_OPS, "chain-book.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("chain_book", mod)   # @dataclass resolves annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


def check_book(*, book: str, channel: int, spec: int, code_hash: str, chain: str | None = None,
               vault: str | None = None, deployment: str | None = None, identity: str | None = None,
               dep_dir: str = "", out=print) -> str:
    """Open the data book read-only through `ops/chain-book.py`'s `open_book` (vault binding + shallow clone)
    and run `gate`. A temp worktree this made is removed afterwards. Raises `NotFiled`; returns the genesis
    of the chain hosting the book."""
    _norm_hash(code_hash)                      # a malformed hash refuses before anything is opened
    cb = _chain_book()
    own = not dep_dir
    dep_dir = dep_dir or tempfile.mkdtemp(prefix="chain-runtime-filed-")
    try:
        os.makedirs(dep_dir, exist_ok=True)
        args = argparse.Namespace(book=book, channel=channel, vault=vault, deployment=deployment,
                                  identity=identity)
        kl, _signer = cb.open_book(args, dep_dir)
        return gate(kl, spec, code_hash, chain=chain, out=out)
    finally:
        if own:
            shutil.rmtree(dep_dir, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--book", required=True, help="the chain's DATA book uuid")
    ap.add_argument("--channel", required=True, type=int, help="the data book's channel")
    ap.add_argument("--chain", required=True, help="the chain's spec_name; the manifest's must equal it")
    ap.add_argument("--as", dest="dep_dir", default="",
                    help="the throwaway worktree dir (default: a fresh temp dir, removed afterwards)")
    ap.add_argument("spec", type=int, help="the spec_version being enacted")
    ap.add_argument("blake2", help="the blake2-256 of the Wasm being enacted")
    sys.path[:0] = [_OPS]
    import _vault_cli as vcli
    vcli.add_vault_args(ap)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        check_book(book=args.book, channel=args.channel, spec=args.spec, code_hash=args.blake2, chain=args.chain,
                   vault=args.vault, deployment=args.deployment, identity=args.identity, dep_dir=args.dep_dir)
    except ValueError as e:
        raise SystemExit(f"refusing: {e}") from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
