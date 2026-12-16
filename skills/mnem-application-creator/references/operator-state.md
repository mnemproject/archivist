# Operator state is derived from correspondence

> Moved word for word from `SKILL.md` of `mnem-application-creator` (hone step SK2, `docs/design/hone-mnem-application-creator.md` §6). **Load this when the person asks what keys, books or answers they hold.**

## Operator state is DERIVED from correspondence — never hand-collected

Learned on OAR, 2026-09-18. The owner of a project needed the code book's content key to push and did
not hold it, so the reflex was `ops/collect-keys.py --book <uuid>` with the uuid copied out of the build
plan. It worked, and it was the wrong shape: a hand-named book is one grant, applied once, with nothing
recording that it was applied or what else the custodian had sent.

**The principal book IS the operator's inbox, and the vault is a projection of it.** Everything a
custodian does FOR an operator lands in that operator's principal book: key deliveries under `/keyring`
(`content.keydelivery`), answers under `/correspondence/<YYYY-MM>/<DD>/<request-uuid>.yobj`
(`bootstrap.correspondence_delivery`), what is running under `/deployments/<project>/<code_book>/…`,
and the seat itself. So "what keys do I hold", "which projects am I on", "was my request answered" are
all the SAME read: walk the principal book from a cursor and APPLY what is new.

**The reference implementation exists — use it, do not re-derive it.** The Reading Room's
`readingroom/mailbox.py` `Mailbox.apply(archive, collect=BrowseService.collect_keys)` is exactly this:
a SEEN-set cursor rather than a watermark — `applied` is the set of envelope KURIS the room has already
acted on (`mailbox.py`: `s["kuri"] not in applied`), which is what makes a re-filed status advance safe:
superseding writes a NEW envelope, so the advance is seen once and re-applying is impossible. (The
uuid-keyed set is the HUMAN's `seen`, a different thing at a different layer.) Beside that seen-set the
room keeps `applied_root`, the root the last apply ran against, so a collection runs only when the
principal book has actually moved — on the first apply, where there is no recorded root, it runs anyway.
Every effect is recorded as it is applied (`keys_collected`, offered coordinates, a new project's
books). `ops/read-correspondence.py` is the CLI over the same lanes with the same cursor
at the identity's `state/correspondence-cursor.json` — identity-scoped, because two seats on one archive
are two inboxes. `POST /api/archives/{archive}/mailbox/apply` is the button.

**The rule for an application built on this pattern:**

1. An operator-facing tool that needs a key, a coordinate or an answer reconciles from the principal
   book first (`apply`), and only then acts. `collect-keys --book` is the repair path for a named
   grant, not the way state is obtained.
2. The cursor is a seen-set of leaf identities per lane, stored per IDENTITY, and it never touches the
   human's read/unread state — the machine's cursor and the person's are different questions.
3. Every apply records its effects. "The key is in the keyring" is a fact about the vault; "the key was
   collected from grant `<uuid>` at `<root>` on `<date>`" is a fact about the world, and only the second
   one can be audited or replayed.
4. A stale vault is a vault whose cursor is behind the principal book's root — check that, not the
   file's mtime. Two stale copies (a vault cache and a plan note) once agreed with each other for two
   days and were both wrong; the principal book was right the whole time.

The build plan should name the principal book and the cursor path in its COORDINATES section beside the
project's books, so a fresh session reconciles instead of guessing.

## The 2026-09-17 incident and the three habits (moved from SKILL.md, verbatim except one name)

**Why this is a rule and not a preference.** Coordinates that live only in the operator vault or in an
agent's memory go stale silently, and — this is the part that bites — **two stale copies agree with
each other.** Observed 2026-09-17 on a live build: the vault cache was two days old, a project note
said the books were "still owed", and the human/infra gate in the plan still read `pending`. All
three agreed. The next session read one to confirm another, concluded no project existed, and began
preparing a `new_project` fulfilment for a project that had been standing for days — while the code
book it was about to create was already provisioned and empty.

A stale copy in the plan is a **diff** somebody notices in review. A stale copy in a cache is a silent
disagreement with the chain, and nothing renders it.

**Three habits that follow:**

1. **A gate's status is checked against the ledger, never against the note that last described it.**
   `ops/refresh-vault.py --deployment <d> --identity <id>` is the cheap authoritative read (it prints
   `+ projects gained: …`). Run it before believing any "still owed".
2. **Name the signing identity per act.** An operator commonly holds two addresses on one deployment
   — an owner/publisher and a participant — with the same human-readable label. They are not
   interchangeable, and "push as <identity>" is not an instruction anybody can follow. Without
   `--identity` a vault-bound script acts as the machine's active identity (`ops/identity.py show
   <deployment>`), so check that before relying on it, and pass `--identity` for an act that belongs to
   the other seat.
3. **Record what a surface REFUSES.** A relay that 403s keyless `channel-metadata` reads is a fact
   the next person will otherwise rediscover by spending calls on it.

## Habits kept from the old coordinates section (moved from SKILL.md, verbatim)

Do the same for anything else whose loss costs a live investigation: which secret holds which hand
(the one named `custodian-key` is not necessarily the custodian), and which venv can run the ops
scripts.
