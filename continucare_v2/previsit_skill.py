"""A bounded prompt rule for incomplete, optional previsit evidence."""

import json
import re
from pathlib import Path

PAPER_PROMPTS = {
    "paper_title": "请对照原件补上报告标题。暂不提交纸面报告时，可清空这组三项。",
    "paper_date": "请对照原件补上检查日期。暂不提交纸面报告时，可清空这组三项。",
    "paper_text": "请填写已核对的报告原文摘录。暂不提交纸面报告时，可清空这组三项。",
}
RELEASED_SKILL = Path(__file__).with_name("data") / "previsit_paper_skill.json"


def paper_step(intake: dict, fields: tuple[str, ...]) -> str:
    if any(intake.get(field, "").strip() for field in fields):
        return next((field for field in fields if not intake.get(field, "").strip()), "")
    return ""


def checked_fields(fields: object) -> tuple[str, ...]:
    if (not isinstance(fields, (tuple, list)) or len(fields) < 2
            or list(fields) != [name for name in PAPER_PROMPTS if name in fields]):
        raise ValueError("诊前技能包含无效的字段组合。可用 off 恢复原提示。")
    return tuple(fields)


def read_previsit_record(path: Path) -> tuple[dict, tuple[str, ...]]:
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取诊前技能文件 {path}。可用 off 恢复原提示。") from exc
    if not isinstance(record, dict) or record.get("schema") != "previsit-optional-group/v1" or record.get("gate") != "passed":
        raise ValueError("诊前技能格式或验收状态无效。可用 off 恢复原提示。")
    for key in ("discovery_digest", "acceptance_digest", "comparison_digest"):
        value = record.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("诊前技能缺少合成回放记录摘要。可用 off 恢复原提示。")
    fields = checked_fields(record.get("fields"))
    if path.resolve() != RELEASED_SKILL.resolve():
        from .previsit_rehearsal import verify_export

        verify_export(path.parent, record, fields)
    return record, fields


def load_previsit_skill(path: Path | None) -> tuple[str, ...]:
    return read_previsit_record(path)[1] if path else ()
