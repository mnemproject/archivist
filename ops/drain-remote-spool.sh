#!/usr/bin/env bash
# Drain a REMOTE ingest spool with LOCAL keys — the custodian-side half of the generic ingress
# (docs/generic-ingress-plan.md) when the index runs on a cloud node but the keys live here.
#
#   DEP=~/.mnem-archivist/<name> \
#   ops/drain-remote-spool.sh <gce-host> <project> <zone> <remote-spool> <book-uuid> <channel> [limit]
#
# Pull the remote pending/ envelopes down → drain into the book with ops/ingest.py (files + SIGNS
# locally — content keys + the signer NEVER leave this machine) → push the settled done/failed
# records back up (so the device's poll answers truthfully) → remove EXACTLY the settled envelopes
# from the remote pending/ (never a blanket --delete: an envelope that arrived mid-drain survives).
# Requires the deployment env (MNEM_RPC, MNEM_CONTENT_KEY_HEX, MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR,
# MNEM_INDEX_DB) already exported — this script moves files; ops/ingest.py owns the filing.
set -euo pipefail

HOST=$1; PROJECT=$2; ZONE=$3; REMOTE_SPOOL=$4; BOOK=$5; CHANNEL=$6; LIMIT=${7:-}
DEP=${DEP:?set DEP to the deployment workspace}
MIRROR="$DEP/remote-spool-mirror"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
GSSH=(gcloud compute ssh "$HOST" --project "$PROJECT" --zone "$ZONE" --command)
GSCP=(gcloud compute scp --project "$PROJECT" --zone "$ZONE")

mkdir -p "$MIRROR/pending" "$MIRROR/done" "$MIRROR/failed"

# 1 · pull pending down (envelopes + their byte dirs; additive, idempotent)
"${GSCP[@]}" --recurse "$HOST:$REMOTE_SPOOL/pending" "$MIRROR/" >/dev/null 2>&1 || true
PENDING=$(find "$MIRROR/pending" -name '*.json' 2>/dev/null | wc -l | tr -d ' ')
echo "pulled $PENDING pending envelope(s)" >&2
if [ "$PENDING" = "0" ]; then echo "nothing to drain" >&2; exit 0; fi

# 2 · drain locally (validates, files, signs — the operator's approved act)
"$DEP/.venv/bin/python" "$ROOT/ops/ingest.py" drain --book-uuid "$BOOK" --channel "$CHANNEL" \
    --spool "$MIRROR" ${LIMIT:+--limit "$LIMIT"} | tee "$MIRROR/.last-drain" || true

# 3 · push the settled records up, then clear from the remote pending/ ONLY what settled `done`.
# FAILED envelopes stay pending remotely — `process_pending` keeps their bytes precisely so a
# transient failure (RPC blip, weight error) is RETRYABLE by the next drain; clearing them would
# permanently destroy device-uploaded content. Their failed/<t>.json still rides up so the device's
# poll answers truthfully (status() reads done/ before failed/, so a later retry's success wins).
# LOUD on failure: a silent half-settle leaves the device's poll lying (drained here, "pending" there).
DONE_T=$(awk '$2=="done"{print $1}' "$MIRROR/.last-drain")
FAILED_T=$(awk '$2=="failed"{print $1}' "$MIRROR/.last-drain")
if [ -z "$DONE_T$FAILED_T" ]; then exit 0; fi
push() {  # push <dir> <tickets…>
    local d=$1; shift
    local files; files=$(for t in "$@"; do ls "$MIRROR/$d/$t.json" 2>/dev/null; done)
    if [ -n "$files" ]; then
        # shellcheck disable=SC2086
        "${GSCP[@]}" $files "$HOST:$REMOTE_SPOOL/$d/" \
            || { echo "PUSH FAILED for $d/ — remote poll is stale; re-run to retry" >&2; exit 1; }
    fi
}
# shellcheck disable=SC2086
push done $DONE_T
# shellcheck disable=SC2086
push failed $FAILED_T
if [ -n "$DONE_T" ]; then
    RM_CMD=""
    for t in $DONE_T; do
        RM_CMD+="rm -f $REMOTE_SPOOL/pending/*/$t.json; rm -rf $REMOTE_SPOOL/pending/*/$t.d; "
    done
    "${GSSH[@]}" "$RM_CMD" \
        || { echo "REMOTE CLEAR FAILED — settled envelopes remain pending remotely; re-run" >&2; exit 1; }
fi
# prune THIS RUN's pushed records from the mirror (the remote copy is the poll's truth) so done/ and
# failed/ don't grow unbounded across runs; a failed envelope's bytes live in the remote pending/.d
for t in $DONE_T $FAILED_T; do rm -f "$MIRROR/done/$t.json" "$MIRROR/failed/$t.json"; done
for t in $DONE_T; do rm -rf "$MIRROR"/pending/*/"$t".d; done
echo "done: $(echo "$DONE_T" | wc -w | tr -d ' ') cleared remotely · failed: $(echo "$FAILED_T" | wc -w | tr -d ' ') left pending for retry" >&2
