# Cloud Run image for concierge-hands — the keyed half of the mnem concierge.
#
# The concierge's cloud session holds no key; this service is its seat (listener on the project books it
# serves, actant on the directory databook). The seat key and the keyring come from Secret Manager at boot
# (see concierge.deploy.live_app); nothing secret is in the image.
#
# Build CONTEXT is services/.  From services/:  docker build -f concierge/Dockerfile -t <img> .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

COPY content /app/content
COPY mnembook /app/mnembook
COPY index /app/index
COPY physical /app/physical
COPY bootstrap /app/bootstrap
COPY concierge /app/concierge

# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY _wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install /app/content /app/mnembook /app/index /app/physical /app/bootstrap && \
    pip install "/app/concierge[api,live]"

RUN useradd --create-home --uid 10001 appuser && mkdir -p /tmp/concierge && chown appuser /tmp/concierge
USER appuser

CMD ["sh", "-c", "uvicorn --factory concierge.deploy:live_app --host 0.0.0.0 --port ${PORT}"]
