---
name: mnem-build-loop
expose: custodian
description: >-
  mnem-build-loop — the autonomous multi-PR build process: a plan-of-record doc executed as a
  sequence of small PRs, each through a background REVIEW→MERGE gate (auto-merge on green, with the
  operator's standing authorization), then SYNC and continue — with the "track your experience"
  discipline folding every lesson into the relevant SKILL.md through the same gate. Use this
  WHENEVER a build is bigger than one PR: executing a build plan (mnembyte, the forge), a
  multi-slice refactor (the Databook extraction), or any "keep building autonomously; PR-by-PR;
  review and merge on green" directive. This is the **mnemstudio project skill**: PLAN WITH THE USER
  first (settle scope + the PR list collaboratively), then EXECUTE that plan autonomously in loops —
  branching, PR-by-PR, syncing/rebasing and continuing across merges (git PRs, or mnem-kilai pushes +
  pull_requests for a codebook). It sequences the loop and keeps it honest; the specialist
  acts stay with their skills (mnem-kilai for codebook pushes, mnem-gcp-deploy for deploys,
  mnem-application-creator for app scaffolds, mnem-custodian-console-testing for driving a governed
  request against a live tenant to FIND the work).
---

# mnem-build-loop — plan · PR · gate · sync · learn

> **Status (2026-07-20): distilled from a live run.** The Databook extraction + the mnembyte/forge
> planning shipped through this loop as PRs #286–#288 — including the loop catching and fixing its
> own stale documentation (#288). This file IS the process; improve it through itself.

**The shape:** a durable PLAN names the PRs; each PR is built, tested, and handed to a background
REVIEWER that merges only on green; after each merge the working state SYNCS to main and the loop
continues without waiting — stopping only at marked human/infra gates. Every lesson learned lands
in a SKILL.md through the same gate, so the process compounds.

```
PLAN (docs/<thing>-build-plan.md, committed)          ← executable, self-contained, PR-by-PR
  └▶ per PR:  branch off fresh main
              IMPLEMENT (delegate by the routing ladder; core/security stays in the main loop)
              TEST green against worktree source + hygiene gates
              OPEN the PR (gh pr create · or a kilai pull_request for a codebook)
              GATE: background reviewer — suites, diff inside `touches`, then adversarial review
                    + spec conformance (checks a program can fail first, the model's reading last)
                    → all green: squash-merge (keep branch) → else: a return record, THIS PR only
                    (three returns → back to the plan)
              SYNC: fetch main, rebase/branch the next PR, continue
  stops only at HUMAN/INFRA GATES (deploys, chain writes, purchases, seating) — flag, never guess
  LEARN: every footgun → the owning SKILL.md, through this same loop
```

## 1 · The plan is a committed document, not a chat

- **Plan WITH the user, then commit it.** A mnemstudio project starts collaboratively: agree the scope,
  the foundation to reuse, and the PR list with the user BEFORE looping — the loop is only as good as the
  plan it executes. Once settled, write it to the doc below and commit; from there the loop runs it
  autonomously (stopping only at the plan's marked gates). Re-plan with the user when scope shifts.
- `docs/<thing>-build-plan.md` — **plan of record, executable by a fresh session/machine with no
  originating conversation**: what it is, the foundation it reuses, PREREQUISITES gated up front,
  the PR list with per-PR **acceptance criteria**, the ordering, and the human/infra gates marked
  explicitly. (Worked examples: `docs/mnembyte-build-plan.md`, `docs/forge-build-plan.md`.)
- **Each PR entry carries two more lines: `touches` and `reads`.** `touches` lists the files or
  directories the PR may change. The gate checks the diff against it (§3), so it has to exist before
  the work does. `reads` names the earlier PR whose OUTPUT this one consumes: a function it calls, a
  record shape it reads, a file it edits after that PR. If you cannot name what crosses, write
  `reads: none`. Order in the list is the order someone typed the entries, not a dependency.
  Entries with `reads: none` and disjoint `touches` can be built in parallel worktrees.
- **The plan has a `Constraints from accepted work` section, and the next part is cut against it.**
  §5 says where a lesson goes; this is the one place it changes how the REMAINING parts are split. When
  a PR merges and taught something that holds for every later part ("adapters keep keyword arguments
  exactly", "this table is append-only"), add one line here: the constraint, and the PR it came from.
  Re-read the section before branching each part (§2's audit) and before re-planning with the user.
- Plans absorb design changes by EDIT + commit — the doc is where the current truth lives; a chat
  correction that never reaches the doc will be lost to the next session. **What this licenses is
  changing the DESIGN of a declared part, not lengthening the part list to cover work already done** —
  §3's spec-conformance bullet diffs the plan from the commit that CREATED it to the PR tip for that
  reason, and says what a reviewer does about each kind of change.
- Checkpoint build STATE to memory at every milestone (branch, commits, what's landed, what's
  next) — the loop must survive context resets and machine changes.

## 2 · Per-PR execution

- **Before implementing, audit the item against the code — and check INVOCATIONS, not just symbols.** A
  committed plan's PR list is a hypothesis written before the code moved; a later PR or a sibling layer can
  absorb an item, and — the subtler trap — a mechanism can EXIST while nothing wires it. So a resumed plan
  re-audits each remaining entry against the code before branching, and the audit confirms the thing is
  actually CALLED, not merely defined. Worked example (2026-08-05, the App-Engine-toolbox bridge): §4 named
  a `teardown` item; a first grep found `make_platform_teardown` already built two PRs earlier and I
  concluded "done, skip it." That was half right and half wrong. Grepping for the INVOCATION
  (`make_platform_teardown(`, not the bare name) showed it is called only in tests — `decommission_app`
  merely ACCEPTS a `teardown` seam and `ops/app.py` injects none, so the operator decommission path tears
  down no cloud at all. The audit's payoff was double: it stopped a redundant rebuild of the mechanism AND
  it surfaced a real gap the plan had marked done. Note how the miss was caught: the review gate re-ran the
  same grep, saw the "consumed by" claim was docstring mentions rather than call sites, and returned
  NOT-GREEN — a symbol-presence grep is not proof of wiring. The plan says what to check; the code says
  what's left; an `<name>(` invocation grep says whether it is actually wired.
- **Branch off FRESH main** every time (`git fetch origin main && git checkout -b <name>
  origin/main`) — never stack unmerged PRs unless the plan says so.
- **Delegate by the routing ladder**: scout = read-only mapping/surveys; builder = routine
  implementation from the settled spec; the MAIN loop keeps novel, cross-cutting, and
  security-sensitive code (key delivery, auth, chain writes). A delegated result that comes back
  wrong twice escalates a tier, never retries a third time at the same tier.
- **Test against WORKTREE source**: a worktree has no venvs, and main's are editable installs pointing at
  the MAIN repo. Do not hand-roll the PYTHONPATH recipe, and do not re-run main's side by hand: from the
  worktree run `ops/test-touched.sh --venvs-from $M` (review rounds) or `ops/test-compare.sh --venvs-from
  $M` (the full gate before merge). They use main's venvs with the worktree's copies of the service
  packages those venvs import first on PYTHONPATH, print each suite's python and source, refuse (exit 2) a
  suite that would import main's code (or a package the PR deleted), and diff against the merge-base's
  CACHED baseline (`ops/test-baseline.sh`, computed once per commit per
  machine). Every such run takes the machine's one suite slot (`ops/suite-lock.py`); if you run pytest
  directly on a whole suite, wrap it in `ops/suite-lock.py --`. Exit 2 "venvs do not match HEAD's pins"
  means main's venvs lag the pins, not that the PR is broken: `ops/setup.sh --deps` in main, or build a clean
  source (`git clone --shared <repo> <dir> && ops/setup.sh --uv --root <dir>`) and pass `--venvs-from <dir>`.
  Run every suite the diff can reach, note the counts.
- **"Every suite the diff can reach" includes the cross-service `tests/` directory**, which is a separate
  run from the per-service ones and is the one that gets skipped. A merged PR broke it this way: the
  change touched `services/content`, the content/bootstrap/index suites were run and green, and a fake in
  root `tests/` took the old signature. **When CI is unavailable, the suites you choose to run ARE the
  gate** — so choosing by "which service did I edit" is choosing to not run the one that spans them.
- **If CI is down, say so in the PR body with the reason.** GitHub Actions failed repo-wide for a billing
  failure for an entire session; every check was red and every green claim was a local run. A reader who
  does not know that reads a red PR as a broken one, and a reader who does know stops reading checks at
  all — both are worse than one sentence saying which it is.
- **Hygiene gates before the PR**: `ops/check-skill-names.sh` when skills/ changed (pre-existing
  flags on main don't block; NEW leaks do), no secrets/IPs/real uuids in skills. And
  `ops/check-skills-installed.py`, which is the one gate THIS loop's own drift trips: the live skill
  suite is a SYMLINK into the canonical checkout's working tree, so whatever branch that checkout is
  parked on is what every session runs. A loop that folds a lesson into a SKILL.md and merges it has
  not delivered it until that checkout carries the merge. Measured once at 89 commits behind main, 22
  of them touching `skills/`, 15 files divergent — every one a folded lesson nothing was applying.
  (It is in `ops/test-all.sh`, which this loop should be running anyway; naming it here because the
  loop that CREATES this drift was the one place that never mentioned it.)
- **Open the PR** with the spec + acceptance in the body and the `Conversation:` line (the
  one-saved-conversation-per-PR convention). For a CODEBOOK (an app's on-chain source), the PR is
  a kilai `pull_request` in the request book; a gh PR over a working-copy mirror is the interim.

## 3 · The gate — a background reviewer that must EARN the merge

Spawn a `reviewer` agent per PR. Its prompt must carry, explicitly:

- **The authorization**: auto-merge on green requires the operator's STANDING, explicit
  authorization — quote it in the prompt ("the repo owner has authorized auto-merge on a GREEN
  review"). No authorization on record → the gate reviews and reports, a human merges.
- **The evidence order: checks a program can fail first, the model's reading last.** A model asked
  whether another model's work is good is two optimists agreeing, so its reading can turn a green
  result NOT-GREEN, but it never makes a red result green. Read the evidence in this order and stop at
  the first red:
    1. the suites (next bullet);
    2. **the diff stays inside the entry's `touches`** (§1): `git diff --name-only
       origin/main...origin/<pr-branch>`. Every path outside the list is a finding, unless the plan
       entry was amended to name it (classified as in the spec-conformance bullet below). A
       one-slice fix that grew into a four-file diff is caught here, before anyone reads it. An
       entry with no `touches` line (a plan written before this rule) skips this step, and the
       verdict says it was skipped; it is never read as "any path is in scope". On a codebook (§6),
       list the paths from the `GitBook.diff` of the PR's base and tip commits instead;
    3. this PR's trajectory: how many times it has already come back (the return cap below);
    4. the adversarial read and spec conformance.
  "No errors were raised" and "the author is confident" are not checks at any step.
- **Run the suites ITSELF** (the exact commands + the EXPECTED counts, so silent test-count drift is
  caught, not just failures). In the gate's worktree that is `ops/test-touched.sh --venvs-from <main
  checkout>` per round and `ops/test-compare.sh --venvs-from <main checkout>` before merge: the base side
  is the cached baseline, never a second hand-run of main.
- **Adversarial review, never a rubber stamp**: verify the PR's claims against the CODE (a doc/skill
  claim gets checked at file:line); security-sensitive paths (keys, auth, chain writes) get extra
  scrutiny; behavior-preservation claims get diff-level verification.
- **Spec conformance**: the PR does what its plan entry says, acceptance criteria met (judged against
  the plan's CURRENT text) — **and classify the plan's own changes by diffing from the commit that
  CREATED the doc to the PR TIP, never to HEAD**. A PR that amends the plan in the same commit that
  implements the amendment satisfies a HEAD-read trivially: the reviewer looks up the entry, finds it,
  and passes for a reason unrelated to what the check asserts. Same shape as a grep that matches a
  definition instead of a call — it fires at the right moment and answers a different question. (The
  pin is the commit that created the DOC, never "the entry's declaring commit" — for a same-PR
  amendment that commit is IN the PR, which re-opens the hole.)

  Two commands, and the first is the one people assume is hard:

      git log --diff-filter=A --follow --format=%h -- docs/<thing>-build-plan.md | tail -1
                                                       # the commit that CREATED the doc
      git diff <that-sha>..origin/<pr-branch> -- docs/<thing>-build-plan.md    # what changed since

  Never `..HEAD` on the right side: run from a checkout parked on main (the reviewer's own
  environment), HEAD EXCLUDES the PR's amendment — the one change this check exists to see. `gh pr
  diff <n> -- docs/…` works too. And an EMPTY creation lookup is itself an answer, never a pass:
  either the plan is NEW in this PR (read the whole doc as the amendment), or the gate is running in
  a kilai worktree with no docs/ git history (fetch the history before judging).

  **THE DECISION RULE, because a diff is a diagnosis and this bullet owes an action.** Most plans are
  amended (observed in the originating estate at review time: 13 of 20, one amended 28 times) — so a
  non-empty diff is the ordinary case and cannot itself be a finding. What matters is WHICH kind:

    · a part ADDED while nothing has landed yet → planning is still happening; §1 invites exactly
      this. Review it as plan review, never as retro-authorization — there is nothing to retro-fit.
    · a declared part whose DESIGN changed → fine, that is §1 working. Review the PR against it.
    · a part ADDED after an earlier part already landed → review it ON ITS MERITS as new work (it
      usually has them — that is not where the risk is), and then **look UPSTREAM**, at the plan:
      does an EARLIER part **that was meant to move a number** — a latency/throughput/cost part — carry
      **no recorded number**?

      **SCOPED TO THE PART, and that scoping is load-bearing.** Only 1 of the originating estate's 20
      plans (at review time) is a performance plan; the other 19 have parts that were never measured
      against anything, so an unscoped "no recorded number" flags every one of them forever and the
      finding is a category error rather than a false positive that decays. The phrasing this replaced
      ("measured flat") was self-scoping — only a measured part can measure flat — and inverting it
      dropped that scoping without putting it back.

      **Asked that way round because it is answerable.** "Measured flat and never reverted" is the state
      that matters and it is written down NOWHERE — §6 tells you to revert such a change, so on its own
      account the artifact should not exist. What §6 requires is that a part whose NUMBER MOVED records
      its delta in the plan entry. So a measured part still in the tree without one is unattributed
      either way, and that is readable from the plan with no privileged knowledge.

      (The delta may also live in the PR body where the work had no plan — §6 allows that — or, on a
      codebook where a landing push needs no PR, in the push's own commit message. So a plan-only
      read can come up empty for a legitimate reason. Check those before calling it a finding.)

      If you find one, that is the finding, and it is about the PLAN rather than this PR — the amendment
      is what keeps an unattributed part alive, and `mnem-performance-loop` §6b's rebuild constraints
      (declared before the first part lands; one revertible unit; attribution owed at the end) are what
      it must satisfy or the earlier part goes.

      When the plan is NOT a measurement chain, the upstream question is the same with a different
      ledger: does an EARLIER, already-landed part still meet its own acceptance criteria, or is the
      amendment papering over one that does not? "No earlier part is owed anything" is a fine answer —
      but it is asked and recorded, which is what keeps a non-perf amendment from authorising itself
      silently.

  **The harm is upstream of the PR this bullet gates**, which is why the finding has to be. An earlier
  draft said NOT-GREEN "if the PR leans on the added entry as its authority to exist" — and the case
  §6b actually describes sails through it: the third part's author writes "the handler resolves
  serially, this parallelizes it, here is the number", leans on nothing, and is honestly GREEN. What the
  amendment retroactively authorised was never the new part's existence; it was the SURVIVAL of the two
  before it. That draft also turned on the PR's PROSE — the same diff passing or failing on how the body
  is worded — which §4b rejects by name: a statement about the work is not the work. This rule rests on
  a repo fact instead: what is in the tree, and whether its number moved.
- **The decision rule**: ALL green → `gh pr merge <n> --squash --delete-branch=false` + confirm
  merged; ANY failure or real finding → do NOT merge, post findings via `gh pr comment`, STOP.
  The reviewer never fixes anything itself — it is the gate, not the author.
- **Return the unit, never the batch.** A NOT-GREEN verdict sends back THIS PR only. Merged PRs and
  other open PRs are not reopened or rewritten because a neighbour failed: their next version would be
  different, not better, and each would need the gate again. The findings comment is a return record
  with five lines, so the author can act on it without asking:

      UNIT      PR #<n> — <plan entry>
      VERDICT   NOT-GREEN
      REASON    <the first red check, by name>
      EVIDENCE  <the failing test, or the out-of-scope path, or file:line>
      SCOPE     fix <these files> only; do not touch other parts

  The SCOPE line keeps a correction from growing: without it, the author opens the file, fixes two
  neighbouring things too, and the re-review faces a diff nobody planned.
- **Three returns, then it goes to the plan.** A PR that comes back NOT-GREEN a third time stops being
  corrected. The fault is in the plan entry that produced it, and the loop cannot see that from inside
  the PR. Stop the loop at that part, and re-plan it with the user (§1). Leave the PR open with its three
  return records as the evidence. (Same idea as §2's routing ladder: a delegated result that comes back
  wrong twice moves up a tier rather than retrying at the same one.)
- Expect the harness to stamp a "merge without review" security warning on the reviewer's merge —
  that is the generic caution; the operator's recorded authorization is what makes it legitimate.
- **The harness may REFUSE to delegate merge authority at all** (observed 2026-07-21, the envelope
  build): the permission classifier can block SPAWNING a reviewer whose prompt carries a merge
  instruction, regardless of the recorded authorization. The working shape: spawn the gate
  REVIEW-ONLY (same suites, same adversarial standard, verdict + findings, `gh pr comment` on
  NOT-GREEN), and the MAIN loop performs `gh pr merge` itself on a GREEN verdict. The gate is the
  review, not the merge act — the discipline is unchanged, only the hand on the button moves. **The
  MAIN loop's merge can be refused too** (observed 2026-08-08, #502: the classifier blocked `gh pr
  merge` both with and without `--admin`). Do not route around it. The shape is then build → gate →
  leave the PR GREEN and say precisely what needs the human; the loop keeps running on everything
  that does not depend on the merge, branching the next PR off the unmerged branch and saying so in
  its body. A blocked merge stops the merge, not the work. A
  green verdict's non-blocking NOTES are cheapest closed immediately: fix, push the delta, and
  resume the SAME reviewer (SendMessage — its context is intact) to verify just the delta instead
  of re-running the whole gate.

## 4 · Sync and continue

- After a merge: `git fetch origin main`, then branch the next PR from `origin/main`.
- **A diverged local main is a trap**: a squash-merge means local-only commits are NOT ancestors of
  the new main. Before any `reset --hard origin/main`, verify the local-only commit's content is
  contained (it is the merge-base of the squashed branch, or diff it) — never discard unverified. If the
  commits are genuinely new (you committed onto a stale local main after the branch merged under you),
  move them to a fresh branch + PR — never push to main.
- **Check the PR isn't already merged before redoing sync/rebase work.** A branch can land (often
  squash-merged, so its content is on main under a NEW commit) while you work. `git diff --stat
  origin/main...<branch>` == empty, or `gh pr view <n> --json state` == MERGED, means there is nothing to
  rebase — stop. (Lived it: spent effort rebasing a PR that had already merged with the fix in it.)
- **Rebase vs merge on a diverged branch — prefer the 3-way merge.** When the branch and main both
  changed the SAME files, a `git merge`/`--squash` of main resolves in ONE pass (auto-merges the
  non-overlapping hunks, conflicts only where they truly overlap). A `git rebase` replays each branch
  commit onto moved main and re-fights every divergence — many fragile conflict rounds. Rebase only when
  the repo demands linear history; otherwise merge. Resolve overlaps by COMBINING both changes, then run
  the tests before landing. (This is the same discipline as a kilai book reconcile — see mnem-kilai
  §"Resolving a conflicted reconcile".)
- **The remote branch tip can move under you** (a concurrent session/CI/rebase). Before pushing a
  rebased/rewritten branch, `git fetch` and push with `--force-with-lease` (fails safe if it moved),
  never a blind `--force`. If the lease fails, re-inspect — don't clobber.
- Chain the next PR immediately — the loop does not wait for the user between PRs. It DOES stop at
  the plan's human/infra gates: deploys, live chain writes, domain purchases, operator seating,
  anything irreversible or outward-facing that the plan marked. Flag precisely what's needed.
- End of each plan PHASE: push/release per the plan (for an app codebook: push the book = the
  release, deploy, SMOKE-CHECK the live endpoint — source-green ≠ installed-green).

## 4b · What the gate is actually for — a statement about the work is not the work

Distilled from #502 and #505, each of which the gate rejected repeatedly and was right every time.

**The thesis, because every item below is one instance of it.** The recurring failure is not wrong
logic — it is an assertion standing in for the thing it asserts, and passing because nobody checks the
gap. Four shapes of the same defect, all observed in one run:

| the statement | the work it stood in for |
|---|---|
| a docstring saying a read is "deliberately unguarded" | nothing stopped the guard being re-added — 910 tests still passed |
| a wrapper printing `fixed` | a `str.replace` whose target did not match, changing nothing |
| a guard *named* for detecting service records | a predicate keyed on a field every device also carries, so it never fired on a real book |
| a caveat noting a claim came from someone else's report, unread | the claim published unchanged anyway |

The last one is the sharpest, because flagging a risk feels like managing it. It is not. A caveat
attached to an unchanged action changes nothing except how it reads.

### The sibling shape: the DOUBLE is simpler than reality, in exactly the dimension that matters

The thesis above is about a claim standing in for work. This is about a **stand-in standing in for a
dependency** — and it is worse, because the test is not merely silent, it is actively green. Four
instances in one run, each found by something other than the suite that was supposed to catch it:

| the double | what it got wrong | what it cost |
|---|---|---|
| `InMemoryObjectStore` | raised `KeyError` for absence; the real GCS client raises `NotFound` | a fallback keyed on absence **could never fire in production** and passed every test |
| `lossy_put` | took `(data)` after `put` grew a keyword-only `shared=` | a `TypeError` on `main`, in a suite nobody had run |
| `FakeChain.update_custodian_metadata` | did not move the commit-thread head; the pallet does | "a revert is itself revertible" shipped as a PASSING test for behaviour that is refused |
| the Cloudflare `_cf` fake | one response shape for both list and create | a real delete-then-create **data-loss guard** read as a bug for days |

The pattern is exact: a double is written to satisfy the code path in front of you, so it is accurate
about everything except the one property the feature under test actually depends on. Absence dialect.
Argument arity. A side effect on shared state. A response shape.

**Working rules.**

- **When a feature keys off a dependency's specific behaviour, pin that behaviour on the double.**
  `test_the_absence_contract_is_what_every_ObjectStoreClient_owes_ContentStore` is a whole test asserting
  the double raises what the interface promises. That is not ceremony; it is the only thing standing
  between the suite and a green run of code that cannot work.
- **Forward, never swallow.** A fake taking `**kw` and dropping it is greener AND more wrong than one
  that takes the old signature and crashes — the crash tells you; the silence does not.
- **A fake that models a state machine must model its side effects.** The revert fake returned the right
  value and skipped the head move, so every test downstream reasoned about a world the chain does not
  have. Ask what the real thing *changes*, not just what it *returns*.
- **When a guard fires in a test, suspect the fixture before the guard.** Three of the four above
  presented as "the code is broken". The guard was right every time. A refusal that protects against data
  loss deserves the benefit of the doubt over a fixture written to make a test pass.
- **"Known pre-existing failures" is where this hides.** Two of these sat on `main` long enough to be
  recited as background weather in every status report. A failure that is named but never diagnosed is
  strictly worse than a new one, because everyone has already agreed not to look at it. Diagnose each
  one ONCE, then either fix it or write down why it stays.

### A DEFAULT that makes "I could not measure" look like "I measured, and it was fine"

The two shapes above — a claim standing in for work, and a double simpler than reality — are both
about a stand-in. This one is about a guard that reaches OUTSIDE its own process for
its input — a browser, a subprocess, a file, an index — and is written so that a missing measurement
scores as a passing one. It is the quietest of the three, because nothing is standing in for anything:
the check is real, the subject is real, and the number it compared was never taken.

Six instances in one file in one week, every one found by a reviewer and none by the suite:

| the default | what it made indistinguishable |
|---|---|
| `Math.max(0, ...[])` | "no elements matched" and "nothing wrapped" |
| `parseFloat(x) \|\| 0` behind an `if` | "the value is a keyword, not a length" and "skip this check" |
| `str.replace(literal, …)` matching nothing | "the markup changed" and "the substitution worked" |
| `next((… for …), "")` | "the rule was deleted" and "the rule has no declarations" |
| a hand-chosen floor (`>= 3`) | "the walk collapsed" and "this page is small" |
| `assert isinstance(x, bool) or x in (0, 1)` | "a boolean" and "an int that happens to be 0/1" |

**The tell is always a fallback on the INPUT side of an assertion.** `or`, `Math.max(0, …)`, a default
argument to `next`, a `.get(k, sensible)`, an `if` guarding the assert instead of an assert guarding the
input. Each is defensive code written to keep a test from *erroring*, and each converts an error — which
is loud, and which you would have investigated — into a pass.

**The fix is the same every time and it is one line: assert the input exists, then assert the property.**
`assert lines, "…"` before dividing by their height. `assert styled.count("<style>") == 2` before
measuring the styled page. `assert found, "…"` before reading `found[-1]`. Where a floor is genuinely a
judgement, DERIVE it from something structural (`len(items) > container.children.length`) or NAME it as
chosen and put the measured curve beside it — a number with no derivation and no data is the same
defect wearing arithmetic.

**And the rule of thumb that catches it before review:** ask of every measurement in a guard — *if this
came back empty, would the test fail, or pass?* If it would pass, it is not a guard yet.

### Verify THE entrypoint the deployment runs, not AN entrypoint

Observed 2026-09-17, OAR #92 — the PR whose stated purpose was to end `registered ≠ reachable`.

`uvicorn oar.asgi:app` served every page. The Dockerfile's `CMD` is `python -m oar.serve`, and under
it `/` answered **500** with `NameError: name '_oops' is not defined` — because
`if __name__ == "__main__": main()` sat ABOVE two function definitions, `main()` blocks inside
`uvicorn.run`, and nothing below it is ever bound. Importing the module (what `asgi:app` does, what
every test did) binds it all; RUNNING it does not. `/healthz` said `ok: true` throughout.

So the rule is narrower than "start the real entrypoint", which I had already written down and had
already satisfied: **start the command the DEPLOYMENT ARTIFACT actually names.** Read it out of the
Dockerfile / service YAML / Procfile and run THAT string. Two entrypoints into one module are two
different programs whenever anything in the module body depends on order — and `# pragma: no cover`
on the `__main__` block means coverage will never tell you which one you tested.

**And the test for it can carry the same defect, one level up.** The first version patched
`uvicorn.run` to record its arguments and return — so the module body carried on past the `__main__`
block and defined everything below it, and the test PASSED against the bug. In the container
`uvicorn.run` NEVER RETURNS, which is the entire mechanism. A stand-in for a blocking call that
returns is the §"DOUBLE is simpler than reality" defect aimed at the exact dimension under test. The
fix: snapshot the module globals AT THE INSTANT the blocking call is entered — `sys._getframe(1)
.f_globals` inside the patch — because what exists then is what the process has for its whole life.

Generalise: when a test fakes a call that never returns, never terminates, or never yields, ask what
the fake's RETURNING lets the code do that reality would not.

So the gate's job is to close the gap between claim and code — which is why it must run the suites
itself, verify at file:line, and diff the FILE rather than the commit message.

- **Pin the fix behaviourally, or it is not fixed.** The worst finding of that PR — a swallowed
  `except` that made a write path retire nothing and report success, so a stale ledger entry won with
  nothing looking wrong — was "fixed" by deleting the clause and writing a docstring saying it was
  deliberately unguarded. **Re-adding the clause still passed all 910 tests.** The two *lesser*
  findings had each got a test; the one that produced a silently wrong ledger got prose. Rank the
  pin by the severity of what it prevents, not by how easy it is to assert.
- **A source-scanning test is the weaker test.** The first attempt at that pin read the function's
  own source for the word `except` — and failed, because the word appears in the docstring explaining
  why there is no `except`. Assert the BEHAVIOUR (the write must raise), not the implementation.
- **The gate finding is often that the CLAIM is wrong, not the logic.** Across that PR: a docstring
  asserting a failure mode that could not occur; a test whose name promised more than its body
  checked; a "fix" for a bug that was not reachable (`description` staleness) which then broke a case
  that was. Verify the claim before fixing the code it describes — twice, the honest outcome was to
  revert a fix and say the bug did not exist.
- **A refusal is only containment if it fires BEFORE the thing it refuses.** Two instances in one
  run, which is why it is here rather than in a commit message. #502 validated placement ids at FILING
  time — which runs after gcloud has already deployed, so a malformed id shipped a live service and
  then filed nothing. #506 refused a publish over a disclaimed host *after* `deploy()`, after the CNAME
  was created, and after the service record was filed — leaving a live CNAME, a service record claiming
  that host, and a mapping saying a third party runs it, with the audit reporting clean.
  In neither was the refusal WRONG; each was correct and useless. (A third candidate — #504's guard,
  which keyed on a field every commissioned device carries and so never fired on a real book — is a
  DIFFERENT defect: an unselective predicate, not a late one. Nothing had already run. It is excluded
  from THIS rule deliberately, though it belongs to the thesis above; two instances of identical shape
  argue a rule better than three with one that does not fit.) **When you add a guard, ask what has
  already run by the time it fires** — if the answer includes anything irreversible, the
  guard does not prevent the bad state, it annotates it. The codebase states the rule in its own
  words at `physical/commission.py` — the risky step runs before the mutation.
- **A no-op that reports success is the same bug as a swallowed exception.** Second worked example,
  from the PR that added this section: a `str.replace` whose target did not match returned the string
  UNCHANGED, and the wrapper printed "fixed" unconditionally — so a correction read as landed for a
  whole review round, and only the gate diffing the FILE (not the commit message) caught it. That is
  structurally identical to the swallowed `except` above: a write path that does nothing and reports
  success. Make edit scripts exit non-zero when their target does not match, and verify a correction
  by reading the artifact, never by trusting the tool that claimed to make it.
- **Write the correction into the artifact.** When a diagnosis turns out wrong, the PR body and the
  test docstring say so explicitly. The next reader inherits the correction instead of re-deriving it;
  a silently-fixed wrong claim just relocates the confusion.

### The apparatus lies too: a mutation run that tested nothing

The gate's whole standard is that a passing test is not evidence — only a test that FAILS on the mutant
it names is. Which makes the mutation run itself load-bearing, and it is measurement apparatus, so it
belongs in this section beside the piped exit code and the wrapper that printed `fixed`.

**`sed`-in-a-loop mutation testing lies three independent ways.** All three survived a single session
(2026-09-15, the chain-double fix), and the one that caught them was a reviewer noticing its OWN run
misbehave — not a reader:

1. **Stale bytecode.** In CPython's DEFAULT (timestamp) invalidation mode, a `.pyc` is keyed on
   `(source mtime, source size)` at **one-second granularity** — verified against the pyc header, and
   size really is part of the key. Two mutants of the SAME LENGTH — two 10-character deletions, say —
   applied and run inside the same second execute the FIRST one's cached bytecode both times. Two
   different files, one answer, and the table looks fine. The tell is two different mutants reporting
   identical output; there is no error. (PEP 552 hash-based pycs are immune, and some build tooling
   emits them — so this is a rule about the default mode, not about every tree.)

   **`PYTHONDONTWRITEBYTECODE=1` DOES NOT PROTECT YOU HERE.** It stops new pycs being WRITTEN; a stale
   one already on disk is still read, measured. The load-bearing line is deleting `__pycache__`, and
   it must run **before every mutant**, not once at the start. A reader who keeps the env var and drops
   the `rm` is fully exposed while believing they are covered — which is this section's own thesis,
   one level down.
2. **The harness dies with the mutant applied.** `set -e` plus a restore on the last line means any
   failure in between leaves the mutant in the working tree — and the next thing you run, including
   the suite you are about to call green, runs against it. A trap MANAGES this risk; **mutating a copy
   in a scratch directory REMOVES it**, because the tree is then structurally untouchable. Prefer the
   second, and keep the trap for the case where you cannot.
3. **The needle never matched.** A `sed` or `str.replace` whose pattern does not match changes nothing,
   the suite passes, and that is reported as *the mutant survived* — a finding, raised against a test
   that was never challenged. Shell escaping around quotes makes this the common case, not the rare one.

Each converts "this test would catch the bug" into a sentence with no backing, and it is WORSE than not
mutation testing at all, because the table gets quoted in the PR body and read as proof.

The harness, and every line of it is load-bearing:

    trap 'mv -f "$f.mutbak" "$f"' EXIT INT TERM       # restore on success, failure AND interrupt
    find . -name __pycache__ -type d -prune -exec rm -rf {} +   # BEFORE EVERY MUTANT — the load-bearing line
    PYTHONDONTWRITEBYTECODE=1 <the test command>      # stops WRITING a pyc; does NOT stop reading a stale one
    md5 -q "$f" | head -c 8                           # print it: two runs must be tellable apart
    # apply from a Python heredoc with an explicit `if needle not in s: sys.exit(1)` — NEVER `sed -i`
    git status --short                                # a clean tree is part of the result

## 5 · Track your experience — the learning discipline

- **Lessons land in SKILL.md, not just memory.** Memory gets the project-state checkpoint; the
  durable, self-propagating home for an operational lesson is the skill that owns the act
  (deploy footguns → mnem-gcp-deploy; fork/push lessons → mnem-kilai; process lessons → THIS file).
  Ship the lesson through this same loop, in the same session it was learned.
- **A lesson about THIS build also goes into the plan.** A SKILL.md lesson makes every later worker
  better at doing a part. A constraint learned from an accepted part also changes how the remaining parts
  are CUT, and the place for that is the plan's `Constraints from accepted work` section (§1), not a
  worker's instructions. A build that fixes failures fast but whose plan never changes is learning in
  the wrong place: any failure that never becomes a constraint will come back.
- **The code is the only authority.** When anyone — the operator, a reviewer, your own doubt —
  challenges a claim, verify at file:line before defending it. Skills and docstrings go stale;
  a stale claim in a skill is a future incident.
- **Fix contradictions the moment they're found.** Worked example (2026-07-20): the operator asked
  "is the fork re-keyed? that caused problems" → code check proved re-key is real
  (`provision_book`), and surfaced THREE stale spots saying otherwise — a kilai gotcha from before
  the fix, a half-wrong persistence claim, and `mint_book_key`'s docstring contradicting its own
  body four lines below. All three fixed in #288, through the gate, same hour.
- **Reviewers verify documentation factually.** A docs/skill PR's gate checks the claims against
  the code (the #287 gate verified `fork_book`'s signature and `new_project`'s existence at
  file:line) — documentation merges on the same evidence standard as code.
- When an agent is interrupted or times out mid-act, never blind-retry: read the actual state
  (working tree, on-chain, PR) and resume from where it truly stopped.

## 6 · The same loop on a CODEBOOK — PR → review → merge over a book

A codebook (an app's on-chain source) has no GitHub, so `gh pr create` is not the move. The loop is the
same shape and the commands are `kilai.py pr …`; the recipe lives in **mnem-kilai** §"REVIEW and MERGE a
pull request", and this section is only what the BUILD LOOP has to do differently.

```
contributor: kilai push  ──lands?──► done
                 │ contended | conflicted
                 └─► FILES pull_request #N   (--pr-book/--pr-channel; closure synced FIRST)
gate:   pr show N (the diff) → pr checkout N --to <wt> → run the suite → pr review N --verdict …
merger: pr merge N   ← ONE anchored flip; human-gated, no decision_policy rule can auto-sign it
```

- **A `push` that lands needs no PR.** The PR lane is for a push that could NOT land — a conflicted
  reconcile or a lost commit-lock. Do not file one to be tidy; a merge is a chain write.
- **Only a push naming a request book files anything.** Without `--pr-book`/`--pr-channel` a failed push
  reports a status and files nothing. It says so; read the stderr rather than assuming a PR exists.
- **EVERY gate needs the book key today** — including a review-only one. The diff is keyless as a
  LIBRARY property (`proposal_diff` walks cleartext structural yObjs), but no command exercises it: `pr
  show` and the toolbox's `vcs_diff` both go through `build_stacks` → `KeyRing.key_for`, which raises for
  an unrecorded book. So do not plan a low-trust review-only reviewer; there is one kind of gate, and it
  holds the key. mnem-kilai carries the full statement and the missing piece (a keyless open path).
- **An approval covers ONE TIP**, so a SLOW GATE IS SAFE. If the contributor pushes mid-review the
  approval goes stale and the merge refuses — the loop's `--force-with-lease`. That is the one wall worth
  restating here, because it changes how the loop may be scheduled.
- **There is no "auto-merge on green" here yet**, and this is the planning constraint. `pull_request` is
  in `NON_DELEGABLE_KINDS`, so no standing `decision_policy` rule can cover a merge; the design's answer
  is a two-key act (a leashed rule AND a verdict pinned to the exact tip) and the second key does not
  exist as a checked record. **Do not plan a codebook phase around unattended merging.**
- **A crashed status advance is recoverable by re-running `pr merge`** — the merge is the chain truth, so
  never hand-edit the record to match it.

Every other wall (whose approval counts, the self-approval refusal, the vessel, report-first conflicts)
lives in **mnem-kilai** and is deliberately NOT repeated here. Two copies of a rule drift, and the copy a
reader trusts is whichever they opened first.

## Boundaries

- Codebook push/fork mechanics — **mnem-kilai** (incl. the fork-a-codebook subskill).
- Deploy mechanics + GCP footguns — **mnem-gcp-deploy**; app scaffolds — **mnem-application-creator**.
- Governance of asks the loop can't perform itself — **mnem-request-loop** (`pull_request`,
  `new_project`, `deploy`).
- The model-routing ladder (which agent tier does what) — the operator's global routing policy.
