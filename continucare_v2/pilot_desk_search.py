"""Bounded search within an actor's current hospital workbench."""

import re
import unicodedata
from dataclasses import dataclass
from hashlib import sha256

from .store import WorkflowError

PAGE_SIZE = 20
REFERENCE = re.compile(r"[0-9A-F]{1,32}")
VISIT_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class DeskSearch:
    text: str
    prefix: str

    @classmethod
    def parse(cls, value: str) -> "DeskSearch":
        text = unicodedata.normalize("NFKC", value).strip().upper()
        if not text or len(text) > 80:
            raise WorkflowError(400, "请输入不超过 80 个字符的随访编号或姓名。")
        reference = re.sub(r"[\s-]", "", text.removeprefix("随访编号"))
        prefix = reference.lower() + "*" if REFERENCE.fullmatch(reference) else ""
        return cls(text, prefix)

    def matches_label(self, label: str) -> bool:
        return self.text in unicodedata.normalize("NFKC", label).upper()


def search_page(value: str, preserved: str) -> tuple[int, tuple[str, ...]]:
    if not re.fullmatch(r"[1-9][0-9]{0,5}", value):
        raise WorkflowError(400, "随访查找页码无效。")
    ids = tuple(preserved.split(",")) if preserved else ()
    if len(ids) > PAGE_SIZE or len(set(ids)) != len(ids) or any(not VISIT_ID.fullmatch(key) for key in ids):
        raise WorkflowError(400, "请重新查找并翻页。")
    return int(value), ids


def project_page(rows: list[dict], page: int, preserved: tuple[str, ...]) -> dict:
    last = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, last) if not preserved else page
    first = (page - 1) * PAGE_SIZE
    current = rows[first:first + PAGE_SIZE]
    fresh = not preserved or tuple(row["id"] for row in current) == preserved
    if not fresh:
        available = {row["id"]: row for row in rows}
        current = [available[key] for key in preserved if key in available]
    order = sha256("".join(row["id"] for row in rows).encode("ascii")).hexdigest()
    return {"visits": current, "page": page, "pages": last, "total": len(rows),
            "order": order, "order_changed": not fresh}
