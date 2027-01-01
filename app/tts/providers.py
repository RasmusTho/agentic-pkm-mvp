from __future__ import annotations

import json
import shutil
import subprocess
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.tts.config import TTSConfig

# One loaded voice model per provider, kept for the life of the process. Loading
# a model takes a large part of the time that one sentence needs.
_models_lock = threading.Lock()
_models: dict[str, tuple[tuple[tuple[str, int, int], ...], Any]] = {}
# The English phonemizer and its voice archive are not safe to use concurrently.
_kokoro_text_lock = threading.Lock()


@dataclass(frozen=True)
class TTSVoice:
    provider: str
    language: str
    voice_id: str
    model_path: Path
    config_path: Path | None = None
    voice_path: Path | None = None
    command: str | None = None
    available: bool = False
    unavailable_reason: str | None = None


def _command(configured: str | None, fallback: str) -> str | None:
    if configured:
        return configured
    return shutil.which(fallback)


def _kokoro_python_available() -> bool:
    try:
        import kokoro_onnx  # noqa: F401
        import numpy  # noqa: F401
    except Exception:
        return False
    return True


def _piper_python_available() -> bool:
    try:
        import piper  # noqa: F401
    except Exception:
        return False
    return True


def _reuse_model(provider: str, files: tuple[Path, ...], load: Callable[[], Any]) -> Any:
    """Return the loaded model, and load it again only when its files change."""
    version = tuple((str(path), stat.st_mtime_ns, stat.st_size) for path in files for stat in (path.stat(),))
    with _models_lock:
        loaded = _models.get(provider)
        if loaded is None or loaded[0] != version:
            loaded = (version, load())
            _models[provider] = loaded
        return loaded[1]


def _model_session(model_path: Path) -> Any:
    """Open a voice model that gives back its working memory after every sentence.

    The models stay loaded, and sentences differ in length. With the default
    settings the runtime keeps the memory of the longest sentence of each model.
    """
    import onnxruntime

    release_memory = onnxruntime.RunOptions()
    release_memory.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")

    class _Session(onnxruntime.InferenceSession):  # type: ignore[misc]
        def run(self, output_names: Any, input_feed: Any, run_options: Any = None) -> Any:
            return super().run(output_names, input_feed, run_options or release_memory)

    options = onnxruntime.SessionOptions()
    options.enable_mem_pattern = False
    return _Session(str(model_path), options, providers=["CPUExecutionProvider"])


def resolve_voice(config: TTSConfig, language: str) -> TTSVoice:
    if language == "sv-SE":
        # Starting the command loads the model for every sentence, so it is used
        # only when it is configured or when the package is not installed.
        in_process = config.piper_command is None and _piper_python_available()
        command = None if in_process else _command(config.piper_command, "piper")
        voice_id = config.sv_voice
        model_path = config.model_dir / "piper" / voice_id / f"{voice_id}.onnx"
        config_path = model_path.with_suffix(model_path.suffix + ".json")
        missing: list[str] = []
        if command is None and not in_process:
            missing.append("piper command or piper package")
        if not model_path.exists():
            missing.append(str(model_path))
        if not config_path.exists():
            missing.append(str(config_path))
        return TTSVoice(
            provider="piper",
            language="sv-SE",
            voice_id=voice_id,
            model_path=model_path,
            config_path=config_path,
            command=command,
            available=not missing,
            unavailable_reason=", ".join(missing) if missing else None,
        )

    voice_id = config.en_gb_voice if language == "en-GB" else config.en_us_voice
    command = _command(config.kokoro_command, "kokoro")
    model_path = config.model_dir / "kokoro" / "kokoro-v1.0.int8.onnx"
    voice_path = config.model_dir / "kokoro" / "voices-v1.0.bin"
    missing = []
    if command is None and not _kokoro_python_available():
        missing.append("kokoro command or kokoro_onnx package")
    if not model_path.exists():
        missing.append(str(model_path))
    if not voice_path.exists():
        missing.append(str(voice_path))
    return TTSVoice(
        provider="kokoro",
        language=language,
        voice_id=voice_id,
        model_path=model_path,
        voice_path=voice_path,
        command=command,
        available=not missing,
        unavailable_reason=", ".join(missing) if missing else None,
    )


def synthesize_with_voice(
    text: str,
    voice: TTSVoice,
    output_path: Path,
    *,
    rate: float = 1.0,
) -> None:
    if not voice.available:
        raise RuntimeError(voice.unavailable_reason or "tts provider unavailable")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if voice.provider == "piper":
        if voice.command is None:
            _synthesize_with_piper(text, voice, output_path, rate=rate)
            return
        subprocess.run(
            [
                voice.command,
                "--model",
                str(voice.model_path),
                "--length_scale",
                str(1 / rate),
                "--output_file",
                str(output_path),
            ],
            input=text,
            text=True,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return
    if voice.provider == "kokoro":
        if voice.command is not None:
            subprocess.run(
                [
                    voice.command,
                    "--model",
                    str(voice.model_path),
                    "--voice",
                    str(voice.voice_path),
                    "--output",
                    str(output_path),
                    "--speed",
                    str(rate),
                    "--text",
                    text,
                    "--lang",
                    voice.language.lower(),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            return
        _synthesize_with_kokoro_onnx(text, voice, output_path, rate=rate)
        return
    raise RuntimeError(f"unsupported tts provider: {voice.provider}")


def _synthesize_with_piper(
    text: str,
    voice: TTSVoice,
    output_path: Path,
    *,
    rate: float = 1.0,
) -> None:
    from piper import PiperConfig, PiperVoice, SynthesisConfig

    config_path = voice.config_path
    if config_path is None:
        raise RuntimeError("piper voice config path unavailable")

    def load() -> Any:
        settings = json.loads(config_path.read_text(encoding="utf-8"))
        return PiperVoice(config=PiperConfig.from_dict(settings), session=_model_session(voice.model_path))

    piper = _reuse_model("piper", (voice.model_path, config_path), load)
    speed = SynthesisConfig(length_scale=1 / rate)
    # Like the command, read one line at a time.
    chunks = [
        chunk
        for line in text.splitlines()
        if line.strip()
        for chunk in piper.synthesize(line.strip(), speed)
    ]
    if not chunks:
        raise RuntimeError("piper produced no audio")
    _write_wav(output_path, b"".join(chunk.audio_int16_bytes for chunk in chunks), chunks[0].sample_rate)


def _synthesize_with_kokoro_onnx(
    text: str,
    voice: TTSVoice,
    output_path: Path,
    *,
    rate: float = 1.0,
) -> None:
    import numpy as np
    from kokoro_onnx import Kokoro

    voice_path = voice.voice_path
    if voice_path is None:
        raise RuntimeError("kokoro voices path unavailable")
    lang = "en-gb" if voice.language == "en-GB" else "en-us"
    kokoro = _reuse_model(
        "kokoro",
        (voice.model_path, voice_path),
        lambda: Kokoro.from_session(_model_session(voice.model_path), str(voice_path)),
    )
    with _kokoro_text_lock:
        phonemes = kokoro.tokenizer.phonemize(text, lang)
        style = kokoro.get_voice_style(voice.voice_id)
    audio, sample_rate = kokoro.create(phonemes, voice=style, speed=rate, is_phonemes=True)
    samples = np.clip(audio, -1.0, 1.0)
    _write_wav(output_path, (samples * 32767).astype(np.int16).tobytes(), int(sample_rate))


def _write_wav(output_path: Path, pcm: bytes, sample_rate: int) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
