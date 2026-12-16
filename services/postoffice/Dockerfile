# Cloud Run image for the postoffice INBOUND endpoint — the bearer-authenticated front door the
# Cloudflare Email Worker POSTs each inbound message to.
#
# It holds NO signing keys — its only secret is the bearer capability token gating POST /inbound/*, wired
# from Secret Manager at boot. Durable state is a GCS bucket (NOT instance-local — Cloud Run recycles), so
# any instance spools any message. The DELIVERY DRAIN is a SEPARATE custodian-side process (arann-
# supervised, ops/drain-postoffice.py) running in the request-loop identity; it is not part of this image.
#
# Build CONTEXT is services/ (so the sibling `content` package is copyable).
# From services/:  docker build -f postoffice/Dockerfile -t <img> .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# The email record + envelope sealing the endpoint rebuilds packets with (parsing is stdlib `email`).
COPY content /app/content

# The service package + its declared deps (`.[live,api]` = google-cloud-storage + substrate-interface + fastapi +
# uvicorn). substrate-interface is the sr25519 verifier of `POST /send` (D3); without it every agent send is 403.
# The send path imports only `content` (namespace + address checks are pure), never `physical`.
COPY postoffice /app/postoffice
# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY _wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install /app/content && \
    pip install "/app/postoffice[live,api]"

RUN useradd --create-home --uid 10001 appuser
USER appuser

# uvicorn binds Cloud Run's $PORT; live_app wires the GCS spool + bearer token from env
# (POSTOFFICE_BUCKET, POSTOFFICE_PREFIX, POSTOFFICE_CUSTODIAN_TOKEN) — never baked into the image. D3:
# POSTOFFICE_DEPLOYMENT enables `POST /send` for this deployment only.
CMD ["sh", "-c", "uvicorn --factory postoffice.app:live_app --host 0.0.0.0 --port ${PORT}"]
