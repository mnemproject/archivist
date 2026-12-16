#!/bin/bash
# host-pusher-node-install.sh <commit> [--check-only] — the NODE side of install-host-pusher.sh. It is shipped
# in the upload (from the SAME pinned commit as everything else) and run as root over IAP from the unpacked
# upload dir; never run by hand on anything but a node.
#
# WHERE THINGS GO. Everything root executes for the second sink lives in ONE root-owned tree,
#     /opt/mnem-host-push/                       root:root 0755
#         host-push                              root:root 0755  (the wrapper backup-blocks.sh calls)
#         host-push.conf                         root:root 0644  (non-secret config)
#         backup-blocks.sh                       root:root 0755  (the root cron's script, same commit)
#         metadata-guard                         root:root 0755  (run at boot by mnem-metadata-guard.service)
#         archivist/<commit>/…                   root:root, dirs 0755, files 0644/0755, + its venv
# and NOT under /opt/mnem: node.sh makes /opt/mnem `mnem:mnem` (the chain-node user owns its binary and
# chainspec there), so anything root ran from under it could be swapped by the node user.
#
# THE TRUST CHECK (refuses before anything is written, and again after): every directory from / down to
# /opt/mnem-host-push, and every entry inside it, must be owned by root and NOT writable by group or other
# (a root-owned sticky directory such as /tmp is the one exception: nobody else can rename or replace an
# entry in it). When the node user exists it is also asked directly (`runuser -u mnem -- test -w`), which
# catches an ACL that the mode bits do not show. A tree the node user can write is never installed over.
#
# THE METADATA GUARD. The VM's service account can read the seat's secret, and any process that reaches the
# metadata server gets that account's token. So, before the pusher is installed, this installs and starts
# /etc/systemd/system/mnem-metadata-guard.service (persistent: enabled, run at every boot before mnem-node),
# which REJECTs the node user's packets to 169.254.169.254 (and fd20:ce::254) by socket owner, and then
# PROVES it: `runuser -u mnem -- curl … /computeMetadata/v1/instance/service-accounts/default/token` must
# fail. If the node user can still get a token, it refuses. host-push repeats that proof at every run.
#
# THE LOG. /var/log/mnem-backup.log (root's cron appends to it) is created, or reset, root:root 0600.
#
# --check-only runs the trust check and exits (0 = trusted). HOST_PUSH_ROOT and HOST_PUSH_NODE_USER exist for
# the tests; sudo resets the environment, so the real install always uses the defaults.
set -euo pipefail
umask 022

ROOT="${HOST_PUSH_ROOT:-/opt/mnem-host-push}"
NODE_USER="${HOST_PUSH_NODE_USER:-mnem}"
SHA="${1:-}"; CHECK_ONLY=0
[ "${2:-}" = "--check-only" ] && CHECK_ONLY=1
HERE="$(cd "$(dirname "$0")" && pwd)"
refuse(){ echo "REFUSED: $*" >&2; exit 2; }
GUARD_UNIT=/etc/systemd/system/mnem-metadata-guard.service
GUARD_STAMP_NAME=guard-installed-at       # epoch seconds the guard was first PROVED; the IAM grant waits 1 h on it

guard_unit(){ # the unit text. EARLY and REQUIRED: no default dependencies, ordered before the network, cron,
  # at and mnem-node, so nothing the node user starts at boot (an @reboot job, the node itself) can race it
  # to the metadata server; RequiredBy=mnem-node.service, so the node does not start if the guard fails.
  # AFTER the distro's firewall loaders (netfilter-persistent, ufw, firewalld; After= on an absent unit is a
  # no-op), so a ruleset they restore or flush at boot cannot wipe the guard's rule after it is in.
  printf '%s\n' \
    '[Unit]' \
    "Description=Keep the chain-node user ($NODE_USER) off the GCE metadata server (host pusher)" \
    'DefaultDependencies=no' \
    'After=local-fs.target netfilter-persistent.service ufw.service firewalld.service' \
    'Wants=network-pre.target' \
    'Before=network-pre.target cron.service atd.service mnem-node.service' \
    '' '[Service]' 'Type=oneshot' 'RemainAfterExit=yes' \
    "ExecStart=$ROOT/metadata-guard $NODE_USER" \
    '' '[Install]' 'WantedBy=multi-user.target' 'RequiredBy=mnem-node.service'
}
if [ "${1:-}" = "--print-guard-unit" ]; then guard_unit; exit 0; fi
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || refuse "bad commit"
[[ "$ROOT" =~ ^/[A-Za-z0-9._/-]+[A-Za-z0-9._-]$ ]] || refuse "bad root $ROOT"
DEST="$ROOT/archivist/$SHA"

# TRUST-CHECK-BEGIN (kept identical in host-push.sh; tests/test_host_pusher.py compares the two)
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

node_user_can_write(){ # node_user_can_write <path> → 0 when the node user can write it (ACLs included)
  [ "$EUID" = 0 ] && id -u "$NODE_USER" >/dev/null 2>&1 || return 1
  if command -v runuser >/dev/null; then runuser -u "$NODE_USER" -- test -w "$1"
  else sudo -n -u "$NODE_USER" test -w "$1"; fi
}

check_tree(){ # check_tree <when> — refuse unless ROOT (and every directory above it) is root's alone
  local bad p
  [ -d "$(dirname "$ROOT")" ] || refuse "$(dirname "$ROOT") does not exist"
  bad="$(path_untrusted "$(dirname "$ROOT")")" \
    && refuse "$1: $bad can be changed by a user other than root, so the pusher under it could be replaced"
  if [ -e "$ROOT" ] || [ -L "$ROOT" ]; then
    bad="$(path_untrusted "$ROOT")" && refuse "$1: $bad can be changed by a user other than root"
    bad="$(tree_untrusted "$ROOT")"
    [ -z "$bad" ] || refuse "$1: $bad (under $ROOT) is not root's alone (owned by another user, or group/other" \
      "writable); refusing to install over a tree another user can write. Inspect it and remove $ROOT by hand"
  fi
  p="$ROOT"; [ -e "$p" ] || p="$(dirname "$ROOT")"
  while :; do
    if node_user_can_write "$p"; then refuse "$1: the node user $NODE_USER can write $p"; fi
    [ "$p" = / ] && break
    p="$(dirname "$p")"
  done
}

check_tree "before install"
if [ "$CHECK_ONLY" = 1 ]; then echo "trusted: $ROOT and every directory above it are root's alone"; exit 0; fi
[ "$EUID" = 0 ] || refuse "run as root (install-host-pusher.sh runs it with sudo over IAP)"
id -u "$NODE_USER" >/dev/null 2>&1 || refuse "there is no node user $NODE_USER on this VM"
command -v runuser >/dev/null || refuse "runuser (util-linux) is needed to prove the metadata guard"

python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || refuse "the node's python3 is older than 3.11 (the archivist needs 3.11+)"
install -d -o root -g root -m 0755 "$ROOT" "$ROOT/archivist"

# ── the metadata guard: persistent, started now, and proved ─────────────────────────────────────────────
install -m 0755 -o root -g root "$HERE/metadata-guard.sh" "$ROOT/metadata-guard"
guard_unit > "$GUARD_UNIT.tmp"
chown root:root "$GUARD_UNIT.tmp"; chmod 0644 "$GUARD_UNIT.tmp"; mv -f "$GUARD_UNIT.tmp" "$GUARD_UNIT"
systemctl daemon-reload
systemctl enable mnem-metadata-guard.service >/dev/null
# apply the rules NOW by running the guard directly (idempotent), then start the unit: NOT `restart`, which
# would also restart mnem-node (it Requires the guard)
"$ROOT/metadata-guard" "$NODE_USER" || refuse "the metadata guard failed (above); nothing more is installed"
systemctl start mnem-metadata-guard.service || refuse "mnem-metadata-guard.service failed (journalctl -u mnem-metadata-guard)"
set -- http://169.254.169.254/computeMetadata/v1/instance http://metadata.google.internal/computeMetadata/v1/instance
if vm_has_v6; then set -- "$@" "$METADATA_V6_URL"; fi
if why="$(metadata_unproven "$NODE_USER" "$@")" && [ -n "$why" ]; then
  refuse "$why; the node user could read the seat's secret, so nothing more is installed (the guard is in $GUARD_UNIT)"
fi
STAMP="$ROOT/$GUARD_STAMP_NAME"
if [ ! -f "$STAMP" ] || [ -L "$STAMP" ]; then
  rm -f -- "$STAMP"; date +%s > "$STAMP.tmp"; chown root:root "$STAMP.tmp"; chmod 0644 "$STAMP.tmp"; mv -f "$STAMP.tmp" "$STAMP"
fi
echo "metadata guard: $NODE_USER cannot reach the metadata server (proved); persistent via $GUARD_UNIT;" \
  "in place since $(cat "$STAMP") (epoch s)"

# ── no scheduled jobs for the node user: an @reboot job is how it would race the guard at boot ────────
if crontab -l -u "$NODE_USER" >/dev/null 2>&1; then
  refuse "$NODE_USER has a crontab; inspect it and remove it (crontab -r -u $NODE_USER) before installing"
fi
for f in /etc/cron.deny /etc/at.deny; do
  [ -L "$f" ] && refuse "$f is a symlink"
  [ -e "$f" ] || install -m 0644 -o root -g root /dev/null "$f"
  grep -qxF "$NODE_USER" "$f" || echo "$NODE_USER" >> "$f"
done
for f in /etc/cron.allow /etc/at.allow; do       # an allow list wins over the deny list: take the user off it
  if [ -f "$f" ] && grep -qxF "$NODE_USER" "$f"; then sed -i "/^${NODE_USER}\$/d" "$f"; fi
done

# ── the cron's log: root's alone ──────────────────────────────────────────────────────────────────────
LOG=/var/log/mnem-backup.log
[ -L "$LOG" ] && refuse "$LOG is a symlink"
[ -e "$LOG" ] || install -m 0600 -o root -g root /dev/null "$LOG"
chown root:root "$LOG"; chmod 0600 "$LOG"
if [ -f "$DEST/.installed" ]; then
  cmp -s "$DEST/MANIFEST.json" "$HERE/ship/MANIFEST.json" \
    || refuse "$DEST exists with a different manifest; it is never overwritten"
  echo "$DEST already installed (same manifest); keeping it"
else
  rm -rf -- "$DEST"                       # an unfinished earlier install (no .installed marker)
  install -d -o root -g root -m 0755 "$DEST"
  tar -x --no-same-owner --no-same-permissions -C "$DEST" -f "$HERE/ship/tree.tar"
  cp "$HERE/ship/MANIFEST.json" "$HERE/ship/requirements.txt" "$DEST/"
  # --copies: the interpreter is a file IN the tree, so the tree check (which refuses a symlink out of the
  # tree) covers it too
  python3 -m venv --copies "$DEST/venv" \
    || { rm -rf -- "$DEST"; refuse "python3 -m venv failed (install the python3-venv package)"; }
  # mnem-core by hash from the shipped wheelhouse (its locked deps first, then the pinned wheel from the directory only)
  [ -f "$HERE/ship/_wheels/mnem-core.txt" ] || { rm -rf -- "$DEST"; refuse "ship/_wheels/mnem-core.txt is missing"; }
  "$DEST/venv/bin/python" -m pip install --quiet --no-cache-dir --disable-pip-version-check --require-hashes \
    -r "$HERE/ship/_wheels/mnem-core-deps.lock" \
    && "$DEST/venv/bin/python" -m pip install --quiet --no-cache-dir --disable-pip-version-check --no-index \
    --find-links "$HERE/ship/_wheels" --no-deps --require-hashes -r "$HERE/ship/_wheels/mnem-core.txt" \
    || { rm -rf -- "$DEST"; refuse "installing the pinned mnem-core failed"; }
  "$DEST/venv/bin/python" -m pip install --quiet --no-cache-dir --disable-pip-version-check \
    -r "$DEST/requirements.txt"
  "$DEST/venv/bin/python" -m pip freeze --disable-pip-version-check > "$DEST/FROZEN.txt"
  "$DEST/venv/bin/python" -I "$DEST/ops/chain-book.py" --help >/dev/null
  "$DEST/venv/bin/python" -I -c 'import substrateinterface, blake3, cryptography, mnem_core'
  chown -R root:root "$DEST"; chmod -R go-w "$DEST"
  touch "$DEST/.installed"
fi
install -m 0755 -o root -g root "$HERE/host-push" "$ROOT/host-push"
install -m 0644 -o root -g root "$HERE/host-push.conf" "$ROOT/host-push.conf"
install -m 0755 -o root -g root "$HERE/backup-blocks.sh" "$ROOT/backup-blocks.sh"
check_tree "after install"
for old in /opt/mnem/host-push /opt/mnem/host-push.conf /opt/mnem/archivist; do
  if [ -e "$old" ]; then
    echo "NOTE: $old is from an earlier layout and is NOT used; remove it (root runs nothing under /opt/mnem)"
  fi
done
echo "installed $DEST, $ROOT/host-push, $ROOT/host-push.conf, $ROOT/backup-blocks.sh and $ROOT/metadata-guard (all root:root)"
