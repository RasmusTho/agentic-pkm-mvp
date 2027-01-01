"""The Ollama sidecar runs one verified release, and that release serves our adapter."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from uuid import uuid4

import httpx
import pytest

from app.model_access.ollama_http import OllamaHttpAdapter


REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMPOSE = REPO_ROOT / "docker-compose.yaml"
PINNED_IMAGE = re.compile(r"ollama/ollama:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}")
EMBEDDING_MODEL = "nomic-embed-text:latest"
EMBEDDING_DIMENSION = 768
# Opt in with a disposable Docker daemon; the image and the model are several GB.
LIVE_PROOF = "PKM_OLLAMA_IMAGE_PROOF"
CHANNEL_PORTS = {"dev": [("11434", 11434)], "test": [("11435", 11434)], "prod": []}

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None, reason="docker executable not found on PATH"
)


def _render_ollama(tmp_path: Path, channel: str, *extra: Path) -> tuple[dict, dict]:
    """Render one channel without contacting a daemon; return the service and its volumes."""
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["INSTANCE_OWNERSHIP_HOST_STATE_DIR"] = str(tmp_path / "instance-ownership")
    files = [BASE_COMPOSE, REPO_ROOT / f"docker-compose.{channel}.yml", *extra]
    command = ["docker", "compose", "-p", f"pkm-{channel}-ollama-contract"]
    for path in files:
        command += ["-f", str(path)]
    rendered = subprocess.run(
        [*command, "config", "--format", "json"],
        cwd=REPO_ROOT, env=env, check=True, capture_output=True, text=True,
    )
    compose = json.loads(rendered.stdout)
    return compose["services"]["ollama"], compose["volumes"]


def _ports(service: dict) -> list[tuple[str, int]]:
    return [(str(port["published"]), port["target"]) for port in service.get("ports", [])]


@pytest.mark.parametrize("channel", ["dev", "test", "prod"])
def test_channel_overlays_preserve_pinned_ollama_service(tmp_path: Path, channel: str) -> None:
    service, volumes = _render_ollama(tmp_path, channel)

    assert PINNED_IMAGE.fullmatch(service["image"]), service["image"]
    assert service["healthcheck"] == {
        "test": ["CMD-SHELL", "ollama list || exit 1"],
        "interval": "10s", "timeout": "3s", "retries": 3, "start_period": "15s",
    }
    assert [(mount["type"], mount["source"], mount["target"]) for mount in service["volumes"]] == [
        ("volume", "ollama", "/root/.ollama")
    ]
    assert volumes["ollama"]["name"] == f"pkm-{channel}-ollama-contract_ollama"
    assert _ports(service) == CHANNEL_PORTS[channel]
    assert service["environment"] == {"OLLAMA_HOST": "0.0.0.0:11434"}
    assert service["restart"] == "unless-stopped"

    # Restoring another digest changes the image alone: the model cache stays attached.
    other = f"ollama/ollama:0.0.1@sha256:{'a' * 64}"
    override = tmp_path / "restore.yml"
    override.write_text(f"services:\n  ollama:\n    image: {other}\n", encoding="utf-8")
    restored, restored_volumes = _render_ollama(tmp_path, channel, override)
    assert restored == {**service, "image": other}
    assert restored_volumes == volumes


@pytest.mark.parametrize(
    "image",
    [
        "ollama/ollama", "ollama/ollama:latest", "ollama/ollama:0.40.26",
        f"ollama/ollama:latest@sha256:{'a' * 64}", f"ollama/ollama@sha256:{'a' * 64}",
        f"ollama/ollama:0.40.26-rc1@sha256:{'a' * 64}",
    ],
)
def test_floating_ollama_references_are_rejected(image: str) -> None:
    assert PINNED_IMAGE.fullmatch(image) is None


def _docker(*arguments: str, timeout: float = 120) -> str:
    result = subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, timeout=timeout,
    )
    assert result.returncode == 0, f"docker {arguments[0]} failed: {result.stderr[-400:]}"
    return result.stdout.strip()


@pytest.mark.alpha_llm
@pytest.mark.skipif(
    os.environ.get(LIVE_PROOF) != "1", reason=f"set {LIVE_PROOF}=1 with a disposable Docker daemon"
)
def test_isolated_pinned_ollama_serves_declared_embedding(tmp_path: Path) -> None:
    service, _ = _render_ollama(tmp_path, "dev")
    image = service["image"]
    pinned = PINNED_IMAGE.fullmatch(image)
    assert pinned is not None
    health = service["healthcheck"]["test"]
    assert health[0] == "CMD-SHELL"
    name = f"ollama-image-proof-{uuid4().hex[:12]}"
    # Loopback only, a random port, and an anonymous volume that is removed with the container.
    _docker(
        "run", "--detach", "--name", name, "--publish", "127.0.0.1::11434",
        "--env", "OLLAMA_HOST=0.0.0.0:11434", "--volume", "/root/.ollama", image, timeout=1800,
    )
    try:
        port = _docker("port", name, "11434/tcp").rsplit(":", 1)[1]
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        while True:
            try:
                version = httpx.get(f"{base_url}/api/version", timeout=3, trust_env=False).json()
                break
            except (httpx.HTTPError, ValueError):
                assert time.monotonic() < deadline, "the pinned server did not answer"
                time.sleep(1)
        assert version["version"] == pinned[1]
        _docker("exec", name, "/bin/sh", "-c", health[1])
        _docker("exec", name, "ollama", "pull", EMBEDDING_MODEL, timeout=1800)

        adapter = OllamaHttpAdapter(base_url=base_url)
        try:
            adapter.preflight_embedding(model=EMBEDDING_MODEL)
            vector = adapter.embed(
                model=EMBEDDING_MODEL, input_text="synthetic image qualification text",
                dimensions=EMBEDDING_DIMENSION,
            )
        finally:
            adapter.close()
        assert len(vector) == EMBEDDING_DIMENSION
        assert all(math.isfinite(value) for value in vector) and any(vector)

        tags = httpx.get(f"{base_url}/api/tags", timeout=10, trust_env=False).json()
        model = next(item for item in tags["models"] if item["name"] == EMBEDDING_MODEL)
        print(json.dumps({
            "image": image,
            "platform": _docker("image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image),
            "server_version": version["version"], "health": "pass",
            "model": EMBEDDING_MODEL, "model_digest": model["digest"],
            "dimension": len(vector), "finite": True,
        }, sort_keys=True))
    finally:
        _docker("rm", "--force", "--volumes", name)
