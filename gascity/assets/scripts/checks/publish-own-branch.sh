#!/usr/bin/env bash
set -euo pipefail

# Gate for the build-basic publish step (ci-vjoym3o).
#
# On 2026-12-17 two roots each recorded the other's gc.publish_branch,
# gc.publish_head and gc.pr, and both publish steps closed pass. publish.md
# says "Own root only", but only as prose. This gate reads $GC_BEAD_ID,
# resolves the workflow root via gc.root_bead_id, and passes a published
# result only when the recorded branch and head belong to an implementation
# worktree of this root (or were assembled from them). A noop or failed
# publish records no branch and passes untouched. Failures print one line on
# stderr as repair context for the next attempt. Local git only, never the
# network. Never prompts.

command -v gc >/dev/null 2>&1 || { echo "publish-own-branch: gc is required on PATH" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "publish-own-branch: python3 is required on PATH" >&2; exit 1; }
export GIT_TERMINAL_PROMPT=0
exec python3 "$(cd "$(dirname "$0")" && pwd)/publish_own_branch.py"
