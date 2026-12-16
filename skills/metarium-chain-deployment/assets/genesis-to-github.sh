#!/bin/bash
# Publish the canonical genesis to GitHub: copy the raw chain spec into genesis/,
# extract the genesis wasm (the `:code` storage entry) alongside it, and stage both
# for commit. Run this whenever genesis changes (token / issuance / validators).
#
# Usage:  ops/genesis-to-github.sh <chainspec-raw.json> [<rpc-url-of-a-running-node>]
#   The optional RPC URL is queried for the genesis block hash to record in GENESIS.md.
set -euo pipefail
SPEC="${1:?usage: genesis-to-github.sh <chainspec-raw.json> [rpc-url]}"
RPC="${2:-}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DST="$ROOT/genesis"
mkdir -p "$DST"

cp "$SPEC" "$DST/chainspec-raw.json"
python3 - "$DST/chainspec-raw.json" "$DST/chain-genesis.wasm" <<'PY'
import json,binascii,hashlib,sys
spec,out=sys.argv[1],sys.argv[2]
d=json.load(open(spec))
code=binascii.unhexlify(d["genesis"]["raw"]["top"]["0x3a636f6465"][2:])
open(out,"wb").write(code)
print("genesis wasm bytes:", len(code))
print("genesis wasm sha256:", hashlib.sha256(code).hexdigest())
print("token:", d.get("properties"))
PY

if [ -n "$RPC" ]; then
  gh="$(curl -s -H 'Content-Type: application/json' \
    -d '{"id":1,"jsonrpc":"2.0","method":"chain_getBlockHash","params":[0]}' "$RPC" \
    | sed -n 's/.*"result":"\([^"]*\)".*/\1/p')"
  echo "genesis hash (block 0): ${gh:-<rpc unreachable>}"
fi

cd "$ROOT"
git add genesis/
echo "Staged genesis/. Review GENESIS.md (update the hash if genesis changed), then commit & push."
