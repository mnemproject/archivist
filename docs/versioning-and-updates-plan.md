# Versions and updates: plan (draft)

Status: DRAFT for the operator, 2026-11-30. Nothing built. Part of the 17 December launch (`docs/launch-2026-12-17.md`).

He said (2026-11-30): versions are `X.X.X`. Nothing has a version yet, though the Archivist alone has had over
1000 PRs. Every PR moves the third number, every nightly build moves the second, and the author decides when it
is version 1. Pushing updates matters most, and it has to work the same in VS Code, Cursor, Claude Code, Codex and
the rest. The repos warn that the software is experimental; the data is versioned through yTypes.

---

## 1. Where versions stand today

- No tags and no GitHub releases on the Archivist.
- `pyproject.toml` versions are placeholders: 16 services say `0.0.1`, 4 say `0.1.0`. The Reading Room says
  `0.1.0`.
- mnem-cloud's `ops/tenant-release.json` pins a **set** of commits under a calendar name (`2026.11.16-1`,
  `2026.11.20-1`). That's the only release object that exists, and it's private.
- The Reading Room has a signed update feed (C1, `get.mnem.com`, not live yet) and a release key.

## 2. The scheme

`MAJOR.MINOR.PATCH`, three plain integers (`0.14.3`), so every semver tool sorts them.

| Part | Moves when | Who | Resets |
|---|---|---|---|
| MAJOR | the author says so. `0` until he calls it stable, then `1` | the operator | MINOR and PATCH to 0 |
| MINOR | every **nightly build**, when at least one PR merged since the last one | the nightly job | PATCH to 0 |
| PATCH | every **merged PR** on `main` | derived, no commit needed | — |

Each repo has its own version: Archivist, Reading Room, the console, Metarium and mnempass. A **suite pin**
(`release.json`, the successor of `tenant-release.json`) names the versions that were tested together. It's
written by each nightly.

### How it's computed (no bot commits, one writer)

- **One nightly cuts every release: the codebook nightly** (`ops/codebook-nightly.py`, B4). The codebook is the
  master; GitHub is its mirror. When `main` moved since the last release, the nightly:
  1. takes the next `M.N+1.0` over the highest release in its ledger or on GitHub;
  2. makes an **annotated** tag with the notes and a `breaking:` line, in its cache;
  3. pushes the tag to GitHub;
  4. runs `gh release create --verify-tag`.
  The codebook itself gets no tag (that would be a chain write). Date versions from before this scheme
  (`2026.12.01-1`) are ignored: they sort before `0.1.0`. (Decided 2026-12-01: one nightly; the GitHub Actions
  job this plan first proposed is dropped.)
  With `"cloud_kit": true` it first moves the pin of the console kit the download carries, when mnem-cloud's main has moved
  and the new kit passes (docs/public-snapshot.md, "Which console kit it carries").
- **PATCH is derived**: the number of first-parent commits on `main` since the last release tag.
  `ops/version.py` prints it; builds, the console and `--version` stamp it.
- **MAJOR** is the author's flag, set with `ops/codebook-nightly.py major NAME --yes`. The next nightly cuts
  `M+1.0.0` and clears the flag.
- **Where clones read tags**: a checkout wired to its codebook has GitHub as the `github` remote, and
  `ops/update.py` reads releases from there. Any other clone reads them from `origin`.
- `pyproject.toml` versions stop being hand-edited. The build stamps the derived version.

### Public repos

The fresh-history public repos (launch §2) get one snapshot commit + tag per nightly, published by
`ops/publish-public.sh` after the pre-release scanner passes. Public users see nightly versions (`0.N.0`). The
PATCH builds between nightlies stay in the private development repos until development moves public.

## 3. The warning

At the top of each README, in `AGENTS.md`, and printed by the installer and the updater:

> **Experimental software (version 0.x).** New versions can include breaking changes. We work hard to prevent them,
> but the risk is real and it is yours. Your data's structure is versioned: every record is a yObj of a versioned
> yType, so what an older version wrote stays readable by newer ones.

## 4. Updates, the same in every editor and agent

Updates can't depend on Claude. There's one command and one instruction file, and any tool can use them.

**One command for each install shape.** A person arrives with a **git clone** (the public repos), a
**release install** (a signed release from the code channel under `~/Projects/.releases/<product>/<version>/`,
which `ops/mnem-update.py` already installs, verifying the publisher's signature and the chain's arikuri proof),
or the **downloaded zip**.
`ops/update.py` handles a clone from the release tags, and hands a release install to `ops/mnem-update.py`.

**The third shape: the downloaded zip** (built 2026-12-27, `services/arann/arann/zipinstall.py`). No git and no
GitHub account. The copy says what it is with `RELEASE.json`. `arann upgrade <dep> --check|--plan|--apply|--rollback`
and `ops/update.py` work as in a clone, with these differences:

| | Clone | Downloaded zip |
|---|---|---|
| Finds releases | release tags | the feed, `get.mnem.com/archivist/<line>/latest.json` |
| Trusts | the signed pin, bound to the tag's commit | the signed pin, bound to the zip's `size` and `sha256` (`download`) and to the line (`line`) |
| Sees the releases in between | their tags | the pin's `history`. When it has no row for the version that runs, or an older one, it counts as breaking, whatever its `complete` says |
| Installs | moves the checkout | a new folder beside the old one, set up and started there, then one atomic switch of `.archivist-install/current` |
| Rolls back | moves the checkout back | switches back to the folder that is still there: one step. Asked again, it says there is nothing further to go back to |
| Moves the cloud console | a mnem-cloud checkout | the kit in the release, `services/_cloudkit/`, each file checked against `KIT.json` (a checkout when the release has no kit) |
| A new program in the release (the media server's binary) | downloads it, checks it, swaps it | cannot fetch it. That service stays on the program it runs, the rest is updated, and the plan and the result name it. Only a release whose pin marks the program `required` is refused, before the code moves |
| Cannot do | | move one service alone (`--service`), or file a release into a code book: such an update is refused before the code moves |

A release whose pin has no `download` or no `line` is refused by a downloaded copy: 0.8.0 and earlier are such
releases, and they also ship without the pin's verifier, so the first release that has all this is installed by hand once.

**What is trusted, and what is not.** The signature covers the Archivist's own code (every byte of the zip) and mnem-core
(pinned by its hash inside it). It does NOT cover the third-party Python packages: `ops/setup.sh` installs those from
PyPI, in a downloaded copy as in a clone, so PyPI and pip's own checks are trusted for them. A signature also does not say
that a release is the newest: whoever controls the feed can keep naming an old one. So arann keeps the highest release
that ever verified, never replaces it with an older one, and warns when the feed goes back, or when its newest release
was signed more than 45 days ago. A downloaded copy never goes below the version it runs.

**Whose folder it is.** The updater writes a marker into each folder it makes, and deletes a folder only when that marker
is inside and says the update was not finished, and when every file in it is the release's or its setup's. A folder the
person made, or put a file into, is never deleted, renamed or skipped over silently: the update stops and names it. The
record of versions (`.archivist-install`) is used only when it belongs to
the person, or to the owner of the copy, and nobody else can write to it.

**Changed files.** Each version is compared with the list of files it came with: what arann noted when it unpacked it, or,
in a copy unzipped by hand, `FILES.json` inside the release. When files of the version in use were changed, an update to a
newer one goes ahead by hand (the old folder stays, with the changes), but `--apply` at the same version refuses: it would run
code that is in no release. The services that go to Google Cloud are compared before each deploy, added files included. A
release from before it had the list cannot be compared, and the plan says so; one that came with a list (`files` in
`RELEASE.json`) and has lost it is refused like a changed one. Going back is never refused for this: a rollback, or putting
services back after a failed step, names the files and goes on.

**The console's services on Google Cloud.** The session, the hand and the relay are built from the Archivist's own services
by mnem-cloud's `deploy.py`, so they move when either the console's commit or the Archivist changes; the console and its
sign-in move with the console's commit only. arann runs `deploy.py` once for each part that is behind (`--part`), and each is
recorded as it lands: a run after an interruption moves only what is left, and one with nothing changed deploys nothing.

**A program a release needs.** A commit line `PROGRAM-REQUIRED: mnem-media-server` marks that release's build of it
`required` in the signed pin (`ops/suite-pin.py`). The line starts with the marker and holds the name; an indented example
does not count. Use it only when the release's code cannot run with the older program: a
downloaded copy then refuses the release, and every later one, until it can fetch programs.

**Chain upgrades are reported, never done.** When the release builds its node from another Metarium commit than the
chain's own (`metarium` in the pin), the check and the plan list "chain upgrade available" with both commits. The chain's own
is what its node runs now (`chain/running.json`, then the genesis build in `chain/build.json`, then the deployment's pin); when
running.json cannot be read, nothing is offered. `known_older` is true only when a release before this one, by the signed
history, pinned that commit: after going back to an older Archivist the node may well run the newer one. No
update, automatic or not, in a clone or a downloaded copy, acts on it: `arann upgrade` never swaps the chain's node
(`binary:metarium-node`), even when the release carries a build of it. The chain has its own row and its own yes.

**Follow-up (V3):** `ops/release-code.py` and `ops/mnem-update.py` name versions by date (`2026.11.20-1`, compared
as `(date, n)`). They move to the `M.N.P` of the nightly tag, with every date version sorting before `0.1.0`, so
both shapes report the same number.

**One command:** `ops/update.py` (also `mnem update` once the CLI ships it).
- `--check`: current version, latest version, the notes, and whether anything is breaking. Reads nothing private.
- apply (only on the person's yes):
  1. fetch the tag;
  2. verify the feed signature;
  3. check out;
  4. re-run setup;
  5. run the data migrations named in the notes;
  6. restart local services through arann;
  7. on any failure, roll back to the previous tag.
- Running in the cloud: the same command redeploys with no traffic, checks the new revision, then moves traffic.

**One instruction file:** `AGENTS.md` at each repo root, read by Codex, Cursor, VS Code Copilot and others.
- `CLAUDE.md` points to it; `.cursor/rules` and `.github/copilot-instructions.md` point to it too. There's one
  source.
- What it says: at the start of a session, run `ops/update --check`. If a newer version exists, tell the person
  and quote its notes. Apply only on their yes. Never update in the middle of a chain write.

**One feed:** `get.mnem.com/<product>/latest.json`, signed with the release key the Reading Room already pins:
`{version, commit, published_at, notes, breaking, migrations[], min_data_schema}`. GitHub releases mirror it.

**People who aren't in an editor:**
- The Reading Room shows "update available" (C1).
- The Archivist's chain console shows a banner.
- arann's local supervisor checks daily and notifies.

**On chain:** each release is also pushed to the archive's own code book (the code-distribution path, P1–P5), so
an archive records which version it runs.

## 5. Build list

| PR | What |
|---|---|
| V1 | `ops/version.py` (derive, show, notes, stamp) + the codebook nightly cutting `M.N.0` tags; the Room next |
| V2 | `ops/update` (check / apply / rollback) + `AGENTS.md` and its pointers + the warning in every README |
| V3 | the signed feed per product (extends the Room's C1 feed) + `ops/publish-public.sh` snapshot per nightly |
| V4 | the console banner + arann's daily check |

## 6. Questions

1. **Start where?** `0.1.0` at the first nightly after V1 lands, for every repo (recommended). Or count past PRs
   into PATCH?
2. **Plain integers** (`0.14.3`) or zero-padded (`000.014.003`) as written? Plain is recommended: tools sort it.
3. **Skip a nightly** when nothing merged? (Recommended: yes, so the minor number means "something changed".)
4. **Public cadence:** a snapshot to the public repos every nightly, or only the nightlies he picks?
