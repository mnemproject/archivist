#!/usr/bin/env bash
# Start a deployment's serving layer — the index (lookup-path + read-ACL) and the media server (sealed-
# bytes gateway). Reusable replacement for the per-deployment hand-rolled start script.
#
# Reads a deployment dir laid out as:  <DEP>/store  <DEP>/index.db  <DEP>/capability.key (hex)  <DEP>/logs
# Ports: PREFER the canonical :8067 (index) + :8066 (media); if a port is already in use (e.g. the
# propertyBook desktop app is running), auto-dodge to the next free port and report it. Override either
# with INDEX_PORT / MEDIA_PORT (an explicit value is still auto-dodged if busy).
#
#   DEP_DIR=~/.mnem-archivist/<name> [INDEX_PORT=8067] [MEDIA_PORT=8066] [RPC=ws://127.0.0.1:9944] \
#     [MEDIA_BIN=…/mnem-media-server] ops/start-serving.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEP="${DEP_DIR:?set DEP_DIR to the deployment dir (with store/ index.db capability.key logs/)}"
STORE="$DEP/store"; DB="$DEP/index.db"; LOGS="$DEP/logs"; mkdir -p "$LOGS"
CAP="$(tr -d '[:space:]' < "$DEP/capability.key")"            # hex, shared by index + media
RPC="${RPC:-ws://127.0.0.1:9944}"
MEDIA_BIN="${MEDIA_BIN:-$ROOT/vendor/mnem-media-server/target/release/mnem-media-server}"

# is something LISTENING on a localhost port? (portable bash: a refused connect = free)
_in_use() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null && { exec 3>&- 3<&-; return 0; }; return 1; }
# prefer $1; if busy, scan upward for the first free port. $2 = human label for the report.
pick_port() {
  local p="$1" label="$2" tries=0
  while _in_use "$p"; do
    tries=$((tries + 1)); [ "$tries" -gt 50 ] && { echo "no free port near $1 for $label" >&2; exit 1; }
    echo "  :$p busy — dodging ($label)" >&2; p=$((p + 1))
  done
  [ "$p" != "$1" ] && echo "  $label -> :$p (canonical :$1 was in use)" >&2
  printf '%s' "$p"
}
IDX_PORT="$(pick_port "${INDEX_PORT:-8067}" index)"          # try canonical :8067 first
MS_PORT="$(pick_port "${MEDIA_PORT:-8066}" media)"          # try canonical :8066 first

[ -x "$ROOT/services/index/.venv/bin/python" ] || { echo "run ops/setup.sh first (index .venv missing)"; exit 1; }
[ -x "$MEDIA_BIN" ] || { echo "media binary not built: $MEDIA_BIN (cargo build it)"; exit 1; }

# index — index.runtime.main() reads these env vars (see services/index/index/runtime.py).
# Its venv (from ops/setup.sh) lacks the local `mnembook` package, which runtime.main() imports lazily
# for the read-ACL (`from mnembook.client import connect`). mnembook is pure-Python and its only runtime
# dep (substrate-interface) is already in the index venv via the `live` extra — so putting services/mnembook
# on PYTHONPATH is enough, matching the sys.path idiom the ops/*.py live scripts use. (content is NOT needed:
# the index never imports it.)
( cd "$ROOT/services/index" && \
  PYTHONPATH="$ROOT/services/mnembook${PYTHONPATH:+:$PYTHONPATH}" \
  INDEX_DB_PATH="$DB" INDEX_CAPABILITY_KEY="$CAP" INDEX_CHAIN_RPC="$RPC" INDEX_PORT="$IDX_PORT" \
    ./.venv/bin/python -m index.runtime > "$LOGS/index.log" 2>&1 & )
echo "index  starting on :$IDX_PORT  (log: $LOGS/index.log)"

# media server — the vendored Rust gateway
MS_CAPABILITY_KEY="$CAP" MS_STORE_ROOT="$STORE" MS_DURABLE_ROOT="$STORE" MS_PORT="$MS_PORT" \
  "$MEDIA_BIN" > "$LOGS/media.log" 2>&1 &
echo "media  starting on :$MS_PORT  (log: $LOGS/media.log)"
echo "serving layer up on index :$IDX_PORT + media :$MS_PORT — browse with ops/book.py."
