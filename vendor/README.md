# vendor/ — bundled dependent code (copy-and-fork)

Net-new dependent code is **bundled here as source snapshots** so a recipient can stand up an archive
from this one repo, offline, without chasing other repos. This is the "copy it over and use it" surface.

| vendored | canonical repo (where dev happens) | snapshot at |
|---|---|---|
| `mnem-media-server/` | https://github.com/mnemproject/mnem-media-server.git | see `mnem-media-server/.snapshot` |

**The chain is NOT vendored here** — you can't carry the multi-GB upstream Metarium SDK. A new chain is
*fork-from-upstream + bundled deltas* instead: `metarium-chain-deployment/assets/` ships the validator-set
pallet + node/build/recovery scripts, and the metarium pallet rides along with the upstream fork.

## Rules

- **A snapshot is not a checkout.** Don't develop here. Develop on the canonical repo; the snapshot is a
  read-only point-in-time copy that ships with a mnem-archivist release.
- **Build in the deployment's own workspace (operator prime directive 6).** To stand up a deployment, copy
  the snapshot into that deployment's own workspace and `cargo build` there; a local `git init` to track
  your build changes is fine. It stays on the machines that operate that deployment: the snapshot is
  private code under the repository `LICENSE` (clauses 1–4), so it is never pushed to a fork or any other
  remote, and never passed to anyone else. Never build/deploy out of a repo that already runs live
  infrastructure.
- **Refreshing.** Maintainers re-sync a snapshot once per release with `vendor/refresh.sh`
  (`vendor/refresh.sh [path-to-local-clone]`; with no arg it shallow-clones the canonical repo). It records
  the source commit in `<pkg>/.snapshot`.
