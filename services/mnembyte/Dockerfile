# Cloud Run image for mnembyte (SRV-7), the mnem drive — one per tenant.
#
# An OPERATOR service like the messenger: it is its own seat (an actant on every book it serves), so it
# holds that seat's signing key and the served books' content keys — none of it in the image; all from
# Secret Manager at boot (see mnembyte.deploy.live_app). File bytes never pass through it on the way in:
# the browser uploads to the draft bucket over a resumable session and the drive streams them into the
# book from there.
#
# Build CONTEXT is services/.  From services/:  docker build -f mnembyte/Dockerfile -t <img> .
# Deploy with --no-cpu-throttling (archiving runs after the request returns), and --max-instances=1 unless
# MNEMBYTE_STATE_BUCKET holds the shared state (README).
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
COPY mnembyte /app/mnembyte

# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY _wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install /app/content /app/mnembook /app/index /app/physical /app/bootstrap && \
    pip install "/app/mnembyte[api,live]"

RUN useradd --create-home --uid 10001 appuser && mkdir -p /tmp/mnembyte && chown appuser /tmp/mnembyte
USER appuser

CMD ["sh", "-c", "uvicorn --factory mnembyte.deploy:live_app --host 0.0.0.0 --port ${PORT}"]
