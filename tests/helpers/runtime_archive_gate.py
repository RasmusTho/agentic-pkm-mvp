"""Value-free fake-host producer for the HAR-03 production startup gate."""

from __future__ import annotations

from pathlib import Path
import stat
import sys


def configure_ready_archive_gate(
    env: dict[str, str],
    tmp_path: Path,
    *,
    delegate_python: str | None = None,
) -> Path:
    """Make one production-launcher fixture prove the archive gate ran first."""
    marker_path = tmp_path / "archive-gate-ready"
    python_path = tmp_path / "archive-gate-python"
    python_path.write_text(
        """#!{python}
from __future__ import annotations

import os
from pathlib import Path
import sys

arguments = sys.argv[1:]
if (
    len(arguments) == 7
    and arguments[:6]
    == [
        "-m",
        "app.ops.heimdal_cold_volume",
        "require-ready",
        "--channel",
        "prod",
        "--config-root",
    ]
    and Path(arguments[6]).is_absolute()
):
    marker = Path(os.environ["HAR03_ARCHIVE_GATE_FIXTURE_PATH"])
    marker.write_text("ready\\n", encoding="utf-8")
    progress = os.environ.get("STARTUP_HARNESS_PROGRESS_PATH")
    if progress:
        with Path(progress).open("a", encoding="utf-8") as handle:
            handle.write("archive-gate-ready\\n")
    raise SystemExit(0)

os.execv({delegate!r}, [{delegate!r}, *sys.argv[1:]])
""".format(python=sys.executable, delegate=delegate_python or sys.executable),
        encoding="utf-8",
    )
    python_path.chmod(python_path.stat().st_mode | stat.S_IXUSR)
    env.update(
        {
            "HAR03_ARCHIVE_GATE_FIXTURE_PATH": str(marker_path),
            "HEIMDAL_ARCHIVE_METADATA_FILE": str(tmp_path / "archive-metadata.json"),
            "PYTHON": str(python_path),
        }
    )
    return marker_path


def assert_archive_gate_preceded_host_mutation(
    marker_path: Path,
    progress_path: Path,
) -> None:
    """Prove the fake ready decision preceded every recorded Docker mutation."""
    assert marker_path.read_text(encoding="utf-8") == "ready\n"
    events = progress_path.read_text(encoding="utf-8").splitlines()
    gate_index = events.index("archive-gate-ready")
    docker_indexes = [index for index, event in enumerate(events) if event.startswith("docker ")]
    assert docker_indexes
    assert gate_index < min(docker_indexes)
