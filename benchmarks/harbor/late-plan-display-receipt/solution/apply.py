"""Reference server-only change for the fixed historical appointment exercise."""

import sys
from pathlib import Path


def main():
    target = Path(sys.argv[1]) / "continucare_v2" / "patient_plan_history.py"
    source = target.read_text(encoding="utf-8")

    def replace(before, after):
        nonlocal source
        if source.count(before) != 1:
            raise ValueError("Expected the pinned appointment history source.")
        source = source.replace(before, after, 1)

    replace("import sqlite3\n", "import sqlite3\nfrom datetime import datetime, timedelta\n")
    replace("HISTORY_LIMIT = 5\n", "HISTORY_LIMIT = 5\nLATE_RECEIPT_WINDOW = timedelta(minutes=5)\n")
    replace(
        """    store: PilotStore, db: sqlite3.Connection, token: str, visit: str, revision: int, namespace: str,
) -> tuple[str, str, str | None] | None:""",
        """    store: PilotStore, db: sqlite3.Connection, token: str, visit: str, revision: int | None, namespace: str,
) -> tuple[str, str, str | None, sqlite3.Row] | None:""",
    )
    replace("""    store._plan_open(row, revision)
    cycle = _access_cycle(store, db, row)
    bound = store._bound_source(db, visit, revision)""",
            """    current = row["revision"]
    store._plan_open(row, current if revision is None else revision)
    cycle = _access_cycle(store, db, row)
    bound = store._bound_source(db, visit, current)""")
    replace('    return actor["id"], cycle, bound["subject"] if bound else None',
            '    return actor["id"], cycle, bound["subject"] if bound else None, row')
    replace("        _, cycle, _ = scope\n", "        _, cycle, _, _ = scope\n")
    replace("""        scope = _plan_scope(store, db, token, visit, revision, namespace)
        if scope is None:
            raise WorkflowError(409, "当前患者入口无法核对这份复诊安排。")
        patient, cycle, _ = scope""", """        scope = _plan_scope(store, db, token, visit, None, namespace)
        if scope is None:
            raise WorkflowError(409, "当前患者入口无法核对这份复诊安排。")
        patient, cycle, subject, row = scope""")
    replace("""            raise WorkflowError(409, "请更新计划后再查看这份安排。")
        db.execute(""", """            raise WorkflowError(409, "请更新计划后再查看这份安排。")
        if not 0 < revision <= row["revision"]:
            raise WorkflowError(409, "找不到可核对的原随访版次。")
        at = utc_now()
        if revision < row["revision"]:
            prior = store._bound_source(db, visit, revision)
            prior_scope = (prior["namespace"], prior["subject"]) if prior else None
            current_scope = (namespace, subject) if subject is not None else None
            if prior_scope != current_scope:
                raise WorkflowError(409, "原随访与当前院内安排无法对应，请联系随访科室。")
            if db.execute(
                """ + '"""SELECT 1 FROM followup_plan_displays\n                   WHERE visit_id=? AND revision=? AND patient_id=? AND access_cycle=?""",' + """
                (visit, revision, patient, cycle),
            ).fetchone():
                return
            first_replacement = db.execute(
                "SELECT published_at FROM plans WHERE visit_id=? AND revision=?", (visit, revision + 1),
            ).fetchone()
            if first_replacement is None or datetime.fromisoformat(at) - datetime.fromisoformat(
                first_replacement["published_at"],
            ) > LATE_RECEIPT_WINDOW:
                raise WorkflowError(409, "这次查看已超过可补记时间，请核对当前随访安排。")
        db.execute(""")
    replace("            (visit, revision, patient, cycle, utc_now()),", "            (visit, revision, patient, cycle, at),")
    replace("        patient, cycle, subject = scope\n", "        patient, cycle, subject, _ = scope\n")
    target.write_text(source, encoding="utf-8")


if __name__ == "__main__":
    main()
