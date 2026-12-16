# Cloud Run image for the lookup-path index (control plane): path→kuri + root_kuri
# resolution, the read-ACL broker, and (cloud) per-kuri signed GCS URLs.
#
# A control-plane service, NOT public: deploy --ingress internal / --no-allow-unauthenticated.
# It is a READ-ONLY chain consumer — it holds NO signing key; its only secret is
# INDEX_CAPABILITY_KEY (hex, from Secret Manager) that gates URL minting. It opens the
# chain RPC at boot (mnembook.connect(INDEX_CHAIN_RPC)), so the node RPC must be reachable
# in-VPC at container start (a Serverless VPC connector → the node's internal :9944).
#
# Build CONTEXT is services/ (so the sibling packages are copyable).
# From services/:  docker build -f index/Dockerfile -t <img> .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# The stack the runtime wires from env: content (cloud_store/reqauth/store + the GCS client
# via content's deps), mnembook (the chain read-ACL client), index itself, and physical
# (the optional request filer the ingest surface can mount).
COPY content /app/content
COPY mnembook /app/mnembook
COPY index /app/index
COPY physical /app/physical

# google-cloud-storage: content.cloud_store needs it when INDEX_CLOUD_STORE_REF is a gs://
# bucket (signed GET/PUT URL minting). `content` does not declare it, so add it explicitly.
# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY _wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install /app/content /app/mnembook /app/physical && \
    pip install "/app/index[live]" google-cloud-storage

RUN useradd --create-home --uid 10001 appuser
USER appuser

# uvicorn binds Cloud Run's $PORT via the live_app factory (host 0.0.0.0); all coordinates +
# the capability key arrive from env / Secret Manager at boot (INDEX_CAPABILITY_KEY,
# INDEX_CHAIN_RPC, INDEX_CLOUD_STORE_REF, INDEX_BOOK_CHANNELS, …) — never baked in.
CMD ["sh", "-c", "uvicorn --factory index.runtime:live_app --host 0.0.0.0 --port ${PORT}"]
