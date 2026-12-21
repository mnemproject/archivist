#!/usr/bin/env bash
# Install the mnem-archivist skills so a Claude session can DISCOVER + invoke them: symlink each
# skills/<name> into ~/.claude/skills/. Idempotent — re-run any time (e.g. after a `git pull`).
#
# This installs the WHOLE suite in skills/ — the archivist skills AND the bundled chain skills
# (metarium-chain-operator/-deployment, mnem-chain-acl) + the yettagam skills. They live in THIS repo
# (skills/) — self-contained; re-running re-points every symlink at this repo. See skills/README.md.
#
# `--arann` installs only the arann set (skills/exposure.py ARANN): what someone running their OWN mnem on
# their own machine needs (docs/arann-local-plan.md §4.3), instead of the whole suite.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${CLAUDE_SKILLS_DIR:-$HOME/.claude/skills}"
ONLY=""
case "${1:-}" in
  "") ;;
  --arann)
    command -v python3 >/dev/null || { echo "--arann needs python3 (to read skills/exposure.py)" >&2; exit 1; }
    ONLY="$(python3 "$ROOT/skills/exposure.py" bundle arann)"
    # only ADDS the set: links from an earlier full install stay (remove ~/.claude/skills links yourself
    # for a strictly arann box)
    ;;
  *) echo "usage: $0 [--arann]" >&2; exit 2 ;;
esac
mkdir -p "$DEST"
for skill in "$ROOT"/skills/*/; do
  [ -f "$skill/SKILL.md" ] || continue
  name="$(basename "$skill")"
  # a here-string, not `printf | grep -q`: grep -q exits at the first match, printf then dies of SIGPIPE, and under
  # `set -o pipefail` the pipeline fails (141), so a skill that IS in the set was skipped (~1 run in 150)
  if [ -n "$ONLY" ] && ! grep -Fqx -- "$name" <<< "$ONLY"; then
    continue
  fi
  # A pre-existing REAL dir/file (not a symlink) must be removed first: `ln -sfn src dir/` would create the
  # link INSIDE it, leaving a stale copy shadowing the repo (this is exactly how an installed skill froze at
  # an old version). Guard the rm — never run with an empty DEST/name (no-dangerous-rm).
  if [ -n "$DEST" ] && [ -n "$name" ] && [ -e "$DEST/$name" ] && [ ! -L "$DEST/$name" ]; then
    echo "  replacing stale non-symlink copy at $DEST/$name"
    rm -rf -- "$DEST/$name"
  fi
  ln -sfn "$skill" "$DEST/$name"
  echo "installed  $name -> $DEST/$name"
done
# NOTE: this script used to warn that any installed `mnem-archivist` was a stale OLD master skill and tell
# the operator to `rm` it. That warning outlived its cause. Since #415 `skills/mnem-archivist` is a real,
# current skill (the INTAKE judgement — licence gate + shard choice), listed in skills/README.md and in
# exposure.py's OPERATOR set. The warning had become a false positive that fired on the link this very loop
# had just created, and instructed the operator to delete a live skill — which is why mnem-archivist was the
# one skill left uninstalled. The genuine stale-copy case (a real dir shadowing the repo) is already handled
# by the guard in the loop above, for every skill rather than one by name, and is gated by
# ops/check-skills-installed.py. Do not reintroduce a name-specific warning here.
echo "done. Restart your Claude session if it was already open so it picks up the new skills."
