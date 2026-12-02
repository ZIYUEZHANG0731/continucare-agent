"""Compare the same generated mutations with the original and extended API tests."""

import argparse
import gzip
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
SOURCE = "d3f8dd9"
CONFIG = """
[tool.mutmut]
source_paths = ["continucare_v2/previsit_audit/"]
also_copy = ["continucare_v2", "tests_v2", "pyproject.toml"]
pytest_add_cli_args_test_selection = ["tests_v2/test_previsit_field_audit.py"]
"""
PATTERN = "continucare_v2.previsit_audit.field_combinations.*review_gate*"


def run(repo, workspace, with_regression):
    workspace.mkdir()
    archive = workspace / "source.tar"
    subprocess.run(["git", "-C", str(repo), "archive", "-o", str(archive), SOURCE,
                    "continucare_v2", "tests_v2", "pyproject.toml"], check=True)
    subprocess.run(["tar", "-xf", str(archive), "-C", str(workspace)], check=True)
    if with_regression:
        subprocess.run(["git", "apply", "-"], cwd=workspace,
                       input=gzip.decompress((HERE / "pair-regression.patch.gz").read_bytes()), check=True)
    config = workspace / "pyproject.toml"
    config.write_text(config.read_text() + CONFIG)
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
    subprocess.run([sys.executable, "-m", "pytest", "-q", "tests_v2/test_previsit_field_audit.py"],
                   cwd=workspace, env=env, check=True)
    subprocess.run(["mutmut", "run", "--max-children=1", PATTERN], cwd=workspace, env=env, check=True)
    meta = workspace / "mutants/continucare_v2/previsit_audit/field_combinations.py.meta"
    codes = json.loads(meta.read_text())["exit_code_by_key"]
    selected = {int(k.rsplit("_", 1)[1]): v for k, v in codes.items() if "x__review_gate__mutmut_" in k}
    if len(selected) != 40 or any(code not in (0, 1) for code in selected.values()):
        raise ValueError("The frozen target did not yield 40 completed mutations.")
    return {k: "detected" if v else "survived" for k, v in selected.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        root = Path(temp)
        before = run(args.repo.resolve(), root / "before", False)
        after = run(args.repo.resolve(), root / "after", True)
    rows = [{"mutation": k, "original": before[k], "with_pair_rule_regression": after[k]} for k in sorted(before)]
    with args.output.open("x") as f:
        json.dump(rows, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
