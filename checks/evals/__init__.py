# checks/evals/__init__.py
"""Evaluation harness package.

This package provides a unified evaluation framework for running
comprehensive tests against the FastAPI application. It includes:

- Test suites for different evaluation scenarios
- Grading infrastructure with partial credit scoring
- Pass@k metric computation and visualization
- Decision deck generation for actionable insights
- Both mock and live testing modes

The main entry point is through `python -m checks.evals.runner`.
"""

from .runner import main as runner_main
from .suites import get_suite, register_suite
from .suites.pdf_e2e import PDF_E2E_Suite
from .graders.pdf_e2e import PDF_E2E_Grader

__all__ = [
    "runner_main",
    "get_suite",
    "register_suite",
    "PDF_E2E_Suite",
    "PDF_E2E_Grader",
]

# Auto-discover suites when imported
from .suites import discover_suites

discover_suites()
