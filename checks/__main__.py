# checks/__main__.py
"""Main entry point for the checks package.

Allows running the evaluation harness via `python -m checks`.
"""

from checks.evals.runner import main
import sys


def cli():
    """Command line interface."""
    sys.exit(main())


if __name__ == "__main__":
    cli()
