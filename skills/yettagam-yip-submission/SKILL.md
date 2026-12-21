---
name: yettagam-yip-submission
expose: operator
description: Submit (propose) a YIP — the contributor side of graduating a private yType into the open yettagam.net schema. Use when deciding whether a type should be published at all, generalizing it for reuse, opening the proposal PR, and WAITING for it to be processed (a 15-minute watch on the PR and the live manifest, answering review, then re-mirroring into mnem-archivist once it is live). The author never merges on the strength of their own review and never deploys from this skill; editors (YIP-0039 §2) number, review, merge, and deploy (see yettagam-yip-governance for that side, and yettagam-software-design to design the type).
---

# Submitting a YIP

A YIP (Yettagam Improvement Proposal) is how a type **graduates from private org IP
into the open, shared schema**. This skill is the *submitter's* side: decide whether
to publish, generalize the type, author + validate the files, open the PR — then
**wait for it to be processed** without touching the merge. Editors (accounts with write access, YIP-0039 §2)
number it, move its status, merge, and deploy; an approver (an editor who is not an author) reviews it. The
author watches, answers review, and finishes the consumer side once it is live. (When you are also an
editor, hand off to [yettagam-yip-governance](../yettagam-yip-governance/SKILL.md)
for the merge/deploy steps.)

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous, or
when the user asks what's happening; mark the active phase with `▶`. The full lifecycle is shown; the
boxed region is THIS skill's (contributor) side.

```
┌────────────────────────────────────────────────────────┐
│ ┌──────────────────┐   keep private (a legitimate,     │
│ │ 1 · Publish at   │──────────▶ expected exit — done)  │
│ │     all? (gate)  │                                   │
│ └────────┬─────────┘                                   │
│          ▼                                             │
│ ┌──────────────────┐    ┌──────────────────────────┐   │
│ │ 2 · Generalize   │───▶│ 3 · Author + validate    │   │
│ │  strip app-      │    │  design skill + the      │   │
│ │  specifics       │    │  governance runbook      │   │
│ └──────────────────┘    └────────────┬─────────────┘   │
│                                      ▼                 │
│                         ┌──────────────────────────┐   │
│                         │ 4 · Open PR (Draft)      │   │
│                         └────────────┬─────────────┘   │
│                                      ▼                 │
│                         ┌──────────────────────────┐   │
│                         │ 5 · Wait: watch every    │   │
│                         │  15 min, answer review;  │   │
│                         │  live → re-mirror        │   │
│                         └──────────────────────────┘   │
└──────────────────────────────────────┬─────────────────┘
                         editors' side ▼  (YIP-0039 §2)
   number → Review → Last Call → approve → Final → merge → deploy   (yettagam-yip-governance — editor)
   design the type itself → yettagam-software-design
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example, mid-submission:

```
Submit YIP "recipe-card"                                  [3/5]
  ✅ 1  publication gate — general enough + willing (Apache-2.0)
  ✅ 2  generalized — app-specifics stripped, new fields optional
  ▶️ 3  author + validate — meta-schema, demo yObj, back-compat…
  ⬜ 4  yip-XXXX.md (Draft) + yips/index.json entry
  ⬜ 5  open PR against main
  ⬜ 6  wait — 15-min watch until merged + live (or closed); then re-mirror
```

## First gate: should this be submitted at all?

This is the part that isn't mechanical. Submitting is **a deliberate, voluntary act
of publication** — and on merge it is effectively irreversible.

- A type you keep inside your app is **private intellectual property, owned by your
  org, all rights reserved by default.** It carries no obligation to be shared.
- **On merge, the type is published under [Apache-2.0](https://github.com/MetariumProject/yettagam-net-website/blob/main/LICENSE)**
  and anyone may implement it. There is no automatic graduation and no un-publishing —
  a Final YIP is immutable.
- So ask, before proposing: *Is this type general enough that other yettagam
  applications would reuse it? Are we willing to give it away under Apache-2.0?* If
  it encodes a competitive advantage or is hopelessly app-specific, keep it private —
  that is a legitimate, expected outcome, not a failure.

The yettagam **principle** and the **published** schema are open; the private types
and yObj libraries each org builds stay their own. The YIP is that boundary.

## Second gate: generalize before you propose

A type proven in one app usually carries assumptions that don't belong in a global
type. Strip them out so the type is reusable — the editors and approver will expect this, and
the YIP must state what was generalized out. Patterns from YIP-0001:

- a site-specific ladder (`sensitivity_ceiling`, an S0–S5 scale) → a generic optional
  field (`classification_ceiling`) each site fills with its own scheme;
- a country-specific id (`uen`, Singapore) → a generic `registry_id` +
  `registry_scheme` (`SG-UEN`, `US-EIN`, `GB-CRN`);
- a hard-coded `enum` of your app's values → an `x:enum` UI hint (not enforced), so
  other sites' values stay valid.

Keep new fields **optional**, prefer `x:enum` over enforced `enum`, and make labels/
descriptions app-neutral.

## Author + validate (then it's submittable)

Design the type with [yettagam-software-design](../yettagam-software-design/SKILL.md)
(inheritance, schema shape, logical-only yObjs). Author the files and validate exactly
as [yettagam-yip-governance](../yettagam-yip-governance/SKILL.md) specifies — same file
layout, same meta-schema-1.0.1 validation, same versioning contract (new type → `1.0.0`;
widening an existing type → minor bump, optional fields only). Don't re-derive those
mechanics; reuse that runbook. A proposal is submittable only once:

- every `.ytype` validates against meta-schema 1.0.1 and is a runnable JSON Schema;
- each concrete type has a demo yObj that validates;
- for a widening change, an old yObj without the new field still validates;
- `yips/yip-XXXX.md` (copy `yips/yip-template.md`) and a `yips/index.json` entry exist,
  status **Draft**.

## Open the PR

You are the author. Open a **draft** PR against `main` in
`MetariumProject/yettagam-net-website` (find the local checkout as in
[yettagam-yip-governance](../yettagam-yip-governance/SKILL.md), `$YETTAGAM_REPO`); leave
the number as `XXXX` — an editor assigns it at Review (YIP-0039 §4). Include
`yips/yip-XXXX/examples/validate.py` pinned per YIP-0039 §8 (every file it reads pinned by
SHA-256, any other YIP's example files it reuses included; only the packages in
`scripts/requirements.txt`, adding one there if it needs another), and run
`scripts/check-yips.py` before you push.

```bash
cd "$YETTAGAM_REPO"
git checkout -b add-type/<name>          # or schema/<slug>
git add ytypes/ yips/
git commit -m "feat(schema): propose YIP-XXXX <title>"
git push -u origin add-type/<name>
gh pr create --draft --base main --title "YIP-XXXX: <title>" --body "<see PR body below>"
```

**PR body must include** (the approver and editors review against these):

- **Motivation** — the problem; which app proved the type and what made it general.
- **Specification** — each type's name/label/kind/parent; new or changed fields with
  types and required-ness; **what was generalized out**.
- **Version impact** — new type (`1.0.0`) / widening (minor bump) / breaking (new
  major); the resulting `ytypes/index.json` `version`.
- **Backward compatibility** — confirm widening-only within the major, or explain the
  break + migration. An accepted YIP must not invalidate a yObj valid under a prior
  same-major version.
- **Files** and **Validation** — the files touched, and that all validate.

Status stays Draft; an editor moves it Review → Last Call (at least 7 days, 14 for a
Meta YIP or a major bump) → Final, merges, and deploys. An author **never merges their
own YIP on the strength of their own review** (YIP-0039 §6): it merges with an approving
review from an approver (an editor who is not an author), or, if no approver is available,
after a further 7-day wait announced when Last Call opens, with no objection. So an author
who is also an editor may merge under that second route. For the editor side, see `yettagam-yip-governance`. Opening the PR pushes to the schema repository, so do it on
the person's word.

## Wait for it to be processed

A YIP is not done when the PR opens. It is done when the schema it proposes is **live**
and its consumers use it. So after opening, watch it. Don't merge it from this skill (an
author who is also an editor merges only under YIP-0039 §6, through yettagam-yip-governance),
and don't make the person remember it.

**Watch every 15 minutes, in the background.** Check two signals: the PR's state and the
live manifest's `version` (the one the YIP sets in `ytypes/index.json`). Run it as ONE
background command that **exits whenever there is something to act on**, so the session is
woken once per event; after acting, start the watch again.

```bash
# <N> = the PR number, <V> = the manifest version this YIP sets (e.g. 6.6.0)
N=<N>; V=<V>; R=MetariumProject/yettagam-net-website
start=$(date +%s); fails=0; merged_at=""; last=""
told="${TMPDIR:-/tmp}/yip-$N-not-live-told"   # the "not live after a day" report is made once, across restarts
while true; do
  # reviews counted too: the schema repo has no branch protection, so reviewDecision stays empty and an
  # Approve / Request changes / inline-only review shows up only in `reviews`
  st=$(gh pr view $N --repo $R --json state,reviewDecision,comments,reviews \
        -q '.state+" review="+(.reviewDecision//"none")+" comments="+(.comments|length|tostring)+" reviews="+(.reviews|length|tostring)' 2>/dev/null)
  live=$(curl -s --max-time 20 https://yettagam.net/ytypes/index.json \
        | python3 -c "import sys,json;print(json.load(sys.stdin)['version'])" 2>/dev/null)
  echo "$(date -u +%FT%TZ) pr=${st:-?} live=${live:-?}"
  if [ -z "$st" ]; then fails=$((fails+1)); [ $fails -ge 5 ] && { echo "RESULT: cannot read the PR (gh failing for an hour)"; break; }
  else fails=0; fi
  case "$st" in CLOSED*) echo "RESULT: closed without merge"; break;; esac
  case "$st" in MERGED*)
    # live at or PAST <V>: a later YIP may have deployed together with this one
    if [ -n "$live" ] && [ "$(printf '%s\n%s\n' "$V" "$live" | sort -V | head -1)" = "$V" ]; then
      echo "RESULT: merged and live ($live)"; break; fi
    [ -z "$merged_at" ] && merged_at=$(date +%s)
    [ ! -e "$told" ] && [ $(( $(date +%s) - merged_at )) -ge 86400 ] && { touch "$told"; echo "RESULT: merged but not live after a day"; break; } ;;
  esac
  # a new review decision or a new comment wakes the session (the first pass only records the baseline)
  case "$st" in OPEN*) [ -n "$last" ] && [ "$st" != "$last" ] && { echo "RESULT: review activity — $st"; break; }
                       last="$st";; esac
  [ $(( $(date +%s) - start )) -ge 1209600 ] && { echo "RESULT: no decision in 14 days — ask the person"; break; }
  sleep 900
done
```

Meanwhile, keep working on other tasks. The watch is a background process, never a
foreground sleep, and never a reason to stop. Every `RESULT:` line is a stop: act on it
(table below), then restart the watch unless the YIP is done or closed.

**What each outcome means:**

| `RESULT:` | what to do |
|---|---|
| `review activity` (a new comment, `CHANGES_REQUESTED`, `APPROVED`) | Read it. Answer on the PR; revise on the SAME branch if asked (re-run the builder and `validate.py`, push, say what changed). Restart the watch. |
| — (seen while acting) a number assigned (`XXXX` → `00NN`) | An editor assigned the number at Review (YIP-0039 §4) and renamed the files. Don't fight the rename, and pull it before any further push. |
| `merged but not live after a day` | The merge happened but the deploy hasn't. Tell the person once, then restart the watch. |
| `merged and live` | **Processed.** Do the consumer side below. If live is past `<V>`, re-mirror the live version. |
| `closed without merge` | Report the editors' reason (Rejected) or the withdrawal. The type stays private, which is a legitimate outcome. |
| `cannot read the PR` | `gh` is failing (auth, network). Tell the person; don't restart until it works. |
| `no decision in 14 days` | If Last Call is open, its end date (plus any stated 7-day wait) is the earliest merge: keep watching. If it was never opened, ask the person whether to nudge an editor or stop watching. |

**Consumer side, once live:**
1. Re-mirror into mnem-archivist on its own branch: `YETTAGAM_CHECKOUT=<a checkout at the
   merged main> ops/mirror-schema.py`, then `ops/mirror-schema.py --check` and the schema
   tests (`yettagam-yip-governance`, "mnem-archivist consumes the schema too"). Widening
   is re-mirror only.
2. Unblock what waited on it. A PR or skill that writes the new fields says "waits on
   YIP …". Point it at the merged version, and say in that PR that the gate now accepts
   the fields.
3. Record the outcome in the person's memory (YIP number, version, date live), so the
   next session doesn't re-check it.

**If the session ends before the watch does,** the next session restarts the watch from
the PR number. The PR and the live manifest are the state; nothing local has to survive.

## Checklist (submitter)

1. Deliberate publication — general enough to share, and willing to give it away Apache-2.0? (Else keep it private.)
2. Generalized out every app-specific assumption; fields optional; `x:enum` not `enum`?
3. Designed + authored per the design and governance skills; files validate; demo + backward-compat proven?
4. `yip-XXXX.md` (Draft) + `yips/index.json` entry added; number left as `XXXX`?
5. PR opened against `main` with motivation / spec / version impact / compatibility / files / validation?
6. Left the number, merge + deploy to the editors (no merge on your own review), and started the 15-minute watch (PR state + live manifest)?
7. Once live: re-mirrored into mnem-archivist, unblocked the waiting work, recorded the outcome?
