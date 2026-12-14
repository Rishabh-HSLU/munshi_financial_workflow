#!/usr/bin/env bash
# Automated ratchet loop: runs fresh agent iterations on a dedicated
# branch under a 2.5h wall-clock cap and 2-flat-iteration stop cap.
# Keep only after ./init.sh and the selected suite's reward gate pass.
# The blind path uses isolated source snapshots and never edits progress.txt.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export PATH="$PATH:$HOME/.opencode/bin:$HOME/.local/bin:$HOME/.npm-global/bin"

SUITE="pdf_e2e"
SUITE_EXPLICIT="0"
MODE="mock"
EVAL_K=""
EVAL_WORKERS="${RATCHET_WORKERS:-2}"
BUDGET="${RATCHET_BUDGET:-40}"
TARGET_PASS_RATE="${RATCHET_TARGET_PASS_RATE:-0.90}"
CASES="${RATCHET_CASES:-}"
CASES_EXPLICIT="0"
DEFAULT_LIVE_CASES="TB005,TB003,TB001,TB004,TB029clean,TB039,TB042,TB047,negative_422_blank,negative_422_opening_diff"
MAX_SECONDS="${RATCHET_MAX_SECONDS:-9000}"  # 2.5 hours = 9000s
MAX_FLAT="${RATCHET_MAX_FLAT:-2}"
MAX_ITERS="${RATCHET_MAX_ITERS:-5}"
BRANCH=""
DRY_RUN="0"
WAIT_FOR_CREDITS=0
CREDIT_POLL_SECONDS=600
MAX_CREDIT_WAIT_SECONDS=21600
# Shared by grep -E and Python re. Match ONLY provider-exhaustion signals:
# a bare "credit(s)" (e.g. "credit balance", "tax credit", "credit limit
# exceeded") is ordinary accounting vocabulary in agent logs and must never
# pause the loop. Quota/billing/credits only count in exhaustion phrases.
CREDIT_PATTERN='(^|[^0-9])429([^0-9]|$)|insufficient[ _-]+quota|quota[ _-]+(exceeded|exhausted|reached)|exceeded.{0,40}quota|rate[ _-]*limit|usage[ _-]+limit|too many requests|billing[ _-]+(hard[ _-]+limit|limit[ _-]+(exceeded|reached))|out of credits?|credits?[ _-]+(exhausted|depleted)|insufficient[ _-]+credits?|no credits? (remaining|left)'
CREDIT_ERROR_PATTERN="error|failed|exceeded|exhausted|insufficient|too many requests|rate[ _-]*limit|usage[ _-]*limit|quota[ _-]+(reached|exceeded)|limit reached|denied|unavailable|depleted|429"
OBJECTIVE_QUEUE="0"
# 3-agent handoff bus (opt-in; see --watchdog / --github-handoff below).
WATCHDOG_AGENT=""
GITHUB_HANDOFF="0"
LOOP_BUS_SELFTEST="0"
LOOP_BUS_DIR="$ROOT/reports/loop_bus"
BLIND_EXIT=0
LAST_REJECTION_ERROR_CLASS=""
CONSECUTIVE_SAME_ERROR_STALL=0
AGENT=opencode
if command -v codex >/dev/null 2>&1; then
    AGENT=codex
fi

usage() {
    cat <<'EOF'
Usage: checks/run_ratchet_loop.sh [options]

Options:
  --branch NAME          Git branch to run on (default: current non-main branch, or new ratchet/run-* branch)
  --suite NAME           Eval suite name (default: pdf_e2e in mock, any_file_e2e in live or --objective-queue)
                         blind_benchmark uses the full pack, requires bwrap for agent runs,
                         and uses offline trials in mock mode and during dry runs.
                         Live blind trials use the standalone runner without F12 budget enforcement.
  --agent codex|opencode Run Codex if available, otherwise OpenCode (default)
  --mode mock|live       Eval mode (default: mock)
  --cases CSV            Comma-separated case IDs (in --mode live when unset, defaults to 10-case slice)
  --k N                  Trials per case for eval harness (default: 2 for blind_benchmark, otherwise 1)
  --workers N            Parallel eval workers (mock: processes; live: threads; default: 2)
  --budget INR           Explicit F12 spend cap passed to the eval runner (default: 40)
  --target-pass-rate R   Stop early once pass rate >= R in [0, 1] (default: 0.90)
  --objective-queue      Accept a commit when ./init.sh is green and either the eval score
                         improves OR a Phase 3 feature_list.json objective flips green
                         without regressing the eval score (mock mode only; defaults suite to any_file_e2e)
  --max-seconds N        Wall-clock cap in seconds (default: 9000 = 2.5h)
  --max-flat N           Stop after N consecutive non-improving iterations (default: 2)
  --max-iters N          Maximum iterations; 0 = unlimited (default: 5)
  --wait-for-credits     Pause and retry agent or live blind_benchmark credit failures
                         without using iterations, flat counts or active time while asleep
  --credit-poll-seconds N     Seconds between credit retries (default: 600 = 10m)
  --max-credit-wait-seconds N Total credit sleep budget per run (default: 21600 = 6h)
  --dry-run              Validate preconditions, run baseline eval score check, and exit
  --watchdog <agent>     On harness/grader failure ONLY (grading_error>0, runner
                         crash, or JSON parse failure; never normal accounting
                         failures): write reports/loop_bus/state.json, spin a
                         temp git worktree on harness/fix-<ts> from HEAD, run
                         the watchdog agent restricted to checks/, verify
                         (bash -n, sensor/agent-docs lints, --dry-run), open a
                         draft PR via gh (fallback: harness_incidents.md),
                         remove the worktree, exit cleanly. Never touches the
                         Astra ratchet/run-* branch commits.
  --github-handoff       When Astra stalls (2 consecutive rejected iterations
                         on the same error_class): append a sanitized ticket
                         to reports/loop_bus/neon_tickets.jsonl and open one
                         gh issue labelled neon-assist per error_class
                         (deduped; local ticket is the fallback if gh fails).
  --loop-bus-selftest    Offline loop-bus smoke test (sanitizer stripping,
                         error_class dedupe, state-file writing); implies
                         --dry-run: never calls gh, spawns a worktree, or
                         invokes any agent.
  -h, --help             Show this help message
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
        --agent)
            AGENT="${2:?missing value for --agent}"
            shift 2
            ;;
        --mode)
            MODE="${2:?missing value for --mode}"
            shift 2
            ;;
        --cases)
            val="${2:?missing value for --cases}"
            if [[ "$CASES_EXPLICIT" == "1" && -n "$CASES" ]]; then
                CASES="${CASES},${val}"
            else
                CASES="$val"
            fi
            CASES_EXPLICIT="1"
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
        --target-pass-rate)
            TARGET_PASS_RATE="${2:?missing value for --target-pass-rate}"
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
        --wait-for-credits)
            WAIT_FOR_CREDITS=1
            shift
            ;;
        --credit-poll-seconds|--max-credit-wait-seconds)
            if [[ ! "${2:-}" =~ ^[1-9][0-9]*$ ]]; then
                echo "Error: $1 requires a positive integer." >&2
                exit 2
            fi
            if [[ "$1" == --credit-poll-seconds ]]; then
                CREDIT_POLL_SECONDS="$2"
            else
                MAX_CREDIT_WAIT_SECONDS="$2"
            fi
            shift 2
            ;;
        --dry-run)
            DRY_RUN="1"
            shift
            ;;
        --watchdog)
            WATCHDOG_AGENT="${2:?missing value for --watchdog}"
            shift 2
            ;;
        --github-handoff)
            GITHUB_HANDOFF="1"
            shift
            ;;
        --loop-bus-selftest)
            LOOP_BUS_SELFTEST="1"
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

case "$AGENT" in
    codex) AGENT_BIN=codex; AGENT_ARGS=(exec --full-auto) ;;
    opencode) AGENT_BIN="${OPENCODE_BIN:-opencode}"; AGENT_ARGS=(run) ;;
    *) echo "Error: --agent must be codex or opencode." >&2; exit 2 ;;
esac

if [[ -n "$WATCHDOG_AGENT" && ! "$WATCHDOG_AGENT" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "Error: --watchdog must be a simple agent command name (got '$WATCHDOG_AGENT')." >&2
    exit 2
fi
case "$WATCHDOG_AGENT" in
    codex) WATCHDOG_BIN=codex; WATCHDOG_ARGS=(exec --full-auto) ;;
    opencode) WATCHDOG_BIN="${OPENCODE_BIN:-opencode}"; WATCHDOG_ARGS=(run) ;;
    "") WATCHDOG_BIN=""; WATCHDOG_ARGS=() ;;
    *) WATCHDOG_BIN="$WATCHDOG_AGENT"; WATCHDOG_ARGS=() ;;
esac

# --- 3-agent handoff bus (reports/loop_bus/) ------------------------------
# Anti-leak wall: every record written to the bus is built from allowlists
# (sanitized error_class / stall count / subsystem / symptom only). Raw
# exception text, sources.json paths, expected assets/net_profit numbers and
# any ground-truth answer never reach state.json, neon tickets, incidents,
# PR bodies or GitHub issues. --dry-run never calls gh, spawns a worktree,
# or invokes an agent (guarded in each entry point below).
loop_bus_python() {
    uv run python - "$@" <<'PY'
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ALLOWED_SUBSYSTEMS = {"blind_benchmark", "pdf_e2e", "any_file_e2e", "ratchet_loop",
                      "eval_harness", "grading", "unknown"}
ALLOWED_SYMPTOMS = {"grading_error", "runner_crash", "json_parse_failure",
                    "stall_same_error_class", "repeated_rejection",
                    "eval_runner_failure", "init_failure", "sensor_failure",
                    "protected_harness", "no_improvement", "no_changes",
                    "agent_failure", "timeout", "unknown"}
ALLOWED_KINDS = {"watchdog", "harness_failure", "neon_ticket", "neon_fallback",
                 "dry_run_snapshot", "selftest_state"}
BAD_SUBSTRINGS = ("sources.json", "sources/", "/fixtures/", "assets", "net_profit",
                  "net profit", "expected", "ground_truth", "ground truth",
                  "answer", "secret", "password", "api_key", ".xlsx", ".xls",
                  ".pdf", ".csv", "/home/", "reports/eval", "blind_benchmark/sources")
TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")


def san_error_class(raw):
    text = str(raw or "").strip()
    low = text.casefold()
    if not text or len(text) > 64 or any(bad in low for bad in BAD_SUBSTRINGS):
        return "unknown"
    return text if TOKEN.fullmatch(text) else "unknown"


def san_subsystem(raw):
    text = str(raw or "").strip()
    if text in ALLOWED_SUBSYSTEMS:
        return text
    low = text.casefold()
    if "blind" in low:
        return "blind_benchmark"
    if "pdf" in low:
        return "pdf_e2e"
    if "any_file" in low:
        return "any_file_e2e"
    if "grading" in low:
        return "grading"
    if "eval" in low or "runner" in low or "grade" in low:
        return "eval_harness"
    if "ratchet" in low:
        return "ratchet_loop"
    return "unknown"


def san_symptom(raw, error_class="unknown"):
    text = str(raw or "").strip()
    if text in ALLOWED_SYMPTOMS:
        return text
    low = text.casefold()
    if "grading" in low or "grading" in str(error_class).casefold():
        return "grading_error"
    if "json" in low:
        return "json_parse_failure"
    if "crash" in low or "runner" in low:
        return "runner_crash"
    if "timeout" in low:
        return "timeout"
    if "init" in low:
        return "init_failure"
    if "sensor" in low or "lint" in low:
        return "sensor_failure"
    if "protected" in low:
        return "protected_harness"
    if "stall" in low or "repeated" in low:
        return "stall_same_error_class"
    return "unknown"


def san_stall(raw):
    try:
        return max(0, min(999, int(raw)))
    except (TypeError, ValueError):
        return 0


def make_record(kind, error_class, stall, subsystem, symptom, dry_run, status="open"):
    kind = kind if kind in ALLOWED_KINDS else "harness_failure"
    status = status if re.fullmatch(r"[A-Za-z_-]{1,32}", str(status)) else "open"
    return {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kind": kind,
        "error_class": san_error_class(error_class),
        "stall_count": san_stall(stall),
        "subsystem": san_subsystem(subsystem),
        "symptom": san_symptom(symptom, error_class),
        "status": status,
        "dry_run": str(dry_run) == "1",
    }


def count_grading(node):
    count, first_class = 0, None
    if isinstance(node, dict):
        sibling = san_error_class(node.get("error_class"))
        for key, value in node.items():
            if key == "grading_error" and value not in (None, "", 0, False):
                count += 1
                first_class = first_class or (sibling if sibling != "unknown" else "GradingError")
            elif key == "grading_error_count" and isinstance(value, (int, float)) and value > 0:
                count = max(count, int(value))
                first_class = first_class or "GradingError"
            elif key == "grading_errors" and isinstance(value, list) and value:
                count = max(count, len(value))
                first_class = first_class or "GradingError"
            sub_count, sub_class = count_grading(value)
            count += sub_count
            first_class = first_class or sub_class
    elif isinstance(node, list):
        for item in node:
            sub_count, sub_class = count_grading(item)
            count += sub_count
            first_class = first_class or sub_class
    return count, first_class


def main(argv):
    mode = argv[1]
    if mode == "sanitize_fields":
        rec = make_record("harness_failure", argv[2], argv[3], argv[4], argv[5], argv[6])
        print(f"{rec['error_class']} {rec['subsystem']} {rec['symptom']}")
    elif mode == "write_state":
        directory = Path(argv[2])
        directory.mkdir(parents=True, exist_ok=True)
        rec = make_record(argv[3], argv[4], argv[5], argv[6], argv[7], argv[8])
        tmp = directory / "state.json.tmp"
        tmp.write_text(json.dumps(rec, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(directory / "state.json")
        print(json.dumps(rec, sort_keys=True))
    elif mode == "append_ticket":
        directory = Path(argv[2])
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "neon_tickets.jsonl"
        rec = make_record("neon_ticket", argv[3], argv[4], argv[5], argv[6], argv[7])
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    old = json.loads(line)
                except ValueError:
                    continue
                if (old.get("error_class") == rec["error_class"]
                        and old.get("subsystem") == rec["subsystem"]
                        and old.get("status") not in ("closed", "resolved")):
                    print(json.dumps({"deduped": True, **rec}, sort_keys=True))
                    return 3
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec, sort_keys=True) + "\n")
        print(json.dumps(rec, sort_keys=True))
    elif mode == "detect":
        path = Path(argv[2])
        runner_exit = int(argv[3]) if str(argv[3]).lstrip("-").isdigit() else 1
        if not path.is_file():
            if runner_exit:
                print("1 runner_crash RunnerCrash 0")
            else:
                print("0 none unknown 0")
            return 0
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            print("1 json_parse_failure JSONDecodeError 0")
            return 0
        count, first_class = count_grading(payload)
        if count > 0:
            print(f"1 grading_error {first_class or 'GradingError'} {count}")
        elif runner_exit:
            print("1 runner_crash RunnerCrash 0")
        else:
            print("0 none unknown 0")
    elif mode == "top_error":
        path, fallback_sub = Path(argv[2]), argv[3]
        error_class, subsystem, symptom = "NoImprovement", san_subsystem(fallback_sub), "no_improvement"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            payload = None
        rows = payload.get("results") if isinstance(payload, dict) else None
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict) or row.get("passed", True):
                    continue
                candidate = san_error_class(row.get("error_class") or row.get("failure_type"))
                if candidate != "unknown":
                    error_class = candidate
                subsystem = san_subsystem(row.get("stage") or fallback_sub)
                break
        print(f"{error_class} {subsystem} {symptom}")
    elif mode == "scan_rejections":
        path = Path(argv[2])
        best = ("unknown", 0, "unknown", "repeated_rejection")
        run_class, run_sub, run_len, run_sym = None, None, 0, "repeated_rejection"
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                ec = san_error_class(row.get("error_class"))
                sub = san_subsystem(row.get("subsystem"))
                sym = san_symptom(row.get("symptom"), ec)
                if (ec, sub) == (run_class, run_sub):
                    run_len += 1
                else:
                    run_class, run_sub, run_len, run_sym = ec, sub, 1, sym
                if run_len > best[1]:
                    best = (ec, run_len, sub, run_sym)
        if best[1] >= 2:
            print(f"{best[0]} {best[1]} {best[2]} {best[3]}")
    elif mode == "restrict_worktree":
        # Revert every tracked change outside checks/ and delete untracked
        # files outside checks/ (renames/deletes included). Staging is reset
        # first so staged renames cannot slip through.
        import shutil
        import subprocess
        work = Path(argv[2])
        before = subprocess.run(["git", "-C", str(work), "status", "--porcelain=v1", "-z"],
                                check=True, capture_output=True).stdout
        subprocess.run(["git", "-C", str(work), "reset", "-q", "HEAD"], capture_output=True)
        subprocess.run(["git", "-C", str(work), "checkout", "HEAD", "--", ".", ":!checks/"],
                       capture_output=True)
        untracked = subprocess.run(["git", "-C", str(work), "ls-files", "--others",
                                     "--exclude-standard", "-z"],
                                    check=True, capture_output=True).stdout
        reverted = 0
        for raw in untracked.split(b"\0"):
            if not raw:
                continue
            rel = raw.decode(errors="surrogateescape")
            if rel.startswith("checks/"):
                continue
            target = work / rel
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists() or target.is_symlink():
                target.unlink()
            reverted += 1
        print(f"{len([e for e in before.split(bytes([0])) if e]) + reverted}")
    elif mode == "read_signal":
        try:
            row = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
        except (ValueError, OSError):
            row = {}
        if not isinstance(row, dict):
            row = {}
        print(f"{san_error_class(row.get('error_class'))} "
              f"{san_subsystem(row.get('subsystem'))} "
              f"{san_symptom(row.get('symptom'), row.get('error_class'))}")
    else:
        print(f"unknown loop_bus_python mode: {mode}", file=sys.stderr)
        return 2
    return 0


sys.exit(main(sys.argv))
PY
}

loop_bus_write_state() {
    local dir="$1" kind="$2" error_class="$3" stall="$4" subsystem="$5" symptom="$6"
    mkdir -p "$dir"
    loop_bus_python write_state "$dir" "$kind" "$error_class" "$stall" "$subsystem" "$symptom" "$DRY_RUN"
}

loop_bus_append_ticket() {
    local dir="$1" error_class="$2" stall="$3" subsystem="$4" symptom="$5"
    mkdir -p "$dir"
    loop_bus_python append_ticket "$dir" "$error_class" "$stall" "$subsystem" "$symptom" "$DRY_RUN"
}

loop_bus_detect() {
    loop_bus_python detect "$1" "$2"
}

loop_bus_sanitized() {
    loop_bus_python sanitize_fields "$1" "$2" "$3" "$4" "$DRY_RUN"
}

loop_bus_incident_log() {
    local error_class="$1" subsystem="$2" symptom="$3" note="$4"
    local san_ec san_sub san_sym
    read -r san_ec san_sub san_sym < <(loop_bus_sanitized "$error_class" 1 "$subsystem" "$symptom")
    mkdir -p "$LOOP_BUS_DIR"
    printf -- '- %s error_class=%s subsystem=%s symptom=%s note=%s\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$san_ec" "$san_sub" "$san_sym" "$note" \
        >> "$LOOP_BUS_DIR/harness_incidents.md"
}

loop_bus_neon_handoff() {
    local error_class="$1" stall="$2" subsystem="$3" symptom="$4"
    [[ "$stall" =~ ^[0-9]+$ ]] || stall=0
    local san_ec san_sub san_sym rc=0
    read -r san_ec san_sub san_sym < <(loop_bus_sanitized "$error_class" "$stall" "$subsystem" "$symptom")
    echo "[loop_bus] neon handoff: error_class=$san_ec stall=$stall subsystem=$san_sub symptom=$san_sym"
    if [[ "$DRY_RUN" == "1" ]]; then
        echo "[loop_bus] dry-run: neon ticket/gh issue skipped (no gh call)"
        return 0
    fi
    rc=0
    loop_bus_append_ticket "$LOOP_BUS_DIR" "$san_ec" "$stall" "$san_sub" "$san_sym" >/dev/null || rc=$?
    if [[ "$rc" == "3" ]]; then
        echo "[loop_bus] neon ticket deduped for error_class=$san_ec subsystem=$san_sub (already open)"
        return 0
    fi
    if [[ "$rc" != "0" ]]; then
        echo "[loop_bus] neon ticket append failed (rc=$rc); continuing"
        return 0
    fi
    if ! command -v gh >/dev/null 2>&1; then
        echo "[loop_bus] gh unavailable; local neon ticket retained in reports/loop_bus/neon_tickets.jsonl"
        return 0
    fi
    local existing=""
    existing="$(gh issue list --label neon-assist --state open --search "$san_ec in:title" --json number,title --limit 20 2>/dev/null || true)"
    if uv run python - "$existing" "$san_ec" <<'PYEOF'
import json
import sys

try:
    rows = json.loads(sys.argv[1] or "[]")
except ValueError:
    rows = []
raise SystemExit(0 if any(isinstance(r, dict) and r.get("number") for r in rows) else 1)
PYEOF
    then
        echo "[loop_bus] open neon-assist issue already exists for error_class=$san_ec; skipping gh issue create"
        return 0
    fi
    local body_file="$LOOP_BUS_DIR/neon-issue-body.md"
    mkdir -p "$LOOP_BUS_DIR"
    {
        printf -- '- error_class: %s\n- stall_count: %s\n- subsystem: %s\n- symptom: %s\n' \
            "$san_ec" "$stall" "$san_sub" "$san_sym"
        printf -- '%s\n' "Sanitized stall ticket only; no case data, paths, or expected amounts included."
    } > "$body_file"
    if gh issue create --label neon-assist \
            --title "[neon-assist] $san_ec ($san_sub)" \
            --body-file "$body_file" >/dev/null 2>&1; then
        echo "[loop_bus] gh issue created (label neon-assist) for error_class=$san_ec"
    else
        echo "[loop_bus] gh issue create failed; local neon ticket retained in reports/loop_bus/neon_tickets.jsonl"
    fi
    return 0
}

loop_bus_note_rejection() {
    local error_class="$1" subsystem="$2" symptom="$3"
    if [[ -n "$LAST_REJECTION_ERROR_CLASS" && "$error_class" == "$LAST_REJECTION_ERROR_CLASS" ]]; then
        CONSECUTIVE_SAME_ERROR_STALL=$((CONSECUTIVE_SAME_ERROR_STALL + 1))
    else
        LAST_REJECTION_ERROR_CLASS="$error_class"
        CONSECUTIVE_SAME_ERROR_STALL=1
    fi
    if [[ "$GITHUB_HANDOFF" == "1" && "$CONSECUTIVE_SAME_ERROR_STALL" -ge 2 ]]; then
        loop_bus_neon_handoff "$error_class" "$CONSECUTIVE_SAME_ERROR_STALL" "$subsystem" "$symptom" || true
    fi
}

loop_bus_watchdog() {
    local error_class="$1" stall="$2" subsystem="$3" symptom="$4"
    [[ "$stall" =~ ^[0-9]+$ ]] || stall=0
    local san_ec san_sub san_sym
    read -r san_ec san_sub san_sym < <(loop_bus_sanitized "$error_class" "$stall" "$subsystem" "$symptom")
    loop_bus_write_state "$LOOP_BUS_DIR" watchdog "$san_ec" "$stall" "$san_sub" "$san_sym" >/dev/null
    echo "[loop_bus] watchdog ($WATCHDOG_AGENT): error_class=$san_ec subsystem=$san_sub symptom=$san_sym stall=$stall"
    echo "[loop_bus] state written to reports/loop_bus/state.json"
    if [[ "$DRY_RUN" == "1" ]]; then
        echo "[loop_bus] dry-run: watchdog skipped (no worktree, agent, or gh call)"
        return 0
    fi
    if [[ -z "$WATCHDOG_AGENT" ]]; then
        echo "[loop_bus] no --watchdog agent configured; recorded state only"
        return 0
    fi
    if ! command -v "$WATCHDOG_BIN" >/dev/null 2>&1; then
        echo "[loop_bus] watchdog agent '$WATCHDOG_AGENT' not found; logging incident"
        loop_bus_incident_log "$san_ec" "$san_sub" "$san_sym" "watchdog_agent_unavailable branch=none"
        return 0
    fi
    local ts branch wt verify_log prompt_file body_file
    ts="$(date -u +%Y%m%d-%H%M%S)"
    branch="harness/fix-$ts"
    verify_log="$LOOP_BUS_DIR/watchdog-$ts.log"
    mkdir -p "$LOOP_BUS_DIR"
    wt="$(mktemp -d "$LOOP_BUS_DIR/.wt-XXXXXX")"
    if ! git worktree add -b "$branch" "$wt" HEAD >>"$verify_log" 2>&1; then
        echo "[loop_bus] git worktree add failed; logging incident"
        loop_bus_incident_log "$san_ec" "$san_sub" "$san_sym" "worktree_add_failed branch=$branch"
        rm -rf "$wt"
        git worktree prune >/dev/null 2>&1 || true
        return 0
    fi
    prompt_file="$LOOP_BUS_DIR/watchdog-prompt-$ts.txt"
    {
        printf -- '%s\n' "You are the watchdog agent for a harness/grader failure. Fix it editing ONLY files under checks/ in this worktree."
        printf -- '%s\n' "Do not edit src/, tests/, or AGENTS.md. Do not commit. Do not read tests/fixtures/blind_benchmark/ sources or answers."
        printf -- '- error_class: %s\n- stall_count: %s\n- subsystem: %s\n- symptom: %s\n' \
            "$san_ec" "$stall" "$san_sub" "$san_sym"
        printf -- '%s\n' "Prefer editing the existing checks/run_ratchet_loop.sh; do not add new .py/.sh files. Keep the fix general and verify bash -n plus the checks/ lints."
    } > "$prompt_file"
    echo "[loop_bus] worktree $wt on branch $branch; invoking $WATCHDOG_AGENT restricted to checks/"
    (cd "$wt" && timeout 1200 "$WATCHDOG_BIN" "${WATCHDOG_ARGS[@]}" "$(cat "$prompt_file")") \
        >>"$verify_log" 2>&1 || echo "[loop_bus] watchdog agent exited nonzero (see $verify_log)"
    loop_bus_python restrict_worktree "$wt" >>"$verify_log" 2>&1 || true
    local verify_ok=1
    (
        cd "$wt"
        bash -n checks/run_ratchet_loop.sh
        uv run python checks/lint_sensor_immutability.py
        uv run python checks/lint_agent_docs.py
        if grep -q -- '--watchdog' checks/run_ratchet_loop.sh; then
            ./checks/run_ratchet_loop.sh --suite blind_benchmark --mode live --agent codex \
                --watchdog "$WATCHDOG_AGENT" --github-handoff --dry-run
        else
            ./checks/run_ratchet_loop.sh --suite blind_benchmark --mode live --agent codex --dry-run
        fi
    ) >>"$verify_log" 2>&1 || verify_ok=0
    local changed=""
    changed="$(git -C "$wt" status --porcelain -- checks/)"
    if [[ "$verify_ok" == "1" && -n "$changed" ]]; then
        git -C "$wt" add -- checks/
        git -C "$wt" commit -q -m "harness: watchdog fix $san_sym ($san_sub)"
        body_file="$LOOP_BUS_DIR/pr-body-$ts.md"
        {
            printf -- '%s\n' "Draft watchdog fix for a harness/grader failure (sanitized):"
            printf -- '- error_class: %s\n- stall_count: %s\n- subsystem: %s\n- symptom: %s\n- branch: %s\n' \
                "$san_ec" "$stall" "$san_sub" "$san_sym" "$branch"
            printf -- '%s\n' "No case data, fixture paths, or expected amounts are included."
        } > "$body_file"
        if git -C "$wt" push -u origin "$branch" >>"$verify_log" 2>&1 \
            && command -v gh >/dev/null 2>&1 \
            && gh pr create --draft --head "$branch" \
                --title "harness: watchdog fix $san_sym" --body-file "$body_file" >>"$verify_log" 2>&1; then
            echo "[loop_bus] draft PR opened for branch $branch"
        else
            echo "[loop_bus] gh pr create unavailable/failed; logging incident for branch $branch"
            loop_bus_incident_log "$san_ec" "$san_sub" "$san_sym" "pr_fallback branch=$branch"
        fi
    else
        echo "[loop_bus] watchdog produced no verified checks/ change; logging incident"
        loop_bus_incident_log "$san_ec" "$san_sub" "$san_sym" "watchdog_no_verified_change branch=$branch"
    fi
    if ! git worktree remove --force "$wt" >>"$verify_log" 2>&1; then
        rm -rf "$wt"
        git worktree prune >>"$verify_log" 2>&1 || true
    fi
    echo "[loop_bus] watchdog complete; worktree removed (branch $branch retained, ratchet branch untouched)"
    return 0
}

loop_bus_handle_harness() {
    # Returns 0 only when a watchdog was dispatched (caller exits cleanly).
    local results_file="$1" runner_exit="$2" subsystem="$3"
    local detected is_harness sym ec count
    detected="$(loop_bus_detect "$results_file" "$runner_exit")"
    read -r is_harness sym ec count <<<"$detected"
    if [[ "$is_harness" != "1" ]]; then
        return 1
    fi
    loop_bus_write_state "$LOOP_BUS_DIR" harness_failure "$ec" 1 "$subsystem" "$sym" >/dev/null
    echo "[loop_bus] harness/grader failure detected: symptom=$sym error_class=$ec count=$count"
    if [[ -n "$WATCHDOG_AGENT" && "$DRY_RUN" != "1" ]]; then
        loop_bus_watchdog "$ec" 1 "$subsystem" "$sym" || true
        return 0
    fi
    if [[ "$DRY_RUN" == "1" ]]; then
        echo "[loop_bus] dry-run: harness state recorded, watchdog/gh/worktree/agent skipped"
    else
        echo "[loop_bus] no --watchdog configured; harness state recorded only"
    fi
    return 1
}

agent_credit_failure() {
    local status="$1" log="$2" offset="${3:-0}"
    (( status != 0 )) || return 1
    # Restrict the window to this attempt before excluding diff and source lines.
    tail -c "+$((offset + 1))" "$log" | tail -n 30 |
        grep -avE '^([+-]|[0-9]+:)' | grep -aiE "$CREDIT_PATTERN" >/dev/null
}

loop_bus_selftest() {
    local tmp rc1 rc2 lines
    mkdir -p "$LOOP_BUS_DIR"
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/loop-bus-selftest-XXXXXX")"
    loop_bus_write_state "$tmp" selftest_state "JSONDecodeError" 2 "eval_harness" "json_parse_failure" >/dev/null
    [[ -f "$tmp/state.json" ]]
    # Sanitizer: poisoned fields must never reach the bus output.
    loop_bus_write_state "$tmp" selftest_state \
        "tests/fixtures/blind_benchmark/sources.json assets=987654321 net_profit=123456789" \
        2 "blind_benchmark" "grading_error assets=987654321 sources.json" >/dev/null
    if grep -Fq "sources.json" "$tmp/state.json" \
        || grep -Fq "987654321" "$tmp/state.json" \
        || grep -Fq "123456789" "$tmp/state.json" \
        || grep -Fq "net_profit" "$tmp/state.json" \
        || grep -Fq "assets=" "$tmp/state.json"; then
        echo "loop_bus_selftest: sanitizer=FAIL (leaked field in state.json)" >&2
        rm -rf "$tmp"
        return 1
    fi
    # Dedupe: same error_class+subsystem appends once; a new class appends.
    rc1=0; rc2=0
    loop_bus_append_ticket "$tmp" "GradingError" 2 "grading" "grading_error" >/dev/null || rc1=$?
    loop_bus_append_ticket "$tmp" "GradingError" 2 "grading" "grading_error" >/dev/null || rc2=$?
    lines="$(wc -l < "$tmp/neon_tickets.jsonl")"
    lines="$(printf -- '%s' "$lines" | tr -d ' ')"
    if [[ "$rc1" != "0" || "$rc2" != "3" || "$lines" != "1" ]]; then
        echo "loop_bus_selftest: dedupe=FAIL rc1=$rc1 rc2=$rc2 lines=$lines" >&2
        rm -rf "$tmp"
        return 1
    fi
    loop_bus_append_ticket "$tmp" "JSONDecodeError" 2 "eval_harness" "json_parse_failure" >/dev/null
    lines="$(wc -l < "$tmp/neon_tickets.jsonl" | tr -d ' ')"
    if [[ "$lines" != "2" ]]; then
        echo "loop_bus_selftest: dedupe=FAIL lines=$lines after new error_class" >&2
        rm -rf "$tmp"
        return 1
    fi
    # Detect: grading_error in results is a harness failure; poison stays out.
    printf -- '{"cases":[{"grading_error":"x assets=987654321 tests/fixtures/blind_benchmark/sources.json","error_class":"GradingError"}]}\n' \
        > "$tmp/results.json"
    local detected
    detected="$(loop_bus_detect "$tmp/results.json" 0)"
    case "$detected" in
        "1 grading_error GradingError 1") ;;
        *) echo "loop_bus_selftest: detect=FAIL got [$detected]" >&2; rm -rf "$tmp"; return 1 ;;
    esac
    local log="$tmp/agent.log"
    awk 'BEGIN { for (i = 1; i <= 100; i++) print (i == 5 ? "429" : "working") }' > "$log"
    if agent_credit_failure 1 "$log"; then
        echo "loop_bus_selftest: stale 429 triggered pause" >&2
        rm -rf "$tmp"
        return 1
    fi
    printf '%s\n' '+429' '-rate_limit_exceeded' '1234:429' >> "$log"
    if agent_credit_failure 1 "$log"; then
        echo "loop_bus_selftest: code triggered pause" >&2
        rm -rf "$tmp"
        return 1
    fi
    printf '%s\n' 'rate_limit_exceeded' 'agent stopped' >> "$log"
    if ! agent_credit_failure 1 "$log"; then
        echo "loop_bus_selftest: missed recent rate limit" >&2
        rm -rf "$tmp"
        return 1
    fi
    printf '%s\n' '429' >> "$log"
    if agent_credit_failure 0 "$log"; then
        echo "loop_bus_selftest: successful agent triggered pause" >&2
        rm -rf "$tmp"
        return 1
    fi
    rm -rf "$tmp"
    # Record the dry-run snapshot in the real bus dir (git-ignored reports/).
    loop_bus_write_state "$LOOP_BUS_DIR" dry_run_snapshot "unknown" 0 "unknown" "unknown" >/dev/null
    echo "loop_bus_selftest: state_file=PASS sanitizer=PASS dedupe=PASS detect=PASS dry_run_no_gh_no_worktree_no_agent=PASS agent_credit_checks=PASS"
    return 0
}

if [[ "$LOOP_BUS_SELFTEST" == "1" ]]; then
    loop_bus_selftest
    exit 0
fi
if [[ "$DRY_RUN" == "1" && ( -n "$WATCHDOG_AGENT" || "$GITHUB_HANDOFF" == "1" ) ]]; then
    loop_bus_selftest
fi

if [[ "$SUITE" == blind_benchmark ]]; then
    EVAL_K="${EVAL_K:-2}"
    if [[ -n "$CASES" || "$OBJECTIVE_QUEUE" == 1 ]]; then
        echo "blind_benchmark requires the full pack and its own reward gate." >&2
        exit 2
    fi
else
    EVAL_K="${EVAL_K:-1}"
    mkdir -p "$ROOT/reports"
fi

if [[ "$MODE" != "mock" && "$MODE" != "live" ]]; then
    echo "Error: --mode must be 'mock' or 'live' (got '$MODE')." >&2
    exit 2
fi

if [[ "$MODE" == "live" && "$SUITE" != blind_benchmark ]]; then
    if [[ -f "$ROOT/.env" ]]; then
        set -a
        # shellcheck disable=SC1091
        source "$ROOT/.env"
        set +a
    fi
    export USD_TO_INR_RATE="${USD_TO_INR_RATE:-86}"
    if [[ "$CASES_EXPLICIT" != "1" && -z "$CASES" ]]; then
        CASES="$DEFAULT_LIVE_CASES"
    fi
fi

if [[ "$SUITE_EXPLICIT" != "1" ]]; then
    if [[ "$OBJECTIVE_QUEUE" == "1" || "$MODE" == "live" ]]; then
        SUITE="any_file_e2e"
    elif [[ -n "$CASES" ]]; then
        if ! uv run python - "$CASES" <<'PY'
import sys
from checks.evals.runner import filter_test_cases, load_test_cases

try:
    cases = load_test_cases("pdf_e2e", "mock")
    filter_test_cases(cases, [sys.argv[1]])
except Exception:
    raise SystemExit(1)
PY
        then
            SUITE="any_file_e2e"
        fi
    fi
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

if ! uv run python - "$TARGET_PASS_RATE" <<'PY'
from decimal import Decimal, InvalidOperation
import sys

try:
    value = Decimal(sys.argv[1])
except InvalidOperation:
    raise SystemExit(1)
raise SystemExit(0 if value.is_finite() and Decimal("0") <= value <= Decimal("1") else 1)
PY
then
    echo "Error: --target-pass-rate must be a decimal between 0 and 1 (got '$TARGET_PASS_RATE')." >&2
    exit 2
fi

if [[ ! "$EVAL_K" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: --k must be a positive integer (got '$EVAL_K')." >&2
    exit 2
fi

if [[ -n "$EVAL_WORKERS" && ! "$EVAL_WORKERS" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: --workers must be a positive integer (got '$EVAL_WORKERS')." >&2
    exit 2
fi

if [[ ! "$MAX_ITERS" =~ ^[0-9]+$ ]]; then
    echo "Error: --max-iters must be a non-negative integer (got '$MAX_ITERS')." >&2
    exit 2
fi

if [[ "$SUITE" == blind_benchmark && "$DRY_RUN" == 1 ]]; then
    echo "Dry run: blind_benchmark mode=$MODE k=$EVAL_K (offline validation, no agent or git changes)"
elif ! git diff --quiet || ! git diff --cached --quiet; then
    echo "Error: tracked files have uncommitted changes. Commit or stash before running ratchet loop." >&2
    exit 1
fi

CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [[ "$SUITE" == blind_benchmark && "$DRY_RUN" == 1 ]]; then
    BRANCH="$CURRENT_BRANCH"
elif [[ -n "$BRANCH" ]]; then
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

if [[ "$DRY_RUN" != "1" ]] && ! command -v "$AGENT_BIN" >/dev/null 2>&1; then
    echo "Error: '$AGENT_BIN' not found on PATH. Install $AGENT or select another --agent." >&2
    exit 1
fi

# Keep the blind path independent of decks, traces, objectives and progress.txt.
if [[ "$SUITE" == blind_benchmark ]]; then
    if [[ -d "$LOOP_BUS_DIR" ]]; then
        rm -f "$LOOP_BUS_DIR/.blind_harness.json" "$LOOP_BUS_DIR/.blind_rejections.jsonl"
    fi
    uv run python -I - "$MODE" "$EVAL_K" "$DRY_RUN" "$TARGET_PASS_RATE" \
        "$MAX_ITERS" "$MAX_FLAT" "$MAX_SECONDS" "$AGENT_BIN" "$AGENT" \
        "$WAIT_FOR_CREDITS" "$CREDIT_POLL_SECONDS" "$MAX_CREDIT_WAIT_SECONDS" \
        "$CREDIT_PATTERN" "$CREDIT_ERROR_PATTERN" \
        "$WATCHDOG_AGENT" "$GITHUB_HANDOFF" "$LOOP_BUS_DIR" <<'PY' || BLIND_EXIT=$?
from collections import Counter, deque
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata

mode, k, dry, target, limit, max_flat, seconds, agent, kind = sys.argv[1:10]
wait, poll, cap, pattern, error_pattern, bus_watchdog, bus_github, bus_dir = sys.argv[10:]


def bus_signal(name, error_class, subsystem, symptom, iteration=None):
    # Sanitized-only signal for the bash bus (allowlisted tokens; never raw
    # exception text, paths, or amounts). Best-effort: never breaks the loop.
    if dry == "1" or not bus_dir:
        return
    try:
        row = {"error_class": error_class, "subsystem": subsystem, "symptom": symptom}
        if iteration is not None:
            row["iteration"] = int(iteration)
        path = Path(bus_dir) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name.endswith(".jsonl"):
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
        else:
            path.write_text(json.dumps(row, sort_keys=True) + "\n", encoding="utf-8")
    except Exception:
        pass
credit_left = int(cap)
root = Path.cwd()
deadline = time.monotonic() + int(seconds)
manifest = json.loads(Path("tests/fixtures/blind_benchmark/sources.json").read_text())
cases = {c["case_id"]: c for c in manifest["cases"]}
if not cases or len(cases) != len(manifest["cases"]):
    raise SystemExit("Invalid blind manifest")


def normalize(text):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", text).casefold().replace("&", "and"))


def identifiers(case):
    # Pack 1 uses company_name; Pack 2 uses entity_name.
    company = (case.get("company_name") or case.get("entity_name")).split("(")[0].strip()
    firm = re.sub(r"^m/s\s*", "", re.split(r"[,+(]", case["auditor"])[0], flags=re.I).strip()
    supplementary = re.findall(r"\baudit by ([^,+()]+)", case["auditor"], re.I)
    for name in (company, firm, *supplementary):
        stem = re.sub(r"\s+(?:private limited|pvt\.? ltd\.?|llp|trust|& co\.?|& associates)$", "", name, flags=re.I)
        yield normalize(stem)
        yield normalize(stem.replace("&", ""))
    yield normalize(case["case_id"])


blocked = {name for case in cases.values() for name in identifiers(case)}
# Also catch standalone abbreviations without matching inside ordinary words.
aliases = set()
for case in cases.values():
    for field in ("company_name", "entity_name", "auditor"):
        if field not in case:
            continue
        name = re.sub(r"^m/s\s*", "", case[field], flags=re.I)
        match = re.match(r"([A-Z]{3,})\b", name)
        if match:
            aliases.add(match[1].casefold())
if "" in blocked:
    raise SystemExit("Empty blind identifier")


class CreditFailure(Exception):
    pass


def retry_credits(label, operation):
    global deadline, credit_left
    paused = False
    while True:
        try:
            result = operation()
        except CreditFailure:
            if not credit_left:
                print(f"Stopping: --max-credit-wait-seconds={cap} exhausted ({label}).", flush=True)
                sys.exit(0)
            delay = min(int(poll), credit_left)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            print(f"[{stamp}] Paused: {label} credit/quota limit. Retrying in {delay}s.", flush=True)
            started = time.monotonic()
            time.sleep(delay)
            deadline += time.monotonic() - started
            credit_left -= delay
            paused = True
        else:
            if paused:
                print(f"Resumed: {label} completed.", flush=True)
            return result


def check_provider(proc, *, benchmark=False):
    if benchmark:
        # The runner also prints a financial summary table to stderr.
        output = proc.stderr.partition(b"Case ID | Entity | Status")[0]
    else:
        output = proc.stderr + b"\n" + proc.stdout
    output = output.decode(errors="replace")
    if any(re.search(pattern, line, re.I) and (proc.returncode or re.search(error_pattern, line, re.I))
           for line in output.splitlines()):
        raise CreditFailure
    proc.check_returncode()


def run_trial(cmd):
    if wait != "1" or "--offline" in cmd:
        return json.loads(subprocess.check_output(cmd, stderr=subprocess.PIPE, timeout=remaining()))
    proc = subprocess.run(cmd, capture_output=True, timeout=remaining())
    try:
        card = json.loads(proc.stdout)
    except ValueError:
        check_provider(proc)
        raise
    # A successful JSON response can still contain individual provider failures.
    # Never scan financial amounts or ledger names for credit keywords.
    for row in [card, *card.get("cases", [])]:
        for result in (row, row.get("raw_books", {})):
            for key in ("error", "error_class", "grading_error"):
                if re.search(pattern, str(result.get(key, "")), re.I):
                    raise CreditFailure
    check_provider(proc, benchmark=True)
    return card


class Rejection(ValueError):
    """Only trusted, prompt-safe gate diagnostics may use this exception."""


def symptoms(result, diff):
    # Classify locally. Never copy financial values, reasons, previews or exception text.
    error = result.get("error_class")
    if error and error not in ("ValueError", "KeyError", "TypeError", "HTTPException",
                               "RuntimeError", "InvalidOperation", "ValidationError", "JSONDecodeError"):
        error = "Exception"
    message = str(result.get("error", "")).partition("raw_preview=")[0]
    categories, causes = [], []
    if result.get("sign_mismatch") is True or re.search(
        r"sign[_ ]mismatch|balance side conflicts with (?:the )?suggested head", message, re.I
    ):
        categories.append("sign_mismatch")
        causes.append("balance side conflicts with suggested head")
    if error == "JSONDecodeError" or re.search(
        r"JSON (?:object|array|parse|decode)|invalid JSON|JSONDecodeError|F6 response contains duplicate", message, re.I
    ):
        categories.append("json_parse_error")
        causes.append("invalid JSON response or mapping structure")
    if match := re.search(r"\braw_type=(str|dict|list|NoneType|int|float|bool|bytes)\b", message):
        causes.append("raw_type=" + match[1])
    if result["unmapped_count"] or result["status"] == "UNMAPPED" or "unapproved head" in message:
        categories.append("unmapped_head")
        causes.append("unapproved head" if "unapproved head" in message else "missing head mapping")
    if diff:
        categories.append("bs_diff")
    try:
        pnl = Decimal(str(result.get("pnl_diff", 0)))
    except InvalidOperation:
        pnl = None
    if pnl and pnl.is_finite():
        categories.append("pnl_diff")
    return dict(categories=categories, causes=causes, error_class=error or None)


def evaluate():
    cmd = ["uv", "run", "python", "checks/evals/run_blind_benchmark.py", "--json-stdout"]
    if mode == "mock" or dry == "1":
        cmd.append("--offline")
    results = {}
    for trial in range(int(k)):
        card = retry_credits("blind_benchmark", lambda: run_trial(cmd))
        rows = card["cases"]
        if len(rows) != len(cases) or {r["case_id"] for r in rows} != cases.keys():
            raise Rejection("Incomplete or duplicate blind cases")
        for row in rows:
            cid = row["case_id"]
            case = cases[cid]
            if ("raw_books" in row) != bool(case.get("input_raw_books_file")):
                raise Rejection("Raw books coverage changed")
            for variant in ("tb", "raw_books") if "raw_books" in row else ("tb",):
                result = row if variant == "tb" else row[variant]
                status, count = result["status"], result["unmapped_count"]
                diff = Decimal(str(result["bs_diff"])) if "bs_diff" in result else None
                if (status not in {"PASS", "FAIL", "UNMAPPED", "REVIEW", "ERROR", "TRIAGE_422"}
                        or type(count) is not int or count < 0 or "grading_error" in result
                        or (diff is not None and not diff.is_finite())
                        or (status == "PASS" and (diff != 0 or count))):
                    raise Rejection("Invalid blind result")
                results[trial, cid, variant] = (status, count, diff, symptoms(result, diff))
    return results


def score(rows):
    return (sum(status == "PASS" for status, *_ in rows.values()),
            sum(count for _, count, *_ in rows.values()))


def pass_counts(rows):
    return Counter((cid, variant) for (_, cid, variant), row in rows.items() if row[0] == "PASS")


def lost_solid_pass(best, candidate):
    trials = int(k)
    current = pass_counts(candidate)
    return any(best_passes == trials and current[key] < trials
               for key, best_passes in pass_counts(best).items())


def improves(best, candidate):
    if lost_solid_pass(best, candidate):
        return False
    passed, unmapped = score(candidate)
    old_passed, old_unmapped = score(best)
    return passed > old_passed or (
        passed == old_passed and unmapped < old_unmapped
        and all(status != "ERROR" and diff == 0 for status, _, diff, _ in candidate.values())
    )


def prompt(rows):
    summaries = []
    for (_, cid, variant), (status, _, _, details) in rows.items():
        if status == "PASS":
            continue
        entity = cases[cid]["entity_type"]
        summaries.append(dict(
            entity_type=entity if entity in {"company", "llp", "npo_trust"} else "other",
            variant=variant, status=status, **details,
        ))
    pivot = ""
    if rejections:
        pivot = ("Recent rejected attempts: " + json.dumps(list(rejections)) + "\n"
                 "You MUST try a structurally different fix. Do not repeat or lightly tweak "
                 "a rejected approach. Explain how your approach differs.\n")
    return ("Implement one general fix. Edit EXISTING files in src/ only. NEVER create new files. "
            "Do not commit or hardcode benchmark data. "
            "Never read tests/fixtures/blind_benchmark/ or reports/.\n" + pivot +
            "Use only these anonymous failures:\n" + json.dumps(summaries))


def remaining():
    return max(0, deadline - time.monotonic())


def git(*args, cwd=root, data=None):
    return subprocess.check_output(["git", *args], cwd=cwd, input=data, stderr=subprocess.PIPE)


def sandbox(home, work):
    # Keep writable state outside the source snapshot, including on credit retries.
    cmd = ["bwrap", "--die-with-parent", "--unshare-pid", "--proc", "/proc", "--dev", "/dev",
           "--tmpfs", "/tmp", "--bind", home, "/home/agent", "--bind", work, "/workspace",
           "--ro-bind", work / ".git", "/workspace/.git", "--chdir", "/workspace",
           "--setenv", "HOME", "/home/agent", "--setenv", "PWD", "/workspace"]
    for system in ("/usr", "/bin", "/lib", "/lib64", "/etc", "/run/systemd/resolve"):
        if Path(system).exists():
            cmd.extend(["--ro-bind", system, system])
    for rel in (".local/bin", ".local/share/uv"):
        if (Path.home() / rel).is_dir():
            cmd.extend(["--ro-bind", Path.home() / rel, "/home/agent/" + rel])

    # The snapshot has no project metadata. Keep uv's environment and pytest
    # cache in the temporary home so they cannot become part of the patch.
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    (home / "pyproject.toml").write_text(
        '[project]\nname = "agent-checks"\nversion = "0"\n'
        f'requires-python = {json.dumps(project["requires-python"])}\n'
        f'dependencies = {json.dumps(project["dependencies"] + ["pytest"])}\n'
    )
    cmd.extend(["--setenv", "UV_PROJECT", "/home/agent",
                "--setenv", "PYTEST_ADDOPTS", "-o cache_dir=/tmp/pytest-cache",
                "--setenv", "PYTHONDONTWRITEBYTECODE", "1"])
    if kind == "codex":
        source = Path.home() / ".codex"
        if source.is_dir():
            # Do not import prior conversations, local databases or daemon sockets.
            shutil.copytree(source, home / ".codex", symlinks=True, ignore=shutil.ignore_patterns(
                "packages", "sessions", "archived_sessions", "history*", "session_index*",
                "*.sqlite*", "logs", "log", "cache", "tmp", ".tmp", "shell_snapshots",
                "app-server-*", "*.lock", "*.sock", "memories"))
        cmd.extend(["--setenv", "CODEX_HOME", "/home/agent/.codex"])
    else:
        for rel in (".config/opencode/opencode.json", ".local/share/opencode/auth.json"):
            if (Path.home() / rel).is_file():
                dest = home / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(Path.home() / rel, dest)
                dest.chmod(0o600)

    # Preserve sibling executables and npm's relative node_modules layout.
    binary = Path(shutil.which(agent)).resolve()
    runtime = binary.parent if binary.parent.name == "bin" else binary
    if "node_modules" in binary.parts:
        runtime = next(p for p in binary.parents if p.name == "node_modules")
    mount = Path("/opt/agent") if runtime.is_dir() else Path("/opt/agent") / binary.name
    cmd.extend(["--ro-bind", runtime, mount])
    path = "/opt/agent:/home/agent/.local/bin:/usr/local/bin:/usr/bin:/bin"
    if node := shutil.which("node"):
        cmd.extend(["--ro-bind", Path(node).resolve(), "/opt/node/bin/node"])
        path = "/opt/node/bin:" + path
    cmd.extend(["--setenv", "PATH", path, mount / binary.relative_to(runtime)])
    return cmd


def propose(base, best, work, home, log):
    # Only a source snapshot enters the agent workspace. Hide the original
    # checkout (including .git and ignored files) and isolate process handles.
    subprocess.run(["tar", "-x", "-C", work], input=git("archive", base, "src"), check=True, stderr=subprocess.PIPE)
    git("init", "-q", cwd=work)
    git("add", "-f", "src", cwd=work)
    snapshot = git("write-tree", cwd=work).strip()
    cmd = sandbox(home, work)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("AI_", "XDG_", "GIT_", "CODEX_", "UV_", "VIRTUAL_ENV"))}
    args = ["exec", "--full-auto"] if kind == "codex" else ["run"]
    while True:
        start = log.tell()
        proc = subprocess.run([*cmd, *args, prompt(best)], timeout=remaining(), env=env,
                              stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        if not proc.returncode:
            break
        log.seek(start)
        output = log.read()
        if (proc.returncode == 2 and "--full-auto" in args
                and b"unexpected argument '--full-auto'" in output):
            args = ["exec", "--sandbox", "workspace-write"]
            continue
        if wait == "1" and any(
            re.search(pattern, line, re.I)
            for line in output.decode(errors="replace").splitlines()[-30:]
            if not re.match(r"[+-]|[0-9]+:", line)
        ):
            raise CreditFailure
        proc.check_returncode()
        break
    git("add", "-f", "-A", cwd=work)
    diff = ["diff", "--cached", "--no-renames", snapshot]
    names = git(*diff, "--name-only", "-z", cwd=work).split(b"\0")[:-1]
    # Capture before the temporary checkout disappears, including rejected patches.
    for raw in names:
        name = os.fsdecode(raw)
        if (re.fullmatch(r"src/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:[.][A-Za-z0-9_-]+)*", name)
                and not aliases.intersection(re.findall("[a-z0-9]+", name.casefold()))
                and not any(token in normalize(name) for token in blocked)):
            changed.append(name)
    if not names or any(not name.startswith(b"src/") for name in names):
        raise Rejection("Empty or out-of-scope patch")
    added = git(*diff, "--unified=0", "--no-ext-diff", "--no-textconv", cwd=work).decode()
    for line in added.splitlines():
        if line.startswith("+"):
            compact = normalize(line)
            words = set(re.findall("[a-z0-9]+", line.casefold()))
            if aliases & words or any(token in compact for token in blocked):
                raise Rejection("Benchmark identifier in added source")
    for name in names:
        path = work / os.fsdecode(name)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise Rejection("Unsupported source type")
        if not path.exists():
            continue
        before = git("show", base + ":" + os.fsdecode(name)) if Path(os.fsdecode(name)).exists() else b""
        content = path.read_text()
        old, new = normalize(before.decode()), normalize(content)
        if "\0" in content or any(
            token in normalize(os.fsdecode(name)) or new.count(token) > old.count(token)
            for token in blocked
        ):
            raise Rejection("Binary file or benchmark identifier")
    git("apply", "--index", "-", data=git(*diff, "--binary", cwd=work))
    return git("write-tree").strip()


def fresh_proposal(log):
    # Discard any partial agent edits before sleeping.
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as home:
        return propose(base, best, Path(directory), Path(home), log)


def verify_tree(base, tree):
    if (git("rev-parse", "HEAD").decode().strip() != base
            or git("write-tree").strip() != tree
            or git("diff", "--name-only", "--no-renames", base, "--", ":!src/")
            or git("diff", "--name-only")
            or git("ls-files", "--others", "--exclude-standard", "-z") != untracked):
        raise Rejection("Working tree changed during verification")


def reward_rejection(best, candidate):
    passed, count = score(candidate)
    _, previous = score(best)
    label = f"{passed}/{len(candidate)}"
    if lost_solid_pass(best, candidate):
        return f"{label} regression (previous k/k pass lost)"
    if count < previous:
        cause = "ERROR" if any(row[0] == "ERROR" for row in candidate.values()) else "nonzero/missing BS diff"
        return f"{label} unchanged, fewer unmapped but {cause}"
    return f"{label} unchanged" + (", unmapped increased" if count > previous else "")


def init_diagnostic(output):
    # UI stress rows contain entire financial statements alongside the failure.
    for line in reversed(output.splitlines()):
        if line.startswith('{"dataset":') and '"status": "fail"' in line:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("status") == "fail" and row.get("layer") in ("ui", "backend", "backtest"):
                cause = row.get("reason")
                suffix = f", {cause}" if cause in ("list index out of range", "division by zero") else ""
                return "check_ui_stress " + row["layer"] + suffix
        if re.fullmatch(r"FAILED \((?:failures=\d+|errors=\d+)(?:, errors=\d+)?\)", line):
            return line
        if code := re.match(r"^(?:src/\S+:\d+:\d+: )?((?:E|F|W|I|B|UP|RUF)\d{3,4}) ", line):
            return "Ruff " + code[1]
        for cause in ("AssertionError", "TypeError", "KeyError", "SyntaxError", "ImportError", "ValueError"):
            if line.startswith(cause + ":") or line == cause:
                return cause
    return ""


def feedback(stage, exc, log):
    # The operator log can include benchmark data. Only emit fixed diagnostics.
    if isinstance(exc, Rejection):
        return f"{stage}: {exc}"
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"{stage} failed: timeout"
    if isinstance(exc, subprocess.CalledProcessError):
        detail = f"exit {exc.returncode}"
        if stage == "init.sh" and log.is_file():
            if diagnostic := init_diagnostic(log.read_text(errors="replace")):
                detail += ", " + diagnostic
        return f"{stage} failed: {detail}"
    return f"{stage} failed: {type(exc).__name__}"


def failure(stage, exc, log=None):
    data = getattr(exc, "stderr", None)
    if not data and log and log.is_file():
        data = log.read_bytes()
    lines = [line for line in (data or b"").decode(errors="replace").splitlines() if line.strip()]
    detail = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else f"exit {getattr(exc, 'returncode', '?')}"
    return f"{stage} failed ({detail})\n" + "\n".join(lines[-3:] or ["(no diagnostic output)"])


if dry != "1" and not shutil.which("bwrap"):
    raise SystemExit("Blind agent isolation requires bubblewrap (bwrap)")
try:
    best = evaluate()
except subprocess.SubprocessError as exc:
    bus_signal(".blind_harness.json", "RunnerCrash", "blind_benchmark", "runner_crash")
    raise SystemExit(failure("evaluate", exc)) from None
except (ValueError, KeyError, TypeError, OSError) as exc:
    # Harness-side failures only (JSON parse / runner crash); normal accounting
    # failures are FAIL rows inside a successful evaluate(), never exceptions.
    if isinstance(exc, json.JSONDecodeError):
        bus_signal(".blind_harness.json", "JSONDecodeError", "blind_benchmark", "json_parse_failure")
    elif isinstance(exc, Rejection):
        bus_signal(".blind_harness.json", "GradingError", "blind_benchmark", "grading_error")
    else:
        bus_signal(".blind_harness.json", "RunnerCrash", "blind_benchmark", "runner_crash")
    raise
print(f"[baseline] k={k} passed={score(best)[0]}/{len(best)} unmapped_count={score(best)[1]}", flush=True)
if dry == "1":
    sys.exit(0)

Path("reports").mkdir(exist_ok=True)
rejections = deque(maxlen=2)
flat = iteration = 0
while (remaining() and flat < int(max_flat) and (not int(limit) or iteration < int(limit))
       and score(best)[0] < Decimal(target) * len(best)):
    iteration += 1
    changed = []
    stage = "agent"
    log_path = Path(f"reports/ratchet_agent_iter_{iteration}.log")
    accepted = False
    base = None
    try:
        with log_path.open("w+b") as log:
            untracked = git("ls-files", "--others", "--exclude-standard", "-z")
            base = git("rev-parse", "HEAD").decode().strip()
            tree = retry_credits(kind, lambda: fresh_proposal(log))
        verify_tree(base, tree)
        stage = "init.sh"
        log_path = Path(f"reports/ratchet_init_iter_{iteration}.log")
        with log_path.open("w") as log:
            subprocess.run(["./init.sh"], check=True, stdout=log, stderr=subprocess.STDOUT,
                           timeout=remaining())
        stage, log_path = "evaluate", None
        candidate = evaluate()
        verify_tree(base, tree)
        if not improves(best, candidate):
            raise Rejection(reward_rejection(best, candidate))
        passed, count = score(candidate)
        stage = "commit"
        git("commit", "-m", f"Blind ratchet {iteration}: {passed}/{len(candidate)} passed, {count} unmapped")
        if (git("rev-parse", "HEAD^{tree}").strip() != tree
                or git("rev-parse", "HEAD^").decode().strip() != base):
            raise Rejection("Commit differs from evaluated patch")
        accepted = True
        best, flat = candidate, 0
        try:
            Path(bus_dir, ".blind_rejections.jsonl").unlink(missing_ok=True)
        except Exception:
            pass
        print(f"[iter {iteration}] KEPT passed={passed}/{len(best)} unmapped_count={count}", flush=True)
    except (ValueError, ArithmeticError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        reason = (failure(stage, exc, log_path) if isinstance(exc, subprocess.SubprocessError)
                  else f"{stage}: {exc}" if isinstance(exc, (OSError, ValueError)) else type(exc).__name__)
        rejections.append(dict(iteration=iteration, files=changed, reason=feedback(stage, exc, log_path)))
        _bus_map = {
            "agent": ("AgentFailure", "ratchet_loop", "agent_failure"),
            "init.sh": ("InitFailure", "eval_harness", "init_failure"),
            "evaluate": ("EvaluateFailure", "blind_benchmark", "repeated_rejection"),
            "commit": ("CommitFailure", "ratchet_loop", "repeated_rejection"),
        }
        _bus_ec, _bus_sub, _bus_sym = _bus_map.get(stage, ("UnknownFailure", "blind_benchmark", "repeated_rejection"))
        if stage == "evaluate" and isinstance(exc, Rejection) and "Invalid blind result" in str(exc):
            _bus_ec, _bus_sym = "GradingError", "grading_error"
        bus_signal(".blind_rejections.jsonl", _bus_ec, _bus_sub, _bus_sym, iteration)
        print(f"[iter {iteration}] rejected: {reason}", flush=True)
    finally:
        if not accepted and base:
            try:
                git("reset", "--hard", base)
            except subprocess.SubprocessError as exc:
                raise SystemExit(failure("git reset", exc)) from None
    if not accepted:
        flat += 1
PY
    # Loop-bus post-processing for the blind path (never in --dry-run: the
    # guard below keeps gh/worktree/agent unreachable from a dry run).
    if [[ "$DRY_RUN" != "1" ]]; then
        if [[ -s "$LOOP_BUS_DIR/.blind_harness.json" ]]; then
            read -r _bus_ec _bus_sub _bus_sym < <(loop_bus_python read_signal "$LOOP_BUS_DIR/.blind_harness.json")
            rm -f "$LOOP_BUS_DIR/.blind_harness.json"
            if [[ -n "$WATCHDOG_AGENT" ]]; then
                loop_bus_watchdog "${_bus_ec:-RunnerCrash}" 1 "${_bus_sub:-blind_benchmark}" "${_bus_sym:-runner_crash}" || true
                exit 0
            fi
        elif [[ "$BLIND_EXIT" != "0" && -n "$WATCHDOG_AGENT" ]]; then
            loop_bus_watchdog "RunnerCrash" 1 "blind_benchmark" "runner_crash" || true
            exit 0
        fi
        if [[ "$GITHUB_HANDOFF" == "1" && -s "$LOOP_BUS_DIR/.blind_rejections.jsonl" ]]; then
            _bus_scan="$(loop_bus_python scan_rejections "$LOOP_BUS_DIR/.blind_rejections.jsonl" || true)"
            if [[ -n "$_bus_scan" ]]; then
                read -r _bus_ec _bus_stall _bus_sub _bus_sym <<<"$_bus_scan"
                loop_bus_neon_handoff "${_bus_ec:-unknown}" "${_bus_stall:-2}" "${_bus_sub:-blind_benchmark}" "${_bus_sym:-repeated_rejection}" || true
            fi
            rm -f "$LOOP_BUS_DIR/.blind_rejections.jsonl"
        fi
    fi
    exit "$BLIND_EXIT"
fi

HISTORY_FILE="$ROOT/reports/ratchet_history.jsonl"
DECK_FILE="$ROOT/reports/eval_deck_latest.md"
RESULTS_FILE="$ROOT/reports/eval_results_${SUITE}_${MODE}_${EVAL_K}.json"
BEST_DECK_SNAPSHOT="$ROOT/reports/ratchet_best_deck.md"
BEST_RESULTS_SNAPSHOT="$ROOT/reports/ratchet_best_results.json"
UNTRACKED_BASELINE_FILE="$ROOT/reports/ratchet_untracked_baseline.txt"
OBJECTIVES_BEFORE_FILE="$ROOT/reports/ratchet_objectives_before.json"
OBJECTIVES_AFTER_FILE="$ROOT/reports/ratchet_objectives_after.json"

git ls-files --others --exclude-standard > "$UNTRACKED_BASELINE_FILE"

save_best_snapshots() {
    if [[ -f "$DECK_FILE" ]]; then
        cp "$DECK_FILE" "$BEST_DECK_SNAPSHOT"
    fi
    if [[ -f "$RESULTS_FILE" ]]; then
        cp "$RESULTS_FILE" "$BEST_RESULTS_SNAPSHOT"
    fi
}

restore_best_snapshots() {
    if [[ -f "$BEST_DECK_SNAPSHOT" ]]; then
        cp "$BEST_DECK_SNAPSHOT" "$DECK_FILE"
    fi
    if [[ -f "$BEST_RESULTS_SNAPSHOT" ]]; then
        cp "$BEST_RESULTS_SNAPSHOT" "$RESULTS_FILE"
    fi
}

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
pass_rate = (passed / total) if total > 0 else 0.0
print(f"{passed} {total} {deck_avg:.2f} {precise_avg:.6f} {pass_rate:.6f}")
PY
}

pass_rate_ge_target() {
    uv run python - "$1" "$2" "$3" <<'PY'
from decimal import Decimal
import sys

passed = int(sys.argv[1])
total = int(sys.argv[2])
target = Decimal(sys.argv[3])

if total <= 0:
    raise SystemExit(1)
rate = Decimal(passed) / Decimal(total)
raise SystemExit(0 if rate >= target else 1)
PY
}

score_improved() {
    uv run python - "$1" "$2" "$3" "$4" "$5" "$6" <<'PY'
import sys

best_passed = int(sys.argv[1])
best_total = int(sys.argv[2])
best_avg = float(sys.argv[3])
new_passed = int(sys.argv[4])
new_total = int(sys.argv[5])
new_avg = float(sys.argv[6])

if best_total <= 0 or new_total <= 0 or new_total < best_total:
    raise SystemExit(1)

rate_ge = (new_passed * best_total) >= (best_passed * new_total)
rate_gt = (new_passed * best_total) > (best_passed * new_total)
improved = rate_ge and (rate_gt or new_avg > best_avg + 1e-6)
raise SystemExit(0 if improved else 1)
PY
}

score_not_regressed() {
    uv run python - "$1" "$2" "$3" "$4" "$5" "$6" <<'PY'
import sys

best_passed = int(sys.argv[1])
best_total = int(sys.argv[2])
best_avg = float(sys.argv[3])
new_passed = int(sys.argv[4])
new_total = int(sys.argv[5])
new_avg = float(sys.argv[6])

if best_total <= 0 or new_total <= 0 or new_total < best_total:
    raise SystemExit(1)

rate_ge = (new_passed * best_total) >= (best_passed * new_total)
ok = rate_ge and (new_avg + 1e-6 >= best_avg)
raise SystemExit(0 if ok else 1)
PY
}

build_iteration_prompt() {
    local prompt_out="$1"
    local iter_num="$2"
    local base_short="$3"
    local objective_note="$4"
    uv run python - "$ROOT" "$DECK_FILE" "$RESULTS_FILE" "$prompt_out" \
        "$iter_num" "$BRANCH" "$base_short" \
        "$BEST_PASSED" "$TOTAL_TRIALS" "$BEST_PASS_RATE" "$BEST_DECK_AVG" \
        "$TARGET_PASS_RATE" "$SUITE" "$MODE" "$CASES" "$BUDGET" "$EVAL_WORKERS" \
        "$objective_note" <<'PY'
import json
from pathlib import Path
import re
import sys

root = Path(sys.argv[1])
deck_path = Path(sys.argv[2])
results_path = Path(sys.argv[3])
prompt_out = Path(sys.argv[4])
iter_num = sys.argv[5]
branch = sys.argv[6]
base_short = sys.argv[7]
best_passed = sys.argv[8]
total_trials = sys.argv[9]
best_pass_rate = sys.argv[10]
best_deck_avg = sys.argv[11]
target_pass_rate = sys.argv[12]
suite = sys.argv[13]
mode = sys.argv[14]
cases = sys.argv[15]
budget = sys.argv[16]
workers = sys.argv[17]
objective_note = sys.argv[18]

deck_text = deck_path.read_text(encoding="utf-8").strip() if deck_path.is_file() else "(missing eval_deck_latest.md)"


def find_top_trace_summary(text: str, res_path: Path, repo_root: Path) -> tuple[str | None, str]:
    top_stage = None
    top_ftype = None
    top_samples: list[str] = []
    q_match = re.search(
        r"(?m)^1\.\s+\[([^\]/]+?)\s*/\s*([^\]]+?)\]\s+\d+\s+instances?\s+\(impact:\s*[0-9.]+\s+pts;\s*e\.g\.\s*([^)]+)\)",
        text,
    )
    if q_match:
        top_stage = q_match.group(1).strip()
        top_ftype = q_match.group(2).strip()
        top_samples = [s.strip() for s in q_match.group(3).split(",") if s.strip()]

    panel4_entries: list[tuple[str, str, str, Path]] = []
    for m in re.finditer(
        r"(?m)^-\s+(\S+)\s+\(([^/]+?)\s*/\s*([^,]+?),\s*[0-9.]+/5\.0\):\s+`([^`]+)`",
        text,
    ):
        raw = m.group(4).strip()
        cand = Path(raw)
        if not cand.is_absolute():
            cand = repo_root / cand
        if cand.is_dir():
            cand = cand / "trace_summary.json"
        if cand.is_file():
            panel4_entries.append((m.group(1).strip(), m.group(2).strip(), m.group(3).strip(), cand))

    def _stage_ok(entry_stage: str) -> bool:
        return top_stage is None or entry_stage == top_stage or top_stage == "negative_422"

    chosen: Path | None = None
    for sample in top_samples:
        for cid, stg, ft, path in panel4_entries:
            if cid == sample and ft == top_ftype and _stage_ok(stg):
                chosen = path
                break
        if chosen is not None:
            break

    if chosen is None and top_ftype is not None:
        for _cid, stg, ft, path in panel4_entries:
            if ft == top_ftype and _stage_ok(stg):
                chosen = path
                break

    if chosen is None:
        for sample in top_samples:
            for cid, _stg, _ft, path in panel4_entries:
                if cid == sample:
                    chosen = path
                    break
            if chosen is not None:
                break

    if chosen is None and panel4_entries:
        chosen = panel4_entries[0][3]

    if chosen is None and res_path.is_file():
        try:
            payload = json.loads(res_path.read_text(encoding="utf-8"))
            failures = [r for r in (payload.get("results") or []) if not r.get("passed", False)]
            grouped: dict[tuple[str, str], dict] = {}
            for row in failures:
                stg = "negative_422" if row.get("type") == "negative" else str(row.get("stage", "unknown"))
                ft = str(row.get("failure_type") or "unknown")
                impact = max(0.0, 5.0 - float(row.get("score", 0.0)))
                bucket = grouped.setdefault(
                    (stg, ft),
                    {"stage": stg, "failure_type": ft, "count": 0, "impact": 0.0, "rows": []},
                )
                bucket["count"] += 1
                bucket["impact"] += impact
                bucket["rows"].append(row)
            ranked = sorted(
                grouped.values(),
                key=lambda item: (-item["impact"], -item["count"], item["stage"], item["failure_type"]),
            )
            for bucket in ranked:
                for row in bucket["rows"]:
                    tid = str(row.get("trace_id") or "")
                    if not tid:
                        continue
                    cand = repo_root / "reports" / "eval_traces" / tid / "trace_summary.json"
                    if cand.is_file():
                        chosen = cand
                        break
                if chosen is not None:
                    break
        except Exception:
            pass

    if chosen is None or not chosen.is_file():
        return None, "(no failure trace_summary.json available)"

    try:
        rel = chosen.relative_to(repo_root).as_posix()
    except ValueError:
        rel = str(chosen)
    return rel, chosen.read_text(encoding="utf-8").strip()


trace_rel, trace_body = find_top_trace_summary(deck_text, results_path, root)
trace_label = trace_rel or "none"
cases_line = f"Cases filter: {cases}" if cases else "Cases filter: (full suite)"
worker_flag = f" --workers {workers}" if workers else ""

sections = [
    f"You are running iteration {iter_num} of an automated ingestion improvement ratchet loop on branch {branch}.",
    (
        f"Current baseline: commit {base_short}, Decision Deck Passed={best_passed}/{total_trials} "
        f"(pass_rate={best_pass_rate}, target={target_pass_rate}), Avg Score={best_deck_avg}/5.00."
    ),
    f"Suite: {suite} | Mode: {mode} | Budget cap: INR {budget} | {cases_line}",
    "",
    "Instructions:",
    "1. Read AGENTS.md, docs/references/hybrid_ingestion_v2.md, and progress.txt.",
    "2. Use the Decision Deck and Top Ranked Failure trace_summary.json provided below (and inspect sibling files in that trace directory under reports/eval_traces/ if deeper evidence is needed).",
    "3. Implement ONE general fix in src/ with deterministic unit tests in tests/.",
    "   - DO NOT modify checks/ or docs/references/STATUTORY_BLUEPRINT.md (lint_sensor_immutability.py).",
    "   - Keep Stage 1 and Stage 3 strictly AI/Cohere/network-free and ./init.sh 100% offline.",
    "   - Never hardcode case IDs, filenames, or party/entity names in src/.",
    "4. Verify your fix before finishing with:",
    "   - uv run python checks/lint_sensor_immutability.py",
    "   - ./init.sh",
    f"   - uv run python -m checks.evals --suite {suite} --mode {mode} --budget {budget}{worker_flag} --case <affected_case_ids>",
]
if objective_note.strip():
    sections.extend(["", objective_note.strip()])

sections.extend([
    "",
    "=== BEGIN reports/eval_deck_latest.md ===",
    deck_text,
    "=== END reports/eval_deck_latest.md ===",
    "",
    f"=== BEGIN top ranked failure trace_summary.json ({trace_label}) ===",
    trace_body,
    f"=== END top ranked failure trace_summary.json ({trace_label}) ===",
])

prompt_out.write_text("\n".join(sections) + "\n", encoding="utf-8")
print(trace_label)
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
    local rate="${USD_TO_INR_RATE:-85.00}"
    if [[ "$MODE" == "live" ]]; then
        eval_provider="live"
        rate="${USD_TO_INR_RATE:-86}"
    fi
    local extra_args=()
    if [[ -n "$EVAL_WORKERS" ]]; then
        extra_args+=(--workers "$EVAL_WORKERS")
    fi
    if [[ -n "$CASES" ]]; then
        extra_args+=(--case "$CASES")
    fi
    AI_PROVIDER="$eval_provider" USD_TO_INR_RATE="$rate" \
        uv run python -m checks.evals --suite "$SUITE" --mode "$MODE" --k "$EVAL_K" --budget "$BUDGET" "${extra_args[@]}"
}

echo "=== Ratchet Loop Start ==="
echo "Branch: $BRANCH | Suite: $SUITE | Mode: $MODE | k: $EVAL_K | Budget: INR $BUDGET | Workers: ${EVAL_WORKERS:-auto} | Target pass rate: $TARGET_PASS_RATE"
echo "Cases: ${CASES:-<all>} | Objective queue: $OBJECTIVE_QUEUE | Caps: max_iters=${MAX_ITERS}, max_seconds=${MAX_SECONDS}s, max_flat=${MAX_FLAT}"

echo "[baseline] Running initial Decision Deck evaluation..."
rm -f "$RESULTS_FILE"
BASELINE_EXIT=0
run_eval_deck || BASELINE_EXIT=$?
# Harness/grader failures only (grading_error>0, runner crash, JSON parse):
# normal accounting FAIL rows exit 0 with a parseable deck and never dispatch.
if loop_bus_handle_harness "$RESULTS_FILE" "$BASELINE_EXIT" "eval_harness"; then
    echo "[loop_bus] watchdog dispatched on baseline harness failure; exiting cleanly"
    exit 0
fi
if [[ "$BASELINE_EXIT" != "0" ]]; then
    exit "$BASELINE_EXIT"
fi
read -r BEST_PASSED TOTAL_TRIALS BEST_DECK_AVG BEST_AVG BEST_PASS_RATE < <(read_deck_score)
save_best_snapshots
ITER_BASE_COMMIT="$(git rev-parse HEAD)"

echo "[baseline] commit=$(git rev-parse --short "$ITER_BASE_COMMIT") passed=${BEST_PASSED}/${TOTAL_TRIALS} (rate=${BEST_PASS_RATE}) avg=${BEST_AVG}"

if [[ "$DRY_RUN" == "1" ]]; then
    echo "Dry run complete; exiting without invoking $AGENT."
    exit 0
fi

CREDIT_LEFT=$MAX_CREDIT_WAIT_SECONDS
START_EPOCH="$(date +%s)"
FLAT_ITERS=0
ITER=0

while true; do
    if pass_rate_ge_target "$BEST_PASSED" "$TOTAL_TRIALS" "$TARGET_PASS_RATE"; then
        echo "Stopping: pass rate ${BEST_PASS_RATE} (${BEST_PASSED}/${TOTAL_TRIALS}) >= target ${TARGET_PASS_RATE}."
        break
    fi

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
    if [[ "$OBJECTIVE_QUEUE" == "1" && "$MODE" != "live" ]]; then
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

    PROMPT_FILE="$ROOT/reports/ratchet_prompt_iter_${ITER}.txt"
    TRACE_SUMMARY_USED="$(build_iteration_prompt "$PROMPT_FILE" "$ITER" "$(git rev-parse --short "$ITER_BASE_COMMIT")" "$OBJECTIVE_NOTE")"
    echo "[iter $ITER] Prompt prepared (eval_deck_latest.md + trace_summary: $TRACE_SUMMARY_USED)"
    PROMPT="$(<"$PROMPT_FILE")"

    AGENT_LOG="$ROOT/reports/ratchet_agent_iter_${ITER}.log"
    : > "$AGENT_LOG"
    PAUSED=0
    while true; do
        AGENT_EXIT=0
        OFFSET=$(wc -c < "$AGENT_LOG")
        timeout "$REMAINING" "$AGENT_BIN" "${AGENT_ARGS[@]}" "$PROMPT" >> "$AGENT_LOG" 2>&1 || AGENT_EXIT=$?
        if [[ "$AGENT_EXIT" == 2 && "${AGENT_ARGS[1]:-}" == --full-auto ]] &&
                grep -Fq "unexpected argument '--full-auto'" "$AGENT_LOG"; then
            AGENT_ARGS=(exec --sandbox workspace-write)
            continue
        fi
        if (( AGENT_EXIT )); then
            echo "[iter $ITER] agent failed (exit $AGENT_EXIT)"
            awk 'NF' "$AGENT_LOG" | tail -n 3
        fi
        if (( ! WAIT_FOR_CREDITS )); then
            break
        fi
        agent_credit_failure "$AGENT_EXIT" "$AGENT_LOG" "$OFFSET" || break
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        if (( CREDIT_LEFT <= 0 )); then
            echo "Stopping: --max-credit-wait-seconds=$MAX_CREDIT_WAIT_SECONDS exhausted ($AGENT)."
            exit 0
        fi
        DELAY=$((CREDIT_POLL_SECONDS < CREDIT_LEFT ? CREDIT_POLL_SECONDS : CREDIT_LEFT))
        echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Paused: $AGENT credit/quota limit. Retrying in ${DELAY}s."
        PAUSE_START=$(date +%s)
        sleep "$DELAY"
        NOW_EPOCH=$(date +%s)
        START_EPOCH=$((START_EPOCH + NOW_EPOCH - PAUSE_START))
        CREDIT_LEFT=$((CREDIT_LEFT - DELAY))
        REMAINING=$((MAX_SECONDS - (NOW_EPOCH - START_EPOCH)))
        if (( REMAINING <= 0 )); then
            echo "Stopping: wall-clock cap reached."
            break 2
        fi
        PAUSED=1
    done
    if (( PAUSED )); then
        echo "[iter $ITER] Resumed after $AGENT credit wait."
    fi

    if [[ "$AGENT_EXIT" -eq 124 ]]; then
        echo "[iter $ITER] $AGENT timed out at remaining wall-clock budget (${REMAINING}s)."
        loop_bus_note_rejection "AgentTimeout" "ratchet_loop" "timeout"
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        record_progress_log "reset" "$ITER" "$AGENT timed out at ${REMAINING}s; reverted"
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
        loop_bus_note_rejection "NoChanges" "ratchet_loop" "no_changes"
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        record_progress_log "flat" "$ITER" "no changes produced (exit=$AGENT_EXIT)"
        continue
    fi

    # Guard against modifying harness sensors/evals or statutory blueprint during ratchet fixes
    if ! git diff --quiet "$ITER_BASE_COMMIT" -- checks/ docs/references/STATUTORY_BLUEPRINT.md \
        || [[ -n "$(git ls-files --others --exclude-standard -- checks/)" ]]; then
        FLAT_ITERS=$((FLAT_ITERS + 1))
        echo "[iter $ITER] Protected harness files (checks/ or STATUTORY_BLUEPRINT.md) modified -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        loop_bus_note_rejection "ProtectedHarnessModified" "ratchet_loop" "protected_harness"
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        record_progress_log "reset" "$ITER" "protected harness modified; reverted to $(git rev-parse --short "$ITER_BASE_COMMIT")"
        continue
    fi

    SENSOR_LOG="$ROOT/reports/ratchet_sensor_iter_${ITER}.log"
    echo "[iter $ITER] Running checks/lint_sensor_immutability.py..."
    if ! uv run python checks/lint_sensor_immutability.py > "$SENSOR_LOG" 2>&1; then
        FLAT_ITERS=$((FLAT_ITERS + 1))
        echo "[iter $ITER] lint_sensor_immutability.py FAILED -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        loop_bus_note_rejection "SensorLintFailure" "eval_harness" "sensor_failure"
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        record_progress_log "reset" "$ITER" "lint_sensor_immutability.py failed; reverted to $(git rev-parse --short "$ITER_BASE_COMMIT")"
        continue
    fi

    INIT_LOG="$ROOT/reports/ratchet_init_iter_${ITER}.log"
    echo "[iter $ITER] Running ./init.sh..."
    if ! ./init.sh > "$INIT_LOG" 2>&1; then
        FLAT_ITERS=$((FLAT_ITERS + 1))
        awk 'NF' "$INIT_LOG" | tail -n 3
        echo "[iter $ITER] ./init.sh FAILED -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        loop_bus_note_rejection "InitFailure" "eval_harness" "init_failure"
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        record_progress_log "reset" "$ITER" "init.sh failed; reverted to $(git rev-parse --short "$ITER_BASE_COMMIT")"
        continue
    fi

    echo "[iter $ITER] ./init.sh PASSED 100%. Running Decision Deck eval..."
    rm -f "$RESULTS_FILE"
    if ! run_eval_deck > "$ROOT/reports/ratchet_eval_iter_${ITER}.log" 2>&1; then
        # Runner crash / malformed results = harness failure (watchdog path);
        # a completed eval with FAIL rows exits 0 and never reaches here.
        if loop_bus_handle_harness "$RESULTS_FILE" 1 "eval_harness"; then
            reset_to_base "$ITER_BASE_COMMIT"
            restore_best_snapshots
            echo "[loop_bus] watchdog dispatched on eval harness failure; exiting cleanly"
            exit 0
        fi
        FLAT_ITERS=$((FLAT_ITERS + 1))
        awk 'NF' "$ROOT/reports/ratchet_eval_iter_${ITER}.log" | tail -n 3
        echo "[iter $ITER] evaluate failed -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        loop_bus_note_rejection "EvalRunnerFailure" "eval_harness" "eval_runner_failure"
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        record_progress_log "reset" "$ITER" "eval runner failed; reverted to $(git rev-parse --short "$ITER_BASE_COMMIT")"
        continue
    fi
    if loop_bus_handle_harness "$RESULTS_FILE" 0 "eval_harness"; then
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        echo "[loop_bus] watchdog dispatched on grading harness failure; exiting cleanly"
        exit 0
    fi

    read -r NEW_PASSED NEW_TOTAL NEW_DECK_AVG NEW_AVG NEW_PASS_RATE < <(read_deck_score)
    snapshot_objectives "$OBJECTIVES_AFTER_FILE"
    echo "[iter $ITER] Decision Deck: Passed=${NEW_PASSED}/${NEW_TOTAL} rate=${NEW_PASS_RATE} (was ${BEST_PASSED}/${TOTAL_TRIALS} rate=${BEST_PASS_RATE}), Avg=${NEW_AVG} (was ${BEST_AVG})"
    if [[ "$NEW_TOTAL" -lt "$TOTAL_TRIALS" ]]; then
        echo "[iter $ITER] Warning: incomplete eval (${NEW_TOTAL}/${TOTAL_TRIALS} trials completed); cannot beat baseline."
    fi

    ACCEPT="0"
    ACCEPT_REASON=""
    FLIPPED=""
    if score_improved "$BEST_PASSED" "$TOTAL_TRIALS" "$BEST_AVG" "$NEW_PASSED" "$NEW_TOTAL" "$NEW_AVG"; then
        ACCEPT="1"
        ACCEPT_REASON="passed ${BEST_PASSED}/${TOTAL_TRIALS}->${NEW_PASSED}/${NEW_TOTAL} (rate ${BEST_PASS_RATE}->${NEW_PASS_RATE}), avg ${BEST_AVG}->${NEW_AVG}"
    elif [[ "$MODE" != "live" && "$OBJECTIVE_QUEUE" == "1" ]]; then
        if FLIPPED="$(objective_flipped "$OBJECTIVES_BEFORE_FILE" "$OBJECTIVES_AFTER_FILE")" \
            && score_not_regressed "$BEST_PASSED" "$TOTAL_TRIALS" "$BEST_AVG" "$NEW_PASSED" "$NEW_TOTAL" "$NEW_AVG"; then
            ACCEPT="1"
            ACCEPT_REASON="objective(s) [${FLIPPED}] flipped green; score ${BEST_AVG}->${NEW_AVG} not regressed"
        fi
    fi

    if [[ "$ACCEPT" == "1" ]]; then
        FLAT_ITERS=0
        LAST_REJECTION_ERROR_CLASS=""
        CONSECUTIVE_SAME_ERROR_STALL=0
        record_progress_log "keep" "$ITER" "$ACCEPT_REASON"
        if [[ "$(git rev-parse HEAD)" == "$ITER_BASE_COMMIT" ]]; then
            stage_accepted_changes
            git commit -m "Ratchet iter ${ITER}: ${ACCEPT_REASON}"
        elif ! git diff --quiet || ! git diff --cached --quiet \
            || [[ -n "$(git ls-files --others --exclude-standard -- ':!datasets/' ':!reports/')" ]]; then
            stage_accepted_changes
            git commit --amend --no-edit
        fi
        ITER_BASE_COMMIT="$(git rev-parse HEAD)"
        BEST_PASSED="$NEW_PASSED"
        TOTAL_TRIALS="$NEW_TOTAL"
        BEST_DECK_AVG="$NEW_DECK_AVG"
        BEST_AVG="$NEW_AVG"
        BEST_PASS_RATE="$NEW_PASS_RATE"
        save_best_snapshots
        echo "[iter $ITER] KEPT commit $(git rev-parse --short "$ITER_BASE_COMMIT"): ${ACCEPT_REASON}."
    else
        FLAT_ITERS=$((FLAT_ITERS + 1))
        echo "[iter $ITER] No accepted improvement -> git reset --hard. flat=${FLAT_ITERS}/${MAX_FLAT}."
        read -r _neon_ec _neon_sub _neon_sym < <(loop_bus_python top_error "$RESULTS_FILE" "$SUITE")
        loop_bus_note_rejection "${_neon_ec:-NoImprovement}" "${_neon_sub:-$SUITE}" "${_neon_sym:-no_improvement}"
        reset_to_base "$ITER_BASE_COMMIT"
        restore_best_snapshots
        record_progress_log "flat" "$ITER" "no improvement (${NEW_PASSED}/${NEW_TOTAL} rate=${NEW_PASS_RATE}, avg=${NEW_AVG}); reverted"
    fi
done

echo ""
echo "=== Ratchet Loop Finished ==="
echo "Branch: $BRANCH | Final commit: $(git rev-parse --short "$ITER_BASE_COMMIT")"
echo "Best score: Passed=${BEST_PASSED}/${TOTAL_TRIALS} (rate=${BEST_PASS_RATE}), Avg=${BEST_DECK_AVG}/5.00 (${BEST_AVG})"
