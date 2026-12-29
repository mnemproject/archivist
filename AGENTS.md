# AGENTS.md

Instructions for any coding agent working in this repo: Claude Code, Codex, Cursor, VS Code, and others.
`CLAUDE.md`, `.cursor/rules/mnem.mdc` and `.github/copilot-instructions.md` all point here, so this is the one
place to change them.

> **Experimental software (version 0.x).** New versions can include breaking changes. We work hard to prevent them,
> but the risk is real and it is yours. Your data's structure is versioned: every record is a yObj of a versioned
> yType, so what an older version wrote stays readable by newer ones.

## At the start of every session: check for updates

1. Run `python3 ops/update.py` (add `--json` if you want to parse it). It shows the current version, the
   latest release, each release's notes, and whether anything is breaking.
2. If a newer version exists, tell the person. Quote the notes, and say plainly when a release is marked
   breaking. If it lists migrations not yet run here (after a plain `git pull`, say), tell them that too.
3. If this machine runs archives with arann (each folder under `$ARANN_HOME`, default `~/.mnem-archivist`, that
   holds an `arann/arann.yaml`), check each one too:
   `arann/arann upgrade <deployment> --check` (it records the result for the Archivist UI too). Tell the person
   which services would move and from which version to which (the local services, the index on App Engine, the
   media server on Cloud Run, the custodian console). `arann/arann upgrade <deployment> --plan` shows each row
   and the release's flags: verified pin or not, breaking, chain write, migrations.
4. Update **only on their yes**. For a deployment, use `arann/arann upgrade <deployment> --apply --yes`. It moves
   the code, then each service after that service's check, and puts back whatever moved if one fails. To undo it:
   `arann/arann upgrade <deployment> --rollback --yes`. For a checkout with no deployment, use
   `python3 ops/update.py --apply --yes` (undo with `--rollback --yes`). They can also review and apply it in the
   Archivist UI, under **Updates**. Never pass `--allow-unverified`, and never turn on `--auto nightly`, unless they
   say so in those words. These commands are the same in a downloaded copy (the zip: no `.git`, a `RELEASE.json`):
   each version is its own folder beside the last, and after an update use the new folder. There, add the `--to <latest>
   --pin <pin>` that `ops/update.py --json` showed to its `--apply --yes`, so exactly that release is installed; read its
   `warnings` out to the person. If the plan or the result says a service was kept on the program it runs, tell them.
   Deploying to Google Cloud costs money, so name the project when you ask.
5. Never update in the middle of a chain write, an upload or a running migration. Finish or stop it first. A chain
   RUNTIME upgrade is never part of this: it is a sudo act and the person's. When the check says "chain upgrade
   available", tell them both commits and stop there.
6. If the check can't reach the remote, say so and carry on.

## Versions

`MAJOR.MINOR.PATCH`. PATCH moves with every merged PR, MINOR with every nightly build, and MAJOR only when the
author decides. `python3 ops/version.py` prints the version; see `docs/versioning-and-updates-plan.md`.

## Filing an issue

When the person hits a problem with the archivist, or wants a feature, it goes to the PUBLIC repo,
https://github.com/mnemproject/archivist/issues. Never to `mnemproject/mnem-archivist`: that repo is private.

1. Search first: `gh issue list --repo mnemproject/archivist --search "<words>"`. When one matches, add a comment
   to it (on their word) instead of filing a duplicate. One issue per problem.
2. Draft the title and the body WITH the person: what happened, what they expected, the steps, the exact error.
3. Run `python3 ops/report-issue.py --kind bug|feature|question --title "…" --body-file <file>`. It scrubs the
   text and adds diagnostics (the archivist version, OS, Python, the mnem-core pin, arann's services and last
   update check), then prints the full text and a prefilled link. Show the person that full text. The scrub is
   a backstop: still leave out keys, recovery words, grants and private book content.
4. By default THEY submit it: the printed link, or `--open` to open it in their browser.
5. File it yourself with `--submit` only on their explicit word. It uses their own `gh`, signed in, and asks y/N
   after showing the exact text; with no terminal to ask in, it needs `--yes`, which is their word, not yours.
6. A problem that is really the Reading Room's goes to `mnemproject/reading-room`, with `readingroom issue`.

## Working here

- Setup: `ops/setup.sh`. The green gate: `ops/test-all.sh` (exit 0 only when everything passes). It runs the
  suites side by side (`-j N`, default half the cores; `--serial` for one at a time), with pytest-xdist inside
  the suites that declare it.
- main is not always green, so a PR's gate is "no new failures by name". `ops/test-compare.sh` runs the gate here
  and diffs it against the cached failures of `git merge-base HEAD origin/main` (`ops/test-baseline.sh`
  computes those once per commit, in a temp worktree, into `~/.cache/mnem-test-baseline/`). During review rounds,
  run `ops/test-touched.sh`: only the suites that cover what changed, against that cached baseline. Before
  merge, run the full gate once: `ops/test-compare.sh`. Exit 0 is a pass, 1 new failures, 2 it could not run
  (for venvs that do not match the pins, run `ops/setup.sh --deps`), and 3 FLAKY: a new failure that passed
  when its file re-ran alone. FLAKY is not a pass: look at each one. `--allow-flaky` is for a local look only;
  a reviewer or a merge gate never passes it.
- One heavy suite at a time per machine: every full or touched run (test-all, test-compare, test-baseline when it
  computes, test-touched) first takes the machine's suite slot (`ops/suite-lock.py`) and waits for it. Running
  pytest directly on a whole suite? Wrap it: `ops/suite-lock.py -- .venv/bin/python -m pytest -q`. Knobs:
  `MNEM_SUITE_SLOTS` (default 1), `MNEM_SUITE_LOCK_DIR`, `MNEM_SUITE_LOCK=0` to bypass.
- A worktree with no venvs (a review gate's) borrows a checkout's: `ops/test-touched.sh --venvs-from <main
  checkout>` / `ops/test-compare.sh --venvs-from …` (or `MNEM_VENVS_FROM`). Its own copy of each service package
  that venv imports goes first on PYTHONPATH; a suite that would still import the other tree's is refused (exit
  2), as is one whose package this change deleted. The baseline comes from the shared cache. It also exits 2
  whenever those venvs lag this checkout's pins: then `ops/setup.sh --deps` there, or make a clean venv source
  with `git clone --shared <repo> <dir> && ops/setup.sh --uv --root <dir>` and pass that dir.
- Keys: never read, print or copy key material (vaults, keyrings, mnemonics, seeds).
- Chain writes are signed by the person's keys. Show exactly what will be signed, and act only on their word.
- Sudo is the person's own key, kept in their own custody (a Ledger device is recommended). Never hold it in a
  service, a file or an environment variable, and never sign a sudo call without their explicit yes.
  ONE EXCEPTION (the owner's decision, 27 December 2026): a NEW cloud archive made with one key
  (`arann chain init --one-key`, `authority: single` in its records) has its custodian as sudo, like a hosted
  tenant. That key is held in the person's own Secret Manager as a mounted file, for the custodian toolbox alone,
  and only once an encrypted backup is recorded. The recovery words themselves never go up, a local archive is
  never made this way, and an existing one is never changed to it.
- When something waits for the person in their custodian console (a request to approve, somebody joining, a deployment), open
  it in the app's browser panel at that very page, bring the panel to the front, and say in one line what they are deciding.
  The console's address is on the Archivist's page (`Open custodian console`). Where there is no browser panel, give the
  link. Opening it is all you do: never choose Approve or Decline, in the page or through its
  API, never type a password or a code, never read out what a
  sign-in page shows. If it asks them to sign in, say so and wait.
- Asked "what can I do?", read `services/physical/physical/console/scenarios.json`, offer the ideas that fit the archive's
  state, and say plainly which are not built (`state` is `idea`).
- Skills for operating an archive are in `skills/`; `README.md` maps the repo.

## Publishing

- `SHIP.json` classes every tracked file: `ship` goes in the public snapshot, `dev` (tests, CI, internal plans) stays here, `private` (names a real tenant, organisation or person) is never published.
- Run `ops/ship.py check` before a PR that adds files. The scan is self-contained: built-in checks find emails, home paths, cloud ids and private IPs by shape, and `ops/ship-corpus.txt` holds generic risk phrases. Use placeholders (`you@example.org`, `<project-id>`, `gs://<bucket>`, `10.0.0.x`, `/Users/you`), and never add an email, name, id or secret to the corpus (a test refuses it).
- `$MNEM_SHIP_DENY_FILE` (the owner's list of literal private names) is OPTIONAL for a plain `check`, but `--release` REFUSES without it (any release machine needs the file; the release checklist's `src.scan` runs `check --release`). `ops/ship.py candidates` lists tokens that look like private identifiers (no values) for review.
- The public snapshot is licensed PolyForm Noncommercial 1.0.0; this private tree keeps its own `LICENSE` and README `## Licence` section. They are joined by `public_variants` / `public_sections` in `SHIP.json` (sources in `packaging/public/`): edit the public text there, never the private `LICENSE`, and `check`/`export` use the public text. `vendor/mnem-media-server/` is under the same public grant (its `Cargo.toml` and README section are variants too); only `third_party/**` keeps its own licences. See `docs/public-snapshot.md`.
- A new `ship` file must also be added to `SHIP.lock` (`ops/ship.py lock`, then review the diff): broad rules class it `ship` without asking, and `check` fails on `NEW SHIP FILE` until it is locked. `check` and `export` read one commit's blobs, so commit before you check.
- BEFORE AN ARCHIVIST PR MERGES: `ops/ship.py check --release` must pass on the MERGED tree (with the owner's deny-word file, `$MNEM_SHIP_DENY_FILE`), not only on the branch. A new `ship` file needs a `SHIP.lock` entry, and a shipped test that imports a held-back test module is itself class `dev`. The release nightly refuses a commit that fails it.
- A new file must be classed: add a rule to `SHIP.json` (first match wins), or `check` fails on it.
