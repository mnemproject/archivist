#!/usr/bin/env bash
# Prove, from INSIDE a Serverless VPC Access connector, whether a node's port answers.
#
# Chain sleep step 3 (docs/chain-sleep-mode.md §3, skills/mnem-chain-sleep/SKILL.md) closes every write
# path into the node with a firewall DENY that outranks the connector's IMPLICIT allow rule, and then
# says: prove the cut live, never infer it from the rule list. This is that proof. It creates a one-task
# Cloud Run JOB attached to the connector, runs a single TCP connect to <ip>:<port> with a short
# timeout, reads the EXECUTION's recorded result (not its logs), and deletes the job on every exit path.
#
#   probe-connector-cut.sh --project <p> --region <r> --connector <name> --target <ip>:<port>
#                          [--expect open|closed] [--apply]
#
#   --target  an RFC 1918 address (10/8, 172.16/12, 192.168/16) and port. The job egresses with
#             --vpc-egress private-ranges-only, so only those ranges go through the connector; any
#             other address would leave by another path and could time out without touching the cut.
#   --expect  the state the operator expects (default: closed).
#   --apply   actually run the gcloud commands. WITHOUT it this is a dry run: every command is printed
#             and nothing is executed.
#
# BASELINE FIRST. A `closed` reading only proves the cut if the same probe read `open` BEFORE the deny
# rule existed: a stopped VM, a wrong IP or another rule also read `closed`. So sleep step 3 is a pair:
#   1. before `deny-connector-to-node` is created:  --expect open    (must pass)
#   2. after it is created:                         --expect closed  (must pass)
# A wake, after the rule is deleted, wants --expect open.
#
# The probe container (busybox:1.37.0 pinned by digest, pulled through mirror.gcr.io) runs
#     command -v nc || exit 127; s=<now>; nc -z -w 5 <ip> <port> && exit 0
#     elapsed >= 5 s ? exit 7 : exit 8
# exit 0 = the port answered (OPEN). exit 7 = nc failed only after its full -w timeout: nothing came
# back, which is what a firewall DENY (a drop) looks like (CLOSED). exit 8 = nc failed fast: refused
# (a RST came back, so packets get THROUGH: not a cut) or an nc error. Busybox nc prints nothing on
# a timeout, so the container measures the elapsed time instead of reading a message.
#
# Any other outcome — the job could not be created, no execution exists, nc is missing, the container
# crashed, the image did not pull, the task hit its deadline, a count is absent where it decides — is
# NOT a verdict: it is "probe failed to run". `gcloud run jobs execute --wait` itself exits non-zero
# whenever the task fails, which includes the CLOSED case, so its exit status is never read as the answer.
#
# Interrupting (SIGTERM/SIGINT/SIGHUP) kills the local `execute --wait` and deletes the job. It does
# NOT cancel the remote execution; if the delete refuses while that execution runs, the script prints
# the manual delete command.
#
# Exit: 0 = observed state equals --expect
#       1 = observed state differs from --expect (open vs closed)
#       2 = usage error
#       3 = probe failed to run (no verdict)
#       4 = reachable but refused: not a cut, whatever --expect was
#       143 = interrupted; the job is still deleted
set -uo pipefail

# busybox:1.37.0 OCI index (Docker Hub, pushed 2026-10-28), via Google's Docker Hub mirror.
PROBE_IMAGE="mirror.gcr.io/library/busybox@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec"
CONNECT_TIMEOUT_S=5
TASK_TIMEOUT_S=60
OPEN_CODE=0
CLOSED_CODE=7
REFUSED_CODE=8
GCLOUD="${GCLOUD:-gcloud}"

usage() {
  cat >&2 <<'EOF'
usage: probe-connector-cut.sh --project <p> --region <r> --connector <name> --target <ip>:<port>
                              [--expect open|closed] [--apply]
  --target  an RFC 1918 address and port (10/8, 172.16/12, 192.168/16)
  --expect  open or closed (default: closed); run --expect open BEFORE the deny rule exists
  --apply   execute; without it, print every gcloud command and run nothing
EOF
  exit 2
}
die_usage() { echo "probe-connector-cut: $*" >&2; usage; }

PROJECT="" REGION="" CONNECTOR="" TARGET="" EXPECT="closed" APPLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --project)   [ $# -ge 2 ] || die_usage "--project needs a value"; PROJECT="$2"; shift 2 ;;
    --region)    [ $# -ge 2 ] || die_usage "--region needs a value"; REGION="$2"; shift 2 ;;
    --connector) [ $# -ge 2 ] || die_usage "--connector needs a value"; CONNECTOR="$2"; shift 2 ;;
    --target)    [ $# -ge 2 ] || die_usage "--target needs a value"; TARGET="$2"; shift 2 ;;
    --expect)    [ $# -ge 2 ] || die_usage "--expect needs a value"; EXPECT="$2"; shift 2 ;;
    --apply)     APPLY=1; shift ;;
    -h|--help)   usage ;;
    *)           die_usage "unknown argument: $1" ;;
  esac
done

[ -n "$PROJECT" ]   || die_usage "--project is required"
[ -n "$REGION" ]    || die_usage "--region is required"
[ -n "$CONNECTOR" ] || die_usage "--connector is required"
[ -n "$TARGET" ]    || die_usage "--target is required"
case "$EXPECT" in open|closed) ;; *) die_usage "--expect must be open or closed (got: $EXPECT)" ;; esac
# Decimal octets without leading zeros (nc would read 010 as octal), then range-checked.
OCT='(0|[1-9][0-9]{0,2})'
if ! printf '%s' "$TARGET" | grep -qE "^$OCT(\\.$OCT){3}:[1-9][0-9]{0,4}\$"; then
  die_usage "--target must be <ipv4>:<port> (got: $TARGET)"
fi
TARGET_IP="${TARGET%:*}"
TARGET_PORT="${TARGET##*:}"
IFS=. read -r O1 O2 O3 O4 <<<"$TARGET_IP"
for o in "$O1" "$O2" "$O3" "$O4"; do
  [ "$o" -le 255 ] || die_usage "--target octet out of range (got: $TARGET_IP)"
done
[ "$TARGET_PORT" -le 65535 ] || die_usage "--target port out of range (got: $TARGET_PORT)"
if ! { [ "$O1" -eq 10 ] || { [ "$O1" -eq 172 ] && [ "$O2" -ge 16 ] && [ "$O2" -le 31 ]; } \
       || { [ "$O1" -eq 192 ] && [ "$O2" -eq 168 ]; }; }; then
  die_usage "--target $TARGET_IP is not RFC 1918 (10/8, 172.16/12, 192.168/16): with --vpc-egress private-ranges-only it would not go through the connector, so a timeout would prove nothing about the cut"
fi

JOB="probe-connector-cut-$(date +%s)-$$"
LOC=(--project "$PROJECT" --region "$REGION")
# No commas in the script: gcloud splits --args on commas. --args=... (one token): the value starts
# with "-c", which a separate token would make argparse read as a flag. "$0" "$1" = ip, port.
PROBE_SCRIPT="command -v nc >/dev/null || exit 127; s=\$(date +%s); nc -z -w $CONNECT_TIMEOUT_S \"\$0\" \"\$1\" && exit $OPEN_CODE; e=\$(( \$(date +%s) - s )); [ \"\$e\" -ge $CONNECT_TIMEOUT_S ] && exit $CLOSED_CODE; exit $REFUSED_CODE"

CREATE_CMD=("$GCLOUD" run jobs create "$JOB" "${LOC[@]}"
  --image "$PROBE_IMAGE"
  --command=sh
  --args="-c,$PROBE_SCRIPT,$TARGET_IP,$TARGET_PORT"
  --vpc-connector "$CONNECTOR"
  --vpc-egress private-ranges-only
  --tasks 1
  --max-retries 0
  --task-timeout "$TASK_TIMEOUT_S"
  --quiet)
EXECUTE_CMD=("$GCLOUD" run jobs execute "$JOB" "${LOC[@]}" --wait --quiet)
LIST_CMD=("$GCLOUD" run jobs executions list --job "$JOB" "${LOC[@]}" --limit 1 --format 'value(metadata.name)')
# An explicit separator: with the default (tab) `read` collapses an empty leading field, and the API
# omits a zero count, so a failed execution prints ':1' and must read as succeeded='' failed='1'.
DESCRIBE_FMT='value[separator=":"](status.succeededCount,status.failedCount)'
TASKS_FMT='value(status.lastAttemptResult.exitCode)'
DELETE_CMD=("$GCLOUD" run jobs delete "$JOB" "${LOC[@]}" --quiet)

BASELINE_NOTE="a closed reading proves the cut only if an --expect open run on the same target passed BEFORE the deny rule was created"

show() { printf '+'; printf ' %q' "$@"; printf '\n'; }

if [ "$APPLY" -ne 1 ]; then
  echo "probe-connector-cut: DRY RUN (pass --apply to execute). Would run:"
  show "${CREATE_CMD[@]}"
  show "${EXECUTE_CMD[@]}"
  show "${LIST_CMD[@]}"
  show "$GCLOUD" run jobs executions describe '<EXECUTION>' "${LOC[@]}" --format "$DESCRIBE_FMT"
  show "$GCLOUD" run jobs executions tasks list --execution '<EXECUTION>' "${LOC[@]}" --format "$TASKS_FMT"
  show "${DELETE_CMD[@]}"
  echo "probe-connector-cut: expect $EXPECT on $TARGET from inside connector $CONNECTOR; nothing was executed."
  echo "probe-connector-cut: note: $BASELINE_NOTE."
  exit 0
fi

# ---- apply ----------------------------------------------------------------------------------------
TMP="$(mktemp -d "${TMPDIR:-/tmp}/probe-connector-cut.XXXXXX")"
CREATED=0
CHILD=""
CLEANED=0

cleanup() {
  [ "$CLEANED" -eq 1 ] && return
  CLEANED=1
  if [ -n "$CHILD" ]; then kill "$CHILD" 2>/dev/null; wait "$CHILD" 2>/dev/null; CHILD=""; fi
  if [ "$CREATED" -eq 1 ]; then
    show "${DELETE_CMD[@]}" >&2
    if ! "${DELETE_CMD[@]}" >"$TMP/delete.out" 2>&1; then
      echo "probe-connector-cut: WARNING: could not delete job $JOB; delete it by hand:" >&2
      show "${DELETE_CMD[@]}" >&2
      sed 's/^/  /' "$TMP/delete.out" >&2
    fi
  fi
  rm -rf "$TMP"
}
on_signal() {
  echo "probe-connector-cut: interrupted; deleting the probe job (a running remote execution is NOT cancelled)" >&2
  cleanup
  exit 143
}
trap cleanup EXIT
trap on_signal TERM INT HUP

# Run a gcloud command in the background and wait on it, so a SIGTERM reaches the trap at once
# instead of after a long `execute --wait`. Output goes to $TMP/<name>.out; returns the command's rc.
run() {
  local name="$1"; shift
  show "$@" >&2
  "$@" >"$TMP/$name.out" 2>"$TMP/$name.err" &
  CHILD=$!
  wait "$CHILD"
  local rc=$?
  CHILD=""
  return $rc
}

failed_to_run() {
  echo "VERDICT: probe failed to run ($*): no verdict on $TARGET from connector $CONNECTOR (expected $EXPECT)"
  exit 3
}
dump() { [ -s "$TMP/$1.err" ] && sed 's/^/  /' "$TMP/$1.err" >&2; }

CREATED=1  # set before create: a create that fails part-way may still leave the job behind
if ! run create "${CREATE_CMD[@]}"; then
  dump create
  failed_to_run "job create failed"
fi

run execute "${EXECUTE_CMD[@]}"
EXEC_RC=$?
[ "$EXEC_RC" -ne 0 ] && dump execute  # expected when the port is closed; the execution record decides

if ! run list "${LIST_CMD[@]}"; then
  dump list
  failed_to_run "could not list executions (execute rc=$EXEC_RC)"
fi
EXECUTION="$(head -n1 "$TMP/list.out" | tr -d '[:space:]')"
[ -n "$EXECUTION" ] || failed_to_run "no execution was created (execute rc=$EXEC_RC)"

if ! run describe "$GCLOUD" run jobs executions describe "$EXECUTION" "${LOC[@]}" --format "$DESCRIBE_FMT"; then
  dump describe
  failed_to_run "could not read execution $EXECUTION"
fi
LINE="$(head -n1 "$TMP/describe.out" | tr -d '[:space:]')"
case "$LINE" in *:*) ;; *) failed_to_run "unreadable execution counts for $EXECUTION: '$LINE'" ;; esac
IFS=: read -r SUCCEEDED FAILED <<<"$LINE"
# An absent count is UNKNOWN. With --tasks 1 the other count settles it: succeeded=1 means failed is 0
# and failed=1 means succeeded is 0. Anything else (both absent, both 1, other values) is no verdict.
zero_or_absent() { [ -z "$1" ] || [ "$1" = 0 ]; }

if ! run tasks "$GCLOUD" run jobs executions tasks list --execution "$EXECUTION" "${LOC[@]}" --format "$TASKS_FMT"; then
  dump tasks
  failed_to_run "could not read the task result of execution $EXECUTION"
fi
# The API omits exitCode 0, so a successful task prints an empty line.
EXIT_CODE="$(head -n1 "$TMP/tasks.out" | tr -d '[:space:]')"

SHAPE="succeeded=${SUCCEEDED:-absent} failed=${FAILED:-absent} task exit=${EXIT_CODE:-absent}"
if [ "$SUCCEEDED" = 1 ] && zero_or_absent "$FAILED" && zero_or_absent "$EXIT_CODE"; then
  OBSERVED=open
elif [ "$FAILED" = 1 ] && zero_or_absent "$SUCCEEDED" && [ "$EXIT_CODE" = "$CLOSED_CODE" ]; then
  OBSERVED=closed
elif [ "$FAILED" = 1 ] && zero_or_absent "$SUCCEEDED" && [ "$EXIT_CODE" = "$REFUSED_CODE" ]; then
  echo "VERDICT: reachable but refused (not a cut): $TARGET failed fast from inside connector $CONNECTOR, so packets got through (or nc errored); expected $EXPECT (execution $EXECUTION)"
  exit 4
else
  failed_to_run "execution $EXECUTION $SHAPE"
fi

if [ "$OBSERVED" = open ]; then
  DESC="$TARGET answered from inside connector $CONNECTOR"
else
  DESC="$TARGET gave no answer within ${CONNECT_TIMEOUT_S}s from inside connector $CONNECTOR"
fi
if [ "$OBSERVED" = "$EXPECT" ]; then
  echo "VERDICT: $OBSERVED, as expected: $DESC (execution $EXECUTION)"
  [ "$OBSERVED" = closed ] && echo "note: $BASELINE_NOTE."
  exit 0
fi
echo "VERDICT: $OBSERVED, expected $EXPECT: $DESC (execution $EXECUTION)"
exit 1
