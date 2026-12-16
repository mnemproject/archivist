#!/usr/bin/env bash
# arann secrets RESTORE — bring a backup-secrets.sh snapshot back to its home locations. The read-side
# mirror of ops/backup-secrets.sh: it maps each subtree of a snapshot back to where the live system reads
# it (keys→KEYS_DIR, deployment→ROOT, vault→$MNEM_VAULT), verifies EVERY file against the snapshot's
# MANIFEST.txt sha256 BEFORE copying anything, and — because these are the UNRECOVERABLE custody assets —
# NEVER overwrites a live file silently (it side-copies the existing one first) and NEVER auto-pushes a
# GCP secret (those are PRINTED as re-mint commands for a human to run).
#
#   usage: DEST=~/mnem-backups ROOT=~/.mnem-archivist/mnem-archives KEYS_DIR=~/Projects/mnemchain/keys \
#          ops/restore-secrets.sh [--from <snapshot-dir>] [--apply]
#
#   --from <dir>   the snapshot to restore (default: <DEST>/<deployment>/latest — same resolution as backup)
#   --apply        actually copy (DEFAULT IS DRY-RUN: print the full file→destination map + manifest
#                  verification and exit 0 without touching anything)
#
# DRY-RUN is the default on purpose — you look at the mapping, confirm it's the machine + deployment you
# mean, THEN re-run with --apply. Manifest verification runs in BOTH modes: a snapshot that fails its own
# hashes aborts loud (exit 2) before any copy.
set -uo pipefail

DEST="${DEST:-$HOME/mnem-backups}"
ROOT="${ROOT:-$HOME/.mnem-archivist/mnem-archives}"
KEYS_DIR="${KEYS_DIR:-$HOME/Projects/mnemchain/keys}"
VAULT="${MNEM_VAULT:-$HOME/mnem}"
DEPLOYMENT="$(basename "$ROOT")"

FROM=""
APPLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --from) FROM="$2"; shift 2 ;;
    --apply) APPLY=1; shift ;;
    -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
[ -n "$FROM" ] || FROM="$DEST/$DEPLOYMENT/latest"
SNAP="$(cd "$FROM" 2>/dev/null && pwd)"   # resolve symlink (latest→snapshot) + normalize
[ -n "$SNAP" ] && [ -d "$SNAP" ] || { echo "no such snapshot: $FROM" >&2; exit 2; }
MAN="$SNAP/MANIFEST.txt"
[ -f "$MAN" ] || { echo "snapshot has no MANIFEST.txt: $SNAP" >&2; exit 2; }

STAMP="$(date +%Y%m%d-%H%M%S)"
echo "restore source : $SNAP"
echo "mode           : $([ "$APPLY" = 1 ] && echo APPLY || echo DRY-RUN)"
echo

# --- 1. verify EVERY file against the manifest sha256 BEFORE any copy -----------------------------------
# The manifest lines are `<sha256>  ./<relpath>` (shasum -a 256 output, sorted). A single mismatch means
# the snapshot is corrupt/tampered — we abort before writing anything to a live location.
echo "== manifest verification =="
MISMATCH=0
CHECKED=0
while IFS= read -r line; do
  case "$line" in
    [0-9a-f]*"  ./"*) : ;;      # a sha line
    *) continue ;;
  esac
  want="${line%% *}"
  rel="${line#*  ./}"
  f="$SNAP/$rel"
  if [ ! -f "$f" ]; then echo "  MISSING  $rel"; MISMATCH=1; continue; fi
  got="$(shasum -a 256 "$f" | awk '{print $1}')"
  CHECKED=$((CHECKED+1))
  if [ "$got" != "$want" ]; then echo "  MISMATCH $rel"; MISMATCH=1; fi
done < "$MAN"
echo "  verified $CHECKED file(s)"
if [ "$MISMATCH" != 0 ]; then
  echo "ABORT: snapshot failed manifest verification — refusing to restore corrupt custody material." >&2
  exit 2
fi
echo "  OK — every file matches the manifest."
echo

# --- 2. map each subtree back to its home + copy (or print) --------------------------------------------
# keys/ → $KEYS_DIR ; deployment/ → $ROOT ; vault/ → $VAULT ; gcp-secrets/ → PRINT re-mint commands only.
_restore_tree() {   # <snapshot-subdir> <live-dest-root> <label>
  local sub="$1" dest="$2" label="$3"
  [ -d "$SNAP/$sub" ] || return 0
  ( cd "$SNAP/$sub" && find . -type f -print0 ) | while IFS= read -r -d '' rel; do
    rel="${rel#./}"
    local src="$SNAP/$sub/$rel" tgt="$dest/$rel"
    echo "  [$label] $src"
    echo "        -> $tgt"
    if [ "$APPLY" = 1 ]; then
      mkdir -p "$(dirname "$tgt")"
      if [ -e "$tgt" ]; then
        cp -p "$tgt" "$tgt.pre-restore.$STAMP"     # never clobber a live file silently
        echo "        (existing backed up -> $tgt.pre-restore.$STAMP)"
      fi
      cp -p "$src" "$tgt"
      case "$label" in keys|deployment|vault) chmod 600 "$tgt" 2>/dev/null ;; esac
    fi
  done
}

echo "== restore map =="
_restore_tree keys       "$KEYS_DIR" keys
_restore_tree deployment "$ROOT"     deployment
_restore_tree vault      "$VAULT"    vault

# --- 3. GCP secrets — PRINT the re-mint commands, never auto-push --------------------------------------
if [ -d "$SNAP/gcp-secrets" ] && [ -n "$(ls -A "$SNAP/gcp-secrets" 2>/dev/null)" ]; then
  echo
  echo "== GCP secrets: run these by hand to re-mint (NEVER auto-pushed) =="
  ( cd "$SNAP/gcp-secrets" && for s in *; do
      [ -f "$s" ] || continue
      printf '  printf %%s "$(cat %q)" | gcloud secrets versions add %s --data-file=-\n' \
        "$SNAP/gcp-secrets/$s" "$s"
    done )
fi

echo
if [ "$APPLY" = 1 ]; then
  echo "restore APPLIED from $SNAP (existing files preserved as *.pre-restore.$STAMP; GCP secrets left to you)."
else
  echo "DRY-RUN only — nothing written. Re-run with --apply to restore the file mapping above."
fi
