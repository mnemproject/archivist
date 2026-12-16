# Cloud Run image for mnemscan, the mnemdrive threat scanner: one per tenant, in the tenant's own project.
#
# Keyless: no seat, no book key, no chain key. Its service account reads the draft bucket (and the signature
# mirror) and nothing else. Ingress internal; the drive's service account is the only invoker.
#
# Build CONTEXT is services/mnemscan.  docker build -t <img> services/mnemscan
# Deploy with 2 vCPU / 8 GiB, --concurrency=1, --timeout=900, --no-cpu-throttling. Memory: clamd holds its
# signatures (~1.5 GiB) and spools each stream to /tmp, which on Cloud Run IS memory (up to 2 GiB per scan).
# Concurrency 1 keeps that to one spool per instance; parallel scans get their own instances.
#
# The SAME image is the signature-mirror Cloud Run JOB: command `python -m mnemscan.mirror` (see README).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PORT=8080

RUN apt-get update && \
    apt-get install -y --no-install-recommends clamav-daemon clamav-freshclam ffmpeg && \
    rm -rf /var/lib/apt/lists/* && \
    mkdir -p /var/lib/clamav /run/clamav

WORKDIR /app
COPY pyproject.toml /app/
COPY mnemscan /app/mnemscan
RUN pip install "/app[api,live,mirror]"
COPY clamd.conf /etc/clamav/clamd.conf
# clamd refuses to start on an option its version does not know, and clamconf exits 0 even then: fail the BUILD on
# any error it prints, not the first instance to boot (S7: AllMatchScanning took a revision down).
RUN out="$(clamconf -c /etc/clamav 2>&1)"; if printf '%s' "$out" | grep -q 'ERROR'; then printf '%s\n' "$out" | grep ERROR; exit 1; fi

RUN useradd --create-home --uid 10001 appuser && chown -R appuser /var/lib/clamav /run/clamav
USER appuser

CMD ["python", "-m", "mnemscan.boot"]
