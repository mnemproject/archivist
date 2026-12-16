#!/usr/bin/env bash
# arann — install the custodian pipeline as RESIDENT services (the durable form of the hand-started
# run-processor.sh / run-watcher.sh). The request PROCESSOR (services/autoapprover, uvicorn on
# 127.0.0.1) + the blockchain LISTENER (ops/watch-channels.py) come back automatically on reboot.
#
#   - macOS : per-user launchd agents in ~/Library/LaunchAgents (RunAtLoad + KeepAlive).
#   - Linux : per-user systemd units (--user; no root).
#
# The public INTAKE deploys separately (Cloud Run — it must be reachable by strangers). The INTELLIGENCE
# LOOP is a scheduled task (mnem-request-loop every ~30 min), not a resident daemon. This installs the two
# always-on local services only.
#
# Reads the SAME per-deployment runner scripts arann generates (run-processor.sh / run-watcher.sh) so the
# env + keys live in ONE place; the units just invoke them. Idempotent: overwrites its own unit files,
# touches nothing else, refuses an empty $ROOT.
#
# Usage:
#   ROOT=~/.mnem-archivist/<deployment>  ops/arann-install.sh
#   (expects $ROOT/run-processor.sh and $ROOT/run-watcher.sh to exist — arann writes them per deployment)
set -euo pipefail

ROOT="${ROOT:?set ROOT to the deployment workspace, e.g. ~/.mnem-archivist/<name>}"
[ -n "$ROOT" ] && [ -d "$ROOT" ] || { echo "ROOT '$ROOT' is not an existing directory" >&2; exit 1; }
ROOT="$(cd "$ROOT" && pwd)"
PROC="$ROOT/run-processor.sh"; WATCH="$ROOT/run-watcher.sh"
[ -x "$PROC" ] && [ -x "$WATCH" ] || {
  echo "expected executable $PROC and $WATCH — arann generates these per deployment; run its setup first" >&2
  exit 1; }
# Bake the ARCHIVE (deployment) name into the label so a custodian running several deployments on ONE
# machine gets distinct, identifiable units — com.mnem.arann.<name>.processor / .listener — instead of
# every deployment clobbering the same com.mnem.arann.{processor,listener}. The name defaults to the
# deployment workspace basename ($ROOT is always ~/.mnem-archivist/<name>); sanitize dot/space so the
# reverse-DNS label keeps a single trailing component (…​.<name>.processor), which the log-stem
# extraction (${label##*.}) still reads correctly.
NAME="${NAME:-$(basename "$ROOT")}"
NAME="${NAME//[^A-Za-z0-9-]/-}"
LABEL_PREFIX="${LABEL_PREFIX:-com.mnem.arann.$NAME}"
log_dir="$ROOT/logs"; mkdir -p "$log_dir"

os="$(uname -s)"
case "$os" in
  Darwin)
    AGENTS="$HOME/Library/LaunchAgents"; mkdir -p "$AGENTS"
    uid="$(id -u)"
    _loaded()  { launchctl print "gui/$uid/$1" >/dev/null 2>&1; }                           # <label> known to the domain?
    _running() { launchctl print "gui/$uid/$1" 2>/dev/null | grep -qE 'state = running'; }  # …and actually up (has a live pid)?
    _wait() {  # <predicate-fn> <label> [tries] — poll (0.2s steps) until the predicate holds; returns its final result
      local fn="$1" label="$2" tries="${3:-40}"
      while [ "$tries" -gt 0 ]; do "$fn" "$label" && return 0; sleep 0.2; tries=$((tries - 1)); done
      "$fn" "$label"
    }
    _wait_gone() {  # bootout is ASYNC — wait until <label> is fully torn down so its port is released before rebootstrap
      local label="$1" tries=40
      while _loaded "$label" && [ "$tries" -gt 0 ]; do sleep 0.2; tries=$((tries - 1)); done
      ! _loaded "$label"
    }
    write_plist() {  # <label> <runner>
      local label="$1" runner="$2" plist="$AGENTS/$1.plist" stem="${1##*.}"
      cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array><string>$runner</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$log_dir/$stem.out.log</string>
  <key>StandardErrorPath</key><string>$log_dir/$stem.err.log</string>
</dict></plist>
PLIST
      echo "wrote $plist"
      # Tear the old unit down and WAIT for it to fully release — bootstrapping before bootout completes is
      # the race behind gh#129: the old process still holds the port, so the new unit crash-loops on
      # EADDRINUSE (a stale duplicate), or bootstrap lands on a half-gone label and nothing comes up. The
      # old code's `|| true` then reported success either way. Here: wait for teardown, then bring it up and
      # VERIFY it reaches `running` — retry once (give a slow port release time), else FAIL LOUD (exit non-0).
      launchctl bootout "gui/$uid/$label" 2>/dev/null || true
      _wait_gone "$label" || { echo "  warning: $label still tearing down after grace; continuing" >&2; sleep 1; }
      local attempt
      for attempt in 1 2; do
        launchctl bootstrap "gui/$uid" "$plist" 2>/dev/null || launchctl load -w "$plist" 2>/dev/null || true
        if _wait _running "$label"; then echo "  up: $label (running)"; return 0; fi
        echo "  $label did not reach running on attempt $attempt; tearing down + retrying" >&2
        launchctl bootout "gui/$uid/$label" 2>/dev/null || true
        _wait_gone "$label" || true; sleep 1
      done
      echo "ERROR: $label failed to come up after bootstrap (gh#129). Last state:" >&2
      launchctl print "gui/$uid/$label" 2>&1 | grep -E 'state|last exit|path =' >&2 || echo "  (unit not loaded)" >&2
      return 1
    }
    write_plist "$LABEL_PREFIX.processor" "$PROC"
    write_plist "$LABEL_PREFIX.listener"  "$WATCH"
    echo "arann installed (launchd) — both units verified running. Status: launchctl print gui/$uid/$LABEL_PREFIX.processor | grep state"
    ;;
  Linux)
    UNITS="$HOME/.config/systemd/user"; mkdir -p "$UNITS"
    write_unit() {  # <name> <runner>
      local name="$1" runner="$2" unit="$UNITS/$1.service"
      cat > "$unit" <<UNIT
[Unit]
Description=arann $1 (mnem custodian devOps)
After=network-online.target
[Service]
ExecStart=$runner
WorkingDirectory=$ROOT
Restart=always
RestartSec=5
[Install]
WantedBy=default.target
UNIT
      echo "wrote $unit"
      systemctl --user daemon-reload
      systemctl --user reset-failed "$1.service" 2>/dev/null || true   # clear a prior crash-loop's failed state
      systemctl --user enable --now "$1.service"
      # enable --now can "succeed" while the service then crash-loops (Restart=always → active turns to
      # activating/failed) — verify it's genuinely active, retry once, else fail loud (gh#129 parity).
      local tries=25
      while [ "$tries" -gt 0 ] && ! systemctl --user is-active --quiet "$1.service"; do sleep 0.2; tries=$((tries - 1)); done
      if ! systemctl --user is-active --quiet "$1.service"; then
        systemctl --user restart "$1.service" 2>/dev/null || true; sleep 1
        systemctl --user is-active --quiet "$1.service" || {
          echo "ERROR: $1.service failed to become active (gh#129):" >&2
          systemctl --user status "$1.service" --no-pager -n 15 >&2 || true
          return 1; }
      fi
      echo "  up: $1.service (active)"
    }
    write_unit "$LABEL_PREFIX.processor" "$PROC"
    write_unit "$LABEL_PREFIX.listener"  "$WATCH"
    echo "arann installed (systemd --user) — both units verified active. Status: systemctl --user status $LABEL_PREFIX.processor"
    ;;
  *) echo "unsupported OS '$os'" >&2; exit 1;;
esac
