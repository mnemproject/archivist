# Chain recovery & local bootstrap

The chain is designed to be **fully reconstructable from two durable, public-ish
sources** — no privileged backup of node disks is required:

1. **GitHub → genesis.** `genesis/chainspec-raw.json` (which embeds the genesis
   runtime wasm) is the canonical block 0. Committed and version-controlled here.
2. **Block history → replayable dump.** `ops/backup-blocks.sh` periodically
   `export-blocks` on an archive node and uploads the dump to
   `gs://<your-artifacts-bucket>/blocks/latest.bin`. A block explorer indexing the
   chain is the human-facing view of that same history and a secondary source.

Genesis (GitHub) + history (block dump / explorer) → the entire chain, via
`import-blocks`.

**Ranged history (default since chain tapping, T4).** `backup-blocks.sh` now appends finalized RANGES
instead of re-exporting everything: `blocks/ranges/<from>-<to>.{bin,sha256,json}`, create-only, the
`.json` last as the commit. Replay them all in order with
`ops/recover-chain.sh --repo … --ranges gs://<your-artifacts-bucket>/blocks/ranges/ --base ./chain-data`
(or `--ranges <tap disk>/chain/blocks/` from an offline disk). The script refuses a gap, a range from
another genesis, or a range that does not match its sha256. `FULL=1 backup-blocks.sh` still writes the
single `blocks/latest.bin` dump.

**A host data book (chain sleep mode, mnem-archivist `docs/chain-sleep-mode.md`).** Set `HOST_BOOK_PUSH`
on the node's cron to a command (`ops/chain-book.py push-ranges --deployment … --identity … --book <data
book> --channel <n>`); after each range's `.json` is uploaded, it runs with the range's directory appended.
Best-effort: a failed push is reported and caught up later from the bucket (`push-ranges gs://…/blocks/ranges/`);
it is cut off after `HOST_BOOK_PUSH_TIMEOUT` seconds (default 3600) so a hung push never holds the backup lock.
A push holds each range in memory 2–3× (read + sealed copy): fine for the first, whole-history range on a VM
with 2 GB or more. The host data book's channel must not be `Minimal` (its leaves would not be attested;
`push-ranges` refuses). The CODE book may be `Minimal` (root + commit only): `push-spec` proceeds and notes
that the spec leaf is not individually attested.
The node-side install the hook needs is `assets/install-host-pusher.sh` (next section); until a node has
it, leave `HOST_BOOK_PUSH` unset and run `push-ranges gs://…/blocks/ranges/` from the operator's machine.
The book keeps ranges flat at `chain/blocks/` (as a tap disk does) and the raw spec in the code book at
`chain/chainspec-raw.json`. Wake from the books alone with `chain-book.py pull-spec --to spec.json` +
`pull-ranges --to ranges/`, then `recover-chain.sh --spec spec.json --ranges ranges/` (no `--repo` needed).

## Node-side host pusher (`assets/install-host-pusher.sh`)

Makes `HOST_BOOK_PUSH=/opt/mnem-host-push/host-push` work on an archive node. Run it **from the operator's machine**,
inside an archivist checkout; it is a dry run unless given `--apply`:

```bash
skills/metarium-chain-deployment/assets/install-host-pusher.sh \
    --project <tenant project> --zone <zone> --vm <archive node> --commit <archivist commit> \
    --secret node-host-key --deployment <host deployment> --seat-address <node seat ss58> \
    --book <host data book uuid> --channel <its channel>            # add --apply; then, 1 h later, --grant
```

- **What goes to the node.** A `git archive` of that ONE commit, cut down to the import closure of
  `ops/chain-book.py` and the vault materialiser (`assets/host-pusher-closure.py`: module- and
  function-level imports, scripts loaded by file name, the content package's bundled ytypes). A module
  missing from the tree, or a third-party import with no pinned requirement in the walker's table,
  refuses before anything is copied. On the node (over IAP, as root, by the commit's own
  `assets/host-pusher-node-install.sh`): `/opt/mnem-host-push/archivist/<commit>` + a venv with only the
  closure's requirements (`requirements.txt`, the resolved set in `FROZEN.txt`), the wrapper
  `/opt/mnem-host-push/host-push`, its non-secret `/opt/mnem-host-push/host-push.conf`, and
  `/opt/mnem-host-push/backup-blocks.sh` for root's cron. An install is never overwritten: the same commit
  again keeps it, a different manifest at that path refuses.
- **Root-owned, and checked.** Root runs the cron, `backup-blocks.sh` and the wrapper, so all of it lives
  in `/opt/mnem-host-push`, `root:root`, directories 0755 and files 0644/0755, and NOT in `/opt/mnem`:
  node.sh makes `/opt/mnem` `mnem:mnem` for the node's binary and chainspec, so the chain-node user could
  swap anything root ran from there. The node side refuses, before writing anything and again after, unless
  every directory from `/` down to `/opt/mnem-host-push` and every entry in it is owned by root and not
  writable by group or other, and `runuser -u mnem -- test -w` fails on each (catches ACLs); it never
  installs over a tree another user can write (inspect and remove that tree by hand). The wrapper repeats
  the check at every run, on itself, its config and the whole archivist tree (venv included), before it
  fetches the secret. Root's `backup-blocks.sh` still runs the node binary, but as `sudo -u mnem`.
- **The node user is kept off the metadata server.** The VM's service account can read the seat's secret,
  and any process that reaches `169.254.169.254` gets that account's token. The node side installs
  `/opt/mnem-host-push/metadata-guard` and the enabled unit `mnem-metadata-guard.service`: an OUTPUT rule
  matched on the socket owner that resets uid `mnem`'s TCP to `169.254.169.254` and `fd20:ce::254`, except
  port 53 (the same address is the VM's DNS resolver), with iptables/ip6tables, else nftables (table
  `inet mnem_guard`). When the VM has a global or ULA IPv6 address, the IPv6 rule is required, not best-effort.
  - **No boot race.** The unit has `DefaultDependencies=no` and runs `Before=network-pre.target cron.service
    atd.service mnem-node.service`; it is `RequiredBy=mnem-node.service`, and node.sh writes
    `Requires=`/`After=mnem-metadata-guard.service` into the node's unit when the guard exists, so the node
    does not start without it. `mnem` is added to `/etc/cron.deny` and `/etc/at.deny` (and taken off any
    allow list); the install refuses while `mnem` has a crontab.
  - **Proved, not assumed.** The install, and then `host-push` at every run before it fetches the secret,
    request the token as `mnem` with `runuser -u mnem -- env -i PATH=/usr/bin:/bin curl -q --noproxy '*'
    …` (`-q` first: no `~/.curlrc`). Only curl exit 7 (connection refused, the guard's reset) counts as proof,
    and only while root's identical request succeeds; any other result (an answer, a proxy or DNS error, a
    timeout) refuses. The probes go to the address, the name, and `http://[fd20:ce::254]` when the VM has IPv6.
  - **Grant an hour later.** A token `mnem` took before the guard stays valid for up to an hour. The guard
    records when it was first proved (`/opt/mnem-host-push/guard-installed-at`), and `--grant` refuses until
    1 h 5 min after that: run `--apply`, then `--grant` an hour later. Before it grants, `--grant` has the
    node re-prove the guard now (`sudo /opt/mnem-host-push/host-push --prove-guard` over IAP), and refuses
    while the service account has a user-managed key (`gcloud iam service-accounts keys list --managed-by=user`)
    or holds `roles/editor`, `roles/owner`, `roles/iam.serviceAccountKeyAdmin` or
    `roles/iam.serviceAccountTokenCreator` on itself or on the project: any of those mints its credentials
    without the metadata server. All read-only; it prints each remedy (or: give the VM a dedicated account).
  - **Port 53.** The guard leaves TCP/53 open for DNS, so the proof also requires root's
    `curl http://169.254.169.254:53/computeMetadata/v1/instance/service-accounts/default/token` to FAIL.
  - **Firewall loaders.** The unit runs `After=netfilter-persistent.service ufw.service firewalld.service`, so a
    ruleset restored or flushed at boot cannot wipe the rule after it is in.
  - **What remains:** every OTHER uid on the VM can still reach the metadata server, so the archive node must
    run no other workloads, and no login users who are not trusted with the seat.
- **node.sh writes nothing as root through a link the node user could plant.** It downloads into a root
  `mktemp` file and `install`s it `mnem:mnem` with its mode (`chown -h`, and the node key's `chmod` runs as
  `mnem`), and it runs the node binary only as `mnem`.
- **The range root reads is root's alone.** `backup-blocks.sh` works in a fresh `mktemp -d` dir (root's,
  0711) instead of fixed names in `/tmp`: the node user exports into its own `export/` subdir, and root
  copies that export, read AS the node user, into a root-owned 0600 file, then hashes, uploads and hands
  only that copy to the hook (through a pipe, so the node user's `cat` never holds root's file). `host-push` refuses a range dir that is not root's all the way up or that
  holds anything but regular root-owned files. `chain-book.py push-ranges` opens each source file once,
  with `O_NOFOLLOW` (a symlink is refused), hashes the bytes it read and stages those same bytes, and an
  error prints hex digests only, never file contents. The SA token goes to curl on stdin, never in argv.
  The backup log is root's, 0600 (`umask 077` in the cron line; the installer creates it so).
- **The secret** is a `mnem-node-seat/1` bundle: the seat's join keys, relay token, endpoints and the
  data book's key only. Make it from the operator's vault, piped straight in, never to a file:
  `ops/node-seat-bundle.py --deployment <host> --identity <seat> --book <data book> | gcloud secrets
  versions add node-host-key --project <tenant project> --data-file=-`. A bare mnemonic is refused.
- **Each run of `/opt/mnem-host-push/host-push <range dir>`** takes the VM service account's token from the
  metadata server (as `backup-blocks.sh` does for GCS), reads the secret over the Secret Manager REST
  API (token on curl's stdin, response piped into the materialiser), builds a throwaway vault in a 0700
  dir under `/dev/shm` (config `TMP_ROOT`), runs `chain-book.py push-ranges` in a clean environment
  with its worktree inside that dir, and removes the dir on every exit: success, failure, refusal,
  TERM from `backup-blocks.sh`'s `timeout`. A run killed outright leaves its dir; the next run removes
  it. The materialiser refuses a secret for another seat or deployment, a mnemonic that does not derive
  to the seat, a missing book key, or a payload whose CRC32C does not match.
- **IAM: one secret, granted on the secret.** The pusher reads exactly ONE secret: the `--secret` it was
  installed with (`node-host-key` by convention) in `--secret-project` (default `--project`). The VM's
  service account gets `roles/secretmanager.secretAccessor` on that secret only:
  `gcloud secrets add-iam-policy-binding node-host-key --project <tenant project>
  --member=serviceAccount:<VM service account> --role=roles/secretmanager.secretAccessor` (printed; run only
  with `--grant`, an hour after `--apply`). **Never** grant it with `gcloud projects add-iam-policy-binding`: a project-level
  accessor lets every workload on the VM read every secret in the project. `--apply` reads the project's IAM
  policy (read-only) and refuses, before copying anything, while the VM's service account holds
  `secretmanager.secretAccessor`, `secretmanager.admin` or `owner` project-wide; it prints the
  `remove-iam-policy-binding` command for the operator to run. **That check sees only DIRECT bindings in
  the project's own policy**: not a group the service account belongs to, not bindings inherited from a
  folder or the organization, not a custom role that carries `secretmanager.versions.access`, and it ignores
  IAM conditions. The installer prints, and the operator runs (read-only; never run by the script):
  `gcloud asset analyze-iam-policy --organization=<org id> --identity=serviceAccount:<VM service account>
  --permissions=secretmanager.versions.access --expand-groups` (`--project=<tenant project>` when the project
  has no organization); every secret it lists other than this one is access to remove. (A validator's `mnem-session-secret`, read
  by node.sh, is a separate secret with its own per-secret binding; the pusher does not need it.) The VM
  also needs the `cloud-platform` access scope (checked by `--apply`, never changed: that needs the VM
  stopped). What stays true: any uid on the VM other than `mnem` that can reach the metadata server gets
  the VM's token, so it can read THIS one secret; keep other workloads off the archive node.
- **Size.** The private dir is RAM (tmpfs), and a push holds the range there once more as sealed blobs.
  The weekly ranges are small; push the first, whole-history range from the operator's machine.
- **Then** set root's cron, on the custodian's word, to the line the installer prints, which names only
  root-owned files: `0 3 * * 0 umask 077; MNEM_BUCKET=<tenant project>-artifacts
  HOST_BOOK_PUSH=/opt/mnem-host-push/host-push /opt/mnem-host-push/backup-blocks.sh >> /var/log/mnem-backup.log 2>&1`
  (replacing any `/opt/mnem/backup-blocks.sh` line). A
  single range pushes only when the book already holds everything before it (contiguity); a failed week
  shows as a `WARNING` in the backup log and is caught up with `push-ranges gs://…/blocks/ranges/`.

## Local setup (requires GitHub access)

A local operator must be able to `git clone` this repo — that's how they get the
genesis wasm. The local chain is then bootstrapped from the **same** genesis as
production, so a local node speaks the identical chain.

```bash
# 0. have the node binary (build it, or pull gs://<your-artifacts-bucket>/<chain>-node)
# 1. recover/bootstrap from GitHub genesis (+ optional block dump for history)
BIN=./<chain>-node ops/recover-chain.sh \
    --repo git@github.com:<your-org>/<your-chain>.git \
    --blocks gs://<your-artifacts-bucket>/blocks/latest.bin \
    --base ./chain-data
# 2. run it (live-syncs anything newer than the dump from peers)
./<chain>-node --chain ./chain-data/chainspec-raw.json --base-path ./chain-data \
    --bootnodes /ip4/<node-ip>/tcp/30333/p2p/<peer-id>
```

Without a block dump, recovery is genesis-only and the node syncs the full history
from any live peer — equally valid as long as ≥1 node still has the chain.

## Full disaster recovery (all nodes lost)

If every node and its disk is gone, the chain still survives as long as **GitHub +
one block dump** survive:

1. `git clone` → `genesis/chainspec-raw.json` (block 0, with wasm).
2. Get the newest `gs://<your-artifacts-bucket>/blocks/*.bin` (or any export a block
   explorer / former archive kept).
3. `<chain>-node import-blocks --chain genesis/chainspec-raw.json --base-path <d> --binary <dump>`
   → rebuilds state up to the dump height.
4. Re-insert validator session keys (see `keys-and-genesis.md` / `DEPLOYMENT.md`),
   start the validators → block production resumes from the recovered head.

The genesis hash never changes unless genesis itself changes, so a recovered chain
is provably the same chain (same `<genesis-hash>`).

## Keeping genesis on GitHub current
Regenerate after any genesis change and commit:
```bash
ops/genesis-to-github.sh <chainspec-raw.json> https://<your-rpc-host>
git commit -am "genesis: refresh" && git push
```

## Block explorer
- Quick/interactive: Polkadot-JS Apps against the RPC —
  `https://polkadot.js.org/apps/?rpc=wss%3A%2F%2F<your-rpc-host>#/explorer`.
- A self-hosted indexer (SubQuery / a Subscan-style explorer) pointed at
  `wss://<your-rpc-host>` gives a durable, queryable record of all blocks/events
  and is the recommended long-term "block explorer" source referenced above.
