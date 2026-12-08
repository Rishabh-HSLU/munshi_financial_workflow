#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

for utility in pdftotext pdftoppm; do
    if ! command -v "$utility" >/dev/null 2>&1; then
        echo "Error: $utility is required. Install Poppler and rerun ./init.sh." >&2
        exit 1
    fi
done

export UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/munshi-uv-cache}"
export HYPOTHESIS_STORAGE_DIRECTORY="$PWD/reports/hypothesis"
export AI_PROVIDER=mock
export USD_TO_INR_RATE=85.00

uv sync
uv run ruff check
uv run python checks/lint_sensor_immutability.py
uv run python checks/lint_agent_docs.py
uv run python checks/lint_gui_contract.py
uv run python -m checks.check_ui_stress
uv run python checks/lint_backtest_isolation.py
uv run python checks/lint_output_hygiene.py
uv run python -m checks.statutory_gate "$@"
uv run python checks/lint_feature_modes.py
uv run python checks/lint_engine_imports.py
uv run python checks/lint_export_imports.py
uv run python checks/lint_ai_boundary.py
uv run python checks/lint_ai_usage.py
uv run python checks/lint_secret_hygiene.py
uv run python checks/lint_ai_routing.py
uv run python checks/lint_f6_suggestions.py
uv run python checks/lint_trial_balance_sensors.py
uv run python checks/lint_suspense_validator.py
uv run python checks/lint_adjustments_sensor.py
uv run python checks/lint_pdf_ai_sensor.py
uv run python checks/lint_hybrid_ingestion.py
uv run python checks/lint_artifact_locations.py
uv run python -m unittest discover -s tests
AI_USAGE_LEDGER=reports/backtest_mock_usage.jsonl uv run python -m checks.backtest --mode mock
uv run python checks/lint_output_hygiene.py
