#!/usr/bin/env python3
"""Keep local environment secrets out of version control."""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    ignore = subprocess.run(
        ["git", "check-ignore", "--no-index", "--quiet", ".env"],
        cwd=ROOT, check=False,
    )
    if ignore.returncode != 0:
        raise SystemExit("Secret hygiene failed: .env is not ignored. Add '.env' to .gitignore.")
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "--", ".env"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    if tracked:
        raise SystemExit("Secret hygiene failed: .env is staged or tracked. Unstage it and remove it from the Git index; keep real keys only in ignored local .env.")
    print("Secret hygiene sensor: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
