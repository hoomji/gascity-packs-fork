#!/usr/bin/env python3
"""Deterministic implementation-convoy lookup, create, and handoff.

Build-basic ``decompose`` runs this helper instead of creating work items
and the implementation convoy freehand, so a retried decomposition reuses
the earlier attempt's set instead of orphaning it as a ROOTLESS CONVOY row.

Lookup order (before any create):

1. Handoff hit: the workflow root's ``gc.input_convoy_id`` and
   ``gc.build.implementation_convoy_id`` name a still-open convoy. The
   survivor is the oldest of the named open convoys; both keys are repaired
   to it and any other named open convoy is closed with its open members.
2. Title hit: an open convoy already carries the deterministic title
   ``build-<root>-implementation``. This step reads no root metadata, so it
   covers retries whose earlier attempt died before recording the handoff.
   The survivor is the oldest open match; extra matches are closed with
   their open members.
3. Miss: create the work items from ``--items``, create the convoy under
   the deterministic title, verify it through ``gc convoy list``, then
   record both handoff keys on the root.

A convoy with zero open members is never adopted: it is closed and the
lookup treats it as a miss. Every open member closed as superseded gets
reason ``duplicate of <survivor-id> from retried decomposition``.

Before writing handoff the helper asserts one open convoy for the title,
no open ``build.workflow_root=<root>`` item outside the survivor, and
after the write that both handoff keys equal the survivor id. Any failed
assert exits nonzero without recording handoff, so a half-finished retry
stays visibly failed instead of recording a lie; running the helper again
recovers every failure state except open items left outside any convoy
(a window the plan leaves to a human: close the orphans, rerun).

Only ``gc convoy list`` takes ``--rig``. Every other ``gc`` invocation
resolves its store the way the manual flow does (working directory and
bead-id routing), which keeps the helper identical for a rig worktree and
for the single-store scratch cities the regression test stands up.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HANDOFF_KEYS = ("gc.input_convoy_id", "gc.build.implementation_convoy_id")
WORKFLOW_ROOT_TAG = "build.workflow_root"
DUPLICATE_REASON_TEMPLATE = "duplicate of {survivor} from retried decomposition"
VALID_PRIORITIES = {"0", "1", "2", "3", "4", "P0", "P1", "P2", "P3", "P4"}
SPEC_KEYS = frozenset(
    {"title", "description", "type", "priority", "labels", "metadata", "acceptance_criteria"}
)


class DecomposeError(Exception):
    pass


@dataclass
class ItemSpec:
    title: str
    description: str
    type: str = "task"
    priority: str = "2"
    labels: list[str] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)
    acceptance_criteria: list[str] = field(default_factory=list)


def log(message: str) -> None:
    print(f"decompose_convoy: {message}", file=sys.stderr)


def shell_join(args: list[str]) -> str:
    import shlex

    return " ".join(shlex.quote(arg) for arg in args)


class Runner:
    """Shell out to ``gc`` the way the manual decompose flow does.

    ``--rig`` is passed only to ``convoy list``: create, show, update,
    close, and status resolve their store from the working directory and
    bead-id routing, exactly as the prompt's commands do.
    """

    def run_bd(self, args: list[str]) -> str:
        return self.run(["gc", "bd", *args])

    def run_convoy(self, args: list[str]) -> str:
        return self.run(["gc", "convoy", *args])

    def run(self, cmd: list[str]) -> str:
        try:
            proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
        except FileNotFoundError as exc:
            raise DecomposeError(f"gc binary not found on PATH: {exc}") from exc
        if proc.returncode != 0:
            stderr = proc.stderr.strip()
            raise DecomposeError(f"command failed ({proc.returncode}): {shell_join(cmd)}\n{stderr}")
        return proc.stdout


def parse_json_output(output: str, what: str) -> Any:
    """Parse ``gc`` JSON output, tolerating a leading human line.

    ``gc bd create`` prints either a bare object or a short human line
    followed by the object; every other JSON verb prints bare JSON. Scan
    for the first ``[`` or ``{`` so both shapes parse.
    """
    starts = [index for index in (output.find("["), output.find("{")) if index >= 0]
    if not starts:
        raise DecomposeError(f"{what} output did not contain JSON: {output!r}")
    start = min(starts)
    try:
        data, _ = json.JSONDecoder().raw_decode(output[start:])
    except json.JSONDecodeError as exc:
        raise DecomposeError(f"{what} output did not contain valid JSON: {output!r}") from exc
    return data


def check_ok(data: Any, what: str) -> None:
    if isinstance(data, dict) and data.get("ok") is False:
        error = data.get("error") or {}
        if isinstance(error, dict):
            detail = error.get("message") or error.get("code") or error
        else:
            detail = error
        raise DecomposeError(f"{what} reported failure: {detail}")


def string_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DecomposeError(f"{field_name} must be a list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise DecomposeError(f"{field_name} must contain only non-empty strings")
        out.append(item.strip())
    return out


def metadata_map(value: Any, field_name: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise DecomposeError(f"{field_name} must be a mapping")
    out: dict[str, str] = {}
    for key, val in value.items():
        if not isinstance(key, str) or not key.strip():
            raise DecomposeError(f"{field_name} keys must be non-empty strings")
        out[key.strip()] = str(val)
    return out


def required_string(raw: dict[str, Any], field_name: str, item_name: str) -> str:
    value = raw.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise DecomposeError(f"{item_name}: missing required string field {field_name}")
    return value.strip()


def parse_item_spec(raw: Any, index: int) -> ItemSpec:
    name = f"items[{index}]"
    if not isinstance(raw, dict):
        raise DecomposeError(f"{name} must be a mapping")
    unknown = set(raw) - SPEC_KEYS
    if unknown:
        raise DecomposeError(
            f"{name}: unknown keys {sorted(unknown)}; allowed keys are {sorted(SPEC_KEYS)}"
        )
    item_type = str(raw.get("type", "task")).strip()
    if not item_type:
        raise DecomposeError(f"{name}: type must be a non-empty string")
    priority = str(raw.get("priority", "2")).strip()
    if priority not in VALID_PRIORITIES:
        raise DecomposeError(f"{name}: priority must be 0-4 or P0-P4")
    return ItemSpec(
        title=required_string(raw, "title", name),
        description=required_string(raw, "description", name),
        type=item_type,
        priority=priority,
        labels=string_list(raw.get("labels"), f"{name}.labels"),
        metadata=metadata_map(raw.get("metadata"), f"{name}.metadata"),
        acceptance_criteria=string_list(raw.get("acceptance_criteria"), f"{name}.acceptance_criteria"),
    )


def load_specs(path: Path) -> list[ItemSpec]:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DecomposeError(f"cannot read items file {path}: {exc}") from exc
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise DecomposeError(f"items file {path} is not valid JSON: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise DecomposeError(f"items file {path} must be a non-empty JSON list of work items")
    return [parse_item_spec(entry, index) for index, entry in enumerate(raw)]


def check_root_tag(specs: list[ItemSpec], root: str) -> None:
    for index, spec in enumerate(specs):
        tagged = spec.metadata.get(WORKFLOW_ROOT_TAG)
        if tagged is not None and tagged != root:
            raise DecomposeError(
                f"items[{index}]: {WORKFLOW_ROOT_TAG}={tagged!r} conflicts with --root {root!r}"
            )


def show_bead(runner: Runner, bead_id: str) -> dict[str, Any]:
    output = runner.run_bd(["show", bead_id, "--json"])
    data = parse_json_output(output, f"show {bead_id}")
    if isinstance(data, list):
        if not data or not isinstance(data[0], dict):
            raise DecomposeError(f"show {bead_id} returned no bead")
        return data[0]
    if isinstance(data, dict):
        return data
    raise DecomposeError(f"show {bead_id} returned unexpected JSON")


def read_handoff(runner: Runner, root: str) -> dict[str, str]:
    bead = show_bead(runner, root)
    metadata = bead.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise DecomposeError(f"root {root} has non-object metadata")
    handoff: dict[str, str] = {}
    for key in HANDOFF_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            handoff[key] = value.strip()
    return handoff


def convoy_list(runner: Runner, rig: str) -> list[dict[str, Any]]:
    output = runner.run_convoy(["list", "--rig", rig, "--json"])
    data = parse_json_output(output, "convoy list")
    check_ok(data, "convoy list")
    convoys = data.get("convoys") if isinstance(data, dict) else data
    if not isinstance(convoys, list):
        raise DecomposeError("convoy list returned unexpected JSON")
    entries: list[dict[str, Any]] = []
    for entry in convoys:
        if not isinstance(entry, dict) or not entry.get("id"):
            raise DecomposeError("convoy list returned an entry without an id")
        entries.append(entry)
    return entries


def convoy_status(runner: Runner, convoy_id: str) -> dict[str, Any]:
    output = runner.run_convoy(["status", convoy_id, "--json"])
    data = parse_json_output(output, f"convoy status {convoy_id}")
    check_ok(data, f"convoy status {convoy_id}")
    if not isinstance(data, dict):
        raise DecomposeError(f"convoy status {convoy_id} returned unexpected JSON")
    return data


def status_children(status: dict[str, Any]) -> list[dict[str, Any]]:
    children = status.get("children") or []
    if not isinstance(children, list):
        return []
    return [child for child in children if isinstance(child, dict) and child.get("id")]


def open_member_count(runner: Runner, entry: dict[str, Any]) -> int:
    progress = entry.get("progress") or {}
    if isinstance(progress, dict):
        total = progress.get("total")
        closed = progress.get("closed")
        if isinstance(total, int) and isinstance(closed, int):
            return max(0, total - closed)
    children = status_children(convoy_status(runner, str(entry["id"])))
    return sum(1 for child in children if child.get("status") == "open")


def parse_created_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def oldest_first(runner: Runner, convoy_ids: list[str]) -> list[str]:
    """Order convoy ids oldest-first by bead ``created_at``, lexical tie-break.

    A convoy whose ``created_at`` is missing or unparsable sorts last, so a
    dateless convoy never beats a dated one; mutual datelessness falls back
    to the lexical id order.
    """
    if len(convoy_ids) < 2:
        return list(convoy_ids)
    fallback = datetime.max.replace(tzinfo=timezone.utc)
    stamped: list[tuple[datetime, str]] = []
    for convoy_id in convoy_ids:
        bead = show_bead(runner, convoy_id)
        stamped.append((parse_created_at(bead.get("created_at")) or fallback, convoy_id))
    stamped.sort(key=lambda item: (item[0] == fallback, item[0], item[1]))
    return [convoy_id for _, convoy_id in stamped]


def close_empty_convoy(runner: Runner, convoy_id: str) -> None:
    output = runner.run_convoy(["close", convoy_id, "--json"])
    check_ok(parse_json_output(output, f"convoy close {convoy_id}"), f"convoy close {convoy_id}")
    log(f"closed empty convoy {convoy_id}")


def close_extra_convoy(runner: Runner, convoy_id: str, survivor_id: str) -> None:
    reason = DUPLICATE_REASON_TEMPLATE.format(survivor=survivor_id)
    children = status_children(convoy_status(runner, convoy_id))
    closed_members = 0
    for child in children:
        if child.get("status") != "open":
            continue
        runner.run_bd(["close", str(child["id"]), "--reason", reason])
        closed_members += 1
    output = runner.run_convoy(["close", convoy_id, "--json"])
    check_ok(parse_json_output(output, f"convoy close {convoy_id}"), f"convoy close {convoy_id}")
    log(f"closed extra convoy {convoy_id} and {closed_members} open member(s): {reason}")


def parse_create_id(output: str, what: str) -> str:
    data = parse_json_output(output, what)
    if not isinstance(data, dict):
        raise DecomposeError(f"{what} JSON was not an object: {output!r}")
    bead_id = str(data.get("id") or data.get("bead_id") or data.get("convoy_id") or "").strip()
    if not bead_id:
        raise DecomposeError(f"{what} JSON missing id: {output!r}")
    return bead_id


def create_items(runner: Runner, specs: list[ItemSpec], root: str) -> list[str]:
    ids: list[str] = []
    for spec in specs:
        metadata = {WORKFLOW_ROOT_TAG: root, **spec.metadata}
        args = [
            "create",
            "--json",
            spec.title,
            "-t",
            spec.type,
            "-p",
            spec.priority,
            "--description",
            spec.description,
            "--metadata",
            json.dumps(metadata, sort_keys=True),
        ]
        if spec.acceptance_criteria:
            args.extend(
                ["--acceptance", "\n".join(f"- {criterion}" for criterion in spec.acceptance_criteria)]
            )
        if spec.labels:
            args.extend(["--labels", ",".join(dict.fromkeys(spec.labels))])
        output = runner.run_bd(args)
        bead_id = parse_create_id(output, f"create item {spec.title!r}")
        ids.append(bead_id)
    log(f"created {len(ids)} work item(s): {', '.join(ids)}")
    return ids


def create_convoy(runner: Runner, title: str, member_ids: list[str]) -> str:
    output = runner.run_convoy(["create", title, *member_ids, "--json"])
    data = parse_json_output(output, "convoy create")
    check_ok(data, "convoy create")
    if not isinstance(data, dict):
        raise DecomposeError("convoy create JSON was not an object")
    convoy_id = str(data.get("convoy_id") or data.get("id") or "").strip()
    if not convoy_id:
        raise DecomposeError(f"convoy create JSON missing convoy id: {output!r}")
    log(f"created convoy {convoy_id} ({title})")
    return convoy_id


def write_handoff(runner: Runner, root: str, convoy_id: str) -> None:
    args = ["update", root]
    for key in HANDOFF_KEYS:
        args.extend(["--set-metadata", f"{key}={convoy_id}"])
    runner.run_bd(args)
    log(f"recorded handoff on {root}: both keys -> {convoy_id}")


def partition_open_candidates(
    runner: Runner, entries: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    viable: list[dict[str, Any]] = []
    empty: list[dict[str, Any]] = []
    for entry in entries:
        if open_member_count(runner, entry) > 0:
            viable.append(entry)
        else:
            empty.append(entry)
    return viable, empty


def resolve_handoff_survivor(
    runner: Runner,
    handoff: dict[str, str],
    open_convoys: list[dict[str, Any]],
    closed: set[str],
) -> str | None:
    """Oldest handoff-named open convoy, or None when the handoff misses.

    Empty handoff-named convoys are closed and skipped; when both keys name
    different open convoys the loser is closed with its open members. A
    handoff-named convoy is this root's set whatever its title, so the
    same-title confinement does not apply here. Every convoy closed here is
    recorded in ``closed`` so the title step never closes it again.
    """
    named = [convoy_id for convoy_id in dict.fromkeys(handoff.values()) if convoy_id]
    by_id = {str(entry["id"]): entry for entry in open_convoys if str(entry["id"]) not in closed}
    candidates = [by_id[convoy_id] for convoy_id in named if convoy_id in by_id]
    viable, empty = partition_open_candidates(runner, candidates)
    for entry in empty:
        close_empty_convoy(runner, str(entry["id"]))
        closed.add(str(entry["id"]))
    if not viable:
        return None
    ordered = oldest_first(runner, [str(entry["id"]) for entry in viable])
    survivor = ordered[0]
    for loser in ordered[1:]:
        close_extra_convoy(runner, loser, survivor)
        closed.add(loser)
    return survivor


def resolve_title_survivor(
    runner: Runner, convoy_title: str, open_convoys: list[dict[str, Any]], closed: set[str]
) -> str | None:
    """Oldest open convoy carrying the deterministic title, or None on miss.

    Empty matches are closed and skipped; extra non-empty matches are closed
    with their open members. Closing is confined to same-title matches, so
    an unrelated root's convoy is never touched. Convoys the handoff step
    already closed are skipped: both steps share one list snapshot.
    """
    matches = [
        entry
        for entry in open_convoys
        if entry.get("title") == convoy_title and str(entry["id"]) not in closed
    ]
    viable, empty = partition_open_candidates(runner, matches)
    for entry in empty:
        close_empty_convoy(runner, str(entry["id"]))
        closed.add(str(entry["id"]))
    if not viable:
        return None
    ordered = oldest_first(runner, [str(entry["id"]) for entry in viable])
    survivor = ordered[0]
    for loser in ordered[1:]:
        close_extra_convoy(runner, loser, survivor)
        closed.add(loser)
    return survivor


def assert_single_open_convoy(
    runner: Runner, rig: str, survivor: str, convoy_title: str
) -> dict[str, Any]:
    open_convoys = [entry for entry in convoy_list(runner, rig) if entry.get("status") == "open"]
    matches = [entry for entry in open_convoys if entry.get("title") == convoy_title]
    if any(str(entry["id"]) != survivor for entry in matches):
        rivals = sorted(str(entry["id"]) for entry in matches if str(entry["id"]) != survivor)
        raise DecomposeError(
            f"ASSERT_ONE_OPEN_CONVOY: open convoy(s) {rivals} compete with survivor {survivor}"
        )
    survivor_entries = [entry for entry in open_convoys if str(entry["id"]) == survivor]
    if not survivor_entries:
        raise DecomposeError(f"ASSERT_ONE_OPEN_CONVOY: survivor {survivor} is not open")
    return survivor_entries[0]


def assert_no_outside_items(
    runner: Runner, root: str, survivor: str, member_ids: list[str]
) -> None:
    output = runner.run_bd(
        ["list", "--metadata-field", f"{WORKFLOW_ROOT_TAG}={root}", "--status", "open", "--json"]
    )
    data = parse_json_output(output, "work item list")
    items = data if isinstance(data, list) else data.get("items", [])
    if not isinstance(items, list):
        raise DecomposeError("work item list returned unexpected JSON")
    members = set(member_ids)
    outside = sorted(
        str(item["id"])
        for item in items
        if isinstance(item, dict) and item.get("id") and str(item["id"]) not in members
    )
    if outside:
        raise DecomposeError(
            f"ASSERT_NO_OUTSIDE_ITEMS: open {WORKFLOW_ROOT_TAG}={root} item(s) "
            f"outside survivor {survivor}: {outside}"
        )


def assert_handoff_keys(runner: Runner, root: str, survivor: str) -> None:
    handoff = read_handoff(runner, root)
    bad = {key: handoff.get(key) for key in HANDOFF_KEYS if handoff.get(key) != survivor}
    if bad:
        raise DecomposeError(
            f"ASSERT_HANDOFF_KEYS: root {root} handoff {bad} does not equal survivor {survivor}"
        )


def decompose(
    runner: Runner, *, root: str, rig: str, specs: list[ItemSpec], convoy_title: str
) -> dict[str, Any]:
    check_root_tag(specs, root)
    handoff = read_handoff(runner, root)
    open_convoys = [entry for entry in convoy_list(runner, rig) if entry.get("status") == "open"]

    closed: set[str] = set()
    survivor = resolve_handoff_survivor(runner, handoff, open_convoys, closed)
    mode = "handoff"
    if survivor is None:
        # A handoff that names only closed, missing, or emptied convoys is
        # stale: fall through to the handoff-independent title lookup.
        survivor = resolve_title_survivor(runner, convoy_title, open_convoys, closed)
        mode = "title"
    if survivor is None:
        member_ids = create_items(runner, specs, root)
        survivor = create_convoy(runner, convoy_title, member_ids)
        mode = "created"
    else:
        log(f"reusing {mode}-hit convoy {survivor} for root {root}")

    survivor_entry = assert_single_open_convoy(runner, rig, survivor, convoy_title)
    member_ids = [str(child["id"]) for child in status_children(convoy_status(runner, survivor))]
    assert_no_outside_items(runner, root, survivor, member_ids)
    write_handoff(runner, root, survivor)
    assert_handoff_keys(runner, root, survivor)

    return {
        "convoy_id": survivor,
        "title": survivor_entry.get("title", convoy_title),
        "member_ids": member_ids,
        "reused": mode != "created",
    }


def default_convoy_title(root: str) -> str:
    return f"build-{root}-implementation"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Retry-safe build-basic decomposition: reuse the workflow root's "
            "earlier implementation convoy when one exists, else create it, "
            "then record the root handoff. Prints the survivor convoy id and "
            "member ids as JSON."
        )
    )
    parser.add_argument("--root", required=True, help="Workflow root bead id")
    parser.add_argument("--rig", required=True, help="Rig the work items land in")
    parser.add_argument(
        "--items",
        required=True,
        help=(
            "Path to a JSON list of work item specs; each entry has title and "
            "description plus optional type, priority, labels, metadata, and "
            "acceptance_criteria"
        ),
    )
    parser.add_argument(
        "--convoy-title",
        default=None,
        help="Implementation convoy title (default build-<root>-implementation)",
    )
    args = parser.parse_args(argv)
    try:
        root = args.root.strip()
        rig = args.rig.strip()
        if not root:
            raise DecomposeError("--root must be a non-empty bead id")
        if not rig:
            raise DecomposeError("--rig must be a non-empty rig name")
        convoy_title = (args.convoy_title or "").strip() or default_convoy_title(root)
        specs = load_specs(Path(args.items))
        result = decompose(Runner(), root=root, rig=rig, specs=specs, convoy_title=convoy_title)
    except DecomposeError as exc:
        print(f"decompose_convoy: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
