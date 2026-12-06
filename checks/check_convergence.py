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
    args = parser.parse_args()
    failures = []
    (ROOT / "reports").mkdir(exist_ok=True)
    inspection = tempfile.mkdtemp(prefix="convergence-inspection-", dir=ROOT / "reports")
    if True:
        env = dict(os.environ, CONVERGENCE_INSPECTION_DIR=inspection)
        for label, command in (("immutability", ["uv", "run", "python", "checks/lint_sensor_immutability.py"]),
                               ("full suite", ["./init.sh", "--strict", args.target])):
            result = subprocess.run(command, cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            print(result.stdout, end="")
            if result.returncode:
                assertions = [line for line in result.stdout.splitlines() if re.search(r"(?:FAIL|ERROR|AssertionError|^F14[ab] .*:|^Error:)", line)]
                failures.extend(f"{label}: {line}" for line in assertions)
                if not assertions:
                    failures.append(f"{label}: exit {result.returncode}; inspect command output above")
        pngs = list(Path(inspection).glob("*.png"))
        if not pngs:
            failures.append("render: 0 synthetic PDF previews; fix export or pdftoppm failures above")
        print(f"Rendered {len(pngs)} synthetic first-page PNGs in temporary inspection folder {inspection}")
        print("Compare rendered pages against docs/references/ images and STATUTORY_BLUEPRINT.md before certifying visual convergence.")
    print(f"Convergence F{args.target}: {len(failures)} failing assertions")
    for failure in failures:
        print("- " + failure)
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
