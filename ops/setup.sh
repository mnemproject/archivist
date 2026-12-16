#!/usr/bin/env bash
# One-time Python setup after cloning mnem-archivist: a .venv per service, editable-installed with its
# test deps (the same command ops/test-all.sh expects). Re-runnable: `venv --clear` rebuilds each .venv
# cleanly, so a stale or mixed-interpreter .venv (e.g. the box's python changed) is fixed, not reused.
#
# After this: ops/install-skills.sh (discovery) · build the media server · ops/test-all.sh (confirm green).
#   usage: ops/setup.sh [--deps] [--uv] [--root DIR]   (override the interpreter with PYTHON=python3.12)
#     --deps      refresh deps only: reuse the venvs, re-run the editable installs (see below)
#     --uv        build with uv (`uv venv --seed` + `uv pip install`), from uv's cache: seconds, not minutes.
#                 Same venvs and the same editable installs; ops/test-baseline.sh uses it for its temp trees.
#     --root DIR  set up the checkout at DIR instead of this one (ops/test-baseline.sh's temp worktrees)
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-python3}"
CLEAR="--clear"
USE_UV=0
while [ $# -gt 0 ]; do
  case "$1" in
    --deps) CLEAR=""; echo "deps-only refresh (reuse existing venvs; reinstall editable + extras)";;
    --uv) USE_UV=1;;
    --root) ROOT="$(cd "$2" && pwd)"; shift;;
    *) echo "usage: ops/setup.sh [--deps] [--uv] [--root DIR]" >&2; exit 2;;
  esac
  shift
done

# The services need Python 3.11 to 3.14. Older (macOS's system python3 is 3.9) lacks what they use; NEWER
# fails too: the sr25519/bip39 bindings are PyO3 wheels, and PyO3 refuses an interpreter newer than it
# supports (Homebrew's python3 was 3.15 on a real Mac in A9, 2026-12-03, and setup built every venv but
# arann's and the signing services'). So pick a supported one on PATH, newest first; if none, fail clearly.
_py_ok() { "$1" -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] <= (3, 14) else 1)' >/dev/null 2>&1; }
if ! _py_ok "$PY"; then
  found=""
  for cand in python3.13 python3.12 python3.14 python3.11; do
    if command -v "$cand" >/dev/null 2>&1 && _py_ok "$cand"; then found="$cand"; break; fi
  done
  if [ -n "$found" ]; then
    echo "note: '$PY' is $("$PY" -V 2>&1 | cut -d' ' -f2), outside 3.11-3.14; using '$found' instead (override with PYTHON=...)."
    PY="$found"
  else
    echo "ERROR: the services need Python 3.11 to 3.14, but '$PY' is $("$PY" -V 2>&1 | cut -d' ' -f2) and no python3.11-3.14 is on PATH." >&2
    echo "       install one (e.g. 'brew install python@3.13') or set PYTHON=/path/to/python3.13 and re-run." >&2
    exit 1
  fi
fi
if [ "$USE_UV" = 1 ] && ! command -v uv >/dev/null 2>&1; then
  echo "note: --uv asked but uv is not on PATH; using venv + pip"; USE_UV=0
fi
# uv takes `--python python3.14` as a request it may meet with its OWN managed build (a different patch release:
# 3.14.6 against Homebrew's 3.14.10 on the A-series Mac, and a test that differs between the two). Give it the
# exact interpreter, by absolute path, so a --uv venv runs what a pip venv would.
PY="$(command -v "$PY")"
echo "using $("$PY" -V 2>&1) at $PY"
# `--deps` = refresh deps only: reuse existing venvs (no --clear rebuild), just re-run the editable
# installs so newly-added extras (e.g. a service's `live` substrate-interface) land after a `git pull`.
# `ops/self-update.sh` calls this when the pull advanced HEAD, so a stale venv never silently lacks a dep.

# mnem-core is hash-pinned and installed from this wheelhouse (services/_wheels/README.md); content and mnembook depend on it
export PIP_FIND_LINKS="$ROOT/services/_wheels"
export UV_FIND_LINKS="$ROOT/services/_wheels"

# mkvenv DIR / pipi VENV ARGS... — the two installer steps, by venv+pip or by uv (same result either way)
mkvenv() {
  if [ "$USE_UV" = 1 ]; then
    # shellcheck disable=SC2086
    if [ -z "$CLEAR" ] && [ -x "$1/bin/python" ]; then return 0; fi
    uv venv -q --seed --allow-existing --python "$PY" "$1"
  else
    # shellcheck disable=SC2086  # $CLEAR is intentionally word-split (empty in --deps mode)
    "$PY" -m venv $CLEAR "$1" && { "$1/bin/pip" install -q --upgrade pip >/dev/null 2>&1 || true; }
  fi
}
pipi() {
  local venv="$1"; shift
  if [ "$USE_UV" = 1 ]; then uv pip install -q --python "$venv/bin/python" "$@"
  else "$venv/bin/pip" install -q "$@"; fi
}

rc=0
for svc in "$ROOT"/services/*/ "$ROOT"/tests/; do
  name="$(basename "$svc")"
  [ -f "$svc/pyproject.toml" ] || { echo "skip  $name (no pyproject.toml)"; continue; }
  echo "== $name =="
  if [ "$USE_UV" = 1 ] && [ -n "$CLEAR" ]; then rm -rf "$svc/.venv"; fi
  mkvenv "$svc/.venv" || { echo "  venv FAILED for $name"; rc=1; continue; }
  if ( cd "$svc" && pipi ./.venv -e '.[test]' ); then
    # ALSO install the `live` extra when a service declares one (substrate-interface + the real-chain
    # runtime deps), so the bootstrap/index venvs can talk to a REAL node — not just pass tests against the
    # in-process fake. pip just warns (exit 0) when there's no `live` extra, so this is safe for every svc.
    ( cd "$svc" && pipi ./.venv -e '.[live]' >/dev/null 2>&1 || true )
    # The index suite is CROSS-SERVICE: its joiner/uploads tests drive the real ingest edge over the
    # content spool and a full bootstrap Stack (content.reqauth/inbox, bootstrap.stack → mnembook +
    # physical + principal-registry). Those siblings aren't index runtime deps, so instead of duplicating
    # their dep lists in index's pyproject, editable-install them (each brings its own third-party deps).
    if [ "$name" = "arann" ]; then
      # arann founds the archive (bootstrap + its siblings) and its live checks drive the REAL clients
      # through `content` (and run the index's own suite)
      for sib in content mnembook physical principal-registry bootstrap index autoapprover custodian-toolbox; do
        ( cd "$ROOT/services/$sib" && pipi "$svc/.venv" -e . ) \
          || { echo "  WARN: sibling install failed for arann venv: $sib"; rc=1; }
      done
      # the archive's own intake (docs/local-custodian-plan.md L1), with the extras it serves with
      ( cd "$ROOT/services/intake" && pipi "$svc/.venv" -e '.[live,api]' ) \
        || { echo "  WARN: sibling install failed for arann venv: intake"; rc=1; }
    fi
    # the toolbox and the autoapprover suites import their siblings too (mnembook, index, ...), which are not
    # runtime deps of their own: without them pytest cannot even collect the org-plan, blueprint and
    # self-published-profile tests (found 2026-12-08)
    if [ "$name" = "custodian-toolbox" ] || [ "$name" = "autoapprover" ]; then
      for sib in content mnembook physical principal-registry bootstrap index; do
        ( cd "$ROOT/services/$sib" && pipi "$svc/.venv" -e . ) \
          || { echo "  WARN: sibling install failed for $name venv: $sib"; rc=1; }
      done
    fi
    if [ "$name" = "index" ]; then
      for sib in content mnembook physical principal-registry bootstrap; do
        ( cd "$ROOT/services/$sib" && pipi "$svc/.venv" -e . ) \
          || { echo "  WARN: sibling install failed for index venv: $sib"; rc=1; }
      done
    fi
    echo "  ok"
  else
    echo "  WARN: editable install had issues for $name (check its pyproject extras)"; rc=1
  fi
done
echo
echo "Python services set up. Next:"
echo "  ops/install-skills.sh                                  # make the skills discoverable"
echo "  (cd ../mnem-media-server && cargo build)               # the Rust :8066 gateway binary"
echo "  ops/test-all.sh                                        # confirm the repo is green"
exit $rc
