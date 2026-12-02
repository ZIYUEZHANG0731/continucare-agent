"""Reconstruct historical workflow code with the frozen, reviewed education catalog."""

import argparse
import subprocess
import tarfile
import tempfile
from pathlib import Path

# Git objects from the 2026.12.7 education release. Fetch the project history before replaying.
PACK = "continucare_v2/data/followup_education.json"
WIKI = "continucare_v2/data/followup_wiki.md"
CATALOG = {PACK: "093ed5a3f37646829fdda288fd6be4130d1fb11c", WIKI: "01643d512cd29f98ddd0aa56a0135f5148ab0908"}
RETIRED_FIXTURE = "tests_v2/fixtures/followup_education_2026.12.4.json"
PUBLISHERS = ("www.nia.nih.gov", "www.nhlbi.nih.gov", "www.medicare.gov")


def prepare(repo: Path, revision: str, destination: Path) -> None:
    git = ["git", "-C", str(repo)]
    commit = subprocess.check_output([*git, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
                                     text=True).strip()
    reviewed = {name: subprocess.check_output([*git, "cat-file", "blob", blob]) for name, blob in CATALOG.items()}
    with tempfile.TemporaryFile() as archive:
        subprocess.run([*git, "archive", commit, ".", *(f":(exclude){name}" for name in (*CATALOG, RETIRED_FIXTURE))],
                       stdout=archive, check=True)
        archive.seek(0)
        destination.mkdir(parents=True, exist_ok=False)
        with tarfile.open(fileobj=archive) as source:
            source.extractall(destination, filter="data")
    for name, data in reviewed.items():
        (destination / name).write_bytes(data)

    # Older loaders validate source hosts before loading the catalog. Keep their ranking and card parser intact.
    loader = destination / "continucare_v2/knowledge.py"
    text = loader.read_text()
    marker = "SOURCE_HOSTS = {"
    if text.count(marker) != 1:
        raise ValueError("The historical source catalog has a different publisher configuration.")
    addition = "".join(f'\n    "{host}",' for host in PUBLISHERS if f'"{host}"' not in text)
    if addition:
        loader.write_text(text.replace(marker, marker + addition))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision", help="historical workflow commit")
    parser.add_argument("destination", type=Path, help="new checkout directory")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    prepare(args.repo, args.revision, args.destination)


if __name__ == "__main__":
    main()
