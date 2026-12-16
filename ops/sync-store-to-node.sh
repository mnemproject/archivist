#!/usr/bin/env bash
# Incrementally re-sync a deployment's CONTENT STORE to a cloud content node — the recurring durability
# sync that keeps the cloud REPLICA current as books grow.
#
# Why this exists (two real-run footguns it replaces):
#  - **Drift:** the inventory book grows on EVERY provisioning (a new node/service/storage/accession), so
#    its cloud replica silently falls behind (a run found 233 vs 255 blobs — the panel still said "2 copies"
#    while one was stale). Re-run this after `record_growth`/an ingest, or on a schedule, to keep it current.
#  - **macOS `tar` junk:** shipping a store with `tar` on macOS injects AppleDouble `._*` files (a run got
#    119 "blobs" instead of 30). **rsync is the right tool** — the store is content-addressed, so the copy
#    is additive + idempotent (NEVER `--delete`: a blob present on the replica but absent locally is a
#    legitimately-pruned/other-node blob, not garbage), and `._*`/`.DS_Store` are excluded belt-and-suspenders.
#
# This syncs the WHOLE store (all books' namespaces live in one content-addressed tree), so one run keeps
# the inventory AND every content book's replica current.
#
# Transport: rsync over ssh. For GCE, run `gcloud compute config-ssh` once (writes ~/.ssh/config), then pass
# the config-ssh host (or the node's external IP) as DEST_HOST.
#
#   DEP=~/.mnem-archivist/<name> DEST_HOST=user@34.87.66.95 ops/sync-store-to-node.sh
#   # or a config-ssh alias:  DEST_HOST=singapore-cloud.asia-southeast1-a.<project>
set -euo pipefail

DEP="${DEP:?set DEP to the deployment workspace, e.g. ~/.mnem-archivist/<name>}"
DEST_HOST="${DEST_HOST:?set DEST_HOST to the node ssh target (user@ip or a gcloud config-ssh host)}"
DEST_PATH="${DEST_PATH:-/opt/mnem-content/store}"
SRC="$DEP/store"
[ -d "$SRC" ] || { echo "no content store at $SRC" >&2; exit 1; }

echo "=== syncing $SRC/  ->  $DEST_HOST:$DEST_PATH/  (incremental, additive) ==="
# -a archive, -z compress, --partial resume big blobs; exclude macOS AppleDouble; NO --delete (additive CAS).
rsync -az --partial --human-readable \
  --exclude='._*' --exclude='.DS_Store' \
  ${RSYNC_RSH:+-e "$RSYNC_RSH"} \
  "$SRC/" "$DEST_HOST:$DEST_PATH/"

echo "=== done — replica re-synced. Verify with a fixity re-hash on the node if you want assurance. ==="
echo "  (the content store is content-addressed, so rsync is safe + idempotent; re-run anytime a book grows)"
