# arann — run your own mnem

arann (அரண், Tamil: fortress) runs the mnem stack on your own computer: the chain, the sealed archive,
the index, the media gateway and the custodian pipeline. The cloud pieces are emulated on your machine,
so the code that runs on mnem.com is the code that runs here. The plan is
[`docs/arann-local-plan.md`](../docs/arann-local-plan.md).

**Status: A4 (your archive, running).** `arann begin` mints your 24 words, makes a single-validator
Metarium chain from them, starts it next to a local object store (the Google Cloud Storage API) and the
Datastore emulator, founds your archive on it, proves your words alone reopen every book key, and starts
the archive's services: the index (port 8067), the media server (8066), the custodian's request processor
(8070) and the chain watcher that keeps the index current. Its last step writes the Reading Room's join,
so the room opens your archive the way it opens a hosted one (A6, below).

## The page

`arann ui` opens the Archivist page on this computer (http://127.0.0.1:8000): your deployments, a checklist of the
services each one needs, and their updates. It starts the page when it is not running and signs this browser in with a
link that works once. That sign-in can install, update and go back a version, and add a deployment. It can
also prepare and start a chain upgrade when the Archivist holds the archive's key; any other sudo act still needs your
wallet or your words, and founding is only ever done in your terminal. After an update, `arann ui` starts the
page again by itself, unless a job is running or you started the page another way.

**Pause archive** stops what costs most in Google Cloud (the chain node first of all) and keeps everything you have. While it
is paused nobody can open the archive, and nothing installs, updates or copies. **Resume archive** starts it again, usually in
a few minutes. The page shows what each costs before you confirm. In a terminal: `arann pause <name> --target gcp` and
`arann resume <name> --target gcp`.

**Copies on your hard drives** lists the encrypted disks you copy the archive to, and copies what is new onto one that is
connected. Setting up a disk erases it, so the page only gives you the command for that. Each copy first has the chain
node save its history, which stops the chain for a moment, so that a disk holds everything needed to bring the archive back.
In a terminal: `arann copies <name>`.

## The short way

```bash
ops/setup.sh
arann/arann init home
arann/arann adopt home metarium-node <path to a built node>    # until signed releases exist (see below)
arann/arann adopt home mnem-media-server <path to a built media server>
arann/arann begin home
```

`begin` shows your 24 words once, on your terminal's separate screen (so they never stay in its
scrollback), and asks for three of them back without showing what you type. Write them on paper. They are
the only way back into your archive: nothing on this machine holds them, and nobody can reset them.

If a step stops, fix what it says and continue with `arann begin home --existing`: it asks for your words
at a hidden prompt and skips every finished step. It never mints new words for an archive that already
has them, and it refuses words that are not this archive's.

If a founding was interrupted on chain (it can only run once), start the chain over with
`arann chain reset home --confirm home` (after `arann down home`), then `arann begin home --existing`. The
chain spec, your keys and your vaults stay; the same words give the same chain.

What lives where:
- **your recovery words** (24 for an archive begun now, 12 for older ones): on your paper only. `//sudo` (the chain's sudo) is derived from them on demand.
- **the custodian** (it runs your archive day to day): its own 12-word phrase, derived one-way from
  yours, in your key vault (`~/mnem`) and operator vault (`~/.mnem-vault`), the same files a hosted join
  writes. A copy of either vault can act as your custodian, never as your sudo, and never reveals your
  words.
- **the validator**: two one-way seeds in the node's keystore.

## Step by step

Each step `begin` runs can also be run on its own.

## What you need

- macOS (Apple silicon or Intel) or Linux
- Python 3.11 to 3.14 (`ops/setup.sh` picks one; 3.15 is too new for the sr25519/bip39 bindings)
- Nothing else: the Datastore emulator's Java runtime (Eclipse Temurin) is one of the pinned downloads
- About 5 GB of free disk to run it. Until signed node binaries are published (M1), you also build the
  Metarium node from source, which needs about 25 GB more while it compiles, Rust, protoc, and a working
  C++ compiler. `arann doctor` checks the C++ headers. On macOS a damaged Command Line Tools install fails
  the build minutes in with `'algorithm' file not found`; reinstall them with `xcode-select --install`
  (remove `/Library/Developer/CommandLineTools` first if it says they are installed), or build with
  `CXXFLAGS="-isystem $(xcrun --show-sdk-path)/usr/include/c++/v1"`.

Docker is not needed.

## First run (an AI IDE can follow these steps as written)

```bash
ops/setup.sh                      # per-service venvs, arann included
arann/arann init home             # writes ~/.mnem-archivist/home/arann/arann.yaml
arann/arann doctor home           # what is missing on this machine, and how to fix it
arann/arann fetch home            # downloads the pinned binaries, checks each SHA-256
```

Until signed Metarium node binaries are published (plan step M1), build the node once and adopt it:

```bash
# in a MetariumProject/Metarium checkout (needs Rust via rustup, protoc, and LIBCLANG_PATH on macOS):
cargo build --release -p solochain-template-node
arann/arann adopt home metarium-node <checkout>/target/release/solochain-template-node
```

Make your chain from your recovery phrase. arann reads the phrase from the keyboard (not shown) or from
a `chmod 600` file, never from the command line. `//sudo` becomes the chain's sudo and holds the genesis
MAI. The node's keystore gets only two one-way-derived validator seeds (block authoring and finality) —
never your phrase — so nothing on this machine can recover your sudo key or any other key from it:

```bash
arann/arann chain init home       # once; the spec is kept verbatim and never regenerated
arann/arann up home               # starts everything as login services (launchd / systemd --user)
arann/arann status home
arann/arann chain info home       # genesis, block height, finality, sudo — and the genesis check
```

Use `arann/arann up home --session` to run them as plain background processes instead, with nothing
installed into launchd or systemd (they stop at the next reboot).

To point a program at the emulators:

```bash
eval "$(arann/arann env home)"
```

That shell now talks to the emulators instead of Google Cloud. To take it back out:
`eval "$(arann/arann env home --unset)"`.

To check that mnem's real cloud clients work against them (the A1 proof):

```bash
eval "$(arann/arann env home)"
(cd services/arann && .venv/bin/python -m pytest -q tests/test_live_emulators.py)
```

To stop everything:

```bash
arann/arann down home
```

## Open it in the Reading Room

`begin` ends by writing the room's join (`arann room home` writes it again at any time; it needs no
words). It is the same join response a hosted custodian sends, pointing at this machine: the chain at
`ws://127.0.0.1:9944`, the index at `http://127.0.0.1:8067` and the media server at `http://127.0.0.1:8066`,
filed in your vault next to the custodian's seat. In the room, open the archive and choose **Add from
vault**; nothing is copied, the room reads the seat from the vault.

There is no relay on your machine. The room pushes straight to your own node, signed with the seat's key
in the room's own process, and the bytes go into your local bucket through a write the index authorises.
The room's Services view shows `arann status <deployment> --json` and can run `arann up` / `arann down`;
it never starts a process itself.

## Talk to it

Install the skills an arann needs, and only those, into Claude Code:

```bash
ops/install-skills.sh --arann
```

Then say what you want in plain words. The `mnem-arann` skill knows the first run, "is everything
running", "open it in the Reading Room" and "stop it". It also recognises the asks about where your
archive runs ("port it to the cloud", "add a cloud presence", "remove the cloud", "add a node to my
chain", "I got a new laptop", "leave mnem.com") and tells you plainly which of those are built yet. It
shows you a plan before anything moves and acts only on your yes. Your recovery words stay yours: you run
`begin` yourself, and anything your sudo key signs waits for you.

`arann down` remembers how the archive ran (`--session` or resident), so a plain `arann up` brings it back
the same way.

## How it is built

The deployment is one file, `arann.yaml`, in the shape of a Kubernetes object: each service says what to
run, its ports, its health check and what it depends on. `arann up` makes the machine match the file: it
starts what is missing in dependency order and waits for each health check. Running it twice is safe.
Each service starts through `env -i` with a clean environment (a few basics plus the manifest's exports),
so nothing secret in your shell, or in your login session's environment, leaks into a background service.

Every unit (launchd, systemd or session) runs only `arann launch <deployment> <service>`. The launcher
builds that service's environment — reading secrets such as the custodian's key from the vault and the
index/media capability key from an owner-only file — and then becomes the service. No secret is ever in a
unit file or in a process's command line.

Every downloaded binary is pinned by SHA-256 in the manifest and refused if it differs. The one key arann
makes in A1 is a throwaway signer for the local object store's signed URLs; it can authenticate to
nothing and stays owner-only in the deployment folder.
