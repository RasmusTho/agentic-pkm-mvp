"""Voice models stay loaded between sentences and requests (#7192).

Loading the English model, and starting the Swedish command, for every sentence
made the Daily Briefing take longer than the UI waits. The voice packages are
replaced with small fakes, so these tests need neither the packages nor models.
"""

from __future__ import annotations

import dataclasses
import sys
import wave
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
import pytest

from app.tts import providers
from app.tts.config import TTSConfig
from app.tts.service import synthesize_tts

SWEDISH = "sv_SE-lisa-medium"


@pytest.fixture
def config(tmp_path: Path) -> TTSConfig:
    piper_dir = tmp_path / "models" / "piper" / SWEDISH
    kokoro_dir = tmp_path / "models" / "kokoro"
    piper_dir.mkdir(parents=True)
    kokoro_dir.mkdir(parents=True)
    (piper_dir / f"{SWEDISH}.onnx").write_bytes(b"model")
    (piper_dir / f"{SWEDISH}.onnx.json").write_text("{}", encoding="utf-8")
    (kokoro_dir / "kokoro-v1.0.int8.onnx").write_bytes(b"model")
    (kokoro_dir / "voices-v1.0.bin").write_bytes(b"voice")
    return TTSConfig(
        enabled=True,
        local_only=True,
        model_dir=tmp_path / "models",
        cache_dir=tmp_path / "cache",
        log_dir=tmp_path / "logs",
        cache_max_gb=2,
        cache_eviction="lru",
        max_concurrent_jobs=1,
        max_chars_per_request=4000,
        allow_browser_fallback=False,
        allow_cloud_fallback=False,
        piper_command=None,
        kokoro_command=None,
    )


@pytest.fixture
def voices(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Install fake voice packages and record every model load and sentence."""
    seen = SimpleNamespace(loaded=[], spoken=[], run_options=[])

    class RunOptions:
        def __init__(self) -> None:
            self.entries: dict[str, str] = {}

        def add_run_config_entry(self, key: str, value: str) -> None:
            self.entries[key] = value

    class InferenceSession:
        def __init__(self, model_path: str, options: Any, *, providers: list[str]) -> None:
            assert providers == ["CPUExecutionProvider"]
            seen.loaded.append(Path(model_path).name)

        def run(self, output_names: Any, input_feed: Any, run_options: Any = None) -> None:
            seen.run_options.append(run_options.entries)

    class Kokoro:
        @classmethod
        def from_session(cls, session: InferenceSession, voices_path: str) -> Kokoro:
            self = cls()
            self.session = session
            self.tokenizer = SimpleNamespace(phonemize=lambda text, lang: f"{lang}:{text}")
            return self

        def get_voice_style(self, name: str) -> str:
            return name

        def create(self, phonemes: str, *, voice: str, speed: float, is_phonemes: bool) -> tuple[Any, int]:
            assert is_phonemes
            self.session.run(None, {})
            seen.spoken.append((phonemes, voice, speed))
            return np.full(24, 0.5, dtype=np.float32), 24000

    class PiperVoice:
        def __init__(self, *, config: Any, session: InferenceSession) -> None:
            self.session = session

        def synthesize(self, text: str, settings: Any) -> Any:
            self.session.run(None, {})
            seen.spoken.append((text, settings.length_scale))
            yield SimpleNamespace(audio_int16_bytes=b"\x01\x00" * 22, sample_rate=22050)

    def install(name: str, **members: Any) -> None:
        module = ModuleType(name)
        module.__dict__.update(members)
        monkeypatch.setitem(sys.modules, name, module)

    install("onnxruntime", RunOptions=RunOptions, SessionOptions=SimpleNamespace, InferenceSession=InferenceSession)
    install("kokoro_onnx", Kokoro=Kokoro)
    install(
        "piper",
        PiperVoice=PiperVoice,
        PiperConfig=SimpleNamespace(from_dict=lambda settings: settings),
        SynthesisConfig=SimpleNamespace,
    )
    monkeypatch.setattr(providers.shutil, "which", lambda name: None)
    monkeypatch.setattr(providers, "_models", {})
    return seen


def test_english_model_is_loaded_once_and_reloaded_when_its_files_change(
    config: TTSConfig, voices: SimpleNamespace, tmp_path: Path
) -> None:
    voice = providers.resolve_voice(config, "en-US")
    for index, sentence in enumerate(("First.", "Second.", "Third.")):
        providers.synthesize_with_voice(sentence, voice, tmp_path / f"{index}.wav", rate=1.25)

    assert voices.loaded == ["kokoro-v1.0.int8.onnx"]
    assert voices.spoken == [
        ("en-us:First.", "bf_isabella", 1.25),
        ("en-us:Second.", "bf_isabella", 1.25),
        ("en-us:Third.", "bf_isabella", 1.25),
    ]
    with wave.open(str(tmp_path / "2.wav"), "rb") as wav:
        assert (wav.getframerate(), wav.getnframes()) == (24000, 24)

    voice.model_path.write_bytes(b"a newer model")
    providers.synthesize_with_voice("Fourth.", voice, tmp_path / "4.wav")

    assert voices.loaded == ["kokoro-v1.0.int8.onnx"] * 2


def test_swedish_voice_runs_in_process_with_one_loaded_model(
    config: TTSConfig, voices: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The package also installs a command; starting it would load the model again.
    monkeypatch.setattr(providers.shutil, "which", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setattr(providers.subprocess, "run", lambda *args, **kwargs: pytest.fail("command started"))
    voice = providers.resolve_voice(config, "sv-SE")
    assert voice.available

    providers.synthesize_with_voice("Hej på dig.\n\nVi ses.", voice, tmp_path / "1.wav", rate=2.0)
    providers.synthesize_with_voice("God kväll.", voice, tmp_path / "2.wav", rate=2.0)

    assert voices.loaded == [f"{SWEDISH}.onnx"]
    assert voices.spoken == [("Hej på dig.", 0.5), ("Vi ses.", 0.5), ("God kväll.", 0.5)]
    with wave.open(str(tmp_path / "1.wav"), "rb") as wav:
        assert (wav.getframerate(), wav.getnframes()) == (22050, 44)


def test_explicit_piper_command_is_still_used(
    config: TTSConfig, voices: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(providers.subprocess, "run", lambda command, **kwargs: commands.append(command))
    voice = providers.resolve_voice(dataclasses.replace(config, piper_command="/opt/piper"), "sv-SE")

    providers.synthesize_with_voice("Hej.", voice, tmp_path / "1.wav")

    assert [command[0] for command in commands] == ["/opt/piper"]
    assert voices.loaded == []


def test_both_models_stay_loaded_between_requests_and_release_working_memory(
    config: TTSConfig, voices: SimpleNamespace
) -> None:
    for text in ("Du har ett möte. Review the plan.", "Vi ses i kväll. Then rest."):
        assert synthesize_tts(text=text, config=config)["state"] == "generated"

    assert sorted(voices.loaded) == ["kokoro-v1.0.int8.onnx", f"{SWEDISH}.onnx"]
    assert voices.run_options == [{"memory.enable_memory_arena_shrinkage": "cpu:0"}] * 4
