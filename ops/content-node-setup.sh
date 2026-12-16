#!/usr/bin/env bash
# Runs ON a cloud VM. Builds the operator venv from the shipped mnem-* source and stands up the content
# node — the lookup-path INDEX + the MEDIA server — as systemd services. Invoked by ops/provision-content-node.sh
# (which ships the artifacts here first); you normally don't run it by hand.
#
# Inputs (env, set by the provisioner):
#   MS_CAPABILITY_KEY  hex, SHARED by index<->media (required)
#   MS_PORT            media server port            (default 8066, binds 127.0.0.1)
#   INDEX_PORT         index HTTP port              (default 8067, binds 127.0.0.1)
#   INDEX_BOOK_CHANNELS JSON {book: channel}        (default {})
#   CHAIN_RPC          the chain RPC (same VM)      (default ws://127.0.0.1:9944)
#   STAGE              staging dir holding: packages/<pkg>/ , mnem-media-server (linux bin), store/ , index.db
#   PACKAGES           space-separated venv packages (default: the archiving pipeline)
#   PYTHON             interpreter                  (default python3)
set -euo pipefail
: "${MS_CAPABILITY_KEY:?MS_CAPABILITY_KEY (hex, shared index<->media) required}"
STAGE="${STAGE:-$HOME/content-node}"
MS_PORT="${MS_PORT:-8066}"; INDEX_PORT="${INDEX_PORT:-8067}"
CHAIN_RPC="${CHAIN_RPC:-ws://127.0.0.1:9944}"
# NB: default in two steps, NOT `${INDEX_BOOK_CHANNELS:-{}}` — that inline `{}` default collides with the
# expansion's own closing brace and bash appends a stray `}` to a SET value ({"x":1} -> {"x":1}}), which then
# crashes index.runtime on json.loads. The empty-string default below has no brace to collide.
INDEX_BOOK_CHANNELS="${INDEX_BOOK_CHANNELS:-}"; [ -n "$INDEX_BOOK_CHANNELS" ] || INDEX_BOOK_CHANNELS='{}'
PACKAGES="${PACKAGES:-mnembook content index bootstrap physical principal-registry}"
ROOT=/opt/mnem-content
# The GENERIC INGRESS spool — DEFAULT-ON so the content node mounts POST /books/{book}/ingest. Without it the
# route 404s and NO remote member can file a request into a book they're seated on (the whole point of a
# request-book mailbox). Set to a dir → the surface mounts; the operator drains it (ops/ingest.py). Override
# INDEX_INGEST_SPOOL_DIR to relocate, or set it empty to deliberately run an ingest-less node.
INDEX_INGEST_SPOOL_DIR="${INDEX_INGEST_SPOOL_DIR-$ROOT/ingest-spool}"
ME="$(whoami)"

echo "=== content-node-setup: venv + index(:$INDEX_PORT) + media(:$MS_PORT) ==="
sudo apt-get update -y
sudo apt-get install -y python3-venv python3-dev build-essential

# Pick a Python >= 3.11 (mnem's floor). The stock VM python3 is often 3.10 (the run hit exactly this), so
# honor $PYTHON, else try the newest pythonX.Y, else apt-install 3.11 — rather than failing deep in pip.
_py_ok() { command -v "$1" >/dev/null 2>&1 && "$1" -c 'import sys;exit(0 if sys.version_info[:2]>=(3,11) else 1)' 2>/dev/null; }
pick_python() { local c; for c in "${PYTHON:-}" python3.13 python3.12 python3.11 python3; do [ -n "$c" ] && _py_ok "$c" && { echo "$c"; return 0; }; done; return 1; }
PY="$(pick_python || true)"
if [ -z "$PY" ]; then
  echo "  no Python >= 3.11 (need it for the mnem-* packages) — installing python3.11"
  sudo apt-get install -y python3.11 python3.11-venv python3.11-dev \
    || { echo "  python3.11 not in apt — add deadsnakes (sudo add-apt-repository -y ppa:deadsnakes/ppa) or set PYTHON=<path to >=3.11>" >&2; exit 1; }
  PY="$(pick_python)" || { echo "  still no Python >= 3.11 after install" >&2; exit 1; }
fi
echo "  using $PY ($("$PY" --version 2>&1))"
sudo mkdir -p "$ROOT"; sudo chown "$ME" "$ROOT"

# operator venv — the archiving pipeline packages, editable, + the live extra (substrate-interface)
"$PY" -m venv --clear "$ROOT/.venv"
"$ROOT/.venv/bin/pip" install -q --upgrade pip
# mnem-core first, by hash (the shipped _wheels dir; content and mnembook depend on it): its locked third-party deps,
# then the pinned wheel from the directory only. The editable installs below find it already satisfied.
[ -f "$STAGE/_wheels/mnem-core.txt" ] || { echo "  FAILED: $STAGE/_wheels/mnem-core.txt missing (provision-content-node.sh ships it)"; exit 1; }
"$ROOT/.venv/bin/pip" install -q --require-hashes -r "$STAGE/_wheels/mnem-core-deps.lock" || { echo "  FAILED installing mnem-core deps"; exit 1; }
"$ROOT/.venv/bin/pip" install -q --no-index --find-links "$STAGE/_wheels" --no-deps --require-hashes -r "$STAGE/_wheels/mnem-core.txt" \
  || { echo "  FAILED installing mnem-core"; exit 1; }
export PIP_FIND_LINKS="$STAGE/_wheels"
for p in $PACKAGES; do
  d="$STAGE/packages/$p"
  [ -d "$d" ] || { echo "  WARN: missing package source $p"; continue; }
  # mnembook's live RPC client (substrate-interface>=1.7) is declared under its .[live] extra
  extra="."; [ "$p" = "mnembook" ] && extra=".[live]"
  ( cd "$d" && "$ROOT/.venv/bin/pip" install -q -e "$extra" ) || { echo "  FAILED installing $p"; exit 1; }
done
"$ROOT/.venv/bin/pip" install -q 'substrate-interface>=1.7' blake3   # enforce mnembook's declared floor
# cloud serving: the index mints signed GCS URLs (content.cloud_store lazily imports google-cloud-storage)
[ -n "${INDEX_CLOUD_STORE_REF:-}" ] && "$ROOT/.venv/bin/pip" install -q google-cloud-storage

# content store (replicated copy) + index projection + the media binary into place
mkdir -p "$ROOT/store"
[ -d "$STAGE/store" ] && cp -R "$STAGE/store/." "$ROOT/store/"
[ -f "$STAGE/index.db" ] && cp "$STAGE/index.db" "$ROOT/index.db"
cp "$STAGE/mnem-media-server" "$ROOT/mnem-media-server"; chmod +x "$ROOT/mnem-media-server"

# Index env via an EnvironmentFile — NOT inline `Environment="…"` lines. INDEX_BOOK_CHANNELS is JSON
# ({"book":1}); systemd's inline Environment= quote-handling mangles embedded double-quotes (the run's index
# crash-looped on a parse error + needed a hand-fixer). An EnvironmentFile takes each `KEY=value` line
# LITERALLY to end-of-line, so the JSON (quotes, even spaces) survives intact.
sudo tee "$ROOT/index.env" >/dev/null <<ENVFILE
INDEX_DB_PATH=$ROOT/index.db
INDEX_CAPABILITY_KEY=$MS_CAPABILITY_KEY
INDEX_BOOK_CHANNELS=$INDEX_BOOK_CHANNELS
INDEX_CHAIN_RPC=$CHAIN_RPC
INDEX_PORT=$INDEX_PORT
ENVFILE
# GENERIC INGRESS: mount POST /books/{book}/ingest (remote members file requests) when a spool dir is set.
# Default-on (see above); empty deliberately opts out. Create the dir + owned by the service user, then wire it.
if [ -n "$INDEX_INGEST_SPOOL_DIR" ]; then
  sudo mkdir -p "$INDEX_INGEST_SPOOL_DIR"; sudo chown -R "$ME" "$INDEX_INGEST_SPOOL_DIR"
  echo "INDEX_INGEST_SPOOL_DIR=$INDEX_INGEST_SPOOL_DIR" | sudo tee -a "$ROOT/index.env" >/dev/null
fi
# CLOUD content store (GCS): when the deployment's authoritative bytes live in a bucket, the index mints
# per-kuri signed GET URLs so reads redirect to GCS — the bucket IS the store; the local $ROOT/store is then
# only a serving cache. Omit for a purely local/LAN node (the gateway streams from $ROOT/store).
# ⚠️ DURABLE WRITE (do-not-lose-data): in cloud mode the index ALSO mints signed PUTs (POST /authorize-write,
# PR #158) so a remote actant pushes sealed bytes STRAIGHT into the bucket instead of stranding them on a
# gateway's local disk. For that PUT to succeed, this node's service account MUST hold
# roles/storage.objectAdmin on the bucket (create — NOT just objectViewer) + roles/iam.serviceAccountTokenCreator
# on itself (signBlob, to mint V4 URLs). objectViewer alone → the PUT mints but 403s at GCS = silent data loss.
# After deploy + public TLS, PROVE it with ops/verify-durable-write.py (the canary round-trip) — a green
# /healthz and working reads do NOT prove the write path is durable.
[ -n "${INDEX_CLOUD_STORE_REF:-}" ] && echo "INDEX_CLOUD_STORE_REF=$INDEX_CLOUD_STORE_REF" | sudo tee -a "$ROOT/index.env" >/dev/null
sudo chmod 600 "$ROOT/index.env"   # holds the capability key

# systemd units — both bind 127.0.0.1; front the media one with public-tls.sh for the public surface
sudo tee /etc/systemd/system/mnem-index.service >/dev/null <<UNIT
[Unit]
Description=mnem content-node index (lookup-path projection + capability minter)
# the index connect()s the chain RPC at startup (eager metadata fetch), so order it after the node; it
# will crash-loop (Restart=on-failure) until the loopback node RPC answers — expected/normal on cold boot.
After=network-online.target mnem-node.service
Wants=mnem-node.service
[Service]
User=$ME
WorkingDirectory=$ROOT
EnvironmentFile=$ROOT/index.env
ExecStart=$ROOT/.venv/bin/python -m index.runtime
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT

sudo tee /etc/systemd/system/mnem-media.service >/dev/null <<UNIT
[Unit]
Description=mnem content-node media server (sealed-byte gateway)
After=network-online.target
[Service]
User=$ME
WorkingDirectory=$ROOT
Environment=MS_CAPABILITY_KEY=$MS_CAPABILITY_KEY
Environment=MS_PORT=$MS_PORT
Environment=MS_STORE_ROOT=$ROOT/store
Environment=MS_DURABLE_ROOT=$ROOT/store
ExecStart=$ROOT/mnem-media-server
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now mnem-index mnem-media
sleep 3
echo "=== status ==="
systemctl is-active mnem-index && echo "  index  : up (127.0.0.1:$INDEX_PORT)"   || { echo "  index FAILED"; sudo journalctl -u mnem-index -n 30 --no-pager; exit 1; }
systemctl is-active mnem-media && echo "  media  : up (127.0.0.1:$MS_PORT)"       || { echo "  media FAILED"; sudo journalctl -u mnem-media -n 30 --no-pager; exit 1; }
echo "store=$ROOT/store  rpc=$CHAIN_RPC  books=$INDEX_BOOK_CHANNELS"
echo "media is localhost-only — front it with public-tls.sh (UPSTREAM=127.0.0.1:$MS_PORT VHOST=mnem-media) for the public surface."
