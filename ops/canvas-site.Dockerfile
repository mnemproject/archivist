# The canvas site container — the v1 application image (docs/cloud-orchestration-plan.md §2).
# Build from the repo root:  docker build -f ops/canvas-site.Dockerfile -t canvas-site .
# Deploy via commission_cloudrun's provision callable (gcloud run deploy … --image …), env per
# ops/canvas-site-entrypoint.py. Stateless by construction: state lives in the book; scale-to-zero.
FROM python:3.12-slim
WORKDIR /app
COPY services/content /app/services/content
COPY services/physical /app/services/physical
COPY services/index /app/services/index
COPY services/mnembook /app/services/mnembook
COPY services/bootstrap /app/services/bootstrap
COPY ops/canvas-site-entrypoint.py /app/ops/canvas-site-entrypoint.py
# mnem-core, pinned by hash (services/_wheels, mnem-core docs/wheel-distribution.md): from the wheelhouse only,
# its third-party deps from the hash lock. `content` and `mnembook` re-export it.
COPY services/_wheels /wheels
RUN pip install --no-cache-dir --require-hashes -r /wheels/mnem-core-deps.lock && \
    pip install --no-cache-dir --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt
RUN pip install --no-cache-dir \
        fastapi uvicorn blake3 cryptography jsonschema \
        google-cloud-storage google-cloud-secret-manager substrate-interface
ENV PORT=8080
EXPOSE 8080
CMD ["python", "/app/ops/canvas-site-entrypoint.py"]
