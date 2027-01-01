"""Context window for local Ollama chat requests.

Ollama cuts the start of a prompt that exceeds its default window without saying so. Every chat
request therefore states its window and asks the server to refuse a prompt that does not fit.
"""

from __future__ import annotations

from typing import Any

# Few fixed sizes: the server reloads the model each time the window changes.
CONTEXT_WINDOWS = (8192, 16384)
# Measured on llama3.1: Swedish text takes about 2.7 characters per token.
_CHARS_PER_TOKEN = 2.5
_DEFAULT_OUTPUT_TOKENS = 1024


def candidate_windows(messages: list[dict[str, Any]], max_output_tokens: int | None) -> tuple[int, ...]:
    """Return the windows to try in order; the largest is always tried."""
    characters = sum(len(str(message.get("content") or "")) for message in messages)
    output = _DEFAULT_OUTPUT_TOKENS if max_output_tokens is None else max_output_tokens
    needed = characters / _CHARS_PER_TOKEN + output
    return tuple(size for size in CONTEXT_WINDOWS[:-1] if size >= needed) + CONTEXT_WINDOWS[-1:]


def is_window_refusal(status: int, body: bytes) -> bool:
    """Tell a prompt that does not fit from any other rejected request."""
    return status == 400 and b"exceeds the context length" in body


__all__ = ["CONTEXT_WINDOWS", "candidate_windows", "is_window_refusal"]
