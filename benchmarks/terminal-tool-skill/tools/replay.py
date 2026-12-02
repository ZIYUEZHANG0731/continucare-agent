"""Rebuild the exact historical runtime, then replay the frozen local comparisons."""

import argparse
import gzip
import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from shutil import copy2, copytree
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "e483da6f791ac79b8d094b35b29b882c8959c4af"
NO_CACHE = {"__pycache__", ".pytest_cache", ".ruff_cache"}


def verify_manifest(manifest, base):
    entries = {}
    for line in manifest.read_text().splitlines():
        wanted, relative = line.split(maxsplit=1)
        path = base / relative
        found = sha256(path.read_bytes()).hexdigest()
        if found != wanted:
            raise ValueError(f"{manifest.name}: digest mismatch at {relative}")
        entries[Path(relative)] = wanted
    return entries


def source_files(directory):
    return {
        path.relative_to(directory.parent)
        for path in directory.rglob("*")
        if path.is_file() and not (NO_CACHE & set(path.parts))
    }


def restore_app(base, destination, mode):
    destination.mkdir()
    copytree(base / "continucare_v2", destination / "continucare_v2")
    for name in ("pyproject.toml", "requirements-v2.txt", "requirements-v2-dev.txt"):
        copy2(base / name, destination)
    patch = gzip.decompress((ROOT / "sources" / f"{mode}.patch.gz").read_bytes())
    subprocess.run(
        ["git", "apply", "--check", "-"], input=patch, cwd=destination, check=True
    )
    subprocess.run(["git", "apply", "-"], input=patch, cwd=destination, check=True)


def restore(repo, work):
    sys.path.insert(0, str(ROOT.parent))
    from replay_checkout import prepare as checkout

    work.mkdir()
    with TemporaryDirectory(dir=work, prefix="archive-") as tmp:
        source = Path(tmp) / "tree"
        checkout(repo, COMMIT, source)
        restore_app(source, work / "v1", "v1")
        copytree(ROOT / "frozen" / "v2", work / "v2")
        copy2(ROOT / "frozen" / "v1" / "policy.py", work / "v2" / "prior.py")
        restore_app(source, work / "v2" / "app", "v2")
        copytree(source / "tests_v2", work / "v2" / "app" / "tests_v2")
    copytree(ROOT / "frozen" / "v1", work / "v1" / "benchmarks" / "terminal-tool-skill")

    v1 = verify_manifest(ROOT / "sources" / "v1-application.sha256", work)
    v2 = verify_manifest(work / "v2" / "APP.sha256", work / "v2")
    expected_v1 = {path.relative_to("v1") for path in v1}
    expected_v2 = {path.relative_to("app") for path in v2}
    if expected_v1 != source_files(work / "v1" / "continucare_v2"):
        raise ValueError("Unverified source in v1 application directory")
    if expected_v2 != source_files(work / "v2" / "app" / "continucare_v2"):
        raise ValueError("Unverified source in v2 application directory")
    verify_manifest(work / "v2" / "FROZEN.sha256", work / "v2")
    verify_manifest(work / "v2" / "experiment-source.sha256", work / "v2")
    verify_manifest(work / "v2" / "application-source.sha256", work / "v2" / "app")
    return len(v1), len(v2)


def prepare(repo, work):
    if work.exists():
        raise FileExistsError(work)
    checked = verify_manifest(ROOT / "SHA256SUMS", ROOT)
    with TemporaryDirectory(dir=work.parent, prefix="rebuild-") as temp:
        staged = Path(temp) / "payload"
        v1, v2 = restore(repo, staged)
        staged.rename(work)
    print(
        f"Verified {len(checked)} package files and {v1} v1 / {v2} v2 application files.",
        flush=True,
    )


def python(script, args, work, *, app=None):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if app is not None:
        env["PYTHONPATH"] = str(app)
    subprocess.run(
        [sys.executable, str(script), *map(str, args)], cwd=work, env=env, check=True
    )


def compare_report(report, golden):
    if report.read_bytes() != golden.read_bytes():
        raise ValueError(f"Report differs from frozen result: {report.name}")
    print(f"{report.name} {sha256(report.read_bytes()).hexdigest()}", flush=True)


def full(work):
    v1 = work / "v1" / "benchmarks" / "terminal-tool-skill"
    v2 = work / "v2"
    results = work / "results"
    results.mkdir()
    for name, tool, app, trained, held in (
        ("v1", v1, work / "v1", "skill.json", "holdout.json"),
        ("v2", v2, v2 / "app", "training.json", "release.json"),
    ):
        report = results / f"{name}-holdout.json"
        candidate = results / f"{name}-training.json"
        python(tool / "compare.py", ["train", "--skill", candidate], work, app=app)
        compare_report(candidate, tool / trained)
        python(
            tool / "compare.py",
            ["evaluate", "--skill", candidate, "--report", report],
            work,
            app=app,
        )
        compare_report(report, tool / held)

    one = work / "independent" / "round1"
    report = results / "round1.json"
    python(
        one / "run.py",
        [
            "--source",
            work / "v1",
            "--scenarios",
            one / "scenarios.json",
            "--skill",
            v1 / "skill.json",
            "--output",
            report,
        ],
        work,
    )
    compare_report(report, one / "report.json")

    two = work / "independent" / "round2"
    args = ["--candidate", v2, "--v1-base", v1]
    report = results / "round2.json"
    python(two / "run.py", [*args, "--output", report], work)
    compare_report(report, two / "report.json")

    three = work / "independent" / "round3"
    report = results / "round3.json"
    python(
        three / "terminal_e2e.py",
        [
            *args,
            "--blind-report",
            ROOT / "intent" / "v1" / "blind.json",
            "--output",
            report,
        ],
        work,
    )
    compare_report(report, three / "report.json")


def smoke(work):
    two = work / "independent" / "round2"
    report = work / "smoke.json"
    python(
        two / "run.py",
        [
            "--candidate",
            work / "v2",
            "--v1-base",
            work / "v1" / "benchmarks" / "terminal-tool-skill",
            "--only",
            "G01",
            "H05",
            "S04",
            "--strategies",
            "expert",
            "learned",
            "--output",
            report,
        ],
        work,
    )
    actual = json.loads(report.read_text())
    known = json.loads((two / "report.json").read_text())
    for policy, observed in actual["policies"].items():
        for case, result in observed["cases"].items():
            if result != known["policies"][policy]["cases"][case]:
                raise ValueError(f"Smoke case differs: {policy}/{case}")
    print("Six representative results match the independent frozen report.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=ROOT.parents[1],
        type=Path,
        help="local checkout with the pinned app commit and catalog blobs",
    )
    parser.add_argument(
        "--work",
        required=True,
        type=Path,
        help="new output directory, outside the package",
    )
    parser.add_argument("--mode", choices=("prepare", "smoke", "full"), default="full")
    opts = parser.parse_args()
    repo, work = opts.repo.resolve(), opts.work.resolve()
    prepare(repo, work)
    if opts.mode in {"smoke", "full"}:
        copytree(ROOT / "independent", work / "independent")
        copy2(
            ROOT / "intent" / "v1" / "independent.jsonl",
            work / "independent" / "round3" / "utterances.jsonl",
        )
    if opts.mode == "smoke":
        smoke(work)
    if opts.mode == "full":
        full(work)


if __name__ == "__main__":
    main()
