"""Source comparison with typed observations and a constrained optional focus selector."""

import http.client
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal, Protocol, TypedDict
from urllib.parse import urlsplit

from .dialogue import DEEPSEEK_HOST, deepseek_key

Facet = Literal["date", "time", "place"]
MAX_LINES = 30
LABELS: dict[Facet, str] = {"date": "复诊日期", "time": "报到时间", "place": "到诊地点"}
DATE_VALUE = re.compile(r"(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})(?:日)?")
TIME_VALUE = re.compile(r"(?:[01]?\d|2[0-3])[:：][0-5]\d")
VISIT_FIELDS: dict[Facet, re.Pattern[str]] = {
    "date": re.compile(r"^(?:复诊|到诊|就诊|报到)(?:预约)?日期\s*[:：]\s*(.+)$"),
    "time": re.compile(r"^(?:复诊|到诊|就诊|报到)(?:预约)?时间\s*[:：]\s*(.+)$"),
    "place": re.compile(r"^(?:复诊|到诊|就诊|报到)(?:预约)?(?:地点|地址)\s*[:：]\s*(.+)$"),
}


class Marker(TypedDict):
    index: int
    quote: str
    field: Facet
    value: str


class Difference(TypedDict):
    id: int
    field: Facet
    label: str
    plan: Marker
    incoming: Marker


class Observation(TypedDict):
    candidate: int
    field: Facet


class Comparison(TypedDict):
    differences: list[Difference]
    focus: int | None
    method: Literal["local", "assisted", "fallback"]


class FocusProvider(Protocol):
    def choose(self, observations: list[Observation]) -> object: ...


def source_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()][:MAX_LINES]


def _normalized(raw: str, facet: Facet) -> str | None:
    if facet == "date":
        value = DATE_VALUE.fullmatch(raw)
        if value is None:
            return None
        year, month, day = value.groups()
        try:
            verified = date(int(year or 2000), int(month), int(day))
        except ValueError:
            return None
        return verified.isoformat() if year else verified.isoformat()[5:]
    if facet == "time":
        value = TIME_VALUE.fullmatch(raw)
        if value is None:
            return None
        return value.group().replace("：", ":").zfill(5)
    return re.sub(r"[\s。]+", "", raw).casefold() or None


def _markers(text: str, facet: Facet) -> list[Marker]:
    result: list[Marker] = []
    for index, quote in enumerate(source_lines(text)):
        match = VISIT_FIELDS[facet].fullmatch(unicodedata.normalize("NFKC", quote))
        if match is not None and (value := _normalized(match[1], facet)) is not None:
            result.append({"index": index, "quote": quote, "field": facet, "value": value})
    return result


def compare(plan: str, incoming: str, provider: FocusProvider | None = None) -> Comparison:
    differences: list[Difference] = []
    for facet, label in LABELS.items():
        left, right = _markers(plan, facet), _markers(incoming, facet)
        # Multiple readings within either source need a person's selection.
        if len(left) != 1 or len(right) != 1:
            continue
        before, after = left[0], right[0]
        if facet == "date" and len(before["value"]) != len(after["value"]):
            continue
        if before["value"] != after["value"]:
            differences.append({
                "id": len(differences), "field": facet, "label": label, "plan": before, "incoming": after,
            })
    focus = differences[0]["id"] if differences else None
    method: Literal["local", "assisted", "fallback"] = "local"
    if provider is not None and len(differences) > 1:
        try:
            selection = provider.choose([{"candidate": d["id"], "field": d["field"]} for d in differences])
            if type(selection) is not int or selection not in {d["id"] for d in differences}:
                raise ValueError("invalid focus")
            focus, method = selection, "assisted"
        except (OSError, ValueError, http.client.HTTPException):
            method = "fallback"
    return {"differences": differences, "focus": focus, "method": method}


class ModelUnavailable(ValueError):
    """A temporary upstream failure with a safe, local error message."""


@dataclass(frozen=True)
class CompatibleFocus:
    """Provider configuration lives in the operator process."""

    base: str
    model: str
    key: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base)
        if (
            parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme == "http" and parsed.hostname != "127.0.0.1")
            or not re.fullmatch(r"[\w./:@+-]{1,120}", self.model)
            or (self.key and not re.fullmatch(r"[!-~]{1,512}", self.key))
        ):
            raise ValueError("模型地址或凭据格式有误。")
        _ = parsed.port

    @classmethod
    def configured(cls, base: str, model: str, key: str, *, deepseek_env: Path | None = None):
        if deepseek_env is not None:
            parsed = urlsplit(base)
            if parsed.scheme != "https" or parsed.netloc not in {DEEPSEEK_HOST, DEEPSEEK_HOST + ":443"}:
                raise ValueError("指定的密钥文件仅用于 DeepSeek 官方 HTTPS 接口。")
            key = deepseek_key(deepseek_env, use_environment=False)
        return cls(base, model, key)

    def choose(self, observations: list[Observation]) -> object:
        reply = self.complete_json(
            "Pick a scheduling clarification. Prefer date, then time, then place. "
            'Return a JSON object containing exactly {"candidate": <integer>}.',
            observations, timeout=4,
        )
        if set(reply) != {"candidate"}:
            raise ValueError("model response schema")
        return reply["candidate"]

    def complete_json(self, prompt: str, observations: object, *, timeout: float) -> dict[str, object]:
        parsed = urlsplit(self.base)
        host = parsed.hostname
        if not host:
            raise ValueError("model endpoint has no host")
        connect = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        client = connect(host, parsed.port, timeout=timeout)
        payload: dict[str, object] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps(observations, ensure_ascii=True)},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 96,
        }
        if parsed.scheme == "https" and host == DEEPSEEK_HOST and parsed.port in {None, 443}:
            payload["thinking"] = {"type": "disabled"}
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        try:
            client.request("POST", parsed.path.rstrip("/") + "/chat/completions", json.dumps(payload), headers)
            response = client.getresponse()
            if response.status in {408, 425, 429} or 500 <= response.status <= 599:
                raise ModelUnavailable("model temporarily unavailable")
            if response.status != 200:
                raise ValueError("model request failed")
            data = response.read(32_769)
            if len(data) > 32_768:
                raise ValueError("model response too long")
            reply = json.loads(json.loads(data)["choices"][0]["message"]["content"])
            if not isinstance(reply, dict):
                raise TypeError("model response schema")
            return reply
        except (OSError, http.client.HTTPException):
            raise ModelUnavailable("model temporarily unavailable") from None
        except (IndexError, KeyError, TypeError, UnicodeError, RecursionError, json.JSONDecodeError):
            raise ValueError("model response schema") from None
        finally:
            client.close()
