#!/usr/bin/env bash
# Self-update the operator suite: pull the latest mnem-archivist from GitHub, then re-point the skill
# symlinks. Run this FIRST, before operating, so any machine picks up the newest folded skills + ops.
#
# The installed skills are symlinks into this repo's skills/ (see install-skills.sh), so a `git pull`
# refreshes their CONTENT automatically; re-running install-skills.sh additionally catches any NEWLY
# ADDED skills. Safe + idempotent: fast-forward only — if the tree is dirty or the branch has diverged
# it WARNS and keeps the current checkout rather than clobbering local work.
#
#   usage: ops/self-update.sh                 (pull the current branch's upstream)
#          REMOTE=origin BRANCH=main ops/self-update.sh   (force a specific remote/branch)
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || { echo "ERROR: cannot cd to repo root $ROOT" >&2; exit 1; }

# A RELEASE install (from a get.mnem.com link) has no .git and carries VERSION.json: there is nothing to
# pull. Updates come through mnem-update, which checks the chain and installs only after the operator's yes
# (docs/code-distribution-build-plan.md D4). A git checkout keeps pulling below.
if [ ! -e "$ROOT/.git" ] && [ -f "$ROOT/VERSION.json" ]; then
  echo "this mnem-archivist is a release install; updates come through mnem-update, not git"
  if [ -x "$ROOT/services/index/.venv/bin/python" ]; then
    exec "$ROOT/services/index/.venv/bin/python" "$ROOT/ops/mnem-update.py" check
  fi
  exec "$ROOT/ops/mnem-update.py" check
fi

REMOTE="${REMOTE:-origin}"

# Refuse to touch a dirty tree — local edits must not be silently discarded.
if [ -n "$(git status --porcelain 2>/dev/null)" ]; then
  echo "WARNING: working tree has uncommitted changes — skipping pull to avoid clobbering them."
  echo "  Commit or stash, then re-run ops/self-update.sh. Continuing with the CURRENT checkout."
else
  branch="${BRANCH:-$(git rev-parse --abbrev-ref HEAD 2>/dev/null)}"
  echo "fetching $REMOTE …"
  if git fetch "$REMOTE" --quiet 2>/dev/null; then
    before="$(git rev-parse --short HEAD 2>/dev/null)"
    if git merge --ff-only "$REMOTE/$branch" >/dev/null 2>&1; then
      after="$(git rev-parse --short HEAD 2>/dev/null)"
      if [ "$before" = "$after" ]; then
        echo "already up to date ($after) on $branch."
      else
        echo "updated $branch: $before -> $after"
        # the pull may have changed pyproject extras (e.g. a service's `live` deps) — refresh the venvs'
        # editable installs so a stale venv never silently lacks a dependency (the bootstrap/index
        # substrate-interface gap that bit two real runs). Light: reuses venvs, no full rebuild.
        if [ -d "$ROOT/services/bootstrap/.venv" ]; then
          echo "refreshing service deps (pull advanced HEAD) …"
          "$ROOT/ops/setup.sh" --deps || echo "  (deps refresh had issues; run ops/setup.sh manually)"
        fi
      fi
    else
      echo "WARNING: cannot fast-forward $branch from $REMOTE/$branch (diverged or no upstream)."
      echo "  Reconcile manually (git pull --rebase). Continuing with the CURRENT checkout ($before)."
    fi
  else
    echo "WARNING: git fetch failed (offline?). Continuing with the current checkout."
  fi
fi

# LOUD staleness check vs the canonical suite (origin/main) — the signal that was missing when a checkout
# parked on a FEATURE BRANCH (e.g. feat/project-mode) reported "up to date" against its OWN upstream while
# dozens of commits behind main, so the installed skills silently lacked every recent fix. Being "current"
# on your branch is NOT the same as running the latest skills (skills install by SYMLINK into this checkout).
MAIN_REF="$REMOTE/${MAIN_BRANCH:-main}"
if git rev-parse --verify "$MAIN_REF" >/dev/null 2>&1; then
  behind="$(git rev-list --count "HEAD..$MAIN_REF" 2>/dev/null || echo 0)"
  if [ "${behind:-0}" -gt 0 ]; then
    cur="$(git rev-parse --abbrev-ref HEAD 2>/dev/null)"
    echo
    echo "⚠️  STALE SKILLS: HEAD ($cur) is $behind commit(s) BEHIND $MAIN_REF — the canonical suite."
    echo "    The skills you are about to run may LACK recent fixes. Get this checkout onto main:"
    echo "      git switch main && git pull --ff-only        # or fast-forward your branch if it's an ancestor of main"
    echo "    then re-run ops/install-skills.sh. (The branch THIS repo is on IS the skills you run.)"
  fi
fi

# Re-point skill symlinks (catches newly added skills; existing ones already track the repo).
echo
"$ROOT/ops/install-skills.sh"
