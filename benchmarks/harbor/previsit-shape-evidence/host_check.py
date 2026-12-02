"""Grade the frozen baseline, incomplete audits and two working implementations."""

import argparse
import gzip
import json
import os
import subprocess
import sys
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory

SOURCE = "0514588299da5cebc10b5da667d111d50b47f46c"
HERE = Path(__file__).resolve().parent
TASK = HERE.parent / "previsit-shape-verification"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    results = {}
    with TemporaryDirectory() as temp:
        parent = Path(temp)
        archive = parent / "source.tar"
        subprocess.run(["git", "-C", str(args.repo), "archive", "-o", str(archive), SOURCE, "continucare_v2"], check=True)
        clean = parent / "base"
        clean.mkdir()
        subprocess.run(["tar", "-xf", str(archive), "-C", str(clean)], check=True)
        for variant in ("base", "short-sweep", "ignore-unavailable", "oracle", "independent"):
            app = clean if variant == "base" else parent / variant
            if app != clean:
                copytree(clean, app)
            if variant == "independent":
                subprocess.run(["git", "apply", "-"], cwd=app,
                               input=gzip.decompress((HERE / "independent.patch.gz").read_bytes()), check=True)
            elif variant != "base":
                subprocess.run([sys.executable, str(TASK / "solution/apply.py"), str(app)], check=True)
                file = app / "continucare_v2/previsit_adaptive.py"
                text = file.read_text()
                if variant == "short-sweep":
                    assert text.count("in probe(missing):") == 1
                    file.write_text(text.replace("in probe(missing):", "in probe(missing[:1]):"))
                if variant == "ignore-unavailable":
                    old = 'state = "unverified" if any(known.get(shape) is None for shape in range(8)) else "confirmed"'
                    assert text.count(old) == 1
                    file.write_text(text.replace(old, 'state = "confirmed"'))
            report = subprocess.run([sys.executable, str(TASK / "tests/verify.py")],
                                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(app)},
                                    capture_output=True, text=True)
            result = json.loads(report.stdout)
            assert report.returncode == int(result["passed"] != result["total"])
            results[variant] = result
    with args.output.open("x") as f:
        json.dump(results, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
