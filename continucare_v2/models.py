"""Bounded evidence ranking via hosted LingSante or a loopback-compatible model."""

import http.client
import json
import re
from dataclasses import dataclass, field
from typing import Protocol

COMPUTRIX_HOST = "maas-api.computrix.ai"
LINGSANTE_MODEL = "lingsante-3.1-flash"
COMPLETIONS = "/v1/chat/completions"
MAX_RESPONSE = 48 * 1024


class EvidenceRanker(Protocol):
    @property
    def name(self) -> str: ...
    def order(self, options: list[dict[str, str]]) -> list[str]: ...


@dataclass(frozen=True)
class ChatRanker:
    model: str
    port: int = 11434
    cloud_key: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_./:-]{1,95}", self.model):
            raise ValueError("Invalid model name")
        if not 1024 <= self.port <= 65535:
            raise ValueError("Invalid local model port")

    @property
    def name(self) -> str:
        return ("computrix/" if self.cloud_key else "local/") + self.model

    def order(self, options: list[dict[str, str]]) -> list[str]:
        """The caller supplies only release-owned strings, never a user's text."""
        payload: dict[str, object] = {
            "model": self.model,
            "stream": False,
            "max_tokens": 96,
            "messages": [
                {"role": "system", "content": (
                    "按匹配提示将公开教育卡排序，把最能回答资料查询主题的卡排在前面。"
                    "只输出一个 JSON 对象，格式为 {\"ids\":[\"第一张的id\",\"第二张的id\"]}。"
                    "每张候选卡恰好使用一次。不要生成医疗内容、解释或额外字段。"
                )},
                {"role": "user", "content": json.dumps(options, ensure_ascii=False)},
            ],
        }
        headers = {"Content-Type": "application/json"}
        connection: http.client.HTTPConnection
        if self.cloud_key:
            headers["Authorization"] = f"Bearer {self.cloud_key}"
            payload["enable_thinking"] = False
            connection = http.client.HTTPSConnection(COMPUTRIX_HOST, timeout=12)
        else:
            payload["temperature"] = 0
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "evidence_order",
                    "schema": {
                        "type": "object",
                        "properties": {"ids": {
                            "type": "array",
                            "items": {"type": "string", "enum": [option["id"] for option in options]},
                            "minItems": len(options),
                            "maxItems": len(options),
                        }},
                        "required": ["ids"],
                        "additionalProperties": False,
                    },
                },
            }
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            connection.request("POST", COMPLETIONS, json.dumps(payload), headers)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("Inference unavailable")
            body = response.read(MAX_RESPONSE + 1)
            if len(body) > MAX_RESPONSE:
                raise ValueError("Inference response too large")
            content = json.loads(body)["choices"][0]["message"]["content"]
            result = json.loads(content)
            if not isinstance(result, dict) or set(result) != {"ids"}:
                raise ValueError("Invalid structured response")
            ids = result["ids"]
            if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
                raise ValueError("Invalid ranking IDs")
            return ids
        finally:
            connection.close()


def hosted_lingsante(key: str) -> ChatRanker:
    if not key.strip():
        raise ValueError("CONTINUCARE_COMPUTRIX_API_KEY is required in LingSante API mode")
    return ChatRanker(LINGSANTE_MODEL, cloud_key=key.strip())
