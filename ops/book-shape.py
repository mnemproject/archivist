#!/usr/bin/env python3
"""Book SHAPE audit + upgrade planner — is a book's folder/shard shape current?

THE PROBLEM THIS EXISTS FOR. `inventoryBook.taxonomy.json` declares the ORIGINAL 7 inventory
folders, but `services/physical/physical/*.py` files into ~26 folders (held_domains,
domain_mappings, cloudrun, applications, members, requests, …). `inventory.folder_for()` /
`shard_path()` delegate to the taxonomy, so anything the taxonomy does not declare is invisible
to `assets_by_folder()`, the census, and `validate_inventory_book` — a book can hold records its
own tooling cannot see. This tool makes that drift VISIBLE and produces the upgrade plan, instead
of each deployment discovering it by hand.

SYSTEMATIC BY CONSTRUCTION — three derivations, no hand-maintained lists:
  * the CODE's folder set   ← scraped from the `*_FOLDER = "..."` constants in `physical`
  * the TAXONOMY's folder set ← the bundled taxonomy snapshot
  * a BOOK's actual shape   ← the real leaf paths of that book
So it stays true as the code evolves; a new folder constant shows up in the next run.

Shard classification is NOT re-implemented: it delegates to `content.shard_audit`
(YFF families — UUID/hash prefix vs time buckets), the same checker the commit audit uses.

  # a book's paths come from the keyless projection walk (no chain writes, no decryption):
  ops/sync-index-projection.py compute --book-uuid <uuid> --channel <n> --out /tmp/book.json

  ops/book-shape.py audit   --proj /tmp/book.json            # shape + shard compliance + drift
  ops/book-shape.py compare --proj /tmp/target.json --reference /tmp/mnembyte.json
  ops/book-shape.py emit-taxonomy --proj /tmp/ref.json [--version 2.0.0]   # the declaration to review
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _s in ("content", "physical"):
    _p = os.path.join(_HERE, "..", "services", _s)
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from content import shard_audit  # noqa: E402
from content.taxonomy import load_taxonomy  # noqa: E402

_PHYSICAL = os.path.join(_HERE, "..", "services", "physical", "physical")
_FOLDER_CONST = re.compile(r'^[A-Z_]*FOLDER[A-Z_]*\s*=\s*"([a-z_]+)"', re.M)


def code_folders() -> dict:
    """{folder: [modules that declare it]} — scraped from the physical package's folder constants.
    The CODE is the ground truth for what gets written; a hand-list would rot."""
    out: dict = {}
    for fn in sorted(os.listdir(_PHYSICAL)):
        if not fn.endswith(".py"):
            continue
        with open(os.path.join(_PHYSICAL, fn), encoding="utf-8") as f:  # ship-closure: optional (lists the physical package folder, which ships; the file names are discovered)
            for folder in _FOLDER_CONST.findall(f.read()):
                out.setdefault(folder, []).append(fn)
    return out


def _raw_record_folders(book_type: str) -> list:
    """`record_folders` straight from the bundled snapshot. The Taxonomy object does not surface the
    key (it predates 1.1.0), and this tool must not report a declared folder as undeclared just
    because the loader has no accessor for it yet. Absent key / older taxonomy -> []."""
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in glob.glob(os.path.join(here, "..", "services", "content", "content", "taxonomies",  # ship-closure: optional (a glob over the shipped taxonomy folder; no match is handled)
                                       f"{book_type}.taxonomy.json")):
        try:
            with open(cand, encoding="utf-8") as f:
                return list(json.load(f).get("record_folders") or [])
        except (OSError, ValueError):
            return []
    return []


def taxonomy_folders(book_type: str = "inventoryBook") -> tuple:
    """(version, folder names) from the BUNDLED taxonomy snapshot. Reads the Taxonomy object's own
    `.folders`/`.version` — an earlier draft guessed a `.raw` attribute that does not exist and so
    reported "0 folders declared", which made every folder look undeclared. A shape auditor that
    silently reports an empty baseline is worse than none: it manufactures drift."""
    tx = load_taxonomy(book_type)
    folders = list(getattr(tx, "folders", []) or [])
    names = [f["name"] if isinstance(f, dict) else str(f) for f in folders]
    # inventoryBook 1.1.0 declares the governance/app/domain/stream folders in a SEPARATE
    # `record_folders` list, because `folders` is load-bearing (physical.inventory.FOLDERS derives
    # from it and means "the seven" to assets_by_folder and the FOLDER_TIER assert). Both lists are
    # DECLARED, so the audit must read both — counting only `folders` would report every record
    # folder as undeclared and re-create the false drift this tool exists to eliminate.
    names += [f["name"] if isinstance(f, dict) else str(f)
              for f in (getattr(tx, "record_folders", None) or _raw_record_folders(book_type))]
    if not names:
        raise SystemExit(f"taxonomy {book_type!r} reported NO folders — refusing to audit against an "
                         "empty baseline (every folder would falsely read as undeclared)")
    declared_shard = {}
    for f in list(getattr(tx, "folders", []) or []) + list(_raw_record_folders(book_type)):
        if isinstance(f, dict) and f.get("name"):
            declared_shard[f["name"]] = f.get("shard")
    return getattr(tx, "version", "?"), names, declared_shard


def book_shape(leaves) -> dict:
    """{folder: {leaves, shard_styles}} from a book's record leaves — the SAME set `leaves_only`
    returns. It used to filter to `.yobj` here while `leaves_only` accepted four suffixes: two
    definitions of "leaf" ten lines apart, so a folder of `.md` records (conversations/) never
    appeared in the shape table NOR in the undeclared-folder alarm."""
    shape: dict = {}
    for p in leaves:
        segs = [s for s in str(p).split("/") if s]
        if not segs:
            continue
        folder = segs[0]
        ent = shape.setdefault(folder, {"leaves": 0, "styles": set(), "sharded": False, "sample": str(p)})
        ent["leaves"] += 1
        cls = shard_audit.classify_path(str(p))
        ent["styles"].update(cls.get("shard_styles") or [])
        ent["sharded"] = bool(cls.get("sharded"))
    return shape


_LEAF_SUFFIXES = (".yobj", ".md", ".json", ".log", ".html")   # fallback only — see leaves_only()
# `/.ytypes/` is the book-local TYPE REGISTRY, a system namespace: flat by design and bounded by the
# number of types a book defines. Auditing it guarantees a violation on every real book (20+ flat
# `.ytype` leaves), which is an alarm that means nothing.
_SYSTEM_FOLDERS = ("/.ytypes",)


def _load_paths(proj_path: str):
    with open(os.path.expanduser(proj_path), encoding="utf-8") as f:
        return json.load(f)


def leaves_only(proj) -> list:
    """The book's RECORD LEAVES.

    Taken from the projection's `sizes` map, which `content.index_refresh.full_projection_entries`
    populates for leaves ONLY — so folder nodes are excluded BY CONSTRUCTION and no real leaf is
    missed, whatever its extension. The earlier suffix guess was wrong in both directions: it counted
    `.ytype` system leaves (a guaranteed false violation) and dropped `.log`/`.html`/media leaves —
    and dropping leaves can only make a folder look BETTER, because `audit_paths` derives
    `flat_growing` from `leaf_count > 1`. A read-only auditor whose errors are all false NEGATIVES on
    the one metric it exists to measure is worse than none.

    Falls back to the suffix heuristic only for an older projection with no `sizes`.
    """
    paths = list(proj.get("paths") or proj.get("Paths") or [])
    sizes = proj.get("sizes")
    leaves = list(sizes) if sizes else [p for p in paths if str(p).endswith(_LEAF_SUFFIXES)]
    return [p for p in leaves if not str(p).startswith(_SYSTEM_FOLDERS)]


def cmd_audit(args) -> int:
    proj = _load_paths(args.proj)
    paths = list(proj.get("paths") or [])
    leaves = leaves_only(proj)
    shape = book_shape(leaves)
    tx_version, declared, declared_shard = taxonomy_folders(args.book_type)
    code = code_folders()

    print(f"book paths: {len(paths)}   record leaves: {len(leaves)}   folders with leaves: {len(shape)}")
    print(f"taxonomy '{args.book_type}' $version {tx_version} declares {len(declared)} folders")
    print(f"code declares {len(code)} folder constants\n")
    print(f"{'folder':<24} {'leaves':>6}  {'declared':<9} {'shard style'}")
    undeclared = []
    for folder in sorted(shape):
        d = folder in declared
        if not d:
            undeclared.append(folder)
        styles = ",".join(sorted(s for s in shape[folder]["styles"] if s)) or "FLAT"
        print(f"{folder:<24} {shape[folder]['leaves']:>6}  {'yes' if d else 'NO':<9} {styles}")

    # the audit proper — the same checker the commit path uses
    rep = shard_audit.audit_paths(leaves, checked_at=args.checked_at)
    # A folder the taxonomy declares `singleton` is flat BY DESIGN (a BOUNDED set, not a growing
    # folder). shard_audit has no notion of that, so it flags every one — which would make the
    # audit's default state on a perfectly healthy book "failing".
    viol = [v for v in (rep.get("violations") or [])
            if declared_shard.get(str(v.get("folder", "")).lstrip("/")) != "singleton"]
    by_design = len(rep.get("violations") or []) - len(viol)
    print(f"\nshard audit: {'PASS' if not viol else 'VIOLATIONS'}"
          + (f"  ({by_design} suppressed: declared singleton — flat by design)" if by_design else ""))
    for v in viol[:10]:
        print("   violation:", v)

    if undeclared:
        print(f"\n⚠ {len(undeclared)} folder(s) hold records but are NOT declared by the taxonomy —")
        print("  invisible to assets_by_folder()/census/validate_inventory_book:")
        print("   ", ", ".join(undeclared))
    code_only = sorted(set(code) - set(declared))
    if code_only:
        print(f"\n⚠ {len(code_only)} folder(s) the CODE writes but the taxonomy does not declare")
        print("  (the fleet-wide gap, whether or not this book uses them yet):")
        for f in code_only:
            print(f"    {f:<24} {', '.join(code[f])}")
    return 0 if (not undeclared and not viol) else 1


def cmd_compare(args) -> int:
    tgt = book_shape(leaves_only(_load_paths(args.proj)))
    ref = book_shape(leaves_only(_load_paths(args.reference)))
    print(f"{'folder':<24} {'reference':>9} {'target':>7}  verdict")
    for folder in sorted(set(ref) | set(tgt)):
        r, t = ref.get(folder, {}).get("leaves", 0), tgt.get(folder, {}).get("leaves", 0)
        verdict = "MISSING in target" if (r and not t) else ("target-only" if (t and not r) else "both")
        print(f"{folder:<24} {r:>9} {t:>7}  {verdict}")
    return 0


def cmd_emit_taxonomy(args) -> int:
    """Emit the folder declarations for a NEW taxonomy version, derived from a reference book's
    real shape + the code's folder constants. REVIEW BEFORE PUBLISHING — shard strategy and the
    ytype routing are design decisions; this is a starting draft, not an auto-merge."""
    shape = book_shape(leaves_only(_load_paths(args.proj))) if args.proj else {}
    code = code_folders()
    _, declared, _shards = taxonomy_folders(args.book_type)
    folders = []
    for name in sorted(set(code) | set(shape) | set(declared)):
        styles = sorted(s for s in shape.get(name, {}).get("styles", set()) if s)
        folders.append({
            "name": name,
            "shard": ("REVIEW:" + ",".join(styles)) if styles else "REVIEW:unobserved",
            "declared_by": code.get(name, []) or ["(taxonomy only)"],
            "observed_leaves": shape.get(name, {}).get("leaves", 0),
        })
    print(json.dumps({"$version": args.version, "bookType": args.book_type, "folders": folders}, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="audit / compare / plan a book's folder+shard shape")
    ap.add_argument("cmd", choices=("audit", "compare", "emit-taxonomy"))
    ap.add_argument("--proj", help="projection JSON from sync-index-projection.py compute")
    ap.add_argument("--reference", help="compare: the reference book's projection JSON")
    ap.add_argument("--book-type", default="inventoryBook")
    ap.add_argument("--version", default="2.0.0", help="emit-taxonomy: the version to draft")
    ap.add_argument("--checked-at", default="1970-01-01T00:00:00Z",
                    help="stamped into the audit report (deterministic; caller-supplied by design)")
    args = ap.parse_args()
    if args.cmd in ("audit",) and not args.proj:
        ap.error("audit needs --proj")
    if args.cmd == "compare" and not (args.proj and args.reference):
        ap.error("compare needs --proj and --reference")
    return {"audit": cmd_audit, "compare": cmd_compare, "emit-taxonomy": cmd_emit_taxonomy}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
