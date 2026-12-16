#!/usr/bin/env python3
"""verify-backup.py — the backup COMPLETENESS gate (closes eval-1 gap 3).

`backup-secrets.sh` hashes what it copied; nothing proves that what SHOULD have been copied actually was.
This is that proof. It builds the SHOULD-list of live key artifacts and diffs it against the NEWEST
snapshot's `MANIFEST.txt`:

  SHOULD-list sources (stack-light — no chain connection required for the core gate):
    (a) every file under the VAULT root ($MNEM_VAULT | ~/mnem), recursive — the canonical key home;
   (a2) the OPERATOR vault's per-identity secrets ($MNEM_OPERATOR_VAULT | ~/.mnem-vault,
        `deployments/*/identities/*/keys/**`) — a seat's seed + enc-private + delivered content keys, as
        unrecoverable as anything in (a) and, until this branch existed, outside the gate entirely;
    (b) the deployment keyring ($MNEM_KEYRING_PATH or <ROOT>/*-keyring.json) AND every book uuid its
        `keys` map holds (the books must stay re-derivable — we report the keyring book-count);
    (c) every file in $KEYS_DIR (the off-cloud chain keys; default matches backup-secrets.sh);
    (d) the deployment workspace keyfiles: cloud-capability.key, intake-custodian-token, deployment.json.

  Gate: every SHOULD file must appear in the newest snapshot's manifest (matched by the backup's own
  subtree layout — keys/, deployment/, vault/) AND the manifest sha256 must equal the CURRENT file's
  sha256. A stale backup of a since-rotated key FAILS (OK/STALE/MISSING per file). Exit 0 only if all OK.
    --allow-stale   downgrade STALE to a warning (a pre-rotation check, before you re-run the backup)
    --json          machine-readable output
    --chain-check --rpc <wss>   OPTIONAL: connect, enumerate books, and WARN (never fail) on any
                    custodian-metadata-bearing channel whose book uuid has no keyring key (the ch14 class —
                    historical lost mints, not a backup defect).

The pure parts (`parse_manifest`, `build_should_list`, `diff`) are importlib-imported by
tests/test_verify_backup_ops.py — no chain, no stack.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
from collections import Counter

# backup-secrets.sh defaults — kept in sync so the SHOULD-list resolves the same homes the backup reads.
_DEFAULT_KEYS_DIR = os.path.expanduser("~/Projects/mnemchain/keys")
_DEFAULT_ROOT = os.path.expanduser("~/.mnem-archivist/mnem-archives")
_DEFAULT_BACKUP_DEST = os.path.expanduser("~/mnem-backups")
_DEPLOYMENT_KEYFILES = ("cloud-capability.key", "intake-custodian-token", "deployment.json")


# ── pure core (unit-tested) ────────────────────────────────────────────────────────────────────────────

def vault_root() -> str:
    return os.path.abspath(os.path.expanduser(os.environ.get("MNEM_VAULT") or "~/mnem"))


def operator_vault_root() -> str:
    """The OPERATOR vault ($MNEM_OPERATOR_VAULT | ~/.mnem-vault) — a different tree from the key vault
    above (see content/operator_vault.py). Resolved here so the gate reads the same home
    `backup-secrets.sh` copies."""
    return os.path.abspath(os.path.expanduser(os.environ.get("MNEM_OPERATOR_VAULT") or "~/.mnem-vault"))


def _read_identity_json(path: str) -> dict:
    """identity.json as a dict, {} when unreadable (kind only: no key material is read here)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def operator_vault_secrets(operator_vault: str) -> list[str]:
    """Every UNRECOVERABLE file in the operator vault: `deployments/*/identities/*/keys/**`.

    ONLY `keys/`, deliberately. The rest of that tree — `whoami.yobj`, `books/`, `state/`, `VAULT.md` — is
    a cache, a projection or a render, all re-derivable from the custodian and all rewritten on every
    refresh; gating on them would turn "the operator refreshed this morning" into a nightly STALE failure
    and train the operator to ignore the alarm. What is NOT re-derivable is `join-keys.json` (the seed +
    the enc-private) and the delivered content keys in `content-keyring.json` — lose those and the seat is
    gone. A failed `cp` of one of them must fail the gate, which it could not while the SHOULD-list had no
    idea this tree existed."""
    out: list[str] = []
    idents = os.path.join(operator_vault, "deployments")
    if not os.path.isdir(idents):
        return out
    for dirpath, _dirs, files in os.walk(idents):
        parts = os.path.relpath(dirpath, idents).split(os.sep)
        # deployments/<dep>/identities/<ident>/keys[/…]
        if len(parts) < 4 or parts[1] != "identities" or parts[3] != "keys":
            continue
        # a MACHINE identity's key has no backup by design (retired with the machine): not an unrecoverable file
        rec = _read_identity_json(os.path.join(dirpath, os.pardir, "identity.json"))
        if rec.get("kind") == "machine":
            continue
        out.extend(os.path.join(dirpath, fn) for fn in sorted(files))
    return sorted(out)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_manifest(text: str) -> dict:
    """MANIFEST.txt sha lines (`<sha256>  ./<relpath>`, from `shasum -a 256 | sort`) → {relpath: sha256}.
    Relpaths keep the backup's subtree layout (keys/…, deployment/…, vault/…). Non-sha lines ignored."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split("  ./", 1)
        if len(parts) != 2:
            continue
        sha, rel = parts[0].strip(), parts[1].strip()
        if len(sha) == 64 and all(c in "0123456789abcdef" for c in sha):
            out[rel] = sha
    return out


def newest_snapshot(backup_root: str) -> str | None:
    """The most recent snapshot dir under <backup_root> (resolving `latest` if present, else newest stamp).
    Returns an absolute path or None."""
    latest = os.path.join(backup_root, "latest")
    if os.path.islink(latest) or os.path.isdir(latest):
        return os.path.realpath(latest)
    stamps = [d for d in glob.glob(os.path.join(backup_root, "*"))
              if os.path.isdir(d) and os.path.basename(d) != "latest"]
    if not stamps:
        return None
    return os.path.realpath(max(stamps, key=os.path.getmtime))


def keyring_books(keyring_path: str) -> list[str]:
    """The book uuids a keyring holds (its `keys` map). Empty if unreadable/absent."""
    try:
        with open(keyring_path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    keys = data.get("keys") if isinstance(data, dict) else None
    return sorted(keys.keys()) if isinstance(keys, dict) else []


def build_should_list(*, vault: str, keyring_path: str | None, keys_dir: str, root: str,
                      operator_vault: str | None = None) -> list[dict]:
    """The list of live key artifacts that MUST be in the newest backup. Each entry:
    {rel: <manifest-relpath>, src: <live absolute path>,
     kind: vault|operator-vault|keyring|keys|deployment}.
    `rel` uses the backup's subtree layout so it can be matched against a parsed manifest directly."""
    should: list[dict] = []

    # (a) vault subtree — mirrored under vault/<who>/<deployment>/…
    if os.path.isdir(vault):
        for dirpath, _dirs, files in os.walk(vault):
            for fn in files:
                src = os.path.join(dirpath, fn)
                rel = os.path.relpath(src, vault)
                should.append({"rel": f"vault/{rel}", "src": src, "kind": "vault"})

    # (a2) the OPERATOR vault's per-identity secrets — mirrored under operator-vault/deployments/…/keys/…
    if operator_vault:
        for src in operator_vault_secrets(operator_vault):
            rel = os.path.relpath(src, operator_vault)
            should.append({"rel": f"operator-vault/{rel}", "src": src, "kind": "operator-vault"})

    # (b) the deployment keyring — backed up under deployment/<basename>
    if keyring_path and os.path.isfile(keyring_path):
        should.append({"rel": f"deployment/{os.path.basename(keyring_path)}",
                       "src": keyring_path, "kind": "keyring"})

    # (c) off-cloud chain keys — backed up under keys/<basename>
    if os.path.isdir(keys_dir):
        for fn in sorted(os.listdir(keys_dir)):
            src = os.path.join(keys_dir, fn)
            if os.path.isfile(src):
                should.append({"rel": f"keys/{fn}", "src": src, "kind": "keys"})

    # (d) deployment workspace keyfiles — backed up under deployment/<name>
    for fn in _DEPLOYMENT_KEYFILES:
        src = os.path.join(root, fn)
        if os.path.isfile(src):
            should.append({"rel": f"deployment/{fn}", "src": src, "kind": "deployment"})

    return should


def diff(should: list[dict], manifest: dict) -> list[dict]:
    """Diff the SHOULD-list against a parsed manifest. Per entry adds a `status`:
      OK      — present in the manifest AND the manifest sha == the CURRENT file's sha
      STALE   — present but the sha differs (the live file was rotated since this backup — re-run backup)
      MISSING — absent from the manifest entirely (the backup never captured it)
    Match is by relpath first, falling back to basename (tolerates a manifest that stored a flat name) —
    EXCEPT for `operator-vault` entries, where the fallback is disabled because every identity holds a
    `keys/join-keys.json` and a basename match would answer one seat's missing seed with a sibling's, and
    except for any basename that is AMBIGUOUS: one that names more than one file on either side.

    The ambiguity rule is what makes the operator-vault exclusion a special case of a general one, and the
    key vault needs it just as much. `$MNEM_VAULT` puts the deployment in the DIRECTORY
    (`joiner/<archive>/…`) while `artifact_naming` only makes the FILENAME self-identifying, so a seat that
    was re-joined or rotated leaves several `joiner/<archive>.<disposition>/<same>-join-keys.json`. Answer a
    missing live one with a retired sibling's hash and the gate says STALE — "re-run the backup" — for a key
    the backup never held, and `--allow-stale` then passes it outright. Only an exact relpath can tell which
    file a snapshot actually holds; a name that repeats cannot."""
    by_base: dict[str, str | None] = {}       # None ⇒ ambiguous in the manifest: no fallback for that name
    for rel, sha in manifest.items():
        base = os.path.basename(rel)
        by_base[base] = None if base in by_base else sha
    # Ambiguous on the SHOULD side too, and for the same reason: deleting one of two same-named files from
    # the manifest is exactly what leaves its basename looking unique THERE.
    should_bases = Counter(os.path.basename(e["rel"]) for e in should)
    results = []
    for e in should:
        want = manifest.get(e["rel"])
        if want is None and e.get("kind") != "operator-vault":
            # NOT for operator-vault entries: every identity has a `keys/join-keys.json`, so a basename
            # fallback would answer a MISSING seat's seed with a SIBLING seat's hash. The backup writes
            # that subtree with full relpaths, so an exact match is always available when the file is there.
            base = os.path.basename(e["rel"])
            want = by_base.get(base) if should_bases[base] == 1 else None
        if want is None:
            status = "MISSING"
        else:
            try:
                status = "OK" if sha256_file(e["src"]) == want else "STALE"
            except OSError:
                status = "MISSING"
        results.append({**e, "status": status})
    return results


# ── chain cross-check (optional, WARN-only) ──────────────────────────────────────────────────────────

def chain_gaps(rpc: str, keyring_path: str | None) -> list[str]:
    """Book uuids of custodian-metadata-bearing channels with NO keyring key (the ch14 class). WARN-only —
    these are historical lost mints, not backup defects, so they never fail the gate. Best-effort: any
    connect/query error returns []."""
    held = set(keyring_books(keyring_path)) if keyring_path else set()
    gaps: list[str] = []
    try:
        _repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sys.path.insert(0, os.path.join(_repo, "services", "mnembook"))
        from mnembook.client import MnemBook  # type: ignore
        mb = MnemBook(rpc)
        books = mb.books_snapshot()            # {book_uuid: channel_id}
        channels = mb.channels_snapshot()      # {channel_id: {... functional_metadata ...}}
        for book_uuid, channel_id in books.items():
            meta = (channels.get(channel_id) or {})
            if meta.get("functional_metadata") and book_uuid not in held:
                gaps.append(book_uuid)
    except Exception:  # noqa: BLE001 — a chain cross-check must never break the offline gate
        return []
    return sorted(gaps)


# ── driver ───────────────────────────────────────────────────────────────────────────────────────────

def _resolve_keyring(root: str) -> str | None:
    env = os.environ.get("MNEM_KEYRING_PATH")
    if env and os.path.isfile(env):
        return env
    hits = sorted(glob.glob(os.path.join(root, "*-keyring.json")))
    return hits[0] if hits else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="verify a backup snapshot is COMPLETE against live key artifacts")
    ap.add_argument("--backup-root", default=os.path.join(os.environ.get("DEST", _DEFAULT_BACKUP_DEST),
                                                          os.path.basename(os.environ.get("ROOT", _DEFAULT_ROOT))),
                    help="the <DEST>/<deployment> dir holding snapshots (default: from DEST/ROOT env)")
    ap.add_argument("--root", default=os.environ.get("ROOT", _DEFAULT_ROOT),
                    help="the deployment workspace root")
    ap.add_argument("--keys-dir", default=os.environ.get("KEYS_DIR", _DEFAULT_KEYS_DIR))
    ap.add_argument("--allow-stale", action="store_true", help="downgrade STALE to a warning (pre-rotation check)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--chain-check", action="store_true", help="also WARN on keyless custodian channels")
    ap.add_argument("--rpc", default=os.environ.get("MNEM_RPC"), help="wss RPC for --chain-check")
    args = ap.parse_args(argv)

    vault = vault_root()
    opvault = operator_vault_root()
    keyring_path = _resolve_keyring(args.root)
    snap = newest_snapshot(args.backup_root)

    result = {"backup_root": args.backup_root, "snapshot": snap, "vault": vault,
              "operator_vault": opvault,
              "keyring": keyring_path, "keyring_books": len(keyring_books(keyring_path)) if keyring_path else 0}

    if snap is None:
        result["error"] = f"no snapshot found under {args.backup_root}"
        _emit(result, args); return 2

    with open(os.path.join(snap, "MANIFEST.txt")) as f:
        manifest = parse_manifest(f.read())
    should = build_should_list(vault=vault, keyring_path=keyring_path, keys_dir=args.keys_dir,
                               root=args.root, operator_vault=opvault)
    entries = diff(should, manifest)

    counts = {"OK": 0, "STALE": 0, "MISSING": 0}
    for e in entries:
        counts[e["status"]] += 1
    result["counts"] = counts
    result["entries"] = entries

    warnings = []
    if args.chain_check and args.rpc:
        gaps = chain_gaps(args.rpc, keyring_path)
        if gaps:
            warnings.append(f"{len(gaps)} custodian channel(s) with no keyring key (historical): {gaps}")
        result["chain_gaps"] = gaps

    bad_stale = counts["STALE"] > 0 and not args.allow_stale
    ok = counts["MISSING"] == 0 and not bad_stale
    result["warnings"] = warnings
    result["ok"] = ok
    _emit(result, args)
    return 0 if ok else 1


def _emit(result: dict, args) -> None:
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    if result.get("error"):
        print(f"ERROR: {result['error']}", file=sys.stderr); return
    print(f"snapshot : {result['snapshot']}")
    print(f"vault    : {result['vault']}")
    print(f"op-vault : {result.get('operator_vault')}")
    print(f"keyring  : {result['keyring']}  ({result['keyring_books']} book key(s))")
    print()
    for e in result["entries"]:
        mark = {"OK": "  ok  ", "STALE": " STALE", "MISSING": "MISSING"}[e["status"]]
        print(f"  [{mark}] {e['kind']:<14} {e['rel']}")
    c = result["counts"]
    print(f"\n  {c['OK']} OK, {c['STALE']} STALE, {c['MISSING']} MISSING")
    for w in result.get("warnings", []):
        print(f"  WARNING: {w}", file=sys.stderr)
    if result["ok"]:
        print("\nBACKUP COMPLETE — every live key artifact is in the newest snapshot.")
    else:
        print("\nBACKUP INCOMPLETE — re-run ops/backup-secrets.sh (a live key is missing or stale).",
              file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
