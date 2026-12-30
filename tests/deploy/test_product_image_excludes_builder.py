"""The image workflow proves the built Product image runs without Builder code (#7097)."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/app-image-build.yml"


def test_image_workflow_runs_the_product_only_probe() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert "scripts/product_image_probe.py" in workflow[True]["pull_request"]["paths"]

    steps = workflow["jobs"]["build-app-image"]["steps"]
    step = next(item for item in steps if item.get("name") == "Prove the Product image runs without Builder code")
    # Runs for the pull request image and for the pushed main image, and can fail the job.
    assert "if" not in step
    assert "continue-on-error" not in step
    assert "steps.build-identity.outputs.image" in step["run"]
    assert "python - < scripts/product_image_probe.py" in step["run"]
