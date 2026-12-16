#!/bin/bash
# Metarium node bootstrap — runs as the GCE startup-script on every node VM.
#
# It is fully driven by instance metadata, so the SAME script brings up a
# validator, an archive node, or a public full node. This is what makes
# "spin up a new node on demand" a one-liner (see ops/mnemctl).
#
# Metadata attributes (key=value):
#   mnem-role        validator | validator-archive | archive | full  (default: full)
#                    (validator-archive = the T1 combined node: authors AND full history)
#   mnem-node-name   human-readable node name           (default: hostname)
#   mnem-bootnodes   comma-separated libp2p multiaddrs   (optional)
#   mnem-bucket      GCS artifacts bucket                (REQUIRED — your own bucket)
#   mnem-chainspec   object name of the raw chain spec   (default: chainspec-raw.json)
#   mnem-binary      object name of the node binary      (default: node)
#   arann-binary-sha256  (arann) the node binary's sha256: any other binary is refused, the node not started
#   arann-keystore-secret (arann) REQUIRED for a validator role, and refused for any other (a plain node holds no keys).
#                    Secret Manager secret holding ONE node's keystore as JSON
#                    {"node", "validator", "keystore": {<file>: "\"0x<seed>\""}} — the two one-way seeds arann
#                    derived on the operator's machine; written create-only into the node's keystore
#   arann-chain-disk (arann) device name of an attached disk that holds the chain: formatted once (ext4),
#                    mounted at /var/lib/mnem before anything is written there
#   mnem-session-secret  Secret Manager secret holding the validator's session-key
#                    mnemonic; if set, aura+gran are auto-inserted into the keystore on
#                    boot (a rebuilt validator self-heals). Node SA needs secretAccessor
#                    ON THAT SECRET ONLY (gcloud secrets add-iam-policy-binding <secret> …),
#                    never project-wide (that would expose every secret in the project).
#
# Artifacts (binary, chain spec, optionally a pre-generated node key under
# nodekeys/<node-name>) are pulled from gs://<bucket>/ using the VM service
# account's metadata token — no gcloud/gsutil install required.
set -euo pipefail
exec > >(tee -a /var/log/mnem-node-setup.log) 2>&1
echo "=== Metarium node bootstrap $(date -u) ==="

md() { curl -sf -H "Metadata-Flavor: Google" \
  "http://metadata.google.internal/computeMetadata/v1/instance/$1" 2>/dev/null || true; }
# NOTE: -f is essential — without it, a missing optional attribute returns the
# metadata server's 404 HTML page as the "value", clobbering the ${VAR:-default}.
attr() { md "attributes/$1"; }

ROLE="$(attr mnem-role)";            ROLE="${ROLE:-full}"
NODE_NAME="$(attr mnem-node-name)";  NODE_NAME="${NODE_NAME:-$(hostname)}"
BOOTNODES="$(attr mnem-bootnodes)"
BUCKET="$(attr mnem-bucket)";        : "${BUCKET:?mnem-bucket metadata attr required (your GCS artifacts bucket)}"
CHAINSPEC_OBJ="$(attr mnem-chainspec)"; CHAINSPEC_OBJ="${CHAINSPEC_OBJ:-chainspec-raw.json}"
BINARY_OBJ="$(attr mnem-binary)";    BINARY_OBJ="${BINARY_OBJ:-node}"
BINARY_SHA="$(attr arann-binary-sha256)"
KEYSTORE_SECRET="$(attr arann-keystore-secret)"
CHAIN_DISK="$(attr arann-chain-disk)"
echo "role=$ROLE name=$NODE_NAME bucket=$BUCKET bootnodes=${BOOTNODES:-<none>}"

# --- arann nodes: binary hash and chain disk always; keystore secret for a validator role only -----------------
# A metadata read that failed would otherwise run an UNCHECKED binary, or put the chain on the boot disk.
ARANN=""
if [ -n "$BINARY_SHA$KEYSTORE_SECRET$CHAIN_DISK" ]; then
  ARANN=1
  # never started by systemd on its own: this script starts it each boot, after every check below passed.
  # Disabled FIRST, so a node an older script had enabled is not left running by a refusal below.
  systemctl disable --now mnem-node 2>/dev/null || true
  [[ "$BINARY_SHA" =~ ^[0-9a-f]{64}$ ]] || { echo "FATAL: arann node without a valid arann-binary-sha256"; exit 1; }
  # a validator role holds keys, so it needs its secret; a plain node (archive, full) holds none and has no secret
  case "$ROLE" in
    validator|validator-archive) [ -n "$KEYSTORE_SECRET" ] || { echo "FATAL: arann validator without arann-keystore-secret"; exit 1; } ;;
    *) [ -z "$KEYSTORE_SECRET" ] || { echo "FATAL: arann-keystore-secret on a node that is not a validator"; exit 1; } ;;
  esac
  [ -n "$CHAIN_DISK" ] || { echo "FATAL: arann node without arann-chain-disk"; exit 1; }
  [ -z "$(attr mnem-session-secret)" ] || { echo "FATAL: both mnem-session-secret and arann-keystore-secret: two key sets"; exit 1; }
fi

# --- the chain disk (arann): mounted at /var/lib/mnem BEFORE anything is written there -----------------
if [ -n "$CHAIN_DISK" ]; then
  DEV="/dev/disk/by-id/google-${CHAIN_DISK}"
  for i in $(seq 1 30); do [ -b "$DEV" ] && break; echo "waiting for disk $DEV ($i)"; sleep 2; done
  [ -b "$DEV" ] || { echo "FATAL: chain disk $DEV not attached"; exit 1; }
  # Format ONLY a disk whose first 16 MiB read as zeros (a new GCE disk). A disk with a damaged superblock
  # shows no filesystem to blkid yet still holds the chain: it stops here, never formatted. No discard, so
  # even a wrong format would leave the old blocks recoverable.
  if ! blkid -p "$DEV" >/dev/null 2>&1; then
    if cmp -s -n $((16 << 20)) "$DEV" /dev/zero; then
      mkfs.ext4 -q -m 0 -E nodiscard -L mnem-chain "$DEV"
    else
      echo "FATAL: $DEV shows no filesystem but is not blank; it may hold a damaged chain. Not formatted."
      exit 1
    fi
  fi
  mkdir -p /var/lib/mnem
  UUID="$(blkid -p -s UUID -o value "$DEV")"
  [ -n "$UUID" ] || { echo "FATAL: $DEV has no filesystem UUID (a partitioned disk?); not mounted"; exit 1; }
  grep -q "UUID=$UUID" /etc/fstab || echo "UUID=$UUID /var/lib/mnem ext4 defaults,nofail,discard 0 2" >> /etc/fstab
  mountpoint -q /var/lib/mnem || mount /var/lib/mnem
  mountpoint -q /var/lib/mnem || { echo "FATAL: the chain disk did not mount at /var/lib/mnem"; exit 1; }
fi

# --- one-time host setup -------------------------------------------------
id mnem >/dev/null 2>&1 || useradd --system --create-home --home-dir /home/mnem --shell /usr/sbin/nologin mnem
install -d -o mnem -g mnem /opt/mnem /var/lib/mnem
export DEBIAN_FRONTEND=noninteractive
command -v curl >/dev/null || (apt-get update && apt-get install -y curl ca-certificates)

# The SA token / IAM access can lag a few seconds behind early boot, so we
# retry rather than failing the whole bootstrap on a transient 401/empty token.
TOKEN=""
for i in $(seq 1 30); do
  TOKEN="$(md service-accounts/default/token | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')"
  [ -n "$TOKEN" ] && break
  echo "waiting for SA token ($i)"; sleep 5
done
[ -n "$TOKEN" ] || { echo "FATAL: no SA token"; exit 1; }

gcs_dl() { # gcs_dl <object> <dest> <mode> [sha256] ; 0=ok, 1=genuinely-404 (caller may ignore)
  # Root downloads into a fresh root-owned mktemp file, then `install`s it as mnem:mnem <mode>. Never
  # `curl -o` straight into /opt/mnem or /var/lib/mnem: the node user owns those dirs and could plant a
  # symlink there that root would write through. (install unlinks the destination and creates it anew.)
  local obj="$1" dest="$2" mode="$3" want="${4:-}" enc code tmp
  enc="$(printf '%s' "$obj" | sed 's#/#%2F#g')"
  tmp="$(mktemp)"
  for i in $(seq 1 30); do
    code="$(curl -s -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
      -o "$tmp" "https://storage.googleapis.com/storage/v1/b/${BUCKET}/o/${enc}?alt=media")"
    case "$code" in
      200)
        # checked in the root-owned temp file, BEFORE it is installed where the node user could touch it
        if [ -n "$want" ] && [ "$(sha256sum "$tmp" | cut -d' ' -f1)" != "$want" ]; then
          rm -f "$tmp"; echo "FATAL: $obj is not the binary arann was told (sha256 differs); not started"; exit 1
        fi
        install -o mnem -g mnem -m "$mode" "$tmp" "$dest"; rm -f "$tmp"; return 0 ;;
      404) rm -f "$tmp"; return 1 ;;          # missing (e.g. optional node key)
      *) echo "gcs_dl $obj -> http $code, retry ($i)"; sleep 5 ;;
    esac
  done
  rm -f "$tmp"; echo "FATAL: could not download $obj"; exit 1
}

echo "--- fetching artifacts ---"
gcs_dl "$BINARY_OBJ" /opt/mnem/metarium-node 0755 "$BINARY_SHA"
gcs_dl "$CHAINSPEC_OBJ" /opt/mnem/chainspec-raw.json 0644
chown -hR mnem:mnem /opt/mnem          # -h: a symlink's own owner, never its target

# --- node key: reuse pre-seeded key if present, else generate & persist ---
if [ ! -f /var/lib/mnem/node-key ]; then
  if gcs_dl "nodekeys/${NODE_NAME}" /var/lib/mnem/node-key 0600; then
    echo "loaded pre-seeded node key for ${NODE_NAME}"
  else
    echo "generating fresh node key"
    sudo -u mnem /opt/mnem/metarium-node key generate-node-key --file /var/lib/mnem/node-key
  fi
fi
chown -hR mnem:mnem /var/lib/mnem
runuser -u mnem -- chmod 600 /var/lib/mnem/node-key   # as mnem: root never follows a link the node user planted
# as the node user: /opt/mnem is mnem:mnem, so root never runs the binary in it
echo "peer id: $(runuser -u mnem -- /opt/mnem/metarium-node key inspect-node-key --file /var/lib/mnem/node-key 2>/dev/null || true)"

# --- validator session keys: auto-insert from Secret Manager (self-heal on rebuild) ------
# The genesis references a validator's session keys, but the node must hold the PRIVATE aura
# (sr25519) + grandpa (ed25519) keys in its keystore to AUTHOR. Without this a rebuilt
# validator comes up idle (produces nothing) until an operator manually `key insert`s them.
# When `mnem-session-secret` names an SM secret (the session-key mnemonic), insert both on
# boot — idempotent, so re-runs are harmless. The node SA needs secretmanager.secretAccessor on
# that one secret (`gcloud secrets add-iam-policy-binding`), never on the whole project.
SESSION_SECRET="$(attr mnem-session-secret)"
if [ -n "$SESSION_SECRET" ]; then
  PH="$(gcloud secrets versions access latest --secret="$SESSION_SECRET" 2>/dev/null || true)"
  if [ -n "$PH" ]; then
    for kt in "sr25519 aura" "ed25519 gran"; do
      set -- $kt
      sudo -u mnem /opt/mnem/metarium-node key insert --base-path /var/lib/mnem \
        --chain /opt/mnem/chainspec-raw.json --scheme "$1" --key-type "$2" --suri "$PH"
    done
    unset PH
    echo "session keys (aura+gran) inserted from secret '$SESSION_SECRET'"
  else
    echo "WARNING: mnem-session-secret='$SESSION_SECRET' set but unreadable — grant the node SA" \
         "roles/secretmanager.secretAccessor on that secret only (gcloud secrets add-iam-policy-binding," \
         "not project-wide), or insert session keys manually."
  fi
fi

# --- arann: the node's keystore from Secret Manager (one node's two seeds; create-only) --------------------
# Read with the VM's own token over the Secret Manager API (no gcloud needed), parsed by python3 (in the
# image), written as the node user into <base>/chains/<id>/keystore. A file already there with OTHER content
# stops the boot: it would be another node's key. The value never touches argv, the log or a temp file.
if [ -n "$KEYSTORE_SECRET" ]; then
  PROJECT_ID="$(curl -sf -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/project/project-id)"
  [ -n "$PROJECT_ID" ] || { echo "FATAL: no project id from the metadata server"; exit 1; }
  CHAIN_ID="$(runuser -u mnem -- python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' /opt/mnem/chainspec-raw.json)"
  KS="/var/lib/mnem/chains/${CHAIN_ID}/keystore"
  runuser -u mnem -- mkdir -p "$KS"
  runuser -u mnem -- chmod 700 "$KS"
  # the token goes to curl on stdin (-K -), never on its command line where /proc would show it
  printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" \
  | curl -sf -K - "https://secretmanager.googleapis.com/v1/projects/${PROJECT_ID}/secrets/${KEYSTORE_SECRET}/versions/latest:access" \
  | runuser -u mnem -- python3 -c '
import base64, json, os, re, sys
ks = sys.argv[1]
doc = json.loads(base64.b64decode(json.load(sys.stdin)["payload"]["data"]))
entries = doc["keystore"]
if len(entries) != 2 or sorted(n[:8] for n in entries) != ["61757261", "6772616e"]:
    sys.exit("FATAL: the keystore secret does not hold exactly one aura and one gran key")
# keys of another node have OTHER file names (type + public key): any aura/gran file but these two means
# this disk carries another validator (a snapshot of its disk, say), and authoring as both forks the chain
others = [f for f in os.listdir(ks) if f[:8] in ("61757261", "6772616e") and f not in entries]
if others:
    sys.exit("FATAL: the keystore already holds keys of another validator; refusing to start this node")
for name, content in entries.items():
    if not re.fullmatch(r"[0-9a-f]{72}", name) or not re.fullmatch(r"\"0x[0-9a-f]{64}\"", content):
        sys.exit("FATAL: the keystore secret holds something that is not a keystore entry")
    path = os.path.join(ks, name)
    if os.path.exists(path):
        if open(path).read() != content:
            sys.exit("FATAL: " + path + " holds another key; refusing to start this node")
        continue
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)
print("keystore: validator node %s written (%s)" % (doc.get("node"), doc.get("validator")))
' "$KS" || { echo "FATAL: could not write the node keystore from secret '$KEYSTORE_SECRET'"; exit 1; }
fi

# --- per-role flags ------------------------------------------------------
ARGS=(--base-path /var/lib/mnem --chain /opt/mnem/chainspec-raw.json
      --name "$NODE_NAME" --node-key-file /var/lib/mnem/node-key
      --port 30333 --rpc-port 9944 --prometheus-port 9615 --prometheus-external)
case "$ROLE" in
  validator)
    ARGS+=(--validator)                               # RPC stays bound to localhost
    ;;
  validator-archive)
    # T1 (the mnem-tenant default): validator + archive COMBINED — authors AND keeps full
    # history for recovery/block-dumps, on one node. A validator REFUSES --rpc-external
    # (Substrate safety: "shouldn't be used if the node is running as a validator") — so
    # use --unsafe-rpc-external, which lets in-VPC clients reach RPC while --rpc-methods safe
    # still restricts the surface and NO public 9944 firewall rule is opened (in-VPC only).
    ARGS+=(--validator --pruning archive --blocks-pruning archive
           --unsafe-rpc-external --rpc-methods safe --rpc-cors all)
    ;;
  archive)
    ARGS+=(--pruning archive --blocks-pruning archive
           --rpc-external --rpc-methods safe --rpc-cors all)
    ;;
  full|*)
    ARGS+=(--pruning 1000
           --rpc-external --rpc-methods safe --rpc-cors all --rpc-max-connections 4000)
    ;;
esac
[ -n "$BOOTNODES" ] && ARGS+=(--bootnodes ${BOOTNODES//,/ })

# --- systemd unit --------------------------------------------------------
# On an archive node with the host pusher, the node REQUIRES the metadata guard (install-host-pusher.sh):
# it starts only after the guard has blocked the node user from the metadata server, and not at all if the
# guard failed. A node without the pusher has no guard unit and no such dependency.
GUARD_DEPS=()
if [ -f /etc/systemd/system/mnem-metadata-guard.service ]; then
  GUARD_DEPS=('Requires=mnem-metadata-guard.service' 'After=mnem-metadata-guard.service')
fi
MOUNT_DEPS=()
[ -n "$ARANN" ] && MOUNT_DEPS=('RequiresMountsFor=/var/lib/mnem')
printf '%s\n' \
  '[Unit]' \
  "Description=Metarium node ($ROLE) — $NODE_NAME" \
  'After=network-online.target' 'Wants=network-online.target' \
  ${MOUNT_DEPS[@]+"${MOUNT_DEPS[@]}"} \
  ${GUARD_DEPS[@]+"${GUARD_DEPS[@]}"} \
  '' '[Service]' 'User=mnem' 'Group=mnem' \
  "ExecStart=/opt/mnem/metarium-node ${ARGS[*]}" \
  'Restart=always' 'RestartSec=5' 'LimitNOFILE=65536' \
  '' '[Install]' 'WantedBy=multi-user.target' \
  > /etc/systemd/system/mnem-node.service

systemctl daemon-reload
if [ -n "$ARANN" ]; then
  systemctl restart mnem-node          # every boot, only from here: after the hash, disk and keystore checks
else
  systemctl enable mnem-node
  systemctl restart mnem-node
fi
echo "=== mnem-node started ($ROLE) ==="
