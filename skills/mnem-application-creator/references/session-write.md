# The session-write pattern (Layer 3 user-facing writes)

> Moved word for word from `SKILL.md` of `mnem-application-creator` (hone step SK2, `docs/design/hone-mnem-application-creator.md` §6). **Load this when a user-facing write is designed or a layer-3 app is built.**

- **Multi-user DATABOOK writes (the default for user-driven state) — INCLUDING account/auth writes**: the
  **session-write pattern** (`docs/app-session-write-pattern.md`, BUILT; example-project + whispersonthenet
  are the live references). This is the default for EVERY user-facing write — signup, email
  verification, profile edits, pins, settings — not only high-tempo content; a user-facing write must never
  block on a chain anchor (the fast-ACK-vs-inline-anchor standard lives in **mnem-app-data-modeling §5**).
  The uniqueness temptation (unique @handle) is NOT a license for an inline anchor — use an overlay-checked
  claim (read anchored ∪ pending, then append), not a 30 s synchronous commit. (loops built signup as an
  inline anchor → 37 s "hung" signups; the fix was moving it onto this rail.) Three parts, and getting the
  DATA MODEL right matters as much as the commit:
  - **Data model (yettagam): user state is a FIELD ON THE ENTITY yObj, UPDATED IN PLACE** — a re-version of
    the same yObj at its OWN logical path (a check-in flips the `event_checkin_card`'s
    `status`→`checked_in` + name + time) — NOT a parallel append-only side record. The entity IS the state.
    (An append-only child record is the wrong shape when the domain object owns the state — the first
    example-project build made exactly this mistake; the card-update re-version is the fix. Append is right
    only for genuinely additive logs — messages, events.) The session ACTION is then a yObj MODIFY at the
    entity path: stage the updated yObj as a file-leaf (`archiver.archive` + `ActionSession(...).log.record_add`,
    `leaf_kuri==content_kuri`), which replay's `apply_leaves` re-versions. (`ActionSession.add` stages MEDIA
    leaves; a document/yObj update builds the action on the log directly.)
  - **Commit:** the request path stages that action + schedules the window commit (`content.app_session`:
    `record_and_schedule`, ACK = staged AND scheduled, **≈ sub-second, NO chain/lock on the request path**);
    the **18 s window** closing fires ONE task-driven committer (`bootstrap.session_commit.commit_window` —
    §6 replay + rebase + gate + CAS, **ONE anchor per window for the whole batch — O(1) in the number of
    writes**, vs ~one 6 s-block anchor PER write if you anchored inline). Session name is deterministic per
    window (`window_id = floor(epoch/18)`); the commit task name is per-`(book, window)` so every request
    attempts the create but exactly one task exists (idempotent). Idle app = zero tasks/anchors, scale-to-zero.
  - **Reads: session-scratch cache FIRST, then the index.** Resolve path→kuri via the master index (never
    walk the tree — deployed-runtime bullet): `GET /books/{uuid}/root_kuri` for the root + `GET
    /books/{uuid}/list?folder=<path>` to resolve path→kuri from the projection, then fetch ONLY leaf blobs
    from the media gateway — never fetch+parse+decrypt folder nodes over the gateway (that's the slow
    tree-walk that a wrong/absent book resolution silently falls back to). Two things to know: the index
    projects the channel's ANCHORED root (not your latest commit_kuri, which runs ahead between checkpoints
    under Minimal policy — resolve the root from the index, don't assume it equals your last commit); and an
    empty channel (no anchored root) 404s "unknown book" — so if reads 404, first confirm you're resolving
    the RIGHT book uuid on the RIGHT channel before suspecting the index (the custodian keeps every one of
    its channels projected — see mnem-archivist-operator's completeness rule + `ops/verify-index-completeness.py`).
    Check the ephemeral session scratch FIRST — a DIRECT GET of
    the entity's staged action across the last few windows (no `objects.list` on the read path) — for
    read-your-write. A check-in is monotonic (pending→committed; status only ever flips TO checked_in), so
    preferring the pending re-version is always safe. The scratch is the **"temp authority": a SHARED GCS
    cache, NOT a per-instance local file** (Cloud Run instances share no disk — a local-FS cache would be
    invisible cross-instance + lost on recycle); the chain is the durable authority; the logical path is the
    mutable pointer the tree/index keep, and the durable bytes are content-addressed at
    `gs://<dep>-content/<book>/blake3/<ab>/<cd>/<hash>` (immutable, one object per version).
  Provision per app with `ops/provision-session-write.sh` (queue + janitor + born-ephemeral `sessions/`
  TTL). CODEBOOKS are exempt (single-author kilai pushes); the dividing line is contention, not book type.
  **Read the deployed-runtime bullet BEFORE shipping a public one** — the Cloud Run realities (build-once,
  index reads, lock-free writes, fresh committer connection, shared-secret committer auth) are load-bearing.
