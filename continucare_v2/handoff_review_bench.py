"""Compare handoff and memory variants on fixed, synthetic scenarios."""

import csv
import io
import json
import shutil
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .handoff import today
from .handoff_bench import appointment, bundle
from .handoff_review import ReviewAgent
from .handoff_store import Ledger

SCENARIOS = ((0, 1, 0), (1, 1, 0), (0, 2, 0), (1, 1, 1), (0, 1, 2), (1, 0, 2), (2, 0, 0), (0, 0, 3))


def run_bench(path: Path) -> dict:
    ledger = Ledger(path)
    day = (today() + timedelta(days=2)).isoformat()
    counts = {"old": 0, "count_only": 0, "candidate": 0, "preview_matches_export": 0}
    for approved, awaiting, blocked in SCENARIOS:
        roster = [(f"BENCH-{i}", f"病例{i}") for i in range(approved + awaiting + blocked)]
        run = ledger.start("合成交班", roster, connect=False)
        for i, case in enumerate(ledger.view(run)["cases"][:approved + awaiting]):
            ledger.change(run, ledger.view(run)["revision"], case["id"], "import",
                          bundle(appointment(patient=roster[i][0], start=day + "T09:00:00+08:00")))
            if i < approved:
                ledger.change(run, ledger.view(run)["revision"], case["id"], "approve")
        view = ledger.view(run)
        counts["old"] += sum(bool(case["result"]["reason"]) for case in view["cases"]) == awaiting + blocked
        counts["count_only"] += len(view["cases"]) - view["approved"] == awaiting + blocked
        counts["candidate"] += view["readiness"] == {
            "approved": approved, "awaiting_approval": awaiting, "source_issue": blocked,
        }
        preview = ledger.preview(run, view["revision"])
        exported = list(csv.reader(io.StringIO(ledger.export(run, view["revision"]).lstrip("\ufeff"))))
        counts["preview_matches_export"] += [list(preview["columns"]), *preview["rows"]] == exported

    queries = (
        ("那哪天复诊？", day),
        ("报到几点？", "09:00"),
        ("那地点呢？", "西区门诊"),
        ("这个能交班吗？", "待人工确认"),
        ("出处是什么？", "对应的依据"),
        ("那个是最新的吗？", "离线来源"),
    )
    # Both variants receive the same run revision and prompted follow-ups. Only one restores past memory.
    run = ledger.start("跨会话核对", [("BENCH-X", "病例 X"), ("BENCH-Y", "病例 Y")], connect=False)
    case = ledger.view(run)["cases"][0]["id"]
    ledger.change(run, 1, case, "import", bundle(appointment(patient="BENCH-X", start=day + "T09:00:00+08:00")))
    isolated = path.with_name("without-memory.sqlite")
    shutil.copyfile(path, isolated)
    ReviewAgent(ledger).ask(run, 2, uuid4().hex, "查一下复诊安排。", case)
    repeat_results = {
        name: sum(
            expected in ReviewAgent(Ledger(database)).ask(run, 2, uuid4().hex, question, "remember")["answer"]
            for question, expected in queries
        )
        for name, database in (("without_saved_turn", isolated), ("with_saved_turn", path))
    }
    return {"queue_scenarios": len(SCENARIOS), "counts": counts, "followups": len(queries), "memory": repeat_results}


def main() -> None:
    with TemporaryDirectory() as raw:
        print(json.dumps(run_bench(Path(raw) / "synthetic.sqlite"), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
