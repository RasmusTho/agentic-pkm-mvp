"""Prove that the Product runtime works with the Builder packages absent (#7097).

CI pipes this file into the built Product image (``python - < scripts/product_image_probe.py``),
so it imports nothing from the repository except the runtime under test. It is not part of the image.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BUILDER_MODULES = (
    "app.builderops",
    "app.dispatcher",
    "app.ops.builderops_startup",
    "app.ops.devui_ckm_snapshot",
    "app.ops.devui_component_promotion",
    "app.ops.devui_vm102_runtime_receipts",
)
# The long-running Compose processes: worker, watcher and Heimdal capture (app.cli), API.
RUNTIME_MODULES = ("app.cli.outbox_worker", "app.cli", "app.runtime.health_probe", "app.main")
CLI_COMMANDS = (("watcher", "run"), ("heimdal", "capture-watch"), ("ask",))
START_TIMEOUT_SECONDS = 180.0


def check_builder_absent() -> None:
    present = [name for name in BUILDER_MODULES if importlib.util.find_spec(name) is not None]
    assert not present, f"Builder modules are present in the Product runtime: {present}"


def check_runtime_loads() -> None:
    for name in RUNTIME_MODULES:
        importlib.import_module(name)
    api = importlib.import_module("app.api.app")
    # app/api/app.py turns a router's ImportError into None and drops its routes silently.
    routers = {name: value for name, value in vars(api).items() if name.endswith("_router")}
    assert routers, "app.api.app exposes no routers"
    missing = sorted(name for name, value in routers.items() if value is None)
    assert not missing, f"Product routers failed to import: {missing}"

    from click.testing import CliRunner

    cli = importlib.import_module("app.cli").cli
    for command in CLI_COMMANDS:
        result = CliRunner().invoke(cli, [*command, "--help"])
        assert result.exit_code == 0, (command, result.output, result.exception)


def check_api_answers() -> None:
    """Start the API process the image runs after migrations and read its liveness."""

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with tempfile.TemporaryFile(mode="w+") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            env=os.environ.copy(),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + START_TIMEOUT_SECONDS
            while True:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
                        assert response.status == 200, response.status
                        return
                except (urllib.error.URLError, OSError) as exc:
                    if process.poll() is not None or time.monotonic() > deadline:
                        log.seek(0)
                        raise AssertionError(f"API did not answer /healthz: {exc}\n{log.read()[-4000:]}") from exc
                    time.sleep(0.5)
        finally:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main() -> None:
    check_builder_absent()
    check_runtime_loads()
    check_api_answers()
    print("product_without_builder_pass")


if __name__ == "__main__":
    main()
