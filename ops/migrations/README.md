# ops/migrations

Data migrations that ship with a release. `ops/update.py --apply` runs them; nothing else does.

- One folder per release: `v<MAJOR>.<MINOR>.0/`. Each executable file in it is one step, run in name order
  (`01-…`, `02-…`), from the repo root, after `ops/setup.sh` when dependencies changed.
- A step runs when this clone's version reaches its release, however the clone got there (`--apply` or a
  plain `git pull`). Each finished step is recorded in `.mnem-update/migrations.json` **in that clone**.
- **Every step must be safe to run more than once.** A fresh clone, another worktree, or a `git clean -fdx`
  has no record and runs each step again against the same data. Check the data's own version (its yType
  `$version`) and do nothing when it is already migrated.
- A step that fails rolls the code back. Steps that already finished stay recorded and are not undone.
