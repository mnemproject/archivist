#!/usr/bin/env bash
# Provision the TWO-BUCKET shared content store for a deployment (content-plane-simplification.md §3):
# exactly two buckets regardless of app count — a PRIVATE sealed content bucket + a PUBLIC serving mirror —
# plus the custom "append-only by IAM construction" role, and a per-app prefix GRANT. Idempotent: every
# action is check-then-create, so a re-run over an already-provisioned deployment is a no-op that only
# re-echoes what it found. NEVER echoes secrets; echoes every gcloud mutation BEFORE running it.
#
#   provision-content-plane.sh <PROJECT> <DEPLOYMENT> <REGION>                 # provision the two buckets + role
#   provision-content-plane.sh <PROJECT> <DEPLOYMENT> <REGION> grant <APP_ID> <SA_EMAIL>
#                                                                              # bind an app SA to its prefix
#   provision-content-plane.sh mnemchain mnemchain asia-southeast1
#   provision-content-plane.sh mnemchain mnemchain asia-southeast1 grant loops -   # mint the SA too ("-")
#
# §3 model, pinned here:
#   * gs://<DEPLOYMENT>-content  — PRIVATE: uniform bucket-level access + public-access-prevention enforced.
#   * gs://<DEPLOYMENT>-public   — uniform access; allUsers = roles/storage.legacyObjectReader (objects.get
#                                  WITHOUT objects.list — the §7 F14 rule; objectViewer would leak `list`).
#   * mnemContentWriter (custom role) — EXACTLY storage.objects.create + storage.objects.get: no delete
#                                  (⇒ write-once names, §3 "No delete ⇒ no overwrite") and no list
#                                  (§3 "Append-only by IAM construction"; readers tree-walk, never enumerate).
#   * grant — bind the SA to mnemContentWriter ON the content bucket, CONDITIONED to the app's own prefix
#             (§3 "Prefix grants"). UNIFORM bucket-level access is REQUIRED for IAM conditions on
#             `resource.name` to take effect — that's why (a) enforces it on both buckets.
set -euo pipefail

PROJECT="${1:?usage: provision-content-plane.sh <PROJECT> <DEPLOYMENT> <REGION> [grant <APP_ID> <SA_EMAIL>]}"
DEPLOYMENT="${2:?set DEPLOYMENT (buckets are gs://<DEPLOYMENT>-content and gs://<DEPLOYMENT>-public)}"
REGION="${3:?set REGION, e.g. asia-southeast1}"
ACTION="${4:-provision}"

CONTENT_BUCKET="${DEPLOYMENT}-content"
PUBLIC_BUCKET="${DEPLOYMENT}-public"
# The custom role id (project-scoped). A gcloud custom-role id must be [a-zA-Z0-9_]+ — no hyphens.
WRITER_ROLE="mnemContentWriter"

echo "=== content plane: project=$PROJECT deployment=$DEPLOYMENT region=$REGION action=$ACTION ==="

# ---- a bucket, made once: uniform access (+ optional public-access-prevention) -----------------------------
ensure_bucket() {
  local bucket="$1" pap="$2"      # pap = "enforced" (private) | "inherited" (public)
  # gcloud storage's --public-access-prevention is a BOOLEAN flag (--[no-]public-access-prevention),
  # not a valued one (that's the gsutil-era shape) — map our enforced/inherited vocabulary onto it.
  local pap_flag="--public-access-prevention"
  if [ "$pap" = "inherited" ]; then pap_flag="--no-public-access-prevention"; fi
  if gcloud storage buckets describe "gs://$bucket" --project "$PROJECT" >/dev/null 2>&1; then
    echo "  bucket gs://$bucket already exists — leaving in place"
  else
    echo "+ gcloud storage buckets create gs://$bucket --project $PROJECT --location $REGION \\"
    echo "      --uniform-bucket-level-access $pap_flag"
    gcloud storage buckets create "gs://$bucket" --project "$PROJECT" --location "$REGION" \
      --uniform-bucket-level-access "$pap_flag"
  fi
  # Re-assert the invariants even on an existing bucket (idempotent; a pre-existing bucket may predate these).
  # Uniform access is load-bearing: IAM conditions on resource.name only apply under uniform bucket-level access.
  echo "+ gcloud storage buckets update gs://$bucket --project $PROJECT --uniform-bucket-level-access \\"
  echo "      $pap_flag"
  gcloud storage buckets update "gs://$bucket" --project "$PROJECT" \
    --uniform-bucket-level-access "$pap_flag"
}

provision() {
  # (a) the two buckets — private content (public access PREVENTED), public mirror (prevention off so
  #     allUsers can be bound in (b)). Both uniform, so the prefix conditions in `grant` are enforceable.
  ensure_bucket "$CONTENT_BUCKET" enforced
  ensure_bucket "$PUBLIC_BUCKET"  inherited

  # (b) allUsers on the public bucket: legacyObjectReader = objects.get ONLY, never objects.list (§7 F14 —
  #     objectViewer would additionally grant list, turning the bucket into an enumerable directory).
  echo "+ gcloud storage buckets add-iam-policy-binding gs://$PUBLIC_BUCKET --project $PROJECT \\"
  echo "      --member allUsers --role roles/storage.legacyObjectReader"
  gcloud storage buckets add-iam-policy-binding "gs://$PUBLIC_BUCKET" --project "$PROJECT" \
    --member allUsers --role roles/storage.legacyObjectReader >/dev/null

  # (c) the custom writer role: EXACTLY create+get (see header). create/update split so it's idempotent —
  #     a fresh project needs `create`, a re-run needs `update` (create fails "already exists").
  local perms="storage.objects.create,storage.objects.get"
  if gcloud iam roles describe "$WRITER_ROLE" --project "$PROJECT" >/dev/null 2>&1; then
    echo "+ gcloud iam roles update $WRITER_ROLE --project $PROJECT --permissions $perms --stage GA"
    gcloud iam roles update "$WRITER_ROLE" --project "$PROJECT" \
      --permissions "$perms" --stage GA >/dev/null
  else
    echo "+ gcloud iam roles create $WRITER_ROLE --project $PROJECT --permissions $perms --stage GA \\"
    echo "      --title 'mnem content writer' --description 'append-only: create+get, no delete, no list (§3)'"
    gcloud iam roles create "$WRITER_ROLE" --project "$PROJECT" \
      --permissions "$perms" --stage GA \
      --title "mnem content writer" \
      --description "append-only: create+get, no delete, no list (content-plane-simplification.md §3)" >/dev/null
  fi

  cat <<DONE

=== content plane provisioned ===
  private content : gs://$CONTENT_BUCKET   (uniform, public-access-prevention ENFORCED)
  public mirror   : gs://$PUBLIC_BUCKET    (uniform, allUsers = legacyObjectReader — get, not list)
  writer role     : projects/$PROJECT/roles/$WRITER_ROLE   (create + get; no delete, no list)
NEXT — grant each app runtime its own prefix (idempotent), one stable condition forever:
  provision-content-plane.sh $PROJECT $DEPLOYMENT $REGION grant <APP_ID> <SA_EMAIL|->
DONE
}

# ---- grant <APP_ID> <SA_EMAIL>: bind the SA to the writer role on the content bucket, prefix-conditioned ----
grant() {
  local app_id="${1:?grant needs <APP_ID> (lowercase [a-z0-9-]+, no slashes)}"
  local sa_email="${2:?grant needs <SA_EMAIL>, or '-' to mint mnem-app-<APP_ID>@<PROJECT>.iam...}"

  # §3 F6: the prefix condition is write-hygiene AND a targeted-denial guard. An over-broad startsWith lets a
  # tenant pre-occupy predictable content names in ANOTHER prefix, so APP_ID must be tightly validated and the
  # condition must end in a trailing slash ("<app>/", never "<app>") — appended by us, below, never trusted from input.
  if ! printf '%s' "$app_id" | grep -qE '^[a-z0-9-]+$'; then
    echo "APP_ID must be lowercase [a-z0-9-]+ with no slashes (got: $app_id)" >&2; exit 1
  fi

  # "-" ⇒ mint the conventional app SA first, then echo the created email (never a secret — an SA email is public).
  if [ "$sa_email" = "-" ]; then
    sa_email="mnem-app-${app_id}@${PROJECT}.iam.gserviceaccount.com"
    if gcloud iam service-accounts describe "$sa_email" --project "$PROJECT" >/dev/null 2>&1; then
      echo "  service account $sa_email already exists — reusing"
    else
      echo "+ gcloud iam service-accounts create mnem-app-$app_id --project $PROJECT \\"
      echo "      --display-name 'mnem app $app_id (content writer)'"
      gcloud iam service-accounts create "mnem-app-$app_id" --project "$PROJECT" \
        --display-name "mnem app $app_id (content writer)" >/dev/null
      echo "  created service account: $sa_email"
    fi
  fi

  # The trailing slash is appended HERE, always — the app id in the condition is "<app>/" by construction (§3 F6).
  local expr="resource.name.startsWith(\"projects/_/buckets/${CONTENT_BUCKET}/objects/${app_id}/\")"
  local title="mnem-app-${app_id}-prefix"
  echo "+ gcloud storage buckets add-iam-policy-binding gs://$CONTENT_BUCKET --project $PROJECT \\"
  echo "      --member serviceAccount:$sa_email \\"
  echo "      --role projects/$PROJECT/roles/$WRITER_ROLE \\"
  echo "      --condition title=$title,expression=$expr"
  gcloud storage buckets add-iam-policy-binding "gs://$CONTENT_BUCKET" --project "$PROJECT" \
    --member "serviceAccount:$sa_email" \
    --role "projects/$PROJECT/roles/$WRITER_ROLE" \
    --condition "title=$title,expression=$expr" >/dev/null

  cat <<DONE

=== granted app '$app_id' its prefix on gs://$CONTENT_BUCKET ===
  service account : $sa_email
  scope           : $app_id/   (write-once, create+get only, this prefix only — adding a book never touches IAM)
DONE
}

case "$ACTION" in
  provision) provision ;;
  grant)     grant "${5:-}" "${6:-}" ;;
  *) echo "unknown action '$ACTION' (expected: provision | grant)" >&2; exit 1 ;;
esac
