"""Keep a long-running process up inside its container.

The worker ends itself on some failures and expects to be started again. The
managed channels disable Docker's own restart, because only the managed
lifecycle may start a container, so the restart happens here instead.
"""

from __future__ import annotations

import gc
import logging
import os
import signal
import sys
import time
import traceback
from contextlib import suppress
from types import FrameType
from typing import Callable, NoReturn

logger = logging.getLogger(__name__)

ENABLE_ENV = "PROCESS_RESTART_ENABLED"
FIRST_DELAY_SECONDS = 1.0
MAX_DELAY_SECONDS = 60.0
HEALTHY_RUN_SECONDS = 300.0
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def enabled() -> bool:
    return os.getenv(ENABLE_ENV, "").strip() == "1"


def _run_child(target: Callable[[], None]) -> NoReturn:
    code = 1
    try:
        target()
        code = 0
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
    except BaseException:
        traceback.print_exc()
    finally:
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
        # The parent's cleanup handlers are not the child's to run.
        os._exit(code)


def run_with_restart(
    name: str,
    target: Callable[[], None],
    *,
    first_delay: float = FIRST_DELAY_SECONDS,
    max_delay: float = MAX_DELAY_SECONDS,
    healthy_run: float = HEALTHY_RUN_SECONDS,
) -> None:
    """Run ``target`` in a child process and start it again if it fails.

    Returns when the child ends cleanly. Raises SystemExit after a stop signal,
    with the code the process had without a parent (128 + signal).
    """
    child: int | None = None
    stopping: int | None = None

    def stop(signum: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = signum
        if child is not None:
            # It may have ended on its own just before the signal.
            with suppress(ProcessLookupError):
                os.kill(child, signum)

    previous = {item: signal.signal(item, stop) for item in _STOP_SIGNALS}
    delay = first_delay
    try:
        while stopping is None:
            started = time.monotonic()
            # Hold stop signals across the fork so none can fall between the
            # two processes. One that came just before is seen here; a later
            # one is delivered once the child is known.
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGNALS)
            if stopping is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                break
            # Keep the child's collector from copying the shared pages.
            gc.freeze()
            pid = os.fork()
            if pid == 0:
                for item, handler in previous.items():
                    signal.signal(item, handler)
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                _run_child(target)
            child = pid
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            _, status = os.waitpid(pid, 0)
            child = None
            code = os.waitstatus_to_exitcode(status)
            if stopping is not None:
                break
            if code == 0:
                return
            if time.monotonic() - started >= healthy_run:
                delay = first_delay
            logger.error(
                "%s ended unexpectedly (exit code %s); starting it again in %.0f s", name, code, delay
            )
            deadline = time.monotonic() + delay
            while stopping is None and (left := deadline - time.monotonic()) > 0:
                # Python resumes an interrupted sleep, so wait in short steps.
                time.sleep(min(left, 0.25))
            delay = min(delay * 2, max_delay)
    finally:
        for item, handler in previous.items():
            signal.signal(item, handler)
    raise SystemExit(128 + (stopping or 0))
