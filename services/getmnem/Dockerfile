# Cloud Run image for getmnem — get.mnem.com, the link-only download service for mnem's private code.
#
# It holds no signing key and ONE book key (GETMNEM_RELEASE_KEY: a listener seat on the release databook, for the
# release-line routes, whose files and sealed records it reads from its own release bucket, never a deployment's
# content bucket). For link downloads it serves what `ops/release-code.py publish` uploaded to the
# private release bucket (the zip by a 5-minute V4 signed URL, never through this process) and keeps one
# record per link. Its two secrets — the admin bearer and the link HMAC key — come from Secret Manager as
# env at boot (GETMNEM_ADMIN_TOKEN, GETMNEM_LINK_SECRET); nothing is baked into the image.
#
# Build CONTEXT is services/.  From services/:  docker build -f getmnem/Dockerfile -t <img> .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

COPY getmnem /app/getmnem
RUN pip install "/app/getmnem[api,live]"

RUN useradd --create-home --uid 10001 appuser
USER appuser

# --no-access-log: uvicorn's access log would print every /d/<token> path a second time (Cloud Run's own
# request log is the one accepted record of it).
CMD ["sh", "-c", "uvicorn --factory getmnem.app:live_app --host 0.0.0.0 --port ${PORT} --no-access-log"]
