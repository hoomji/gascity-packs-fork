#!/usr/bin/env bash
set -euo pipefail

# Generic producer-stage build-artifact validation gate.
#
# The checked formula step names its artifact contract in step metadata:
#   gc.build.artifact_schema    - expected schema id (e.g. gc.build.requirements.v1)
#   gc.build.artifact_path_keys - comma-separated workflow-root metadata keys;
#                                 the first non-empty value is the artifact path
#   gc.build.artifact_subject   - optional; "input-convoy" makes the artifact
#                                 cite the launch convoy or a bead it tracks in
#                                 trace.upstream (a root launched with no convoy
#                                 has no subject to check and skips this)
#
# The step bead (and the ralph control bead cloned from it) carries that
# metadata, so this script reads $GC_BEAD_ID, resolves the workflow root via
# gc.root_bead_id, resolves the artifact path, and validates the artifact with
# the shared base validator. All failures print machine-readable lines on
# stderr; the dispatcher records them in gc.attempt_log as repair context for
# the next bounded producer attempt. This gate never prompts.

fail() {
  echo "build-artifact-check: $*" >&2
  exit 1
}

BEAD_ID="${GC_BEAD_ID:-}"
[ -n "$BEAD_ID" ] || fail "GC_BEAD_ID is required"
command -v gc >/dev/null 2>&1 || fail "gc is required on PATH"
command -v python3 >/dev/null 2>&1 || fail "python3 is required on PATH"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

metadata_value() {
  # metadata_value <json> <key> -> prints metadata[key] or empty
  printf '%s' "$1" | python3 -c '
import json
import sys

key = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    print("")
    raise SystemExit(0)
if isinstance(data, list):
    data = data[0] if data else {}
if not isinstance(data, dict):
    print("")
    raise SystemExit(0)
metadata = data.get("metadata") or {}
value = metadata.get(key, "") if isinstance(metadata, dict) else ""
print(value if isinstance(value, str) else "")
' "$2"
}

GC_ERR="$(mktemp)"
# EXIT alone does not fire on an untrapped signal, and check gates run under a
# documented 10m dispatcher budget -- timeout kills are an expected path, not a
# hypothetical one, so each would leak this capture file. SIGKILL leaks either way.
trap 'rm -f "$GC_ERR"' EXIT INT TERM HUP
SHOW_JSON="$(gc bd show "$BEAD_ID" --json 2>"$GC_ERR")" \
  || fail "gc bd show $BEAD_ID failed: $(tail -c 400 "$GC_ERR" | tr '\n' ' ')"

SCHEMA="$(metadata_value "$SHOW_JSON" "gc.build.artifact_schema")"
PATH_KEYS="$(metadata_value "$SHOW_JSON" "gc.build.artifact_path_keys")"
[ -n "$SCHEMA" ] || fail "step metadata gc.build.artifact_schema is missing on $BEAD_ID"
[ -n "$PATH_KEYS" ] || fail "step metadata gc.build.artifact_path_keys is missing on $BEAD_ID"

ROOT_ID="$(metadata_value "$SHOW_JSON" "gc.root_bead_id")"
ROOT_JSON="$SHOW_JSON"
if [ -n "$ROOT_ID" ] && [ "$ROOT_ID" != "$BEAD_ID" ]; then
  ROOT_JSON="$(gc bd show "$ROOT_ID" --json 2>"$GC_ERR")" \
    || fail "gc bd show $ROOT_ID failed: $(tail -c 400 "$GC_ERR" | tr '\n' ' ')"
fi

ARTIFACT_PATH=""
RESOLVED_KEY=""
IFS=',' read -r -a KEYS <<<"$PATH_KEYS"
# The workflow root is authoritative. A worker may update only the bead it
# claimed (template-fragments/gc-role-worker.template.md), so when the root has
# no path, read the same keys from $GC_BEAD_ID: the attempt bead the dispatcher
# runs this gate for (internal/dispatch/ralph.go runRalphCheck).
for source_json in "$ROOT_JSON" "$SHOW_JSON"; do
  for key in "${KEYS[@]}"; do
    key="$(printf '%s' "$key" | tr -d '[:space:]')"
    [ -n "$key" ] || continue
    value="$(metadata_value "$source_json" "$key")"
    if [ -n "$value" ]; then
      ARTIFACT_PATH="$value"
      RESOLVED_KEY="$key"
      break 2
    fi
  done
done
[ -n "$ARTIFACT_PATH" ] || fail "no artifact path recorded on workflow root ${ROOT_ID:-$BEAD_ID} or on $BEAD_ID; tried metadata keys: $PATH_KEYS. The producing stage must record the resolved artifact path before closing."

case "$ARTIFACT_PATH" in
  /*) ;;
  *)
    # Formula artifact paths are rig-relative. A producer runs in a disposable
    # per-bead worktree, so GC_WORK_DIR points at the wrong place whenever the
    # runtime provides the durable rig root. Agent sessions use GC_RIG_ROOT and
    # controller checks use GC_BEADS_SCOPE_ROOT on some runtimes. A check
    # executed from an installed <rig>/.gc/scripts/checks copy (the legacy
    # launcher-relative formula path some derived packs still use) can derive
    # the rig root from its own location; a pack-asset or source-tree copy
    # cannot, so that fallback is limited to the installed layout.
    ARTIFACT_ROOT="${GC_RIG_ROOT:-${GC_BEADS_SCOPE_ROOT:-${GC_DIR:-}}}"
    if [ -z "$ARTIFACT_ROOT" ]; then
      case "$SCRIPT_DIR" in
        */.gc/scripts/checks)
          ARTIFACT_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
          ;;
      esac
    fi
    if [ -n "$ARTIFACT_ROOT" ]; then
      ARTIFACT_PATH="$ARTIFACT_ROOT/$ARTIFACT_PATH"
    else
      # Controller-run gates resolved from pack assets (the gascity formulas'
      # ../assets/scripts/checks paths) get none of the signals above. The
      # dispatcher always exports GC_STORE_PATH, the durable store root (the
      # rig root for rig-scoped workflows), and may export GC_WORK_DIR, the
      # inherited gc.work_dir. Prefer the store root; use the work dir only
      # when the artifact is not under the store root.
      RELATIVE_PATH="$ARTIFACT_PATH"
      ARTIFACT_PATH=""
      TRIED=""
      for root in "${GC_STORE_PATH:-}" "${GC_WORK_DIR:-}"; do
        [ -n "$root" ] || continue
        TRIED="${TRIED:+$TRIED, }$root/$RELATIVE_PATH"
        if [ -f "$root/$RELATIVE_PATH" ]; then
          ARTIFACT_PATH="$root/$RELATIVE_PATH"
          break
        fi
      done
      [ -n "$TRIED" ] || fail "artifact path $RELATIVE_PATH from $RESOLVED_KEY is relative and no rig-root environment is set"
      [ -n "$ARTIFACT_PATH" ] || fail "artifact $RELATIVE_PATH from $RESOLVED_KEY does not exist; tried $TRIED"
    fi
    ;;
esac
[ -f "$ARTIFACT_PATH" ] || fail "artifact $ARTIFACT_PATH from $RESOLVED_KEY does not exist"

# Prefer the validator shipped beside this check when the pack's schemas sit
# beside it too (pack-asset layout: <pack>/assets/scripts/checks next to
# <pack>/schemas/build), so the gate validates against the schemas of the same
# pack layer that defined the formula rather than whatever checkout GC_WORK_DIR
# happens to be. An installed <rig>/.gc/scripts copy has no schemas beside it,
# so it keeps the historical GC_WORK_DIR source-tree lookup first.
PACK_VALIDATOR=""
if [ -d "$SCRIPT_DIR/../../../schemas/build" ]; then
  PACK_VALIDATOR="$SCRIPT_DIR/../validate_build_artifact.py"
fi
VALIDATOR=""
for candidate in \
  ${PACK_VALIDATOR:+"$PACK_VALIDATOR"} \
  ${GC_WORK_DIR:+"$GC_WORK_DIR/gascity/assets/scripts/validate_build_artifact.py"} \
  "$SCRIPT_DIR/../validate_build_artifact.py"; do
  if [ -n "$candidate" ] && [ -f "$candidate" ]; then
    VALIDATOR="$candidate"
    break
  fi
done
[ -n "$VALIDATOR" ] || fail "validate_build_artifact.py not found beside $SCRIPT_DIR or under GC_WORK_DIR"

# A schema-valid artifact can still describe the wrong work: a stage that reads
# gc.var.implementation_target (a routing address) as its subject passes every
# shape check. Steps that opt in must trace to the launch convoy. gc.var.convoy_id
# is the launch convoy for the whole run; gc.input_convoy_id is the fallback
# because decompose repoints it at the implementation convoy later.
SUBJECT_ARGS=()
SUBJECT_MODE="$(metadata_value "$SHOW_JSON" "gc.build.artifact_subject")"
if [ "$SUBJECT_MODE" = "input-convoy" ]; then
  CONVOY_ID="$(metadata_value "$ROOT_JSON" "gc.var.convoy_id")"
  [ -n "$CONVOY_ID" ] || CONVOY_ID="$(metadata_value "$ROOT_JSON" "gc.input_convoy_id")"
  if [ -n "$CONVOY_ID" ]; then
    CONVOY_JSON="$(gc bd show "$CONVOY_ID" --json 2>"$GC_ERR")" \
      || fail "gc bd show $CONVOY_ID (input convoy) failed: $(tail -c 400 "$GC_ERR" | tr '\n' ' ')"
    while IFS= read -r subject; do
      [ -n "$subject" ] && SUBJECT_ARGS+=(--subject-bead "$subject")
    done < <(printf '%s' "$CONVOY_JSON" | python3 -c '
import json
import sys

convoy = sys.argv[1]
print(convoy)
try:
    data = json.load(sys.stdin)
except Exception:
    raise SystemExit(0)
if isinstance(data, list):
    data = data[0] if data else {}
for dep in (data.get("dependencies") or []) if isinstance(data, dict) else []:
    if isinstance(dep, dict) and dep.get("dependency_type") == "tracks" and isinstance(dep.get("id"), str):
        print(dep["id"])
' "$CONVOY_ID")
  fi
elif [ -n "$SUBJECT_MODE" ]; then
  fail "step metadata gc.build.artifact_subject=$SUBJECT_MODE on $BEAD_ID is not a known mode (input-convoy)"
fi

if OUTPUT="$(python3 "$VALIDATOR" --schema "$SCHEMA" --path "$ARTIFACT_PATH" ${SUBJECT_ARGS[@]+"${SUBJECT_ARGS[@]}"} 2>&1)"; then
  echo "build artifact valid: schema=$SCHEMA path=$ARTIFACT_PATH"
  exit 0
fi

echo "build-artifact-check: schema=$SCHEMA path=$ARTIFACT_PATH failed validation" >&2
printf '%s\n' "$OUTPUT" >&2
exit 1
