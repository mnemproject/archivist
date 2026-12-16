#!/usr/bin/env bash
# C5 — reboot survival for a LOCAL archive. Installs OS service units so the archivist's own services —
# the lookup-path INDEX and the sealed-byte MEDIA server — come back automatically after a reboot/crash,
# instead of an operator having to remember to relaunch them by hand.
#
#   - macOS  : per-user launchd agents in ~/Library/LaunchAgents (RunAtLoad + KeepAlive).
#   - Linux  : the cloud content node already has systemd units via ops/content-node-setup.sh; for a local
#              Linux box this writes the same two --user units (so no sudo / root needed).
#
# The CHAIN node is NOT installed here — its lifecycle belongs to metarium-chain-deployment (a local devnet
# node, or a remote RPC you just point at). This covers only the index + media server.
#
# Idempotent + non-destructive: it OVERWRITES its own unit files (they are fully generated, never
# hand-edited) but touches nothing else, and refuses to run with an empty $ROOT (no stray path operations).
#
# Usage (env-driven, mirroring content-node-setup.sh):
#   ROOT=~/.mnem-archivist/<name> \
#   INDEX_DB_PATH=$ROOT/index.db INDEX_PORT=8067 INDEX_CHAIN_RPC=ws://127.0.0.1:9944 \
#   INDEX_CAPABILITY_KEY=<hex> INDEX_BOOK_CHANNELS='<json>' \
#   MS_PORT=8066 MS_STORE_ROOT=$ROOT/store MS_CAPABILITY_KEY=<hex> MS_BIN=$ROOT/mnem-media-server \
#   ops/install-reboot-units.sh
set -euo pipefail

ROOT="${ROOT:?set ROOT to the deployment workspace, e.g. ~/.mnem-archivist/<name>}"
[ -n "$ROOT" ] && [ -d "$ROOT" ] || { echo "ROOT '$ROOT' is not an existing directory" >&2; exit 1; }
ROOT="$(cd "$ROOT" && pwd)"   # absolutize; also proves it exists

VENV_PY="${VENV_PY:-$ROOT/.venv/bin/python}"
INDEX_DB_PATH="${INDEX_DB_PATH:-$ROOT/index.db}"
INDEX_PORT="${INDEX_PORT:-8067}"
INDEX_CHAIN_RPC="${INDEX_CHAIN_RPC:-ws://127.0.0.1:9944}"
INDEX_CAPABILITY_KEY="${INDEX_CAPABILITY_KEY:-}"
INDEX_BOOK_CHANNELS="${INDEX_BOOK_CHANNELS:-}"
MS_BIN="${MS_BIN:-$ROOT/mnem-media-server}"
MS_PORT="${MS_PORT:-8066}"
MS_STORE_ROOT="${MS_STORE_ROOT:-$ROOT/store}"
# The store is a local disk here, so it IS durable: without MS_DURABLE_ROOT the accept routes refuse.
MS_DURABLE_ROOT="${MS_DURABLE_ROOT:-$MS_STORE_ROOT}"
MS_CAPABILITY_KEY="${MS_CAPABILITY_KEY:-}"
# Bake the ARCHIVE (deployment) name into the label so several archives on ONE machine get distinct,
# identifiable units instead of every one clobbering the same com.mnem.archivist.{index,media}. The name
# defaults to the deployment workspace basename ($ROOT is always ~/.mnem-archivist/<name>); sanitize any
# dot/space so the reverse-DNS label keeps a single trailing component (…​.<name>.index).
NAME="${NAME:-$(basename "$ROOT")}"
NAME="${NAME//[^A-Za-z0-9-]/-}"
LABEL_PREFIX="${LABEL_PREFIX:-com.mnem.archivist.$NAME}"

os="$(uname -s)"
case "$os" in
  Darwin) ;;
  Linux)  echo "Linux detected — for a cloud node use ops/content-node-setup.sh (system units).";;
  *) echo "unsupported OS '$os'" >&2; exit 1;;
esac

if [ "$os" = "Darwin" ]; then
  AGENTS="$HOME/Library/LaunchAgents"
  mkdir -p "$AGENTS"
  log_dir="$ROOT/logs"; mkdir -p "$log_dir"

  write_plist() {  # <label> <log-stem> <program-args-as-heredoc-on-stdin>
    local label="$1" stem="$2" plist="$AGENTS/$1.plist"
    cat > "$plist"
    echo "wrote $plist"
    # reload (bootout is fine if not loaded) so a re-run picks up changes
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$plist" 2>/dev/null \
      || launchctl load -w "$plist" 2>/dev/null || true
  }

  # --- index agent ---
  {
    cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL_PREFIX.index</string>
  <key>ProgramArguments</key><array>
    <string>$VENV_PY</string><string>-m</string><string>index.runtime</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key><dict>
    <key>INDEX_DB_PATH</key><string>$INDEX_DB_PATH</string>
    <key>INDEX_PORT</key><string>$INDEX_PORT</string>
    <key>INDEX_CHAIN_RPC</key><string>$INDEX_CHAIN_RPC</string>
    <key>INDEX_CAPABILITY_KEY</key><string>$INDEX_CAPABILITY_KEY</string>
    <key>INDEX_BOOK_CHANNELS</key><string>$INDEX_BOOK_CHANNELS</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$log_dir/index.out.log</string>
  <key>StandardErrorPath</key><string>$log_dir/index.err.log</string>
</dict></plist>
PLIST
  } | write_plist "$LABEL_PREFIX.index" index

  # --- media-server agent ---
  {
    cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL_PREFIX.media</string>
  <key>ProgramArguments</key><array><string>$MS_BIN</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key><dict>
    <key>MS_PORT</key><string>$MS_PORT</string>
    <key>MS_STORE_ROOT</key><string>$MS_STORE_ROOT</string>
    <key>MS_DURABLE_ROOT</key><string>$MS_DURABLE_ROOT</string>
    <key>MS_CAPABILITY_KEY</key><string>$MS_CAPABILITY_KEY</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$log_dir/media.out.log</string>
  <key>StandardErrorPath</key><string>$log_dir/media.err.log</string>
</dict></plist>
PLIST
  } | write_plist "$LABEL_PREFIX.media" media

  echo
  echo "Installed launchd agents: $LABEL_PREFIX.index, $LABEL_PREFIX.media"
  echo "  status : launchctl print gui/$(id -u)/$LABEL_PREFIX.media | grep state"
  echo "  stop   : launchctl bootout gui/$(id -u)/$LABEL_PREFIX.<index|media>"
  echo "  logs   : $log_dir/{index,media}.{out,err}.log"
fi
