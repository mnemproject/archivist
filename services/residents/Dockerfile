# Cloud Run image for the residents portal (docs/residents-build-plan.md R12a).
#
# Built by the custodian's governed `deploy_service` (`gcloud run deploy --source <code-book checkout>`), so this
# file sits at the ROOT of the code book (ops/residents-codebook.py puts it there) and the build context is this
# directory. Nothing secret is in the image and no env var is needed: `residents.platform` reads the project from
# the metadata server and every secret + the config from Secret Manager by fixed names (README, "Deploy").
# python:3.12-slim, pinned by its multi-arch index digest (read from Docker Hub 2026-11-10) so one code book always
# builds one image; bump it deliberately when the base must move.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8080 \
    PYTHONPATH=/app

WORKDIR /app

COPY requirements.txt /app/requirements.txt
# every runtime distribution pinned with its hashes — pip refuses anything unpinned or unhashed — and the
# package is imported from source. The lock carries uvicorn, google-cloud-datastore,
# google-cloud-secret-manager and httpx; a `google.cloud.*` import whose distribution is missing fails only on Cloud
# Run, so tests/test_platform.py holds the imports, the live extra and this lock together.
RUN pip install --require-hashes --no-deps -r /app/requirements.txt

# the package itself is not pip-installed (no build backend in the image, no second resolution): it is imported
# from /app (PYTHONPATH)
COPY residents /app/residents

RUN useradd --create-home --uid 10001 appuser
USER appuser

CMD ["sh", "-c", "exec uvicorn residents.platform:app --host 0.0.0.0 --port ${PORT}"]
