#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

uv sync
uv run python checks/lint_engine_imports.py
uv run python checks/lint_trial_balance_sensors.py
uv run python checks/lint_artifact_locations.py
uv run python -m unittest discover -s tests
