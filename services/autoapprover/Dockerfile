# Cloud Run image for the custodian request-loop auto-approver — the HTTP-triggered
# request-loop cycle that auto-fulfils ONLY under operator-authored decision_policy rules
# and queues everything else for a human.
#
# An OPERATOR service (holds the custodian signing key), NOT public: deploy
# --ingress internal / --no-allow-unauthenticated. Nothing sensitive is baked in — the
# operator mnemonic (Secret Manager), content key/keyring, request-book coordinates, and
# the RPC all arrive from env at boot (see autoapprover.api.live_app). It opens the chain
# RPC + builds the deployment stack at boot, so the node RPC must be reachable in-VPC at
# container start (a Serverless VPC connector → the node's internal :9944), and the
# request-book coordinates (AUTOAPPROVER_REQUEST_BOOK_UUID/_CHANNEL) must already exist.
#
# Build CONTEXT is services/ (so the sibling packages are copyable).
# From services/:  docker build -f autoapprover/Dockerfile -t <img> .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# The deployment Stack live_app assembles (bootstrap.build_stack + the execute seams):
# content (sealing + reqauth + index_sync), mnembook (chain client), index (read cache),
# physical (config/requests), bootstrap (the stack builder), then autoapprover itself.
COPY content /app/content
COPY mnembook /app/mnembook
COPY index /app/index
COPY physical /app/physical
COPY bootstrap /app/bootstrap
# custodian-toolbox: the SHARED tool library — execute._create_book now delegates create_book to its
# registry (`from custodian_toolbox import dispatch`), so the image MUST include it (B1d). Deps-free
# (bootstrap/content/physical/mnembook cover its lazy imports), installed before autoapprover.
COPY custodian-toolbox /app/custodian-toolbox
COPY autoapprover /app/autoapprover

# google-cloud-storage: content.cloud_store needs it when MNEM_CLOUD_STORE_REF is a gs://
# bucket (the cloud-mode store). `content` does not declare it, so add it explicitly.
# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY _wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install /app/content /app/mnembook /app/index /app/physical /app/bootstrap /app/custodian-toolbox && \
    pip install "/app/autoapprover[live,api]" google-cloud-storage

RUN useradd --create-home --uid 10001 appuser
USER appuser
# autoapprover writes local sqlite + jsonl state with RELATIVE default paths (the cursor
# db, inv-index.db, ./autoapprover-state). /app is root-owned, so run from the appuser's
# writable home — else boot fails with "sqlite3: unable to open database file". (Ephemeral
# per instance, which is fine on Cloud Run; a durable store is a later concern.)
WORKDIR /home/appuser

# uvicorn binds Cloud Run's $PORT; cloud_app (live_app, behind the archive's keeper) wires the stack + custodian signer + request
# book from env (MNEM_RPC, MNEM_OPERATOR_MNEMONIC, AUTOAPPROVER_REQUEST_CHANNEL,
# AUTOAPPROVER_REQUEST_BOOK_UUID, …) — never baked into the image.
CMD ["sh", "-c", "uvicorn --factory autoapprover.api:cloud_app --host 0.0.0.0 --port ${PORT}"]
