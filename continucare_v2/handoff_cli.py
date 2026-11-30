"""Run the continuity agent from an authorized hospital workstation or script."""

import argparse
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from .alignment import CompatibleFocus
from .handoff import DEFAULT_FOLLOWUP_FORM, HospitalReader
from .handoff_review import ReviewAgent
from .handoff_store import Ledger
from .store import WorkflowError


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/v2/agent.sqlite"))
    parser.add_argument("--his-cache-hours", type=int, default=os.environ.get("CONTINUCARE_HIS_CACHE_HOURS", "0"))
    parser.add_argument("--deepseek-env", type=Path)
    options = parser.add_subparsers(dest="tool", required=True)
    start = options.add_parser("start")
    start.add_argument("--goal", required=True)
    start.add_argument("--roster", type=Path, required=True, help="Text file with one patient reference | alias per line.")
    start.add_argument("--connect-hospital", action="store_true")
    start.add_argument("--request-id", help="Reuse one unique string to resume a retried start.")
    show = options.add_parser("show")
    show.add_argument("run")
    for operation in ("import", "attach", "retry", "use_his", "approve"):
        action = options.add_parser(operation)
        action.add_argument("run")
        action.add_argument("case")
        action.add_argument("revision", type=int)
        if operation in {"import", "attach"}:
            action.add_argument("file", type=Path)
    import_clinical = options.add_parser("import-clinical")
    import_clinical.add_argument("run")
    import_clinical.add_argument("case")
    import_clinical.add_argument("revision", type=int)
    import_clinical.add_argument("kind", choices=("record", "followup"))
    import_clinical.add_argument("file", type=Path)
    export = options.add_parser("export")
    export.add_argument("run")
    export.add_argument("revision", type=int)
    preview = options.add_parser("preview")
    preview.add_argument("run")
    preview.add_argument("revision", type=int)
    ask = options.add_parser("ask")
    ask.add_argument("run")
    ask.add_argument("revision", type=int)
    ask.add_argument("question")
    ask.add_argument("--case", help="Use an explicit case ID. Omit to continue the last case in this run.")
    ask.add_argument("--request-id", type=lambda value: UUID(value).hex)
    options.add_parser("review-history").add_argument("run")
    options.add_parser("learning")
    correction = options.add_parser("feedback")
    correction.add_argument("run")
    correction.add_argument("case")
    correction.add_argument("revision", type=int)
    correction.add_argument("turn")
    correction.add_argument("kind", choices=("record", "followup"))
    correction.add_argument("--token", default="", help="Use an offered evidence token. Omit to undo this correction.")
    correction.add_argument("--request-id", type=UUID)
    alias = options.add_parser("alias")
    alias.add_argument("operation", choices=("release", "rollback"))
    alias.add_argument("proposal")
    alias.add_argument("version", type=int)
    alias.add_argument("manifest")
    alias.add_argument("--request-id", type=UUID)
    args = parser.parse_args()

    def limited(path: Path, length: int) -> str:
        with path.open(encoding="utf-8") as data:
            content = data.read(length + 1)
            if len(content) > length:
                raise ValueError("Input exceeds the size limit.")
            return content

    try:
        address, token = os.environ.get("CONTINUCARE_HIS_BASE_URL"), os.environ.get("CONTINUCARE_HIS_TOKEN", "")
        endpoint, model = os.environ.get("CONTINUCARE_MODEL_BASE_URL"), os.environ.get("CONTINUCARE_MODEL_NAME")
        if bool(endpoint) != bool(model) or (args.deepseek_env and not endpoint):
            raise ValueError("Configure both model endpoint and model name.")
        adapter = CompatibleFocus.configured(
            endpoint, model, os.environ.get("CONTINUCARE_MODEL_API_KEY", ""), deepseek_env=args.deepseek_env,
        ) if endpoint and model else None
        hospital = HospitalReader(
            address, token, followup_form=os.environ.get("CONTINUCARE_HIS_FOLLOWUP_FORM", DEFAULT_FOLLOWUP_FORM),
        ) if address else None
        ledger = Ledger(args.db, hospital, adapter, clinical_cache_hours=args.his_cache_hours)
        if args.tool in {"learning", "alias"}:
            if args.tool == "alias":
                ledger.change_alias(args.proposal, args.operation, args.version, args.manifest,
                                    (args.request_id or uuid4()).hex)
            print(json.dumps(ledger.learning_status(), ensure_ascii=False, indent=2))
            return
        if args.tool == "feedback":
            ledger.correct_case(
                UUID(args.run).hex, args.revision, UUID(args.case).hex, UUID(args.turn).hex,
                args.kind, args.token, (args.request_id or uuid4()).hex,
            )
            print(json.dumps(ledger.view(UUID(args.run).hex), ensure_ascii=False, indent=2))
            return
        if args.tool == "start":
            roster = []
            for line in limited(args.roster, 2600).splitlines():
                if not line.strip():
                    continue
                subject, delimiter, alias = line.partition("|")
                roster.append((subject.strip(), alias.strip() if delimiter else subject.strip()))
            run = ledger.start(args.goal, roster, connect=args.connect_hospital, request_id=args.request_id)
        else:
            run = args.run
            if args.tool == "export":
                print(ledger.export(run, args.revision), end="")
                return
            if args.tool in {"preview", "ask", "review-history"}:
                reviewer = ReviewAgent(ledger, adapter)
                if args.tool == "preview":
                    result = ledger.preview(run, args.revision)
                elif args.tool == "ask":
                    result = reviewer.ask(
                        run, args.revision, args.request_id or uuid4().hex, args.question,
                        UUID(args.case).hex if args.case else "remember",
                    )
                else:
                    result = reviewer.history(run)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return
            if args.tool == "import-clinical":
                data = json.loads(limited(args.file, 819_200))
                if not isinstance(data, dict):
                    raise ValueError("File must contain a FHIR search Bundle.")
                ledger.import_clinical(run, args.revision, args.case, args.kind, data)
            elif args.tool != "show":
                values = None
                if args.tool in {"import", "attach"}:
                    values = json.loads(limited(args.file, 819_200 if args.tool == "import" else 8_000))
                    if not isinstance(values, dict):
                        raise ValueError("File must contain an object.")
                    if args.tool == "attach" and (
                        set(values) - {"label", "text", "related", "reviewed", "historical"}
                        or not isinstance(values.get("text"), str) or not 1 <= len(values["text"].strip()) <= 4500
                        or not isinstance(values.get("label"), str) or not 1 <= len(values["label"].strip()) <= 80
                        or type(values.get("related")) is not bool or type(values.get("reviewed")) is not bool
                        or type(values.get("historical", False)) is not bool
                    ):
                        raise ValueError("Invalid evidence attachment.")
                ledger.change(run, args.revision, args.case, args.tool, values)
        print(json.dumps(ledger.view(run), ensure_ascii=False, indent=2))
    except (OSError, ValueError, WorkflowError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
