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
PUBLISH_MD = GASCITY / "assets/workflows/build-basic/publish.md"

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

    def run_gate(self, root_metadata: dict, members: dict[str, str | None]):
        check = publish_step().get("check", {}).get("check", {})
        self.assertEqual(check.get("mode"), "exec", "publish step has no exec check")
        script = (FORMULA.parent / check["path"]).resolve()
        fake = self.tmp / "fake"
        (fake / "show").mkdir(parents=True, exist_ok=True)
        (fake / "convoy").mkdir(parents=True, exist_ok=True)
        beads = {
            "step": {"id": "step", "metadata": {"gc.root_bead_id": "root"}},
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
        fake_gc.write_text(FAKE_GC, encoding="utf-8")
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
        result = self.run_gate(self.published("build-basic/mine", "0" * 40), {"m1": str(self.tmp / "gone"), "m2": None})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no implementation worktree", result.stderr)

    def test_noop_and_failed_publishes_pass_without_a_branch(self) -> None:
        for outcome in ("noop", "failed", ""):
            with self.subTest(outcome=outcome):
                meta = {"gc.build.implementation_convoy_id": "impl"}
                if outcome:
                    meta["gc.publish_outcome"] = outcome
                result = self.run_gate(meta, {})
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_published_with_no_branch_recorded_fails(self) -> None:
        mine = self.repo.worktree("build-basic/mine", {"a.txt": "a\n"})
        meta = self.published("", self.repo.head(mine))
        result = self.run_gate(meta, {"m1": str(mine)})
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_a_failure_the_publisher_records_is_final(self) -> None:
        # An iteration closed gc.outcome=fail is retried by the check loop unless
        # it carries gc.failure_class=hard; a refused publish must not run twice.
        text = " ".join(PUBLISH_MD.read_text(encoding="utf-8").split())
        self.assertIn("set `gc.failure_class=hard` on your claimed step bead, and close with `gc.outcome=fail`", text)
        self.assertEqual(publish_step()["check"]["max_attempts"], 2)


if __name__ == "__main__":
    unittest.main()
