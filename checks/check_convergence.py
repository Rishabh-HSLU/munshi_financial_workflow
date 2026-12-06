"""Run the offline statutory convergence suite and retain temporary visual previews."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=("14a", "14b"))
    parser.add_argument("--entity", choices=("company", "llp", "partnership", "proprietorship", "npo"))
    parser.add_argument("--layout", choices=("vertical", "horizontal", "default"))
    args = parser.parse_args()
    failures = []
    (ROOT / "reports").mkdir(exist_ok=True)
    inspection = tempfile.mkdtemp(prefix="convergence-inspection-", dir=ROOT / "reports")
    command = ["uv", "run", "python", "-m", "checks.statutory_gate", "--strict", args.target]
    for key in ("entity", "layout"):
        if getattr(args, key):
            command.extend(["--" + key, getattr(args, key)])
    result = subprocess.run(command, cwd=ROOT, env=dict(os.environ, CONVERGENCE_INSPECTION_DIR=inspection),
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    failures = [row for row in result.stdout.splitlines() if re.match(r"F14[ab] ", row)]
    if result.returncode and not failures:
        failures = [result.stdout.strip()]
    print(f"Inspection: {inspection}; {len(list(Path(inspection).glob('*.png')))} page PNGs")
    print(f"Convergence F{args.target}: {len(failures)} failing assertions")
    for failure in failures:
        print("- " + failure)
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
