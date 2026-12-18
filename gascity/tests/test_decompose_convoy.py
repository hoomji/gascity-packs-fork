"""Unit tests for the retry-safe decompose helper.

The fake ``gc`` below scripts the subprocess boundary the way
``test_create_beads_from_tasks.py`` does: every test declares the root
handoff, the listed convoys, and the per-convoy status/created_at fixtures,
then asserts the survivor choice, the close reasons, and the create order.
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "assets" / "scripts"))

import decompose_convoy as script


ROOT = "fi-root"
RIG = "demo"
TITLE = f"build-{ROOT}-implementation"
REASON = "duplicate of CONV-OLD from retried decomposition"


def root_show(metadata):
    return json.dumps([{"id": ROOT, "metadata": metadata}])


def convoy_entry(convoy_id, title=TITLE, status="open", total=1, closed=0):
    return {
        "id": convoy_id,
        "title": title,
        "status": status,
        "progress": {"closed": closed, "total": total},
        "owned": False,
        "fields": {},
    }


def convoy_list_payload(entries):
    return json.dumps({"convoys": entries, "ok": True, "schema_version": "1"})


def status_payload(children):
    return json.dumps(
        {
            "children": children,
            "convoy": {"id": "CONV", "title": TITLE, "status": "open"},
            "ok": True,
            "progress": {"closed": 0, "total": len(children)},
            "schema_version": "1",
        }
    )


def child(bead_id, status="open"):
    return {"id": bead_id, "title": bead_id, "status": status, "type": "task"}


def convoy_show(convoy_id, created_at):
    return json.dumps([{"id": convoy_id, "created_at": created_at}])


class FakeGC:
    """Scripted stand-in for the ``gc`` binary."""

    def __init__(self):
        self.seen = []
        self.root_metadata = {}
        # Lookup response for the first list call; the verification list
        # defaults to it. Tests where the helper closes or creates convoys
        # set convoys_verify to the post-change open set (the list verb
        # shows open convoys only).
        self.convoys = []
        self.convoys_verify = None
        self.list_calls = 0
        self.created_at = {}
        self.status_children = {}
        self.item_ids = []
        self.new_convoy_id = "CONV-NEW"
        self.work_items = []

    def __call__(self, cmd, text=None, capture_output=None, check=None):
        self.seen.append(cmd)
        assert cmd[0] == "gc"
        if cmd[1] == "convoy":
            return self.convoy(cmd)
        assert cmd[1] == "bd"
        return self.beads(cmd)

    def convoy(self, cmd):
        verb = cmd[2]
        if verb == "list":
            assert cmd[3:6] == ["--rig", RIG, "--json"]
            self.list_calls += 1
            if self.list_calls > 1 and self.convoys_verify is not None:
                return subprocess_result(convoy_list_payload(self.convoys_verify))
            return subprocess_result(convoy_list_payload(self.convoys))
        if verb == "create":
            assert cmd[-1] == "--json"
            return subprocess_result(
                json.dumps({"ok": True, "convoy_id": self.new_convoy_id, "title": cmd[3]})
            )
        if verb == "status":
            children = self.status_children.get(cmd[3], [])
            return subprocess_result(status_payload(children))
        if verb == "close":
            return subprocess_result(json.dumps({"ok": True, "convoy_id": cmd[3]}))
        raise AssertionError(f"unexpected convoy verb: {cmd}")

    def beads(self, cmd):
        verb = cmd[2]
        if verb == "show":
            if cmd[3] == ROOT:
                return subprocess_result(root_show(self.root_metadata))
            return subprocess_result(convoy_show(cmd[3], self.created_at.get(cmd[3])))
        if verb == "create":
            return subprocess_result(json.dumps({"id": self.item_ids.pop(0)}))
        if verb == "update":
            # Simulate the write so the helper's re-read sees it.
            args = cmd[4:]
            while args:
                flag, args = args[0], args[1:]
                if flag == "--set-metadata" and args:
                    pair, args = args[0], args[1:]
                    key, _, value = pair.partition("=")
                    if cmd[3] == ROOT:
                        self.root_metadata[key] = value
            return subprocess_result("ok")
        if verb == "close":
            return subprocess_result("ok")
        if verb == "list":
            return subprocess_result(json.dumps([{"id": item} for item in self.work_items]))
        raise AssertionError(f"unexpected beads verb: {cmd}")


def subprocess_result(stdout):
    return mock.Mock(returncode=0, stdout=stdout, stderr="")


def calls(fake, *prefix):
    return [cmd for cmd in fake.seen if cmd[: len(prefix)] == list(prefix)]


def specs(entries=2):
    return [
        script.ItemSpec(title=f"item {index}", description=f"work {index}")
        for index in range(entries)
    ]


def run_decompose(fake):
    with mock.patch("subprocess.run", side_effect=fake):
        return script.decompose(
            script.Runner(), root=ROOT, rig=RIG, specs=specs(), convoy_title=TITLE
        )


class MissTests(unittest.TestCase):
    def test_miss_creates_items_then_convoy_then_handoff_in_order(self) -> None:
        fake = FakeGC()
        fake.item_ids = ["BACK-1", "BACK-2"]
        # Nothing to reuse on lookup; the fresh convoy appears on verify.
        fake.convoys = []
        fake.convoys_verify = [convoy_entry("CONV-NEW", total=2)]
        fake.status_children = {"CONV-NEW": [child("BACK-1"), child("BACK-2")]}
        fake.work_items = ["BACK-1", "BACK-2"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-NEW")
        self.assertFalse(result["reused"])
        self.assertEqual(result["member_ids"], ["BACK-1", "BACK-2"])
        creates = calls(fake, "gc", "bd", "create")
        self.assertEqual(len(creates), 2)
        self.assertEqual(creates[0][4], "item 0")
        self.assertEqual(creates[1][4], "item 1")
        metadata = json.loads(creates[0][creates[0].index("--metadata") + 1])
        self.assertEqual(metadata["build.workflow_root"], ROOT)
        convoy_creates = calls(fake, "gc", "convoy", "create")
        self.assertEqual(len(convoy_creates), 1)
        self.assertEqual(convoy_creates[0][3:6], [TITLE, "BACK-1", "BACK-2"])
        updates = calls(fake, "gc", "bd", "update")
        self.assertEqual(len(updates), 1)
        self.assertIn("gc.input_convoy_id=CONV-NEW", updates[0])
        self.assertIn("gc.build.implementation_convoy_id=CONV-NEW", updates[0])
        order = [fake.seen.index(cmd) for cmd in (*creates, *convoy_creates, *updates)]
        self.assertEqual(order, sorted(order))
        self.assertEqual(calls(fake, "gc", "bd", "close"), [])
        self.assertEqual(calls(fake, "gc", "convoy", "close"), [])

    def test_miss_passes_labels_acceptance_and_metadata_through(self) -> None:
        fake = FakeGC()
        fake.item_ids = ["BACK-1", "BACK-2"]
        fake.convoys = []
        fake.convoys_verify = [convoy_entry("CONV-NEW", total=2)]
        fake.status_children = {"CONV-NEW": [child("BACK-1"), child("BACK-2")]}
        fake.work_items = ["BACK-1", "BACK-2"]
        rich = [
            script.ItemSpec(
                title="rich",
                description="work",
                type="bug",
                priority="P1",
                labels=["a", "b"],
                metadata={"plan.section": "s1"},
                acceptance_criteria=["done", "documented"],
            ),
            script.ItemSpec(title="plain", description="work"),
        ]

        with mock.patch("subprocess.run", side_effect=fake):
            script.decompose(script.Runner(), root=ROOT, rig=RIG, specs=rich, convoy_title=TITLE)

        creates = calls(fake, "gc", "bd", "create")
        self.assertIn("--acceptance", creates[0])
        self.assertIn("- done\n- documented", creates[0])
        self.assertIn("--labels", creates[0])
        self.assertIn("a,b", creates[0])
        metadata = json.loads(creates[0][creates[0].index("--metadata") + 1])
        self.assertEqual(metadata["plan.section"], "s1")
        self.assertEqual(metadata["build.workflow_root"], ROOT)
        self.assertNotIn("--acceptance", creates[1])
        self.assertNotIn("--labels", creates[1])


class HandoffTests(unittest.TestCase):
    def test_handoff_hit_creates_nothing_and_repairs_disagreeing_key(self) -> None:
        fake = FakeGC()
        fake.root_metadata = {
            "gc.input_convoy_id": "CONV-OLD",
            "gc.build.implementation_convoy_id": "CONV-STALE",
        }
        fake.convoys = [convoy_entry("CONV-OLD", title="old-freeform-title")]
        fake.status_children = {"CONV-OLD": [child("BACK-1")]}
        fake.work_items = ["BACK-1"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-OLD")
        self.assertTrue(result["reused"])
        self.assertEqual(calls(fake, "gc", "bd", "create"), [])
        self.assertEqual(calls(fake, "gc", "convoy", "create"), [])
        updates = calls(fake, "gc", "bd", "update")
        self.assertEqual(len(updates), 1)
        self.assertIn("gc.input_convoy_id=CONV-OLD", updates[0])
        self.assertIn("gc.build.implementation_convoy_id=CONV-OLD", updates[0])

    def test_handoff_disagreement_keeps_oldest_and_closes_other(self) -> None:
        fake = FakeGC()
        fake.root_metadata = {
            "gc.input_convoy_id": "CONV-NEWER",
            "gc.build.implementation_convoy_id": "CONV-OLD",
        }
        fake.convoys = [
            convoy_entry("CONV-NEWER", title="freeform-a"),
            convoy_entry("CONV-OLD", title="freeform-b"),
        ]
        fake.convoys_verify = [convoy_entry("CONV-OLD", title="freeform-b")]
        fake.created_at = {
            "CONV-NEWER": "2026-12-18T19:00:02Z",
            "CONV-OLD": "2026-12-18T19:00:01Z",
        }
        fake.status_children = {
            "CONV-NEWER": [child("BACK-9")],
            "CONV-OLD": [child("BACK-1")],
        }
        fake.work_items = ["BACK-1"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-OLD")
        closes = calls(fake, "gc", "bd", "close")
        self.assertEqual(len(closes), 1)
        self.assertEqual(closes[0][3:6], ["BACK-9", "--reason", REASON])
        convoy_closes = calls(fake, "gc", "convoy", "close")
        self.assertEqual([cmd[3] for cmd in convoy_closes], ["CONV-NEWER"])
        updates = calls(fake, "gc", "bd", "update")
        self.assertIn("gc.input_convoy_id=CONV-OLD", updates[0])
        self.assertIn("gc.build.implementation_convoy_id=CONV-OLD", updates[0])

    def test_handoff_tie_breaks_on_lexical_id(self) -> None:
        fake = FakeGC()
        fake.root_metadata = {
            "gc.input_convoy_id": "CONV-B",
            "gc.build.implementation_convoy_id": "CONV-A",
        }
        fake.convoys = [convoy_entry("CONV-B"), convoy_entry("CONV-A")]
        fake.convoys_verify = [convoy_entry("CONV-A")]
        fake.created_at = {"CONV-A": "2026-12-18T19:00:01Z", "CONV-B": "2026-12-18T19:00:01Z"}
        fake.status_children = {"CONV-A": [child("BACK-1")], "CONV-B": [child("BACK-2")]}
        fake.work_items = ["BACK-1"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-A")
        convoy_closes = calls(fake, "gc", "convoy", "close")
        self.assertEqual([cmd[3] for cmd in convoy_closes], ["CONV-B"])

    def test_handoff_empty_convoy_falls_through_to_title_hit(self) -> None:
        fake = FakeGC()
        fake.root_metadata = {"gc.input_convoy_id": "CONV-EMPTY"}
        fake.convoys = [
            convoy_entry("CONV-EMPTY", total=0),
            convoy_entry("CONV-OLD", total=1),
        ]
        fake.convoys_verify = [convoy_entry("CONV-OLD", total=1)]
        fake.status_children = {"CONV-OLD": [child("BACK-1")]}
        fake.work_items = ["BACK-1"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-OLD")
        convoy_closes = calls(fake, "gc", "convoy", "close")
        self.assertEqual([cmd[3] for cmd in convoy_closes], ["CONV-EMPTY"])
        self.assertEqual(calls(fake, "gc", "bd", "close"), [])
        self.assertEqual(calls(fake, "gc", "convoy", "create"), [])

    def test_handoff_empty_convoy_with_no_title_match_creates_fresh(self) -> None:
        fake = FakeGC()
        fake.root_metadata = {"gc.input_convoy_id": "CONV-EMPTY"}
        fake.convoys = [convoy_entry("CONV-EMPTY", total=0)]
        fake.convoys_verify = [convoy_entry("CONV-NEW", total=2)]
        fake.item_ids = ["BACK-1", "BACK-2"]
        fake.status_children = {"CONV-NEW": [child("BACK-1"), child("BACK-2")]}
        fake.work_items = ["BACK-1", "BACK-2"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-NEW")
        self.assertFalse(result["reused"])
        convoy_closes = calls(fake, "gc", "convoy", "close")
        self.assertEqual([cmd[3] for cmd in convoy_closes], ["CONV-EMPTY"])


class TitleTests(unittest.TestCase):
    def test_title_hit_creates_nothing(self) -> None:
        fake = FakeGC()
        fake.convoys = [convoy_entry("CONV-OLD", total=2)]
        fake.status_children = {"CONV-OLD": [child("BACK-1"), child("BACK-2")]}
        fake.work_items = ["BACK-1", "BACK-2"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-OLD")
        self.assertEqual(result["title"], TITLE)
        self.assertTrue(result["reused"])
        self.assertEqual(calls(fake, "gc", "bd", "create"), [])
        self.assertEqual(calls(fake, "gc", "convoy", "create"), [])
        updates = calls(fake, "gc", "bd", "update")
        self.assertIn("gc.input_convoy_id=CONV-OLD", updates[0])
        self.assertIn("gc.build.implementation_convoy_id=CONV-OLD", updates[0])

    def test_title_hit_zero_members_recreates_and_closes_empty(self) -> None:
        fake = FakeGC()
        fake.convoys = [convoy_entry("CONV-EMPTY", total=0)]
        fake.convoys_verify = [convoy_entry("CONV-NEW", total=2)]
        fake.item_ids = ["BACK-1", "BACK-2"]
        fake.status_children = {"CONV-NEW": [child("BACK-1"), child("BACK-2")]}
        fake.work_items = ["BACK-1", "BACK-2"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-NEW")
        self.assertFalse(result["reused"])
        convoy_closes = calls(fake, "gc", "convoy", "close")
        self.assertEqual([cmd[3] for cmd in convoy_closes], ["CONV-EMPTY"])
        self.assertEqual(calls(fake, "gc", "bd", "close"), [])
        self.assertEqual(len(calls(fake, "gc", "convoy", "create")), 1)

    def test_several_matches_keep_oldest_and_close_rest(self) -> None:
        fake = FakeGC()
        fake.convoys = [
            convoy_entry("CONV-MID"),
            convoy_entry("CONV-NEW"),
            convoy_entry("CONV-OLD"),
        ]
        fake.convoys_verify = [convoy_entry("CONV-OLD")]
        fake.created_at = {
            "CONV-MID": "2026-12-18T19:00:02Z",
            "CONV-NEW": "2026-12-18T19:00:03Z",
            "CONV-OLD": "2026-12-18T19:00:01Z",
        }
        fake.status_children = {
            "CONV-MID": [child("BACK-2")],
            "CONV-NEW": [child("BACK-3"), child("BACK-4", status="closed")],
            "CONV-OLD": [child("BACK-1")],
        }
        fake.work_items = ["BACK-1"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-OLD")
        closes = calls(fake, "gc", "bd", "close")
        self.assertEqual(sorted(cmd[3] for cmd in closes), ["BACK-2", "BACK-3"])
        for cmd in closes:
            self.assertEqual(cmd[4:6], ["--reason", REASON])
        convoy_closes = calls(fake, "gc", "convoy", "close")
        self.assertEqual(sorted(cmd[3] for cmd in convoy_closes), ["CONV-MID", "CONV-NEW"])

    def test_other_roots_convoy_is_never_closed(self) -> None:
        fake = FakeGC()
        other_title = "build-fi-other-implementation"
        fake.convoys = [
            convoy_entry("CONV-OTHER", title=other_title),
            convoy_entry("CONV-OLD"),
        ]
        fake.created_at = {
            "CONV-OTHER": "2026-12-18T18:00:00Z",
            "CONV-OLD": "2026-12-18T19:00:01Z",
        }
        fake.status_children = {
            "CONV-OTHER": [child("BACK-9")],
            "CONV-OLD": [child("BACK-1")],
        }
        fake.work_items = ["BACK-1"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-OLD")
        closed = [cmd[3] for cmd in calls(fake, "gc", "convoy", "close")]
        self.assertNotIn("CONV-OTHER", closed)
        closed_items = [cmd[3] for cmd in calls(fake, "gc", "bd", "close")]
        self.assertNotIn("BACK-9", closed_items)

    def test_unrelated_open_convoy_is_never_closed(self) -> None:
        fake = FakeGC()
        fake.convoys = [
            convoy_entry("CONV-SPRINT", title="sprint-42"),
            convoy_entry("CONV-OLD"),
        ]
        fake.status_children = {
            "CONV-SPRINT": [child("BACK-9")],
            "CONV-OLD": [child("BACK-1")],
        }
        fake.work_items = ["BACK-1"]

        result = run_decompose(fake)

        self.assertEqual(result["convoy_id"], "CONV-OLD")
        self.assertEqual(calls(fake, "gc", "convoy", "close"), [])
        self.assertEqual(calls(fake, "gc", "bd", "close"), [])


class AssertTests(unittest.TestCase):
    def test_competing_convoy_fails_without_writing_handoff(self) -> None:
        fake = FakeGC()
        # Handoff names an old-title convoy while a same-title stranger that
        # no lookup selected stays open: the helper must fail, not record.
        fake.root_metadata = {"gc.input_convoy_id": "CONV-OLD"}
        fake.convoys = [
            convoy_entry("CONV-OLD", title="old-freeform-title"),
            convoy_entry("CONV-RIVAL"),
        ]
        fake.status_children = {
            "CONV-OLD": [child("BACK-1")],
            "CONV-RIVAL": [child("BACK-2")],
        }
        fake.work_items = ["BACK-1"]

        with mock.patch("subprocess.run", side_effect=fake):
            with self.assertRaisesRegex(script.DecomposeError, "ASSERT_ONE_OPEN_CONVOY"):
                script.decompose(
                    script.Runner(), root=ROOT, rig=RIG, specs=specs(), convoy_title=TITLE
                )

        self.assertEqual(calls(fake, "gc", "bd", "update"), [])

    def test_outside_item_fails_without_writing_handoff(self) -> None:
        fake = FakeGC()
        fake.convoys = [convoy_entry("CONV-OLD")]
        fake.status_children = {"CONV-OLD": [child("BACK-1")]}
        fake.work_items = ["BACK-1", "BACK-ORPHAN"]

        with mock.patch("subprocess.run", side_effect=fake):
            with self.assertRaisesRegex(script.DecomposeError, "ASSERT_NO_OUTSIDE_ITEMS"):
                script.decompose(
                    script.Runner(), root=ROOT, rig=RIG, specs=specs(), convoy_title=TITLE
                )

        self.assertEqual(calls(fake, "gc", "bd", "update"), [])

    def test_create_output_parser_accepts_pretty_and_compact_forms(self) -> None:
        self.assertEqual(script.parse_create_id('{"id": "BACK-1"}', "create"), "BACK-1")
        self.assertEqual(
            script.parse_create_id('created issue\n{"id": "BACK-1"}\n', "create"), "BACK-1"
        )
        self.assertEqual(
            script.parse_create_id('{"ok": true, "convoy_id": "CONV-1"}', "create"), "CONV-1"
        )
        with self.assertRaises(script.DecomposeError):
            script.parse_create_id("no json here", "create")


class SpecTests(unittest.TestCase):
    def test_specs_reject_missing_title_and_description(self) -> None:
        with self.assertRaisesRegex(script.DecomposeError, "title"):
            script.parse_item_spec({"description": "work"}, 0)
        with self.assertRaisesRegex(script.DecomposeError, "description"):
            script.parse_item_spec({"title": "item"}, 0)

    def test_specs_reject_bad_priority_and_unknown_keys(self) -> None:
        with self.assertRaisesRegex(script.DecomposeError, "priority"):
            script.parse_item_spec({"title": "t", "description": "d", "priority": "9"}, 0)
        with self.assertRaisesRegex(script.DecomposeError, "unknown keys"):
            script.parse_item_spec({"title": "t", "description": "d", "titel": "x"}, 0)

    def test_specs_reject_conflicting_workflow_root_tag(self) -> None:
        parsed = script.parse_item_spec(
            {"title": "t", "description": "d", "metadata": {"build.workflow_root": "fi-other"}}, 0
        )
        with self.assertRaisesRegex(script.DecomposeError, "conflicts with --root"):
            script.check_root_tag([parsed], ROOT)

    def test_load_specs_rejects_empty_list_and_bad_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = pathlib.Path(tmp) / "empty.json"
            empty.write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(script.DecomposeError, "non-empty"):
                script.load_specs(empty)
            broken = pathlib.Path(tmp) / "broken.json"
            broken.write_text("{nope", encoding="utf-8")
            with self.assertRaisesRegex(script.DecomposeError, "not valid JSON"):
                script.load_specs(broken)
            with self.assertRaisesRegex(script.DecomposeError, "cannot read"):
                script.load_specs(pathlib.Path(tmp) / "missing.json")


class MainTests(unittest.TestCase):
    def test_main_returns_one_for_unreadable_specs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code = script.main(
                ["--root", ROOT, "--rig", RIG, "--items", str(pathlib.Path(tmp) / "no.json")]
            )
        self.assertEqual(code, 1)

    def test_main_rejects_empty_root_and_rig(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            specs_path = pathlib.Path(tmp) / "specs.json"
            specs_path.write_text('[{"title": "t", "description": "d"}]', encoding="utf-8")
            self.assertEqual(
                script.main(["--root", " ", "--rig", RIG, "--items", str(specs_path)]), 1
            )
            self.assertEqual(
                script.main(["--root", ROOT, "--rig", " ", "--items", str(specs_path)]), 1
            )


if __name__ == "__main__":
    unittest.main()
