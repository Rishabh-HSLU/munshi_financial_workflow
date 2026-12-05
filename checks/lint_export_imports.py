#!/usr/bin/env python3
"""Keep deterministic exporters isolated from AI providers."""

from lint_engine_imports import ROOT, check_boundary


if __name__ == "__main__":
    raise SystemExit(check_boundary(ROOT / "src" / "export"))
