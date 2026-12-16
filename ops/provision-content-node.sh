#!/usr/bin/env bash
# Provision a CLOUD CONTENT NODE (lookup-path index + media server) for a deployment — the scripted version
# of the hand-driven hybrid bring-up. Ships the (private) mnem-* source + the replicated content to an
# existing VM (one that already runs this chain's node), builds the OPERATOR VENV there, installs systemd
# units for index + media, and starts both. Pairs with `content-node-setup.sh` (runs on the VM).
#
# Cloud-generic: defaults to gcloud ssh/scp (the reference). For another cloud / plain ssh, set
#   SSH_CMD="ssh user@host"   SCP_DEST="user@host"
#
#   DEP=~/.mnem-archivist/iyal-archive  HOST=iyal-archive-node  ZONE=asia-southeast1-b  PROJECT=iyal-archive \
#   MEDIA_BIN=/tmp/mnem-media-server  ops/provision-content-node.sh
#
# MEDIA_BIN = the LINUX mnem-media-server binary (built on the build VM — see gcp-fleet.md "build BOTH
# binaries" — and pulled local from the artifacts bucket). CHAIN_RPC defaults to the node on the same VM.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEP="${DEP:?set DEP to the deployment workspace, e.g. ~/.mnem-archivist/<name>}"
HOST="${HOST:?set HOST to the target VM (gcloud instance name, or ssh host)}"
MEDIA_BIN="${MEDIA_BIN:?set MEDIA_BIN to the LINUX mnem-media-server binary (from the artifacts bucket)}"
MS_PORT="${MS_PORT:-8066}"; INDEX_PORT="${INDEX_PORT:-8067}"
CHAIN_RPC="${CHAIN_RPC:-ws://127.0.0.1:9944}"
PACKAGES="${PACKAGES:-mnembook content index bootstrap physical principal-registry}"
ZONE="${ZONE:-}"; PROJECT="${PROJECT:-}"
[ -d "$DEP" ]      || { echo "no deployment workspace at $DEP" >&2; exit 1; }
[ -f "$MEDIA_BIN" ] || { echo "no media binary at $MEDIA_BIN" >&2; exit 1; }

GZ=(); [ -n "$ZONE" ] && GZ+=(--zone="$ZONE"); [ -n "$PROJECT" ] && GZ+=(--project="$PROJECT")
# ${GZ[@]+"${GZ[@]}"} expands to nothing when GZ is empty — safe under `set -u` on macOS Bash 3.2
remote() { if [ -n "${SSH_CMD:-}" ]; then $SSH_CMD "$1"; else gcloud compute ssh "$HOST" ${GZ[@]+"${GZ[@]}"} --command="$1"; fi; }
copy()   { if [ -n "${SCP_DEST:-}" ]; then scp "$1" "$SCP_DEST:~/"; else gcloud compute scp ${GZ[@]+"${GZ[@]}"} "$1" "$HOST:~/"; fi; }

# shared capability key (index<->media): reuse the deployment's, else generate + record at 0600
CAP_FILE="$DEP/cloud-capability.key"
[ -f "$CAP_FILE" ] || { (umask 077; openssl rand -hex 32 > "$CAP_FILE"); }
CAP="$(tr -d '[:space:]' < "$CAP_FILE")"

# INDEX_BOOK_CHANNELS from the deployment inventory (book name -> channel id)
BOOK_CHANNELS="${INDEX_BOOK_CHANNELS:-$(python3 - "$DEP/inventory.json" <<'PY'
import json, sys
try:
    inv = json.load(open(sys.argv[1]))
    # key by the CLEAN book id (uuid/id), never the display label — a label with spaces/parens
    # (e.g. "singapore-inventory (inventory)") is both wrong for the index AND broke the systemd unit.
    print(json.dumps({(b.get("book_uuid") or b.get("id") or b["name"]): b["channel"]
                      for b in inv.get("books", []) if "channel" in b}, separators=(",", ":")))
except Exception:
    print("{}")
PY
)}"

# stage: mnem-* source (no venv/target), the media binary, the content (store + index.db), the setup script
STAGE=/tmp/content-node-stage
rm -rf "$STAGE"; mkdir -p "$STAGE/packages"
for p in $PACKAGES; do
  [ -d "$REPO/services/$p" ] || { echo "no package services/$p" >&2; exit 1; }
  rsync -a --exclude '.venv' --exclude target --exclude __pycache__ --exclude '*.egg-info' \
    "$REPO/services/$p/" "$STAGE/packages/$p/"
done
rsync -a "$REPO/services/_wheels/" "$STAGE/_wheels/"   # the hash-pinned mnem-core (content-node-setup.sh installs it first)
cp "$MEDIA_BIN" "$STAGE/mnem-media-server"
[ -f "$DEP/index.db" ] && cp "$DEP/index.db" "$STAGE/index.db"
[ -d "$DEP/store" ] && rsync -a "$DEP/store/" "$STAGE/store/"     # replicate content -> copy count +1
cp "$REPO/ops/content-node-setup.sh" "$STAGE/content-node-setup.sh"
tar -C /tmp -czf /tmp/content-node-stage.tgz content-node-stage

echo "=== shipping content-node artifacts to $HOST ==="
copy /tmp/content-node-stage.tgz

echo "=== building venv + starting services on $HOST ==="
remote "set -e; tar -xzf ~/content-node-stage.tgz -C ~; rm -rf ~/content-node; mv ~/content-node-stage ~/content-node; \
STAGE=\$HOME/content-node MS_CAPABILITY_KEY='$CAP' MS_PORT='$MS_PORT' INDEX_PORT='$INDEX_PORT' \
CHAIN_RPC='$CHAIN_RPC' INDEX_BOOK_CHANNELS='$BOOK_CHANNELS' PACKAGES='$PACKAGES' PYTHON='${PYTHON:-}' \
INDEX_CLOUD_STORE_REF='${INDEX_CLOUD_STORE_REF:-}' \
bash ~/content-node/content-node-setup.sh"

# SIGNED-URL IAM: a GCS-backed index mints V4 signed URLs to redirect reads. On a keyless GCE instance
# (default compute credentials, no local private key) that signing falls back to the IAM signBlob API,
# which needs `iam.serviceAccounts.signBlob` — i.e. the VM's service account must be Token Creator on
# ITSELF. Without it every `/authorize-request` 500s the FIRST time a remote guest authorizes a read
# (the local/media path never exercises it, so it hides until a real joiner hits it). Grant it now, on the
# gcloud path only (the generic SSH path can't; it gets a reminder). Idempotent.
if [ -n "${INDEX_CLOUD_STORE_REF:-}" ]; then
  if [ -z "${SSH_CMD:-}" ] && [ -n "$PROJECT" ]; then
    SA="$(gcloud compute instances describe "$HOST" ${GZ[@]+"${GZ[@]}"} \
          --format='value(serviceAccounts[].email)' 2>/dev/null | head -1)"
    if [ -n "$SA" ]; then
      echo "=== granting signBlob (Token Creator on itself) to $SA so the index can mint signed URLs ==="
      gcloud iam service-accounts add-iam-policy-binding "$SA" --project "$PROJECT" \
        --member "serviceAccount:$SA" --role roles/iam.serviceAccountTokenCreator --quiet >/dev/null \
        && echo "  granted (or already present)." \
        || echo "  WARNING: could not grant signBlob — /authorize-request will 500 until you add "\
                "roles/iam.serviceAccountTokenCreator for $SA on itself."
    fi
  else
    echo "=== NOTE: GCS store configured but not on the gcloud path — grant the content node's service "\
         "account roles/iam.serviceAccountTokenCreator on ITSELF (signBlob), else /authorize-request 500s "\
         "the first time a remote guest authorizes a read ==="
  fi
fi

cat <<DONE

=== content node provisioned on $HOST ===
  index  127.0.0.1:$INDEX_PORT    media  127.0.0.1:$MS_PORT     (both localhost on the VM)
  content replicated from $DEP/store  ->  copy count +1
  capability key: $CAP_FILE (0600) — record it in the deployment's key custody
NEXT — public TLS surfaces (run ON the VM, after a DNS A record -> the VM's IP):
  sudo DOMAIN=<media-host> UPSTREAM=127.0.0.1:$MS_PORT VHOST=mnem-media bash public-tls.sh
  sudo DOMAIN=<index-host> UPSTREAM=127.0.0.1:$INDEX_PORT VHOST=mnem-index bash public-tls.sh   # index MUST be public for remote guests (capability mint + durable-write PUT)
${INDEX_CLOUD_STORE_REF:+
⚠️ DURABLE-WRITE GATE (cloud mode — do NOT skip; "in production we cannot lose data"): the index SA needs
  roles/storage.objectAdmin on the bucket (create, not just objectViewer) + serviceAccountTokenCreator on
  itself (the signBlob grant above). Then PROVE the write path round-trips (a green /healthz does NOT):
  MNEM_OPERATOR_MNEMONIC=… ops/verify-durable-write.py --index https://<index-host> \\
      --book <a request book you're an actant of> --store-ref $INDEX_CLOUD_STORE_REF
  A non-zero exit means a remote actant's push would silently strand bytes — fix before going live.
}Then refresh the operator status panel — mark the media + index as up via their TLS hosts.
DONE
