"""Promotion-test UI check (#6856): the companion UI live smoke under the smoke health rule.

It repeats the assertions of tests/companion_ui/test_companion_ui_live_smoke.py against
the isolated stack, except that operator health passes when only the owner-approved
named dependencies fail (app/release_channels/promotion_test_inputs.py). Run it with a
Python that has Playwright and Chromium, with the candidate source on PYTHONPATH.

Usage: python ui_check.py <ui-base-url> <expected-sha>
Exit 0 on pass, 1 on fail. Prints one JSON line.
"""

from __future__ import annotations

import json
import sys
import time
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright

from app.release_channels.promotion_test_inputs import health_failures

CHANNEL = "dev"
# The live smoke's own error states (tests/companion_ui/test_companion_ui_live_smoke.py).
ERROR_TESTIDS = (
    "workspace-error-state",
    "workspace-wrong-device-state",
    "workspace-vault-unreachable-state",
)
HEALTH_WAIT_SECONDS = 120


def check(base: str, expected_sha: str) -> list[str]:
    base = base if base.endswith("/") else base + "/"
    problems: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            deadline = time.monotonic() + HEALTH_WAIT_SECONDS
            payload: object = None
            while True:
                response = page.request.get(urljoin(base, "api/operator/health"))
                if response.status == 200:
                    payload = response.json()
                    if not health_failures(payload)[0]:
                        break
                if time.monotonic() > deadline:
                    break
                time.sleep(3)
            unexpected, _ = health_failures(payload)
            problems += [f"operator health: {name}" for name in unexpected]
            if isinstance(payload, dict) and str(payload.get("environment", "")).lower() != CHANNEL:
                problems.append(f"operator health environment {payload.get('environment')!r}")

            response = page.goto(base, wait_until="domcontentloaded", timeout=60_000)
            if response is None or not response.ok:
                problems.append(f"gateway root HTTP {getattr(response, 'status', 'n/a')}")
            for name, expected in (("pkm-runtime-channel", CHANNEL),
                                   ("pkm-runtime-git-sha", expected_sha)):
                marker = page.locator(f'meta[name="{name}"]')
                actual = (marker.get_attribute("content") or "").strip().lower() if marker.count() == 1 else None
                if actual != expected:
                    problems.append(f"{name} {actual!r}")
            for testid in (*ERROR_TESTIDS, "workspace-entry-retry"):
                if page.locator(f'[data-testid="{testid}"]').count():
                    problems.append(f"error state rendered: {testid}")
            title = page.title() or ""
            if "Workspace Orientation" not in title and "Real-Note Workspace" not in title:
                problems.append(f"unexpected page title {title!r}")
        finally:
            browser.close()
    return problems


def main() -> int:
    base, expected_sha = sys.argv[1], sys.argv[2].strip().lower()
    problems = check(base, expected_sha)
    print(json.dumps({"ok": not problems, "problems": problems}))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
