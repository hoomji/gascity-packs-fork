Use the built-in Gas City publish flow.

Publishing is enabled when push `{{push}}` or open_pr `{{open_pr}}` is `true`; you publish the finalized build-basic result yourself, with `git` and `gh`, in this step. If both are `false`, publishing is disabled: record a no-op publish outcome with the final artifact paths.

`push=true` and `open_pr=true` are the caller's standing authorization to publish.

Resolving the publish inputs: `push`, `open_pr` and `base_branch` are declared by
build-base, and the step's "Formula Variables" block may not list them (it lists
only the variables build-basic declares itself). When a value above is still a
literal `{{...}}` placeholder or is missing from that block, read it from the
workflow root's metadata (`gc.var.push`, `gc.var.open_pr`, `gc.var.base_branch`;
the root is this bead's `gc.root_bead_id`):
`gc bd show <root> --json | jq -r '.[0].metadata["gc.var.push"]'`. A missing key
there means the build-base default (`false`). Never fail the publish because the
block omitted these values. Read the final report and artifact paths the same
way, from the root's `gc.build.*_path` and `gc.artifact_root` metadata.
Never wait for, ask for, or record a human "approve publish" in any interaction
mode, and never close this step unpublished because a final report lists a human
approval as the next action or because no publish script exists under
`assets/scripts`: there is none, and this prompt is the publish procedure.

Own root only: every claim starts from the claimed step's `gc.root_bead_id`,
also when this session served another workflow earlier. A publisher that ran a
different root's pre-publish fixers is still standing in that root's worktree,
and nothing there belongs to this step. Before any `git` or `gh` call, resolve
the implementation worktrees in step 1 and check that the directory you work in
is one of them and that the branch you push is the branch of one of them (or the
branch you assembled from them in step 3). When it is not, publish nothing:
record `gc.publish_outcome=failed` with `gc.publish_error=worktree <path> is not
an implementation worktree of root <root id>` and close with `gc.outcome=fail`.
A publish step never closes a PR and never deletes a remote branch. A PR or a
branch that turns out to belong to another root stays as it is: name it in
`gc.publish_error` and fail this step.

Publish procedure when publishing is enabled:

1. Read `gc.root_bead_id` from your claimed step bead, then the workflow root.
   Resolve the implementation convoy id from the root: use
   `gc.build.implementation_convoy_id` when it is present and non-empty, and
   use `gc.input_convoy_id` only when that key is absent or empty (a separate
   drain restores `gc.input_convoy_id` to the launch convoy, ci-p15n, so by
   publish time it names the source bead's convoy, not the drain convoy).
   Read the member ids from `gc convoy status <convoy-id> --json` `.children`.
   That output never carries metadata, so a child shown there without `work_dir`
   proves nothing: read each member bead itself, closed ones included, with
   `gc bd show <member-id> --json | jq -r '.[0].metadata.work_dir // empty'`
   (run it from the rig checkout, whose store holds the member). Drop empties and dedupe: these are
   the implementation worktrees. Hard-fail when there are none. When
   `gc.build.implementation_convoy_id` is present, never fall through to
   `gc.input_convoy_id` because its members lack `work_dir`. The failure text
   in `gc.publish_error` names both values: `no implementation worktree
   resolvable from gc.build.implementation_convoy_id <id|missing> /
   gc.input_convoy_id <id|missing>`.
2. In every worktree, commit what the build left uncommitted before anything
   else. Review-fix edits and fixer output are approved work, not a reason to
   stop:

```bash
git -C "$WORKTREE" add -A
git -C "$WORKTREE" diff --cached --quiet || git -C "$WORKTREE" commit -m "<what the uncommitted edits did>"
```

3. One worktree: its branch is the publish branch. Several worktrees (an
   unstacked decomposition leaves one per task): assemble them onto ONE publish
   branch, in a new worktree of its own (`git worktree add`), never by switching
   a task worktree to it: the gate reads each task worktree's HEAD to check its
   commits were carried. Create a branch from the merge base the task branches share with
   `origin/<base branch>`, then cherry-pick each task branch's commits past that
   base (`git cherry-pick -x <base>..<task-branch>`; `-x` records each source
   commit, which the gate reads) in convoy member order. When a
   pick conflicts, resolve it so both tasks' approved behaviour survives; when
   that is not possible, abort that pick and fail the publish naming both tasks.
   Run the proof commands the final report records on the assembled branch; a
   red result fails the publish with the command and its output.
4. With `push=true`, push the publish branch to `origin` (never to a protected
   or base branch, never with `--force`), then confirm
   `git ls-remote origin <branch>` equals the local head.
5. With `open_pr=true`, open one PR for the publish branch against the base
   named under "PR base" below (`gh pr create --base <base> --head <branch>`),
   with a title and body drawn from the final report. `gh pr create --body`
   skips the repository's PR template, so apply it yourself: when the
   worktree has `.github/pull_request_template.md` (or
   `.github/PULL_REQUEST_TEMPLATE.md`), the body is that template with every
   section filled from the final report and `git diff --stat <base>...HEAD`
   (the whole diff, not the last commit), its headings and checklist kept,
   its HTML comments removed, and a line that does not apply left unticked;
   pass it with `--body-file`. If a PR for that head already exists, reuse it.
6. Record `gc.publish_outcome=published`, `gc.publish_branch=<branch>`,
   `gc.publish_head=<full sha>` and `gc.pr=<PR url>` on both your claimed step
   bead and the workflow root (when this publish has no PR, set `gc.pr` empty on
   both), then close with
   `gc.outcome=pass`.

When any numbered step cannot complete, record `gc.publish_outcome=failed` and
`gc.publish_error=<one line: the command and what it printed>` on your claimed
step bead and the workflow root, and close with `gc.outcome=fail`. A build whose
approved work is not on the remote is never closed `pass`.

After you close `pass`, a gate (`publish-own-branch.sh`) reads your claimed
step and the workflow root. It fails when the step carries no
`gc.publish_outcome`. A `published` result passes only when all of these hold:

- the root carries the same `gc.publish_outcome`, `gc.publish_branch`,
  `gc.publish_head` and `gc.pr` as your claimed step;
- with one implementation worktree, `gc.publish_head` is that worktree's HEAD
  (a detached worktree pushed with `git push origin HEAD:refs/heads/<branch>`
  is fine); with several, it carries every member's commits (as an ancestor, a
  clean pick, a pick whose message names its source commit as `-x` writes it,
  or a pick dropped as empty);
- every worktree recorded in step 1 is still on disk;
- `refs/remotes/origin/<branch>` in the worktree equals `gc.publish_head`. A
  `git push origin <branch>` sets it; after any other push run
  `git fetch origin <branch>`.

The gate runs once and there is no second attempt: when it fails, the publish
step fails with its message in `gc.attempt_log` on the check loop's control bead
(the bead that depends on your claimed step), and the Mayor reads it. So make
the record right the first time: read `gc.root_bead_id` from your claimed step
and record this root's own branch, head and PR. Keep the `(cherry picked
from commit <sha>)` line when you resolve a pick's conflict: it is how the gate
knows that commit was carried.

For build-basic, a finalized result can be an approved source anchor/worktree.
Do not mark publish failed or downgrade the workflow merely because the launcher
rig root was not mutated. When publishing is disabled, record a `noop` publish
result while preserving the approved build outcome.

`gc.outcome` is the workflow step outcome, not the publish mode. Never set
`gc.outcome=noop`. A disabled/no-op publish is a successful publish step:

```bash
gc bd update "$CLAIMED_BEAD_ID" \
  --set-metadata 'gc.outcome=pass' \
  --set-metadata 'gc.publish_outcome=noop' \
  --set-metadata 'gc.publish_mode=disabled' \
  --set-metadata 'gc.build_outcome=pass' \
  --set-metadata 'gc.final_report=<final report path>' \
  --set-metadata 'gc.artifact_root=<artifact root>'
gc bd close "$CLAIMED_BEAD_ID" --reason 'Publishing disabled; build-basic result approved.'
```

Close only after the push, PR creation, or no-op publish result is recorded.

PR base: when base_branch `{{base_branch}}` is set, every PR targets it and the
pushed branch must share history with `origin/<base_branch>`: `git merge-base HEAD
origin/<base_branch>` must be a commit of that base. A branch that is merely
behind the base tip is publishable as it is: the base moves while a build runs,
and the PR's merge brings it up to date. Never fail the publish, rebase, or
re-verify only because the base has newer commits. Refuse only when there is no
merge base, or when the branch was cut from a different branch. When base_branch
is empty, target the repository default branch. Never retarget an explicit
base_branch.
