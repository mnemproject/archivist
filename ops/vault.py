#!/usr/bin/env python3
"""The key vault — inspect and RELOCATE the operator's one structured home for persisted keys.

The vault (`content.vault`) is where every minted key is copied so code (and you) can find it
deterministically: `<$MNEM_VAULT|~/mnem>/<who>/<deployment>/<self-identifying-file>`. Its location is
resolved in ONE place — the `MNEM_VAULT` env var — so moving it to an external HDD is: migrate the bytes,
then point `MNEM_VAULT` at the new root.

  ops/vault.py path                         # print the resolved vault root
  ops/vault.py list                         # every key file in the vault (absolute paths)
  ops/vault.py migrate --to /Volumes/HDD/mnem            # COPY the whole tree to an external HDD
  ops/vault.py migrate --to /Volumes/HDD/mnem --move     # MOVE it (remove originals after copy)
  ops/vault.py backfill                     # DRY-RUN: table of legacy scattered keys -> their vault dests
  ops/vault.py backfill --apply             # copy those legacy keys INTO the vault (additive; never moves)
  ops/vault.py backfill --map <dir>=<deployment>   # tell it which deployment a ~/Desktop backup dir holds

After a successful `migrate`, set `MNEM_VAULT=/Volumes/HDD/mnem` (e.g. in your shell profile / the service
env) — that env change is the switch; `migrate` only moves the bytes.

`backfill` closes the adoption gap: the vault CODE ships wired for NEW keys (join/mint choke points), but
keys minted before that wiring still live scattered under `~/.mnem-archivist/<deployment>/` and the
`~/Desktop/*backup*` off-system copies. `backfill` discovers those, classifies secret material vs
operational state, derives each key's structured `who/deployment/purpose[/channel/book]` coordinates, and
(with `--apply`) COPIES it into the vault as an additional home — it never moves or deletes the original,
and it never reads or prints a secret's bytes (the copy happens inside `content.vault.deposit_file`). Always
eyeball the dry-run table first: desktop-derived deployment names are flagged, and anything it can't confidently
classify is listed UNCLASSIFIED and left untouched for you to place by hand. Deployments are discovered from
`~/.mnem-archivist/*/` at runtime, so the tool carries no machine-specific state; a ~/Desktop backup dir whose
name doesn't reveal its deployment is mapped with `--map <dir>=<deployment>`.
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))


def cmd_path(_args) -> int:
    from content.vault import vault_root
    print(vault_root())
    return 0


def cmd_list(_args) -> int:
    from content.vault import list_vault, vault_root
    files = list_vault()
    if not files:
        print(f"(vault is empty: {vault_root()})")
        return 0
    for p in files:
        print(p)
    print(f"\n{len(files)} key file(s) under {vault_root()}", file=sys.stderr)
    return 0


def cmd_migrate(args) -> int:
    from content.vault import migrate_vault, vault_root
    src = vault_root()
    moved = migrate_vault(args.to, move=args.move)
    verb = "moved" if args.move else "copied"
    for _src, dest in moved:
        print(dest)
    dest_root = os.path.abspath(os.path.expanduser(os.path.expandvars(args.to)))
    print(f"\n{verb} {len(moved)} key file(s): {src} -> {dest_root}", file=sys.stderr)
    print(f"NEXT: set MNEM_VAULT={dest_root} (shell profile / service env) so the code reads the new home.",
          file=sys.stderr)
    return 0


# ---- backfill: sweep legacy scattered keys into the structured vault (additive; copy, never move) ----

_LEGACY_ARCHIVIST = "~/.mnem-archivist"
_DESKTOP = "~/Desktop"
_DESKTOP_DIR_GLOBS = ("*backup*", "*key-backup*", "*-keys-*")

# operational / state / metadata files under a deployment dir that are NOT secret key material.
_SKIP_STEMS = frozenset({
    "deployment", "inventory", "registry", "founding", "watchlist", "agents", "panel-base",
    "loop-state", "join-response", "intake-receipt", "keyring-format", "key-backup-acks", "readme",
})
_SKIP_STEM_SUFFIXES = ("-cursor", "-pending", "-acks", "-receipt", "-response", "-format")
# file extensions that are never key material (logs, code, dbs) — excluded before the secret-token check
# so a log/script that merely mentions a secret word (e.g. `content-node.log`) is not mistaken for a key.
_NONKEY_EXTS = frozenset({"log", "py", "pyc", "sh", "md", "sqlite", "sqlite-shm", "sqlite-wal", "wal", "shm"})
# a file is secret-bearing if its slugged basename contains one of these tokens.
_SECRET_TOKENS = ("key", "keys", "secret", "keyring", "capability", "token", "cloudflare", "content", "runtime")

# A ~/Desktop backup dir doesn't reliably name the deployment its keys belong to. The operator supplies
# `<dir>=<deployment>` mappings via `backfill --map` (repeatable); any dir not mapped falls back to stripping
# a trailing -backup / -key-backups-<date> suffix, and is flagged desktop-derived in the table for review.
# bare purposes that read as vague -> a self-identifying one.
_PURPOSE_REMAP = {"content": "content-key", "cloud": "cloud-capability"}


def _slugp(s: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", str(s).lower())).strip("-")


def _known_deployments() -> list:
    """Deployment slugs, longest-first, so a filename that already leads with one is parsed by its
    LONGEST matching prefix (e.g. `foo-archives-testnet` before `foo-archives`)."""
    base = os.path.expanduser(_LEGACY_ARCHIVIST)
    deps = {"mnem-archives"}
    if os.path.isdir(base):
        deps |= {d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d))}
    return sorted(deps, key=len, reverse=True)


def _skip_reason(basename: str):
    if basename.startswith("."):
        return "hidden state file (not key material)"
    ext = basename.rsplit(".", 1)[1].lower() if "." in basename else ""
    if ext in _NONKEY_EXTS:
        return f"non-key file type (.{ext})"
    stem = basename.rsplit(".", 1)[0] if "." in basename else basename
    sl = _slugp(stem)
    if sl in _SKIP_STEMS or sl.endswith(_SKIP_STEM_SUFFIXES):
        return "operational/state file (not key material)"
    return None


def _looks_secret(basename: str) -> bool:
    toks = _slugp(basename).split("-")
    return any(t in toks for t in _SECRET_TOKENS)


def _who_for(text: str) -> str:
    t = _slugp(text)
    if re.search(r"chain-keys|validator|sudo", t):
        return "sudo"
    if "custodian" in t:
        return "custodian"
    if "triage-admin" in t:
        return "agent/triage-admin"
    if "triage-agent" in t:
        return "agent/triage-agent"
    return "operator"


def _parse_coords(path: str, deployments: list, desktop_map: dict = None) -> dict:
    """Recover a legacy key's structured vault coordinates. If the filename ALREADY leads with a known
    deployment (it followed the naming convention), parse deployment/channel/book/purpose straight from it;
    otherwise derive the deployment from the containing directory and treat the stem as the purpose.
    `desktop_map` ({backup-dir: deployment}) overrides the deployment for a ~/Desktop backup dir."""
    basename = os.path.basename(path)
    stem, ext = (basename.rsplit(".", 1) + ["bin"])[:2] if "." in basename else (basename, "bin")
    parent = os.path.basename(os.path.dirname(path))
    desktop = os.path.abspath(path).startswith(os.path.expanduser(_DESKTOP) + os.sep)
    sl_stem = _slugp(stem)

    dep, rest = None, sl_stem
    for d in deployments:
        ds = _slugp(d)
        if sl_stem == ds or sl_stem.startswith(ds + "-"):
            dep, rest = d, sl_stem[len(ds):].lstrip("-")
            break
    if dep is None:
        if desktop:
            dep = (desktop_map or {}).get(parent) or _slugp(
                re.sub(r"-(?:key-)?backups?(?:-[\d-]+)?$", "", parent))
        else:
            dep = parent
        rest = sl_stem
        ds = _slugp(dep)
        if rest.startswith(ds + "-"):
            rest = rest[len(ds):].lstrip("-")

    channel = None
    mch = re.search(r"(?:^|-)ch(\d+)(?:-|$)", rest)
    if mch:
        channel = int(mch.group(1))
        rest = (rest[:mch.start()] + "-" + rest[mch.end():]).strip("-")
    book8 = None
    mbk = re.search(r"(?:^|-)([0-9a-f]{8})(?:-|$)", rest)
    if mbk:
        book8 = mbk.group(1)
        rest = (rest[:mbk.start()] + "-" + rest[mbk.end():]).strip("-")

    purpose = _PURPOSE_REMAP.get(rest, rest) or "keyring"
    who = _who_for(f"{dep}-{purpose}-{basename}")
    return {"who": who, "deployment": dep, "purpose": purpose, "channel": channel,
            "book_uuid": book8, "ext": ext, "desktop": desktop}


def _gather_legacy(no_desktop: bool) -> list:
    files = []
    ar = os.path.expanduser(_LEGACY_ARCHIVIST)
    if os.path.isdir(ar):
        for dep in sorted(os.listdir(ar)):
            dpath = os.path.join(ar, dep)
            if os.path.isdir(dpath):
                files += [os.path.join(dpath, f) for f in sorted(os.listdir(dpath))
                          if os.path.isfile(os.path.join(dpath, f))]
    if not no_desktop:
        desk, seen = os.path.expanduser(_DESKTOP), set()
        for g in _DESKTOP_DIR_GLOBS:
            for dpath in sorted(glob.glob(os.path.join(desk, g))):
                if os.path.isdir(dpath) and dpath not in seen:
                    seen.add(dpath)
                    files += [os.path.join(dpath, f) for f in sorted(os.listdir(dpath))
                              if os.path.isfile(os.path.join(dpath, f))]
    return files


def cmd_backfill(args) -> int:
    from content.vault import deposit_file, vault_path, vault_root

    def tilde(p):
        return p.replace(os.path.expanduser("~"), "~")

    deployments = _known_deployments()
    desktop_map = {}
    for entry in (args.map or []):
        if "=" not in entry:
            print(f"ignoring --map {entry!r} (expected <dir>=<deployment>)", file=sys.stderr)
            continue
        k, val = entry.split("=", 1)
        desktop_map[k.strip()] = val.strip()

    plan, skipped, unclassified = [], [], []
    for fp in _gather_legacy(args.no_desktop):
        base = os.path.basename(fp)
        reason = _skip_reason(base)
        if reason:
            skipped.append((fp, reason))
        elif not _looks_secret(base):
            unclassified.append(fp)
        else:
            c = _parse_coords(fp, deployments, desktop_map)
            # NO `identity=` HERE, DELIBERATELY — and do not "fix" it. Backfill's whole job is to place
            # keys minted BEFORE the vault existed, at the flat archive-scoped path those keys were always
            # going to have. A legacy filename carries no identity to recover (that discriminator is
            # `<label>--<addr8>`, minted with the keypair), so any identity component here would be
            # invented, and inventing one would file the same legacy key under a folder no other tool
            # looks in. `vault_path(identity=None)` IS the pre-identity path, byte for byte.
            dest = vault_path(who=c["who"], deployment=c["deployment"], purpose=c["purpose"],
                              channel=c["channel"], book_uuid=c["book_uuid"], ext=c["ext"])
            plan.append((fp, dest, c))

    dest_seen = {}
    for _src, dest, _c in plan:
        dest_seen[dest] = dest_seen.get(dest, 0) + 1

    print(f"vault root: {vault_root()}")
    print(f"\n== PLAN: {len(plan)} secret file(s) -> vault (COPY; originals left in place as the 2nd home) ==")
    for src, dest, c in plan:
        flags = []
        if c["desktop"]:
            flags.append("desktop-derived-deployment")
        if dest_seen[dest] > 1:
            flags.append(f"shared-dest x{dest_seen[dest]} (same key; first copied, rest skipped)")
        fl = ("   [" + ", ".join(flags) + "]") if flags else ""
        print(f"  {tilde(src)}")
        print(f"      -> {tilde(dest)}{fl}")
    if unclassified:
        print(f"\n== UNCLASSIFIED: {len(unclassified)} file(s) — NOT copied, place by hand if they are keys ==")
        for fp in unclassified:
            print(f"  {tilde(fp)}")
    if skipped:
        print(f"\n== SKIPPED: {len(skipped)} operational/state file(s) ==")
        for fp, reason in skipped:
            print(f"  {tilde(fp)}  — {reason}")

    if not args.apply:
        print(f"\nDRY-RUN — nothing written. Re-run with --apply to copy the {len(plan)} planned file(s).")
        print("Eyeball the [desktop-derived-deployment] rows and the UNCLASSIFIED list before applying.")
        return 0

    done, dup = 0, 0
    written = set()
    for src, dest, c in plan:
        if dest in written:            # same-key duplicate (e.g. a Desktop backup of a live key) — first wins
            print(f"  skip dup {tilde(src)} (already vaulted this key)")
            dup += 1
            continue
        out = deposit_file(src, who=c["who"], deployment=c["deployment"], purpose=c["purpose"],
                           channel=c["channel"], book_uuid=c["book_uuid"], ext=c["ext"])  # flat: see above
        written.add(out)
        print(f"  vaulted {tilde(out)}")
        done += 1
    print(f"\ncopied {done} key file(s) ({dup} duplicate(s) skipped) into {vault_root()} — "
          f"originals untouched (still your 2nd home).", file=sys.stderr)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and relocate the mnem key vault.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("path", help="print the resolved vault root ($MNEM_VAULT or ~/mnem)").set_defaults(fn=cmd_path)
    sub.add_parser("list", help="list every key file in the vault").set_defaults(fn=cmd_list)
    m = sub.add_parser("migrate", help="relocate the whole vault to a new root (e.g. an external HDD)")
    m.add_argument("--to", required=True, help="destination root (e.g. /Volumes/HDD/mnem)")
    m.add_argument("--move", action="store_true", help="remove originals after copying (default: copy)")
    m.set_defaults(fn=cmd_migrate)
    b = sub.add_parser("backfill",
                       help="copy legacy scattered keys (~/.mnem-archivist, ~/Desktop backups) into the vault")
    b.add_argument("--apply", action="store_true", help="actually copy (default: dry-run table only)")
    b.add_argument("--no-desktop", action="store_true",
                   help="scan only ~/.mnem-archivist, skip the ~/Desktop backup dirs")
    b.add_argument("--map", action="append", metavar="DIR=DEPLOYMENT", default=[],
                   help="map a ~/Desktop backup dir to its deployment (repeatable); unmapped dirs fall "
                        "back to stripping a -backup/-key-backups-<date> suffix and are flagged for review")
    b.set_defaults(fn=cmd_backfill)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
