# services/_wheels: the wheelhouse for mnem-core

`mnem-core` holds the modules that two products must agree on byte for byte (docs/repo-boundaries-plan.md).
`content` and `mnembook` re-export them, so every venv and image needs it. This directory is how they get it
**before** a release is served from get.mnem.com (nothing here is uploaded anywhere).

| file | what |
|---|---|
| `mnem_core-0.27.0-py3-none-any.whl` | the wheel, built from mnem-core `d87d5d68168e` (the public v0.27.0 release on github.com/mnemproject/mnem-core, source mnem-core-dev 143afbfa; `scripts/build_wheel.sh` sets umask 022 itself since mnem-core PR 12, so the hash does not depend on the builder's umask; the 0.1.0 to 0.6.0 wheels were built before that, under umask 022) with `SOURCE_DATE_EPOCH` = that commit's time (rebuilding gives the same sha256 **only with the same build tools**: `setuptools==84.2.1`, `build==1.6.1`, pinned in mnem-core-dev `scripts/build_wheel.sh`; another setuptools writes another `Generator:` line into the WHEEL file and gives another hash) |
| `mnem-core.txt` | `mnem-core==0.27.0 --hash=sha256:...` |
| `mnem-core-deps.in` / `mnem-core-deps.lock` | mnem-core's own dependencies (`blake3`, `cryptography`, `certifi`) and their transitive ones, with hashes (`uv pip compile mnem-core-deps.in --universal --python-version 3.11 --generate-hashes`) |

- **Images** (`services/*/Dockerfile`, `ops/canvas-site.Dockerfile`): `pip install --require-hashes -r /wheels/mnem-core-deps.lock`, then
  `pip install --no-index --find-links /wheels --no-deps --require-hashes -r /wheels/mnem-core.txt`.
- **Other installs** (`ops/build-tenant-images.sh` stages `_wheels` into each image context; `ops/provision-content-node.sh` ships it and `content-node-setup.sh` installs by hash; the host pusher ships it in `ship/_wheels` and `host-pusher-node-install.sh` installs by hash; `host-pusher-closure.py` knows `mnem_core`).
- **Venvs and CI**: `ops/setup.sh` and the workflows export `PIP_FIND_LINKS=services/_wheels`, so `pip install -e '.[test]'`
  resolves the `mnem-core==0.27.0` that `content`, `mnembook` and `tests/` declare. Every service that gets `content` through a `conftest` sys.path (physical, bootstrap, concierge, intake, messenger, mnembyte, postoffice, loops, app-runtime, index, arann, autoapprover, custodian-toolbox) lists `mnem-core==0.27.0` in its `test` extra. These venv and CI installs still resolve `mnem-core` by version from the wheelhouse but take its third-party dependencies from PyPI **without hashes** (only the images and node installs are hash-locked). For a venv by hand:
  `PIP_FIND_LINKS=<repo>/services/_wheels pip install -e '.[test]'`.
- **App Engine index** (`arann.gcpbuild.assemble`): unpacks this wheel, after checking its sha256 against `mnem-core.txt`,
  flat into the deploy folder beside `content` and `index`.
- **Same version, different wheel (0.22.0).** The PT1 + MC1 wheel is a private build whose version string is `0.22.0`; a later public 0.22.0 would be another wheel with that name. `ops/bump-core.py` refuses it (it refuses a version already pinned with another hash, and one not above the pinned), so the next public release must be 0.22.1 or later or be moved by hand; venv checks that compare only the version string (`ops/test-compare.sh`, `ops/rebuild-venvs.sh`, `ops/setup.sh --deps`) would miss a second private 0.22.0. Images install by hash and are safe. See docs/design/mnem-core-0-21-deploy-order.md.
- **Upgrading**: merge the mnem-core-dev PR first, then build the new wheel with `scripts/build_wheel.sh` **from the merge commit** (or take the
  asset of the matching mnemproject/mnem-core release, after checking it has the same sha256), replace the file,
  update `mnem-core.txt` (hash, commit, `SOURCE_DATE_EPOCH`) and the `mnem-core==X` pin in **every** pyproject that has one
  (`git grep 'mnem-core=='`; `tests/test_wheelhouse_pin.py` fails on a stray one), and regenerate the lock if the dependencies changed.
  Never replace the wheel under the same version once it is on main. Each wheel is pinned to the merged commit it was built from: the
  build time (`SOURCE_DATE_EPOCH`) and the version metadata come from that commit, so a rebuild from any later core commit (even a
  tests-only one) has another sha256 and is a different wheel.
- **A release candidate is never merged or shipped.** A gate branch may pin a LOCAL `M.N.PrcK` wheel (the post-quantum build plan's N2 before G1). `tests/test_wheelhouse_pin.py` and `ops/ship.py check --release` refuse any `mnem-core==…rcK` pin unless `MNEM_ALLOW_RC_PIN=1` is set, which only the person gating that branch sets, in their own runs. So the branch cannot pass the nightly gate or a release check until the published wheel replaces the rc (`ops/bump-core.py apply M.N.P`, which reads an rc pin as the one it moves from).
- When get.mnem.com serves the simple index, `--find-links` can point at it instead and the wheel can leave the repo.
