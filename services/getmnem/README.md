# getmnem — get.mnem.com

The **link-only download service** for mnem's private code (`docs/code-distribution-build-plan.md` D3).
The Archivist and the Reading Room are not open source. An operator installs them from a link the
custodian mints, which comes with a ready-to-paste prompt and is never handed out as a bare URL. A link opens
the **latest** release of one product for one deployment, for at most 30 days, and can be revoked.

It holds **no signing key**, and **one book key**: a listener seat on the release databook (below). For link
downloads it serves what `ops/release-code.py publish` uploaded: the zip
by a 5-minute V4 signed URL (the bytes never pass through this process, so a zip over Cloud Run's 32 MiB
response cap downloads whole), and the publisher-signed `latest.json` byte for byte.

## API

| route | who | does |
|---|---|---|
| `POST /links` | admin bearer | `{product, deployment, for, ttl_days ≤ 30, codebook?: {uuid, channel}}` → `201 {url, prompt, expires_at, jti}`; `409` before the product's first release |
| `GET /links/{jti}` | admin bearer | the record (`for`, `issued_at`, `expires_at`, `revoked_at`, `downloads`, …) and `state`; never the token |
| `DELETE /links/{jti}` | admin bearer | revoke; the next request through the link is refused |
| `GET /d/{token}` | link holder | `302` to a 5-minute signed URL for `<product>/<version>.zip`, with `X-Sha256` and `X-Mnem-Version`; counts a download |
| `GET /d/{token}/latest.json` | link holder | the signed `latest.json`, unchanged, with `X-Mnem-Root` = this deployment's codebook root |
| `GET /v1/download`, `GET /v1/latest.json` | `Authorization: Bearer <token>` | the same two, for `ops/mnem-update.py` |
| `GET /reading-room/latest.json` | anyone | the Reading Room desktop app's signed update feed, byte for byte, `Cache-Control: no-cache` |
| `GET /reading-room/latest.json.sig` | anyone | its signature (`text/plain; charset=us-ascii`), byte for byte, `no-cache` |
| `GET /reading-room/reading-room-payload-<version>.zip` | anyone | `302` to a 5-minute signed URL for that payload, `Cache-Control: no-store` |
| `GET /<product>/<channel>/download` | anyone | `302` (`no-store`) to the newest build's file route; `404` with a clear body before the first build |
| `GET /reading-room/download` | anyone | `302` to `/reading-room/nightly/download`: the stable link mnem.com's Reading Room button uses |
| `GET /<product>/<channel>/latest.json` | anyone | the newest build's `release` record, `no-cache` |
| `GET /<product>/<channel>/<YYYY-MM>/<DD>/<name>` | anyone | `302` to a 5-minute signed URL for the file that day's build holds, with `X-Sha256`, `no-store` |
| `GET /<product>/<channel>/<YYYY-MM>/<DD>/<name>.sha256` | anyone | `<sha256>  <name>` from the record, `no-cache` |
| `GET /health` (`/healthz` locally) | anyone | liveness |

**The Reading Room feed is public** by the operator's decision (2026-11-29): the desktop app's updater reads
`https://get.mnem.com/reading-room/latest.json`. These routes need no link, count nothing and never touch a
link record; they read only `public/reading-room/`, and only a payload name that fullmatches
`reading-room-payload-YYYY.MM.DD-N.zip` reaches the store. Until the first `ops/release.py publish` they
answer `404 {"detail": "not published"}`. Everything else stays link-only.

**Release lines** (docs/release-databook-plan.md R4) serve the release databook on the mnembyte deployment: one
sealed `release` record per build at `/<product>/<channel>/<YYYY-MM>/<DD>/<version>.yobj`, each holding its file
plaintext. getmnem lists folders through the deployment index and opens records with the book key
(`getmnem/releases.py`). It does **not** read the deployment's content bucket (the operator, 2026-12-03): the nightly
copies each build's file to `gs://<bucket>/files/<blake3 hex>` and the record's sealed leaf to
`records/<blake3 hex>`, named by kuri. getmnem reads the record copy (re-hashed against the index's leaf kuri),
checks the file copy's size against the record, hashes that object generation itself (blake3 against the hex the
key is named by, once per generation, the verdict cached in memory), and signs out a URL pinned to that
generation, so a replaced object 404s instead of serving other bytes. The `sha256` metadata the nightly writes is
informational. A build whose record copy is missing is skipped (and logged): `latest` falls back to the newest
build that has one, and other builds on its day still download. Only the lines in `GETMNEM_RELEASE_LINES` answer, a path reaches the book only when every
segment fullmatches, and a record whose file name or kuri is malformed, that does not open, or whose copies are
missing or different, is a `503` and never a redirect. They count nothing
yet (download stats are R7). e.g. `https://get.mnem.com/reading-room/nightly/2026-11/30/reading-room-2026.11.30-1.zip`.

**CORS, for mnem.com's download page only** (`getmnem/cors.py`). The public reads (`/<product>/<channel>/latest.json`,
`/reading-room/latest.json`, `/reading-room/latest.json.sig` and the dated `….sha256` routes) answer a request whose
`Origin` is exactly `https://mnem.com` or `https://www.mnem.com` (`GETMNEM_CORS_ORIGINS` overrides) with
`Access-Control-Allow-Origin: <that origin>` and `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`; never `*`, never
`Access-Control-Allow-Credentials`. They always send `Vary: Origin`, an `OPTIONS` preflight on them is `204`, and the
`latest.json` routes also answer `HEAD`. Status, body and `Cache-Control` are unchanged. Nothing under `/d/`, `/v1/`
or `/links` ever carries a CORS header.

Nothing lists: no route enumerates links, products, releases or the public prefix. A link that does not open, whether forged,
malformed, expired, revoked or disagreeing with its record, gets the same `401 {"detail": "unauthorized"}`.
Each request reads the record fresh, so a revoke is immediate. The admin bearer is compared in constant time
and never logged. Mint with `ops/getmnem-link.py` (it reads the bearer from Secret Manager in process).

## Environment

| variable | source | what |
|---|---|---|
| `GETMNEM_BUCKET` | plain | the private release bucket, `mnem-releases` |
| `GETMNEM_ADMIN_TOKEN` | Secret Manager `getmnem-admin-token` | the admin bearer for `/links` (≥ 32 characters) |
| `GETMNEM_LINK_SECRET` | Secret Manager `getmnem-link-secret` | the link HMAC key (≥ 32 bytes; must differ from the bearer) |
| `GETMNEM_PUBLIC_BASE` | plain | `https://get.mnem.com`, the base every minted URL uses (never the request's Host) |
| `GETMNEM_RELEASE_LINES` | plain | `reading-room/nightly` (comma-separated `<product>/<channel>`); unset = no release lines |
| `GETMNEM_RELEASE_BOOK`, `GETMNEM_RELEASE_CHANNEL` | plain | the release databook's uuid and channel |
| `GETMNEM_RELEASE_KEY` | Secret Manager | the release book's content key (64 hex): getmnem's listener seat |
| `GETMNEM_RELEASE_INDEX` | plain | the deployment index's base URL (folder listings) |
| `GETMNEM_RELEASE_BUCKET`, `GETMNEM_RELEASE_PREFIX` | plain | the release bucket the nightly copies builds into (`mnem-releases`) and its files prefix, exactly `files/`; a `*-content` bucket or any other prefix is refused at boot |
| `GETMNEM_CORS_ORIGINS` | plain | optional: the exact `https://<host>` origins (comma-separated) that may read the public release record from a browser; default `https://mnem.com,https://www.mnem.com`; `*` refuses to boot |

The release settings are all or nothing: a partial set refuses to boot.

Nothing is baked into the image.

## The bucket and its walls

```
gs://<bucket>/
  <product>/<version>.zip     ops/release-code.py publish (once; never overwritten)
  <product>/latest.json       ops/release-code.py publish (signed; replaced when a chain is added)
  links/<jti>.json            this service (create with if-generation-match 0, replace with the read generation)
  files/<blake3 hex>          the room's nightly: each release-line build's file (no-overwrite; `sha256` metadata, informational)
  records/<blake3 hex>        the room's nightly: each release record's sealed leaf (no-overwrite)
  public/reading-room/
    latest.json                         the room's ops/release.py publish (signed update feed)
    latest.json.sig                     the room's ops/release.py publish
    reading-room-payload-<version>.zip  the room's ops/release.py publish
```

`public/reading-room/` is public by the operator's decision (2026-11-29) and served through the routes above; the
objects themselves stay private in the bucket. The service account's existing `roles/storage.objectViewer`
covers these reads, so no IAM change is needed.

- The bucket is private (uniform access, public access prevention on).
- The service account gets `roles/storage.objectViewer` on the bucket and `roles/storage.objectUser` with an
  IAM condition `resource.name.startsWith("projects/_/buckets/mnem-releases/objects/links/")`. So it can read
  releases, read and overwrite link records, and write nothing else.
- The release lines need nothing more: `files/` and `records/` are in `mnem-releases`, which the viewer role above
  already covers. getmnem holds **no** role on any deployment's content bucket (`mnembyte-content` included);
  if one was granted for the release lines before 2026-12-03, it is removed.
- **The nightly's principal** (his gcloud login on the Mac) should hold only `roles/storage.objectCreator` on
  `files/` and `records/` (IAM conditions on those prefixes): create, never overwrite or delete. getmnem does not
  depend on it, since it hashes what it signs, but it narrows what a stolen login can do.
- **Extra defence (suggested, his call):** a bucket retention policy or object holds on `files/` and `records/`,
  so a copy cannot be replaced or deleted within the window. Not applied by this code.
- It also needs `roles/iam.serviceAccountTokenCreator` **on itself**, to sign V4 URLs through IAM signBlob
  (Cloud Run credentials hold no private key), and the project needs the IAM Credentials API
  (`iamcredentials.googleapis.com`) enabled, which signBlob calls.
- Cloud Run's request log records `/d/<token>` paths (the plan's accepted exception), so Cloud Logging access
  for this service is limited to the custodian. The container runs uvicorn with `--no-access-log`, so the
  path is not logged a second time.

## Deploy (P6, attended: The operator's word)

From `services/`: `docker build -f getmnem/Dockerfile -t <img> .`. Deploy it as a Cloud Run service with the
env above, secrets mounted from Secret Manager and `--allow-unauthenticated` (the links are the auth), then
map `get.mnem.com`. When deploying the release-bucket change, `GETMNEM_RELEASE_BUCKET=mnem-releases` and
`GETMNEM_RELEASE_PREFIX=files/` must change in the SAME deploy as the new image: the new image refuses the old
`mnembyte-content` value at boot, and the old image cannot read the new layout.

## Tests

```
W=<worktree>; cd $W && P=$(ls -d $W/services/*/ | sed 's:/$::' | tr '\n' ':')$W; PYTHONPATH=$P \
  ~/Projects/mnem-archivist/services/index/.venv/bin/python -m pytest services/getmnem/tests tests/test_getmnem_link_ops.py -q
```
