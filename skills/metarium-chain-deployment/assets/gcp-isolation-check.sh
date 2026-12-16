#!/usr/bin/env bash
# Cloud isolation gate — refuse to provision a chain fleet into a NON-isolated GCP project.
#
# Run this FIRST, before any `gcloud services enable` / `gcloud compute …` for the chain. A GCP project is
# the blast-radius boundary: one FRESH project per chain, so a validator can never land in (or clobber) a
# shared/production project. This asserts the target project carries NO unrelated workloads. A real run
# enabled the Compute API on a pre-existing project before the operator caught it — this makes that a hard
# stop, not a judgment call.
#
#   usage: gcp-isolation-check.sh <project-id> [<own-resource-prefix>]
#   <own-resource-prefix>  optional — buckets/instances whose name starts with this are YOURS (a re-run
#                          after partial provisioning won't trip on resources this deployment created).
set -uo pipefail
PROJECT="${1:?usage: gcp-isolation-check.sh <project-id> [own-resource-prefix]}"
PREFIX="${2:-}"

# keep lines that are NOT ours (don't start with the deployment prefix); blank prefix keeps everything
_foreign() { if [ -n "$PREFIX" ]; then grep -av "^${PREFIX}"; else cat; fi; }

fail=0
flag() { echo "✗ project '$PROJECT' already has $1 (a shared/existing project — not isolated):"; \
         printf '%s\n' "$2" | sed 's/^/    /'; fail=1; }

inst="$(gcloud compute instances list --project "$PROJECT" --format='value(name)' 2>/dev/null | _foreign)"
[ -n "$inst" ] && flag "compute instances" "$inst"

buckets="$( { gcloud storage buckets list --project "$PROJECT" --format='value(name)' 2>/dev/null \
              || gsutil ls -p "$PROJECT" 2>/dev/null; } | _foreign)"
[ -n "$buckets" ] && flag "storage buckets" "$buckets"

# functions: best-effort (the API may be off on a brand-new project — that's fine, means none)
fns="$(gcloud functions list --project "$PROJECT" --format='value(name)' 2>/dev/null | _foreign)"
[ -n "$fns" ] && flag "cloud functions" "$fns"

if [ "$fail" -ne 0 ]; then
  echo "—"
  echo "A chain fleet goes in a NEW, dedicated project (the isolation boundary). Create one:"
  echo "    gcloud projects create <chain>-chain && gcloud billing projects link <chain>-chain --billing-account=<acct>"
  echo "    gcloud config set project <chain>-chain   # then re-run this check"
  echo "Do NOT enable APIs or create resources in '$PROJECT'. (Reuse it only on the operator's explicit,"
  echo "eyes-open instruction — and then pass its prefix so this check knows which resources are yours.)"
  exit 1
fi
echo "✓ '$PROJECT' is isolated (no foreign instances, buckets, or functions) — safe for this chain's fleet."
