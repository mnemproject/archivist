#!/bin/bash
# Run ON an archive node. Exports the chain's block history to gs://<bucket>/blocks/ for recovery
# (with the GitHub genesis, see references/recovery.md) and for chain tapping onto disks
# (mnem-archivist docs/chain-tapping-plan.md §4.3).
#
# DEFAULT: append-only FINALIZED RANGES. Each run exports only the blocks after the last range, up to
# the finalized head, as
#     blocks/ranges/<from>-<to>.bin      (9-digit zero-padded heights, export-blocks --binary)
#     blocks/ranges/<from>-<to>.sha256   ("<hex>  <from>-<to>.bin")
#     blocks/ranges/<from>-<to>.json     {format, genesis, from, to, to_hash, sha256, bytes, exported_at}
# The .json goes up LAST and is the commit: a range without its .json is unfinished and readers
# ignore it. Every upload is create-only (ifGenerationMatch=0), so a range never changes once written.
# Readers (recover-chain.sh --ranges, the tap) replay ranges in order and check each by its hash.
#
# HOST_BOOK_PUSH (optional): a command run after a range's .json is uploaded, with the directory holding
# that range's three files appended as its last argument (ops/chain-book.py push-ranges, the host data
# book of docs/chain-sleep-mode.md §2). Unset: nothing changes. Its failure is reported and never fails
# the run (the range is already committed to the bucket; the node is already restarted).
# On a node, set it to /opt/mnem-host-push/host-push, installed from the operator's machine by
# install-host-pusher.sh (references/recovery.md, "Node-side host pusher"), which also installs THIS script
# as /opt/mnem-host-push/backup-blocks.sh. Root runs it, so run it from there (root:root), never from
# /opt/mnem: node.sh makes /opt/mnem `mnem:mnem`, and the chain-node user could replace a script there.
#
# FULL=1 also writes the old full dump (blocks/metarium-blocks-<ts>.bin + blocks/latest.bin);
# RANGES=0 FULL=1 writes only that.
#
# rocksdb is single-process, so the export briefly STOPS mnem-node; a trap restarts it whatever
# happens. On a single-node chain that pauses block production for the export (a range is short).
#   e.g. weekly (root's crontab):
#     0 3 * * 0 umask 077; MNEM_BUCKET=<bucket> /opt/mnem-host-push/backup-blocks.sh >> /var/log/mnem-backup.log 2>&1
#   (umask 077: the log is root's alone, 0600; install-host-pusher.sh creates it so.)
#
# PRIVATE WORK DIR. Root runs this. Every file it hashes, uploads or hands to HOST_BOOK_PUSH lives in a fresh
# `mktemp -d` dir under WORKDIR (default /tmp), mode 0711 and root's, so no other user can pre-create,
# replace or symlink a name in it. The node binary (run as the node user, NODE_USER, default mnem) writes its
# export into its own subdir `export/`; root then copies the export, READ AS THE NODE USER, into a root-owned
# 0600 file and hashes and ships only that copy. The dir is removed on every exit.
# The SA token goes to curl on stdin (`-K -`), never in argv.
set -euo pipefail
umask 077
BUCKET="${MNEM_BUCKET:?set MNEM_BUCKET to your GCS artifacts bucket}"
SPEC="${SPEC:-/opt/mnem/chainspec-raw.json}"
BASE="${BASE:-/var/lib/mnem}"
NODE_BIN="${NODE_BIN:-/opt/mnem/metarium-node}"
SERVICE="${SERVICE:-mnem-node}"
RPC_URL="${RPC_URL:-http://127.0.0.1:9944}"
METADATA_URL="${METADATA_URL:-http://metadata.google.internal/computeMetadata/v1/instance}"
GCS_API="${GCS_API:-https://storage.googleapis.com}"
RANGES="${RANGES:-1}"
FULL="${FULL:-0}"
WORKDIR="${WORKDIR:-/tmp}"
NODE_USER="${NODE_USER:-mnem}"
TS=$(date -u +%Y%m%dT%H%M%SZ)
command -v python3 >/dev/null || { echo "python3 is needed (JSON from the RPC and GCS)"; exit 1; }

# One run at a time: two overlapping runs would both start after the same last range and commit
# overlapping ranges, and a second export would fight the first for the node's database.
LOCK="${LOCK:-/run/mnem-backup-blocks.lock}"
LOCKDIR=""
if command -v flock >/dev/null; then
  exec 9>"$LOCK"
  flock -n 9 || { echo "$(date -u) another backup-blocks run holds $LOCK; exiting"; exit 0; }
else
  mkdir "$LOCK.d" 2>/dev/null || { echo "$(date -u) another backup-blocks run holds $LOCK.d; exiting"; exit 0; }
  LOCKDIR="$LOCK.d"
fi

md(){ curl -sf -H "Metadata-Flavor: Google" "${METADATA_URL}/$1"; }
new_token(){
  TOKEN="$(md service-accounts/default/token | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')"
  [ -n "$TOKEN" ] || { echo "no SA token"; exit 1; }
}
new_token
bearer(){ printf 'header = "Authorization: Bearer %s"\n' "$TOKEN"; }   # for `curl -K -`: never in argv

rpc(){ # rpc <method> [<json params>] -> the JSON-encoded result
  curl -fsS -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"$1\",\"params\":${2:-[]}}" "$RPC_URL" |
    python3 -c 'import json,sys; r=json.load(sys.stdin); print(json.dumps(r["result"])) if r.get("result") is not None else sys.exit("rpc error: %s" % r.get("error"))'
}
unq(){ python3 -c 'import json,sys; print(json.loads(sys.stdin.read()))'; }

up(){ # up <local file> <object-name> <content-type> — CREATE-ONLY: an existing object is never replaced.
      # Streams the file (-T): the first range is the whole history and may not fit in memory.
  local code
  code=$(bearer | curl -sS -K - -o /dev/null -w '%{http_code}' -X POST \
    -H "Content-Type: $3" -T "$1" \
    "${GCS_API}/upload/storage/v1/b/${BUCKET}/o?uploadType=media&ifGenerationMatch=0&name=$2")
  case "$code" in
    200) ;;
    412) echo "$2 already exists (an earlier run stopped before its .json); check it, delete the" \
              "range's .bin/.sha256, and run again"; return 1;;
    *) echo "upload of $2 failed (HTTP $code)"; return 1;;
  esac
}
up_replace(){ # the full dump's moving pointer only
  bearer | curl -fsS -K - -X POST -H "Content-Type: application/octet-stream" \
    -T "$1" "${GCS_API}/upload/storage/v1/b/${BUCKET}/o?uploadType=media&name=$2" >/dev/null
}

sha256_of(){ if command -v sha256sum >/dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

STOPPED=0
restart(){
  if [ "$STOPPED" = 1 ]; then
    STOPPED=0
    if ! sudo systemctl start "$SERVICE"; then
      echo "$(date -u) FAILED to restart $SERVICE — THE NODE IS DOWN; start it by hand"; exit 1
    fi
  fi
}
WORK=""
cleanup(){ restart; [ -z "$WORK" ] || rm -rf -- "$WORK"; [ -z "$LOCKDIR" ] || rmdir "$LOCKDIR" 2>/dev/null || true; }
trap cleanup EXIT
# the private work dir: unpredictable, root's, 0711 (the node user may pass through to export/, list nothing)
WORK="$(mktemp -d "${WORKDIR%/}/mnem-backup.XXXXXXXX")"
chmod 0711 "$WORK"
EXPORT="$WORK/export"
mkdir -m 0700 "$EXPORT"
chown "$NODE_USER" "$EXPORT"
export_blocks(){ # export_blocks <root-owned out> <from> [<to>] — the node user exports, root keeps a copy
  local tmp
  tmp="$EXPORT/$(basename "$1")"
  sudo systemctl stop "$SERVICE"; STOPPED=1
  if [ -n "${3:-}" ]; then
    sudo -u "$NODE_USER" "$NODE_BIN" export-blocks --chain "$SPEC" --base-path "$BASE" --binary --from "$2" --to "$3" "$tmp"
  else
    sudo -u "$NODE_USER" "$NODE_BIN" export-blocks --chain "$SPEC" --base-path "$BASE" --binary --from "$2" "$tmp"
  fi
  restart
  # read AS THE NODE USER (so a planted symlink reaches nothing that user cannot already read), written by
  # root into a fresh 0600 file in root's dir: what is hashed and shipped is this copy, which no one else can
  # touch. Through a pipe: the node user's process gets only the pipe, never root's write fd on the copy.
  sudo -u "$NODE_USER" cat -- "$tmp" | cat > "$1"
  rm -f -- "$tmp"
}

if [ "$RANGES" = 1 ]; then
  # what is final, read BEFORE the node stops
  GENESIS=$(rpc chain_getBlockHash '[0]' | unq)
  FIN_HASH=$(rpc chain_getFinalizedHead | unq)
  TO=$(rpc chain_getHeader "[\"$FIN_HASH\"]" | python3 -c 'import json,sys; print(int(json.load(sys.stdin)["number"],16))')
  # where the last finished range ended (finished = its .json exists), following every listing page
  LAST=0; LAST_NAME=""; PAGE=""
  while :; do
    RESP=$(bearer | curl -fsS -K - \
      "${GCS_API}/storage/v1/b/${BUCKET}/o?prefix=blocks/ranges/&fields=items(name),nextPageToken${PAGE:+&pageToken=$PAGE}")
    read -r LAST LAST_NAME < <(printf '%s' "$RESP" | python3 -c '
import json, re, sys
last, name = int(sys.argv[1]), sys.argv[2]
for i in json.load(sys.stdin).get("items", []):
    m = re.search(r"/(\d{9})-(\d{9})\.json$", i["name"])
    if m and int(m.group(2)) > last:
        last, name = int(m.group(2)), i["name"]
print(last, name)' "$LAST" "${LAST_NAME:-}")
    [[ "$LAST" =~ ^[0-9]+$ ]] || { echo "could not read the range listing; refusing"; exit 1; }
    PAGE=$(printf '%s' "$RESP" | python3 -c '
import json, sys, urllib.parse
print(urllib.parse.quote(json.load(sys.stdin).get("nextPageToken", ""), safe=""))')
    [ -n "$PAGE" ] || break
  done
  if [ "$LAST" -gt 0 ]; then
    # the history already in the bucket must be THIS chain's, up to the same block
    ENC=$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$LAST_NAME")
    PREV=$(bearer | curl -fsS -K - "${GCS_API}/storage/v1/b/${BUCKET}/o/${ENC}?alt=media")
    WANT_HASH=$(rpc chain_getBlockHash "[$LAST]" | unq)
    printf '%s' "$PREV" | python3 -c '
import json, sys
m = json.load(sys.stdin)
g, h = sys.argv[1], sys.argv[2]
if m.get("genesis") != g:
    sys.exit("the last range in the bucket is from genesis %s, not this chain (%s); refusing" % (m.get("genesis"), g))
if m.get("to_hash") != h:
    sys.exit("block %d in the bucket is %s but the chain says %s; refusing" % (m["to"], m.get("to_hash"), h))' \
      "$GENESIS" "$WANT_HASH"
  fi
  FROM=$((LAST + 1))
  if [ "$FROM" -gt "$TO" ]; then
    echo "$(date -u) no new finalized blocks (last range ends at $LAST, finalized $TO)"
  else
    TO_HASH=$(rpc chain_getBlockHash "[$TO]" | unq)
    NAME=$(printf '%09d-%09d' "$FROM" "$TO")
    OUT="${WORK}/${NAME}.bin"
    echo "$(date -u) exporting finalized blocks $FROM..$TO"
    export_blocks "$OUT" "$FROM" "$TO"
    new_token                      # a long first export can outlive the token read at the start
    SUM=$(sha256_of "$OUT"); BYTES=$(wc -c < "$OUT" | tr -d ' ')
    printf '%s  %s.bin\n' "$SUM" "$NAME" > "${WORK}/${NAME}.sha256"
    python3 - "$GENESIS" "$FROM" "$TO" "$TO_HASH" "$SUM" "$BYTES" "$TS" > "${WORK}/${NAME}.json" <<'EOF'
import json, sys
g, f, t, h, s, b, ts = sys.argv[1:]
print(json.dumps({"format": "mnem-blocks-range/1", "genesis": g, "from": int(f), "to": int(t),
                  "to_hash": h, "sha256": s, "bytes": int(b), "exported_at": ts}, sort_keys=True))
EOF
    up "$OUT" "blocks/ranges/${NAME}.bin" application/octet-stream
    up "${WORK}/${NAME}.sha256" "blocks/ranges/${NAME}.sha256" text/plain
    up "${WORK}/${NAME}.json" "blocks/ranges/${NAME}.json" application/json   # last: the commit
    echo "uploaded range $NAME ($BYTES bytes) -> gs://${BUCKET}/blocks/ranges/"
    if [ -n "${HOST_BOOK_PUSH:-}" ]; then
      # the second sink (docs/chain-sleep-mode.md §2): the committed range, alone in its own directory,
      # appended to the command — HOST_BOOK_PUSH=/opt/mnem-host-push/host-push (install-host-pusher.sh). BEST-EFFORT:
      # the bucket already holds the range, the node is already back up, and a failed push is caught up
      # later from the bucket.
      #
      # TIME-LIMITED (HOST_BOOK_PUSH_TIMEOUT seconds, default 3600): the run holds the backup lock, so a
      # hung push would make every later cron run exit 0 on "another run holds the lock" — the BUCKET
      # backups would stop because the secondary sink hung. On timeout the code is 124 (GNU timeout).
      # The hook runs with the lock's fd 9 CLOSED, so nothing it leaves behind can keep holding the lock.
      # Every step here is guarded: under `set -e` an unguarded mkdir/mv failure would fail the run.
      RDIR="${WORK}/${NAME}.range"            # inside root's private dir: nobody else can pre-create it
      HOOK_RC=0
      HOOK_LIMITED=0
      KILL_AFTER="${HOST_BOOK_PUSH_KILL_AFTER:-30}"
      if ! { mkdir -m 0700 "$RDIR" && mv "$OUT" "${WORK}/${NAME}.sha256" "${WORK}/${NAME}.json" "$RDIR/"; }; then
        HOOK_RC=setup
      else
        HOOK_TIMEOUT=()
        if command -v timeout >/dev/null; then
          HOOK_TIMEOUT=(timeout -k "$KILL_AFTER" "${HOST_BOOK_PUSH_TIMEOUT:-3600}"); HOOK_LIMITED=1
        elif command -v gtimeout >/dev/null; then
          HOOK_TIMEOUT=(gtimeout -k "$KILL_AFTER" "${HOST_BOOK_PUSH_TIMEOUT:-3600}"); HOOK_LIMITED=1
        else
          echo "$(date -u) WARNING: no timeout/gtimeout on this host; the host book push runs WITHOUT a time limit"
        fi
        ${HOOK_TIMEOUT[@]+"${HOOK_TIMEOUT[@]}"} bash -c "$HOST_BOOK_PUSH \"\$@\"" host-book-push "$RDIR" 9>&- || HOOK_RC=$?
      fi
      if [ "$HOOK_RC" = 0 ]; then
        echo "$(date -u) pushed range $NAME to the host book"
      else
        # 124: TERM at the limit; 137: the hook ignored TERM and `timeout -k` KILLed it KILL_AFTER s later
        # (GNU timeout then KILLs its own group too, so the shell sees 137). 137 is a timeout only when a
        # limit was in force; otherwise it is some other KILL (the OOM killer) and is reported as the code.
        case "$HOOK_RC" in
          124) HOOK_RC="124, timed out after ${HOST_BOOK_PUSH_TIMEOUT:-3600}s" ;;
          137) if [ "$HOOK_LIMITED" = 1 ]; then
                 HOOK_RC="137, timed out after ${HOST_BOOK_PUSH_TIMEOUT:-3600}s and killed ${KILL_AFTER}s later when it ignored TERM"
               fi ;;
        esac
        echo "$(date -u) WARNING: the host book push of range $NAME failed (exit $HOOK_RC); the range is in the" \
             "bucket — push it later with: chain-book.py push-ranges gs://${BUCKET}/blocks/ranges/ ..."
      fi
      rm -rf "$RDIR" || true
    fi
    rm -f "$OUT" "${WORK}/${NAME}.sha256" "${WORK}/${NAME}.json"
  fi
fi

if [ "$FULL" = 1 ]; then
  OUT="${WORK}/metarium-blocks-${TS}.bin"
  echo "$(date -u) exporting the full history"
  export_blocks "$OUT" 1
  up "$OUT" "blocks/metarium-blocks-${TS}.bin" application/octet-stream   # timestamped history snapshot
  up_replace "$OUT" "blocks/latest.bin"                                     # convenience pointer
  echo "uploaded $(du -h "$OUT" | cut -f1) -> gs://${BUCKET}/blocks/{latest.bin,metarium-blocks-${TS}.bin}"
  rm -f "$OUT"
fi
