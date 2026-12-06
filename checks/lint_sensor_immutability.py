"""Reject uncommitted sensor edits during feature work."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def changed(*args):
    result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True)
    return set(result.stdout.splitlines())


def main():
    dirty = changed("diff", "--name-only", "HEAD") | changed("ls-files", "--others", "--exclude-standard")
    protected = {p for p in dirty if p.startswith("checks/") or p == "docs/references/STATUTORY_BLUEPRINT.md"}
    source = {p for p in dirty if p.startswith("src/")}
    if protected and source:
        print("Sensor immutability: 1 violation; src/ and protected harness files changed together: " + ", ".join(sorted(protected)))
        print("Hint: restore the protected changes or commit an explicit harness upgrade separately before implementing src/ features.")
        return 1
    print("Sensor immutability OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
