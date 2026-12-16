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

**Two install shapes, one command.** A person arrives either with a **git clone** (the public repos) or with a
**release install** (a signed release from the code channel under `~/Projects/.releases/<product>/<version>/`,
which `ops/mnem-update.py` already installs, verifying the publisher's signature and the chain's arikuri proof).
`ops/update.py` handles a clone from the release tags, and hands a release install to `ops/mnem-update.py`.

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
