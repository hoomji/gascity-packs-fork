"""Live regression test: the decompose helper run twice leaves one convoy.

The old prompt sequence created work items plus a convoy with no lookup, so
a retry orphaned the first attempt's set (two open convoys, the root
handoff naming only the second). This test runs the real helper against a
real ``gc`` binary in a scratch city twice and asserts one open convoy
with correct handoff, in both the plain-retry and the died-before-handoff
variants.

Topology note: the scratch stores run embedded Dolt, where ``gc`` falls
back to per-call bead commands. In that mode convoy creation is pinned to
the city store and id-prefix routing is unavailable, so every fixture
bead lives in the scratch city store and the helper runs with that
directory as its working directory and ``GC_RIG`` unset. The genuinely
multi-store routing only exists under Dolt server mode, which a unit test
cannot stand up; the behavior under test (lookup before create, oldest
survivor, handoff repair) is store-agnostic.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from gc_live_city import (
    REPO_ROOT,
    Workspace,
    gc_test_bin,  # noqa: F401 -- pytest fixture, used by name
    write_city,
)

HELPER = REPO_ROOT / "gascity" / "assets" / "scripts" / "decompose_convoy.py"

CANNED_SPECS = [
    {
        "title": "live item one",
        "description": "first canned work item",
        "priority": "1",
        "labels": ["live-regression"],
        "metadata": {"plan.section": "s1"},
        "acceptance_criteria": ["helper runs twice", "one convoy stands"],
    },
    {"title": "live item two", "description": "second canned work item"},
]


def provision_city(tmp_path: Path) -> tuple[Workspace, dict[str, str]]:
    """Scratch city with bead stores, plus the env the helper runs under."""
    workspace = write_city(tmp_path / "city-root", {})
    # No gc-routed verb provisions a fresh store: resolve the bead CLI once
    # and reuse the handle for store setup only. Every bead read and write
    # below goes through gc.
    bead_cli = shutil.which("bd")
    assert bead_cli, "live decompose test needs the bead CLI beside GC_TEST_BIN"
    for store in (workspace.city_dir, workspace.rig_dir):
        setup = subprocess.run(
            [bead_cli, "init"],
            cwd=store,
            env=workspace.env,
            text=True,
            capture_output=True,
        )
        assert setup.returncode == 0, setup.stderr[-500:]
        with open(store / ".beads" / "config.yaml", "a", encoding="utf-8") as handle:
            handle.write("types.custom: convoy\n")
    env = dict(workspace.env)
    # GC_RIG would pin store discovery at the rig; unset it so the city
    # working directory below selects the scratch city store instead.
    env.pop("GC_RIG", None)
    return workspace, env


def run_gc(gc_bin: Path, workspace: Workspace, env: dict[str, str], *args: str) -> str:
    result = subprocess.run(
        [str(gc_bin), *args],
        cwd=workspace.city_dir,
        env=env,
        text=True,
        capture_output=True,
        timeout=300,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, f"gc {' '.join(args)} failed:\n{output[-1500:]}"
    return result.stdout


def run_helper(
    workspace: Workspace, env: dict[str, str], root: str, specs_path: Path
) -> dict:
    result = subprocess.run(
        [sys.executable, str(HELPER), "--root", root, "--rig", "demo", "--items", str(specs_path)],
        cwd=workspace.city_dir,
        env=env,
        text=True,
        capture_output=True,
        timeout=300,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, f"decompose helper failed:\n{output[-1500:]}"
    return json.loads(result.stdout)


def show_bead(gc_bin: Path, workspace: Workspace, env: dict[str, str], bead_id: str) -> dict:
    return json.loads(run_gc(gc_bin, workspace, env, "bd", "show", bead_id, "--json"))[0]


def open_convoys(gc_bin: Path, workspace: Workspace, env: dict[str, str]) -> list[dict]:
    payload = json.loads(run_gc(gc_bin, workspace, env, "convoy", "list", "--json"))
    return [entry for entry in payload["convoys"] if entry["status"] == "open"]


def run_twice_and_assert(
    gc_bin: Path,
    tmp_path: Path,
    *,
    drop_handoff_between_runs: bool,
) -> None:
    workspace, env = provision_city(tmp_path)
    env["PATH"] = f"{gc_bin.parent}{os.pathsep}{env['PATH']}"
    root = json.loads(
        run_gc(gc_bin, workspace, env, "bd", "create", "--json", "workflow root", "-t", "task")
    )["id"]
    specs_path = tmp_path / "item-specs.json"
    specs_path.write_text(json.dumps(CANNED_SPECS), encoding="utf-8")

    first = run_helper(workspace, env, root, specs_path)
    assert first["reused"] is False
    if drop_handoff_between_runs:
        run_gc(
            gc_bin,
            workspace,
            env,
            "bd",
            "update",
            root,
            "--unset-metadata",
            "gc.input_convoy_id",
            "--unset-metadata",
            "gc.build.implementation_convoy_id",
        )
    second = run_helper(workspace, env, root, specs_path)
    assert second["reused"] is True
    assert second["convoy_id"] == first["convoy_id"]

    survivor = first["convoy_id"]
    listed = open_convoys(gc_bin, workspace, env)
    assert [entry["id"] for entry in listed] == [survivor]
    assert listed[0]["title"] == f"build-{root}-implementation"
    metadata = show_bead(gc_bin, workspace, env, root).get("metadata", {})
    assert metadata.get("gc.input_convoy_id") == survivor
    assert metadata.get("gc.build.implementation_convoy_id") == survivor
    open_items = json.loads(
        run_gc(
            gc_bin,
            workspace,
            env,
            "bd",
            "list",
            "--metadata-field",
            f"build.workflow_root={root}",
            "--status",
            "open",
            "--json",
        )
    )
    assert sorted(item["id"] for item in open_items) == sorted(first["member_ids"])
    assert len(first["member_ids"]) == len(CANNED_SPECS)


def test_retry_reuses_one_convoy(gc_test_bin, tmp_path) -> None:
    run_twice_and_assert(gc_test_bin, tmp_path, drop_handoff_between_runs=False)


def test_retry_after_handoff_loss_reuses_one_convoy(gc_test_bin, tmp_path) -> None:
    run_twice_and_assert(gc_test_bin, tmp_path, drop_handoff_between_runs=True)
