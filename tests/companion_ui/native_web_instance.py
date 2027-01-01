"""Register the disposable native web vault with its own instance state.

A deployed channel reaches its Product with a registered vault, a recorded local
operator and a write binding; without them a served page never receives write
permission and refuses every capture. This drives the same production producers
as the served-capture test, wholly inside the operation's scratch directory.
"""
from __future__ import annotations

from pathlib import Path


def register_instance(vault: Path, state: Path, *, channel: str) -> dict[str, str]:
    from app.instance.local_operator_principal import AuthPosture
    from app.instance.runtime import open_default_vault_service
    from app.instance.settings_rebind import _install_dormant_settings_rebind
    from tests._mvr03_principal_harness import run_principal_cutover
    from tests._mvr_default_vault_harness import activate, new_runtime
    from tests.helpers.instance_storage_capability import STORAGE_MUTATION_CAPABILITY

    state.mkdir(mode=0o700)
    runtime = new_runtime(state, channel=channel)
    binding = runtime.bootstrap_env_binding(vault_root=vault, watcher_vault_path=vault)
    activate(runtime, binding, state)
    open_default_vault_service(runtime.registry.path).set(binding.vault_binding_id)
    run_principal_cutover(runtime, channel_id=channel, posture=AuthPosture(
        configured_credentials=0, credential=None, loopback_listener_proven=True,
        companion_proxy_configured=False,
    ))
    _install_dormant_settings_rebind(runtime.registry, binding_id=binding.vault_binding_id,
                                     _capability=STORAGE_MUTATION_CAPABILITY)
    return {'INSTANCE_VAULT_REGISTRY_PATH': str(runtime.registry.path),
            'INSTANCE_OWNERSHIP_ROOT': str(runtime.ledger.root)}
