import http.client
import json
import re
from dataclasses import dataclass, field
from urllib.parse import SplitResult, urlsplit

DEEPSEEK_HOST = "api.deepseek.com"
COMPLETIONS_PATH = "/chat/completions"


class ModelUnavailable(ValueError):
    """A temporary upstream failure with a safe, local error message."""


def parse_model_url(base: str) -> SplitResult:
    try:
        parsed = urlsplit(base)
        port = parsed.port
    except ValueError:
        raise ValueError("模型地址格式有误。") from None
    if (
        parsed.scheme not in {"https", "http"} or not parsed.hostname
        or re.search(r"[\s\x00-\x1f]", base)
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment or port == 0
        or (parsed.scheme == "http" and parsed.hostname != "127.0.0.1")
    ):
        raise ValueError("模型地址格式有误。")
    return parsed


@dataclass(frozen=True)
class ChatEndpoint:
    base: str
    model: str
    key: str = field(default="", repr=False)
    _url: SplitResult = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_url", parse_model_url(self.base))
        if (
            not re.fullmatch(r"[\w./:@+-]{1,120}", self.model)
            or (self.key and not re.fullmatch(r"[!-~]{1,512}", self.key))
        ):
            raise ValueError("模型名称或凭据格式有误。")

    def _request_json(
        self, prompt: str, content: str, *, timeout: float, max_tokens: int,
        max_response: int, require_stop: bool, temperature: int | None = None,
    ) -> dict[str, object]:
        url = self._url
        path = url.path.rstrip("/")
        if not path.endswith(COMPLETIONS_PATH):
            path += COMPLETIONS_PATH
        payload: dict[str, object] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": content},
            ],
            "response_format": {"type": "json_object"},
            "stream": False,
            "max_tokens": max_tokens,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if url.scheme == "https" and url.hostname == DEEPSEEK_HOST and url.port in {None, 443}:
            payload["thinking"] = {"type": "disabled"}
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        connect = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        assert url.hostname is not None
        connection = connect(url.hostname, url.port, timeout=timeout)
        try:
            connection.request("POST", path, json.dumps(payload), headers)
            response = connection.getresponse()
            if response.status in {408, 425, 429} or 500 <= response.status <= 599:
                raise ModelUnavailable("model temporarily unavailable")
            if response.status != 200:
                raise ValueError("model request failed")
            body = response.read(max_response + 1)
            if len(body) > max_response:
                raise ValueError("model response too long")
        except (OSError, http.client.HTTPException):
            raise ModelUnavailable("model temporarily unavailable") from None
        except UnicodeError:
            raise ValueError("model request failed") from None
        finally:
            connection.close()

        try:
            choice = json.loads(body)["choices"][0]
            message = choice["message"]
            finish_reason = choice.get("finish_reason", None if require_stop else "stop")
            if finish_reason != "stop" or message.get("tool_calls") or message.get("function_call"):
                raise ValueError
            reply = json.loads(message["content"])
            if not isinstance(reply, dict):
                raise TypeError
            return reply
        except (AttributeError, IndexError, KeyError, RecursionError, TypeError, ValueError):
            raise ValueError("model response schema") from None
