#!/bin/bash
# Launcher for the on-node index push-watcher (services/index/ops/push-watcher.py).
#
# Runs the watcher as a --name'd docker container so systemd owns EXACTLY ONE instance. Without --name
# each `docker run` (foreground, a child of dockerd — not the service cgroup) is orphaned on restart:
# `systemctl restart` kills the docker CLIENT but leaves the container running under dockerd and starts
# another. That leak accumulated THREE concurrent watchers over six weeks (incident 2026-09-03), which
# duplicated every projection-event and raced the ACL cursor (flapping /acl/heartbeat 200/403). The unit
# (mnem-index-push.service) force-cleans the named container on start/stop so this can't recur.
#
# The runtime signing key is fetched from Secret Manager here at boot — it is NEVER stored in the unit or
# this file. Everything else is non-secret deployment config (a public ss58, the index URL, the secret's
# NAME) and is fine to keep in the repo; edit the block below for your tenant before
# copying it to the node (the values are placeholders).
set -euo pipefail

IMAGE="asia-southeast1-docker.pkg.dev/mnem-administration/mnem-images/custodian-session:latest"
PROJECT="<tenant-gcp-project>"
INDEX_URL="https://<tenant-gcp-project>.as.r.appspot.com"
MNEM_RPC="ws://127.0.0.1:9944"
MNEM_CUSTODIAN_SS58="<custodian ss58>"   # projection scope: books this custodian AUTHORS
RUNTIME_KEY_SECRET="session-runtime-key"
PUSH_INTERVAL="30"
CONTAINER_NAME="mnem-index-push"
WATCHER_PY="/opt/mnem/push_watcher.py"

RK=$(/snap/bin/gcloud secrets versions access latest --secret="$RUNTIME_KEY_SECRET" --project="$PROJECT")
exec /usr/bin/docker run --rm --name "$CONTAINER_NAME" --network host -v "$WATCHER_PY:/tmp/w.py" \
  -e INDEX_URL="$INDEX_URL" \
  -e MNEM_RPC="$MNEM_RPC" \
  -e MNEM_CUSTODIAN_SS58="$MNEM_CUSTODIAN_SS58" \
  -e PUSH_INTERVAL="$PUSH_INTERVAL" \
  -e MNEM_PUSH_MNEMONIC="$RK" \
  "$IMAGE" python /tmp/w.py
