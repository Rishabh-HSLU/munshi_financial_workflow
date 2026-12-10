#!/usr/bin/env bash
# Automated ratchet loop: runs fresh `opencode run` iterations on a dedicated
# branch under a 2.5h wall-clock cap and 2-flat-iteration stop cap.
# Keeps a commit ONLY if `./init.sh` passes 100% and Decision Deck score improves;
# otherwise runs `git reset --hard` and logs the attempt to `progress.txt`.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export PATH="$PATH:$HOME/.opencode/bin:$HOME/.local/bin:$HOME/.npm-global/bin"

SUITE="pdf_e2e"
SUITE_EXPLICIT="0"
MODE="mock"
EVAL_K="1"
EVAL_WORKERS=""
BUDGET="${RATCHET_BUDGET:-50}"
MAX_SECONDS="${RATCHET_MAX_SECONDS:-9000}"  # 2.5 hours = 9000s
MAX_FLAT="${RATCHET_MAX_FLAT:-2}"
MAX_ITERS="${RATCHET_MAX_ITERS:-0}"         # 0 = unlimited until time/flat cap
BRANCH=""
DRY_RUN="0"
OBJECTIVE_QUEUE="0"
OPENCODE_BIN="${OPENCODE_BIN:-opencode}"

usage() {
    cat <<'EOF'
Usage: checks/run_ratchet_loop.sh [options]

Options:
  --branch NAME        Git branch to run on (default: current non-main branch, or new ratchet/run-* branch)
  --suite NAME         Eval suite name (default: pdf_e2e; any_file_e2e is supported)
  --mode mock|live     Eval mode (default: mock)
  --k N                Trials per case for eval harness (default: 1)
  --workers N          Parallel eval workers (mock: processes; live: threads; default: runner default)
  --budget INR         Explicit F12 spend cap passed to the eval runner (default: 50)
  --objective-queue    Accept a commit when ./init.sh is green and either the eval score
                       improves OR a Phase 3 feature_list.json objective flips green
                       without regressing the eval score (defaults the suite to any_file_e2e)
  --max-seconds N      Wall-clock cap in seconds (default: 9000 = 2.5h)
  --max-flat N         Stop after N consecutive non-improving iterations (default: 2)
  --max-iters N        Optional hard iteration cap (default: 0 = unlimited)
  --dry-run            Validate preconditions, run baseline eval score check, and exit
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --branch)
            BRANCH="${2:?missing value for --branch}"
            shift 2
            ;;
        --suite)
            SUITE="${2:?missing value for --suite}"
            SUITE_EXPLICIT="1"
            shift 2
            ;;
        --mode)
            MODE="${2:?missing value for --mode}"
            shift 2
            ;;
        --k)
            EVAL_K="${2:?missing value for --k}"
            shift 2
            ;;
        --workers)
            EVAL_WORKERS="${2:?missing value for --workers}"
            shift 2
            ;;
        --budget)
            BUDGET="${2:?missing value for --budget}"
            shift 2
            ;;
        --objective-queue)
            OBJECTIVE_QUEUE="1"
            shift
            ;;
        --max-seconds)
            MAX_SECONDS="${2:?missing value for --max-seconds}"
            shift 2
            ;;
        --max-flat)
            MAX_FLAT="${2:?missing value for --max-flat}"
            shift 2
            ;;
        --max-iters)
            MAX_ITERS="${2:?missing value for --max-iters}"
            shift 2
            ;;
        --dry-run)
            DRY_RUN="1"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

mkdir -p "$ROOT/reports"

if [[ "$OBJECTIVE_QUEUE" == "1" && "$SUITE_EXPLICIT" != "1" ]]; then
    SUITE="any_file_e2e"
fi

if ! uv run python - "$BUDGET" <<'PY'
from decimal import Decimal, InvalidOperation
import sys

try:
    value = Decimal(sys.argv[1])
except InvalidOperation:
    raise SystemExit(1)
raise SystemExit(0 if value.is_finite() and value >= 0 else 1)
PY
then
    echo "Error: --budget must be a finite non-negative decimal (got '$BUDGET')." >&2
    exit 2
fi

if [[ -n "$EVAL_WORKERS" && ! "$EVAL_WORKERS" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: --workers must be a positive integer (got '$EVAL_WORKERS')." >&2
    exit 2
fi

if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "Error: tracked files have uncommitted changes. Commit or stash before running ratchet loop." >&2
    exit 1
fi

CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [[ -n "$BRANCH" ]]; then
    if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
        git checkout "$BRANCH"
    else
        git checkout -b "$BRANCH"
    fi
elif [[ "$CURRENT_BRANCH" == "main" || "$CURRENT_BRANCH" == "master" || "$CURRENT_BRANCH" == "HEAD" ]]; then
    BRANCH="ratchet/run-$(date -u +%Y%m%d-%H%M%S)"
    git checkout -b "$BRANCH"
else
    BRANCH="$CURRENT_BRANCH"
fi

if [[ "$DRY_RUN" != "1" ]] && ! command -v "$OPENCODE_BIN" >/dev/null 2>&1; then
    echo "Error: '$OPENCODE_BIN' not found on PATH. Install opencode or set OPENCODE_BIN." >&2
    exit 1
fi

HISTORY_FILE="$ROOT/reports/ratchet_history.jsonl"
DECK_FILE="$ROOT/reports/eval_deck_latest.md"
RESULTS_FILE="$ROOT/reports/eval_results_${SUITE}_${MODE}_${EVAL_K}.json"
BEST_DECK_SNAPSHOT="$ROOT/reports/ratchet_best_deck.md"
UNTRACKED_BASELINE_FILE="$ROOT/reports/ratchet_untracked_baseline.txt"
OBJECTIVES_BEFORE_FILE="$ROOT/reports/ratchet_objectives_before.json"
OBJECTIVES_AFTER_FILE="$ROOT/reports/ratchet_objectives_after.json"

git ls-files --others --exclude-standard > "$UNTRACKED_BASELINE_FILE"

read_deck_score() {
    uv run python - "$DECK_FILE" "$RESULTS_FILE" <<'PY'
import json
from pathlib import Path
import re
import sys

deck_path = Path(sys.argv[1])
results_path = Path(sys.argv[2])
if not deck_path.is_file():
    raise SystemExit("Missing Decision Deck: " + str(deck_path))

text = deck_path.read_text(encoding="utf-8")
passed_m = re.search(r"Passed:\s*`(\d+)/(\d+)`", text)
avg_m = re.search(r"Avg Score:\s*`([0-9]+(?:\.[0-9]+))/5\.00`", text)
if not passed_m or not avg_m:
    raise SystemExit("Cannot parse Passed / Avg Score from " + str(deck_path))

passed = int(passed_m.group(1))
total = int(passed_m.group(2))
deck_avg = float(avg_m.group(1))
precise_avg = deck_avg
if results_path.is_file():
    try:
        metrics = json.loads(results_path.read_text(encoding="utf-8")).get("metrics") or {}
        if "average_score" in metrics:
            precise_avg = float(metrics["average_score"])
    except Exception:
        pass
print(f"{passed} {total} {deck_avg:.2f} {precise_avg:.6f}")
PY
}

score_improved() {
    uv run python - "$1" "$2" "$3" "$4" <<'PY'
import sys

best_passed = int(sys.argv[1])
best_avg = float(sys.argv[2])
new_passed = int(sys.argv[3])
new_avg = float(sys.argv[4])

improved = (new_passed >= best_passed) and (
    new_passed > best_passed or new_avg > best_avg + 1e-6
)
raise SystemExit(0 if improved else 1)
PY
}

score_not_regressed() {
    uv run python - "$1" "$2" "$3" "$4" <<'PY'
import sys

best_passed = int(sys.argv[1])
best_avg = float(sys.argv[2])
new_passed = int(sys.argv[3])
new_avg = float(sys.argv[4])

ok = new_passed >= best_passed and new_avg + 1e-6 >= best_avg
raise SystemExit(0 if ok else 1)
PY
}

snapshot_objectives() {
    uv run python - "$ROOT/feature_list.json" "$1" <<'PY'
import json
from pathlib import Path
import sys

targets = {
    "phase3-f6-batching",
    "phase3-stage2-output-cap",
    "phase3-multitab-excel-e2e",
    "phase3-functional-ui",
}
features = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
state = {str(f.get("id")): bool(f.get("passes")) for f in features if str(f.get("id")) in targets}
Path(sys.argv[2]).write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
PY
}

objective_flipped() {
    uv run python - "$1" "$2" <<'PY'
import json
from pathlib import Path
import sys

before = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")) if Path(sys.argv[1]).is_file() else {}
after = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")) if Path(sys.argv[2]).is_file() else {}
flipped = sorted(key for key, value in after.items() if value and not before.get(key))
print(",".join(flipped))
raise SystemExit(0 if flipped else 1)
PY
}

record_progress_log() {
    local status="$1"
    local iter="$2"
    local summary="$3"
    local timestamp
    timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

    uv run python - "$ROOT/progress.txt" "$HISTORY_FILE" "$timestamp" "$iter" "$status" "$summary" <<'PY'
from datetime import datetime
import json
from pathlib import Path
import sys

progress_path = Path(sys.argv[1])
history_path = Path(sys.argv[2])
ts, iter_num, status, summary = sys.argv[3], int(sys.argv[4]), sys.argv[5], sys.argv[6]

entry = {"timestamp": ts, "iter": iter_num, "status": status, "summary": summary}
with history_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\n")

lines = progress_path.read_text(encoding="utf-8").splitlines() if progress_path.is_file() else []
kept_header = []
for line in lines:
    if line.strip() == "# Ratchet Loop":
        break
    kept_header.append(line)

while kept_header and not kept_header[-1].strip():
    kept_header.pop()

history_rows = [json.loads(l) for l in history_path.read_text(encoding="utf-8").splitlines() if l.strip()]
recent_rows = history_rows[-4:]
ratchet_block = ["", "# Ratchet Loop"] + [
    f"- [iter {r['iter']} {r['status']}] {r['summary']} ({r['timestamp']})"
    for r in recent_rows
]

max_header_lines = max(1, 44 - len(ratchet_block))
if len(kept_header) > max_header_lines:
    kept_header = kept_header[:max_header_lines]

final_lines = kept_header + ratchet_block
assert len(final_lines) < 45
progress_path.write_text("\n".join(final_lines) + "\n", encoding="utf-8")
PY
}

stage_accepted_changes() {
    # `git add -A` tries to stage the git-ignored reports/ tree and exits 1;
    # stage tracked edits with `-u` and new files via ls-files, which never
    # lists ignored paths.
    git add -u
    git ls-files --others --exclude-standard -- ':!datasets/' ':!reports/' | while IFS= read -r path; do
        if [[ -n "$path" ]]; then
            git add -- "$path"
        fi
    done
}

reset_to_base() {
    local base_commit="$1"
    git reset --hard "$base_commit" >/dev/null
    uv run python - "$ROOT" "$UNTRACKED_BASELINE_FILE" <<'PY'
from pathlib import Path
import subprocess
import sys

root = Path(sys.argv[1])
baseline_file = Path(sys.argv[2])
baseline = set(baseline_file.read_text(encoding="utf-8").splitlines()) if baseline_file.is_file() else set()
current = subprocess.run(
    ["git", "ls-files", "--others", "--exclude-standard"],
    cwd=root,
    check=True,
    capture_output=True,
    text=True,
).stdout.splitlines()

for rel in current:
    if not rel or rel in baseline:
        continue
    if rel.startswith(("datasets/", "reports/")):
        continue
    target = root / rel
    if target.is_file() or target.is_symlink():
        target.unlink()
PY
}

run_eval_deck() {
    local eval_provider="mock"
    if [[ "$MODE" == "live" ]]; then
        eval_provider="live"
    fi
    local worker_args=()
    if [[ -n "$EVAL_WORKERS" ]]; then
        worker_args=(--workers "$EVAL_WORKERS")
    fi
    AI_PROVIDER="$eval_provider" USD_TO_INR_RATE=85.00 \
        uv run python -m checks.evals --suite "$SUITE" --mode "$MODE" --k "$EVAL_K" --budget "$BUDGET" "${worker_args[@]}"
}

echo "=== Ratchet Loop Start ==="
echo "Branch: $BRANCH | Suite: $SUITE | Mode: $MODE | k: $EVAL_K | Budget: INR $BUDGET | Workers: ${EVAL_WORKERS:-auto}"
echo "Objective queue: $OBJECTIVE_QUEUE | Caps: max_seconds=${MAX_SECONDS}s (2.5h=9000s), max_flat=${MAX_FLAT}"

echo "[baseline] Running initial Decision Deck evaluation..."
run_eval_deck
read -r BEST_PASSED TOTAL_TRIALS BEST_DECK_AVG BEST_AVG < <(read_deck_score)
cp "$DECK_FILE" "$BEST_DECK_SNAPSHOT"
ITER_BASE_COMMIT="$(git rev-parse HEAD)"

echo "[baseline] commit=$(git rev-parse --short "$ITER_BASE_COMMIT") passed=${BEST_PASSED}/${TOTAL_TRIALS} avg=${BEST_AVG}"

if [[ "$DRY_RUN" == "1" ]]; then
    echo "Dry run complete; exiting without invoking opencode."
    exit 0
fi

START_EPOCH="$(date +%s)"
FLAT_ITERS=0
ITER=0

while true; do
    NOW_EPOCH="$(date +%s)"
    ELAPSED=$((NOW_EPOCH - START_EPOCH))
    REMAINING=$((MAX_SECONDS - ELAPSED))

    if [[ "$REMAINING" -le 0 ]]; then
        echo "Stopping: 2.5h wall-clock cap reached (${ELAPSED}s >= ${MAX_SECONDS}s)."
        break
    fi
    if [[ "$FLAT_ITERS" -ge "$MAX_FLAT" ]]; then
        echo "Stopping: ${FLAT_ITERS} consecutive flat/non-improving iterations (cap=${MAX_FLAT})."
        break
    fi
    if [[ "$MAX_ITERS" -gt 0 && "$ITER" -ge "$MAX_ITERS" ]]; then
        echo "Stopping: max-iters=${MAX_ITERS} reached."
        break
    fi

    ITER=$((ITER + 1))
    echo ""
    echo "=== Ratchet Iteration $ITER (elapsed=${ELAPSED}s, remaining=${REMAINING}s, flat=${FLAT_ITERS}/${MAX_FLAT}) ==="

    snapshot_objectives "$OBJECTIVES_BEFORE_FILE"

    OBJECTIVE_NOTE=""
    if [[ "$OBJECTIVE_QUEUE" == "1" ]]; then
        OBJECTIVE_NOTE=$(cat <<'NOTE'

Objective-queue mode: prefer a change that flips one pending Phase 3 objective in
feature_list.json (phase3-f6-batching, phase3-stage2-output-cap,
phase3-multitab-excel-e2e, phase3-functional-ui) from false to true. You MAY edit
feature_list.json to mark an objective passing, but only when its contract is
genuinely met. A commit is accepted when ./init.sh is green and either the eval
score improves or an objective flips green without regressing the eval score.
NOTE
)
    fi

    PROMPT=$(cat <<EOF
You are running iteration $ITER of an automated ingestion improvement ratchet loop on branch $BRANCH.
Current baseline: commit $(git rev-parse --short "$ITER_BASE_COMMIT"), Decision Deck Passed=${BEST_PASSED}/${TOTAL_TRIALS}, Avg Score=${BEST_DECK_AVG}/5.00.

Instructions:
1. Read AGENTS.md, docs/references/hybrid_ingestion_v2.md, progress.txt, and reports/eval_deck_latest.md.
2. Inspect the top failure class in Panel 3 (Ranked Fix Queue) of reports/eval_deck_latest.md and read its linked trace(s) under reports/eval_traces/.
3. Implement ONE general deterministic/schema/repair fix in src/ with deterministic unit tests in tests/.
   - DO NOT modify checks/ or docs/references/STATUTORY_BLUEPRINT.md (Sensor-Immutability Guard).
   - Keep Stage 1 and Stage 3 strictly AI/Cohere/network-free and ./init.sh 100% offline.
   - Never hardcode case IDs, filenames, or party/entity names in src/.
4. Verify your fix with:
   uv run python -m checks.evals --suite $SUITE --mode $MODE --case <affected_case_ids>
   and ./init.sh.
$OBJECTIVE_NOTE
EOF
)

    AGENT_LOG="$ROOT/reports/ratchet_agent_iter_${ITER}.log"
    set +e
    timeout "${REMAINING}" "$OPENCODE_BIN" run "$PROMPT" > "$AGENT_LOG" 2>&1
    AGENT_EXIT=$?
    set -e

    if [[ "$AGENT_EXIT" -eq 124 ]]; then
        echo "[iter $ITER] opencode timed out at remaining wall-clock budget (${REMAINING}s)."
        reset_to_base "$ITER_BASE_COMMIT"
        cp "$BEST_DECK_SNAPSHOT" "$DECK_FILE"
        record_progress_log "reset" "$ITER" "opencode timed out at ${REMAINING}s; reverted"
        break
    fi

    NEW_HEAD="$(git rev-parse HEAD)"
    HAS_CHANGES="0"
    if [[ "$NEW_HEAD" != "$ITER_BASE_COMMIT" ]] || ! git diff --quiet -- ':!progress.txt' || ! git diff --cached --quiet -- ':!progress.txt'; then
        HAS_CHANGES="1"
    else
        # Check for new untracked files under src/ or tests/
        if uv run python - "$ROOT" "$UNTRACKED_BASELINE_FILE" <<'PY'
from pathlib import Path
import subprocess
import sys

root = Path(sys.argv[1])
baseline = set(Path(sys.argv[2]).read_text(encoding="utf-8").splitlines())
untracked = subprocess.run(
    ["git", "ls-files", "--others", "--exclude-standard"],
    cwd=root,
    check=True,
    capture_output=True,
    text=True,
).stdout.splitlines()
new_code = [p for p in untracked if p and p not in baseline and not p.startswith(("datasets/", "reports/"))]
raise SystemExit(0 if new_code else 1)
PY
        then
            HAS_CHANGES="1"
        fi
    fi

    if [[ "$HAS_CHANGES" != "1" ]]; then
        FLAT_ITERS=$((FLAT_ITERS + 1))
        echo "[iter $ITER] No repository changes produced (agent_exit=$AGENT_EXIT). flat=${FLAT_ITERS}/${MAX_FLAT}."
        record_progress_log "flat" "$ITER" "no changes produced (exit=$AGENT_EXIT)"
        continue
    fi

    # Guard against modifying harness sensors/evals or statutory blueprint during ratchet fixes
    if ! git diff --quiet "$ITER_BASE_COMMIT" -- checks/ docs/references/STATUTORY_BLUEPRINT.md \
        || [[ -n "$(git ls-files --others --exclude-standard -- checks/)" ]]; then
        FLAT_ITERS=$((FLAT_ITERS + 1))
        echo "[iter $ITER] Protected harness files (checks/ or STATUTORY_BLUEPRINT.md) modified -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        reset_to_base "$ITER_BASE_COMMIT"
        cp "$BEST_DECK_SNAPSHOT" "$DECK_FILE"
        record_progress_log "reset" "$ITER" "protected harness modified; reverted to $(git rev-parse --short "$ITER_BASE_COMMIT")"
        continue
    fi

    INIT_LOG="$ROOT/reports/ratchet_init_iter_${ITER}.log"
    echo "[iter $ITER] Running ./init.sh..."
    if ! ./init.sh > "$INIT_LOG" 2>&1; then
        FLAT_ITERS=$((FLAT_ITERS + 1))
        echo "[iter $ITER] ./init.sh FAILED -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        reset_to_base "$ITER_BASE_COMMIT"
        cp "$BEST_DECK_SNAPSHOT" "$DECK_FILE"
        record_progress_log "reset" "$ITER" "init.sh failed; reverted to $(git rev-parse --short "$ITER_BASE_COMMIT")"
        continue
    fi

    echo "[iter $ITER] ./init.sh PASSED 100%. Running Decision Deck eval..."
    if ! run_eval_deck > "$ROOT/reports/ratchet_eval_iter_${ITER}.log" 2>&1; then
        FLAT_ITERS=$((FLAT_ITERS + 1))
        echo "[iter $ITER] Eval runner failed -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        reset_to_base "$ITER_BASE_COMMIT"
        cp "$BEST_DECK_SNAPSHOT" "$DECK_FILE"
        record_progress_log "reset" "$ITER" "eval runner failed; reverted to $(git rev-parse --short "$ITER_BASE_COMMIT")"
        continue
    fi

    read -r NEW_PASSED NEW_TOTAL NEW_DECK_AVG NEW_AVG < <(read_deck_score)
    snapshot_objectives "$OBJECTIVES_AFTER_FILE"
    echo "[iter $ITER] Decision Deck: Passed=${NEW_PASSED}/${NEW_TOTAL} (was ${BEST_PASSED}/${TOTAL_TRIALS}), Avg=${NEW_AVG} (was ${BEST_AVG})"

    ACCEPT="0"
    ACCEPT_REASON=""
    FLIPPED=""
    if score_improved "$BEST_PASSED" "$BEST_AVG" "$NEW_PASSED" "$NEW_AVG"; then
        ACCEPT="1"
        ACCEPT_REASON="passed ${BEST_PASSED}->${NEW_PASSED}/${NEW_TOTAL}, avg ${BEST_AVG}->${NEW_AVG}"
    elif [[ "$OBJECTIVE_QUEUE" == "1" ]]; then
        if FLIPPED="$(objective_flipped "$OBJECTIVES_BEFORE_FILE" "$OBJECTIVES_AFTER_FILE")" \
            && score_not_regressed "$BEST_PASSED" "$BEST_AVG" "$NEW_PASSED" "$NEW_AVG"; then
            ACCEPT="1"
            ACCEPT_REASON="objective(s) [${FLIPPED}] flipped green; score ${BEST_AVG}->${NEW_AVG} not regressed"
        fi
    fi

    if [[ "$ACCEPT" == "1" ]]; then
        FLAT_ITERS=0
        record_progress_log "keep" "$ITER" "$ACCEPT_REASON"
        if [[ "$(git rev-parse HEAD)" == "$ITER_BASE_COMMIT" ]]; then
            stage_accepted_changes
            git commit -m "Ratchet iter ${ITER}: ${ACCEPT_REASON}"
        elif ! git diff --quiet || ! git diff --cached --quiet; then
            stage_accepted_changes
            git commit --amend --no-edit
        fi
        ITER_BASE_COMMIT="$(git rev-parse HEAD)"
        BEST_PASSED="$NEW_PASSED"
        TOTAL_TRIALS="$NEW_TOTAL"
        BEST_DECK_AVG="$NEW_DECK_AVG"
        BEST_AVG="$NEW_AVG"
        cp "$DECK_FILE" "$BEST_DECK_SNAPSHOT"
        echo "[iter $ITER] KEPT commit $(git rev-parse --short "$ITER_BASE_COMMIT"): ${ACCEPT_REASON}."
    else
        FLAT_ITERS=$((FLAT_ITERS + 1))
        echo "[iter $ITER] No accepted improvement -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        reset_to_base "$ITER_BASE_COMMIT"
        cp "$BEST_DECK_SNAPSHOT" "$DECK_FILE"
        record_progress_log "flat" "$ITER" "no improvement (${NEW_PASSED}/${NEW_TOTAL}, avg=${NEW_AVG}); reverted"
    fi
done

echo ""
echo "=== Ratchet Loop Finished ==="
echo "Branch: $BRANCH | Final commit: $(git rev-parse --short "$ITER_BASE_COMMIT")"
echo "Best score: Passed=${BEST_PASSED}/${TOTAL_TRIALS}, Avg=${BEST_DECK_AVG}/5.00 (${BEST_AVG})"
