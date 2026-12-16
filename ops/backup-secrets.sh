#!/usr/bin/env bash
# arann secrets backup — snapshot the UNRECOVERABLE custody material of a custodian deployment to a
# LOCAL, NON-iCLOUD folder. A lost key (chain sudo, custodian scribe, a book content key, an app runtime
# key) is unrecoverable — this is the disaster-recovery copy. Small (keys + config + GCP secret values),
# so it runs nightly with rotation.
#
#   what it captures     : the off-cloud KEYS dir, the key vault ($MNEM_VAULT), the OPERATOR vault
#                          ($MNEM_OPERATOR_VAULT — the identity plane: per-seat join keys, relay tokens,
#                          content keyrings), the deployment's keyring + capability keys + tokens +
#                          config (deployment.json/watchlist/runners), and every GCP Secret Manager value.
#   what it does NOT      : bulky/recoverable state — content bytes (in GCS), logs, venvs, the git repo
#                          (on GitHub), the chain DB (on GCP). Those are backed elsewhere by design.
#
#   usage: DEST=~/mnem-backups ROOT=~/.mnem-archivist/mnem-archives \
#          KEYS_DIR=~/Projects/mnemchain/keys PROJECT=mnemchain RETAIN=14 ops/backup-secrets.sh
#
# ⚠️ DEST MUST NOT be under an iCloud-synced path (~/Desktop or ~/Documents when Desktop&Documents sync is
#    on) — plaintext keys would then leave the machine for iCloud. The script REFUSES a synced dest.
set -uo pipefail

DEST="${DEST:-$HOME/mnem-backups}"
ROOT="${ROOT:-$HOME/.mnem-archivist/mnem-archives}"
KEYS_DIR="${KEYS_DIR:-$HOME/Projects/mnemchain/keys}"
VAULT="${MNEM_VAULT:-$HOME/mnem}"
# The OPERATOR vault — a DIFFERENT tree from $MNEM_VAULT (which is the flat key-custody vault): the
# operator identity plane, deployment → identity → keys/join-keys.json + relay.token + content-keyring.json.
# Its keys/ files are as unrecoverable as any other (the seed signs as you; the enc-private decrypts every
# delivered content key), so it belongs in the same nightly snapshot. See docs/operator-vault-design.md.
OPVAULT="${MNEM_OPERATOR_VAULT:-$HOME/.mnem-vault}"
PROJECT="${PROJECT:-mnemchain}"
RETAIN="${RETAIN:-14}"
DEPLOYMENT="$(basename "$ROOT")"
_SELF="$(cd "$(dirname "$0")" && pwd)"    # ops/ dir — for the completeness gate below

# --- safety: refuse an iCloud-synced destination -------------------------------------------------------
case "$DEST" in
  "$HOME/Desktop"/*|"$HOME/Desktop"|"$HOME/Documents"/*|"$HOME/Documents"|*"/Mobile Documents/"*|*"/com~apple~CloudDocs/"*)
    if [ -e "$HOME/Library/Mobile Documents/com~apple~CloudDocs/Desktop" ]; then
      echo "REFUSING: DEST '$DEST' is under an iCloud-synced path — plaintext keys must not sync to iCloud." >&2
      echo "  Use a non-synced folder (e.g. \$HOME/mnem-backups) or a '.nosync' folder." >&2
      exit 2
    fi ;;
esac

STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="$DEST/$DEPLOYMENT/$STAMP"
mkdir -p "$OUT/keys" "$OUT/deployment" "$OUT/vault" "$OUT/operator-vault" "$OUT/gcp-secrets" \
  || { echo "cannot create $OUT" >&2; exit 1; }
chmod 700 "$DEST" "$DEST/$DEPLOYMENT" "$OUT" 2>/dev/null
VAULT_NOTE="vault: $VAULT"
OPVAULT_NOTE="operator vault: $OPVAULT"

# --- 1. off-cloud keys ---------------------------------------------------------------------------------
if [ -d "$KEYS_DIR" ]; then cp -p "$KEYS_DIR"/* "$OUT/keys/" 2>/dev/null; fi

# --- 1b. the VAULT root ($MNEM_VAULT|~/mnem) — the canonical key home, mirrored whole -------------------
# Preserve the <who>/<deployment>/ subtree structure (cp -R of the tree). The vault IS where every minted
# key auto-persists; leaving it out (the eval-1 gap) meant the backup missed the one authoritative home.
if [ -d "$VAULT" ]; then
  ( cd "$VAULT" && find . -type f -print0 | while IFS= read -r -d '' rel; do
      mkdir -p "$OUT/vault/$(dirname "$rel")"
      cp -p "$VAULT/$rel" "$OUT/vault/$rel" 2>/dev/null
    done )
  VAULT_NOTE="vault: $VAULT  ($(find "$VAULT" -type f 2>/dev/null | wc -l | tr -d ' ') file(s))"
else
  rmdir "$OUT/vault" 2>/dev/null || true    # nothing to hold; drop the empty dir
  VAULT_NOTE="vault: absent ($VAULT does not exist)"
fi

# --- 1c. the OPERATOR vault root ($MNEM_OPERATOR_VAULT|~/.mnem-vault) — mirrored whole ------------------
# Same tree-preserving copy as 1b: the structure IS the identity plane (deployments/<dep>/identities/
# <label>--<addr8>/keys/…), so a flat copy would lose which key belongs to which seat — the exact
# multi-identity collapse the operator vault exists to fix. VAULT.md rides along harmlessly (it is a
# regenerated render, not a record).
if [ -d "$OPVAULT" ]; then
  ( cd "$OPVAULT" && find . -type f -print0 | while IFS= read -r -d '' rel; do
      # a MACHINE identity's KEYS have no backup by design (it is retired with the machine): not copied.
      # Only keys/ is skipped, and only when identity.json's top-level "kind" field says machine.
      case "$rel" in ./deployments/*/identities/*/keys/*)
        _idd="$(printf '%s' "$rel" | cut -d/ -f1-5)"
        if python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("kind")=="machine" else 1)' \
             "$OPVAULT/$_idd/identity.json" 2>/dev/null; then continue; fi ;;
      esac
      mkdir -p "$OUT/operator-vault/$(dirname "$rel")"
      cp -p "$OPVAULT/$rel" "$OUT/operator-vault/$rel" 2>/dev/null
    done )
  # COUNT WHAT LANDED, not what was there to copy. A note sourced from the live tree reads identical
  # whether every file copied or none did, which is the manifest asserting a completeness it never checked.
  # (The gate below is the real proof; this line must at least not contradict it.)
  _src_n="$(find "$OPVAULT" -type f 2>/dev/null | wc -l | tr -d ' ')"
  _got_n="$(find "$OUT/operator-vault" -type f 2>/dev/null | wc -l | tr -d ' ')"
  OPVAULT_NOTE="operator vault: $OPVAULT  ($_got_n of $_src_n file(s) copied)"
  [ "$_got_n" = "$_src_n" ] || echo "  ! operator vault: copied $_got_n of $_src_n files" >&2
else
  rmdir "$OUT/operator-vault" 2>/dev/null || true    # nothing to hold; drop the empty dir
  OPVAULT_NOTE="operator vault: absent ($OPVAULT does not exist)"
fi

# --- 2. deployment keyring + capability keys + tokens + config -----------------------------------------
for f in keyring.json cloud-capability.key intake-custodian-token deployment.json watchlist.json \
         run-processor.sh run-watcher.sh routes.json; do
  [ -f "$ROOT/$f" ] && cp -p "$ROOT/$f" "$OUT/deployment/" 2>/dev/null
done
# self-identifying keyrings too (P1 of the session-identity plan gates generic names at write time, so
# live keyrings migrate to <deployment>-keyring.json — back up whichever form exists)
for f in "$ROOT"/*-keyring.json; do
  [ -f "$f" ] && cp -p "$f" "$OUT/deployment/" 2>/dev/null
done

# --- 3. every GCP Secret Manager value (the cloud copies) ----------------------------------------------
if command -v gcloud >/dev/null 2>&1; then
  for s in $(gcloud secrets list --project "$PROJECT" --format="value(name)" 2>/dev/null); do
    gcloud secrets versions access latest --secret="$s" --project "$PROJECT" > "$OUT/gcp-secrets/$s" 2>/dev/null \
      && echo "  gcp-secret $s" || echo "  gcp-secret $s FAILED" >&2
  done
fi

# --- lock down + manifest ------------------------------------------------------------------------------
find "$OUT" -type f -exec chmod 600 {} \; ; find "$OUT" -type d -exec chmod 700 {} \;
{
  echo "mnem-archives custody backup"
  echo "deployment: $DEPLOYMENT"
  echo "created:    $STAMP  ($(date -u +%Y-%m-%dT%H:%M:%SZ) UTC)"
  echo "host:       $(hostname)"
  echo "sources:    keys=$KEYS_DIR  deployment=$ROOT  gcp-project=$PROJECT"
  echo "$VAULT_NOTE"
  echo "$OPVAULT_NOTE"
  echo
  echo "sha256:"
  ( cd "$OUT" && find . -type f ! -name MANIFEST.txt -exec shasum -a 256 {} \; | sort )
} > "$OUT/MANIFEST.txt"
chmod 600 "$OUT/MANIFEST.txt"
ln -sfn "$OUT" "$DEST/$DEPLOYMENT/latest"

# --- rotation: keep the last RETAIN snapshots ----------------------------------------------------------
ls -1dt "$DEST/$DEPLOYMENT"/*/ 2>/dev/null | grep -vE '/latest/?$' | tail -n +$((RETAIN+1)) | while read -r old; do
  rm -rf "$old"
done

FILES=$(find "$OUT" -type f | wc -l | tr -d ' ')
echo "backed up $FILES files → $OUT  (retain last $RETAIN; 'latest' → this)"

# --- completeness GATE: a backup that misses a live key is a silent lie ---------------------------------
# verify-backup.py builds the SHOULD-list (vault + keyring books + off-cloud keys + deployment keyfiles)
# and diffs it against THIS fresh snapshot's manifest. Non-zero → the backup is INCOMPLETE and we exit loud
# so a wrapping cron/launchd job alarms rather than trusting a partial snapshot.
GATE="$_SELF/verify-backup.py"
if [ -f "$GATE" ]; then
  PY="${MNEM_PYTHON:-python3}"
  if MNEM_VAULT="$VAULT" MNEM_OPERATOR_VAULT="$OPVAULT" KEYS_DIR="$KEYS_DIR" \
     "$PY" "$GATE" --backup-root "$DEST/$DEPLOYMENT" --root "$ROOT"; then
    :
  else
    echo "BACKUP INCOMPLETE — verify-backup.py found live key material missing from $OUT (see above)." >&2
    exit 3
  fi
fi
