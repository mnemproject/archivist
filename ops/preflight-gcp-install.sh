#!/usr/bin/env bash
# Preflight ONE mnem app's GCP install — mechanically run the CHECKABLE guards from the
# mnem-gcp-deploy footgun ledger (skills/mnem-gcp-deploy/SKILL.md §7), so a ledgered footgun is a
# failed preflight instead of a live 500. The ledger exists because these bit in production AFTER
# being written down; this script makes it executable rather than advisory. READ-ONLY: every check
# is a describe / get-iam-policy / GET — nothing here mutates.
#
#   preflight-gcp-install.sh <PROJECT> <REGION> <APP_ID> <DEPLOYMENT> [SERVICE] [APP_URL]
#
#     SERVICE defaults to <APP_ID>-testnet (provision-session-write.sh's naming).
#     APP_URL (e.g. https://<app>.<domain>) adds the live status-route smoke (§5 step 1).
#
# Ledger row → check:
#   #4  queue exists AND the app SA holds roles/cloudtasks.enqueuer ON THE QUEUE (queue-scoped —
#       creating the queue does not grant enqueue; hit live 2026-07-12)
#   #3  the app SA's sessions LIST grant is conditioned on objectListPrefix, NEVER resource.name
#       (a resource.name condition silently denies every list call)
#   #1  the CURRENT revision did not silently DROP secret env/volumes vs the PRIOR revision
#       (the --set-secrets replace trap)
#   §4d the app SA can access every secret the current revision mounts (secretAccessor)
#   §4  queue / service / GCP_REGION agree on ONE region
#   §4c the app SA holds run.invoker on the service (the queue-OIDC + janitor gate)
#   #2  stale-wheel staleness is NOT machine-checkable from outside — if APP_URL is given the
#       status route is probed; either way, run §5's one-real-write-path smoke after deploy.
#
# Exit: 0 = all hard checks pass (warnings allowed), 1 = at least one ❌.
set -uo pipefail

PROJECT="${1:?usage: preflight-gcp-install.sh <PROJECT> <REGION> <APP_ID> <DEPLOYMENT> [SERVICE] [APP_URL]}"
REGION="${2:?set REGION}"
APP_ID="${3:?set APP_ID (lowercase [a-z0-9-]+)}"
DEPLOYMENT="${4:?set DEPLOYMENT (the content bucket is gs://<DEPLOYMENT>-content)}"
SERVICE="${5:-${APP_ID}-testnet}"
APP_URL="${6:-}"

if ! printf '%s' "$APP_ID" | grep -qE '^[a-z0-9-]+$'; then
  echo "APP_ID must be lowercase [a-z0-9-]+ (got: $APP_ID)" >&2; exit 1
fi

QUEUE="mnem-${APP_ID}-commits"
SA="mnem-app-${APP_ID}@${PROJECT}.iam.gserviceaccount.com"
BUCKET="${DEPLOYMENT}-content"

PASS=0; WARN=0; FAIL=0
ok()   { echo "  ✅ $1"; PASS=$((PASS+1)); }
warn() { echo "  ⚠️  $1"; WARN=$((WARN+1)); }
bad()  { echo "  ❌ $1"; FAIL=$((FAIL+1)); }

echo "=== preflight: app=$APP_ID service=$SERVICE bucket=gs://$BUCKET queue=$QUEUE ==="

# ── §0 / ledger #46 · the SYNTAX FLOOR (no GCP needed, so it runs first) ────────────────────────
# Source that parses for the author and not for the deploy image is unimportable in production while
# every other check here passes. Cheapest possible failure, so it is the first thing asked.
SFLOOR="$(dirname "$0")/check-syntax-floor.py"
if [ -x "$SFLOOR" ]; then
  if SFOUT=$("$SFLOOR" --quiet 2>&1); then
    ok "§0 every service source parses at the python floor (ledger #46)"
  else
    bad "§0 source does not parse at the python floor — unimportable in the deployed image (ledger #46): $(printf '%s' "$SFOUT" | head -c 300)"
  fi
else
  warn "§0 ops/check-syntax-floor.py not found or not executable — the ledger-#46 guard did not run"
fi

# ── ledger #4 · Cloud Tasks: queue exists + queue-scoped enqueuer grant ─────────────────────────
if ! gcloud tasks queues describe "$QUEUE" --location "$REGION" --project "$PROJECT" >/dev/null 2>&1; then
  bad "#4 queue $QUEUE not found in $REGION — run ops/provision-session-write.sh"
else
  HIT=$(gcloud tasks queues get-iam-policy "$QUEUE" --location "$REGION" --project "$PROJECT" \
          --flatten="bindings[].members" \
          --filter="bindings.role:roles/cloudtasks.enqueuer AND bindings.members:serviceAccount:${SA}" \
          --format="value(bindings.role)" 2>/dev/null || true)
  if [ -n "$HIT" ]; then
    ok "#4 $SA holds cloudtasks.enqueuer on $QUEUE"
  else
    bad "#4 NO enqueuer grant on $QUEUE for $SA — first tasks.create will PermissionDenied; re-run ops/provision-session-write.sh (step 2)"
  fi
fi

# ── ledger #3 · GCS list: objectListPrefix condition, never resource.name ───────────────────────
BUCKET_POLICY=$(gcloud storage buckets get-iam-policy "gs://$BUCKET" --project "$PROJECT" --format=json 2>/dev/null || true)
if [ -z "$BUCKET_POLICY" ]; then
  bad "#3 cannot read IAM policy of gs://$BUCKET (bucket missing, or caller lacks getIamPolicy)"
else
  LIST_VERDICT=$(printf '%s' "$BUCKET_POLICY" | python3 -c '
import json, sys
sa = "serviceAccount:" + sys.argv[1]
verdict = "none"
for b in json.load(sys.stdin).get("bindings", []):
    if sa not in b.get("members", []):
        continue
    expr = (b.get("condition") or {}).get("expression", "")
    lister = "objects.list" in b.get("role", "") or "Lister" in b.get("role", "")
    if "objectListPrefix" in expr and (lister or verdict == "none"):
        verdict = "prefix"
    elif lister and "resource.name" in expr:
        verdict = "trap"; break
print(verdict)' "$SA")
  case "$LIST_VERDICT" in
    prefix) ok "#3 list grant for $SA is conditioned on objectListPrefix" ;;
    trap)   bad "#3 list grant for $SA is conditioned on resource.name — GCS evaluates list at the BUCKET, this SILENTLY DENIES; rebind via --condition-from-file on objectListPrefix (SKILL.md §3)" ;;
    none)   warn "#3 no list grant found for $SA on gs://$BUCKET — fine ONLY if the app never enumerates; a session-write committer needs it (provision-session-write.sh step 4)" ;;
  esac
fi

# ── revision-dependent checks (#1, §4d, §4, §4c) ─────────────────────────────────────────────────
REVS=$(gcloud run revisions list --service "$SERVICE" --region "$REGION" --project "$PROJECT" \
         --sort-by="~metadata.creationTimestamp" --limit 2 --format="value(metadata.name)" 2>/dev/null || true)
CUR=$(printf '%s\n' "$REVS" | sed -n 1p); PREV=$(printf '%s\n' "$REVS" | sed -n 2p)

# Extract "secret-bound env names | secret names | GCP_REGION value" from one revision.
rev_secrets() {  # $1 = revision name; prints three lines: envnames, secretnames, region
  gcloud run revisions describe "$1" --region "$REGION" --project "$PROJECT" --format=json 2>/dev/null | python3 -c '
import json, sys
spec = json.load(sys.stdin).get("spec", {})
c = (spec.get("containers") or [{}])[0]
env_names, secret_names, region = [], [], ""
for e in c.get("env", []):
    ref = (e.get("valueFrom") or {}).get("secretKeyRef")
    if ref:
        env_names.append(e.get("name", "")); secret_names.append(ref.get("name", ""))
    elif e.get("name") == "GCP_REGION":
        region = e.get("value", "")
for v in spec.get("volumes", []):
    if v.get("secret"):
        env_names.append("volume:" + v.get("name", "")); secret_names.append(v["secret"].get("secretName", ""))
print(",".join(sorted(set(env_names)))); print(",".join(sorted(set(secret_names)))); print(region)'
}

if [ -z "$CUR" ]; then
  warn "service $SERVICE has no revisions in $REGION — skipping #1/§4d/§4c/region checks; re-run this preflight AFTER the first deploy"
else
  CUR_INFO=$(rev_secrets "$CUR")
  CUR_BINDINGS=$(printf '%s\n' "$CUR_INFO" | sed -n 1p)
  CUR_SECRETS=$(printf '%s\n' "$CUR_INFO" | sed -n 2p)
  CUR_REGION_ENV=$(printf '%s\n' "$CUR_INFO" | sed -n 3p)

  # ledger #1 · dropped-secret diff against the prior revision
  if [ -z "$PREV" ]; then
    warn "#1 only one revision ($CUR) — no prior revision to diff secrets against"
  else
    PREV_BINDINGS=$(rev_secrets "$PREV" | sed -n 1p)
    DROPPED=$(python3 -c '
import sys
prev = set(filter(None, sys.argv[1].split(",")))
cur = set(filter(None, sys.argv[2].split(",")))
print(",".join(sorted(prev - cur)))' "$PREV_BINDINGS" "$CUR_BINDINGS")
    if [ -n "$DROPPED" ]; then
      bad "#1 revision $CUR DROPPED secret bindings present in $PREV: $DROPPED — the --set-secrets replace trap; redeploy with --update-secrets (SKILL.md §2)"
    else
      ok "#1 $CUR carries every secret binding of $PREV (${CUR_BINDINGS:-none})"
    fi
  fi

  # §4d · secretAccessor on every mounted secret, granted PER SECRET. A project-level grant lets the SA read
  # every secret in the project (the #1035/#1102 lesson), so it FAILS here rather than counting as coverage.
  PROJ_GRANT=$(gcloud projects get-iam-policy "$PROJECT" \
                 --flatten="bindings[].members" \
                 --filter="bindings.role:roles/secretmanager.secretAccessor AND bindings.members:serviceAccount:${SA}" \
                 --format="value(bindings.role)" 2>/dev/null || true)
  if [ -z "$CUR_SECRETS" ]; then
    warn "§4d revision $CUR mounts no secrets — expected only for a config-free app"
  elif [ -n "$PROJ_GRANT" ]; then
    bad "§4d $SA holds secretAccessor on the WHOLE PROJECT (it can read every secret there): grant it on each of $CUR_SECRETS with \`gcloud secrets add-iam-policy-binding <secret> --member serviceAccount:$SA --role roles/secretmanager.secretAccessor --project $PROJECT\`, then remove the project-level binding"
  else
    MISSING=""
    IFS=',' read -ra SLIST <<< "$CUR_SECRETS"
    for S in "${SLIST[@]}"; do
      GRANT=$(gcloud secrets get-iam-policy "$S" --project "$PROJECT" \
                --flatten="bindings[].members" \
                --filter="bindings.role:roles/secretmanager.secretAccessor AND bindings.members:serviceAccount:${SA}" \
                --format="value(bindings.role)" 2>/dev/null || true)
      [ -z "$GRANT" ] && MISSING="${MISSING:+$MISSING,}$S"
    done
    if [ -n "$MISSING" ]; then
      bad "§4d $SA lacks secretAccessor on: $MISSING — the revision won't boot under this SA; gcloud secrets add-iam-policy-binding <secret> --member serviceAccount:$SA --role roles/secretmanager.secretAccessor"
    else
      ok "§4d $SA holds secretAccessor on every mounted secret ($CUR_SECRETS)"
    fi
  fi

  # §4 · one region everywhere (queue location already proven = $REGION by the describe above)
  if [ -z "$CUR_REGION_ENV" ]; then
    warn "§4 GCP_REGION env not set on $CUR — tasks.create can succeed yet never deliver on a region mismatch; set GCP_REGION=$REGION"
  elif [ "$CUR_REGION_ENV" != "$REGION" ]; then
    bad "§4 region mismatch: GCP_REGION=$CUR_REGION_ENV on $CUR but queue/service live in $REGION"
  else
    ok "§4 queue, service, and GCP_REGION agree on $REGION"
  fi

  # §4c · run.invoker on the service for the app SA (queue OIDC + janitor fire the committer as $SA)
  INVOKER=$(gcloud run services get-iam-policy "$SERVICE" --region "$REGION" --project "$PROJECT" \
              --flatten="bindings[].members" \
              --filter="bindings.role:roles/run.invoker AND bindings.members:serviceAccount:${SA}" \
              --format="value(bindings.role)" 2>/dev/null || true)
  if [ -n "$INVOKER" ]; then
    ok "§4c $SA holds run.invoker on $SERVICE"
  else
    bad "§4c $SA lacks run.invoker on $SERVICE — queue tasks + janitor can't fire the committer; re-run ops/provision-session-write.sh (its step 5 no-ops until the service exists)"
  fi
fi

# ── §5 / ledger #2 · live smoke (only if APP_URL given) ─────────────────────────────────────────
if [ -n "$APP_URL" ]; then
  BODY=$(curl -fsS --max-time 15 "${APP_URL%/}/" 2>/dev/null || true)
  if [ -z "$BODY" ]; then
    bad "§5 status route ${APP_URL%/}/ unreachable or non-2xx — read the logs per SKILL.md §6, don't guess"
  else
    ok "§5 status route answers: $(printf '%s' "$BODY" | head -c 120)"
  fi
else
  warn "§5 no APP_URL given — after deploy, smoke the LIVE packaged form: GET / then ONE real direct-SA write path (ledger #2, the stale-wheel trap, is only catchable live)"
fi

echo "=== preflight: $PASS passed, $WARN warnings, $FAIL failed ==="
[ "$FAIL" -eq 0 ]
