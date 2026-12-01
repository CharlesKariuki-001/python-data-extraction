#!/usr/bin/env bash
# Bring back the robot's memory.
#
# A scheduled run starts on a brand-new machine that remembers nothing. The notebooks and the run log
# are kept on a branch called "state" in your PRIVATE ops repo. This script turns that branch into a
# folder (default: ./state) before the run.
#
#   state_pull.sh <folder> [branch]
#
# The most important rule: only a branch that is CONFIRMED MISSING means "first run". Any other
# problem (no network, bad credentials) stops here. Starting from empty state by mistake and saving
# it afterwards would erase the real history.
set -euo pipefail

DIR="${1:?usage: state_pull.sh <folder> [branch]}"
BRANCH="${2:-state}"

if [ -e "$DIR" ]; then
  echo "error: '$DIR' already exists; refusing to overwrite it" >&2
  exit 1
fi

status=0
git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1 || status=$?

case "$status" in
  0)
    git fetch --quiet --no-tags --depth=1 origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"
    git worktree add --quiet --detach "$DIR" "refs/remotes/origin/$BRANCH"
    echo "State restored from branch '$BRANCH' (commit $(git -C "$DIR" rev-parse --short HEAD))."
    ;;
  2)
    echo "No '$BRANCH' branch exists yet: this is the first run, starting with empty state."
    git worktree add --quiet --detach "$DIR" HEAD
    git -C "$DIR" checkout --quiet --orphan "$BRANCH"
    git -C "$DIR" rm -r -f --quiet . 2>/dev/null || true
    ;;
  *)
    echo "error: could not ask the remote about branch '$BRANCH' (git exit code $status)." >&2
    echo "Not starting from empty state, because saving it later would erase the real history." >&2
    exit 1
    ;;
esac