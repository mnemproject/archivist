#!/usr/bin/env bash
#
# deploy-intake.sh — build + deploy the onboarding intake to Cloud Run.
#
# DO NOT RUN THIS BLINDLY. It is a documented reference for the operator. It touches GCP (Artifact
# Registry + Cloud Run + Secret Manager + a GCS bucket) and stands up the ONE deliberately-PUBLIC
# service in the deployment. It holds NO signing keys — its only secret is the custodian capability
# token (bearer) that gates /pending + /respond. Nothing here contacts the chain.
#
# After deploy, RECORD the service in the inventory book via `commission_cloudrun(service_kind="gateway",
# ingress="public", ...)` so the footprint reconcile never sees it as an orphan (note at the bottom).
set -euo pipefail

# ---- config (override via env) -------------------------------------------------------------------
PROJECT="${PROJECT:?set PROJECT=<gcp-project-id>}"
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-intake}"
REPO="${REPO:-mnem}"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO}/${SERVICE}:$(date +%Y%m%d-%H%M%S)"

BUCKET="${BUCKET:?set BUCKET=<gcs bucket for deposited packets, e.g. acme-chain-testnet-intake>}"
PREFIX="${PREFIX:-intake}"
# ---- discovery (GET /) — WHICH deployment this intake fronts ------------------------------------
# Without these the directory is EMPTY: `GET /` advertises `"deployments":{}` and every joiner's
# `ops/join-request.py --intake-url …` fails discovery ("advertises no deployments"). The genesis is the
# joiner's verify-the-chain anchor; the ss58 format matches the chain's `system_properties.ss58Format`.
DEPLOYMENT="${DEPLOYMENT:?set DEPLOYMENT=<deployment name this intake fronts, e.g. mnem-archives>}"
GENESIS="${GENESIS:?set GENESIS=<0x… chain genesis hash>}"
SS58_FORMAT="${SS58_FORMAT:-42}"
# OPTIONAL, served in GET /info/{deployment}: the chain RPC url, and the chain's code channels as a JSON
# `code` block (the custodian's deployment_config `code`; docs/code-distribution-build-plan.md D1). The app
# validates CODE at boot and refuses to start on a malformed one.
RPC="${RPC:-}"
CODE="${CODE:-}"
# The custodian capability token gates /pending + /respond. It is a bearer SECRET (not a signing key) —
# Secret Manager, never an env literal. The custodian's intelligence loop presents the SAME token.
CUSTODIAN_TOKEN_SECRET="${CUSTODIAN_TOKEN_SECRET:-intake-custodian-token}"
RUNTIME_SA="${RUNTIME_SA:?set RUNTIME_SA=<runtime SA with secretAccessor on ${CUSTODIAN_TOKEN_SECRET} + objectAdmin on ${BUCKET}>}"

# ---- 1. build the image (context = services/, so sibling content is copyable) ---------------------
SERVICES_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
echo "building ${IMAGE} from ${SERVICES_DIR} ..."
gcloud builds submit "${SERVICES_DIR}" \
  --project "${PROJECT}" \
  --config <(cat <<YAML
steps:
  - name: gcr.io/cloud-builders/docker
    args: ["build", "-f", "intake/Dockerfile", "-t", "${IMAGE}", "."]
images: ["${IMAGE}"]
YAML
)

# ---- 2. deploy to Cloud Run, INGRESS=all (PUBLIC — the whole point), secret wired -----------------
# --ingress all + --allow-unauthenticated: prospective joiners are unknown, so the deposit endpoint is
# open. The /pending + /respond endpoints are still gated by the custodian bearer token IN THE APP, so
# public reachability does not mean public read of deposits. The bucket holds the durable state.
# The env list uses `^|^` as its delimiter (`gcloud topic escaping`) because the CODE JSON contains commas.
ENV_VARS="^|^INTAKE_BUCKET=${BUCKET}|INTAKE_PREFIX=${PREFIX}|INTAKE_DEPLOYMENT=${DEPLOYMENT}|INTAKE_GENESIS=${GENESIS}|INTAKE_SS58_FORMAT=${SS58_FORMAT}"
[ -n "${RPC}" ] && ENV_VARS="${ENV_VARS}|INTAKE_RPC=${RPC}"
[ -n "${CODE}" ] && ENV_VARS="${ENV_VARS}|INTAKE_CODE=${CODE}"
gcloud run deploy "${SERVICE}" \
  --project "${PROJECT}" --region "${REGION}" \
  --image "${IMAGE}" \
  --service-account "${RUNTIME_SA}" \
  --ingress all --allow-unauthenticated \
  --set-env-vars "${ENV_VARS}" \
  --set-secrets "INTAKE_CUSTODIAN_TOKEN=${CUSTODIAN_TOKEN_SECRET}:latest" \
  --cpu 1 --memory 256Mi --min-instances 0 --max-instances 2

URL="$(gcloud run services describe "${SERVICE}" --project "${PROJECT}" --region "${REGION}" \
        --format='value(status.url)')"
echo "intake live at: ${URL}"

# ---- 3. SMOKE-CHECK discovery — a deploy that fronts NOBODY is a silent dead end -------------------
# The bug this guards (2026-07-05): the deploy succeeded but `GET /` returned `"deployments":{}` (the
# discovery env vars weren't set), so every joiner's `join-request.py` failed at discovery. "Deployed"
# is NOT "working" — assert the intake actually advertises ${DEPLOYMENT} before declaring victory.
echo "smoke-checking discovery at ${URL}/ ..."
DISCO="$(curl -fsS --max-time 20 "${URL}/" || true)"
if ! printf '%s' "${DISCO}" | grep -q "\"${DEPLOYMENT}\""; then
  echo "✗ DISCOVERY BROKEN: ${URL}/ does not advertise '${DEPLOYMENT}'." >&2
  echo "  Got: ${DISCO}" >&2
  echo "  → INTAKE_DEPLOYMENT/INTAKE_GENESIS/INTAKE_SS58_FORMAT didn't take. Fix + redeploy; do NOT hand the URL to a joiner yet." >&2
  exit 1
fi
echo "✓ discovery advertises '${DEPLOYMENT}'"
echo
echo "NEXT (record it — do not skip; keeps the footprint reconcile honest):"
cat <<NOTE
  physical.commission.commission_cloudrun(
      inventory, service_kind="gateway", ingress="public",
      provider_ref="${SERVICE}", endpoint="${URL}",
      signer=<custodian>, committed_at=<now>)
  # service_kind="gateway": it is the deployment's public front door (a keyless relay), the closest
  # role in the frozen content.service.SERVICE_KINDS. It holds no chain key — only the capability token.
NOTE
