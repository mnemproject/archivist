# mnemscan: the mnemdrive threat scanner

Plan of record: `docs/mnemdrive-security-scan-plan.md`. One image, two Cloud Run roles, all in the **tenant's
own project**. User files never leave it.

| piece | kind | command | its service account may |
|---|---|---|---|
| `mnemscan` | Cloud Run service, ingress internal, 2 vCPU / 8 GiB, concurrency 1, timeout 900 s | `python -m mnemscan.boot` | read the draft bucket; read the mirror bucket |
| `mnemscan-mirror` | Cloud Run job, run by Cloud Scheduler every 4 h | `python -m mnemscan.mirror` | read and write the mirror bucket; nothing else |

- The drive's service account is the scanner's only invoker. No seat, book key or chain key is in either piece.
- Mirror bucket layout: `database/*.cvd|*.cld` (what scanners load), `state/` (cvdupdate's own state). The
  mirror job is its only writer.
- Env:
  - scanner: `MNEMSCAN_DRAFT_BUCKET`, `MNEMSCAN_DB_BUCKET`, and optionally `MNEMSCAN_FFPROBE` (empty turns
    the structural check off);
  - mirror: `MNEMSCAN_DB_BUCKET`.
- Order on a new tenant: create the mirror bucket, run the mirror job once, deploy the scanner, then point
  the drive at it (`MNEMBYTE_SCAN_URL`, S4). A scanner with an empty mirror refuses to start.
- The deploy commands are the S7 runbook (mnem-gcp-deploy). Nothing here deploys anything.

Tests: `cd services/mnemscan && python -m pytest tests -q`. `MNEMSCAN_REAL_CLAMD=host:port` adds an EICAR run
against a real clamd.
