#!/bin/sh
set -eu
cd "${1:-/app}"
python - <<'PY'
from pathlib import Path

path = Path("continucare_v2/ortho_previsit.py")
source = path.read_text(encoding="utf-8")
before = '''        step = next_prompt(intake, bool(previous), self.planner) if result["can_edit"] else ""
        notice = None if doctor else education_urgent_notice("\\n".join(intake.get(key, "") for key in PROMPTS))
        next_action = "open_followup" if signed else "wait_for_clinician"
        if result["can_edit"]:
            next_action = "urgent_help" if notice else step or "confirm_submission"
        result["agent"] = {"status": "warning" if notice else "success", "summary": PROMPTS.get(step, "请核对本次就诊进度。"),
                           "next_action": next_action, "artifact": result["round"], "notice": notice}
'''
after = '''        notice = None if doctor else education_urgent_notice("\\n".join(intake.get(key, "") for key in PROMPTS))
        next_action = "open_followup" if signed else "wait_for_clinician"
        summary = "请核对本次就诊进度。"
        if not doctor and notice and (result["can_edit"] or stage == "submitted"):
            next_action, summary = "urgent_help", notice["text"]
        elif not doctor and stage == "submitted":
            summary = "本次情况已交给医生，请等待医生处理。"
        elif result["can_edit"]:
            step = next_prompt(intake, bool(previous), self.planner)
            if step:
                next_action, summary = step, PROMPTS[step]
            elif _unfinished_paper_fields(intake):
                next_action = "complete_paper_report"
                summary = "请补全纸面报告的标题、检查日期和核对过的原文，或清空纸面报告三栏后提交。"
            else:
                next_action, summary = "confirm_submission", "请核对已填写的内容，再提交给医生。"
        result["agent"] = {"status": "warning" if notice else "success", "summary": summary,
                           "next_action": next_action, "artifact": result["round"], "notice": notice}
'''
marker = "\n\nclass OrthoPrevisit:\n"
helper = '''

PAPER_FIELDS = ("paper_title", "paper_date", "paper_text")


def _unfinished_paper_fields(fields: dict) -> bool:
    recorded = [bool(fields.get(key, "").strip()) for key in PAPER_FIELDS]
    return any(recorded) and not all(recorded)
'''
before_valid = '''        if complete and any(paper) and not all(paper):
'''
after_valid = '''        if complete and _unfinished_paper_fields(fields):
'''
if after not in source:
    if any(source.count(part) != 1 for part in (before, marker, before_valid)):
        raise SystemExit("Unexpected pinned previsit implementation")
    source = source.replace(before, after).replace(marker, helper + marker)
    source = source.replace(before_valid, after_valid).replace(
        '("paper_title", "paper_date", "paper_text")]',
        'PAPER_FIELDS]',
    )
    path.write_text(source, encoding="utf-8")
PY
