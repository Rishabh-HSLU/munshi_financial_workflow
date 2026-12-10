# checks/evals/suites/__init__.py
"""Suite registry for evaluation tests.

This module provides a registry system for test suites that can be
loaded by name. Each suite implements the test loading and execution
logic for a specific type of evaluation.
"""

import importlib
import pkgutil
from typing import Dict

from .base import BaseSuite

# Registry of available suites
suites: Dict[str, BaseSuite] = {}


def register_suite(suite_cls: type, quiet: bool = True) -> None:
    """Register a suite class in the global registry."""
    if not isinstance(suite_cls, type) or not issubclass(suite_cls, BaseSuite):
        raise ValueError("Suite class must inherit from BaseSuite")
    suite = suite_cls()
    suites[suite.name] = suite
    if not quiet:
        print(f"Registered suite: {suite.name}")


def get_suite(name: str) -> BaseSuite:
    """Retrieve a suite by name from the registry."""
    if name not in suites:
        try:
            module_name = f".{name}"
            module = importlib.import_module(module_name, package=__package__)
            if hasattr(module, "suite_cls"):
                register_suite(module.suite_cls, quiet=True)
                return suites[name]
        except Exception:
            pass
        raise ValueError(f"Suite '{name}' not found. Available: {list(suites.keys())}")
    return suites[name]


def discover_suites() -> None:
    """Auto-discover suite modules in this package."""
    for _, name, is_pkg in pkgutil.iter_modules(__path__):
        if is_pkg or name == "base":
            continue
        module_path = f"{__name__}.{name}"
        try:
            module = importlib.import_module(module_path)
            if hasattr(module, "suite_cls"):
                register_suite(module.suite_cls, quiet=True)
        except Exception as exc:
            print(f"Failed to load suite module {name}: {exc}")


from .pdf_e2e import PDF_E2E_Suite
from .any_file_e2e import AnyFileE2E_Suite

register_suite(PDF_E2E_Suite, quiet=True)
register_suite(AnyFileE2E_Suite, quiet=True)

__all__ = [
    "AnyFileE2E_Suite",
    "BaseSuite",
    "PDF_E2E_Suite",
    "discover_suites",
    "get_suite",
    "register_suite",
    "suites",
]
