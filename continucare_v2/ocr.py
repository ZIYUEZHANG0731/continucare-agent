"""Local image transcription with bounded in-memory inputs."""

import json
import os
import subprocess
from pathlib import Path
from threading import BoundedSemaphore
from typing import TypedDict

MAX_IMAGE = 8 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg", "image/png", "image/heic", "image/heif"}
DEFAULT_OCR = Path("tmp/continucare-ocr/recognize")


class OCRResult(TypedDict):
    text: str
    lines: int
    uncertain: int
    truncated: bool


class OCRError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class LocalOCR:
    def __init__(self, binary: Path):
        self.binary = binary.resolve()
        self._available = BoundedSemaphore(1)

    @property
    def ready(self) -> bool:
        return self.binary.is_file() and os.access(self.binary, os.X_OK)

    def recognize(self, data: bytes) -> OCRResult:
        if not self.ready:
            raise OCRError(503, "本机识别暂不可用。你可以手动填写。")
        if not self._available.acquire(blocking=False):
            raise OCRError(429, "正在处理另一张照片，请稍后重试。")
        try:
            process = subprocess.run(
                [str(self.binary)],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
                env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
            )
            if process.returncode == 65:
                raise OCRError(422, "这张图片无法读取，请换一张清晰的照片。")
            if process.returncode != 0 or len(process.stdout) > 32_000:
                raise OCRError(503, "本机识别暂不可用。你可以手动填写。")
            payload = json.loads(process.stdout)
            if (
                not isinstance(payload, dict)
                or not isinstance(payload.get("text"), str)
                or type(payload.get("lines")) is not int
                or type(payload.get("uncertain")) is not int
                or type(payload.get("truncated")) is not bool
            ):
                raise ValueError("Invalid OCR result")
            if not payload["text"].strip():
                raise OCRError(422, "没有读到文字。请让纸张平整、文字清楚后重拍。")
            return {
                "text": payload["text"], "lines": payload["lines"],
                "uncertain": payload["uncertain"], "truncated": payload["truncated"],
            }
        except subprocess.TimeoutExpired:
            raise OCRError(503, "识别时间较长，请试着裁去照片边缘后重试。") from None
        except (OSError, ValueError, RecursionError):
            raise OCRError(503, "本机识别暂不可用。你可以手动填写。") from None
        finally:
            self._available.release()
