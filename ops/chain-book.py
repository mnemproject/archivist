#!/usr/bin/env python3
"""Keep an archive node's CHAIN (its block ranges) in a data book on ANOTHER chain — the host.

docs/chain-sleep-mode.md §0–§2, PR S2. The host data book holds ONLY the archive node's chain: the
append-only finalized ranges `backup-blocks.sh` exports (`<from>-<to>.bin` + `.sha256` + `.json`, format
`mnem-blocks-range/1`), filed FLAT at `chain/blocks/<from>-<to>.*` — the same layout as a tap volume
(`physical.shelf.LAYOUT_DIRS`). Never a channel's content: that is the tap's job, inside the chain.

EVERY LEAF IS ATTESTED. A data book's rule is that each leaf is an arikuri. This tool writes only through
the shallow lane (`stage` + `push_shallow` → `Stack.anchor_actions_delta`), which files the action log's
`content_kuris()` — every staged leaf — before the root flips; the full-clone `anchor_book` lane, which
attests only commit + root unless handed `leaf_kuris`, is never used here.

    push-ranges <src> --deployment <host> --identity <seat> --book <data book> --channel <n>
        <src> is a local dir or gs://…/blocks/ranges/. Every finished range (one with its .json) is
        VERIFIED before anything is written — sha256 of the .bin against its .sha256 and its .json, the
        .json's from/to against the file name, ONE genesis across all of them — and any failure refuses
        the WHOLE run with nothing written. Then the book is read: ranges it already holds are skipped
        (create-only: a second push of the same ranges writes nothing and says so), a held range whose
        .json differs from the source's is refused, and the union of the book's ranges and the new ones
        must run from block 1 with no gap and no overlap. The new ranges are staged .bin, .sha256, then
        .json (the .json is the commit marker, as in the bucket) and land in ONE anchor.

    pull-ranges --deployment <host> --book <data book> --channel <n> --to <dir>
        Clone the book read-only and copy every finished range out of chain/blocks/ into <dir>,
        each checked against its sha256 and the set checked for contiguity, so that
        `recover-chain.sh --ranges <dir>` replays it unchanged.

    push-spec <chainspec-raw.json> --deployment <host> --identity <seat> --book <code book> --channel <n>
    pull-spec --deployment <host> --book <code book> --channel <n> --to <file>
        The genesis half, in the CODE book at `chain/chainspec-raw.json`, VERBATIM (same bytes, same
        genesis hash). Create-only: the same spec again writes nothing, a different one is refused.
        `recover-chain.sh --spec <file> --ranges <dir>` then wakes the chain with no GitHub repo.

    file-sleep --deployment <host> --identity <seat> --book <data book> --channel <n> --at-f <at-F.json> --spec <json>
    file-wake  --deployment <host> --identity <seat> --book <data book> --channel <n> --sleep-record <path> --spec <json>
        The sleep / wake record (skills/mnem-chain-sleep sleep step 8, wake step 7) into the DATA book, built
        with `content.chain_sleep.build_chain_sleep` / `build_chain_wake` (every refusal of theirs applies).
        file-sleep takes `final_block` + `channels` from at-F.json ONLY and the rest from the spec, and checks
        the book's ranges run 1..F ending at H(F). file-wake reads the sleep record FROM THE BOOK and
        passes it as `sleep=`, so the restored head must be its final block. Each refuses a `Minimal`
        channel, refuses a record path the book already holds, stages `/.ytypes/chain_<sleep|wake>.ytype`
        only if the book lacks it, lands type + record in ONE push, prints the record path and the new
        root, and reads the record back.

THE TRANSPORT IS `ops/file-request-kilai.py`'s, reused rather than re-implemented: the operator vault
binding (`_vault_cli.bind` + `env_from_context`, applied only for the call through `scoped_env`), the
shallow remote-actant worktree from `bootstrap.kilai.build_stacks` (content over the media GATEWAY, the
anchor over the keyless chain RELAY), `KilaiLocal.clone(shallow=True)`, `stage`, `push_shallow`.

Nothing here talks to the sleeping chain; the ranges were read off it by `backup-blocks.sh`.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))
sys.path.insert(0, _OPS)

import _vault_cli as vcli   # noqa: E402 — the ONE door into the operator vault

FORMAT = "mnem-blocks-range/1"
BOOK_DIR = "/chain/blocks"                 # FLAT, as on a tap volume (physical.shelf.LAYOUT_DIRS)
SPEC_PATH = "/chain/chainspec-raw.json"    # the code book's verbatim genesis (the name shelf.py writes)
_NAME = re.compile(r"^(\d{9})-(\d{9})\.(bin|sha256|json)$")
EXTS = ("bin", "sha256", "json")   # the staging order: the .json is the commit marker, so it goes LAST


class Refused(SystemExit):
    """A refusal: the run stops, and (for a push) nothing has been written."""

    def __init__(self, problems):
        problems = [problems] if isinstance(problems, str) else list(problems)
        self.problems = problems
        super().__init__("refused — nothing written:\n  " + "\n  ".join(problems))


@dataclass
class Range:
    name: str          # "<from>-<to>" (9-digit zero-padded heights)
    frm: int
    to: int
    meta: dict         # the parsed .json
    files: dict        # ext -> local path (a source range) — absent for a book range
    data: "dict | None" = None   # ext -> the bytes read ONCE from `files` (a source range): what is hashed is
                                 # exactly what is staged, so nothing can swap a file between check and push


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _shown(v) -> str:
    """A value from a source range's .json/.sha256, fit to print: an int or a 64-hex digest as is, anything
    else REDACTED. Root may run this over files another user could have planted, so an error never echoes
    file contents (a planted .sha256 symlinked to a key file would otherwise print the key)."""
    if isinstance(v, bool):
        return "<not a number>"
    if isinstance(v, int) or (isinstance(v, str) and _HEX64.match(v)):
        return repr(v)
    return "<unexpected value, not shown>"


def _read_regular(dfd: int, fn: str, where: str) -> bytes:
    """Read a source file ONCE, refusing anything that is not a plain regular file: O_NOFOLLOW refuses a
    symlink at open, and fstat of the SAME descriptor refuses a FIFO, device or directory."""
    try:
        fd = os.open(fn, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=dfd)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.EMLINK):
            raise Refused(f"{where}/{fn} is a symlink; a source range must be regular files")
        raise Refused(f"{where}/{fn} is unreadable ({e.strerror})")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f"{where}/{fn} is not a regular file")
        chunks = []
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                return b"".join(chunks)
            chunks.append(b)
    finally:
        os.close(fd)


# ── the source ──────────────────────────────────────────────────────────────────────────────────────────

def fetch_gs(src: str, into: str) -> str:
    """Copy a gs://…/blocks/ranges/ prefix into `into` with gcloud. Every object, so a range is judged by
    exactly what the bucket holds (an unfinished one — no .json — is skipped by `scan_source`)."""
    if not src.startswith("gs://"):
        raise Refused(f"{src} is not a gs:// prefix")
    r = subprocess.run(["gcloud", "storage", "cp", src.rstrip("/") + "/*", into],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise Refused(f"could not copy {src}: {r.stderr.strip() or r.stdout.strip()}")
    return into


def scan_source(d: str) -> "tuple[list[Range], list[str]]":
    """The FINISHED ranges in a local dir (those with a .json), and the names of unfinished ones (no
    .json — a run that died before its commit; `backup-blocks.sh`'s readers ignore those too).

    A finished range missing its .bin or .sha256 is a refusal, as is a .json that is not JSON, and any of
    its files that is a symlink or not a regular file. Each file of a finished range is read ONCE, here;
    `verify_source` hashes and `push_ranges` stages those same bytes."""
    groups: dict = {}
    dfd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        names = sorted(os.listdir(dfd))
    except OSError:
        os.close(dfd)
        raise
    for fn in names:
        m = _NAME.match(fn)
        if m:
            groups.setdefault(f"{m.group(1)}-{m.group(2)}", {})[m.group(3)] = os.path.join(d, fn)
    try:
        return _scan_groups(d, dfd, groups)
    finally:
        os.close(dfd)


def _scan_groups(d: str, dfd: int, groups: dict):
    found, unfinished, problems = [], [], []
    for name, files in sorted(groups.items()):
        if "json" not in files:
            unfinished.append(name)
            continue
        missing = [e for e in ("bin", "sha256") if e not in files]
        if missing:
            problems.append(f"range {name} has its .json but no {' or '.join('.' + e for e in missing)}")
            continue
        try:
            data = {ext: _read_regular(dfd, os.path.basename(files[ext]), d) for ext in EXTS}
        except Refused as e:
            problems += e.problems
            continue
        try:
            meta = json.loads(data["json"])
        except ValueError:
            problems.append(f"range {name}: its .json is not JSON")      # never the parser's excerpt
            continue
        frm, to = (int(x) for x in name.split("-"))
        found.append(Range(name, frm, to, meta if isinstance(meta, dict) else {}, files, data))
    if problems:
        raise Refused(problems)
    return found, unfinished


def verify_meta(r: Range) -> list:
    """What is wrong with a range's .json on its own: the format, and from/to against the name."""
    m, out = r.meta, []
    if m.get("format") != FORMAT:
        fmt = m.get("format")
        shown = repr(fmt) if isinstance(fmt, str) and re.fullmatch(r"[A-Za-z0-9./_-]{1,40}", fmt) else "<not shown>"
        out.append(f"range {r.name}: format {shown}, expected {FORMAT!r}")
    if m.get("from") != r.frm or m.get("to") != r.to:
        out.append(f"range {r.name}: its .json says from={_shown(m.get('from'))} to={_shown(m.get('to'))}, "
                   f"which is not its name")
    if r.frm > r.to or r.frm < 1:
        out.append(f"range {r.name}: not a range of block heights")
    if not isinstance(m.get("genesis"), str) or not m.get("genesis"):
        out.append(f"range {r.name}: its .json names no genesis")
    return out


def verify_source(ranges: list) -> str:
    """Check EVERY source range before anything is written; refuse them all on the first run of
    problems. Returns the one genesis they share."""
    problems = []
    for r in ranges:
        problems += verify_meta(r)
        if r.data is None:                     # a Range built by hand, not by scan_source
            raise Refused(f"range {r.name} was not read by scan_source")
        digest = hashlib.sha256(r.data["bin"]).hexdigest()
        parts = r.data["sha256"].decode("utf-8", "replace").split()
        if parts and (parts[0] != digest or (len(parts) > 1 and parts[1].lstrip("*") != f"{r.name}.bin")):
            # digests only: the .sha256's CONTENTS are never printed (it may not be what it claims to be)
            problems.append(f"range {r.name}: the .bin does not match its .sha256 "
                            f"(file {digest}, .sha256 names {_shown(parts[0])})")
        elif not parts:
            problems.append(f"range {r.name}: its .sha256 is empty")
        if r.meta.get("sha256") != digest:
            problems.append(f"range {r.name}: the .bin does not match its .json's sha256 "
                            f"(file {digest}, .json says {_shown(r.meta.get('sha256'))})")
        if "bytes" in r.meta and r.meta["bytes"] != len(r.data["bin"]):
            problems.append(f"range {r.name}: the .bin is {len(r.data['bin'])} bytes, "
                            f"its .json says {_shown(r.meta['bytes'])}")
    genesis = sorted({r.meta.get("genesis") for r in ranges if isinstance(r.meta.get("genesis"), str) and r.meta.get("genesis")})
    if len(genesis) > 1:
        problems.append(f"the ranges are from more than one chain: genesis "
                        f"{', '.join(g if re.fullmatch(r'0x[0-9a-f]{64}', g) else '<not shown>' for g in genesis)}")
    if problems:
        raise Refused(problems)
    return genesis[0] if genesis else ""


def check_contiguous(spans) -> None:
    """`spans` = (from, to, name). The union must run from block 1 with no gap and no overlap — what
    `recover-chain.sh --ranges` will demand of the book's ranges when the chain is woken."""
    expect, prev = 1, None
    for frm, to, name in sorted(spans):
        if frm < expect:
            raise Refused(f"range {name} overlaps {prev} (it starts at {frm}, {prev} ends at {expect - 1})")
        if frm > expect:
            after = f"after {prev}" if prev else "at the start"
            raise Refused(f"gap {after}: expected a range starting at block {expect}, the next is {name} — "
                          f"push the missing ranges first (from the bucket: push-ranges gs://…/blocks/ranges/)")
        expect, prev = to + 1, name


# ── the book ────────────────────────────────────────────────────────────────────────────────────────────

def book_listing(kl) -> dict:
    """`{file name: leaf kuri}` of chain/blocks/ in the book; `{}` for an unborn book or a book
    without the folder. Through `content.navigate` over the shallow worktree's proxy store (the read
    `ops/directory.py` makes), so only the folders along the path are pulled."""
    from content import navigate
    from content.navigate import NotInTree

    root = kl.root_kuri
    if not root:
        return {}
    try:
        kids = navigate.list_folder(kl._proxy_store(), root, BOOK_DIR)
    except NotInTree:
        return {}
    return {c.label.rstrip("/").rsplit("/", 1)[-1]: c.kuri for c in kids if not c.is_folder and c.kuri}


def book_ranges(kl, listing: dict) -> "tuple[dict, list]":
    """`({name: Range}, [names of unfinished ranges])` the book holds. A book range's .json is read (one
    batch) so its genesis and sha256 can be compared."""
    stems: dict = {}
    for fn, kuri in listing.items():
        m = _NAME.match(fn)
        if m:
            stems.setdefault(f"{m.group(1)}-{m.group(2)}", {})[m.group(3)] = kuri
    finished = {n: f for n, f in stems.items() if "json" in f}
    unfinished = sorted(n for n in stems if n not in finished)
    reads = kl.read_shallow_many({f"{BOOK_DIR}/{n}.json": f["json"] for n, f in finished.items()}) \
        if finished else {}
    out = {}
    for n in sorted(finished):
        frm, to = (int(x) for x in n.split("-"))
        try:
            meta = json.loads(reads[f"{BOOK_DIR}/{n}.json"])
        except Exception as e:  # noqa: BLE001 — an unreadable commit marker is a refusal, not a skip
            raise Refused(f"the book's {n}.json is unreadable ({e})")
        out[n] = Range(n, frm, to, meta if isinstance(meta, dict) else {}, {})
    return out, unfinished


def plan_push(source: list, genesis: str, held: dict, held_unfinished: list) -> "tuple[list, list]":
    """`(new, skipped)`: which source ranges to write. Refuses on another chain's book, a held range
    whose .json differs from the source's, an unfinished range in the book, or a gap/overlap in the
    union of the two."""
    problems = []
    for n in held_unfinished:
        problems.append(f"the book holds part of range {n} without its .json — inspect it before pushing")
    for n, r in held.items():
        if r.meta.get("genesis") != genesis:
            problems.append(f"the book's range {n} is from genesis {r.meta.get('genesis')!r}, the source "
                            f"is from {genesis!r} — this is another chain's book")
    new, skipped = [], []
    for r in source:
        if r.name in held:
            if held[r.name].meta != r.meta:
                problems.append(f"the book already holds range {r.name} with a different .json — a range "
                                f"never changes once written")
            skipped.append(r)
        else:
            new.append(r)
    if problems:
        raise Refused(problems)
    check_contiguous([(r.frm, r.to, r.name) for r in held.values()] + [(r.frm, r.to, r.name) for r in new])
    return new, skipped


def require_attested_leaves(kl) -> None:
    """Refuse — before anything is staged — unless the book's channel ATTESTS LEAVES.

    `push_shallow` → `Stack.anchor_actions_delta` files the staged leaves as arikuris only when the channel's
    commit policy is not `Minimal`; on a `Minimal` channel it anchors commit + root alone and still reports
    `fast_forward`. A data book whose leaves are not arikuris breaks the data-book rule silently, so this
    reads the policy (the same `channel_commit_policy` the anchor path reads) and refuses on `Minimal` — and
    on a policy it cannot read, failing closed rather than assuming the permissive default."""
    cid = kl.origin.channel_id
    try:
        gran = (kl.local_stack.mnembook.channel_commit_policy(cid) or {}).get("granularity")
    except Exception as e:  # noqa: BLE001 — unreadable is not "AdHoc"
        raise Refused(f"could not read channel {cid}'s commit policy ({e}); its leaves might not be attested")
    if gran == "Minimal":
        raise Refused(f"channel {cid}'s commit policy is Minimal: it attests commit + root only, so these "
                      f"leaves would NOT be arikuris. A data book needs every leaf attested — ask the "
                      f"channel's configurator to set it to AdHoc/Content first")


def push_ranges(kl, source: list, genesis: str, *, signer, now: str, out=print):
    """Stage + land the new ranges in one anchor. Returns `(new, skipped, PushResult | None)`; None when
    there was nothing to write (nothing was staged, nothing anchored)."""
    require_attested_leaves(kl)
    held, held_unfinished = book_ranges(kl, book_listing(kl))
    new, skipped = plan_push(source, genesis, held, held_unfinished)
    if not new:
        out(f"nothing to push: the book already holds all {len(skipped)} range(s); nothing written")
        return new, skipped, None
    for r in sorted(new, key=lambda r: r.frm):
        for ext in EXTS:                       # .bin, .sha256, then the .json (the commit marker)
            # the bytes verify_source hashed, read once by scan_source — never re-read from disk
            kl.stage(f"{BOOK_DIR}/{r.name}.{ext}", r.data[ext], recorded_at=now)
    first, last = min(r.frm for r in new), max(r.to for r in new)
    res = kl.push_shallow(signer=signer, committed_at=now,
                          message=f"chain ranges {first}..{last} ({len(new)} range(s), genesis {genesis})")
    out(f"pushed {len(new)} range(s) (blocks {first}..{last}); skipped {len(skipped)} already held: "
        f"{res.kind}; origin root now {getattr(res, 'origin_root', None)}")
    return new, skipped, res


def pull_ranges(kl, to_dir: str, *, out=print) -> list:
    """Copy every finished range out of the book into `to_dir`, verified: each .bin against its .json's
    sha256, one genesis, contiguous from block 1. The .json is written last, per range. Returns the
    names written."""
    listing = book_listing(kl)
    held, _unfinished = book_ranges(kl, listing)
    if not held:
        raise Refused(f"the book holds no finished ranges under {BOOK_DIR}/")
    problems = []
    for r in held.values():
        problems += verify_meta(r)
        for ext in ("bin", "sha256"):
            if f"{r.name}.{ext}" not in listing:
                problems.append(f"the book's range {r.name} has its .json but no .{ext}")
    genesis = sorted({str(r.meta.get("genesis")) for r in held.values()})
    if len(genesis) > 1:
        problems.append(f"the book holds ranges from more than one chain: genesis {', '.join(genesis)}")
    if problems:
        raise Refused(problems)
    check_contiguous([(r.frm, r.to, r.name) for r in held.values()])
    os.makedirs(to_dir, exist_ok=True)
    names = []
    for r in sorted(held.values(), key=lambda r: r.frm):
        paths = {ext: f"{BOOK_DIR}/{r.name}.{ext}" for ext in EXTS}
        reads = kl.read_shallow_many({p: listing[p.rsplit("/", 1)[-1]] for p in paths.values()})
        data = {ext: reads[p] for ext, p in paths.items()}
        digest = hashlib.sha256(data["bin"]).hexdigest()
        if digest != r.meta.get("sha256") or data["sha256"].split()[:1] != [digest.encode()]:
            raise Refused(f"the book's range {r.name} does not match its sha256 — nothing more written")
        for ext in EXTS:
            with open(os.path.join(to_dir, f"{r.name}.{ext}"), "wb") as f:
                f.write(data[ext])
        names.append(r.name)
    out(f"pulled {len(names)} range(s) (blocks 1..{max(r.to for r in held.values())}, genesis {genesis[0]}) "
        f"into {to_dir} — replay with: recover-chain.sh --ranges {to_dir}")
    return names


# ── the chainspec (the CODE book's chain/chainspec-raw.json) ──────────────────────────────────────────────

def _check_spec(data: bytes, where: str) -> None:
    try:
        spec = json.loads(data)
    except ValueError as e:
        raise Refused(f"{where} is not JSON ({e})")
    if not isinstance(spec, dict) or not isinstance(spec.get("genesis"), dict) or "raw" not in spec["genesis"]:
        raise Refused(f"{where} is not a RAW chainspec (no genesis.raw) — waking needs the raw spec, verbatim")


def _held_spec(kl):
    """The bytes at chain/chainspec-raw.json in the book, or None when it holds none."""
    from content.navigate import NotInTree

    if not kl.root_kuri:
        return None
    try:
        return kl.read_shallow(SPEC_PATH)
    except NotInTree:
        return None


def push_spec(kl, spec_file: str, *, signer, now: str, out=print):
    """Put the raw chainspec into the code book, VERBATIM and create-only: the same bytes already there
    write nothing; different bytes are refused (a chain's genesis never changes). Returns the PushResult,
    or None when nothing was written.

    A CODE book, not a data book: a codebook may attest root + commit only, so a `Minimal` channel is NOT
    refused here (the data-book rule `require_attested_leaves` enforces for the ranges does not apply). The
    spec is still bound by the anchored root; the run says plainly that its leaf is not an arikuri of its own."""
    with open(spec_file, "rb") as f:
        data = f.read()
    _check_spec(data, spec_file)                 # before any write
    cid = kl.origin.channel_id
    try:
        gran = (kl.local_stack.mnembook.channel_commit_policy(cid) or {}).get("granularity")
    except Exception as e:  # noqa: BLE001 — advisory only on a code book
        gran = None
        out(f"NOTE: could not read channel {cid}'s commit policy ({e}); the spec leaf may not be individually "
            f"attested (a code book may attest root + commit only)")
    if gran == "Minimal":
        out(f"NOTE: channel {cid}'s commit policy is Minimal: the spec leaf is NOT individually attested as an "
            f"arikuri; it is bound by the anchored root + commit only (allowed for a code book)")
    held = _held_spec(kl)
    if held is not None:
        if held == data:
            out(f"nothing to push: the book already holds this chainspec at {SPEC_PATH}; nothing written")
            return None
        raise Refused(f"the book already holds a DIFFERENT chainspec at {SPEC_PATH} — a chain's genesis "
                      f"never changes; this is another chain's book, or the wrong spec")
    kl.stage(SPEC_PATH, data, recorded_at=now)
    res = kl.push_shallow(signer=signer, committed_at=now, message="chainspec-raw.json (verbatim genesis)")
    out(f"pushed the chainspec ({len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}) to {SPEC_PATH}: "
        f"{res.kind}; origin root now {getattr(res, 'origin_root', None)}")
    return res


def pull_spec(kl, to_file: str, *, out=print) -> str:
    """Copy chain/chainspec-raw.json out of the code book, byte for byte, for `recover-chain.sh --spec`."""
    data = _held_spec(kl)
    if data is None:
        raise Refused(f"the book holds no {SPEC_PATH}")
    _check_spec(data, f"the book's {SPEC_PATH}")
    os.makedirs(os.path.dirname(os.path.abspath(to_file)), exist_ok=True)
    with open(to_file, "wb") as f:
        f.write(data)
    out(f"pulled the chainspec ({len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}) into {to_file} "
        f"— replay with: recover-chain.sh --spec {to_file} --ranges <dir>")
    return to_file


# ── the sleep + wake records (the HOST data book's sleep/<genesis8>/…) ───────────────────────────────────

#: The inputs `file-sleep --spec` takes: `build_chain_sleep`'s arguments MINUS `final_block` + `channels`,
#: which come from `at-F.json` only (the skill's roots-at-F snippet). `ranges` is optional: absent, it is the
#: book's own finished ranges; given, it must be exactly those.
SLEEP_SPEC_KEYS = ("genesis", "ranges", "code_book", "key_custody", "tap", "slept_at")
SLEEP_SPEC_REQUIRED = ("genesis", "code_book", "key_custody", "tap", "slept_at")
#: The inputs `file-wake --spec` takes; `genesis` is optional (it is the sleep record's), and given must match.
WAKE_SPEC_KEYS = ("restored_head", "woke_at", "genesis")
WAKE_SPEC_REQUIRED = ("restored_head", "woke_at")


class ReadBackFailed(SystemExit):
    """The push LANDED, but reading the record back did not give it back: written, and not confirmed."""


def _load_json(path: str, what: str) -> dict:
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        raise Refused(f"{what} {path} is unreadable ({e})")
    if not isinstance(doc, dict):
        raise Refused(f"{what} {path} is not a JSON object")
    return doc


def check_spec_keys(spec: dict, allowed, required, what: str) -> None:
    problems = [f"{what}: unexpected key {k!r} (allowed: {', '.join(allowed)})" for k in sorted(spec)
                if k not in allowed]
    problems += [f"{what}: {k!r} is required" for k in required if k not in spec]
    if problems:
        raise Refused(problems)


def load_at_f(path: str) -> dict:
    """`at-F.json` exactly as the skill's roots-at-F snippet writes it: `final_block {number, hash}` and
    `channels [{channel, book_uuid, root_kuri}]` are what the sleep record takes from it."""
    at_f = _load_json(path, "at-F file")
    problems = []
    if not isinstance(at_f.get("final_block"), dict):
        problems.append(f"at-F file {path} has no final_block {{number, hash}}")
    if not isinstance(at_f.get("channels"), list):
        problems.append(f"at-F file {path} has no channels list")
    if problems:
        raise Refused(problems)
    return at_f


def _held(kl, path: str):
    """The bytes at `path` in the book, or None when it holds nothing there."""
    from content.navigate import NotInTree

    if not kl.root_kuri:
        return None
    try:
        return kl.read_shallow(path)
    except NotInTree:
        return None


def sleep_ranges(kl, final_block: dict, genesis: str, given=None) -> list:
    """The `<from>-<to>.bin` names the sleep record lists, from the BOOK: its finished ranges must run
    1..F with no gap, every one from `genesis`, the last ending at at-F's F with `to_hash` = H(F) (the
    record's one edge is that range's .json). `given` (the spec's `ranges`), when present, must be the
    same set. A mismatch is refused: the record would name a chain state the book does not hold."""
    held, unfinished = book_ranges(kl, book_listing(kl))
    if unfinished:
        raise Refused([f"the book holds part of range {n} without its .json — inspect it first" for n in unfinished])
    if not held:
        raise Refused(f"the book holds no ranges under {BOOK_DIR}/ — push-ranges first (sleep step 4)")
    check_contiguous([(r.frm, r.to, r.name) for r in held.values()])
    problems = [f"the book's range {n} is from genesis {r.meta.get('genesis')!r}, the spec says {genesis!r}"
                for n, r in sorted(held.items()) if str(r.meta.get("genesis") or "").lower() != genesis]
    last = max(held.values(), key=lambda r: r.to)
    f_num, f_hash = final_block.get("number"), str(final_block.get("hash") or "").lower()
    if last.to != f_num:
        problems.append(f"the book's ranges end at block {last.to}, at-F.json's final block is {f_num}")
    elif str(last.meta.get("to_hash") or "").lower() != f_hash:
        problems.append(f"block {f_num}'s hash is {last.meta.get('to_hash')!r} in the book's range {last.name}, "
                        f"at-F.json says {final_block.get('hash')!r}")
    names = [f"{r.name}.bin" for r in sorted(held.values(), key=lambda r: r.frm)]
    if given is not None and sorted(given or ()) != names:
        problems.append(f"the spec's ranges {sorted(given or ())} are not the book's ranges {names}")
    if problems:
        raise Refused(problems)
    return names


def _validate(record: dict) -> None:
    """The record against its type (local first), BEFORE any stage — `kl.stage` writes through to origin,
    so a record it refused after the type doc was staged would leave an orphan blob behind."""
    import copy

    from content import chain_sleep as cs
    from content.schema import YObjValidationError, validate_yobj
    try:
        validate_yobj(copy.deepcopy(record), require_schema=True, strict=False, load=cs.type_loader())
    except YObjValidationError as e:
        raise Refused(f"the record does not validate against its type: {e}")


def file_record(kl, record: dict, type_doc: dict, *, signer, now: str, message: str, out=print):
    """Stage `type_doc` at `/.ytypes/<name>.ytype` ONLY if the book lacks it, then the record at its own
    `name` + `.yobj`, and land both in ONE `push_shallow`. Refuses (nothing written) when the record path
    is already held. Reads the record back. Returns `(path, PushResult)`."""
    from content.book_local_types import local_type_path

    path = f"/{record['name']}.yobj"  # ship-closure: optional (a name inside the book, not a file in this checkout)
    if _held(kl, path) is not None:
        raise Refused(f"the book already holds {path} — a record is never overwritten")
    _validate(record)
    tpath = local_type_path(type_doc["name"])
    held_type = _held(kl, tpath)
    if held_type is None:
        kl.stage(tpath, json.dumps(type_doc, indent=2, sort_keys=True).encode(), recorded_at=now)
        out(f"staged {tpath} (the book had no {type_doc['name']} type)")
    else:
        try:
            theirs = json.loads(held_type).get("$version")
        except (ValueError, AttributeError):
            theirs = None
        if theirs != type_doc.get("$version"):
            out(f"NOTE: the book's {tpath} is at $version {theirs!r}, this build's is "
                f"{type_doc.get('$version')!r}; the record validates against the book's copy")
    data = json.dumps(record, sort_keys=True).encode()
    kl.stage(path, data, recorded_at=now)
    res = kl.push_shallow(signer=signer, committed_at=now, message=message)
    root = getattr(res, "origin_root", None)
    out(f"filed {path}: {res.kind}; origin root now {root}")
    if res.kind not in ("fast_forward", "up_to_date", "merged"):
        return path, res
    back = _held(kl, path)
    try:
        got = json.loads(back) if back is not None else None
    except ValueError:
        got = None
    if not isinstance(got, dict) or any(got.get(k) != v for k, v in record.items()):
        raise ReadBackFailed(f"the push landed ({res.kind}, root {root}) but {path} did not read back as "
                             f"filed — investigate before relying on it")
    out(f"read back {path}: ok")
    return path, res


def file_sleep(kl, at_f: dict, spec: dict, *, signer, now: str, out=print):
    """The `chain_sleep` record (sleep step 8) into the HOST DATA book: built with `build_chain_sleep`
    from `at-F.json` (final block + channels) and the spec (the rest), ranges cross-checked against the
    book. Refuses a `Minimal` channel (the record leaf would not be an arikuri). Returns `(path, PushResult)`."""
    from content import chain_sleep as cs

    check_spec_keys(spec, SLEEP_SPEC_KEYS, SLEEP_SPEC_REQUIRED, "sleep spec")
    require_attested_leaves(kl)
    genesis = str(spec["genesis"]).lower()
    ranges = sleep_ranges(kl, at_f["final_block"], genesis, spec.get("ranges"))
    try:
        record = cs.build_chain_sleep(genesis=spec["genesis"], final_block=at_f["final_block"],
                                      channels=at_f["channels"], ranges=ranges, code_book=spec["code_book"],
                                      key_custody=spec["key_custody"], tap=spec["tap"],
                                      slept_at=spec["slept_at"])
    except ValueError as e:
        raise Refused(f"build_chain_sleep refused: {e}")
    return file_record(kl, record, cs.CHAIN_SLEEP_TYPE_DOC, signer=signer, now=now, out=out,
                       message=f"chain_sleep {genesis[:10]} at block {record['final_block']['number']}")


def file_wake(kl, sleep_record: str, spec: dict, *, signer, now: str, out=print):
    """The `chain_wake` record (wake step 7), next to the sleep record it woke from. The sleep record is
    read FROM THE BOOK at `sleep_record` and passed to `build_chain_wake(sleep=…)`, so the restored head
    must equal its final block. Returns `(path, PushResult)`."""
    from content import chain_sleep as cs

    check_spec_keys(spec, WAKE_SPEC_KEYS, WAKE_SPEC_REQUIRED, "wake spec")
    require_attested_leaves(kl)
    rel = sleep_record.lstrip("/")
    raw = _held(kl, f"/{rel}")
    if raw is None:
        raise Refused(f"the book holds no sleep record at /{rel}")
    try:
        sleep = json.loads(raw)
    except ValueError as e:
        raise Refused(f"the book's /{rel} is not JSON ({e})")
    try:
        record = cs.build_chain_wake(genesis=spec.get("genesis") or (sleep or {}).get("genesis"),
                                     restored_head=spec["restored_head"], sleep_record=rel,
                                     woke_at=spec["woke_at"], sleep=sleep)
    except ValueError as e:
        raise Refused(f"build_chain_wake refused: {e}")
    return file_record(kl, record, cs.CHAIN_WAKE_TYPE_DOC, signer=signer, now=now, out=out,
                       message=f"chain_wake {record['genesis'][:10]} at block {record['restored_head']['number']}")


# ── the transport (ops/file-request-kilai.py's, reused) ──────────────────────────────────────────────────

def _frk():
    spec = importlib.util.spec_from_file_location("file_request_kilai", os.path.join(_OPS, "file-request-kilai.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def open_book(args, dep_dir: str):
    """Bind the vault identity, build the shallow relay+gateway stacks exactly as `file-request-kilai.py`
    does, and shallow-clone the data book. Returns `(KilaiLocal, signer)`."""
    from content.kilai import KilaiLocal

    frk = _frk()
    ctx = vcli.bind(args, required=bool(args.deployment or args.identity))
    if ctx is not None:
        print(vcli.describe(ctx), file=sys.stderr)
    wiring = dict(vcli.env_from_context(ctx, os.environ) if ctx is not None else {})
    with frk.scoped_env(wiring):
        origin_stack, local_stack, key, signer = frk.build_stacks_from_env(dep_dir, args.book, args.channel)
    kl = KilaiLocal.clone(origin_book_uuid=args.book, origin_channel_id=args.channel,
                          origin_stack=origin_stack, local_stack=local_stack, key=key,
                          project_path=os.path.join(dep_dir, "clone-project.json"),
                          signer=signer, shallow=True)
    return kl, signer


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Keep an archive node's block ranges in a data book on a host "
                                             "chain (docs/chain-sleep-mode.md §2).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, helptext in (("push-ranges", "write new finished ranges into the DATA book (create-only)"),
                           ("pull-ranges", "copy the data book's ranges out, ready for recover-chain.sh --ranges"),
                           ("push-spec", "put chainspec-raw.json, verbatim, into the CODE book (create-only)"),
                           ("pull-spec", "copy the code book's chainspec-raw.json out, for recover-chain.sh --spec")):
        p = sub.add_parser(name, help=helptext)
        if name == "push-ranges":
            p.add_argument("src", help="a local dir or gs://…/blocks/ranges/")
        elif name == "pull-ranges":
            p.add_argument("--to", required=True, help="the directory to write the ranges into")
        elif name == "push-spec":
            p.add_argument("spec", help="the raw chainspec file (chainspec-raw.json)")
        else:
            p.add_argument("--to", required=True, help="the file to write the chainspec to")
        which = "code" if name.endswith("spec") else "data"
        p.add_argument("--book", required=True, help=f"the {which} book uuid on the host chain")
        p.add_argument("--channel", required=True, type=int, help=f"the {which} book's channel on the host chain")
        p.add_argument("--as", dest="dep_dir", default="",
                       help="the throwaway worktree dir (default: a fresh temp dir; nothing here is authoritative)")
        vcli.add_vault_args(p)
    for name, helptext in (("file-sleep", "file the chain_sleep record (+ its type, if the book lacks it) in the "
                                          "DATA book, in one push"),
                           ("file-wake", "file the chain_wake record next to its sleep record in the DATA book, "
                                         "in one push")):
        p = sub.add_parser(name, help=helptext)
        if name == "file-sleep":
            p.add_argument("--at-f", dest="at_f", required=True,
                           help="at-F.json, as the skill's roots-at-F snippet writes it (final_block + channels)")
            p.add_argument("--spec", required=True,
                           help="JSON: {genesis, code_book {book_uuid, commit}, key_custody [...], "
                                "tap {series, last_tap}, slept_at, ranges? (default: the book's)}")
        else:
            p.add_argument("--sleep-record", dest="sleep_record", required=True,
                           help="the sleep record's path in the book (sleep/<genesis8>/<YYYYMMDDTHHMMSSZ>.yobj)")
            p.add_argument("--spec", required=True,
                           help="JSON: {restored_head {number, hash}, woke_at, genesis? (default: the sleep's)}")
        p.add_argument("--book", required=True, help="the host DATA book uuid (the one holding chain/blocks/)")
        p.add_argument("--channel", required=True, type=int, help="the data book's channel on the host chain")
        p.add_argument("--as", dest="dep_dir", default="",
                       help="the throwaway worktree dir (default: a fresh temp dir; nothing here is authoritative)")
        vcli.add_vault_args(p)
    return ap


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)


def install_term_handler():
    """SIGTERM → `SystemExit(143)`, so `finally` blocks run. Only the main thread may install a handler.
    Returns a callable that puts the previous handler back (an in-process caller keeps its own)."""
    import signal
    import threading
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = signal.signal(signal.SIGTERM, _terminate)
    return lambda: signal.signal(signal.SIGTERM, previous)


def main(argv=None) -> int:
    """A run's worktree is THROWAWAY, and on the node it is large: its store caches a sealed copy of every
    blob the run wrote or read (the first range is the whole history; a pull is all of it). So a temp
    worktree this run made is removed when the run ends — refused, failed or landed. A `--as` dir is the
    caller's and is kept.

    "Ends" includes being TERMINATED. The node's hook runs this under `timeout`, whose TERM would otherwise
    kill Python by the default action — skipping every `finally`, so the worktree leaked in exactly the hang
    case. `install_term_handler` turns TERM into `SystemExit(143)`, which unwinds through the cleanup."""
    args = build_parser().parse_args(argv)
    restore = install_term_handler()
    own = not args.dep_dir
    dep_dir = args.dep_dir or tempfile.mkdtemp(prefix="chain-book-")
    try:
        os.makedirs(dep_dir, exist_ok=True)
        return _run(args, dep_dir)
    finally:
        if own:
            shutil.rmtree(dep_dir, ignore_errors=True)
        restore()


def _run(args, dep_dir: str) -> int:
    if args.cmd == "pull-ranges":
        kl, _signer = open_book(args, dep_dir)
        pull_ranges(kl, args.to)
        return 0
    if args.cmd == "pull-spec":
        kl, _signer = open_book(args, dep_dir)
        pull_spec(kl, args.to)
        return 0
    if args.cmd == "file-sleep":
        at_f, spec = load_at_f(args.at_f), _load_json(args.spec, "sleep spec")   # BEFORE the book is opened
        check_spec_keys(spec, SLEEP_SPEC_KEYS, SLEEP_SPEC_REQUIRED, "sleep spec")
        kl, signer = open_book(args, dep_dir)
        _path, res = file_sleep(kl, at_f, spec, signer=signer, now=_now())
        return 0 if res.kind in ("fast_forward", "up_to_date", "merged") else 1
    if args.cmd == "file-wake":
        spec = _load_json(args.spec, "wake spec")
        check_spec_keys(spec, WAKE_SPEC_KEYS, WAKE_SPEC_REQUIRED, "wake spec")
        kl, signer = open_book(args, dep_dir)
        _path, res = file_wake(kl, args.sleep_record, spec, signer=signer, now=_now())
        return 0 if res.kind in ("fast_forward", "up_to_date", "merged") else 1
    if args.cmd == "push-spec":
        with open(args.spec, "rb") as f:
            _check_spec(f.read(), args.spec)      # BEFORE the book is even opened
        kl, signer = open_book(args, dep_dir)
        res = push_spec(kl, args.spec, signer=signer, now=_now())
        return 0 if res is None or res.kind in ("fast_forward", "up_to_date") else 1

    tmp = None
    try:
        src = args.src
        if src.startswith("gs://"):
            tmp = tempfile.mkdtemp(prefix="chain-book-src-")
            src = fetch_gs(src, tmp)
        source, unfinished = scan_source(src)
        for n in unfinished:
            print(f"skipping unfinished range {n} (no .json)", file=sys.stderr)
        if not source:
            raise Refused(f"no finished ranges (.json) in {args.src}")
        genesis = verify_source(source)           # BEFORE any write — and before the book is even opened
        kl, signer = open_book(args, dep_dir)
        _new, _skipped, res = push_ranges(kl, source, genesis, signer=signer, now=_now())
        return 0 if res is None or res.kind in ("fast_forward", "up_to_date") else 1
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
