Use the built-in Gas City `create-beads` decomposition flow.

Create task beads or a decomposition artifact from the approved requirements
and implementation plan. Preserve traceability from each work item back to the
relevant acceptance criteria and plan section, and record the implementation convoy
that the `implement` formula will drain.

Create the decomposition artifact at the path recorded on the workflow root
bead as `gc.build.decomposition_path` (fallback
`gc.var.decomposition_path`). The artifact must be Markdown with YAML front
matter, not JSON. Its front matter must declare
`schema: gc.build.decomposition.v1`, the workflow id/formula, the methodology
pack/name, the producer formula/stage/attempt, `status`, and `trace` with
upstream and coverage entries. Include a Markdown coverage table whose
ID/status pairs exactly match `trace.coverage`.
The validator only recognizes a Markdown table with an `ID` column and a
`Status` column. Use this shape:

| ID | Status |
| --- | --- |
| REQ-001 | covered |

Use mapping objects for front matter; do not use scalar shortcuts such as
`workflow: build-basic`. The top-level YAML shape must be:

- `schema: gc.build.decomposition.v1`
- `workflow: {id: <workflow-root-id>, formula: build-basic}`
- `methodology: {pack: gascity, name: build-basic}`
- `producer: {formula: build-basic, stage: decompose, attempt: <positive integer>}`
- `status: approved` or another schema-allowed status
- `trace: {upstream: [...], coverage: [...]}`

Trace front matter must use the validator shape exactly:

- `trace.upstream[]` entries must include `path` and `hash`; do not use
  `id`/`title`/`type` entries as the upstream shape.
- For the requirements and plan artifacts, use their recorded paths and
  scheme-qualified hashes such as `sha256:<digest>` or `git:<revision>`.
- If an upstream entry lists `ids`, every listed id must appear exactly once in
  `trace.coverage` and in the Markdown coverage table with the same status.
- Coverage statuses are not artifact statuses. Use `covered` for satisfied
  requirements; do not use `approved` in `trace.coverage[].status` or the
  Markdown coverage table.

Include the required schema sections:

- Summary
- Selected Downstream Formulas
- Implementation Convoy
- Work Items

Create work-item beads first, then create a new implementation convoy for those
work units. Do not reuse the source or launch convoy from `gc.var.convoy_id`.

Every work item must end in a commit: the implementation lane closes an item
only when its worktree holds a commit past the base. A plan step that changes
no file (reproduce a baseline, verify, gather PR evidence) is never its own work item;
fold it into the first item it serves as an acceptance check.

**Separate drain: no `blocks` edges between work items (gp-7zif9).** When the
workflow root's `gc.var.drain_policy` is `separate` (the default), the drain
starts every item root at once. It holds a dependent item only until its
blocker's item workflow closes, pass or fail, not until the blocker itself
closes. When the blocker's item fails, the dependent is released with its
blocker still open: worktree preparation fails `dependency_open`, implement
then fails `missing_worktree`, and workflow cleanup force-closes the items
while the source stays open (gl-8ecj9p). So, for a separate drain:

- Never create a `blocks` edge between two work items of this implementation
  convoy. Do not run `gc bd dep add` or `gc bd dep <id> --blocks <id>` between
  them, and do not pass `--deps` naming another work item of this build to
  `gc bd create`.
- Fold work that must follow other work in this build into ONE work item. Its
  description lists the tasks as a numbered list in execution order (the
  evidence first, then the fix) and says that the item runs them in that
  order. Never split ordered tasks across items and never encode their order
  as bead edges.
- Independent tasks, where neither needs the other's result, may stay
  separate work items, with no edge between them.
- After the helper below prints its JSON, read each member id from it with
  `gc bd show <member-id> --json` (unwrap a one-element list). No entry in
  its `dependencies` may name another member with
  `dependency_type=blocks`: the helper never creates one. If one does,
  remove it with `gc bd dep remove <member-id> <other-member-id>`.
- In the decomposition artifact's Implementation Convoy section, state
  `Dependency edges among members: none.`

Create the work items and the implementation convoy with the pack helper,
never by hand. A retry cannot find a hand-created convoy (its title is
freeform), which is how retried decompositions orphaned convoys.

1. Author the item specs as a JSON list, one entry per work item, honoring
   the separate-drain rules above: fold ordered work into one entry and keep
   independent work in separate entries. Each entry has `title` and
   `description` plus optional `type` (default `task`), `priority`
   (default `2`), `labels`, `metadata`, and `acceptance_criteria`. Do not
   set `build.workflow_root` in a spec: the helper tags every item with the
   workflow root itself. Never put `gc.*` workflow keys (`gc.root_bead_id`,
   `gc.kind`, `gc.formula_contract`) on a work item: on a split-store city
   they make it a graph-class bead, and creation refuses it ("would mint a
   graph-class bead"). The convoy below and the root's `gc.input_convoy_id`
   already link the work items to the root. Write the list to a specs file
   next to the decomposition artifact.
2. Run the helper:
   `{{pack_root}}/assets/scripts/decompose_convoy.py --root <workflow-root-id> --rig <rig> --items <specs-file>`
   (`<rig>` is the `gc.var.rig_name` value on the workflow root). It reuses
   the earlier attempt's convoy when one exists and repairs the root
   handoff to it, else creates the items and the convoy under the
   deterministic title `build-<workflow-root-id>-implementation` and
   records both handoff keys. It exits nonzero without recording handoff
   when its checks fail: fix the cause it names and run it again rather
   than creating beads by hand.
3. Paste its JSON (`convoy_id`, `title`, `member_ids`, `reused`) into the
   decomposition artifact's Implementation Convoy section, and state
   `Dependency edges among members: none.`

Do not create an empty convoy. Do not call `gc convoy add` for newly-created beads.
The freshly-created IDs may not be visible to that path yet.

Record the decomposition output on the workflow root bead with
`gc bd update "<workflow-root-id>" --set-metadata "gc.build.decomposition_path=<absolute path>"`.
Do not use `gc bd update --metadata 'key=value'`; `--metadata` only accepts a JSON
object.

The helper records both `gc.input_convoy_id` and
`gc.build.implementation_convoy_id` on the workflow root itself.

before closing, verify both metadata fields exist on the workflow root and equal
the `convoy_id` from the helper's JSON.
Before closing this step, set the claimed step outcome with
`gc bd update "<claimed-step-id>" --set-metadata "gc.outcome=pass"`, then close
with `gc bd close "<claimed-step-id>" --reason "<concise reason>"`. Do not pass
`--metadata` or `--set-metadata` to `gc bd close`.

Artifact validation: this stage is gated by the pack-owned `build-artifact-valid.sh` check, which validates the artifact recorded at `gc.build.decomposition_path` (fallback `gc.var.decomposition_path`) against schema `gc.build.decomposition.v1`. On repair attempts (`gc.attempt` greater than 1), read the validator errors from `gc.attempt_log` on the validation loop control bead (the dependent of this step bead) and repair the artifact in place instead of rewriting it. Two bounded repair attempts follow the first failure; exhausting them closes this stage with `gc.outcome=fail` and machine-readable validation errors that block downstream stages. Never ask questions in headless mode; record unresolved ambiguity inside the artifact.
