#!/usr/bin/env bash
set -euo pipefail

# Gate for the build-basic publish step (ci-vjoym3o).
#
# On 2026-12-17 two roots each recorded the other's gc.publish_branch,
# gc.publish_head and gc.pr, and both publish steps closed pass. publish.md
# says "Own root only", but only as prose. This gate reads $GC_BEAD_ID (the
# publisher's claimed step) and the workflow root named by its
# gc.root_bead_id. A published result passes only when step and root carry
# the same branch, head and PR, the branch and head belong to this root's
# implementation worktrees (the one worktree's own branch, or a branch
# assembled from several), and origin/<branch> stands at that head. A noop or
# failed publish records no branch and passes untouched. Exit 1 prints one
# line on stderr as repair context for the next attempt. Exit 75: gc or git
# could not be read, no verdict. Local git only, never the network. Never
# prompts.

command -v gc >/dev/null 2>&1 || { echo "publish-own-branch: gc is required on PATH" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "publish-own-branch: python3 is required on PATH" >&2; exit 1; }
export GIT_TERMINAL_PROMPT=0
exec python3 "$(cd "$(dirname "$0")" && pwd)/publish_own_branch.py"
