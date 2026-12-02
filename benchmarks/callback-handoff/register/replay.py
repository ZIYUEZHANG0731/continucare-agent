"""Reconstruct the sealed callback snapshots and replay the independent acceptance tests."""

import argparse
import gzip
import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
EVAL = HERE / "evaluation"
FROZEN = HERE / "snapshots"
SHARED_HELPER_SHA = "494d313e446e77d0375d3b60404bea24b5a9f193554544611559e48f7fc2a250"
SNAPSHOTS = {
    "1719217": None,
    "patient-history-final": "1719217",
    "callback-receipt-candidate": "patient-history-final",
    "v1-final": "patient-history-final",
    "v2-final": "patient-history-final",
    "v2-release": "v2-final",
}


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def manifest(path):
    return {
        name: sha
        for sha, name in (
            line.split(maxsplit=1) for line in path.read_text().splitlines()
        )
    }


def verify(rows, location):
    for relative, wanted in rows.items():
        assert digest(location / relative) == wanted, relative


def restore(repo, work):
    verify(manifest(HERE / "SHA256SUMS"), HERE)
    helper = repo / "benchmarks" / "replay_checkout.py"
    assert digest(helper) == SHARED_HELPER_SHA, "Historical checkout helper changed"
    sys.path.insert(0, str(helper.parent))
    from replay_checkout import prepare as checkout

    source = work / "source"
    source.mkdir()
    with TemporaryDirectory(dir=work, prefix="restore-callback-") as scratch:
        archive = Path(scratch) / "base"
        checkout(repo, "1719217", archive)
        for name, previous in SNAPSHOTS.items():
            destination = source / name
            wanted = manifest(FROZEN / (name + ".sha256"))
            origin = archive if previous is None else source / previous
            for relative in sorted(
                wanted
                if previous is None
                else manifest(FROZEN / (previous + ".sha256"))
            ):
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                copy2(origin / relative, target)
            if previous is not None:
                patch = gzip.decompress((FROZEN / (name + ".patch.gz")).read_bytes())
                subprocess.run(
                    ["git", "apply", "--check", "-"],
                    cwd=destination,
                    input=patch,
                    check=True,
                )
                subprocess.run(
                    ["git", "apply", "-"], cwd=destination, input=patch, check=True
                )
            verify(wanted, destination)
            actual = {
                item.relative_to(destination).as_posix()
                for item in destination.rglob("*")
                if item.is_file()
            }
            assert actual == wanted.keys()
            print(name, len(wanted), "verified application files", flush=True)
    return source


def without_environment(data):
    # Media timing can allow the app to settle first in some browser releases.
    for value in data.get("mobile", {}).values():
        value.pop("browser_version", None)
        path = value.pop("retry_path", None)
        assert path in {
            None,
            "normal_http_retry_after_browser_settled",
            "visible_original_submission_retry",
        }
    return data


def replay(work, source, ward_base, *, mobile):
    results = work / "results"
    results.mkdir()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")

    def launch(script, topic, parameters, *, portable_mobile=False):
        output = results / f"{topic}.json"
        subprocess.run(
            [
                sys.executable,
                str(EVAL / script),
                *map(str, parameters),
                "--ward-base",
                str(ward_base),
                "--output",
                str(output),
            ],
            env=env,
            check=True,
            cwd=work,
        )
        known = HERE / "reference" / output.name
        if portable_mobile:
            assert without_environment(
                json.loads(output.read_text())
            ) == without_environment(json.loads(known.read_text())), topic
        else:
            assert output.read_bytes() == known.read_bytes(), topic
        print("Matched", output.name, digest(output), flush=True)

    for name in SNAPSHOTS:
        flags = [
            "--app",
            source / name,
            "--source-manifest",
            FROZEN / (name + ".sha256"),
        ]
        launch("evaluate.py", name + "-original16", flags)
        if name in {"1719217", "v1-final", "v2-final", "v2-release"}:
            launch(
                "variants.py",
                name + "-variants12",
                [
                    *flags,
                    "--legacy-app",
                    source / "1719217",
                    "--legacy-manifest",
                    FROZEN / "1719217.sha256",
                ],
            )
        if name in {"v1-final", "v2-final"}:
            launch(
                "legacy.py",
                name + "-legacy",
                [
                    "--baseline-app",
                    source / "1719217",
                    "--baseline-manifest",
                    FROZEN / "1719217.sha256",
                    "--candidate-app",
                    source / name,
                    "--candidate-manifest",
                    FROZEN / (name + ".sha256"),
                ],
            )
            if mobile:
                launch("exercise.py", name + "-mobile", flags, portable_mobile=True)
        if mobile and name in {"v2-final", "v2-release"}:
            launch(
                "mobile_variants.py",
                name + "-mobile-variants",
                flags,
                portable_mobile=True,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--ward-base", type=Path, required=True)
    parser.add_argument("--mode", choices=("assemble", "http", "full"), default="full")
    args = parser.parse_args()
    work = args.work.resolve()
    if work.exists():
        raise FileExistsError(work)
    with TemporaryDirectory(dir=work.parent, prefix="callback-publish-") as temp:
        draft = Path(temp) / "payload"
        draft.mkdir()
        restore(args.repo.resolve(), draft)
        draft.rename(work)
    if args.mode != "assemble":
        replay(
            work, work / "source", args.ward_base.resolve(), mobile=args.mode == "full"
        )


if __name__ == "__main__":
    main()
