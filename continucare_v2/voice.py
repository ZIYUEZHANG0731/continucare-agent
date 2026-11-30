"""Bounded Mandarin dictation on the ContinuCare host."""

import io
import json
import subprocess
import sys
import wave
from array import array
from importlib.util import find_spec
from pathlib import Path
from typing import Protocol

from .store import WorkflowError

MAX_SECONDS = 30
MAX_RATE = 48_000
MAX_AUDIO = 44 + MAX_SECONDS * MAX_RATE * 2
MODEL_FILES = {
    "tokens": "tokens.txt",
    "encoder": "encoder-epoch-99-avg-1.int8.onnx",
    "decoder": "decoder-epoch-99-avg-1.onnx",
    "joiner": "joiner-epoch-99-avg-1.int8.onnx",
}


class VoiceProvider(Protocol):
    @property
    def ready(self) -> bool: ...

    def transcribe(self, data: bytes) -> str: ...


def read_audio(data: bytes) -> tuple[int, bytes]:
    if len(data) > MAX_AUDIO:
        raise WorkflowError(413, "一段录音最长 30 秒。")
    try:
        with wave.open(io.BytesIO(data)) as recording:
            rate = recording.getframerate()
            frames = recording.getnframes()
            if recording.getnchannels() != 1 or recording.getsampwidth() != 2 or not 8000 <= rate <= MAX_RATE:
                raise ValueError("Unsupported audio format")
            if frames > rate * MAX_SECONDS:
                raise WorkflowError(413, "一段录音最长 30 秒。")
            pcm = recording.readframes(frames)
            if frames < rate // 10 or len(pcm) != frames * 2:
                raise ValueError("Incomplete audio")
    except (wave.Error, EOFError, ValueError):
        raise WorkflowError(422, "这段录音无法读取，可以重新录音或继续打字。") from None
    return rate, pcm


class LocalVoice:
    def __init__(self, model: Path):
        self.model = model.resolve()

    @property
    def ready(self) -> bool:
        return find_spec("sherpa_onnx") is not None and all(
            (self.model / value).is_file() for value in MODEL_FILES.values()
        )

    def transcribe(self, data: bytes) -> str:
        if not self.ready:
            raise WorkflowError(503, "语音转写暂不可用，可以继续打字。")
        try:
            worker = subprocess.run(
                [sys.executable, "-m", "continucare_v2.voice", str(self.model)],
                input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=18, check=False,
                env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "PYTHONUTF8": "1"},
            )
            if worker.returncode != 0 or len(worker.stdout) > 6000:
                raise ValueError("Voice worker failed")
            text = json.loads(worker.stdout)
            if not isinstance(text, str) or len(text) > 1000:
                raise ValueError("Invalid transcription")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise WorkflowError(503, "语音转写暂不可用，可以重新录音或继续打字。") from None
        if not text.strip():
            raise WorkflowError(422, "这段录音没有识别到文字，可以重新录音。")
        return text.strip()


def _worker(model: Path) -> None:
    from sherpa_onnx import OnlineRecognizer

    rate, pcm = read_audio(sys.stdin.buffer.read(MAX_AUDIO + 1))
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    recognizer = OnlineRecognizer.from_transducer(
        tokens=str(model / MODEL_FILES["tokens"]),
        encoder=str(model / MODEL_FILES["encoder"]),
        decoder=str(model / MODEL_FILES["decoder"]),
        joiner=str(model / MODEL_FILES["joiner"]),
        num_threads=2, provider="cpu",
    )
    stream = recognizer.create_stream()
    stream.accept_waveform(rate, [value / 32768 for value in samples])
    stream.accept_waveform(rate, [0.0] * (rate // 2))
    stream.input_finished()
    while recognizer.is_ready(stream):
        recognizer.decode_stream(stream)
    text = recognizer.get_result(stream).strip()
    if len(text) > 1000:
        raise ValueError("Voice output exceeds limit")
    print(json.dumps(text, ensure_ascii=False))


if __name__ == "__main__":
    _worker(Path(sys.argv[1]))
