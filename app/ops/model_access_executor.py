"""Host-owned composition for the local model-access executor process."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path

from app.model_access.codex_executor_service import main as run_model_access_executor
from app.model_access.typesafe_acceptance_marker import (
    AcceptanceConsumer,
    consume_acceptance_once,
)
from app.ops.bws_secret_reader import BwsSecretReader
from app.ops.host_secret_bootstrap import (
    HostSecretBootstrapError,
    KeychainLookup,
    create_marr_typesafe_bws_reader,
    load_runtime_secret_values,
    resolve_host_secret_values,
    validate_secret_value,
)
from app.ops.host_secret_controller import HostSecretController


class ModelAccessHostSecretOperations:
    """Existing host secret and durable marker owners behind the model-access port."""

    def __init__(
        self,
        *,
        environment: Mapping[str, str] | None = None,
        bws_reader: BwsSecretReader | None = None,
        controller: HostSecretController | None = None,
        keychain_lookup: KeychainLookup | None = None,
        durable_directory: Callable[[Path], int] | None = None,
    ) -> None:
        self._environment = os.environ if environment is None else dict(environment)
        self._bws_reader = bws_reader
        self._controller = controller
        self._keychain_lookup = keychain_lookup
        self._durable_directory = (
            durable_directory
            if durable_directory is not None
            else HostSecretController._durable_directory
        )

    def resolve_typesafe_provider_key(self) -> str:
        reader = self._bws_reader
        if reader is None:
            if self._keychain_lookup is not None:
                reader = create_marr_typesafe_bws_reader(
                    environment=self._environment,
                    keychain_lookup=self._keychain_lookup,
                )
            else:
                reader = create_marr_typesafe_bws_reader(environment=self._environment)
        values = resolve_host_secret_values(
            channel="dev",
            consumer="marr-server-dev",
            provider="bws",
            bws_reader=reader,
            controller=self._controller,
        )
        api_key = values.get("typesafe.api-key", "")
        if not validate_secret_value("api-key", api_key):
            raise HostSecretBootstrapError("host secret provider unavailable")
        return api_key

    def consume_acceptance_once(
        self, consumer: AcceptanceConsumer, directory: Path | None
    ) -> bool:
        return consume_acceptance_once(
            consumer,
            directory,
            durable_directory=self._durable_directory,
        )


def main() -> None:
    """Compose the service from the bootstrap surface without exposing values in argv."""

    environment = os.environ
    run_model_access_executor(
        host_secret_operations=ModelAccessHostSecretOperations(environment=environment),
        runtime_secret_values=load_runtime_secret_values(environment),
    )


__all__ = ["ModelAccessHostSecretOperations", "main"]


if __name__ == "__main__":
    main()
