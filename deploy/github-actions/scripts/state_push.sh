#!/usr/bin/env bash
# Save the robot's memory after a run.
#
#   state_push.sh <folder> [branch]
#
# Rules:
#   * The "state" branch always holds exactly ONE commit (each save replaces it), so the repository
#     never grows with every daily run. A 14-day backup is uploaded as an artifact by the workflow.
#   * The push is guarded by --force-with-lease: it only replaces the branch if it is still exactly
#     what this run started from. If something else changed it meanwhile, the push is REFUSED and
#     this script fails loudly. It never overwrites blindly.
#   * Run `python -m src state-check <folder>` first (the workflow does). This script only does git.
set -euo pipefail

DIR="${1:?usage: state_push.sh <folder> [branch]}"
BRANCH="${2:-state}"

if [ ! -d "$DIR" ]; then
  echo "error: state folder '$DIR' not found" >&2
  exit 1
fi

# The folder must be the worktree that state_pull.sh created: its own git checkout. A plain folder inside
# the ops repo would make the commands below act on the OPS REPO'S history instead.
if [ "$(git -C "$DIR" rev-parse --show-toplevel 2>/dev/null || true)" != "$(cd "$DIR" && pwd -P)" ]; then
  echo "error: '$DIR' is not the state checkout (did state_pull.sh run and succeed?). Refusing to save." >&2
  exit 1
fi

export GIT_AUTHOR_NAME="${GIT_AUTHOR_NAME:-monitor-bot}"
export GIT_AUTHOR_EMAIL="${GIT_AUTHOR_EMAIL:-monitor-bot@users.noreply.github.com}"
export GIT_COMMITTER_NAME="${GIT_COMMITTER_NAME:-$GIT_AUTHOR_NAME}"
export GIT_COMMITTER_EMAIL="${GIT_COMMITTER_EMAIL:-$GIT_AUTHOR_EMAIL}"

cd "$DIR"
printf '*.db-wal\n*.db-shm\n' > .gitignore       # SQLite side files are never saved

if git rev-parse --verify --quiet HEAD >/dev/null; then
  EXPECT="$(git rev-parse HEAD)"                 # what this run started from
else
  EXPECT=""                                      # a brand-new branch: it must not exist remotely yet
fi

git add -A
if [ -n "$EXPECT" ] && git diff --cached --quiet; then
  echo "State is unchanged; nothing to save."
  exit 0
fi

MESSAGE="state: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
if [ -n "$EXPECT" ]; then
  git commit --quiet --amend -m "$MESSAGE"
else
  git commit --quiet -m "$MESSAGE"
fi

if ! git push --quiet --force-with-lease="refs/heads/$BRANCH:$EXPECT" origin "HEAD:refs/heads/$BRANCH"; then
  echo "error: the push was REFUSED. The '$BRANCH' branch changed while this run was going," >&2
  echo "or the credentials cannot write to it. Nothing was overwritten. Re-run the workflow." >&2
  exit 1
fi
echo "State saved to branch '$BRANCH' ($(git rev-parse --short HEAD), $(git ls-files | wc -l) file(s))."