#!/usr/bin/env bash
#
# deploy-tv.sh — build + deploy the mnem-media-server as the PLAT-2 "mnem TV" stream server on Cloud Run.
#
# DO NOT RUN THIS BLINDLY. It touches GCP (Artifact Registry + Cloud Run + a GCS bucket) and stands up a
# PUBLIC service (viewers must reach it / the bucket it fronts). It is the custodian's act, normally the
# fulfilment of a `publish_application` request (subdomain=tv) — see the note at the bottom and the
# mnem-tv skill. Read it, set the env, run it deliberately.
#
# The service is the SAME media-server binary; MS_STREAM_MIRROR_DIR points at a mounted GCS bucket
# (gcsfuse) that Cloudflare fronts, so viewers hit the CDN, not this service. The capability key is the
# streamer-write gate (v1's stubbed token); reads are public (a live stream is public by declaration).
set -euo pipefail

# ---- config (override via env) -------------------------------------------------------------------
PROJECT="${PROJECT:?set PROJECT=<gcp-project-id>}"
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-mnem-tv}"
REPO="${REPO:-mnem}"                                   # Artifact Registry repo
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO}/${SERVICE}:$(date +%Y%m%d-%H%M%S)"

# The public mirror bucket (segments + playlists + live.json). Cloudflare CNAMEs tv.<apex> → it / this
# service. Create it once: gcloud storage buckets create gs://${MIRROR_BUCKET} --location=${REGION}
MIRROR_BUCKET="${MIRROR_BUCKET:?set MIRROR_BUCKET=<gcs bucket for the public HLS mirror>}"
# The capability key shared with the index (hex), from Secret Manager — NEVER an env literal.
CAP_SECRET="${CAP_SECRET:-mnem-ms-capability-key}"    # Secret Manager secret name (hex value)
RUNTIME_SA="${RUNTIME_SA:?set RUNTIME_SA=<runtime SA email with secretAccessor on ${CAP_SECRET} + objectAdmin on the bucket>}"

# ---- 1. build the image (context = the media-server crate) ---------------------------------------
CRATE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
echo "building ${IMAGE} from ${CRATE_DIR} ..."
gcloud builds submit "${CRATE_DIR}" --project "${PROJECT}" --tag "${IMAGE}"

# ---- 2. deploy to Cloud Run, ingress=all (public), bucket mounted as the stream mirror -----------
# --add-volume mounts the bucket via gcsfuse at the mirror path the binary already defaults to; the
# capability key is a secret env ref (resolved at boot, never in the command or logs). ingress=all +
# --allow-unauthenticated because viewers (and the streamer's cap-gated PUT) reach it over the internet.
echo "deploying ${SERVICE} ..."
gcloud run deploy "${SERVICE}" \
  --project "${PROJECT}" --region "${REGION}" \
  --image "${IMAGE}" \
  --service-account "${RUNTIME_SA}" \
  --ingress all --allow-unauthenticated \
  --port 8066 \
  --execution-environment gen2 \
  --add-volume "name=tvmirror,type=cloud-storage,bucket=${MIRROR_BUCKET}" \
  --add-volume-mount "volume=tvmirror,mount-path=/var/lib/mnem/mirror" \
  --set-env-vars "MS_BIND=0.0.0.0,MS_STREAM_MIRROR_DIR=/var/lib/mnem/mirror" \
  --set-secrets "MS_CAPABILITY_KEY=${CAP_SECRET}:latest"

RUN_URL="$(gcloud run services describe "${SERVICE}" --project "${PROJECT}" --region "${REGION}" --format='value(status.url)')"
echo "deployed: ${RUN_URL}"

# ---- 3. record + publish (the custodian's book acts) --------------------------------------------
# The fulfilment of a `publish_application` request does BOTH of these atomically via
# physical.publish.fulfil_publish_application (commission_cloudrun + CloudflareZone.create_cname):
#   - map tv.<apex>  →  a PROXIED CNAME to  ${RUN_URL#https://}
#   - file the cloudrun_service yObj (service_kind=media-server, ingress=public, image=${IMAGE}) into
#     the inventory book, so the footprint reconcile never sees this as an orphan.
# Run it from the request loop (mnem-request-loop) or the custodian's inventory tooling — not here.
cat <<EOF

next (custodian, via mnem-request-loop / inventory):
  tv.<apex>  →  CNAME (proxied)  →  ${RUN_URL#https://}
  commission_cloudrun: service_kind=media-server ingress=public image=${IMAGE} endpoint=${RUN_URL}
EOF
