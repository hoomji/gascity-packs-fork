#!/usr/bin/env python3
"""Check that a published build-basic result names this root's own branch.

Run by publish-own-branch.sh. Exit 0: nothing published, or the recorded
branch and head belong to this root. Exit 1: one line on stderr saying why.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

CHILD_TIMEOUT = 60


def fail(message: str) -> "None":
    print(f"publish-own-branch: {message}", file=sys.stderr)
    raise SystemExit(1)


def run(argv: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, text=True, capture_output=True, timeout=CHILD_TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        fail(f"{' '.join(argv[:4])} timed out after {CHILD_TIMEOUT}s")
    except OSError as exc:
        fail(f"{' '.join(argv[:4])} could not run: {exc}")


def gc_json(*args: str):
    proc = run(["gc", *args, "--json"])
    if proc.returncode != 0:
        fail(f"gc {' '.join(args)} failed: {proc.stderr.strip()[-300:]}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        fail(f"gc {' '.join(args)} printed no JSON")


def metadata(bead_id: str) -> dict:
    data = gc_json("bd", "show", bead_id)
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict) or data.get("error"):
        fail(f"gc bd show {bead_id} returned no bead")
    found = data.get("metadata") or {}
    return found if isinstance(found, dict) else {}


def text(meta: dict, key: str) -> str:
    value = meta.get(key, "")
    return value.strip() if isinstance(value, str) else ""


def git(work_dir: str, *args: str) -> str | None:
    proc = run(["git", "-C", work_dir, *args])
    return proc.stdout.strip() if proc.returncode == 0 else None


def member_subjects_carried(work_dir: str, member_head: str, publish_head: str) -> bool:
    """True when every commit the member added is in publish_head, by patch or by subject.

    An assembled publish branch cherry-picks each task branch, so the member
    commits are not ancestors of it. A clean pick is patch-equal; a pick whose
    conflict was resolved keeps its subject line.
    """
    base = git(work_dir, "merge-base", member_head, publish_head)
    if not base:
        return False
    if base == member_head:
        return True
    cherry = git(work_dir, "cherry", publish_head, member_head, base)
    if cherry is None:
        return False
    missing = [line.split()[1] for line in cherry.splitlines() if line.startswith("+ ")]
    if not missing:
        return True
    published = git(work_dir, "log", "--format=%s", f"{base}..{publish_head}")
    if published is None:
        return False
    subjects = set(published.splitlines())
    for sha in missing:
        subject = git(work_dir, "log", "-1", "--format=%s", sha)
        if not subject or subject not in subjects:
            return False
    return True


def main() -> int:
    bead_id = os.environ.get("GC_BEAD_ID", "").strip()
    if not bead_id:
        fail("GC_BEAD_ID is required")
    root_id = text(metadata(bead_id), "gc.root_bead_id") or bead_id
    root = metadata(root_id)

    outcome = text(root, "gc.publish_outcome")
    if outcome != "published":
        # noop and failed publishes record no branch; a missing outcome is the
        # publish prompt's to answer for, not this gate's.
        return 0
    branch = text(root, "gc.publish_branch")
    head = text(root, "gc.publish_head")
    if not branch or not head:
        fail(f"root {root_id} says published but gc.publish_branch or gc.publish_head is empty; record both from this root's own worktree")

    convoy_id = text(root, "gc.build.implementation_convoy_id") or text(root, "gc.input_convoy_id")
    if not convoy_id:
        fail(f"root {root_id} names no implementation convoy, so the published branch {branch} cannot be tied to it")
    status = gc_json("convoy", "status", convoy_id)
    children = status.get("children") if isinstance(status, dict) else None
    member_ids = [c.get("id") for c in (children or []) if isinstance(c, dict) and c.get("id")]

    worktrees: list[str] = []
    for member_id in member_ids:
        work_dir = text(metadata(member_id), "work_dir")
        if work_dir and os.path.isdir(work_dir) and work_dir not in worktrees:
            worktrees.append(work_dir)
    if not worktrees:
        fail(f"no implementation worktree of root {root_id} is on disk (convoy {convoy_id}), so the published branch {branch} cannot be tied to it")

    seen: list[str] = []
    heads: list[tuple[str, str]] = []
    for work_dir in worktrees:
        wt_branch = git(work_dir, "rev-parse", "--abbrev-ref", "HEAD") or ""
        wt_head = git(work_dir, "rev-parse", "HEAD") or ""
        if not wt_head:
            continue
        if wt_branch == branch and wt_head == head:
            return 0
        seen.append(f"{wt_branch}@{wt_head[:12]}")
        heads.append((work_dir, wt_head))

    # Assembled case: no worktree stands on the publish branch, but the branch
    # carries every member's commits.
    if heads:
        first = heads[0][0]
        local = git(first, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}")
        if local == head and all(member_subjects_carried(wd, wt_head, head) for wd, wt_head in heads):
            return 0

    fail(
        f"published branch {branch}@{head[:12]} is not a branch of root {root_id}'s implementation worktrees "
        f"({', '.join(seen) or 'none readable'}); it belongs to another workflow. Re-read gc.root_bead_id from "
        "your claimed step, publish from this root's own worktree and record its branch, head and PR"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
