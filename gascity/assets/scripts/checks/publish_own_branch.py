#!/usr/bin/env python3
"""Check that a published build-basic result names this root's own branch.

Run by publish-own-branch.sh. Exit 0: the claimed step published nothing, or
its record equals the root's and names this root's own pushed branch. Exit 1:
one line on stderr saying why. Exit 75: gc or git could not be read, no verdict.

Known limits, all with several worktrees: a branch that carries every member's
commits passes whoever made it, so a later branch stacked on the assembled one
is not told apart from it. A member worktree that was itself switched to the assembled branch stands at
the published head and vouches for its own commits; publish.md has the
publisher assemble in a separate worktree. A member whose commits cancel out
to no change passes against any branch. The gate runs once: a record another
workflow writes onto this root after it passed is not seen.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

CHILD_TIMEOUT = 60
INFRA_EXIT = 75
RECORD_KEYS = ("gc.publish_branch", "gc.publish_head", "gc.pr")


def fail(message: str) -> "None":
    print(f"publish-own-branch: {message}", file=sys.stderr)
    raise SystemExit(1)


def no_verdict(message: str) -> "None":
    """A read that could not be made says nothing about the publish: gc reruns the gate on 75."""
    print(f"publish-own-branch: no verdict: {message}", file=sys.stderr)
    raise SystemExit(INFRA_EXIT)


def run(argv: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, text=True, capture_output=True, timeout=CHILD_TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        no_verdict(f"{' '.join(argv[:4])} timed out after {CHILD_TIMEOUT}s")
    except OSError as exc:
        no_verdict(f"{' '.join(argv[:4])} could not run: {exc}")


def gc_json(*args: str):
    proc = run(["gc", *args, "--json"])
    if proc.returncode != 0:
        no_verdict(f"gc {' '.join(args)} failed: {proc.stderr.strip()[-300:]}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        no_verdict(f"gc {' '.join(args)} printed no JSON")


def metadata(bead_id: str) -> dict:
    data = gc_json("bd", "show", bead_id)
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict) or data.get("error"):
        no_verdict(f"gc bd show {bead_id} returned no bead")
    found = data.get("metadata") or {}
    return found if isinstance(found, dict) else {}


def text(meta: dict, key: str) -> str:
    value = meta.get(key, "")
    return value.strip() if isinstance(value, str) else ""


def git(work_dir: str, *args: str) -> str | None:
    proc = run(["git", "-C", work_dir, *args])
    return proc.stdout.strip() if proc.returncode == 0 else None


def member_carried(work_dir: str, member_head: str, publish_head: str) -> bool:
    """True when every commit the member added is in publish_head.

    An assembled publish branch cherry-picks each task branch, so the member
    commits are not ancestors of it. A clean pick is patch-equal, or the member
    merges into the published head with no change. A pick that came out empty
    and was skipped changes nothing when merged again. A pick
    whose conflict was resolved by hand matches none of these and fails: the
    gate cannot tell it from a missing commit, and the Mayor adjudicates.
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
    publish_tree = git(work_dir, "rev-parse", f"{publish_head}^{{tree}}")
    if not publish_tree:
        return False
    # Every pick was clean but one is not patch-equal (a neighbouring task's
    # line is in its context) and a later commit revises it: per commit that
    # conflicts, while the member as a whole merges to no change.
    whole = git(work_dir, "merge-tree", "--write-tree", publish_head, member_head)
    if whole and whole.splitlines()[0] == publish_tree:
        return True
    for sha in missing:
        merged = git(work_dir, "merge-tree", "--write-tree", f"--merge-base={sha}^", publish_head, sha)
        if not merged or merged.splitlines()[0] != publish_tree:
            return False
    return True


def main() -> int:
    bead_id = os.environ.get("GC_BEAD_ID", "").strip()
    if not bead_id:
        fail("GC_BEAD_ID is required")
    step = metadata(bead_id)
    root_id = text(step, "gc.root_bead_id") or bead_id
    root = metadata(root_id) if root_id != bead_id else step

    outcome = text(step, "gc.publish_outcome")
    if not outcome:
        fail(
            f"claimed step {bead_id} records no gc.publish_outcome. Record the publish result on your claimed step "
            f"and on its own root {root_id} (read gc.root_bead_id from the claimed step)"
        )
    if outcome != "published":
        # noop and failed publishes record no branch.
        return 0
    branch = text(step, "gc.publish_branch")
    head = text(step, "gc.publish_head")
    if not branch or not head:
        fail(f"step {bead_id} says published but gc.publish_branch or gc.publish_head is empty; record both from this root's own worktree")
    if text(root, "gc.publish_outcome") != "published":
        fail(
            f"step {bead_id} says published but its root {root_id} does not: the record went to another root. "
            f"Record gc.publish_outcome, gc.publish_branch, gc.publish_head and gc.pr on root {root_id}"
        )
    for key in RECORD_KEYS:
        if text(step, key) != text(root, key):
            fail(
                f"{key} differs between step {bead_id} ({text(step, key) or 'empty'}) and root {root_id} "
                f"({text(root, key) or 'empty'}): another workflow wrote this root's record, or an earlier run "
                "left it. Record this root's own branch, head and PR on both, and set gc.pr empty on both when this "
                "publish has no PR"
            )

    convoy_id = text(root, "gc.build.implementation_convoy_id") or text(root, "gc.input_convoy_id")
    if not convoy_id:
        fail(f"root {root_id} names no implementation convoy, so the published branch {branch} cannot be tied to it")
    status = gc_json("convoy", "status", convoy_id)
    children = status.get("children") if isinstance(status, dict) else None
    member_ids = [c.get("id") for c in (children or []) if isinstance(c, dict) and c.get("id")]

    worktrees: list[str] = []
    for member_id in member_ids:
        work_dir = text(metadata(member_id), "work_dir")
        if not work_dir or work_dir in worktrees:
            continue
        if not os.path.isdir(work_dir):
            fail(f"implementation worktree {work_dir} of member {member_id} (root {root_id}) is not on disk, so its commits cannot be checked against {branch}")
        worktrees.append(work_dir)
    if not worktrees:
        fail(f"no implementation worktree of root {root_id} is recorded (convoy {convoy_id}), so the published branch {branch} cannot be tied to it")

    heads: list[tuple[str, str, str]] = []
    for work_dir in worktrees:
        wt_branch = git(work_dir, "rev-parse", "--abbrev-ref", "HEAD")
        wt_head = git(work_dir, "rev-parse", "HEAD")
        if not wt_head or wt_branch is None:
            fail(f"implementation worktree {work_dir} of root {root_id} has no readable HEAD")
        heads.append((work_dir, wt_branch, wt_head))
    seen = ", ".join(f"{b}@{h[:12]}" for _, b, h in heads)
    first = heads[0][0]
    not_own = (
        f"published branch {branch}@{head[:12]} is not a branch of root {root_id}'s implementation worktrees "
        f"({seen}); it belongs to another workflow. Re-read gc.root_bead_id from your claimed step, publish from "
        "this root's own worktree and record its branch, head and PR"
    )

    if len(heads) == 1:
        # One worktree: its HEAD is the published head. Implementation worktrees
        # are created detached and published with `git push origin HEAD:refs/heads/<branch>`,
        # so no local branch need exist; origin/<branch> below ties the name.
        _, wt_branch, wt_head = heads[0]
        if wt_head != head or wt_branch not in (branch, "HEAD"):
            fail(not_own)
    else:
        missing = [f"{b}@{h[:12]}" for wd, b, h in heads if h != head and not member_carried(wd, h, head)]
        if missing:
            fail(
                f"published branch {branch}@{head[:12]} does not carry the commits of {', '.join(missing)} "
                f"(root {root_id}): a commit was left out, a pick's conflict was resolved by hand (not verifiable "
                "here), or the branch belongs to another workflow"
            )

    remote = git(first, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}")
    if remote != head:
        fail(
            f"origin/{branch} is at {(remote or 'no ref')[:12]} here, not the recorded head {head[:12]}: the approved "
            f"work is not on the remote. Run git push origin {branch} (or git fetch origin {branch} when it is "
            "already pushed), confirm git ls-remote, then record the result again"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
