#!/bin/bash
# Build a Metarium chain's node and runtime from source, on a temporary VM in the person's own project.
# The startup script of the VMs `arann chain build` and `arann chain init` make (services/arann/arann/nodebuild.py).
#
# It is given PUBLIC values only and has no way to read a secret: its service account may only read and create
# objects under builds/ in the artifacts bucket (never replace or delete one), and its token carries the storage
# scope alone. No recovery word, seed, keystore entry or p2p key is ever sent here.
#
# metadata:
#   build-mode       build | raw | try
#   build-bucket     the artifacts bucket
#   build-prefix     builds/<id>, where everything this VM makes goes
#   build: build-commit (the full 40-hex MetariumProject/Metarium commit), build-spec-name (the chain's runtime name)
#   raw, try: build-node (the node's object), build-node-sha256, build-spec-sha256 (of <prefix>/spec.json)
#
# build writes: node, runtime.compact.compressed.wasm, manifest.toml, dev-spec.json, source.tar.gz
# raw writes:   spec.raw.json (the node's own `build-spec --raw` of the public spec it was given)
# try writes:   rehearsal.json (a copy of a chain's state, started once with its new runtime: how it ran)
# each then writes build.log and, LAST, record.json (the sha256 of every file). A failure writes build.log and
# failed.json instead. The same log is on the VM's serial console.
#
# The VM never deletes itself and cannot: arann deletes it after checking the record, and its max-run-duration
# deletes it if arann is gone. It does not power off either, since a stopped VM would escape that limit.
set -euo pipefail

if [ "${NODE_BUILD_LIB:-}" != 1 ]; then
  exec > >(tee -a /var/log/node-build.log) 2>&1
fi
LOG="${NODE_BUILD_LOG:-/var/log/node-build.log}"
WORK="${NODE_BUILD_WORK:-/build}"
MD="${NODE_BUILD_METADATA:-http://metadata.google.internal/computeMetadata/v1/instance}"
GCS="${NODE_BUILD_GCS:-https://storage.googleapis.com}"
RUSTUP_VERSION=1.28.2
RUSTUP_SHA256=20a06e644b0d9bd2fbdbfd52d42540bdde820ea7df86e92e533c073da0cdd43c   # x86_64-unknown-linux-gnu

# A failed read stops the script (set -e in an assignment); a missing attribute is a 404, so it fails too.
attr() { curl -sf --retry 10 --retry-connrefused -H 'Metadata-Flavor: Google' "$MD/attributes/$1"; }
token() {
  curl -sf --retry 10 --retry-connrefused -H 'Metadata-Flavor: Google' "$MD/service-accounts/default/token" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])'
}
enc() { printf '%s' "$1" | sed 's#/#%2F#g'; }

get() { # get <object> <file> ; fails unless it is there
  curl -sf --retry 8 --retry-connrefused -H "Authorization: Bearer $(token)" -o "$2" \
    "$GCS/storage/v1/b/$BUCKET/o/$(enc "$1")?alt=media"
}

put() { # put <file> <object> ; create only. One that is already there must hold the same bytes
  local code i
  for i in 1 2 3 4 5 6 7 8; do
    code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -T "$1" -H "Authorization: Bearer $(token)" \
      -H 'Content-Type: application/octet-stream' \
      "$GCS/upload/storage/v1/b/$BUCKET/o?uploadType=media&ifGenerationMatch=0&name=$(enc "$2")" || true)"
    case "$code" in
      200) return 0 ;;
      412)
        get "$2" "$WORK/.there"
        cmp -s "$1" "$WORK/.there" && return 0
        echo "$2 is already in the bucket with other contents; refusing"; return 1 ;;
      *) echo "upload $2 -> http $code, retry ($i)"; sleep $((i * 3)) ;;
    esac
  done
  echo "could not upload $2"; return 1
}

STAGE="start"
stage() { STAGE="$1"; echo "=== $(date -u +%FT%TZ) $1 ==="; }

finish() {
  local rc=$?
  trap - EXIT
  [ "$rc" -eq 0 ] && return 0
  echo "=== FAILED while: $STAGE (exit $rc) ==="
  set +e
  if [ -n "${PREFIX:-}" ]; then
    sleep 1
    cp "$LOG" "$WORK/failed.log" && put "$WORK/failed.log" "$PREFIX/build.log"
    python3 -c 'import json,sys; print(json.dumps({"stage": sys.argv[1], "exit": int(sys.argv[2])}))' \
      "$STAGE" "$rc" > "$WORK/failed.json" && put "$WORK/failed.json" "$PREFIX/failed.json"
  fi
  exit "$rc"
}

# make_manifest <chain name> <out>: chains/metarium.toml of the current checkout, with this chain's name.
make_manifest() {
  python3 - "$1" chains/metarium.toml "$2" <<'PY'
import re, sys
name, src, dst = sys.argv[1:4]
try:
    text = open(src, encoding="utf-8").read()
except FileNotFoundError:
    sys.exit(f"this commit has no {src}: it is older than chain manifests and cannot be built here")
for field in ("spec_name", "impl_name"):
    rx = re.compile(r'^(%s\s*=\s*)"metarium"' % field, re.M)
    if len(rx.findall(text)) != 1:
        sys.exit(f'{src}: {field} = "metarium" must occur exactly once')
    text = rx.sub(lambda m: m.group(1) + '"' + name + '"', text)
open(dst, "w", encoding="utf-8").write(text)
PY
}

# write_record <out dir>: record.json over every file in it. The facts come from the environment.
write_record() {
  python3 - "$1" <<'PY'
import hashlib, json, os, pathlib, sys, tomllib
out = pathlib.Path(sys.argv[1])
rec = {"format": "arann-node-build/1", "mode": os.environ["MODE"], "files": {}}
for p in sorted(out.iterdir()):
    data = p.read_bytes()
    rec["files"][p.name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
if rec["mode"] == "build":
    m = tomllib.loads((out / "manifest.toml").read_text())
    wasm = (out / "runtime.compact.compressed.wasm").read_bytes()
    rec |= {"commit": os.environ["COMMIT"], "spec_name": m["spec_name"], "spec_version": m["spec_version"],
            "wasm_blake2_256": "0x" + hashlib.blake2b(wasm, digest_size=32).hexdigest(),
            "toolchain": json.loads(os.environ["TOOLCHAIN"])}
else:
    rec |= {"node_sha256": os.environ["NODE_SHA"], "spec_sha256": os.environ["SPEC_SHA"]}
print(json.dumps(rec, indent=2, sort_keys=True))
PY
}

do_build() {
  COMMIT="$(attr build-commit)"; NAME="$(attr build-spec-name)"
  export COMMIT
  [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || { echo "build-commit is not a full commit"; return 1; }
  [[ "$NAME" =~ ^[a-z][a-z0-9-]{0,62}$ ]] || { echo "build-spec-name is not a chain name"; return 1; }
  stage "installing the build tools"
  export DEBIAN_FRONTEND=noninteractive
  apt-get -o DPkg::Lock::Timeout=300 update -q
  apt-get -o DPkg::Lock::Timeout=300 install -y -q build-essential ca-certificates clang cmake \
    curl git libclang-dev libssl-dev pkg-config protobuf-compiler python3
  curl --proto '=https' --tlsv1.2 -sSf --retry 5 -o "$WORK/rustup-init" \
    "https://static.rust-lang.org/rustup/archive/$RUSTUP_VERSION/x86_64-unknown-linux-gnu/rustup-init"
  echo "$RUSTUP_SHA256  $WORK/rustup-init" | sha256sum -c -
  chmod +x "$WORK/rustup-init"
  "$WORK/rustup-init" -y --no-modify-path --default-toolchain none
  export PATH="$HOME/.cargo/bin:$PATH"

  stage "fetching Metarium $COMMIT"
  git init -q "$WORK/Metarium"
  cd "$WORK/Metarium"
  git remote add origin https://github.com/MetariumProject/Metarium
  git fetch -q --depth 1 origin "$COMMIT"
  git checkout -q --detach FETCH_HEAD
  [ "$(git rev-parse HEAD)" = "$COMMIT" ] || { echo "the checkout is not $COMMIT"; return 1; }
  make_manifest "$NAME" "$WORK/manifest.toml"
  rustup toolchain install          # the version the commit's own rust-toolchain.toml pins

  stage "building the node and the runtime"
  METARIUM_MANIFEST="$WORK/manifest.toml" SUBSTRATE_CLI_GIT_COMMIT_HASH="${COMMIT:0:11}" \
    cargo build --release --locked -p solochain-template-node

  stage "collecting what was built"
  cp target/release/solochain-template-node "$OUT/node"
  cp target/release/wbuild/solochain-template-runtime/solochain_template_runtime.compact.compressed.wasm \
    "$OUT/runtime.compact.compressed.wasm"
  cp "$WORK/manifest.toml" "$OUT/manifest.toml"
  "$OUT/node" build-spec --chain dev --disable-default-bootnode > "$OUT/dev-spec.json"
  git archive --format=tar.gz --prefix="metarium-$COMMIT/" -o "$OUT/source.tar.gz" HEAD
  TOOLCHAIN="$(python3 -c 'import json,sys; print(json.dumps(dict(zip(("rustc","cargo","clang","protoc","os"), sys.argv[1:]))))' \
    "$(rustc -V)" "$(cargo -V)" "$(clang --version | head -1)" "$(protoc --version)" \
    "$(. /etc/os-release && echo "$PRETTY_NAME")")"
  export TOOLCHAIN
}

do_raw() {
  local node
  node="$(attr build-node)"; NODE_SHA="$(attr build-node-sha256)"; SPEC_SHA="$(attr build-spec-sha256)"
  export NODE_SHA SPEC_SHA
  stage "fetching the node and the public spec"
  get "$node" "$WORK/node"
  get "$PREFIX/spec.json" "$WORK/spec.json"
  printf '%s  %s\n%s  %s\n' "$NODE_SHA" "$WORK/node" "$SPEC_SHA" "$WORK/spec.json" | sha256sum -c -
  chmod +x "$WORK/node"
  stage "making the raw spec"
  "$WORK/node" build-spec --chain "$WORK/spec.json" --raw --disable-default-bootnode > "$OUT/spec.raw.json"
}

# do_try: <prefix>/spec.json is a raw spec that holds a COPY of a chain's state and the new runtime (made by
# arann/chainrehearsal.py). Its first block runs whatever the new runtime does to the old state. The block author is
# Substrate's public test key (--alice): nothing here is a key of the real chain, and the node has no peers.
do_try() {
  local node pid rc=0
  node="$(attr build-node)"; NODE_SHA="$(attr build-node-sha256)"; SPEC_SHA="$(attr build-spec-sha256)"
  export NODE_SHA SPEC_SHA
  stage "fetching the node and the copy of the chain"
  get "$node" "$WORK/node"
  get "$PREFIX/spec.json" "$WORK/spec.json"
  printf '%s  %s\n%s  %s\n' "$NODE_SHA" "$WORK/node" "$SPEC_SHA" "$WORK/spec.json" | sha256sum -c -
  chmod +x "$WORK/node"
  rm -rf "$WORK/copy" "$WORK/copy-net-key"
  "$WORK/node" key generate-node-key --file "$WORK/copy-net-key" 2>/dev/null     # a validator does not start without one
  stage "running the copy with its new runtime"
  "$WORK/node" --chain "$WORK/spec.json" --base-path "$WORK/copy" --node-key-file "$WORK/copy-net-key" --alice --force-authoring --no-mdns --no-telemetry \
    --no-prometheus --in-peers 0 --out-peers 0 --listen-addr /ip4/127.0.0.1/tcp/30333 --rpc-port 9944 \
    > "$WORK/node.log" 2>&1 &
  pid=$!
  try_watch "$WORK/spec.json" "$pid" "$WORK/node.log" > "$OUT/rehearsal.json" || rc=$?
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  [ "$rc" -eq 0 ] || { echo "the copy did not run:"; tail -n 40 "$WORK/node.log"; return "$rc"; }
}

# try_watch <spec> <node pid> <node log>: wait for blocks made and finalised, then count what the copy still holds.
# It REPORTS; arann decides, against its own count of the live chain.
try_watch() {
  python3 - "$@" <<'PY'
import json, os, sys, time, urllib.request
spec, pid, log = sys.argv[1], int(sys.argv[2]), sys.argv[3]
url = os.environ.get("NODE_BUILD_RPC", "http://127.0.0.1:9944")
wait, blocks = float(os.environ.get("NODE_BUILD_TRY_WAIT", "900")), 20

def rpc(method, *params):
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.load(r)
    if "error" in body:
        raise RuntimeError(f"{method}: {body['error']}")
    return body["result"]

until, best, final, head = time.monotonic() + wait, -1, -1, None
while not (best >= blocks and final >= blocks // 2):
    if time.monotonic() > until:
        sys.exit(f"after {int(wait)} seconds it was at block {best}, finalised {final}")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        sys.exit("the node stopped by itself")
    try:
        best = int(rpc("chain_getHeader")["number"], 16)
        head = rpc("chain_getFinalizedHead")
        final = int(rpc("chain_getHeader", head)["number"], 16)
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    time.sleep(2)
if "panicked" in open(log, errors="replace").read():
    sys.exit("the runtime panicked while the copy ran")
items, start = {}, None
while True:
    page = rpc("state_getKeysPaged", "0x", 1000, start, head)
    for k in page:
        items[k[:66]] = items.get(k[:66], 0) + 1
    if len(page) < 1000:
        break
    start = page[-1]
v = rpc("state_getRuntimeVersion", head)
print(json.dumps({"format": "arann-chain-rehearsal/1", "spec_name": v["specName"], "spec_version": v["specVersion"],
                  "best": best, "finalized": final, "items": items}, sort_keys=True))
PY
}

main() {
  export HOME="${HOME:-/root}"
  mkdir -p "$WORK"
  trap finish EXIT
  MODE="$(attr build-mode)"; BUCKET="$(attr build-bucket)"; PREFIX="$(attr build-prefix)"
  export MODE
  if get "$PREFIX/record.json" "$WORK/.record" 2>/dev/null; then
    echo "already done (a reboot): $PREFIX/record.json is there"; return 0
  fi
  OUT="$WORK/out"
  rm -rf "$OUT" "$WORK/Metarium"; mkdir -p "$OUT"
  case "$MODE" in
    build) do_build ;;
    raw) do_raw ;;
    try) do_try ;;
    *) echo "unknown build-mode $MODE"; return 1 ;;
  esac
  stage "uploading"
  write_record "$OUT" > "$WORK/record.json"
  for f in "$OUT"/*; do put "$f" "$PREFIX/$(basename "$f")"; done
  echo "=== done: $PREFIX/record.json ==="
  sleep 1
  cp "$LOG" "$WORK/build.log"
  put "$WORK/build.log" "$PREFIX/build.log"
  put "$WORK/record.json" "$PREFIX/record.json"
}

if [ "${NODE_BUILD_LIB:-}" != 1 ]; then main; fi
