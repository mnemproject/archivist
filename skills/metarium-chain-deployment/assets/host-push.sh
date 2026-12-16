#!/bin/bash
# /opt/mnem-host-push/host-push <range dir> — the archive node's SECOND SINK (docs/chain-sleep-mode.md §2):
# push one committed block range into the host chain's data book. Installed by install-host-pusher.sh; run by
# root's cron through /opt/mnem-host-push/backup-blocks.sh as  HOST_BOOK_PUSH=/opt/mnem-host-push/host-push
# (the range dir is appended as the last argument).
#
# AT EACH RUN, and only for the length of the run:
#   0. refuses unless everything it is about to run is trusted: this script, its config and the whole pinned
#      archivist tree (venv included), and every directory above each, owned by root (by the user running
#      it, when that is not root) and writable by no one else. Root runs it, so a file the chain-node user
#      `mnem` could swap would hand that user root (and the seat's keys);
#   1. reads its NON-secret config (/opt/mnem-host-push/host-push.conf: the pinned archivist tree, the
#      secret's project + name, the host deployment, the seat's address, the data book + channel);
#   2. makes a PRIVATE dir (mode 0700) under a tmpfs ($TMP_ROOT, default /dev/shm), and a trap that removes it
#      on EVERY exit path — success, push failure, refusal, TERM/INT/HUP (backup-blocks.sh runs this under
#      `timeout`, which sends TERM);
#   3. fetches the seat's bundle from Secret Manager with the VM service account's token from the metadata
#      server (no gcloud on the node) — the same metadata-token route backup-blocks.sh uses for GCS. The token
#      goes to curl on STDIN (`-K -`), never in argv; the response goes on a pipe straight into the vault
#      materialiser (host-push-vault.py), never to a file;
#   4. runs ops/chain-book.py push-ranges "$1" --vault <private>/vault … --identity <seat ss58>, in a clean
#      environment (env -i), with its worktree and every temp file inside the private dir.
# The secret is never echoed, never in argv or the environment of any process, never written outside the
# private dir. A run that dies by SIGKILL cannot run its trap: the NEXT run removes any private dir whose
# owning process is gone before it does anything else.
set -euo pipefail
umask 077

CONF="${HOST_PUSH_CONF:-/opt/mnem-host-push/host-push.conf}"
METADATA_URL="${METADATA_URL:-http://metadata.google.internal/computeMetadata/v1/instance}"
SM_API="${SM_API:-https://secretmanager.googleapis.com}"
# the metadata server by address too: the node user must reach NEITHER name (the guard blocks the address)
METADATA_PROBE_URLS="${METADATA_PROBE_URLS:-http://169.254.169.254/computeMetadata/v1/instance $METADATA_URL}"
CHILD_GRACE="${HOST_PUSH_CHILD_GRACE:-15}"   # seconds the push gets to clean up after TERM, before KILL
                                             # (below backup-blocks.sh's `timeout -k 30`, so this script's
                                             # own trap still runs before timeout KILLs it)
say(){ echo "host-push: $*" >&2; }
refuse(){ say "REFUSED: $*"; exit 2; }

# ── trust: nothing another user can write is read or run (install-host-pusher.sh installs root:root) ────
# TRUST-CHECK-BEGIN (kept identical in host-pusher-node-install.sh; tests/test_host_pusher.py compares the two)
# A path is TRUSTED when it, and every directory above it, is owned by root or by the user running this
# (so root, when root runs it) and is not writable by group or other — except a root-owned sticky dir.
_uid_mode(){ stat -c '%u %a' -- "$1" 2>/dev/null || stat -f '%u %p' -- "$1" 2>/dev/null; }
_trusted_uid(){ [ "$1" = 0 ] || [ "$1" = "$EUID" ]; }
path_untrusted(){ # path_untrusted <existing path> → prints the first component someone else could change
  local p="$1" d uid mode m
  if [ -L "$p" ]; then echo "$p (a symlink)"; return 0; fi
  if [ -d "$p" ]; then p="$(cd -P -- "$p" && pwd -P)" || { echo "$1 (cannot resolve)"; return 0; }
  else
    d="$(cd -P -- "$(dirname -- "$p")" && pwd -P)" || { echo "$1 (cannot resolve)"; return 0; }
    p="${d%/}/$(basename -- "$p")"
  fi
  while :; do
    read -r uid mode < <(_uid_mode "$p") || { echo "$p (cannot stat)"; return 0; }
    m=$((8#$mode & 07777))
    _trusted_uid "$uid" || { echo "$p (owned by uid $uid)"; return 0; }
    if (( m & 022 )) && ! { [ -d "$p" ] && (( m & 01000 )) && [ "$uid" = 0 ]; }; then
      echo "$p (mode $(printf '%o' "$m"))"; return 0
    fi
    [ "$p" = / ] && return 1
    p="$(dirname -- "$p")"
  done
}
tree_untrusted(){ # tree_untrusted <dir> → prints the first entry under it that is not trusted; nothing if all is
  # Fails CLOSED: a walk that errors (an unreadable subdir) is itself untrusted. An entry is untrusted when it
  # is owned by another uid or group/other writable, or is a symlink that does not resolve INSIDE the tree to
  # an existing entry owned by a trusted uid (so nothing outside the checked tree is ever reached through it).
  local root out l t uid mode
  root="$(cd -P -- "$1" && pwd -P)" || { echo "$1 (cannot resolve)"; return 0; }
  out="$(find "$root" ! -type l \( \( ! -uid 0 ! -uid "$EUID" \) -o -perm -0020 -o -perm -0002 \) -print -quit)" \
    || { echo "$root (cannot be walked completely)"; return 0; }
  [ -z "$out" ] || { echo "$out"; return 0; }
  out="$(find "$root" -type l -print)" || { echo "$root (cannot be walked completely)"; return 0; }
  while IFS= read -r l; do
    [ -n "$l" ] || continue
    t="$(readlink -f -- "$l")" && [ -e "$t" ] || { echo "$l (a dangling symlink)"; return 0; }
    case "$t" in "$root"/*) ;; *) echo "$l (a symlink out of the tree, to $t)"; return 0 ;; esac
    read -r uid mode < <(_uid_mode "$t") || { echo "$l (cannot stat its target)"; return 0; }
    _trusted_uid "$uid" || { echo "$l (its target is owned by uid $uid)"; return 0; }
  done <<< "$out"
  return 0
}
# TRUST-CHECK-END
untrusted(){ refuse "$1 can be changed by a user other than $(id -un), so it is not run (re-install with install-host-pusher.sh --apply)"; }
SELF="${BASH_SOURCE[0]}"
if bad="$(path_untrusted "$SELF")"; then untrusted "$bad"; fi

# ── config: KEY=VALUE lines, read (never sourced), every value checked against its own pattern ──────────
[ -f "$CONF" ] || refuse "no config at $CONF (install-host-pusher.sh writes it)"
if bad="$(path_untrusted "$CONF")"; then untrusted "$bad"; fi
ARCHIVIST="" SECRET_PROJECT="" SECRET_NAME="" DEPLOYMENT="" SEAT_ADDRESS="" BOOK="" CHANNEL="" TMP_ROOT="" NODE_USER=""
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in ''|'#'*) continue ;; esac
  key="${line%%=*}"; val="${line#*=}"
  case "$key" in
    ARCHIVIST)      [[ "$val" =~ ^/[A-Za-z0-9._/-]+/[0-9a-f]{40}$ ]] \
                      || refuse "ARCHIVIST=$val is not <dir>/<40-hex commit>"; ARCHIVIST="$val" ;;
    SECRET_PROJECT) [[ "$val" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || refuse "bad SECRET_PROJECT"; SECRET_PROJECT="$val" ;;
    SECRET_NAME)    [[ "$val" =~ ^[A-Za-z0-9_-]{1,255}$ ]] || refuse "bad SECRET_NAME"; SECRET_NAME="$val" ;;
    DEPLOYMENT)     [[ "$val" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || refuse "bad DEPLOYMENT"; DEPLOYMENT="$val" ;;
    SEAT_ADDRESS)   [[ "$val" =~ ^[1-9A-HJ-NP-Za-km-z]{46,48}$ ]] || refuse "bad SEAT_ADDRESS"; SEAT_ADDRESS="$val" ;;
    BOOK)           [[ "$val" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || refuse "bad BOOK"; BOOK="$val" ;;
    CHANNEL)        [[ "$val" =~ ^[0-9]{1,10}$ ]] || refuse "bad CHANNEL"; CHANNEL="$val" ;;
    TMP_ROOT)       [[ "$val" =~ ^/[A-Za-z0-9._/-]+$ ]] || refuse "bad TMP_ROOT"; TMP_ROOT="$val" ;;
    NODE_USER)      [[ "$val" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || refuse "bad NODE_USER"; NODE_USER="$val" ;;
    *) refuse "unknown key $key in $CONF" ;;
  esac
done < "$CONF"
for v in ARCHIVIST SECRET_PROJECT SECRET_NAME DEPLOYMENT SEAT_ADDRESS BOOK CHANNEL; do
  [ -n "${!v}" ] || refuse "$CONF sets no $v"
done
TMP_ROOT="${HOST_PUSH_TMP_ROOT:-${TMP_ROOT:-/dev/shm}}"
NODE_USER="${NODE_USER:-mnem}"
PY="$ARCHIVIST/venv/bin/python"
[ -x "$PY" ] || refuse "no venv python at $PY (re-run install-host-pusher.sh --apply)"
[ -f "$ARCHIVIST/ops/chain-book.py" ] && [ -f "$ARCHIVIST/host-push-vault.py" ] \
  || refuse "$ARCHIVIST is not an installed host-pusher tree"
if bad="$(path_untrusted "$ARCHIVIST")"; then untrusted "$bad"; fi
bad="$(tree_untrusted "$ARCHIVIST")"
[ -z "$bad" ] || untrusted "$bad"
# the venv's interpreter is a symlink to the system python: check where it really points
PY_REAL="$(readlink -f -- "$PY" 2>/dev/null || true)"
[ -n "$PY_REAL" ] || refuse "cannot resolve $PY"
if bad="$(path_untrusted "$PY_REAL")"; then untrusted "$bad"; fi

# `host-push --prove-guard`: run every check above and the metadata proof below, then exit 0 with
# "guard proved" — nothing is fetched or pushed. install-host-pusher.sh --grant runs it over IAP, as root.
PROVE_ONLY=0
if [ "${1:-}" = "--prove-guard" ] && [ "$#" -eq 1 ]; then PROVE_ONLY=1; set -- /; fi
[ "$#" -eq 1 ] || refuse "usage: host-push <range dir> (backup-blocks.sh appends it) | host-push --prove-guard"
RANGE_DIR="$1"
if [ "$PROVE_ONLY" = 0 ]; then
  [ -d "$RANGE_DIR" ] && [ ! -L "$RANGE_DIR" ] || refuse "$RANGE_DIR is not a directory"
  # the range is read by root and pushed to the book: it, every directory above it and every file in it must be
  # root's alone (backup-blocks.sh makes it in a private mktemp dir), and hold regular files only — a planted
  # symlink, FIFO or subdirectory is refused before anything else happens
  if bad="$(path_untrusted "$RANGE_DIR")"; then untrusted "$bad"; fi
  bad="$(tree_untrusted "$RANGE_DIR")"
  [ -z "$bad" ] || untrusted "$bad"
  bad="$(find "$RANGE_DIR" -mindepth 1 \( -type l -o ! -type f \) -print -quit)" \
    || refuse "cannot walk the range dir $RANGE_DIR"
  [ -z "$bad" ] || refuse "$bad is not a regular file; a range dir holds its .bin, .sha256 and .json only"
fi

# ── the node user must not reach the metadata server (its token reads this secret) ─────────────────────
# install-host-pusher.sh installs mnem-metadata-guard (an owner-match REJECT); this proves it still holds,
# every run, before the secret is fetched. When this runs as root with no runuser, it cannot prove it: refuse.
# PROBE-BEGIN (kept identical in host-push.sh and host-pusher-node-install.sh; tests/test_host_pusher.py compares)
# The node user must not reach the metadata server: its token reads the seat's secret. The block is PROVED
# only when the node user's request ends in curl exit 7 (connection refused: the guard's tcp-reset), while
# ROOT's identical request succeeds (so a dead or unreachable metadata server is never read as proof). The
# node user's curl runs with `-q` FIRST (no ~/.curlrc), `--noproxy '*'` and a clean environment, so nothing
# that user controls can turn the request into a different failure.
METADATA_V6_URL="http://[fd20:ce::254]/computeMetadata/v1/instance"
vm_has_v6(){ command -v ip >/dev/null && [ -n "$(ip -6 addr show scope global 2>/dev/null)" ]; }
METADATA_DNS_PORT_URL="http://169.254.169.254:53/computeMetadata/v1/instance"
metadata_unproven(){ # metadata_unproven <node user> <url>... → prints why it is NOT proved; nothing when proved
  local who="$1" url rc; shift
  # the guard leaves TCP/53 open (the metadata address is the VM's DNS resolver): nothing may serve the token
  # there, or the node user could read it through that hole. Root's request must FAIL.
  if curl -q --noproxy '*' -s -m 3 -o /dev/null -H 'Metadata-Flavor: Google' \
       "$METADATA_DNS_PORT_URL/service-accounts/default/token" </dev/null >/dev/null 2>&1; then
    echo "something answers HTTP on 169.254.169.254:53, the port the guard leaves open"; return 0
  fi
  for url in "$@"; do
    curl -q --noproxy '*' -s -f -m 5 -o /dev/null -H 'Metadata-Flavor: Google' \
      "$url/service-accounts/default/token" </dev/null >/dev/null 2>&1 \
      || { echo "$url does not answer root either, so the block cannot be proved there"; return 0; }
    rc=0
    runuser -u "$who" -- env -i PATH=/usr/bin:/bin curl -q --noproxy '*' -s -m 3 -o /dev/null \
      -H 'Metadata-Flavor: Google' "$url/service-accounts/default/token" </dev/null >/dev/null 2>&1 || rc=$?
    case "$rc" in
      7) ;;                                                            # refused by the guard: proved
      0) echo "$who got an answer from $url"; return 0 ;;
      *) echo "$who's request to $url ended with curl exit $rc, not 7 (refused), so the block is unproven"
         return 0 ;;
    esac
  done
}
# PROBE-END
if id -u "$NODE_USER" >/dev/null 2>&1; then
  if command -v runuser >/dev/null; then
    # shellcheck disable=SC2086 # the probe list is a space-separated list of URLs
    set -- $METADATA_PROBE_URLS
    if vm_has_v6; then set -- "$@" "$METADATA_V6_URL"; fi
    if why="$(metadata_unproven "$NODE_USER" "$@")" && [ -n "$why" ]; then
      refuse "$why. The node user could read the seat's secret itself; re-install the guard" \
        "(install-host-pusher.sh --apply) before any push"
    fi
  elif [ "$EUID" = 0 ] || [ "$PROVE_ONLY" = 1 ]; then
    refuse "no runuser here, so it cannot be proved that $NODE_USER is blocked from the metadata server"
  fi
elif [ "$PROVE_ONLY" = 1 ]; then
  refuse "there is no node user $NODE_USER here, so there is nothing to prove the guard against"
fi
if [ "$PROVE_ONLY" = 1 ]; then
  echo "host-push: guard proved: $NODE_USER is refused by the metadata server, which answers root"
  exit 0
fi

# ── the private dir + its trap ─────────────────────────────────────────────────────────────────────────
[ -d "$TMP_ROOT" ] && [ ! -L "$TMP_ROOT" ] || refuse "TMP_ROOT $TMP_ROOT is not a directory"
# sweep: a previous run KILLed before its trap could run leaves its dir behind — remove it if its process is gone
for d in "$TMP_ROOT"/mnem-host-push.*; do
  [ -d "$d" ] && [ ! -L "$d" ] && [ -O "$d" ] || continue
  pid="$(cat "$d/.pid" 2>/dev/null || true)"
  if ! [[ "$pid" =~ ^[0-9]+$ ]] || ! kill -0 "$pid" 2>/dev/null; then
    rm -rf -- "$d" && say "removed a stale private dir left by a killed run"
  fi
done

PRIV=""
CHILD=""
cleanup(){
  local rc=$?
  trap - EXIT TERM INT HUP
  if [ -n "$CHILD" ] && kill -0 "$CHILD" 2>/dev/null; then
    kill -TERM "$CHILD" 2>/dev/null || true       # chain-book.py turns TERM into SystemExit and unwinds
    local i=0
    while kill -0 "$CHILD" 2>/dev/null && [ "$i" -lt "$CHILD_GRACE" ]; do sleep 1; i=$((i + 1)); done
    kill -KILL "$CHILD" 2>/dev/null || true
    wait "$CHILD" 2>/dev/null || true
  fi
  if [ -n "$PRIV" ]; then rm -rf -- "$PRIV"; fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP

PRIV="$(mktemp -d "$TMP_ROOT/mnem-host-push.XXXXXXXX")"
chmod 700 "$PRIV"
echo "$$" > "$PRIV/.pid"
mkdir -m 700 "$PRIV/vault" "$PRIV/tmp"

# ── the secret: metadata token → Secret Manager → stdin of the materialiser ──────────────────────────
TOKEN="$(curl -sf --max-time 30 -H "Metadata-Flavor: Google" "$METADATA_URL/service-accounts/default/token" |
  "$PY" -I -c 'import json,sys; print(json.load(sys.stdin)["access_token"])' 2>/dev/null)" \
  || refuse "no service-account token from the metadata server"
[ -n "$TOKEN" ] || refuse "empty service-account token"
SM_URL="$SM_API/v1/projects/$SECRET_PROJECT/secrets/$SECRET_NAME/versions/latest:access"
if ! printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" |
     curl -sS -f --max-time 60 -K - "$SM_URL" |
     env -i PATH=/usr/bin:/bin HOME="$PRIV" TMPDIR="$PRIV/tmp" LANG=C.UTF-8 \
       "$PY" -I "$ARCHIVIST/host-push-vault.py" --vault "$PRIV/vault" --deployment "$DEPLOYMENT" \
         --seat-address "$SEAT_ADDRESS" --book "$BOOK"; then
  TOKEN=""
  refuse "could not materialise the seat's vault from secret $SECRET_NAME in $SECRET_PROJECT (see above)"
fi
TOKEN=""

# ── the push ─────────────────────────────────────────────────────────────────────────────────────────
# In the background + `wait`, so a TERM reaches this script's trap at once (bash defers a trap until a
# FOREGROUND child exits); the trap then forwards TERM to the push and removes the private dir.
env -i PATH=/usr/bin:/bin HOME="$PRIV" TMPDIR="$PRIV/tmp" LANG=C.UTF-8 \
  "$PY" -I "$ARCHIVIST/ops/chain-book.py" push-ranges "$RANGE_DIR" --vault "$PRIV/vault" \
    --deployment "$DEPLOYMENT" --identity "$SEAT_ADDRESS" --book "$BOOK" --channel "$CHANNEL" \
    --as "$PRIV/work" &
CHILD=$!
RC=0
wait "$CHILD" || RC=$?
CHILD=""
if [ "$RC" -ne 0 ]; then
  say "push-ranges failed (exit $RC)"
  exit "$RC"
fi
say "pushed $(basename "$RANGE_DIR") to book $BOOK on $DEPLOYMENT"
