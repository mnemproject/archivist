#!/usr/bin/env bash
# Start a KILAI WORKTREE's local read surface — the index + media server over the throwaway local
# deployment dir a clone produced (mirrors ops/start-serving.sh; same layout, same auto-dodge ports).
#
# The worktree is LOCAL + THROWAWAY + rebuildable-from-origin: this serves READS of the fork —
# including buffered, un-pushed commits — via the lookup-path index and, for repo books, the keyless
# `/<book>/vcs/<ref>/<path>` route the deployment's ContentServer resolves (build_stack wires the
# VcsIndex over its held books). Nothing served here is authoritative; origin is.
#
#   ops/kilai-serve.sh <worktree-dir>            # the dir `ops/kilai.py clone --as <dir>` made
#   DEP_DIR=<worktree-dir> ops/kilai-serve.sh    # env form (start-serving.sh's contract)
#
# A worktree dir lacking capability.key gets one minted on first serve (a LOCAL capability for the
# LOCAL surface only — it grants nothing on origin).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEP="${1:-${DEP_DIR:?pass the worktree dir (or set DEP_DIR)}}"
[ -d "$DEP/store" ] || { echo "not a kilai worktree: $DEP (no store/ — clone first)" >&2; exit 1; }
if [ ! -f "$DEP/capability.key" ]; then
  # a local-only capability so the index/media pair can authenticate to each other
  python3 -c "import secrets; print(secrets.token_hex(32))" > "$DEP/capability.key"
  echo "minted a LOCAL capability key for the worktree surface (grants nothing on origin)" >&2
fi
DEP_DIR="$DEP" exec "$ROOT/ops/start-serving.sh"
