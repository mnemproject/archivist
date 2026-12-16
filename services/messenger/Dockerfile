# Cloud Run image for the messenger service (SRV-6) — the mediating message exchange.
#
# Unlike the intake (keyless, GCS-only), messenger is an OPERATOR service: it is the sole actant of the
# messages book, so it holds the operator signing key + the book content key and drives a full deployment
# Stack (chain reads for the roster + enc_key resolution, file-then-anchor for the synchronous write path).
# Nothing sensitive is baked in — the operator mnemonic, content key/keyring, and book coordinates all
# arrive from env / Secret Manager at boot (see messenger.deploy.live_app).
#
# Build CONTEXT is services/ (so the sibling packages are copyable).
# From services/:  docker build -f messenger/Dockerfile -t <img> .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# The Stack the operator write path needs: content (the message/receipt yTypes + sealing), plus the
# bootstrap/mnembook/index/physical stack that build_stack assembles (chain client, CAS, index, principals).
COPY content /app/content
COPY mnembook /app/mnembook
COPY index /app/index
COPY physical /app/physical
COPY bootstrap /app/bootstrap
COPY messenger /app/messenger

# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY _wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install /app/content /app/mnembook /app/index /app/physical /app/bootstrap && \
    pip install "/app/messenger[api,live]"

RUN useradd --create-home --uid 10001 appuser
USER appuser

# uvicorn binds Cloud Run's $PORT; live_app wires the messages book + operator signer + roster from env
# (MNEM_RPC, MNEM_OPERATOR_MNEMONIC, MESSENGER_BOOK_UUID, MESSENGER_CHANNEL_ID, MESSENGER_ROSTER, and the
# store/key env) — never baked into the image.
CMD ["sh", "-c", "uvicorn --factory messenger.deploy:live_app --host 0.0.0.0 --port ${PORT}"]
