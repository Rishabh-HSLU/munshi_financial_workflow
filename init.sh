#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

if ! command -v pdftotext >/dev/null 2>&1; then
    echo "Error: pdftotext is required. Install Poppler (which provides pdftotext) and rerun ./init.sh." >&2
    exit 1
fi

export UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/munshi-uv-cache}"

uv sync
uv run python checks/lint_feature_modes.py
uv run python checks/lint_engine_imports.py
uv run python checks/lint_trial_balance_sensors.py
uv run python checks/lint_artifact_locations.py
uv run python -m unittest discover -s tests
