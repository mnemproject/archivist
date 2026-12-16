# Cloud Run image for the onboarding intake — the PUBLIC, KEYLESS Packet-1 front door.
#
# Deliberately public (prospective joiners must reach it) and deliberately minimal. It holds NO signing
# keys — its only secret is the custodian capability token (bearer) gating /pending + /respond, wired from
# Secret Manager at boot. Durable state is a GCS bucket (NOT instance-local sqlite — Cloud Run recycles),
# so any instance serves any packet.
#
# Build CONTEXT is services/ (so the sibling `content` package is copyable).
# From services/:  docker build -f intake/Dockerfile -t <img> .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# The join-packet types + schema validation the intake gates deposits with.
COPY content /app/content

# The service package + its declared deps (`.[live,api]` = google-cloud-storage + substrate-interface
# for sr25519 self-sig verify + fastapi + uvicorn).
COPY intake /app/intake
# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY _wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install /app/content && \
    pip install "/app/intake[live,api]"

RUN useradd --create-home --uid 10001 appuser
USER appuser

# uvicorn binds Cloud Run's $PORT; live_app wires the GCS store + custodian token from env
# (INTAKE_BUCKET, INTAKE_PREFIX, INTAKE_CUSTODIAN_TOKEN) — never baked into the image.
CMD ["sh", "-c", "uvicorn --factory intake.app:live_app --host 0.0.0.0 --port ${PORT}"]
