---
name: mnem-blog
expose: operator
description: >-
  mnem-blog — write a blog post (an article for a publication) out of what a mnem archive holds, keep
  every draft as a version in the project's archive databook, archive every page the post cites, and
  hand it to the collaborators who will publish it. Use this WHENEVER someone wants to: draft a blog
  post or article about a project whose records live on a mnem chain (quote a record with its kuri,
  transaction hash, kuriscan link and QR code); add references and figure links; capture the cited web
  pages into the archive; save or update the draft in the archive under their actant folder; see an
  earlier version of a draft, or restore one to a file; or — as a collaborator such as an editor —
  fetch the latest draft and its images to prepare it for publishing. Worked example: the
  example-project blog on mummai (2026-10-31). Reading and writing go through the Reading Room;
  intake judgement for third-party material stays with mnem-archivist.
---

# mnem-blog — a blog post, written from the archive and kept in it

A post about a project on mnem is unusual in one way: its claims can be **checked**. A check-in, a voice
trace, an upload — each is a record in a databook with a kuri, anchored by a transaction in a block. So
the post quotes records the way a paper cites sources, and the archive keeps the post, every draft of
it, and every page it cites, next to the records it talks about.

Three people use this skill:

| who | does |
|---|---|
| **the author** | gathers facts from the books, writes in their own voice, saves each draft |
| **a collaborator** (the publication's editor, a co-author) | reads the drafts in the Reading Room, fetches the latest to publish, or sends notes |
| **the directory agent** | files what collaborators email to the project inbox into the same book (see §7) |

## 0 · Where things live

One folder per post, inside the author's actant folder in the project's **archive databook**:

```
/uploads/<author display name, slugified>/<post-slug>/
    draft.md                     the post (the ONE file that is re-versioned)
    <figure>.jpg|png             every image the post shows
    qr-<record>.png              QR codes that open a record on kuriscan
    references/<nn>-<host>-<slug>/
        page.html  page.png  page.pdf  source.json     a cited web page
        content.<ext>  source.json                      a cited file (audio, PDF, image)
```

`/uploads/<actant>/` is the project's convention (the example-project `PROCESSING.md` says the same).
Locally the author works in one folder with the same layout; the Reading Room's `save-folder` mirrors it
into the book.

**example-project (worked example):** deployment `mummai`, archive databook `example-project-archive`
= `79433042-9ff2-5465-adbf-00dd2713b9d4` (ch58); exhibition databook (check-ins) ch8 `44d24956…`;
whispersonthenet traces ch11 `fd00c0b5…`; explorer `https://mummai.kuriscan.net`; post folder
`/uploads/<operator>/example-project-blog/`.

## 1 · Gather the facts from the books, not from memory

- Read records through the **Reading Room** (`GET /api/archives/<a>/books/<b>/yobj?kuri=…` for a
  record, `/media/<a>/<b>?kuri=…&type_hint=…` for the bytes a record names). Folder listings come from
  the deployment's index (`GET <index>/books/<b>/list?folder=…`). Never guess a book from a label —
  confirm it in `GET /api/archives/<a>/holdings`.
- For every record the post quotes, take **five facts**: the record's kuri, the transaction hash, the
  block, the channel, and the timestamp — from the record's kuriscan page
  (`https://<chain>.kuriscan.net/kuri/<url-encoded kuri>?channel_id=<n>`). Kuriscan shows time in the
  **viewer's** time zone; convert to the publication's and say which.
- A record's anchor time and the event time can differ (a record re-filed later). Say so in the post
  rather than letting a reader find the mismatch.
- **Every outside claim needs a source the author gives you or one you have actually read.** If you
  cannot read it, leave the claim unreferenced and tell the author; never cite what you did not read.
- Counts come from the records you read (e.g. how many cards are `checked_in`), never from a guess.
- Ask before naming people. A public display name on a public app is fair to quote; a private record's
  name is the person's call. Use the name the person prefers (a check-in may carry a short form of a name)
  and note the recorded name once where the record is quoted.

## 2 · Write in the author's voice

Ask the author how they speak if you have not seen it — then keep their phrasing, their sentence length,
their first person. Plain and direct beats polished. Hit the length they ask for (body text only;
tables, captions and references do not count). Put records in small two-column tables so the kuri and
transaction hash are copyable.

## 3 · Figures, references, QR codes

- **Every figure gets a caption with its URL** — the kuriscan page for a record screenshot, the record
  of the image itself for an image held in a databook (its bytes are an arikuri too), the playable URL
  for audio. A QR figure's caption names the link it encodes.
- **References**: numbered `[n]` in order of first appearance, a `## References` section at the end,
  each with the full URL. Open every URL before publishing (`curl -sL -o /dev/null -w '%{http_code}'`;
  some hosts refuse HEAD — use GET). Leave out private repos (a reader gets a 404).
- QR codes (the Reading Room venv has `qrcode`):
  ```python
  import qrcode; qrcode.make(url, border=2).save("qr-<record>.png")
  ```
- Screenshots of kuriscan: the in-app browser's screenshot, saved into the post folder.

## 4 · Archive every page the post cites

```bash
<room>/.venv/bin/python <this skill>/scripts/capture_refs.py <post-folder>/draft.md            # all URLs
<room>/.venv/bin/python <this skill>/scripts/capture_refs.py <post-folder>/draft.md --only 5   # retry one
```

It writes `references/<nn>-…/` beside the draft: HTML as served, a full-page screenshot and a PDF for a
page (headless Chromium via playwright), the bytes as served for anything else, and `source.json`
(url, final url, title, content type, `captured_at`, what failed). Every request — the first fetch, each
redirect, and every request the browser makes while rendering — must go to a public address; localhost,
LAN, tailnet/CGNAT and other non-global addresses are refused, so a hostile page cannot steer a capture
at the Reading Room and get its answer filed into the book. (Chromium follows redirect hops internally,
so a hop to a non-public address is detected rather than blocked: the request goes out, but the whole
render is discarded and nothing it showed is kept.) A failed `--refresh` keeps the earlier capture. Bodies over 200 MB are not kept. A failure
is recorded and the rest continue; re-run `--only <n>` for a straggler. Re-runs are safe across draft
versions: a URL already captured cleanly keeps its folder and is skipped (`--refresh` re-captures in
place), and a new URL gets the next free number — so a citation's folder never moves and its edge stays
valid.
Look at one screenshot of a single-page app and one news site before saving — a consent wall or a
paywall is captured as it was; the HTML usually still holds the text.

These captures are **third-party material kept for reference**: the databook is sealed, members-only,
and that is the only place they live. Never publish a capture with the post. If a capture is ever to be
redistributed, take it through **mnem-archivist** (the licence-first intake skill) first.

## 5 · Save the draft into the archive — and every later draft as a version

Use the Reading Room's `save-folder` (`ops/save-folder.py` on the reading-room repo's `main`; a
checkout on an older branch may not have it), against the
**running** room (`--room http://127.0.0.1:<port>`). Two steps when an agent drives it, so the author
sees exactly what goes:

```bash
python ops/save-folder.py <post-folder> --archive <a> --book <archive-book> \
    --to /uploads/<author-slug>/<post-slug> --room <room> --stage-only     # stage + show; stops
python ops/save-folder.py <post-folder> --archive <a> --book <archive-book> \
    --room <room> --push -m "<the author's message>"                        # pushes THAT batch
```

**Between the two steps, run the graph review round** (required: **mnem-graph-review**), then show the
author every row of the staged batch, the edges and the coverage line, and get a yes plus a commit message
before `--push`. The push is one commit signed by the author's key; every member of the project can read it.

**The round, for a post.** The links in the markdown are text, not edges. Every upload builds a fresh record,
so a staged `draft.md.yobj` ALWAYS arrives with `"graph": []`, on the first save and on every later version.
The round gives the draft, each figure and each capture a real `label` and `description`, and these edges ON
the staged records. Adding edges does not change the batch's paths, so `--push` still passes its check and
the draft and its edges land as ONE commit:

- `part:hasPart` → every figure and QR code the post shows (same book: the room's one-edge route, which reads
  each target first so the edge carries its real ytype + label);
- `rel:references` → each capture's `references/<nn>-…/source.json.yobj` (it names the URL and every
  artefact of that capture). The post CITES these; it does not depict them, so never `rel:depicts` here;
- `rel:depicts` → from a FIGURE (a photo) to the person, place, thing or event it shows, in the archive's
  `/entities` namespace, as the round describes;
- `rel:references` → a record quoted from ANOTHER book (a check-in, a trace), as its `metarium://` URI. The
  one-edge route refuses a target outside its book, so write it by re-staging the draft record with
  `…/edit` (mnem-graph-review, "Doing it today"). Keep the kuriscan link in the text as well.

```bash
# one same-book edge — Origin must be the room, as for every room write
curl -s -H "Origin: $ROOM" -X POST "$ROOM/api/archives/<a>/books/<b>/graph/edge" \
  --data-urlencode path=/uploads/<author>/<post>/draft.md.yobj \
  --data-urlencode predicate=part:hasPart \
  --data-urlencode target_path=/uploads/<author>/<post>/<figure>.jpg.yobj
```

After the push the index shows the new version within a minute; read the record back by its new kuri
and count the edges. To add edges to a draft that is ALREADY pushed (nothing else staged), add them the
same way, check `GET $ROOM/api/archives/<a>/books/<b>/pending` lists only the draft record, and push it
with `POST …/approve` (`message`, `expect_paths` = that one path). (Worked example, 2026-10-31: version 1
`7dd11f65…` was pushed with no edges; version 2 `4219697a…` added 5 `part:hasPart` + 14
`rel:references` over the same text bytes.)

**Versions.** Edit `draft.md` in place and run the same two steps again: `save-folder` re-stages only
files whose bytes changed (its ledger is `.reading-room-saved.json` in the folder), so the new draft
lands at the **same path** as a new commit. Nothing is overwritten in the archive — every earlier draft
stays addressable by its kuri:

- **Browse versions:** `GET /api/archives/<a>/books/<b>/history` lists the book's commits, newest first;
  `GET …/history/commit?kuri=<commit kuri>` shows what one commit changed. The index listing of the
  post folder at an older root (`GET <index>/books/<b>/list?folder=…` reads the current root) gives
  each leaf's kuri; keep the kuri of every version you push (the push output and the feed show it).
- **Read an old version:** `GET /api/archives/<a>/books/<b>/yobj?kuri=<old leaf kuri>` → its
  `record.source.ypath` names the bytes as `/<book>/files/blake3/<aa>/<bb>/<hash>.ydata`. Turn that into
  the kuri `blake3://<hash>` and fetch `/media/<a>/<b>?kuri=<url-encoded blake3://<hash>>&type_hint=<record.source.mime_type>`.
- **Restore an old version:** write those bytes to `draft.md` in the post folder, then save-folder as
  above with a message like `restore draft from <commit kuri, short>`. A restore is a new version, never
  a rewrite of history.

## 6 · For a collaborator: get the post and prepare to publish

Once the collaborator is seated (they joined the deployment in the Reading Room, joined the project,
and hold the archive book's key — the project's own skill describes those steps):

1. Open `http://127.0.0.1:<port>/browse/<a>/<archive-book>` → `uploads/<author-slug>/<post-slug>/`.
   The draft, the figures and the `references/` folder are all there; the book's feed shows each
   version as a commit with the author's message.
2. To publish: download `draft.md` and the figure files with the browse view's download. Paste the markdown into the publication's editor,
   upload the figures, and keep every caption URL and the References section as they are. The
   `references/` captures stay in the archive — they are not for publishing.
3. Check before publishing: every reference opens; every kuriscan link shows the same kuri and
   transaction hash as the post; names are the ones the people prefer.
4. Edits: either save an edited `draft.md` back to the same path as a new version (§5, if they have
   write on the book), or send notes — see §7.

## 7 · Notes and edits by email

A registered collaborator can mail the project inbox (example-project: `projects@tenant.example`) with
notes, a corrected draft as an attachment, or a question about the post. The directory agent
(**mnem-directory**) authenticates the sender, files attachments under that sender's own
`/uploads/<their slug>/`, and leaves the author a note. The author folds the changes into `draft.md`
and saves a new version (§5). Mail from an address that is not registered is left unread for a human.

## Checklist before handing over

- [ ] every quoted record has kuri · transaction · block · channel · time (zone stated)
- [ ] every figure has a caption with a working URL
- [ ] references numbered in order, every URL opened, nothing unread is cited
- [ ] `references/` captured; one SPA and one news capture looked at
- [ ] the draft record has `part:hasPart` → each figure and `rel:references` → each capture
- [ ] names as people prefer them; consent for anyone private
- [ ] staged batch shown to the author; pushed with their message; `head` shows the commit
