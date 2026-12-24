"""The build-basic publish step cannot pass on another workflow's branch.

On 2026-12-17 roots gcg-19649537 and gcg-19696641 each recorded the other's
``gc.publish_branch``, ``gc.publish_head`` and ``gc.pr`` and both publish steps
closed ``pass`` (ci-vjoym3o). These tests read the real formula and run the
real gate against real git worktrees and a fake ``gc``.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import tomllib
import unittest


GASCITY = pathlib.Path(__file__).resolve().parents[1]
FORMULA = GASCITY / "formulas/build-basic.formula.toml"

FAKE_GC = (
    "#!/usr/bin/env bash\n"
    "set -euo pipefail\n"
    'case "$1:$2" in\n'
    '  "bd:show") cat "$FAKE_DIR/show/$3.json" ;;\n'
    '  "convoy:status") cat "$FAKE_DIR/convoy/$3.json" ;;\n'
    "  *) exit 2 ;;\n"
    "esac\n"
)


def publish_step() -> dict:
    formula = tomllib.loads(FORMULA.read_text(encoding="utf-8"))
    return next(s for s in formula["steps"] if s["id"] == "publish")


def git(cwd: pathlib.Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
    }
    return subprocess.run(
        ["git", "-C", str(cwd), *args], env=env, text=True, capture_output=True, check=True
    ).stdout.strip()


class Repo:
    """One repository with a worktree per task branch, as a rig has."""

    def __init__(self, tmp: pathlib.Path) -> None:
        self.tmp = tmp
        self.main = tmp / "repo"
        self.main.mkdir()
        git(self.main, "init", "-q", "-b", "trunk")
        (self.main / "base.txt").write_text("base\n", encoding="utf-8")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-q", "-m", "base")

    def worktree(self, branch: str, files: dict[str, str]) -> pathlib.Path:
        path = self.tmp / ("wt-" + branch.replace("/", "-"))
        git(self.main, "worktree", "add", "-q", "-b", branch, str(path), "trunk")
        for name, body in files.items():
            (path / name).write_text(body, encoding="utf-8")
            git(path, "add", "-A")
            git(path, "commit", "-q", "-m", f"{branch}: add {name}")
        return path

    def head(self, path: pathlib.Path) -> str:
        return git(path, "rev-parse", "HEAD")


class PublishOwnBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = pathlib.Path(self._td.name)
        self.repo = Repo(self.tmp)

    def run_gate(self, root_metadata: dict, members: dict[str, str | None], step=None, pushed=True, break_gc=False):
        """Run the gate. The step carries the root's publish record unless `step` replaces it, and
        origin/<branch> stands at the recorded head unless `pushed` is False."""
        record = {k: v for k, v in root_metadata.items() if k.startswith("gc.publish_") or k == "gc.pr"}
        step_metadata = {"gc.root_bead_id": "root", **(record if step is None else step)}
        branch, head = step_metadata.get("gc.publish_branch"), step_metadata.get("gc.publish_head")
        if pushed and branch and head and set(head) != {"0"}:
            git(self.repo.main, "update-ref", f"refs/remotes/origin/{branch}", head)
        check = publish_step().get("check", {}).get("check", {})
        self.assertEqual(check.get("mode"), "exec", "publish step has no exec check")
        script = (FORMULA.parent / check["path"]).resolve()
        fake = self.tmp / "fake"
        (fake / "show").mkdir(parents=True, exist_ok=True)
        (fake / "convoy").mkdir(parents=True, exist_ok=True)
        beads = {
            "step": {"id": "step", "metadata": step_metadata},
            "root": {"id": "root", "metadata": root_metadata},
        }
        for member_id, work_dir in members.items():
            beads[member_id] = {"id": member_id, "metadata": {"work_dir": work_dir} if work_dir else {}}
        for bead_id, payload in beads.items():
            (fake / "show" / f"{bead_id}.json").write_text(json.dumps([payload]), encoding="utf-8")
        (fake / "convoy" / "impl.json").write_text(
            json.dumps({"ok": True, "children": [{"id": m} for m in members]}), encoding="utf-8"
        )
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        fake_gc = bin_dir / "gc"
        fake_gc.write_text("#!/bin/sh\necho store down >&2\nexit 1\n" if break_gc else FAKE_GC, encoding="utf-8")
        fake_gc.chmod(0o755)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.tmp),
            "FAKE_DIR": str(fake),
            "GC_BEAD_ID": "step",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        return subprocess.run([str(script)], env=env, text=True, capture_output=True, check=False)

    def published(self, branch: str, head: str) -> dict:
        return {
            "gc.build.implementation_convoy_id": "impl",
            "gc.publish_outcome": "published",
            "gc.publish_branch": branch,
            "gc.publish_head": head,
        }

    def test_own_branch_and_head_pass(self) -> None:
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        result = self.run_gate(self.published("build-basic/mine", self.repo.head(mine)), {"m1": str(mine)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_another_roots_branch_fails_and_names_it(self) -> None:
        # The 2026-12-17 crossing: this root's record names the other root's branch.
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        other = self.repo.worktree("build-basic/other", {"b.txt": "b\n"})
        result = self.run_gate(self.published("build-basic/other", self.repo.head(other)), {"m1": str(mine)})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("build-basic/other", result.stderr)
        self.assertIn("build-basic/mine", result.stderr)
        self.assertIn("another workflow", result.stderr)

    def test_own_branch_with_a_head_it_does_not_have_fails(self) -> None:
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        other = self.repo.worktree("build-basic/other", {"b.txt": "b\n"})
        result = self.run_gate(self.published("build-basic/mine", self.repo.head(other)), {"m1": str(mine)})
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_assembled_branch_carrying_every_member_passes(self) -> None:
        one = self.repo.worktree("task/one", {"one.txt": "1\n"})
        two = self.repo.worktree("task/two", {"two.txt": "2\n"})
        asm = self.tmp / "wt-asm"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/assembled", str(asm), "trunk")
        git(asm, "cherry-pick", "trunk..task/one")
        git(asm, "cherry-pick", "trunk..task/two")
        head = self.repo.head(asm)
        git(self.repo.main, "worktree", "remove", "--force", str(asm))
        result = self.run_gate(self.published("build-basic/assembled", head), {"m1": str(one), "m2": str(two)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_assembled_branch_missing_a_member_fails(self) -> None:
        one = self.repo.worktree("task/one", {"one.txt": "1\n"})
        two = self.repo.worktree("task/two", {"two.txt": "2\n"})
        asm = self.tmp / "wt-asm"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/assembled", str(asm), "trunk")
        git(asm, "cherry-pick", "trunk..task/one")
        head = self.repo.head(asm)
        git(self.repo.main, "worktree", "remove", "--force", str(asm))
        result = self.run_gate(self.published("build-basic/assembled", head), {"m1": str(one), "m2": str(two)})
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_published_without_a_worktree_on_disk_fails(self) -> None:
        result = self.run_gate(self.published("build-basic/mine", "0" * 40), {"m1": None, "m2": None})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no implementation worktree", result.stderr)

    def test_noop_and_failed_publishes_pass_without_a_branch(self) -> None:
        for outcome in ("noop", "failed"):
            with self.subTest(outcome=outcome):
                meta = {"gc.build.implementation_convoy_id": "impl", "gc.publish_outcome": outcome}
                result = self.run_gate(meta, {})
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_step_with_no_record_fails_though_its_root_is_empty(self) -> None:
        # Review F1: a publisher that wrote its record to another root leaves its own root empty.
        result = self.run_gate({"gc.build.implementation_convoy_id": "impl"}, {})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("records no gc.publish_outcome", result.stderr)

    def test_a_published_step_whose_root_holds_no_record_fails(self) -> None:
        # Review F1: the step says published, the record itself went to another root.
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        step = self.published("build-basic/mine", self.repo.head(mine))
        result = self.run_gate({"gc.build.implementation_convoy_id": "impl"}, {"m1": str(mine)}, step=step)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("went to another root", result.stderr)

    def test_a_root_record_another_publisher_overwrote_fails(self) -> None:
        # The 2026-12-17 shape seen from the step: own step record, the root names the other's.
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        other = self.repo.worktree("build-basic/other", {"b.txt": "b\n"})
        step = self.published("build-basic/mine", self.repo.head(mine))
        root = self.published("build-basic/other", self.repo.head(other))
        result = self.run_gate(root, {"m1": str(mine)}, step=step)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("gc.publish_branch differs", result.stderr)

    def test_a_foreign_pr_on_the_root_fails(self) -> None:
        # Review F8: own branch and head, another workflow's PR.
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        step = {**self.published("build-basic/mine", self.repo.head(mine)), "gc.pr": "https://example.invalid/pull/1"}
        root = {**step, "gc.pr": "https://example.invalid/pull/2"}
        result = self.run_gate(root, {"m1": str(mine)}, step=step)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("gc.pr differs", result.stderr)

    def test_an_unpushed_own_branch_fails(self) -> None:
        # Review F2: the record is right and nothing is on the remote.
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        meta = self.published("build-basic/mine", self.repo.head(mine))
        result = self.run_gate(meta, {"m1": str(mine)}, pushed=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not on the remote", result.stderr)

    def test_a_remote_branch_behind_the_recorded_head_fails(self) -> None:
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        meta = self.published("build-basic/mine", self.repo.head(mine))
        git(self.repo.main, "update-ref", "refs/remotes/origin/build-basic/mine", git(self.repo.main, "rev-parse", "trunk"))
        result = self.run_gate(meta, {"m1": str(mine)}, pushed=False)
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_a_branch_stacked_on_the_single_worktree_fails(self) -> None:
        # Review F3: another root's story is stacked on this root's branch and so contains its head.
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        stacked = self.tmp / "wt-stacked"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/stacked", str(stacked), "build-basic/mine")
        (stacked / "s.txt").write_text("s\n", encoding="utf-8")
        git(stacked, "add", "-A")
        git(stacked, "commit", "-q", "-m", "stacked story")
        result = self.run_gate(self.published("build-basic/stacked", self.repo.head(stacked)), {"m1": str(mine)})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("another workflow", result.stderr)

    def test_a_foreign_branch_fails_when_the_single_member_made_no_commit(self) -> None:
        # Review F3: a member still at the base is an ancestor of every branch.
        mine = self.repo.worktree("build-basic/mine", {})
        other = self.repo.worktree("build-basic/other", {"b.txt": "b\n"})
        result = self.run_gate(self.published("build-basic/other", self.repo.head(other)), {"m1": str(mine)})
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_a_detached_single_worktree_at_its_branch_head_passes(self) -> None:
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        head = self.repo.head(mine)
        git(mine, "checkout", "-q", "--detach")
        result = self.run_gate(self.published("build-basic/mine", head), {"m1": str(mine)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_detached_worktree_pushed_without_a_local_branch_passes(self) -> None:
        # Second review G1: worktrees are created detached and published with
        # `git push origin HEAD:refs/heads/<branch>`, which makes no local branch.
        path = self.tmp / "wt-detached"
        git(self.repo.main, "worktree", "add", "-q", "--detach", str(path), "trunk")
        (path / "a.txt").write_text("a\n", encoding="utf-8")
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "detached work")
        result = self.run_gate(self.published("gc/pushed-name", self.repo.head(path)), {"m1": str(path)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_one_task_branch_of_two_fails(self) -> None:
        # Review F4: publishing task/one alone leaves task/two's approved work out of the PR.
        one = self.repo.worktree("task/one", {"one.txt": "1\n"})
        two = self.repo.worktree("task/two", {"two.txt": "2\n"})
        result = self.run_gate(self.published("task/one", self.repo.head(one)), {"m1": str(one), "m2": str(two)})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("task/two", result.stderr)

    def test_clean_picks_pass_when_a_task_revises_its_own_lines(self) -> None:
        # Fourth review B1: task two's first commit has task one's line in its context, so its
        # pick is not patch-equal; picked with -x it names its source commit.
        lines = [f"line {i}" for i in range(1, 13)]
        (self.repo.main / "f.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        git(self.repo.main, "add", "-A")
        git(self.repo.main, "commit", "-q", "-m", "add f.txt")

        def edit(path: pathlib.Path, index: int, value: str, subject: str) -> None:
            body = (path / "f.txt").read_text(encoding="utf-8").splitlines()
            body[index] = value
            (path / "f.txt").write_text("\n".join(body) + "\n", encoding="utf-8")
            git(path, "commit", "-q", "-am", subject)

        one = self.repo.worktree("task/one", {})
        edit(one, 1, "one", "task one: line 2")
        two = self.repo.worktree("task/two", {})
        edit(two, 4, "two", "task two: line 5")
        edit(two, 4, "two again", "task two: revise line 5")
        asm = self.tmp / "wt-asm"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/assembled", str(asm), "trunk")
        git(asm, "cherry-pick", "-x", "trunk..task/one")
        git(asm, "cherry-pick", "-x", "trunk..task/two")
        head = self.repo.head(asm)
        git(self.repo.main, "worktree", "remove", "--force", str(asm))
        members = {"m1": str(one), "m2": str(two)}
        result = self.run_gate(self.published("build-basic/assembled", head), members)
        self.assertEqual(result.returncode, 0, result.stderr)
        # The same assembly without task two's revision is still refused.
        short = self.tmp / "wt-short"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/short", str(short), "trunk")
        git(short, "cherry-pick", "-x", "trunk..task/one")
        git(short, "cherry-pick", "-x", "task/two~1")
        result = self.run_gate(self.published("build-basic/short", self.repo.head(short)), members)
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_assembled_branch_passes_when_a_redundant_pick_was_skipped(self) -> None:
        # Review F6: task two's only change is already in task one, so its pick is empty and dropped.
        # One commit adds x and y, so task two's x-only commit is not patch-equal to it.
        one = self.repo.worktree("task/one", {})
        (one / "x.txt").write_text("x\n", encoding="utf-8")
        (one / "y.txt").write_text("y\n", encoding="utf-8")
        git(one, "add", "-A")
        git(one, "commit", "-q", "-m", "task one: add x and y")
        two = self.repo.worktree("task/two", {"x.txt": "x\n"})
        asm = self.tmp / "wt-asm"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/assembled", str(asm), "trunk")
        git(asm, "cherry-pick", "trunk..task/one")
        head = self.repo.head(asm)
        git(self.repo.main, "worktree", "remove", "--force", str(asm))
        result = self.run_gate(self.published("build-basic/assembled", head), {"m1": str(one), "m2": str(two)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_recorded_worktree_missing_from_disk_fails(self) -> None:
        # Review F7: a skipped member's commits would never be checked.
        one = self.repo.worktree("task/one", {"one.txt": "1\n"})
        meta = self.published("task/one", self.repo.head(one))
        result = self.run_gate(meta, {"m1": str(one), "m2": str(self.tmp / "gone")})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("is not on disk", result.stderr)

    def test_a_failed_gc_read_gives_no_verdict(self) -> None:
        # Review F5: gc reruns a gate that exits 75 without spending an attempt.
        result = self.run_gate(self.published("build-basic/mine", "1" * 40), {}, pushed=False, break_gc=True)
        self.assertEqual(result.returncode, 75, result.stdout)
        self.assertIn("no verdict", result.stderr)

    def test_published_with_no_branch_recorded_fails(self) -> None:
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        meta = self.published("", self.repo.head(mine))
        result = self.run_gate(meta, {"m1": str(mine)})
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_the_gate_runs_once(self) -> None:
        # A second attempt would rerun a step that pushes and opens a PR.
        self.assertEqual(publish_step()["check"]["max_attempts"], 1)

    def test_a_hand_resolved_pick_made_with_x_passes(self) -> None:
        # Second complexity check on PR 28: the publisher picks with -x, so a pick whose
        # conflict was resolved by hand still names its source commit.
        one = self.repo.worktree("task/one", {"f.txt": "one\n"})
        two = self.repo.worktree("task/two", {"f.txt": "two\n"})
        members = {"m1": str(one), "m2": str(two)}
        asm = self.tmp / "wt-asm"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/assembled", str(asm), "trunk")
        git(asm, "cherry-pick", "-x", "trunk..task/one")
        with self.assertRaises(subprocess.CalledProcessError):
            git(asm, "cherry-pick", "-x", "trunk..task/two")
        (asm / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
        git(asm, "add", "-A")
        git(asm, "-c", "core.editor=true", "cherry-pick", "--continue")
        result = self.run_gate(self.published("build-basic/assembled", self.repo.head(asm)), members)
        self.assertEqual(result.returncode, 0, result.stderr)
        # The same resolution committed with no source line is refused, and the message says why.
        bare = self.tmp / "wt-bare"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/bare", str(bare), "trunk")
        git(bare, "cherry-pick", "-x", "trunk..task/one")
        (bare / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
        git(bare, "commit", "-q", "-am", "task/two: add f.txt")
        result = self.run_gate(self.published("build-basic/bare", self.repo.head(bare)), members)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("without -x", result.stderr)
        self.assertIn("task/two", result.stderr)

    def test_a_left_out_revert_fails(self) -> None:
        # Fifth review B2: task two adds extra.txt and a review fix removes it again; the
        # assembled branch leaves the removal out, so extra.txt is published.
        one = self.repo.worktree("task/one", {"one.txt": "1\n"})
        two = self.repo.worktree("task/two", {"two.txt": "2\n", "extra.txt": "x\n"})
        git(two, "rm", "-q", "extra.txt")
        git(two, "commit", "-q", "-m", "task two: review-fix drops extra.txt")
        asm = self.tmp / "wt-asm"
        git(self.repo.main, "worktree", "add", "-q", "-b", "build-basic/assembled", str(asm), "trunk")
        git(asm, "cherry-pick", "-x", "trunk..task/one")
        git(asm, "cherry-pick", "-x", "trunk..task/two~1")
        head = self.repo.head(asm)
        git(self.repo.main, "worktree", "remove", "--force", str(asm))
        result = self.run_gate(self.published("build-basic/assembled", head), {"m1": str(one), "m2": str(two)})
        self.assertEqual(result.returncode, 1, result.stdout)


if __name__ == "__main__":
    unittest.main()
