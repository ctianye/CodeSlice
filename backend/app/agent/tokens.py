"""Cheap token estimates for context budgeting and the usage meter.

Exact counts from the provider always win; these estimates only fill the gap
before a response arrives (or when a gateway streams no usage at all). The
heuristic is deliberately conservative for Chinese and code: a CJK character is
about one token, while ASCII/code runs about four characters per token.
"""

from __future__ import annotations

import contextlib
import json
import math
from typing import Any

MESSAGE_OVERHEAD = 4
SAFETY_MARGIN = 1024


def _is_wide(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF  # CJK extension A
        or 0x4E00 <= code <= 0x9FFF  # CJK unified ideographs
        or 0x3000 <= code <= 0x303F  # CJK punctuation
        or 0x3040 <= code <= 0x30FF  # kana
        or 0xAC00 <= code <= 0xD7AF  # hangul
        or 0xF900 <= code <= 0xFAFF  # CJK compatibility
        or 0xFF00 <= code <= 0xFFEF  # full-width forms
    )


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    wide = sum(1 for ch in text if _is_wide(ch))
    rest = len(text) - wide
    return wide + math.ceil(rest / 4)


def _content_text(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def estimate_message_tokens(message: Any) -> int:
    total = MESSAGE_OVERHEAD + estimate_text_tokens(_content_text(message))
    for call in getattr(message, "tool_calls", []) or []:
        try:
            total += estimate_text_tokens(json.dumps(call.get("args") or {}, ensure_ascii=False))
        except (TypeError, ValueError):  # pragma: no cover - args are plain JSON
            continue
    return total


def estimate_messages_tokens(messages: list[Any]) -> int:
    return sum(estimate_message_tokens(message) for message in messages)


def estimate_tool_tokens(tools: list[Any]) -> int:
    """Rough size of the tool schemas bound to every request."""
    total = 0
    for tool in tools:
        parts = [str(getattr(tool, "name", "")), str(getattr(tool, "description", ""))]
        schema = getattr(tool, "args_schema", None)
        dump = getattr(schema, "model_json_schema", None)
        if callable(dump):
            with contextlib.suppress(TypeError, ValueError):  # pydantic schemas serialize
                parts.append(json.dumps(dump(), ensure_ascii=False))
        total += estimate_text_tokens("\n".join(parts))
    return total


def prompt_budget(context_window: int, max_output: int) -> int:
    """Prompt tokens we are willing to send.

    The answer always gets its own room, and only 80% of the window is used:
    input cost grows with every token, so a model that can hold 1M tokens should
    not be fed 1M tokens by default.
    """
    window = max(8_192, int(context_window or 0))
    output = max(512, min(int(max_output or 0), window // 2))
    usable = min(window - output - SAFETY_MARGIN, int(window * 0.8))
    return max(2_048, usable)
