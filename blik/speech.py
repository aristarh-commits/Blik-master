"""Звук превращается в текст: ffmpeg, нарезка по паузам, распознавание."""
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Protocol

from .config import Speech as SpeechSettings

RATE = 16000
# GigaAM за один раз берёт не больше 25 секунд, оставляем запас
CHUNK_SECONDS = 24
MAX_SECONDS = 15 * 60


class BadAudio(Exception):
    """Файл не удалось прочитать как звук."""


class Speech(Protocol):
    def transcribe(self, path: Path) -> tuple[str, int]:
        """Возвращает текст и длительность в секундах."""


def to_wav(source: Path, target: Path) -> int:
    """Приводит любую запись к одному виду. Возвращает длительность в секундах."""
    command = [
        "ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-protocol_whitelist", "file", "-i", str(source),
        "-vn", "-ac", "1", "-ar", str(RATE), "-t", str(MAX_SECONDS), "-c:a", "pcm_s16le", "-f", "wav", str(target),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=180)
    except subprocess.TimeoutExpired as error:
        raise BadAudio("не дождались ffmpeg") from error
    if result.returncode or not target.exists():
        raise BadAudio(result.stderr.decode(errors="replace")[-300:])
    with wave.open(str(target)) as audio:
        return round(audio.getnframes() / RATE)


def group(segments: list[tuple[float, float]], limit: float = CHUNK_SECONDS) -> list[tuple[float, float]]:
    """Склеивает соседние куски речи, пока вместе они не длиннее limit секунд.

    Чем длиннее кусок, тем больше у модели контекста и тем точнее текст.
    """
    chunks: list[tuple[float, float]] = []
    for start, end in segments:
        if chunks and end - chunks[-1][0] <= limit:
            chunks[-1] = (chunks[-1][0], end)
        else:
            chunks.append((start, end))
    return chunks


def cut(source: Path, start: float, end: float, target: Path) -> None:
    with wave.open(str(source)) as audio, wave.open(str(target), "wb") as piece:
        piece.setparams(audio.getparams())
        audio.setpos(min(int(start * RATE), audio.getnframes()))
        piece.writeframes(audio.readframes(max(0, int((end - start) * RATE))))


class GigaAm:
    """GigaAM-v3. Модель загружается при первой записи и остаётся в памяти."""

    def __init__(self, settings: SpeechSettings):
        self.settings = settings
        self._model = None
        self._vad = None

    def _load(self) -> None:
        from silero_vad import load_silero_vad
        from transformers import AutoModel

        self._vad = load_silero_vad(onnx=False)
        self._model = AutoModel.from_pretrained(
            self.settings.model, revision=self.settings.revision, trust_remote_code=True
        )

    def segments(self, wav: Path) -> list[tuple[float, float]]:
        import torch
        from silero_vad import get_speech_timestamps

        with wave.open(str(wav)) as audio:
            samples = torch.frombuffer(bytearray(audio.readframes(audio.getnframes())), dtype=torch.int16)
        found = get_speech_timestamps(
            samples.float() / 32768, self._vad, sampling_rate=RATE,
            max_speech_duration_s=CHUNK_SECONDS - 1, speech_pad_ms=200,
        )
        return [(part["start"] / RATE, part["end"] / RATE) for part in found]

    def transcribe(self, path: Path) -> tuple[str, int]:
        if self._model is None:
            self._load()
        with tempfile.TemporaryDirectory() as folder:
            wav = Path(folder) / "full.wav"
            seconds = to_wav(path, wav)
            texts = []
            for number, (start, end) in enumerate(group(self.segments(wav))):
                piece = Path(folder) / f"{number}.wav"
                cut(wav, start, end, piece)
                texts.append(str(self._model.transcribe(str(piece))).strip())
        return " ".join(filter(None, texts)), seconds
