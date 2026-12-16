# mnembyte — the mnem drive (SRV-7, service kind `drive`)

**A link that is a folder.** The tenant's concierge asks for a link into one folder of one book; whoever
holds the link can, until it expires (1, 30 or 90 days):

- **upload** — drop files in, up to 200 GB a file and 1 TB a link (20 GB a file on a drive without
  `MNEMBYTE_ATTEST_MANIFEST_ONLY=1`, whose records file every chunk on chain). The browser sends the bytes straight to
  the tenant's draft bucket over a resumable session; the drive streams them into the book as sealed,
  chunked, anchored content and counts them on the link's record.
- **read** — list the folder (or the one file) and download. The drive decrypts with the book key it holds;
  the holder holds nothing. Items the archive marked `non_distributable` are never listed or served.

A link is never a seat and never a key. The drive writes as its own seat; the holder is attribution. Every
link is a `drive_link` record at `/.links/<jj>/<jti>.yobj` in the book it opens — revoking is superseding
it — so who had a door into a folder, and what came through it, is answerable from the archive.

## API

| route | who | does |
|---|---|---|
| `POST /links` | bearer `MNEMBYTE_API_TOKEN` | `{book, channel, path, mode: upload\|read, ttl_days: 1\|30\|90, for, by?, reason?, max_file_bytes?, max_total_bytes?}` → `201 {url, jti, mode, path, expires_at}` |
| `GET /links/{jti}?book=&channel=` | bearer | the link's record (counters, revocation) |
| `DELETE /links/{jti}?book=&channel=&reason=` | bearer | revoke |
| `GET /signed/about` | anyone | `{drive, seat, signed, modes, ttl_days}` — the drive's name for itself and its seat's address (what a reading room needs before it signs) |
| `POST /signed/links` | a WRITER of the book, signed | the envelope `{token, delegation, body}` of `content.drive_sign`, body `{drive, book, channel, mode: upload\|read, path, for, ttl_days, reason?}` → the same `201` as `POST /links`. The record names the verified signer (`issued_by_address`). At most 10 an hour per signer per book; the same envelope mints once (`409`) |
| `GET /signed/links` | a writer, signed (`X-Mnem-Signed`) | body `{drive, book, channel, path}` → `{links}`: the live upload and read links at or under the folder (`/` = the book), each with `mine`; never a token |
| `POST /signed/links/{jti}/revoke` | the writer who made it, signed | body `{drive, book, channel, jti, reason?}` → the revoked record; idempotent |
| `GET /l/{token}` | holder | upload: the drop page · read: the listing (`?path=` a sub-folder, `?format=json`) |
| `POST /l/{token}/uploads` | holder (upload) | `{filename, size, mime, relpath?}` → `201 {upload, session_uri, dest}`; a `relpath` (`photos/img/a.jpg`) keeps the sent folder under the link's folder, on every upload link (≤8 folders deep, no hidden or look-alike-dot folder) — so a holder may also file into an EXISTING subfolder of the link's folder by naming it (never overwriting: a clash is numbered or refused) |
| `POST /l/{token}/uploads/{upload}/complete` | holder | archive the arrived draft → `202 {state: ingesting}` / `200 {state: done\|failed}` |
| `GET /l/{token}/uploads/{upload}` | holder | the upload's state |
| `POST /l/{token}/uploads/{upload}/cancel` | holder | stop an upload still being SENT: the resumable session is ENDED (later PUTs refused), then the reservation is released; `503` (reservation kept) if the session could not be ended; `409` once archiving |
| `GET /l/{token}/files` | holder (upload) | the files THIS link brought, in its folder and the folders it sent `{files: [{name, path, size, uploaded_at}]}` — anyone holding the link sees them |
| `POST /l/{token}/files/delete` | holder (upload) | `{path}` → take a file this link brought out of the folder, one anchored commit pinned to the record checked (a replaced record is a `409`); anything else `404`; counters are not refunded |
| `GET /l/{token}/d?path=` | holder (read) | the file, with `Range` |
| `GET /health` (`/healthz` locally; Cloud Run reserves it) | anyone | liveness |

### The signed lane

A person never holds the API bearer. A writer's own reading room signs its ask with the person's key
(`content.reqauth`: the chain key delegates a device key for ten minutes, the device key signs the request),
and the drive checks, in order: the signature and its freshness (5 minutes), that the token was signed for
exactly this body, this book and this drive, then that the signer is an **actant on the book's channel**
(read from the chain). A site link, a read link into a book marked `"no_read_links": true` in
`MNEMBYTE_BOOKS` (a team book), and anything `non_distributable` stay refused. The lane is off (`503`) until
`chain_verify` and `is_actant` are wired (`deploy.live_app` wires both).

A signed ask may name any of the drive's names (`MNEMBYTE_PUBLIC_BASE` and each `MNEMBYTE_ALSO_SERVED_AT`);
`/signed/about` lists them as `names`. The signer's seat is read BEFORE any book is opened, and a book this
drive does not serve answers the same `403` as one the signer does not write.

When the drive's own seat is not a writer on the book, both mint lanes answer
`409 {code: "drive_not_actant", seat, book, channel}`: the book's custodian must `grant_write` the seat.

### Serving by grant (`MNEMBYTE_SERVE_GRANTED=1`)

With the switch on, the drive serves every book its own seat is a **writer** on, not only the books in
`MNEMBYTE_BOOKS`. On the first ask for a book it reads the chain (the book is bound to that channel and the
seat is an actant there), then collects the book's key from the grants delivered to its principal book
(`content.key_collect`, the walk `ops/collect-keys.py` does by hand), and holds the key in memory only.
Connecting a book to the drive is then one governed act, `connect_drive` (or `create_book` with
`drive: true`): the custodian seats the drive and delivers its key. No list to edit, no secret version, no
redeploy.

- **Timing:** a served book is re-read on the chain every 5 minutes, so a seat that is removed stops being
  served and its links stop opening. A refusal is remembered for a minute. A key that could not be collected
  (not delivered yet, or the index down) is remembered for a minute: a book costs at most one walk a minute,
  however often it is asked about, and only one walk runs per book at a time. No book waits on another's walk.
- **An unreadable chain** keeps a book already served for up to 15 minutes since its last good read, then
  stops; a new book is refused (`503 chain_unreadable`). An outage is remembered for every book for 10 s
  after a read gives up, and only one re-read per book runs at a time (others are answered from memory), so
  a chain that is down never queues requests behind it. The reader fails fast (two tries, 10 s).
- **A collected key is proven** by reading the book's root before it is used; a key that does not decrypt
  it is dropped and collected again after a minute. A store or network fault is not held against the key.
- **Answers:** `409 drive_key_pending` (the seat writes it, its key has not arrived), `409 drive_not_actant`
  with `seat` (on chain, and the seat does not write it), `503 drive_key_unreadable` (the walk could not be
  done now), else `404`.
- **Writing a book is not connecting it.** The seat writes the tenant's **request book** (to file its own asks
  — as does every operator) and its own principal book. Neither may be served: a drive that served the request
  book would let any operator mint a link into everyone's correspondence. So the switch REQUIRES
  `MNEMBYTE_NEVER_SERVE` (`[{"uuid", "channel"}]`, at least the request book; `[]` only by saying so) and the
  drive refuses to boot without it; the seat's principal channel is excluded whatever the list says. At boot
  the drive logs every book its seat is a member of, and whether each is static, never served, or served by
  grant. (Found on mummai 2026-11-18: the switch served the request book ch4 until it was turned off.)
- **Static books** (`MNEMBYTE_BOOKS`) behave exactly as before: their keys come from `MNEM_KEYRING_PATH` /
  `MNEM_CONTENT_KEY_HEX`, they never ask the chain, and a granted book never uses that ring.
- **Team books:** list them in `MNEMBYTE_NO_READ_LINKS` (`[{"uuid", "channel"}]`) to keep a writer's signed
  read links out without making them static. A `no_read_links` mark on a `MNEMBYTE_BOOKS` row still works.
- **Needs:** `MNEMBYTE_SEAT_ENC_KEY` (the seat's X25519 pair, a secret), `MNEM_INDEX_URL`, and **`MNEM_RPC`**:
  the drive reads who writes a channel straight from a node; the relay cannot answer that, so the drive
  refuses to boot with the switch on and no `MNEM_RPC`. `MNEMBYTE_MEDIA_URL` defaults to the index's
  `media.` twin.

Off (the default), the drive is exactly as before.

### Is a book on the drive? `GET /status/{book}?channel=N`

Public, like `/signed/about`. Answers `{book, channel, drive, seat, state, read_links}` with `state` one of
`on`, `key_pending`, `off` (connect_drive would connect it), `unknown`, `unreadable`. It reads the chain and
what the drive already holds, and never collects a key. The Reading Room shows it on every book.

### File-type filter (`allow_types`)

An upload link may be limited to file-type categories: `"allow_types": ["images", "video", …]` on `POST /links`
or `POST /signed/links` (upload links only). It is stored on the link's record, like the size ceilings; the
token is unchanged, and a link without it takes any file, as before. `GET /signed/about` lists the categories
(`types`); a drive from before this refuses the field, so a filter is never dropped silently. The table and
the checks are `content/drive_types.py`.

Two checks: the file's **last extension** (case and trailing dots folded; `x.pdf.exe` is `.exe`; no extension
is refused) when the upload starts, answered `415` before any byte moves; and the **bytes** against that
format's signature before anything is filed. A mismatch fails the upload with the reason and drops the draft.
Office files are judged the way Office reads them, by **content type and relationship** (not by part name),
parsed with no DTDs and only un-namespaced attributes: refused if any part is a macro (VBA or Excel 4.0 macro
sheets), ActiveX control, OLE object (the packager carries any file; old-style equations and Visio drawings are
OLE too), a legacy binary Office document, or something Office converts on open (altChunk RTF/MHT/HTML); if an
embedded package is not an Office document; if two parts share a name; or if the main part (found through
`_rels/.rels`) is not the type the extension names. External relationships: hyperlinks and linked images/video
anywhere on the web; a template or linked workbook only as a local `file:///C:/…` path (never a share or a web
address: remote macro templates, SMB credential leaks, Follina-style objects). OpenDocument: refused with
Basic/Scripts, OLE objects or event listeners anywhere (sub-documents included), or links to
`vnd.sun.star.script:`/`macro:`. Only stored/deflated parts are read, in cached 64 KiB blocks (64 MiB of reads
at most), each inflate and all of them together are capped (no zip bombs), and the check runs BEFORE the
drive's sealing lock. A failure to READ the draft is a retry that keeps the file, never a refusal. The filed
mime is the table's, never the browser's. Very large spreadsheets may exceed the caps: send xlsx/csv or PDF.

| Category | Extensions | Checked by / why |
|---|---|---|
| images | jpg jpeg png gif webp tif tiff bmp heic heif hif avif | each format's header; HEIC/HIF/AVIF by `ftyp` brand |
| images (RAW) | dng cr2 nef nrw arw sr2 srf pef srw 3fr fff erf gpr · orf rw2 rwl · cr3 · raf · iiq · mrw · x3f · crw | TIFF inside; ORF/RW2 variants; CR3 `crx ` brand; RAF, IIQ, MRW, X3F, CRW headers. Camera originals |
| video | mov mp4 m4v 3gp insv lrv lrf · mxf · avi · mkv webm · mts m2ts ts · mpg mpeg mod tod | ISO-BMFF/QuickTime incl. fragmented (a still-image brand is refused); MXF partition key (64 KiB run-in); RIFF AVI; EBML; MPEG-TS/PS sync (AVCHD, camcorders) |
| audio | wav bwf · aif aiff aifc · mp3 · m4a aac · flac · ogg opus | RIFF/RF64 WAVE (field recorders), FORM AIFF, ID3/frame sync, ADTS, fLaC, OggS |
| sidecars | srt vtt · xmp · xml aae · thm · cpi mpl bdm | text (UTF-8, UTF-16 with or without BOM, or 8-bit legacy), no binary; `WEBVTT`; XMP packet / XML with no DOCTYPE (Sony/P2 clip XML, Apple edits); THM is JPEG; AVCHD index headers. What a camera card carries beside the footage |
| documents | pdf · docx odt | `%PDF-`; zip directory with the main part, no macros/ActiveX/OLE packages |
| presentations | pptx odp | as documents |
| spreadsheets | xlsx ods | as documents |
| text | txt md csv tsv | as sidecar text; filed as text, never served as HTML |

**Default** for a new upload link in the Reading Room: images, video, audio, sidecars, documents.

**Never allowed:** executables and installers (exe app dmg pkg msi sh bat cmd ps1 js jar py lnk iso …);
html/htm/svg (SVG can carry script, which would run on the drive's origin); macro-enabled and legacy
Office (docm xlsm pptm, doc xls ppt); rtf (embeds OLE objects); archives (zip rar 7z tar gz: they would
carry anything past the list; send a folder instead); Apple iWork (key pages numbers: packages that cannot
be inspected); PSD and cinema RAW (r3d braw crm), not in v1; P2/XF card files (.bim .cif). Accepted risk: a
PDF may hold JavaScript; the drive never renders PDFs on its own pages. Text-type files (srt, csv, xml) may
carry anything textual (HTML, CSV formulas): the drive files them as text and serves them as attachments.

**Deploy note:** a revision from before this cannot store a record with `allow_types`: move ALL traffic to the
new revision before minting filtered links.

## Environment

See `mnembyte/deploy.py` — the seat key, the keyring, the store ref, `MNEMBYTE_BOOKS` (the only books
served), `MNEMBYTE_LINK_SECRET`, `MNEMBYTE_API_TOKEN`, `MNEMBYTE_DRAFT_BUCKET`, `MNEMBYTE_PUBLIC_BASE`.
All secrets come from Secret Manager; nothing is baked into the image.

Deploy with `--no-cpu-throttling` (archiving runs after `complete` returns) and, unless `MNEMBYTE_STATE_BUCKET`
is set, `--max-instances=1` (the in-flight bookkeeping lives in the one process). With it, the reservations,
jobs and each book's write lease live in that bucket (`mnembyte/state.py`) and the drive may run as many
instances; a site link still needs one instance, so the two are refused together.

A hosted drive (mnembyte.net) has a seat PER SPACE: `MNEMBYTE_SEAT_BUCKET` holds each seat's words and X25519
pair sealed with Cloud KMS (`MNEMBYTE_SEAT_KMS_KEY`, the seat's address bound into the seal), opened in memory
on first use. Each book is served by the one of those seats the chain names as its writer
(`mnembyte/seats.py`); a book none of them writes is not served. The draft bucket needs a 7-day lifecycle delete rule and a
CORS rule allowing `PUT` from the public host.

## Tests

```bash
W=<this checkout>; PYTHONPATH="$W/services/mnembyte" <content venv>/bin/python -m pytest services/mnembyte/tests -q
```

The suite runs over a real shallow kilai worktree on a local origin (the bootstrap service's fixtures).
