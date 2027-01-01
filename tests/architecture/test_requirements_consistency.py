from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version


REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT_REQUIREMENTS = REPO_ROOT / "requirements.txt"
APP_REQUIREMENTS = REPO_ROOT / "app" / "requirements.txt"
DOCKERFILE = REPO_ROOT / "Dockerfile"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI_SMOKE_WORKFLOW = WORKFLOWS / "ci-smoke.yaml"
SETTINGS_CI_WORKFLOW = WORKFLOWS / "settings-ci.yaml"
PY312_SMOKE = REPO_ROOT / "scripts" / "py312_smoke_test.sh"

PINNED_RUNTIME_PACKAGES = ("numpy", "langgraph")
REQUIREMENTS_REF_RE = re.compile(r"-r\s+(?P<path>['\"]?[^'\"\s\\]*requirements\.txt['\"]?)")


@dataclass(frozen=True)
class RequirementEntry:
    requirement: Requirement
    source: Path


@dataclass(frozen=True)
class InstallSource:
    owner: Path
    location: str
    requirements_ref: str


def _strip_comment(line: str) -> str:
    return line.split("#", 1)[0].strip()


def _parse_requirements(path: Path, seen: frozenset[Path] = frozenset()) -> dict[str, RequirementEntry]:
    path = path.resolve()
    if path in seen:
        raise AssertionError(f"Cyclic requirements include detected at {path}")
    if not path.exists():
        raise AssertionError(f"Missing requirements file: {path.relative_to(REPO_ROOT)}")

    entries: dict[str, RequirementEntry] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = _strip_comment(raw_line)
        if not line:
            continue
        if line.startswith(("-r ", "--requirement ")):
            include = line.split(maxsplit=1)[1]
            include_path = (path.parent / include).resolve()
            entries.update(_parse_requirements(include_path, seen | {path}))
            continue
        if line.startswith(("-", "git+", "http://", "https://")):
            continue

        requirement = Requirement(line)
        entries[canonicalize_name(requirement.name)] = RequirementEntry(
            requirement=requirement,
            source=path,
        )
    return entries


def _major_version(entry: RequirementEntry) -> int | None:
    exact_versions = [
        spec.version
        for spec in entry.requirement.specifier
        if spec.operator in {"==", "==="} and not spec.version.endswith(".*")
    ]
    versions = exact_versions or [
        spec.version
        for spec in entry.requirement.specifier
        if spec.operator in {">=", ">", "~="}
    ]
    if not versions:
        return None

    try:
        return max(Version(version).major for version in versions)
    except InvalidVersion as exc:
        raise AssertionError(
            f"Unable to parse version in {entry.source.relative_to(REPO_ROOT)}: "
            f"{entry.requirement}"
        ) from exc


def _relative(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _runtime_requirement_refs(command_text: str) -> list[str]:
    refs: list[str] = []
    for match in REQUIREMENTS_REF_RE.finditer(command_text):
        ref = match.group("path").strip("'\"")
        if PurePosixPath(ref).name == "dev-requirements.txt":
            continue
        refs.append(ref)
    return refs


def _workflow_run_blocks() -> list[tuple[Path, str, str]]:
    blocks: list[tuple[Path, str, str]] = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        jobs = data.get("jobs") or {}
        for job_name, job in jobs.items():
            for step_index, step in enumerate(job.get("steps") or []):
                run = step.get("run")
                if isinstance(run, str):
                    blocks.append((path, f"jobs.{job_name}.steps[{step_index}]", run))
    return blocks


def _load_workflow(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise AssertionError(f"Expected workflow mapping in {_relative(path)}")
    return data


def _install_sources() -> list[InstallSource]:
    sources = [
        InstallSource(DOCKERFILE, "Dockerfile", ref)
        for ref in _runtime_requirement_refs(DOCKERFILE.read_text(encoding="utf-8"))
    ]
    for path, location, run in _workflow_run_blocks():
        sources.extend(
            InstallSource(path, location, ref) for ref in _runtime_requirement_refs(run)
        )
    sources.extend(
        InstallSource(PY312_SMOKE, "script", ref)
        for ref in _runtime_requirement_refs(PY312_SMOKE.read_text(encoding="utf-8"))
    )
    return sources


def _manifest_for_ref(source: InstallSource) -> Path:
    ref = PurePosixPath(source.requirements_ref)
    if ref.is_absolute():
        raise AssertionError(
            f"Requirements install source must be repo-relative in {_relative(source.owner)} "
            f"{source.location}: {source.requirements_ref}"
        )
    return (REPO_ROOT / Path(ref.as_posix())).resolve()


def test_shared_pins_do_not_diverge() -> None:
    root_requirements = _parse_requirements(ROOT_REQUIREMENTS)
    app_requirements = _parse_requirements(APP_REQUIREMENTS)
    shared_names = sorted(set(root_requirements) & set(app_requirements))

    divergences: list[str] = []
    for name in shared_names:
        root_major = _major_version(root_requirements[name])
        app_major = _major_version(app_requirements[name])
        if root_major is None or app_major is None:
            continue
        if root_major != app_major:
            divergences.append(
                f"{name}: requirements.txt major {root_major} != "
                f"app/requirements.txt major {app_major}"
            )

    assert not divergences, "Shared requirement majors diverged:\n" + "\n".join(divergences)


def test_security_floors_hold_in_every_manifest() -> None:
    """Published advisories are fixed at these versions (#7164)."""
    floors = {
        "anyio": "4.14.2",
        # 2026.10.18 removed every emSign root; 2026.10.19 restored the unaffected ones.
        "certifi": "2026.10.19",
        "cryptography": "50.0.0",
        "langgraph-sdk": "0.4.4",
        "starlette": "1.3.1",
        "urllib3": "2.8.0",
    }
    runtime = _parse_requirements(ROOT_REQUIREMENTS)
    assert not floors.keys() - runtime.keys()

    for manifest in (
        ROOT_REQUIREMENTS,
        APP_REQUIREMENTS,
        REPO_ROOT / "requirements-builderops.txt",
        REPO_ROOT / "requirements-bws-deploy.txt",
    ):
        entries = _parse_requirements(manifest)
        # orjson has no fixed release. langsmith and langgraph-sdk use meteorjson instead.
        assert "orjson" not in entries, _relative(manifest)
        for name in floors.keys() & entries.keys():
            (pin,) = entries[name].requirement.specifier
            assert pin.operator == "==", f"{_relative(manifest)}: {name}"
            assert Version(pin.version) >= Version(floors[name]), f"{_relative(manifest)}: {name}"

    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = {
        canonicalize_name(requirement.name): requirement
        for requirement in map(Requirement, project["dependencies"])
    }
    assert "orjson" not in declared
    for name in floors.keys() & declared.keys():
        lowest = [spec.version for spec in declared[name].specifier if spec.operator in {">=", "=="}]
        assert lowest and Version(lowest[0]) >= Version(floors[name]), f"pyproject.toml: {name}"


def test_pyproject_and_requirements_are_consistent() -> None:
    """The standalone A2 sidecar owns its SDK dependency surface and lock."""
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    sidecar_pyproject = (REPO_ROOT / "mimer-mcp-sidecar" / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    sidecar = _parse_requirements(REPO_ROOT / "mimer-mcp-sidecar" / "requirements.txt")
    runtime = _parse_requirements(ROOT_REQUIREMENTS)
    assert "mcp" not in pyproject
    assert "mcp" in sidecar_pyproject
    assert "mimer-mcp" in sidecar_pyproject
    assert str(sidecar["mcp"].requirement.specifier) == "==1.30.0"
    assert str(sidecar["httpx"].requirement.specifier) == "==0.27.2"
    assert "mcp" not in runtime


def test_sidecar_dependencies_are_installed_by_ci_without_core_leak() -> None:
    workflow = _load_workflow(CI_SMOKE_WORKFLOW)
    unit_job = workflow["jobs"]["pr-unit-tests-not-pg"]
    steps = unit_job["steps"]
    selection_step = next(
        step
        for step in steps
        if step.get("name") == "Detect unit-test surface"
    )
    assert "mimer-mcp-sidecar/**" in selection_step["with"]["filters"]
    install_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Install standalone sidecar test dependencies"
    )
    selection_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Select subsystem-scoped pytest targets"
    )
    install_text = steps[install_index]["run"]

    # Selection is stdlib-only and can precede provisioning. Dependencies must
    # be installed before execution, including the collectability fitness target.
    execution_index = next(
        i for i, step in enumerate(steps)
        if step.get("name") == "Run scoped not-pg unit tests"
    )
    assert max(install_index, selection_index) < execution_index
    assert "pip install --requirement mimer-mcp-sidecar/requirements.txt" in install_text
    assert "pip install --no-deps --editable mimer-mcp-sidecar" in install_text
    assert "mcp" not in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "mcp" not in (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")


def test_docker_and_ci_install_same_numpy_major() -> None:
    sources = _install_sources()
    assert sources, "No Docker/CI requirements install sources found"

    docker_sources = [source for source in sources if source.owner == DOCKERFILE]
    ci_sources = [source for source in sources if source.owner != DOCKERFILE]
    assert docker_sources, "Dockerfile does not install a runtime requirements manifest"
    assert ci_sources, "No CI or smoke-test runtime requirements installs found"

    app_refs = [
        f"{_relative(source.owner)} {source.location}: {source.requirements_ref}"
        for source in ci_sources
        if source.requirements_ref == "app/requirements.txt"
    ]
    assert not app_refs, "CI/smoke jobs must install root requirements.txt directly:\n" + "\n".join(
        app_refs
    )

    docker_major_sets = {
        tuple(
            _major_version(_parse_requirements(_manifest_for_ref(source))[package])
            for package in PINNED_RUNTIME_PACKAGES
        )
        for source in docker_sources
    }
    assert len(docker_major_sets) == 1
    expected_majors = docker_major_sets.pop()

    mismatches: list[str] = []
    for source in ci_sources:
        manifest = _manifest_for_ref(source)
        requirements = _parse_requirements(manifest)
        actual_majors = tuple(
            _major_version(requirements[package]) for package in PINNED_RUNTIME_PACKAGES
        )
        if actual_majors != expected_majors:
            mismatches.append(
                f"{_relative(source.owner)} {source.location} installs "
                f"{source.requirements_ref} with {PINNED_RUNTIME_PACKAGES} majors "
                f"{actual_majors}, expected {expected_majors}"
            )

    assert not mismatches, "Docker and CI runtime dependency majors diverged:\n" + "\n".join(
        mismatches
    )


def test_controller_proof_producers_install_qualified_sdk_closure() -> None:
    qualified = _parse_requirements(REPO_ROOT / "requirements-bws-deploy.txt")
    packages = ("bitwarden-sdk", "python-dateutil", "six")
    # Native heavy acceptance executes the same strict deploy fixtures in this image.
    producers: dict[str, str] = {
        _relative(DOCKERFILE): DOCKERFILE.read_text(encoding="utf-8"),
    }
    for filename, job_name, execution_step in (
        ("ci-smoke.yaml", "pr-unit-tests-not-pg", "Run scoped not-pg unit tests"),
        ("integration-nightly.yaml", "full-suite", "Full test suite (memory, not pg)"),
        ("post-merge-heavy-tests.yml", "heavy-tests", "Run heavy not-pg tests"),
    ):
        steps = _load_workflow(WORKFLOWS / filename)["jobs"][job_name]["steps"]
        execution_index = next(
            index for index, step in enumerate(steps)
            if step.get("name") == execution_step
        )
        producers[f"{filename}:{job_name}"] = "\n".join(
            str(step.get("run", "")) for step in steps[:execution_index]
        )
    smoke_setup, execution, _ = PY312_SMOKE.read_text(encoding="utf-8").partition(" pytest ")
    assert execution, "Python 3.12 smoke must execute its controller proof suite"
    producers[_relative(PY312_SMOKE)] = smoke_setup

    for producer, commands in producers.items():
        installed: dict[str, RequirementEntry] = {}
        for match in REQUIREMENTS_REF_RE.finditer(commands):
            manifest = REPO_ROOT / match.group("path").strip("'\"")
            installed.update(_parse_requirements(manifest))
        for package in packages:
            assert package in installed, f"{producer} does not provision {package}"
            assert installed[package].requirement.specifier == qualified[package].requirement.specifier, (
                f"{producer} does not preserve the qualified controller pin: {package}"
            )


def test_settings_ci_runtime_lock_runs_on_ci_python_line() -> None:
    workflow = _load_workflow(SETTINGS_CI_WORKFLOW)
    settings_job = workflow["jobs"]["settings"]
    setup_steps = [
        step
        for step in settings_job["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert len(setup_steps) == 1, "settings-ci must declare one Python runtime"
    assert setup_steps[0]["with"]["python-version"] == "3.12"

    install_steps = [
        step
        for step in settings_job["steps"]
        if "pip install -r requirements.txt" in str(step.get("run", ""))
    ]
    assert install_steps, "settings-ci must install the canonical root requirements.txt"
