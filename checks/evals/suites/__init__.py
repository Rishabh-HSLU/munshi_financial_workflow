# checks/evals/suites/__init__.py
"""Suite registry for evaluation tests.

This module provides a registry system for test suites that can be
loaded by name. Each suite implements the test loading and execution
logic for a specific type of evaluation.
"""

import importlib
import pkgutil
from typing import Dict, List, Any

from .base import BaseSuite

# Registry of available suites
suites: Dict[str, BaseSuite] = {}


def register_suite(suite_cls: type, quiet: bool = False) -> None:
    """Register a suite class in the global registry."""
    if not issubclass(suite_cls, BaseSuite):
        raise ValueError("Suite class must inherit from BaseSuite")
    suite = suite_cls()
    suites[suite.name] = suite
    print(f"Registered suite: {suite.name}")


def get_suite(name: str) -> BaseSuite:
    """Retrieve a suite by name from the registry."""
    if name not in suites:
        # Attempt to auto-load from suites package
        try:
            module_name = f".{name}"
            module = importlib.import_module(module_name, package=__package__)
            if hasattr(module, "suite_cls"):
                register_suite(module.suite_cls)
                return suites[name]
        except Exception:
            pass
        raise ValueError(f"Suite '{name}' not found. Available: {list(suites.keys())}")
    return suites[name]


def discover_suites() -> None:
    """Auto-discover suite modules in this package."""
    package = __import__(__name__)
    for _, name, is_pkg in pkgutil.iter_modules(__path__):
        if not is_pkg:
            module_path = f"{__name__}.{name}"
            try:
                module = importlib.import_module(module_path)
                if hasattr(module, "suite_cls"):
                    register_suite(module.suite_cls)
            except Exception as e:
                print(f"Failed to load suite module {name}: {e}")
