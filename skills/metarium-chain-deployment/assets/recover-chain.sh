#!/bin/bash
# Recover / bootstrap a chain node from the two durable sources:
#   1. GitHub  -> genesis (this repo's genesis/chainspec-raw.json, incl. genesis wasm)
#   2. a block dump -> history (gs://<bucket>/blocks/latest.bin from backup-blocks.sh,
#      an http URL, or a local file a block explorer/archive provides)
#
# It clones the repo (you need GitHub access — this is required for local setups),
# fetches the block dump, replays it on top of genesis with `import-blocks`, and
# leaves a base-path ready to run. The node then live-syncs anything newer from peers.
#
# Usage:
#   REPO=git@github.com:<your-org>/<your-chain>.git \
#   BIN=./chain-node ./recover-chain.sh \
#       [--repo git@github.com:<your-org>/<your-chain>.git] \
#       [--blocks gs://<your-artifacts-bucket>/blocks/latest.bin] \
#       [--base ./chain-data]
#       [--ranges gs://<your-artifacts-bucket>/blocks/ranges/ | <local dir>] [--ranges <another dir> ...]
#       [--spec <chainspec-raw.json>]
#
# --spec uses that raw chainspec VERBATIM as genesis instead of cloning REPO (REPO is then not needed):
# e.g. the spec a sleeping chain's code book holds (ops/chain-book.py pull-spec). Same file, same genesis
# hash — every book uuid, permalink and grant binds to it.
#
# --ranges replays the append-only finalized RANGES backup-blocks.sh writes (instead of one dump):
# every range with a .json (finished), checked to be contiguous from block 1, to share one genesis, and
# to match its sha256, imported in order. Repeat --ranges to gather them from several places — e.g.
# the chain/blocks/ folder of EVERY volume of a tap series (a series spreads its ranges over its disks).
# REPO is required (set it to your chain's repo or pass --repo), unless --spec is given.
# If --blocks is omitted or the dump is empty, you still get a genesis-only node that
# will sync the full history from any live peer (pass --bootnodes when you start it).
set -euo pipefail
# REPO is required (set via env or --repo) — point it at your chain's repo
# (the one holding genesis/chainspec-raw.json).
REPO="${REPO:-}"
# BLOCKS is optional — point it at your block dump (gs:// path, http URL, or local file).
# Defaults to a placeholder path under your artifacts bucket; override via env or --blocks.
# Set ARTIFACTS_BUCKET to your bucket (e.g. gs://my-artifacts) or pass --blocks explicitly.
BLOCKS="${BLOCKS:-${ARTIFACTS_BUCKET:-gs://your-artifacts-bucket}/blocks/latest.bin}"
BASE="${BASE:-./chain-data}"
BIN="${BIN:-./chain-node}"
SPEC_FILE="${SPEC_FILE:-}"
RANGES_SRC=()
[ -n "${RANGES:-}" ] && RANGES_SRC+=("$RANGES")
while [ $# -gt 0 ]; do case "$1" in
  --ranges) RANGES_SRC+=("$2"); shift 2;;
  --repo) REPO="$2"; shift 2;; --blocks) BLOCKS="$2"; shift 2;;
  --base) BASE="$2"; shift 2;; --bin) BIN="$2"; shift 2;;
  --spec) SPEC_FILE="$2"; shift 2;;
  *) echo "unknown arg $1"; exit 1;; esac; done
[ -n "$REPO" ] || [ -n "$SPEC_FILE" ] || { echo "REPO is required: set REPO=git@github.com:<your-org>/<your-chain>.git or pass --repo (or pass --spec <chainspec-raw.json>)"; exit 1; }
[ -z "$SPEC_FILE" ] || [ -f "$SPEC_FILE" ] || { echo "--spec $SPEC_FILE: no such file"; exit 1; }

[ -x "$BIN" ] || { echo "node binary not found/executable at $BIN (set BIN=...)"; exit 1; }
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT

if [ -n "$SPEC_FILE" ]; then
  echo "1/3 genesis from the given chainspec (verbatim): $SPEC_FILE"
  SPEC="$WORK/chainspec-raw.json"
  cp "$SPEC_FILE" "$SPEC"
else
  echo "1/3 fetching genesis from GitHub: $REPO"
  git clone --depth 1 "$REPO" "$WORK/repo" >/dev/null 2>&1
  SPEC="$WORK/repo/genesis/chainspec-raw.json"
  [ -f "$SPEC" ] || { echo "genesis/chainspec-raw.json missing in repo"; exit 1; }
fi
echo "    genesis: $("$BIN" build-spec --chain "$SPEC" 2>/dev/null | grep -o '\"id\":[^,]*' | head -1)"

if [ "${#RANGES_SRC[@]}" -gt 0 ]; then
  RD="$WORK/ranges"; mkdir -p "$RD"
  for SRC in "${RANGES_SRC[@]}"; do
    echo "2/3 fetching block ranges: $SRC"
    case "$SRC" in
      gs://*) gcloud storage cp "${SRC%/}/*.json" "${SRC%/}/*.bin" "$RD/" ;;
      *)      cp "${SRC%/}"/*.json "${SRC%/}"/*.bin "$RD/" ;;
    esac
  done
  ORDER=$(python3 - "$RD" <<'EOF'
import glob, hashlib, json, os, sys
d = sys.argv[1]
metas = sorted((json.load(open(p)) for p in glob.glob(os.path.join(d, "*.json"))), key=lambda m: m["from"])
if not metas:
    sys.exit("no finished ranges (.json) found")
expect, genesis = 1, metas[0]["genesis"]
for m in metas:
    name = "%09d-%09d.bin" % (m["from"], m["to"])
    if not os.path.exists(os.path.join(d, name)):
        sys.exit("range %s has its .json but no .bin" % name)
    if m.get("format") != "mnem-blocks-range/1" or m["genesis"] != genesis:
        sys.exit("range %s is from another chain or format" % name)
    if m["from"] != expect:
        sys.exit("ranges are not contiguous: expected a range starting at %d, found %s" % (expect, name))
    h = hashlib.sha256()
    with open(os.path.join(d, name), "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != m["sha256"]:
        sys.exit("range %s does not match its sha256" % name)
    expect = m["to"] + 1
    print(name)
EOF
)
  echo "3/3 replaying $(echo "$ORDER" | wc -l | tr -d ' ') ranges on top of genesis"
  for R in $ORDER; do
    "$BIN" import-blocks --chain "$SPEC" --base-path "$BASE" --binary "$RD/$R"
  done
  mkdir -p "$BASE"
  cp "$SPEC" "$BASE/chainspec-raw.json"
  echo "DONE. Start the recovered node with:"
  echo "  $BIN --chain $BASE/chainspec-raw.json --base-path $BASE [--validator] [--bootnodes <peer>]"
  exit 0
fi

echo "2/3 fetching block dump: $BLOCKS"
DUMP="$WORK/blocks.bin"
case "$BLOCKS" in
  gs://*) gcloud storage cp "$BLOCKS" "$DUMP" 2>/dev/null || true ;;
  http*)  curl -fsSL "$BLOCKS" -o "$DUMP" || true ;;
  *)      [ -f "$BLOCKS" ] && cp "$BLOCKS" "$DUMP" || true ;;
esac

if [ -s "$DUMP" ]; then
  echo "3/3 replaying history on top of genesis ($(du -h "$DUMP" | cut -f1))"
  "$BIN" import-blocks --chain "$SPEC" --base-path "$BASE" --binary "$DUMP"
else
  echo "3/3 no block dump — genesis-only recovery (node will sync history from peers)"
  mkdir -p "$BASE"
fi

# Persist the genesis spec next to the data so the node can be started later.
cp "$SPEC" "$BASE/chainspec-raw.json"
echo "DONE. Start the recovered node with:"
echo "  $BIN --chain $BASE/chainspec-raw.json --base-path $BASE [--validator] [--bootnodes <peer>]"
