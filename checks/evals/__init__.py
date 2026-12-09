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

from typing import List, Optional

from .graders import PDF_E2E_Grader
from .suites import PDF_E2E_Suite, discover_suites, get_suite, register_suite

discover_suites()


def runner_main(argv: Optional[List[str]] = None) -> int:
    """Lazily import and invoke the evaluation runner CLI."""
    from .runner import main

    return main(argv)


__all__ = [
    "runner_main",
    "get_suite",
    "register_suite",
    "PDF_E2E_Suite",
    "PDF_E2E_Grader",
]
