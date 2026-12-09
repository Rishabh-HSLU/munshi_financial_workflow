# checks/evals/graders/__init__.py
"""Grader registry and exports for evaluation suites."""

from .pdf_e2e import PDF_E2E_Grader

__all__ = ["PDF_E2E_Grader"]
