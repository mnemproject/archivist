---
name: mnem-performance-loop
expose: custodian
description: >-
  mnem-performance-loop — make ONE application measure its own request timings and drive them under a
  SECOND, repeatedly: onboard as the operator (which code book, which deployment, read access to its
  logs), read its `/_stats` + `REQSTAT` lines and its SUB-CALL breakdown, pick the single worst
  member-facing p95, change it in the app's CODE BOOK, push, file the `deploy_service` request,
  re-measure, keep or revert. Use this WHENEVER an app is slow, a route times out or is killed by a
  platform deadline, someone asks "why did that take so long / which part of it is slow", an app has no
  timing surface at all and needs one, a GET that should be instant is not, or a performance fix has to be
  PROVEN in production rather than asserted from a green suite. It is a LOOP per application, run again
  and again — one term at a time, each change attributed to a measured delta, and a change that does not
  move the number gets reverted. Ships through the app's own path (mnem-kilai push → mnem-request-loop
  `deploy_service`); it never hand-patches a deploy directory.
---

# mnem-performance-loop — an app that measures itself, improved on a loop

**The principle:** an application should measure its own request timings, and improving them should be a
loop that runs rather than a task someone remembers. This skill is that loop, per application. Design of
record: `docs/book-versions-and-isolated-timelines.md` § "The measure-and-improve loop". Worked reference:
**mnembyte** (`mnembyte/stats.py`, `mnembyte/server.py`, `tests/test_stats.py` — code book ch17).

```
   0 ONBOARD ─┐   ┌───────────────────────────────────────────────┐
   which book │   │                                               │
   which depl.└──▶ 1 MEASURE ──▶ 2 PICK ONE ──▶ 3 IMPROVE ─▶ 4 SHIP┼─▶ 5 RE-MEASURE
   log access      /_stats        worst p95      code book   push +│      delta?
     (once)        REQSTAT        member-facing  + a test    deploy│      yes → keep, loop
                   sub-calls                                      │      no  → REVERT, loop
                   request log   │                                │
                       └─────────┴────────────────────────────────┘
```

Each pass ends with a number and a decision. A pass that ends with a claim and no number has not ended.

**The target is SUB-SECOND at the p95 of every member-facing route** — a page or an API call a person
waits on. Not "faster than last week": under a second. Say the target out loud at the start of a pass and
compare against it at the end, so "improved" and "acceptable" stay two different findings. A route that
went 40s → 6s improved by a lot and still fails. Static and cacheable GETs have a stricter target again
(§8): those should be tens of milliseconds, because the correct answer for them is not to reach the app.

---

## 0. Onboard as the operator — before any measurement

You cannot measure an app you have not been told the identity of, and you cannot read its production
timings without being granted them. Do this once per app, at the start, and record the answers.

**Invoke `mnem-operator` first.** It establishes which operator identity you are acting as and opens the
vault holding that operator's coordinates and keys. Every step below is an operator act; none of it is
performed with custodian credentials you happen to have.

Then ask the user — these are questions, not assumptions:

1. **Which code book?** The app's source of record: its channel and book uuid. Every change in this loop
   is made there (§5), so an app whose code book you cannot name is an app you cannot improve — only
   hand-patch, which this skill forbids. If the answer is "the GitHub repo", that is a different artifact:
   stop and settle which one is the record before changing anything.
2. **Which deployment?** Which project, which service, which host — an app usually has more than one
   (a tenant deployment, a staging one, sometimes an apex and a `www`). You are about to attribute a
   latency delta to a change; measuring one deployment and shipping to another attributes nothing. Ask
   also which *version* is serving: a `--tag` cutover pins traffic by revision name, and later plain
   deploys build, succeed, and never serve.
3. **Read access to that deployment's logs.** Ask the user for it explicitly. The platform's request log
   is the authority on what the member experienced (§1), and without it you are reading one instance's
   in-process guess.

### The log-access grant

Ask for a **Google service account with read-only observability roles on that project** — `roles/logging.viewer`
and, on App Engine, `roles/appengine.appViewer` (plus `roles/monitoring.viewer` if you will read metrics).
Reader roles only: this loop reads logs and changes code, and nothing about it needs write access to the
platform. Ask for the narrowest thing that answers the question.

The grant is a **custodian act**, requested through the custodian console and fulfilled with the toolbox,
like every other privileged act in the estate — the operator asks, the custodian decides, the record shows
who granted what. **Say plainly what does and does not exist today:** the toolbox has no IAM-grant tool
(there is a declared `service_account` in the app runtime schema and nothing applies it), so today the
custodian performs the grant directly on the project and the request is the record of it. That gap is
tracked; do not describe it as a tool call that works. When the tool lands, this section names it and the
rest of the loop is unchanged.

Until you hold that access, run the loop on the app's OWN surfaces (`/_stats`, `REQSTAT` in whatever log
view you do have) and **say which numbers you could not see** — queue time and cold start are exactly the
terms an in-process meter is blind to, so a report built without the platform log has a named hole in it
rather than an unstated one.

---

## 1. Where the numbers come from — three surfaces, three questions

| surface | answers | scope |
|---|---|---|
| `GET /_stats` (in-process) | which stage to fix, right now, while you iterate | ONE instance, a bounded rolling window |
| `REQSTAT {json}` on stdout → Cloud Logging | the cross-instance and historical view; sinkable to BigQuery | the whole service, outliving the instance |
| the platform's own request log | **what the EDGE saw** — the authority | every request, including queue + cold start |

**The platform request log stays the authority on the user's experience.** It counts queue time and
cold-start time that an in-process meter cannot see, because the meter starts after the request reaches the
handler. The in-process surfaces answer the different question — *where inside the handler the time went*
— and they survive being read repeatedly while you change something. Use both: the platform's number for
what the member experienced, the app's numbers for which stage to fix.

### The `/_stats` contract (copy this shape; `mnembyte/stats.py` is the implementation)

- **Per-route p50 / p95 / p99 / max**, plus `count`, `errors`, `sampled`, sorted **slowest p95 first** —
  the order you want when something is wrong. A mean hides the tail that matters: the 502-second publish
  was invisible in any average that included the `/feed` reads around it.
- **A bounded rolling window.** `deque(maxlen=512)` per route. An unbounded list of durations is a memory
  leak on a long-lived instance; 512 × 8 bytes × routes is negligible and is enough samples for a p95 to
  mean something.
- **Nearest-rank percentiles**, never interpolated — every value reported is a real observed request, so a
  reader who goes looking for the p95 request finds it.
- **Bucketed by route TEMPLATE** (`/members/{member_id}/api-keys`), never the concrete path. Concrete paths
  give one row per member and per book: the table grows without bound, every row has a count of 1, and no
  percentile ever means anything. It also keeps member ids out of a surface that exists to be read during
  debugging.
- **Admin-gated, 404 to everyone else.** A public timing table is a map of which routes are expensive,
  which is the first thing worth knowing to make the service hurt. 404, never 403 — the same invisibility
  rule as the admin backend.
- **It says its own scope out loud.** `"scope": "this instance only"`, with `GAE_INSTANCE` / `GAE_VERSION`
  and `uptime_s`. App Engine runs several instances and a request lands on one of them, so a quiet table
  means "quiet on this instance". A reader who takes it for the whole service draws the wrong conclusion.
- **Skip the constant-time routes** (`/_stats`, `/healthz`) — they crowd the table and teach nothing.

### The middleware rules

- **Time in a `finally`.** A handler that raises is exactly the one worth timing — the slow ones fail.
- **The meter never breaks the thing it measures.** Wrap the whole record-and-log tail in a bare
  `except Exception: pass`. A debugging surface that can 500 the request is a liability.
- **One JSON object per line, prefixed `REQSTAT`,** printed with `flush=True`. Greppable now, parseable
  later; nothing else has to be built for the durable half to work.

### The fourth surface: the SUB-CALL breakdown — where the second actually goes

A per-route p95 tells you *which* route is slow and nothing about *why*. The answer is almost always in
the calls the handler makes underneath: reads against the index, store round trips, chain reads, the
outbound HTTP the handler does on the member's behalf. **One request is a fan of sub-calls, and the
request's duration is the shape of that fan.** Measure it, or you are guessing at which line to change.

This is old, settled practice on this platform: App Engine's **Appstats** (Google I/O 2010, *"Appstats —
instrumentation for App Engine"*) hooked the RPC layer so every request could be replayed as a timeline of
its own service calls, and reading that timeline is how you see that a handler made 300 sequential
round trips instead of one batched one. The modern equivalent is **Cloud Trace** — App Engine's older
standard runtimes report round-trip RPC latency to it automatically, and anything else instruments with
the [OpenTelemetry SDK](https://docs.cloud.google.com/trace/docs/setup/python-ot), which is now the
[recommended route](https://docs.cloud.google.com/trace/docs/overview) and renders the same
[waterfall per request](https://docs.cloud.google.com/trace/docs/trace-app-latency). The tool changed; the
question it answers has not.

You do not need a tracing backend to start. **The app's own per-stage timer is the poor version of the
same thing and it is enough to find the term** — mnembyte's `PUSH-TIMING <stage>=<ms> elapsed=<ms>` lines
attributed a 14.4-second publish stage by stage on the first run. What to look for in a fan, in the order
it usually pays:

| in the fan | what it means | the fix |
|---|---|---|
| **N sub-calls where 1 would do** | a per-item loop doing a round trip each | batch the read; ask the index once for the set |
| **sub-calls in series that share no data** | latency added, not work | run them concurrently, and re-measure — parallelism that does not move p95 means the cost was elsewhere |
| **one sub-call holding most of the time** | the real term; the rest is noise | fix that one, ignore the others this pass |
| **the fan grows with the member's data** | the shape problem of §7 | move it off the request path — a faster fan on a growing fan is a delay, not a fix |
| **stages summing to far less than the request** | the time is outside your instrumentation | queue, cold start, or middleware — go to the platform log |

Two warnings, both paid for in this loop's own history. **Parallelising sub-calls is a hypothesis, not a
fix**: parallelising the store puts moved 6,916ms → 8,912ms while the book grew 54 → 105 objects, so the
change was confounded and unattributable and had to be reverted under §6 — measure it against a fixed
corpus or not at all. And **a stage timer that buffers measures only the requests that finish** (§4).

### Optimise the CALLS, never the STORAGE

**Reducing sub-calls must not reduce what is stored.** The tempting fixes are the ones that make a
handler faster by keeping less: don't seal it, don't record the action, drop the manifest, skip the
per-file licence, stop writing the audit leaf. Those trade a permanent, irreversible loss of record for a
latency number — and the loss is invisible in every measurement this loop takes, so the loop would score
it as a win.

The legitimate moves all keep every byte and change only *when and how many times it is touched*:

- **Read a projection instead of the source.** The index already holds a resolved view; descend to the
  record instead of walking the tree. Same bytes, one read.
- **Batch.** One request for N records instead of N requests. Same bytes, fewer round trips.
- **Move it off the request path.** The windowed write rail, a task queue, a background commit. Same
  bytes, written after the ack instead of before it. Instrument the new path in the same pass.
- **Cache a derived copy, addressed by content.** A mirror, a CDN object, a precomputed feed. Same bytes,
  plus a copy — never *instead of* the record.
- **Don't re-do identical work.** Content is hash-addressed: if the bytes are unchanged the write is a
  no-op you can skip. Same bytes, no re-seal.

The test: after the change, can every record the app held before still be read back? If the answer needs a
qualifier, the change is out of scope for this loop and belongs in a data-model decision
(**com-mnem-data-modelling-auditor**), taken on its own merits and not as a latency fix.

### Instrumenting an app that has none

Port the shape above before you optimise anything. An app with no timing surface has no loop — step 1 has
no input and step 5 has nothing to compare against, so every "improvement" is a guess. Adding the meter is
the first pass of the loop, and it ships the same way every other pass does (§5).

---

## 2. One term at a time

**Pick the worst p95 that is also on a member-facing path.** Two changes at once cannot be attributed: if
the number moves you do not know which change moved it, and if it does not move you do not know which
change to revert.

"Member-facing" is the second filter for a reason — the slowest route in the table is sometimes an
admin export nobody waits on. Rank by `p95_ms`, then take the first row a member actually blocks on.

Record the chosen term, its p95, and the sample count before you touch code. That triple is what step 5
compares against.

---

## 3. The honesty rule — a green suite is not a latency claim

**mnembyte's publish passed 549 tests while taking 502 seconds in production, and was killed at 603
seconds by App Engine's 600-second request deadline.** The suite was green the whole time.

An in-memory harness has no shard descent, no store round trips, and no cold start. It exercises the
control flow and says nothing about the wall clock. So:

- A test proves the SHAPE changed (the new code walks one folder where the old walked the tree). A
  production measurement proves the TIME changed. Both are needed; neither substitutes.
- Write the test so it **fails against the old shape** — count the store calls, assert the folder depth,
  bound the number of round trips. A test that only asserts the result still passes after a regression.
- Never report a latency improvement from a local run. Report it from `/_stats` or the platform request
  log after the deploy, with the before and after numbers side by side.

---

## 4. Instrumentation must emit AS IT GOES

**A stage timer that buffers its stages and prints them once before `return` measures only the requests
that finish.** This mistake was made during exactly this work: the request under investigation was one the
platform KILLED at the deadline, so the buffered timer reported nothing at all — the single run that
mattered was the single run that produced no output.

The rule: **print each stage line the moment that stage ends.** A run that dies then names the stage it
died in, which is the whole question. The same applies to any accumulate-then-flush metric on a path that
can be killed, cancelled, or time out.

Corollary: the per-request `REQSTAT` line and the `/_stats` record both live in a `finally`, so a 500 and a
timeout that still returns are counted. A hard kill by the platform returns nothing to any in-process
surface — which is why the platform's own request log stays the authority (§1).

---

## 5. Ship through the app's own path

The app's **code book is its source of record.** What ships must be derived from that record.

1. `clone` / `checkout` the code book, change it, `commit`, `push` — **mnem-kilai**, and for an app's
   deployable follow its "codebook" subskill (step 7 there: the two-party deploy). Take the FULL clone and
   a real `commit` for a source book: a `--shallow` push appends leaves without moving `vcs/refs`, and a
   deploy checks out by ref.
2. File a **`deploy_service`** request against the custodian's request book; the custodian fulfils it —
   **mnem-request-loop** (custodian side), **mnem-archivist-operator** / **mnem-correspondence** for filing
   it operator-side.
3. **Never hand-patch a deploy directory.** A change made only in what ships is a change that exists in no
   record: the next deploy from the book silently reverts it, and nobody can say what is running. Pushing
   as an actant is also necessary rather than sufficient — the rebuilder ignores a root anchored by an
   off-list key (the trusted-publisher gate). Confirm publisher trust before anchoring real deploy code.

---

## 6. Re-measure, then keep or REVERT

Drive the route, read `/_stats` and the `REQSTAT` lines for the new version, and compare against the triple
recorded in step 2. Then decide, out loud, with the number:

- **The number moved** → keep it, and **record the delta IN THE PLAN OF RECORD** — the
  `docs/<thing>-build-plan.md` entry for that part; the PR body when the work has no plan; or, on a
  codebook where a landing push needs no PR (`mnem-build-loop` §6), the push's own commit message —
  the record the book itself keeps. The delta is the route, the number before and after, sample
  counts, and the version ids — **a number ATTRIBUTABLE to that part, in whatever form the plan
  records numbers** (plans that predate this rule recorded theirs as prose in an outcomes section;
  those stay valid — the requirement is attributability, not a template). Then start the next pass
  on the new worst row.

  **Naming the destination is what makes the number checkable later**, and it was missing: recording
  was instructed and pointed nowhere, so no delta was written anywhere a reviewer could look
  (observed in the originating estate at review time: 0 of 20 plan docs mentioned `p95`). A rule that
  depends on an artifact nobody was ever told to write is unenforceable however well it reads.

  **What this does and does not give `mnem-build-loop` §3.** It does NOT make "measured flat" legible —
  a flat change is supposed to be reverted, so on this loop's own account no record of it should exist,
  and naming a destination cannot conjure one. What it gives §3 is the ABSENCE: once a kept part is
  required to record its delta HERE, a measured part still in the tree with no delta here is visibly
  unattributed. §3 asks for the absence, not the flatness. An earlier draft of this paragraph said §3
  "has to detect" the flat measurement, which described §3 before it was inverted and claimed more for
  this change than it delivers.
- **The number did not move** → **first check the measurement was valid and the path actually RAN**
  (§6b's last section — two evidence-bearing questions; an inert change fails the second without ever
  having been tested). Both yes → **revert.** No debate, no "it should help under load". The measurement is
  the whole authority the loop has, and keeping unattributed changes is how the next pass stops being
  attributable too.

**Reverting is cheap, and this is why.** Content is hash-addressed and sealed bytes are immutable, so
*every root kuri a book has ever anchored is still, right now, a complete and readable tree* — nothing was
retained deliberately because nothing was ever destroyed. A revert appends a new anchor whose tree happens
to be an older one; the root you reverted away from stays readable, so a revert is itself revertible
(`docs/book-versions-and-isolated-timelines.md`).

> **State of the mechanism, honestly.** The *property* above is true today. The addressable surface over
> it — the `book_version` record, `list_versions(book)`, and `revert_book(book, to_root_kuri)` — is PR A/B
> of that same doc and **is not built yet** (`physical.book_versions` does not exist; grep confirms). Until
> it lands, a revert means finding the earlier root in the anchor history and re-anchoring it by hand,
> which is exactly the friction the doc names. On a code book, revert and deploy stay **separate acts**:
> reverting the record must not silently change what is serving, so a revert is followed by its own
> `deploy_service` request.

---

## 6b. Three ways a measurement lies, each one lived

Learned making a clone fast (2026-08-23/24, mnem-archivist #626–#629). None of these is exotic; each cost
a round of work and each looked like a result at the time.

**Warm against warm, or it is not a comparison.** The first numbers taken for a new batch route were a
COLD backing store against a warm one, and appeared to show the batch losing. On a gcsfuse mount — or any
lazily-populated cache — the first read dominates whichever path takes it. Run each side twice and use
the second, or state "cold" in the number.

**Collapsing round trips does nothing if the server then does the work serially.** A batch endpoint
replaced N requests with one, and measured at THE SAME milliseconds per object as the per-object path:
its handler resolved the kuris in a `for` loop of blocking I/O. The client's round trips were removed and
the per-object WAIT was merely relocated into the handler. **Ask where the N went, not whether the 1
happened** — an endpoint that accepts N things is not concurrent because it accepts N things.

**A correct, deployed optimisation can be completely INERT, and only a measurement finds it.** An
authorization saving that should have removed every per-object mint showed the mints still being paid: the
deployment's private bucket answers each read with a 302 to a per-object SIGNED URL, which a book-wide
token cannot carry, so the gateway redirected and the mint came back through the redirect. Nothing was
broken. The code was right, the deploy was real, and the path never ran. A design argument could not have
found this — it had already concluded otherwise.

The common shape of all three: **a real improvement that changed no number, because the reason lived one
layer away from the layer that was changed.**

**How this squares with §6's "the number did not move → revert".** It does not weaken it. §6 assumes the
number is a VERDICT on the change, and each trap above is a way for that assumption to be false. Two
questions establish it, both answerable with evidence rather than with a story:

> **1. Was the measurement valid?** Same shape, warm against warm, enough samples. If not, it is not a
>    number yet — re-measure, then apply §6 to the number you get.
>
> **2. Did the path execute? Prove it.** Not "it should have" — a log line, a counter, a grep for the
>    call site. If it never ran, the experiment did not test the change, and reverting discards a correct
>    change on the strength of it. Fix the wiring, then re-measure.

**Both yes, and the number did not move → §6 stands. Revert.** There is exactly one way past that, and it
is expensive on purpose: **name the specific layer that is blocking the win, go fix it, and measure the
pair together.** If the two together do not move the number, both go. Naming a layer means naming a file
and a mechanism — "the handler resolves its objects in a serial loop" — and it commits you to the second
change now, not later.

**IT FIRES ONCE PER CHANGE. It does not recurse, and that is the whole difference between a discipline
and an escape hatch.** Nothing in the paragraph above stops you naming a layer, fixing it, measuring
flat, and then naming the NEXT layer — every step honest by the letter of the rule, and three unattributed
changes permanent at the end of it. That is not a contrived reading; it is what the work behind this
section actually looked like: *grant inert → mount the bucket → batch inert → parallelize the server →
still 105 requests where 8 would do → restructure the walk.* **Four layers deep, and nothing was ever
reverted.** It came out right, and it could just as easily not have.

So: if the pair does not move the number, both go — you do not get a third.

**The rebuild escape, and the three things that keep it from being one.** Some work genuinely needs four
layers before any number moves. Calling that a REBUILD and taking one verdict over the whole chain is
legitimate — and left there it is strictly WEAKER than the recursion it replaces, because it turns four
verdicts into one with no limit on the chain's length. The reviewer of this section built the evasion in
one move: batcher lands flat, exception fires, pair still flat, rule says both go — and instead you say
"I can now see this was never one layer, it is a rebuild", add a third change, the number finally moves
8%, and all three are kept although the first measured flat on its own. Every sentence compliant.

Three constraints, all objective, and the first alone closes that door:

1. **A rebuild is DECLARED BEFORE ITS FIRST PART LANDS**, in writing, as a plan of record — this repo
   already has the form (`docs/<thing>-build-plan.md`, `mnem-build-loop` §1). It cannot be discovered at
   the moment a revert is due. That is the whole point: "I can now see" is a claim about past foresight
   and nothing can check it, so it cannot be what separates a rebuild from a revert.

   **And the PART LIST is fixed at declaration.** `mnem-build-loop` §1 says plans absorb design changes
   by edit and commit, and it is right — but that governs the DESIGN of the declared parts, not the
   LENGTH of the chain. Otherwise the evasion just moves: declare two parts honestly, both land, measure
   flat, the chain should go — and instead you EDIT THE PLAN to add a third, which is not a dodge of this
   constraint but an instance of it. Four deep again, every constraint satisfied at every step, and the
   "end" that owes attribution moves with each doc commit. This is the likelier abuse than a
   deliberately broad plan, precisely because it is available to someone whose first declaration was
   modest and honest.

   So: **adding a part after the first has landed is a NEW CHANGE under §6**, and it carries its own
   number. Re-planning is always available and always allowed — it starts a new chain; it does not
   rescue the one that did not pay.
2. **It is ONE revertible unit.** If the chain does not pay, the chain goes — not the last link.
3. **It still owes attribution at the end**, once, over the whole thing. A rebuild changes how MANY
   changes share one number; it never removes the number.

If you cannot write the declaration before starting, you do not have a rebuild — you have a change that
did not work and a hope about the next one. The honest sentence is "this needs four changes and here is
the number after all four", written down first.

**"It should help under load", "it is a precondition", "it will pay off once X" — these name no layer and
buy nothing.** That is the sentence §6 bans, and it is the one this section could most easily be misread
as licensing. **When you cannot tell, revert:** an unattributed change that stays is how the next pass
stops being attributable too.

Worked, against the three traps above: trap 1 fails question 1 — re-measured warm, the batch won. Trap 3
fails question 2 — the path never ran, and the fix was a bucket mount, not a revert. **Trap 2 passes
both**, so it was a genuine §6 revert candidate; it survived only by the exception — the blocking layer
was named (a serial `for` of blocking I/O in the batch handler), fixed, and the pair measured together.
Had that second change not been made, the first should have gone.

## 7. What NOT to optimise — fix the shape, not the constant

**A constant factor on a term that is O(everything) leaves the growth curve intact.** Halving the cost of
a full-tree walk buys one pass of relief and then the tree grows back past it. The measurement that
distinguishes the two cases is cheap:

> **If the second item a member creates is slower than the first, the fix is to move the work off the
> request path.** Making that same work faster leaves the curve it sits on exactly where it was.

Name the shape before you choose a fix:

| symptom in the numbers | shape | the fix |
|---|---|---|
| p95 rises as the book grows | the handler touches O(book) | read via the index projection; descend the shard path, never walk the tree |
| p95 rises with each item the member owns | the handler re-does per-item work inline | move it off the request path (the windowed write rail, a drain, a background commit) |
| p95 flat, all of it in one call | a genuine constant | now a constant-factor fix is the right fix |
| a fat tail with a normal p50 | cold start, or one slow shard | read the platform log — the in-process meter cannot see cold start |

Two more that look like wins and are not: making a route faster by removing a bound it was enforcing
(pagination, an auth check, a shard cap), and moving work to a background path that then has no timing
surface of its own — instrument the new path in the same pass, or the time has only become invisible.

---

## 8. Making a GET instant — the ladder

A GET a member waits on should be **tens of milliseconds**, and the way to get there is not a faster
handler. It is to answer from further out. Climb this ladder in order and stop at the first rung that
holds; each rung below is an order of magnitude the one above never pays.

**1 — Don't reach the app at all.** Bytes that are the same for every reader are a static object, not a
render: put them on the object store behind the CDN host and serve them there. This is what mnembyte's
publisher does — it mirrors a reel's subtree to `cdn.<domain>` and the app never sees the request. The
gate on that mirror re-reads the anchored visibility per byte and fails closed, which is the rule: *the
public plane is a projection of what is already marked public, never a shortcut around the marking.*

**2 — Make it cacheable, and say so in the header.** An immutable, content-addressed object gets
`public, max-age=31536000, immutable`; an index or feed that changes gets a short `max-age` (60s) so it is
still cached, just briefly. Set `Cache-Control` at write time, per object. An object with no
`Cache-Control` inherits a bucket default nobody chose, which is how a permanently-immutable asset ends up
revalidated on every view — surface that case as a defect rather than accepting it silently.

**3 — Give the object an address that never changes for the same bytes.** Content addressing makes a URL
permanently cacheable at every layer for free, and it makes cache invalidation a non-problem: new bytes
are a new address. The corollary is a rule this loop has already broken once — **one derivation of that
address.** A page that recomputes where it thinks the bytes are, while the publisher writes them
somewhere else, serves a plausible URL that 404s at every layer, and the fastest possible 404 is worth
nothing. The address is recorded by whoever wrote the bytes and read back by everyone else.

**4 — Precompute the answer off the request path.** If a GET must render, let it render something already
assembled: a feed built when the data changed, a projection the index maintains, a task-queue write that
lands before anyone asks. A read that assembles is a read that scales with the corpus (§7).

**5 — Only now, make the handler faster.** Descend the shard path instead of walking the tree, batch the
sub-calls, drop the redundant round trip. This is where `read_posts` went from 595s to 1.2s — a bounded,
newest-first descent replacing a whole-book walk. Real, and still the last rung, because rung 1 would have
made it free.

### App Engine specifics that decide whether any of this works

- **The request deadline is real and it is a kill.** Automatic-scaling standard gives a request 600
  seconds and then terminates it; the handler returns nothing, so no in-process meter records it. Any work
  that can approach the deadline belongs on a task queue with a fast ack, not on the request.
- **Route tasks explicitly.** An App Engine task carries `app_engine_routing`; without it the task goes to
  the `default` service — which in a tenant project is usually a different app entirely. It will 404 there,
  silently, while the enqueue side reports success.
- **Cold start is in the member's number and not in yours.** It shows as a fat tail with a normal p50 and
  it is visible only in the platform log. Diagnose it there before optimising a handler that is fine.
- **`static_files` handlers are served by the platform, not your process** — same rung 1 idea, inside
  App Engine. Anything shipped with the app and identical for every reader belongs there.
- **A `--tag` cutover pins traffic by revision name.** Later plain deploys build, succeed, and never
  serve — so a re-measurement can faithfully measure the version you did not change.

---

## Boundaries

| the work | the skill |
|---|---|
| establishing the operator identity + vault this loop acts as (§0) | **mnem-operator** |
| pushing the change into the code book (clone/commit/push, the codebook subskill) | **mnem-kilai** |
| filing / fulfilling the `deploy_service` request | **mnem-request-loop** (custodian), **mnem-archivist-operator** (operator side) |
| reading a deployed app's logs, Cloud Run / App Engine mechanics, the deploy footgun ledger | **mnem-gcp-deploy**, **mnem-appengine-deploy** |
| running many units of work as tickets through build → review → merge | **mnembyte-devops**, **mnem-build-loop** |
| designing the data model / folder shard taxonomy the O(book) fix depends on | **mnem-app-data-modeling**, **com-mnem-data-modelling-auditor** |
| free-text "why is this slow" to the custodian when you cannot deploy | **mnem-correspondence** |

This skill owns the loop and its honesty rules. It performs no push and no deploy of its own.
