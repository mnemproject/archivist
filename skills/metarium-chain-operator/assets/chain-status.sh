#!/usr/bin/env bash
# chain-status.sh — non-invasive health + block height for a Metarium/Substrate chain.
#
#   chain-status.sh <rpc-url> [resolve-ip]
#
# <rpc-url>     e.g. https://rpc.example.com  (the public node, RPC fronted by nginx:443)
# [resolve-ip]  optional: if DNS doesn't resolve locally, the RPC node's IP — the script
#               adds --resolve <host>:443:<ip> so curl connects by IP with correct SNI.
#
# Reads only via JSON-RPC. Does NOT ssh into nodes. Validators bind RPC to localhost, so
# point this at the public/full node.
set -euo pipefail

RPC="${1:?usage: chain-status.sh <rpc-url> [resolve-ip]}"
IP="${2:-}"
HOST="$(printf '%s' "$RPC" | sed -E 's#^https?://([^/:]+).*#\1#')"
RES=(); [ -n "$IP" ] && RES=(--resolve "$HOST:443:$IP")

rpc() { # method [paramsJSON]
  curl -s --max-time 15 "${RES[@]}" -H 'Content-Type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"$1\",\"params\":${2:-[]}}" "$RPC"
}
hexnum() { sed -n 's/.*"number":"\(0x[0-9a-fA-F]*\)".*/\1/p'; }

chain=$(rpc system_chain     | sed -n 's/.*"result":"\([^"]*\)".*/\1/p')
ver=$(rpc system_version     | sed -n 's/.*"result":"\([^"]*\)".*/\1/p')
health=$(rpc system_health)
genesis=$(rpc chain_getBlockHash '[0]' | sed -n 's/.*"result":"\([^"]*\)".*/\1/p')

best_hdr=$(rpc chain_getHeader)
best_hex=$(printf '%s' "$best_hdr" | hexnum)
fin_hash=$(rpc chain_getFinalizedHead | sed -n 's/.*"result":"\([^"]*\)".*/\1/p')
fin_hdr=$(rpc chain_getHeader "[\"$fin_hash\"]")
fin_hex=$(printf '%s' "$fin_hdr" | hexnum)

echo "chain:        ${chain:-<unreachable>}"
echo "version:      ${ver:-?}"
echo "genesis hash: ${genesis:-?}"
echo "health:       ${health:-<unreachable>}"
[ -n "${best_hex:-}" ] && echo "best block:      $((best_hex))  ($best_hex)"
[ -n "${fin_hex:-}"  ] && echo "finalized block: $((fin_hex))  ($fin_hex)"
if [ -n "${best_hex:-}" ] && [ -n "${fin_hex:-}" ]; then
  lag=$(( best_hex - fin_hex ))
  echo "finality lag:    $lag block(s)  $([ "$lag" -le 5 ] && echo OK || echo 'CHECK — finality falling behind')"
fi
