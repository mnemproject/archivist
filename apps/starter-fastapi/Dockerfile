# starter-fastapi image — the custodian builds this from the app code book's branch root
# (`gcloud run deploy --source .`; custodian_toolbox.tools.deploy). Cloud Run injects $PORT.
FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

# --- Using mnem service packages? Uncomment this block. -------------------------------------------------
# The mnem wheels (mnem-content/index/mnembook/physical/bootstrap) are all pinned 0.0.1 and NEVER bump, so
# Cloud Build can reuse a STALE `pip install` layer even after a real code push — shipping OLD code against
# a current on-disk wheel (the "installed-artifact ≠ source" trap; it 500'd loops 2026-07-12).
# `--force-reinstall --no-deps` on the mnem-* packages is the guard that runs: a same-version wheel is
# ALWAYS reinstalled even when the COPY layer is reused. Keep --no-deps — 3rd-party deps stay in
# requirements.txt above.
# NOTE: a second, belt-and-braces guard (stamping `mnem-wheels/.mnem-build-id` with the code root before
# build, so the COPY layer's cache key changes on every push) is NOT implemented by any current deploy
# path. If you add it, stamp it in the builder that runs `gcloud run deploy`, not here.
# COPY mnem-wheels/ ./mnem-wheels/
# RUN pip install --no-cache-dir --force-reinstall --no-deps --find-links ./mnem-wheels \
#     mnem-content mnem-index mnembook mnem-physical mnem-bootstrap
# --------------------------------------------------------------------------------------------------------

# server.py = the HTTP shape + the session-write wiring (chain imports are LAZY, so this boots on
# fastapi+uvicorn alone). session_write.py = the fast-ACK windowed-write reference logic; it imports
# content.* so it resolves only once the bundled-wheels block above is uncommented — until then the
# write routes 503 and `/` / `/healthz` are unaffected.
# book.py = `book.save(name, data)`; the archive sets the key and the card it reads at deploy; they are never in the image.
COPY server.py session_write.py book.py ./

ENV PYTHONUNBUFFERED=1
# Cloud Run injects $PORT; default 8080 for local `docker run`.
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080}"]
