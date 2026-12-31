"""Collected explicitly by the DSN guard tests under the connection spy only."""

import pytest

from app.stores.pg import pg_available


@pytest.mark.pg
@pytest.mark.skipif(not pg_available(), reason="Collection-time probe")
def test_import_time_probe() -> None:
    pass
