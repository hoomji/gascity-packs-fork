
Resolve `<source-anchor-id>` from the workflow ROOT, which is the SINGLE SOURCE
OF TRUTH for every step of this lane: read the claimed step bead's
`gc.root_bead_id`, then read that root's `gc.source_anchor_id` metadata.
`prepare-worktree` resolved the anchor deterministically and stamped it there,
so DO NOT re-derive it — close EXACTLY that id, and use exactly that value as
`<source-anchor-id>` everywhere below (worktree resolution AND every
`gc bd show` / `gc bd update --set-metadata` that names the source anchor).

FALLBACK — only if the root has NO `gc.source_anchor_id` (a workflow started
before `prepare-worktree` stamped it, or a hand-run step where
`prepare-worktree` never ran): derive it exactly as `prepare-worktree` does —
read the root's `gc.input_convoy_id` (if it is missing too, fail this step
without closing any bead) and that convoy with `gc bd show <input-convoy-id>
--json`. If the convoy has `gc.synthetic_kind=drain-unit-convoy`
use its `gc.drain_member_id`; else if it has `gc.synthetic=true` use its single
tracked member from `gc convoy status <input-convoy-id> --json` (hard-fail
unless `.children` has exactly one entry); otherwise use the input convoy id
itself. For such an unstamped single-item run, a pre-stamp `prepare-worktree`
persisted `work_dir` on the `gc.synthetic=true` input convoy; the `ABSENT`
rule below runs the same read for that convoy id — but still close the
member, never the convoy. Never infer the anchor from dependency ids such as
the `prepare-worktree` or implementation step bead.

Before closing anything, sanity-check the resolved id (stamped or derived) and
fail this step without closing any bead if it does not hold: the source anchor
must not have `gc.synthetic=true`, and when the root has `gc.drain_member_id`
the source anchor must equal it.

**Read the worktree with this command, not by eye.** With `<source-anchor-id>`
resolved as above, run this block verbatim, substituting only the anchor id.
It prints exactly one result line (`work_dir=`, `ABSENT`, or `LOOKUP_ERROR`)
plus one `bead status=` line, and exits 0 on a completed read, 2 on a lookup
error:

```bash
# close-worktree-read: run verbatim with ANCHOR set to the resolved id.
ANCHOR=<source-anchor-id>
OUT_TMP=$(mktemp); ERR_TMP=$(mktemp)
gc bd show "$ANCHOR" --json >"$OUT_TMP" 2>"$ERR_TMP"
SHOW_STATUS=$?
STORE_LINE=$(head -n 1 "$ERR_TMP" 2>/dev/null || true)
[ -n "$STORE_LINE" ] || STORE_LINE="store unknown"
python3 - "$ANCHOR" "$OUT_TMP" "$SHOW_STATUS" "$STORE_LINE" <<'PYEOF'
import json, sys
anchor, path, status, store = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
raw = open(path).read()

def emit(kind, detail, bead):
    print("%s store=%s key=work_dir anchor=%s %s" % (kind, store, anchor, detail))
    print("bead status=%s outcome=%s anchor=%s" % (bead[0], bead[1], anchor))
    sys.exit(2 if kind == "LOOKUP_ERROR" else 0)

unknown = ("unknown", "unknown")
if status != 0:
    flat = " ".join(raw.split())[:200] or "(empty)"
    emit("LOOKUP_ERROR", "exit=%d stdout=%s" % (status, flat), unknown)
try:
    doc = json.loads(raw)
except Exception as exc:
    emit("LOOKUP_ERROR", "exit=0 unparseable-json error=%s" % exc, unknown)
if isinstance(doc, list):
    if len(doc) != 1:
        emit("LOOKUP_ERROR", "exit=0 unexpected-list-length=%d" % len(doc), unknown)
    doc = doc[0]
if not isinstance(doc, dict) or doc.get("id") != anchor:
    emit("LOOKUP_ERROR", "exit=0 response-not-for-bead", unknown)
if "error" in doc:
    emit("LOOKUP_ERROR", "exit=0 error-object detail=%s" % str(doc.get("error"))[:200], unknown)
meta = doc.get("metadata")
if meta is None:
    meta = {}
if not isinstance(meta, dict):
    emit("LOOKUP_ERROR", "exit=0 malformed-metadata type=%s" % type(meta).__name__, unknown)
bead = (doc.get("status", "unknown"), meta.get("gc.outcome", "none"))
wd = meta.get("work_dir", "")
if wd is None:
    wd = ""
if not isinstance(wd, str):
    emit("LOOKUP_ERROR", "exit=0 malformed-work_dir type=%s" % type(wd).__name__, bead)
if not wd:
    emit("ABSENT", "confirmed-absence", bead)
emit("work_dir=%s" % wd, "", bead)
PYEOF
READ_STATUS=$?
rm -f "$OUT_TMP" "$ERR_TMP"
(exit $READ_STATUS)
```

- The key is plain `work_dir`. The anchor never carries `gc.work_dir`, and
  its absence is not a failure.
- `work_dir=<path> ...`: the authoritative read succeeded. Verify the
  implementation commit is present in that worktree. If the path equals the
  launcher rig root (`gc.work_dir` / `$GC_RIG_ROOT`) or the worktree lacks
  the implementation commit, fail this step with
  `gc.failure_class=worktree_unavailable` and a reason naming the path, the
  expected commit, and the anchor; leave the anchor open.
- `ABSENT ...`: the key is confirmed absent — a successful read showing no
  key. In the legacy unstamped single-item case only, run the same read for
  the input convoy id and use its `work_dir` (the convoy read reports its own
  result line; the member stays the close target). Otherwise fail this step
  with `gc.failure_class=missing_work_dir` and the result line as the
  reason — it names the store, key, and bead id; leave the anchor open.
- `LOOKUP_ERROR ...`: the read itself failed — a command error, an
  unparseable, malformed, or unexpected response, or a response for
  another bead. A success response whose `metadata` is not an object, or
  whose `work_dir` is present but not a string, is malformed: fail this
  step with `gc.failure_class=work_dir_lookup_error` and the result line
  as the reason; leave the anchor open. Never report a lookup error as
  `missing_work_dir`: an error is not evidence of absence, and no convoy
  fallback runs after an error.
- `bead status=closed outcome=pass ...`: an already-passing retry (see
  below); verify the evidence instead of closing again.

Then resolve the summary evidence, taking the FIRST candidate that names an
existing file (a relative path is tried against the worktree, then against
the launcher rig root `gc.work_dir` / `$GC_RIG_ROOT`):

1. `{{summary_path}}` when set.
2. The workflow root's `gc.implementation.summary_path` (implement records the
   absolute path there).
3. `gc.implementation.summary_path` on the implement ITERATION beads of this
   root, newest first: `gc bd list --all --json --metadata-field
   gc.root_bead_id=<root-bead-id> --metadata-field gc.ralph_step_id=implement
   --has-metadata-key gc.implementation.summary_path`. Your `needs` dependency
   is the `implement` control bead (kind `ralph`), which never carries the
   path; formula-spec-v2 "check" materialization puts the work on
   `implement.iteration.N` (gl-rzkx2y, 2026-11-05).
4. The old default `{{artifact_root}}/task-<source-anchor-id>-summary.md`.

The summary may live outside the worktree (for example under the rig root);
that is valid evidence once the file exists. Fail with
`gc.failure_class=missing_summary_evidence` only when no candidate exists, and
list every path you tried in `gc.failure_reason`.

For the other bead reads in this brief (the workflow root, the implement
iteration beads), `gc bd show --json` may answer an object or a one-element
list: unwrap before reading metadata. `gc.work_dir` is the launcher rig
root, not the implementation worktree.

If the source anchor is already `status=closed` with `gc.outcome=pass` (a retry
of this step after the close landed), do not close it again; verify the
evidence and close this step.

On success, close only `<source-anchor-id>` with `gc.outcome=pass`. Include the
verified commit and summary path in the source-anchor close reason. Read the
source anchor back with `gc bd show <source-anchor-id> --json` and verify
`status=closed` and `gc.outcome=pass`; if either check fails, fix the source
anchor before closing this step. Do not close this step with pass while the source anchor remains open. Then close this step. Do not close the drain-unit
convoy, parent convoy, or broader workflow root from this step.
