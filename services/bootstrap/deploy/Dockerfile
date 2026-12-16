# Cloud Run JOB image for the chain-watcher — the finalized-head block-digest listener
# (custodian wake-ups + the master-index ACL/path→kuri refresh). A WORKER, no HTTP server,
# so it deploys as a Cloud Run JOB, not a service: one `--once` catch-up pass per execution
# then exit (a scheduler / Pub/Sub push drives each wake). The long-running `while True`
# daemon form is for a resident machine (arann launchd/systemd); a serverless Job uses --once.
#
# The entrypoint is the repo script ops/watch-channels.py (not a package module): it inserts
# ../services/<pkg> onto sys.path when that layout exists and otherwise falls back to the
# pip-installed packages (the case here), and imports its `_content_plane_gcs` helper from
# its own dir (sys.path[0]). All config is CLI FLAGS (--rpc, --custodian, --index-db,
# --store-ref, --state, --once), set as the Job container's args at deploy time — not env.
#
# Build CONTEXT is a staged dir with the packages + ops/ at top level (ops/build-tenant-images.sh).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY content /app/content
COPY mnembook /app/mnembook
COPY index /app/index
COPY physical /app/physical
COPY bootstrap /app/bootstrap
COPY ops /app/ops

# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY _wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install /app/content /app/mnembook /app/index /app/physical && \
    pip install "/app/bootstrap[live]"

RUN useradd --create-home --uid 10001 appuser
USER appuser

# A Cloud Run Job runs to completion: a single --once catch-up pass. The deploy overrides
# args with the tenant's flags (--rpc ws://<node internal>:9944 --custodian <ss58> --index-db …
# --store-ref gs://…-content). --state defaults to watch-state.sqlite (ephemeral per execution —
# a --once pass re-derives watermarks from the durable chain roots, so volatile state is fine).
ENTRYPOINT ["python", "/app/ops/watch-channels.py"]
CMD ["--once"]
