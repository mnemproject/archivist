#!/usr/bin/env bash
# arann-tenant-env.sh — load the ONE tenant's brokered GCP SA + coords into the environment (FAIL-CLOSED).
#
# arann is single-tenant (skill: arann §"Single-tenant SA identity"). Its GCP identity is a least-privilege
# `arann-runner` SA key that mnem-administration brokered to a per-tenant path. This helper is `source`d by the
# runner scripts (run-processor.sh / run-watcher.sh) BEFORE exec, so the loop authenticates as that scoped SA
# and reads its coords from one place — never the control plane, never another tenant.
#
#   source ops/arann-tenant-env.sh <tenant-gcp-project>     # e.g. example-tenant-project
#
# On success it exports GOOGLE_APPLICATION_CREDENTIALS + GOOGLE_CLOUD_PROJECT and the tenant infra endpoints
# from tenant.json. On a MISSING SA key it returns non-zero and exports nothing — the caller must abort
# (arann never falls back to ambient gcloud ADC: that could reach other projects and breaks isolation).
#
# It reads ONLY ~/.mnem-administration/<project>/ for the named project. It does not list projects or peek at
# any other tenant's dir. The chain sudo key is NOT here — the runner reads MNEM_OPERATOR_MNEMONIC from the
# tenant's Secret Manager AS this SA, into env, never to disk.

_arann_tenant_env() {
  local project="${1:-}"
  if [ -z "$project" ]; then echo "arann-tenant-env: usage: source arann-tenant-env.sh <tenant-gcp-project>" >&2; return 2; fi
  local dir="$HOME/.mnem-administration/${project}"
  local key="${dir}/gcp-sa.json"
  local coords="${dir}/tenant.json"

  if [ ! -f "$key" ]; then
    echo "arann-tenant-env: FAIL-CLOSED — no brokered SA at $key" >&2
    echo "  arann is single-tenant and refuses ambient ADC. Have mnem-administration run:" >&2
    echo "    ops/ensure-tenant-sa.sh ${project}   (control-plane side)" >&2
    return 1
  fi
  export GOOGLE_APPLICATION_CREDENTIALS="$key"
  export GOOGLE_CLOUD_PROJECT="$project"

  # tenant infra endpoints from coords (only export keys that are present + non-empty)
  if [ -f "$coords" ] && command -v python3 >/dev/null 2>&1; then
    # emit `export MNEM_...=...` lines for the recognised coord fields, then eval them
    local exports
    exports="$(python3 - "$coords" <<'PY'
import json, shlex, sys
d = json.load(open(sys.argv[1]))
m = {
  "store_ref": "MNEM_CLOUD_STORE_REF",
  "index": "MNEM_SHARED_INDEX_URL",
  "media": "MNEM_MEDIA_URL",
  "relay_url": "MNEM_RELAY_URL",
  "rpc": "MNEM_RPC",
  "genesis": "MNEM_GENESIS",
  "custodian_ss58": "MNEM_CUSTODIAN_SS58",
  "request_book": "MNEM_REQUEST_BOOK",
  "request_channel": "MNEM_REQUEST_CHANNEL",
  "inventory_book": "MNEM_INVENTORY_BOOK",
  "inventory_channel": "MNEM_INVENTORY_CHANNEL",
}
for k, env in m.items():
    v = d.get(k)
    if v not in (None, ""):
        print(f"export {env}={shlex.quote(str(v))}")
PY
)"
    eval "$exports"
  fi
  echo "arann-tenant-env: scoped to ${project} (SA=$(basename "$key"))" >&2
  return 0
}

# When sourced with an arg, run it; when executed directly, validate + report.
if (return 0 2>/dev/null); then
  _arann_tenant_env "$@"
else
  set -euo pipefail
  _arann_tenant_env "$@" && { echo "OK: GOOGLE_APPLICATION_CREDENTIALS=$GOOGLE_APPLICATION_CREDENTIALS GOOGLE_CLOUD_PROJECT=$GOOGLE_CLOUD_PROJECT"; }
fi
