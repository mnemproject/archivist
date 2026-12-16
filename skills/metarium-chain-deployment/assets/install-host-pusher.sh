#!/bin/bash
# install-host-pusher.sh — prepare an ARCHIVE NODE to push its block ranges into the host chain's data book
# (docs/chain-sleep-mode.md §2; mnem-chain-sleep setup step 4, "the node-side second sink").
#
# Run BY THE OPERATOR, FROM THEIR OWN MACHINE, inside an archivist checkout. DRY RUN by default: it builds
# and checks everything locally, prints the plan, and touches nothing remote. `--apply` installs;
# `--grant` grants the VM's service account read on the ONE secret, but ONLY once the node's metadata guard
# has been in place for GRANT_WAIT (1 h 5 min): a token the node user took before the guard stays valid for up
# to an hour, and must expire before that token can read anything. So: `--apply` now, `--grant` an hour later.
#
#   install-host-pusher.sh --project <tenant project> --zone <zone> --vm <archive node VM> \
#       --commit <archivist commit> --secret node-host-key \
#       --deployment <host deployment> --seat-address <node seat ss58> \
#       --book <host data book uuid> --channel <its channel> [--apply] [--grant]
#
# WHAT IT DOES
#   1. `git archive` of ONE archivist commit (ops/, services/, and this directory's pusher files AT THAT
#      COMMIT — one snapshot, never a mix of versions), then the IMPORT CLOSURE of ops/chain-book.py and the
#      vault materialiser (host-pusher-closure.py: module- and function-level imports, sibling scripts loaded
#      by file name, bundled data). A needed module missing from the tree, or a third-party import with no
#      pinned requirement, REFUSES — nothing is shipped that would die on its first real push.
#   2. --apply: copies that subset to the node over IAP (`gcloud compute scp --tunnel-through-iap`) and, on
#      the node, runs the commit's host-pusher-node-install.sh as root. It installs into ONE ROOT-OWNED tree,
#      /opt/mnem-host-push (root:root, dirs 0755, files 0644/0755): archivist/<commit> with a venv holding
#      only the closure's third-party requirements, the wrapper host-push, its non-secret host-push.conf, and
#      backup-blocks.sh (the root cron's script). NOT under /opt/mnem: that is `mnem:mnem` (node.sh), so the
#      chain-node user could replace anything root ran from there. The node side REFUSES to install over a
#      tree, or under a directory, that any user but root can write (it checks owners and modes of every
#      directory from / down and every entry in the tree, before and after installing).
#   3. prints the cron line (root's cron runs /opt/mnem-host-push/backup-blocks.sh with
#      HOST_BOOK_PUSH=/opt/mnem-host-push/host-push, all root-owned) and the ONE IAM binding the VM's service
#      account needs (roles/secretmanager.secretAccessor on the ONE secret, never project-wide) — run only
#      with --grant, an hour after --apply. Both first read the secret project's IAM policy (read-only) and refuse while
#      the VM's service account holds secretAccessor (or secretmanager.admin / owner) on the whole project.
#
# THE SECRET. /opt/mnem-host-push/host-push reads it at EACH run, with the VM service account's metadata token (the
# route backup-blocks.sh already uses for GCS; no gcloud on the node), into a private tmpfs dir it removes
# on every exit path. The secret is a `mnem-node-seat/1` bundle made on the operator's machine by
# ops/node-seat-bundle.py (printed below); a bare mnemonic is refused at the first run.
#
# NOTHING here creates, reads or writes the secret's VALUE, changes the VM, its scopes or its firewall, or
# edits the cron. Re-installing the cron is a deployment step, on the custodian's word.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ASSETS_REL="skills/metarium-chain-deployment/assets"
PROJECT="" ZONE="" VM="" COMMIT="" SECRET="" SECRET_PROJECT="" DEPLOYMENT="" SEAT="" BOOK="" CHANNEL=""
ARCHIVIST="" PYTHON="${PYTHON:-python3}" TMP_ROOT="/dev/shm" SA="" APPLY=0 GRANT=0
GRANT_WAIT=3900   # s: the 1 h lifetime of a metadata token, plus 5 min for clock skew
GCLOUD="${GCLOUD:-gcloud}"

die(){ echo "REFUSED: $*" >&2; exit 2; }
usage(){ sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --project) PROJECT="${2:-}"; shift 2 ;;
    --zone) ZONE="${2:-}"; shift 2 ;;
    --vm) VM="${2:-}"; shift 2 ;;
    --commit) COMMIT="${2:-}"; shift 2 ;;
    --secret) SECRET="${2:-}"; shift 2 ;;
    --secret-project) SECRET_PROJECT="${2:-}"; shift 2 ;;
    --deployment) DEPLOYMENT="${2:-}"; shift 2 ;;
    --seat-address) SEAT="${2:-}"; shift 2 ;;
    --book) BOOK="${2:-}"; shift 2 ;;
    --channel) CHANNEL="${2:-}"; shift 2 ;;
    --archivist) ARCHIVIST="${2:-}"; shift 2 ;;
    --python) PYTHON="${2:-}"; shift 2 ;;
    --tmp-root) TMP_ROOT="${2:-}"; shift 2 ;;
    --service-account) SA="${2:-}"; shift 2 ;;
    --apply) APPLY=1; shift ;;
    --grant) GRANT=1; shift ;;
    -h|--help) usage 0 ;;
    *) echo "unknown argument: $1" >&2; usage 2 ;;
  esac
done
SECRET_PROJECT="${SECRET_PROJECT:-$PROJECT}"

# ── every input checked against its own pattern (they end up in a remote command and a config file) ────
[[ "$PROJECT" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "--project is not a GCP project id"
[[ "$SECRET_PROJECT" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "--secret-project is not a GCP project id"
[[ "$ZONE" =~ ^[a-z]+-[a-z]+[0-9]+-[a-z]$ ]] || die "--zone is not a GCE zone (e.g. us-central1-a)"
[[ "$VM" =~ ^[a-z]([-a-z0-9]{0,61}[a-z0-9])?$ ]] || die "--vm is not a GCE instance name"
[[ "$SECRET" =~ ^[A-Za-z0-9_-]{1,255}$ ]] || die "--secret is not a Secret Manager secret name"
[[ "$DEPLOYMENT" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || die "--deployment is not a deployment name"
[[ "$SEAT" =~ ^[1-9A-HJ-NP-Za-km-z]{46,48}$ ]] || die "--seat-address is not an ss58 address (the node seat's FULL address)"
[[ "$BOOK" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || die "--book is not a book uuid"
[[ "$CHANNEL" =~ ^[0-9]{1,10}$ ]] || die "--channel is not a channel number"
[[ "$TMP_ROOT" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "--tmp-root is not an absolute path"
[ -n "$COMMIT" ] || die "--commit is required (the archivist commit to pin on the node)"
[ -z "$SA" ] || [[ "$SA" =~ ^[a-z0-9-]+@[a-z0-9.-]+\.gserviceaccount\.com$ ]] || die "--service-account is not a service account email"

ARCHIVIST="${ARCHIVIST:-$(cd "$HERE/../../.." && pwd)}"
git -C "$ARCHIVIST" rev-parse --git-dir >/dev/null 2>&1 || die "$ARCHIVIST is not an archivist git checkout (--archivist)"
SHA="$(git -C "$ARCHIVIST" rev-parse --verify --quiet "${COMMIT}^{commit}")" || die "$COMMIT is not a commit in $ARCHIVIST"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || die "could not resolve $COMMIT to a full commit id"
PUSHER_ROOT="/opt/mnem-host-push"         # root:root; see host-pusher-node-install.sh
DEST="$PUSHER_ROOT/archivist/$SHA"

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/host-pusher.XXXXXXXX")"
trap 'rm -rf -- "$STAGE"' EXIT
mkdir -p "$STAGE/tree" "$STAGE/ship" "$STAGE/upload"

# ── 1. one snapshot: the commit's ops/, services/ and its pusher assets ──────────────────────────────
git -C "$ARCHIVIST" archive --format=tar "$SHA" ops services "$ASSETS_REL" | tar -x -C "$STAGE/tree" \
  || die "git archive of $SHA failed"
for f in host-push.sh host-push-vault.py host-pusher-closure.py host-pusher-node-install.sh backup-blocks.sh metadata-guard.sh; do
  [ -f "$STAGE/tree/$ASSETS_REL/$f" ] || die "commit $SHA has no $ASSETS_REL/$f — pin a commit that carries the root-owned host pusher"
done
cp "$STAGE/tree/$ASSETS_REL/host-push-vault.py" "$STAGE/tree/host-push-vault.py"

"$PYTHON" -I "$STAGE/tree/$ASSETS_REL/host-pusher-closure.py" "$STAGE/tree" --also host-push-vault.py \
  --manifest "$STAGE/closure.json" || die "the import closure at $SHA is not shippable (above); nothing was copied"

# the subset: closure modules + bundled data + the materialiser; requirements = the closure's third party
"$PYTHON" -I - "$STAGE/closure.json" "$STAGE/files.txt" "$STAGE/ship/requirements.txt" "$SHA" "$STAGE/ship/MANIFEST.json" <<'EOF'
import json, sys
m = json.load(open(sys.argv[1]))
files = sorted(set(m["modules"]) | set(m["data"]))
open(sys.argv[2], "w").write("\n".join(files) + "\n")
# mnem-core is installed from the shipped hash-pinned wheelhouse (ship/_wheels), not by name from an index
open(sys.argv[3], "w").write("\n".join(sorted(r for r in set(m["third_party"].values()) if not r.startswith("mnem-core"))) + "\n")
json.dump({"format": "mnem-host-pusher/1", "commit": sys.argv[4], "closure": m}, open(sys.argv[5], "w"),
          indent=2, sort_keys=True)
EOF
tar -C "$STAGE/tree" -cf "$STAGE/ship/tree.tar" -T "$STAGE/files.txt"
[ -f "$STAGE/tree/services/_wheels/mnem-core.txt" ] || die "services/_wheels/mnem-core.txt is not in the tree at $SHA: the shipped content modules need the pinned mnem-core"
cp -R "$STAGE/tree/services/_wheels" "$STAGE/ship/_wheels"
NMOD="$("$PYTHON" -I -c 'import json,sys; m=json.load(open(sys.argv[1])); print(len(m["modules"]), len(m["data"]))' "$STAGE/closure.json")"

cp "$STAGE/tree/$ASSETS_REL/host-push.sh" "$STAGE/upload/host-push"
cat > "$STAGE/upload/host-push.conf" <<EOF
# /opt/mnem-host-push/host-push.conf — written by install-host-pusher.sh; NON-SECRET (the secret is read per run).
ARCHIVIST=$DEST
SECRET_PROJECT=$SECRET_PROJECT
SECRET_NAME=$SECRET
DEPLOYMENT=$DEPLOYMENT
SEAT_ADDRESS=$SEAT
BOOK=$BOOK
CHANNEL=$CHANNEL
TMP_ROOT=$TMP_ROOT
NODE_USER=mnem
EOF
mv "$STAGE/ship" "$STAGE/upload/ship"

# the node side (run as root over IAP ssh with the commit as its only argument) and the root cron's script,
# both from the same snapshot
cp "$STAGE/tree/$ASSETS_REL/host-pusher-node-install.sh" "$STAGE/upload/node-install.sh"
cp "$STAGE/tree/$ASSETS_REL/backup-blocks.sh" "$STAGE/upload/backup-blocks.sh"
cp "$STAGE/tree/$ASSETS_REL/metadata-guard.sh" "$STAGE/upload/metadata-guard.sh"
tar -C "$STAGE/upload" -cf "$STAGE/host-pusher-$SHA.tar" .

GRANT_CMD="$GCLOUD secrets add-iam-policy-binding $SECRET --project $SECRET_PROJECT --member=serviceAccount:${SA:-<the VM service account>} --role=roles/secretmanager.secretAccessor"
ANALYZE_CMD="$GCLOUD asset analyze-iam-policy --organization=<org id> --identity=serviceAccount:${SA:-<the VM service account>} --permissions=secretmanager.versions.access --expand-groups"
CRON_LINE="0 3 * * 0 umask 077; MNEM_BUCKET=$PROJECT-artifacts HOST_BOOK_PUSH=$PUSHER_ROOT/host-push $PUSHER_ROOT/backup-blocks.sh >> /var/log/mnem-backup.log 2>&1"

cat <<EOF
=== host pusher plan $([ "$APPLY" = 1 ] && echo "(APPLY)" || echo "(DRY RUN)") ===
node:        $VM  (project $PROJECT, zone $ZONE), over IAP
archivist:   $SHA  ->  $DEST
closure:     $(echo "$NMOD" | cut -d' ' -f1) module(s) + $(echo "$NMOD" | cut -d' ' -f2) data file(s) + host-push-vault.py
venv deps:   $(tr '\n' ' ' < "$STAGE/upload/ship/requirements.txt")
wrapper:     $PUSHER_ROOT/host-push   (config $PUSHER_ROOT/host-push.conf, non-secret)
owner:       root:root for everything under $PUSHER_ROOT; the node side refuses a tree the node user can write
guard:       mnem-metadata-guard.service rejects the node user (mnem) at the metadata server; the install and
             every push PROVE mnem cannot get a token, and refuse if it can. Other uids still can: the
             archive node must run no other workloads
secret:      $SECRET in $SECRET_PROJECT, read at each run into a 0700 dir under $TMP_ROOT, removed on exit
pushes as:   $SEAT on $DEPLOYMENT -> book $BOOK (channel $CHANNEL)

1) the secret's value — a mnem-node-seat/1 bundle, made on THIS machine from your vault (not run here):
   $ARCHIVIST/ops/node-seat-bundle.py --deployment $DEPLOYMENT --identity $SEAT --book $BOOK |
     $GCLOUD secrets versions add $SECRET --project $SECRET_PROJECT --data-file=-

2) IAM — the VM's service account needs roles/secretmanager.secretAccessor on THIS ONE secret, nothing wider.
   The pusher reads exactly one secret: $SECRET (project $SECRET_PROJECT). Grant it on that secret only:
   $GRANT_CMD
   NEVER at project level (gcloud projects add-iam-policy-binding … secretAccessor): that lets every workload on
   the VM read EVERY secret in the project. --apply reads the project's IAM policy (read-only) and refuses while
   the VM's service account holds secretAccessor, secretmanager.admin or owner project-wide.
   That check sees ONLY direct bindings in $SECRET_PROJECT's own policy: NOT a group the account is in, NOT
   folder/organization inheritance, NOT a custom role that carries secretmanager.versions.access, and it
   ignores IAM conditions. To see every path, run this yourself (read-only; Cloud Asset API):
   $ANALYZE_CMD
   (use --project=$SECRET_PROJECT instead of --organization when the project has no organization)
   (the VM also needs the cloud-platform access scope for Secret Manager; --apply checks it and refuses if absent)
   WHEN: only after the node's metadata guard has been in place for 1 h 5 min (a token the node user took
   before it stays valid up to 1 h). --grant reads the guard's install time from the node
   ($PUSHER_ROOT/guard-installed-at) and refuses until then: run --apply first, --grant an hour later.
   Before granting, --grant also has the node re-prove the guard now (host-push --prove-guard over IAP), and
   refuses while the account has a user-managed key or holds roles/editor, roles/owner,
   roles/iam.serviceAccountKeyAdmin or roles/iam.serviceAccountTokenCreator on itself or the project (read-only
   checks; it prints each remedy and never changes IAM beyond this one per-secret grant).

3) root's cron line (re-installing the cron is a deployment step, on the custodian's word). It must name ONLY
   files under $PUSHER_ROOT; never /opt/mnem/backup-blocks.sh, which the node user owns:
   $CRON_LINE
EOF

if [ "$APPLY" != 1 ] && [ "$GRANT" != 1 ]; then
  echo
  echo "DRY RUN: nothing copied, nothing installed, no IAM changed. Re-run with --apply, then --grant (step 2) an hour later."
  exit 0
fi

# ── 2. apply: read the VM's service account + scopes first, refuse before changing anything ─────────────
DESC="$("$GCLOUD" compute instances describe "$VM" --project "$PROJECT" --zone "$ZONE" --format=json)" \
  || die "could not describe $VM in $PROJECT/$ZONE"
read -r VM_SA HAS_SCOPE < <(printf '%s' "$DESC" | "$PYTHON" -I -c '
import json, sys
sas = json.load(sys.stdin).get("serviceAccounts") or []
sa = sas[0] if len(sas) == 1 else {}
print(sa.get("email") or "-", int("https://www.googleapis.com/auth/cloud-platform" in (sa.get("scopes") or [])))')
[ "$VM_SA" != "-" ] || die "$VM has no (or more than one) service account; the pusher reads the secret as the VM's one SA"
[ -z "$SA" ] || [ "$SA" = "$VM_SA" ] || die "--service-account $SA is not $VM's service account ($VM_SA)"
[ "$HAS_SCOPE" = 1 ] || die "$VM's service account lacks the cloud-platform access scope, so it cannot reach Secret Manager. Changing scopes needs the VM stopped — that is the operator's call, not this script's"
SA="$VM_SA"

# no project-wide secret access: a project-level secretAccessor (or a role that includes it) would let anything
# on the VM read every secret in the project, not just this one. READ-ONLY; removing a binding is the operator's.
POLICY="$("$GCLOUD" projects get-iam-policy "$SECRET_PROJECT" --format=json)" \
  || die "could not read the IAM policy of $SECRET_PROJECT (needed to check that $SA has no project-wide secret access)"
WIDE="$(printf '%s' "$POLICY" | "$PYTHON" -I -c '
import json, sys
member = "serviceAccount:" + sys.argv[1]
wide = {"roles/secretmanager.secretAccessor", "roles/secretmanager.admin", "roles/owner"}
try:
    bindings = json.load(sys.stdin).get("bindings") or []
except ValueError:
    sys.exit("the IAM policy is not JSON")
print(" ".join(sorted({b.get("role") for b in bindings if b.get("role") in wide and member in (b.get("members") or [])})))' "$SA")" \
  || die "could not parse the IAM policy of $SECRET_PROJECT"
if [ -n "$WIDE" ]; then
  echo "REFUSED: $SA holds $WIDE on the WHOLE project $SECRET_PROJECT, so every workload on $VM can read every" >&2
  echo "secret there, the seat's keys included. Remove the project-level binding (the operator's call), e.g.:" >&2
  for r in $WIDE; do
    echo "   $GCLOUD projects remove-iam-policy-binding $SECRET_PROJECT --member=serviceAccount:$SA --role=$r" >&2
  done
  echo "and grant per secret instead (step 2 above). Nothing was copied or changed." >&2
  exit 2
fi
GRANT_CMD="$GCLOUD secrets add-iam-policy-binding $SECRET --project $SECRET_PROJECT --member=serviceAccount:$SA --role=roles/secretmanager.secretAccessor"
ANALYZE_CMD="$GCLOUD asset analyze-iam-policy --organization=<org id> --identity=serviceAccount:$SA --permissions=secretmanager.versions.access --expand-groups"
echo "no DIRECT project-level secret access for $SA in $SECRET_PROJECT. Groups, folder/org inheritance, custom"
echo "roles and conditions are NOT covered by that check; confirm with (read-only, not run here):"
echo "   $ANALYZE_CMD"

if [ "$APPLY" = 1 ]; then
  REMOTE_TAR="host-pusher-$SHA.tar"
  "$GCLOUD" compute scp --tunnel-through-iap --project "$PROJECT" --zone "$ZONE" \
    "$STAGE/host-pusher-$SHA.tar" "$VM:$REMOTE_TAR"
  "$GCLOUD" compute ssh "$VM" --tunnel-through-iap --project "$PROJECT" --zone "$ZONE" --command \
    "set -e; d=\$(mktemp -d); tar -x -C \"\$d\" -f ~/$REMOTE_TAR; sudo bash \"\$d/node-install.sh\" $SHA; rm -rf \"\$d\" ~/$REMOTE_TAR"
  echo "installed. Root's cron line (on the custodian's word):  $CRON_LINE"
fi

if [ "$GRANT" != 1 ]; then
  echo "IAM NOT changed. One hour or more after this install, grant it with --grant, which runs:"
  echo "   $GRANT_CMD"
  exit 0
fi
# ── the grant: only once the guard has been in place longer than a metadata token lives ────────────────
STAMP_RAW="$("$GCLOUD" compute ssh "$VM" --tunnel-through-iap --project "$PROJECT" --zone "$ZONE" --command \
  "cat $PUSHER_ROOT/guard-installed-at")" || STAMP_RAW=""
STAMP="$(printf '%s\n' "$STAMP_RAW" | tr -d '\r' | grep -E '^[0-9]{9,11}$' | tail -n 1 || true)"
[ -n "$STAMP" ] || die "could not read $PUSHER_ROOT/guard-installed-at on $VM: is the guard installed (--apply)? IAM NOT changed"
NOW="$(date +%s)"
if [ $((NOW - STAMP)) -lt "$GRANT_WAIT" ]; then
  echo "IAM NOT changed: the metadata guard on $VM went in $(( (NOW - STAMP) / 60 )) min ago. A token the node user" >&2
  echo "took before it is valid for up to an hour; grant at or after epoch $((STAMP + GRANT_WAIT)) by re-running with --grant" >&2
  echo "(without --apply)." >&2
  exit 3
fi

# ── the guard must hold NOW: the node re-runs its own proof (host-push --prove-guard, as root) ─────────────
PROOF_RC=0
PROOF="$("$GCLOUD" compute ssh "$VM" --tunnel-through-iap --project "$PROJECT" --zone "$ZONE" --command \
  "sudo $PUSHER_ROOT/host-push --prove-guard" 2>&1)" || PROOF_RC=$?
if [ "$PROOF_RC" != 0 ] || [[ "$PROOF" != *"host-push: guard proved:"* ]]; then
  echo "REFUSED: $VM could not prove now that the node user is kept off the metadata server:" >&2
  printf '%s\n' "$PROOF" | sed 's/^/   /' | tail -n 20 >&2
  echo "Re-install the guard (--apply), and grant once it is proved and has held for an hour. IAM NOT changed." >&2
  exit 2
fi
echo "the node proved its metadata guard again just now"

# ── nothing else may mint this account's credentials: no user-managed keys, no key/token/editor roles ────
# READ-ONLY; every remedy is printed for the operator. A user-managed key, or a principal (the account
# itself included) that may create keys or tokens for it, reads the secret without the metadata server at all.
KEYS="$("$GCLOUD" iam service-accounts keys list --iam-account="$SA" --managed-by=user --format=json)" \
  || die "could not list $SA's keys (read-only). IAM NOT changed"
KEY_IDS="$(printf '%s' "$KEYS" | "$PYTHON" -I -c '
import json, sys
try:
    keys = json.load(sys.stdin) or []
except ValueError:
    sys.exit("the key list is not JSON")
print(" ".join(k.get("name", "?").rsplit("/", 1)[-1] for k in keys))')" || die "could not parse $SA's key list"
DANGER_ROLES="roles/editor roles/owner roles/iam.serviceAccountKeyAdmin roles/iam.serviceAccountTokenCreator"
risky_bindings(){ # risky_bindings <member> → "role" lines from a policy on stdin that give <member> a DANGER role
  "$PYTHON" -I -c '
import json, sys
member, roles = sys.argv[1], set(sys.argv[2].split())
try:
    bindings = json.load(sys.stdin).get("bindings") or []
except ValueError:
    sys.exit("the IAM policy is not JSON")
for b in bindings:
    if b.get("role") in roles and member in (b.get("members") or []):
        print(b["role"])' "$1" "$DANGER_ROLES"
}
FINDINGS=()
for k in $KEY_IDS; do
  FINDINGS+=("user-managed key $k: $GCLOUD iam service-accounts keys delete $k --iam-account=$SA")
done
SA_POLICY="$("$GCLOUD" iam service-accounts get-iam-policy "$SA" --format=json)" \
  || die "could not read $SA's own IAM policy (read-only). IAM NOT changed"
for r in $(printf '%s' "$SA_POLICY" | risky_bindings "serviceAccount:$SA") ; do
  FINDINGS+=("$r on itself: $GCLOUD iam service-accounts remove-iam-policy-binding $SA --member=serviceAccount:$SA --role=$r")
done
for proj in $(printf '%s\n' "$PROJECT" "$SECRET_PROJECT" | sort -u); do
  P_POLICY="$("$GCLOUD" projects get-iam-policy "$proj" --format=json)" \
    || die "could not read the IAM policy of $proj (read-only). IAM NOT changed"
  for r in $(printf '%s' "$P_POLICY" | risky_bindings "serviceAccount:$SA"); do
    FINDINGS+=("$r on project $proj: $GCLOUD projects remove-iam-policy-binding $proj --member=serviceAccount:$SA --role=$r")
  done
done
if [ "${#FINDINGS[@]}" -gt 0 ]; then
  echo "REFUSED: $SA can have credentials minted outside the metadata server, so the seat's secret would not be" >&2
  echo "the node's alone. Fix each (the operator's call; nothing here changes IAM), or give the VM a dedicated" >&2
  echo "service account with none of these:" >&2
  for f in "${FINDINGS[@]}"; do echo "   $f" >&2; done
  echo "IAM NOT changed." >&2
  exit 2
fi

"$GCLOUD" secrets add-iam-policy-binding "$SECRET" --project "$SECRET_PROJECT" \
  --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor >/dev/null
echo "granted roles/secretmanager.secretAccessor on $SECRET to $SA (the guard has held for $(( (NOW - STAMP) / 60 )) min)"
