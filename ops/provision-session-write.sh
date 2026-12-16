#!/usr/bin/env bash
# Provision ONE app's session-write infrastructure (docs/app-session-write-pattern.md §12 W4):
# the per-app Cloud Tasks queue (the window commit triggers) + the app SA's queue-scoped enqueuer
# grant (without it the app's first tasks.create_named fails PermissionDenied), the daily janitor
# (Cloud Scheduler → /commit-window?sweep — belt-and-braces for windows whose task creation
# half-failed pre-ACK), the
# born-ephemeral lifecycle TTL on the app's sessions/ scratch prefix (the ONE place age rules are
# allowed — content-plane §3), the committer's storage.objects.list grant on that sessions/ prefix
# (a request-prefix IAM condition, §9 — NOT a resource.name condition; see step 4), and the OIDC
# invoker binding so ONLY the queue SA + the janitor can fire the committer. Idempotent:
# check-then-create; every gcloud mutation echoed before running.
#
#   provision-session-write.sh <PROJECT> <REGION> <APP_ID> <DEPLOYMENT> <COMMIT_URL> [TTL_DAYS]
#   provision-session-write.sh mnemchain asia-southeast1 loops mnemchain \
#       https://loops.mnem.com/commit-window 2
#
# §10 rule 5: TTL_DAYS (default 2) must cover the FULL task-retry horizon — the same single number
# as the orphan-GC grace (ops/orphan-gc.py --grace-hours); tighten both together or neither.
set -euo pipefail

PROJECT="${1:?usage: provision-session-write.sh <PROJECT> <REGION> <APP_ID> <DEPLOYMENT> <COMMIT_URL> [TTL_DAYS]}"
REGION="${2:?set REGION}"
APP_ID="${3:?set APP_ID (lowercase [a-z0-9-]+)}"
DEPLOYMENT="${4:?set DEPLOYMENT (the content bucket is gs://<DEPLOYMENT>-content)}"
COMMIT_URL="${5:?set COMMIT_URL (https://<app-host>/commit-window)}"
TTL_DAYS="${6:-2}"

if ! printf '%s' "$APP_ID" | grep -qE '^[a-z0-9-]+$'; then
  echo "APP_ID must be lowercase [a-z0-9-]+ (got: $APP_ID)" >&2; exit 1
fi

QUEUE="mnem-${APP_ID}-commits"
JANITOR="mnem-${APP_ID}-janitor"
SA="mnem-app-${APP_ID}@${PROJECT}.iam.gserviceaccount.com"     # the app's prefix-scoped SA (item 3's grant)
BUCKET="${DEPLOYMENT}-content"
SESSIONS_PREFIX="${APP_ID}/"    # TTL matches on the sessions/ marker within the app's prefix, below

echo "=== session-write infra: app=$APP_ID queue=$QUEUE janitor=$JANITOR ttl=${TTL_DAYS}d ==="

# 1 · the Cloud Tasks queue — named tasks give idempotent per-window triggers (§5 step 5)
if gcloud tasks queues describe "$QUEUE" --location "$REGION" --project "$PROJECT" >/dev/null 2>&1; then
  echo "  queue $QUEUE already exists — leaving in place"
else
  echo "+ gcloud tasks queues create $QUEUE --location $REGION --project $PROJECT"
  gcloud tasks queues create "$QUEUE" --location "$REGION" --project "$PROJECT" >/dev/null
fi

# 2 · the queue-scoped enqueuer grant — the app SA creates the named commit tasks (§5 step 5);
#     without this the app's FIRST tasks.create_named fails PermissionDenied (hit live on loops
#     2026-07-12). Queue-scoped, not project-wide: this SA may enqueue on ITS queue only.
if gcloud tasks queues get-iam-policy "$QUEUE" --location "$REGION" --project "$PROJECT" \
     --flatten="bindings[].members" \
     --filter="bindings.role:roles/cloudtasks.enqueuer AND bindings.members:serviceAccount:$SA" \
     --format="value(bindings.role)" 2>/dev/null | grep -q .; then
  echo "  enqueuer grant for $SA on $QUEUE already present — leaving in place"
else
  echo "+ gcloud tasks queues add-iam-policy-binding $QUEUE --member serviceAccount:$SA --role roles/cloudtasks.enqueuer"
  gcloud tasks queues add-iam-policy-binding "$QUEUE" --location "$REGION" --project "$PROJECT" \
    --member "serviceAccount:$SA" --role roles/cloudtasks.enqueuer >/dev/null
fi

# 3 · the daily janitor — should never find work (§7); OIDC as the app SA, like the queue's tasks
if gcloud scheduler jobs describe "$JANITOR" --location "$REGION" --project "$PROJECT" >/dev/null 2>&1; then
  echo "  janitor $JANITOR already exists — leaving in place"
else
  echo "+ gcloud scheduler jobs create http $JANITOR --schedule '17 4 * * *' --uri '$COMMIT_URL?sweep=1'"
  gcloud scheduler jobs create http "$JANITOR" --location "$REGION" --project "$PROJECT" \
    --schedule "17 4 * * *" --uri "${COMMIT_URL}?sweep=1" --http-method POST \
    --oidc-service-account-email "$SA" >/dev/null
fi

# 4 · the sessions/ lifecycle TTL — BORN-EPHEMERAL prefix only (content-plane §3: age rules are
#     banned on the content namespace; the sessions scratch is the deliberate exception). GCS
#     lifecycle matchesPrefix pins it to THIS app's session objects and nothing else.
LC=$(mktemp)
cat >"$LC" <<JSON
{"rule": [{"action": {"type": "Delete"},
           "condition": {"age": ${TTL_DAYS}, "matchesPrefix": ["${SESSIONS_PREFIX}"], "matchesSuffix": [".action"]}},
          {"action": {"type": "Delete"},
           "condition": {"age": ${TTL_DAYS}, "matchesPrefix": ["${SESSIONS_PREFIX}"], "matchesSuffix": [".committing", ".committed"]}}]}
JSON
echo "+ gcloud storage buckets update gs://$BUCKET --lifecycle-file <(sessions TTL ${TTL_DAYS}d, .action/.committing/.committed under ${SESSIONS_PREFIX} only)"
echo "  ⚠ lifecycle rules are BUCKET-WIDE config: this APPENDS by re-reading current rules is NOT done here."
echo "    Review the merged config before applying on a bucket that already carries lifecycle rules:"
echo "      gcloud storage buckets describe gs://$BUCKET --format='json(lifecycle)'"
gcloud storage buckets update "gs://$BUCKET" --project "$PROJECT" --lifecycle-file="$LC"
rm -f "$LC"

# 5 · the committer's LIST grant on the sessions/ scratch prefix (§9 — the ONE deliberate carve-out
#     from the content-plane no-list rule; the committer's collect_actions → list_keys enumerates a
#     window's .action objects). The committer runs as the app SA ($SA), the same identity that holds
#     create+get on the app prefix (provision-content-plane.sh grant).
#
#     WHY this is a REQUEST-PREFIX condition and NOT a resource.name condition: GCS evaluates
#     storage.objects.list at the BUCKET resource, never per-object, so an IAM condition on
#     resource.name (an OBJECT name) can NEVER match a list call — it silently DENIES with a 403
#     ("does not have storage.objects.list access on bucket …"). (create/get ARE object-scoped, so
#     their resource.name/prefix condition works — that's why the writer grant is fine.) The list
#     permission is instead gated on the request's list prefix: the built-in request attribute
#     api.getAttribute("storage.googleapis.com/objectListPrefix", "") must start with "<app>/". This
#     bounds enumeration to the app's own subtree; a sessions-only prefix isn't a static startsWith
#     (the book uuid sits between <app>/ and sessions/), so "<app>/" is the enforceable carve-out.
#     The comma inside getAttribute(…, …) breaks gcloud's inline `--condition expression=…,title=…`
#     parsing (it splits key=value pairs on commas), so the condition MUST be passed via
#     --condition-from-file.  (Confirmed live on loops 2026-07-12: the resource.name form 403s here.)
LIST_ROLE="mnemSessionLister"   # project custom-role id must be [a-zA-Z0-9_]+ (no hyphens), like mnemContentWriter
if gcloud iam roles describe "$LIST_ROLE" --project "$PROJECT" >/dev/null 2>&1; then
  echo "  role $LIST_ROLE already exists — leaving in place"
else
  echo "+ gcloud iam roles create $LIST_ROLE --project $PROJECT --permissions storage.objects.list --stage GA"
  gcloud iam roles create "$LIST_ROLE" --project "$PROJECT" \
    --permissions storage.objects.list --stage GA \
    --title "mnem session lister" \
    --description "storage.objects.list only — the session committer's enumeration of the sessions/ scratch prefix (app-session-write-pattern.md §9)" >/dev/null
fi

# The condition goes through a file (--condition-from-file), never inline: the getAttribute(…, "")
# comma would be mis-parsed by `--condition expression=…,title=…`. The file is YAML (JSON is valid
# YAML too); single-quote the expression so its embedded double quotes pass through verbatim.
COND=$(mktemp)
cat >"$COND" <<YAML
expression: 'api.getAttribute("storage.googleapis.com/objectListPrefix", "").startsWith("${APP_ID}/")'
title: mnem-app-${APP_ID}-sessions-list
description: 'committer list on the sessions/ scratch prefix (app-session-write-pattern.md §9); list is bucket-scoped, so it is gated on the request objectListPrefix, NOT resource.name'
YAML
echo "+ gcloud storage buckets add-iam-policy-binding gs://$BUCKET --project $PROJECT \\"
echo "      --member serviceAccount:$SA --role projects/$PROJECT/roles/$LIST_ROLE \\"
echo "      --condition-from-file=<tmp: objectListPrefix startsWith \"${APP_ID}/\">"
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --project "$PROJECT" \
  --member "serviceAccount:$SA" \
  --role "projects/$PROJECT/roles/$LIST_ROLE" \
  --condition-from-file="$COND" >/dev/null
rm -f "$COND"

# 6 · OIDC invoker binding — ONLY the queue's tasks (running as $SA) + the janitor may fire the
#     committer; the Cloud Run service must be deployed with --no-allow-unauthenticated for this
#     route (or route-level auth in the app). Grant run.invoker to the SA:
SERVICE="${APP_ID}-testnet"
echo "+ gcloud run services add-iam-policy-binding $SERVICE --region $REGION --member serviceAccount:$SA --role roles/run.invoker"
gcloud run services add-iam-policy-binding "$SERVICE" --region "$REGION" --project "$PROJECT" \
  --member "serviceAccount:$SA" --role roles/run.invoker >/dev/null || \
  echo "  (service $SERVICE not found yet — re-run after the first deploy)"

cat <<DONE

=== session-write infra for $APP_ID ===
  queue    : $QUEUE (region $REGION)      — the app's TaskClient targets this
  enqueuer : $SA — roles/cloudtasks.enqueuer on $QUEUE (queue-scoped)
  janitor  : $JANITOR (daily 04:17)       — POST ${COMMIT_URL}?sweep=1
  TTL      : ${TTL_DAYS}d on ${SESSIONS_PREFIX}**.action/.committing/.committed (born-ephemeral only)
  list     : $SA → $LIST_ROLE on gs://$BUCKET (objectListPrefix startsWith "${SESSIONS_PREFIX}" — §9 committer enumeration)
  invoker  : $SA on $SERVICE
Keep TTL ≥ the queue's max retry horizon AND ≥ ops/orphan-gc.py --grace-hours (§10 rule 5 — one number).
DONE
