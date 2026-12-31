"""Fixture-only coverage for the single-binding test-channel bootstrap."""

from pathlib import Path

import pytest

from app.instance.instance_state import InstanceStateLayout
from app.instance.runtime import InstanceRegistryRuntime
from app.ops.channel_preflight import (
    ChannelPreflightError,
    channel_env_preflight,
    raise_if_blocking,
)
from app.ops.test_channel_bootstrap import bootstrap_test_channel
from app.vault.promotion_preflight import vault_settings_preflight


def test_test_channel_keeps_deterministic_single_vault_preflight(tmp_path: Path) -> None:
    result = bootstrap_test_channel(repo_root=tmp_path, environ={})
    assert result.ok
    assert bootstrap_test_channel(repo_root=tmp_path, environ={}).vault_root == result.vault_root
    root = tmp_path / "vault-test"
    assert result.vault_root == str(root.resolve())

    assert not vault_settings_preflight(root).blocking
    other = tmp_path / "other"
    other.mkdir()
    assert vault_settings_preflight(other).blocking

    runtime = InstanceRegistryRuntime.for_paths(
        InstanceStateLayout.for_channel(tmp_path / "instance-state", "test"),
        tmp_path / "host-global",
    )
    first = runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    second = runtime.bootstrap_env_binding(vault_root=root, watcher_vault_path=root)
    snapshot = runtime.registry.load()
    assert first.vault_binding_id == second.vault_binding_id
    assert set(snapshot.registrations) == {first.vault_binding_id}
    assert Path(snapshot.registrations[first.vault_binding_id].path) == root.resolve()
    assert snapshot.default_vault_binding_id is None

    # The real channel preflight refuses a mismatched selector before a caller
    # can use it as a different runtime binding.
    inconsistent = {**result.env, "VAULT_ROOT_TEST": str(tmp_path / "other")}
    refusal = channel_env_preflight(inconsistent, channel="test", context="host")
    with pytest.raises(ChannelPreflightError):
        raise_if_blocking(refusal)
    assert "VAULT_ROOT_TEST" in refusal.offending_vars
    assert set(runtime.registry.load().registrations) == {first.vault_binding_id}
