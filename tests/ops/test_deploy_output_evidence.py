"""Redacted, bounded deploy output evidence (#6878)."""

from __future__ import annotations

import pytest

from app.ops import deploy_output_evidence as evidence


@pytest.mark.parametrize("line,secret", [
    ("POSTGRES_PASSWORD=hunter2-canary", "hunter2-canary"),
    ("export DB_DSN='postgresql://app:pw-canary@db:5432/app'", "pw-canary"),
    ("connecting to postgresql://app:pw-canary@db:5432/app", "pw-canary"),
    ("fetch https://user:pw-canary@example.invalid/x", "pw-canary"),
    ('{"api_key": "key-canary-123"}', "key-canary-123"),
    ("Authorization: Bearer abcdefghijklmnop-canary", "abcdefghijklmnop-canary"),
    ("token ghp_" + "A" * 30, "ghp_" + "A" * 30),
    ("opaque " + "Zm9vYmFy" * 6 + "==", "Zm9vYmFy" * 6),
    ("--password=pw-canary", "pw-canary"),
    ("HEIMDAL_RAW_STORE_KEY: " + "3f" * 32, "3f" * 32),
    ('{"raw_store_key": "abc-canary"}', "abc-canary"),
    ("bare " + "ab" * 32, "ab" * 32),
    ("{'password': 'pw-canary'}", "pw-canary"),
    ("{'db_password': \"pw-canary\"}", "pw-canary"),
    ('{"password": "pw\\"esc-canary"}', "esc-canary"),
    ("PASSWORD='pw\\'esc-canary'", "esc-canary"),
    ("TOKEN=\"tok\\\" esc-canary\"", "esc-canary"),
    ("+ DB_PASSWORD='hunt'\\''er2-canary'", "er2-canary"),
    ("password = hunter2-canary", "hunter2-canary"),
    ("token => abc-canary", "abc-canary"),
])
def test_private_values_are_redacted(line: str, secret: str) -> None:
    redacted = evidence.redact_line(line)
    assert secret not in redacted
    assert evidence.REDACTED in redacted


@pytest.mark.parametrize("line", [
    "YGGDRASIL_DEPLOY_FAILURE_STAGE=instance_prepare",
    "governed compose output blocked: command=ps output=invalid",
    "native deployment failure: stage=health class=command_failed",
    "rollback to previous pin " + "a" * 40,
    "image ghcr.io/x/pkm-app@sha256:" + "b" * 64,
    "health gate failed (status 1); attempting rollback to previous pin",
])
def test_diagnostic_codes_and_identities_are_kept(line: str) -> None:
    assert evidence.redact_line(line) == line


def test_tail_is_bounded_and_keeps_the_last_lines() -> None:
    stderr = "\n".join(f"line {index} " + "x" * 300 for index in range(1000))
    tail = evidence.redacted_tail(stderr)
    assert 0 < len(tail) <= evidence.MAX_LINES
    assert sum(len(line) + 1 for line in tail) <= evidence.MAX_TOTAL_CHARS
    assert all(len(line) <= evidence.MAX_LINE_CHARS + 3 for line in tail)
    assert tail[-1].startswith("line 999 ")
    assert evidence.redact_line("bell\x07 \x1b[31mred") == "bell? ?[31mred"
