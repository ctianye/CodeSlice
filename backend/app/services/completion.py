"""Inline code completion for the editor (Tab suggestions).

The renderer sends only the text around the caret — not the whole file. Local
context is enough to continue code, and a small request is what keeps Tab
suggestions fast. Chat providers do not share one fill-in-the-middle token
scheme (SenseNova's OpenAI-compatible endpoint and Anthropic both differ), so
the caret boundary is expressed in the prompt instead. Because of that the
answer is untrusted text: it is cleaned and capped here, never written to disk
by this module.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.core.errors import AppError, InvalidInput
from app.models import config as model_config

log = logging.getLogger(__name__)

#: Context limits. Completion only needs the neighbourhood of the caret; sending
#: more costs latency and tokens without improving the suggestion.
MAX_PREFIX_CHARS = 6000
MAX_SUFFIX_CHARS = 3000

#: Output caps. A ghost-text hint longer than this is a reply, not a completion.
MAX_OUTPUT_LINES = 10
MAX_OUTPUT_CHARS = 600

SYSTEM_PROMPT = (
    "你是代码补全引擎。用户会给出光标前后的代码，请只输出应当插入在光标处的代码。\n"
    "规则：\n"
    "1. 不要重复光标之前已经出现的代码，也不要续写光标之后的代码。\n"
    "2. 不要输出 Markdown 代码块、注释说明或任何解释。\n"
    "3. 保持与上文一致的缩进，纯文本输出，最多 {lines} 行。\n"
    "4. 如果无法可靠推断，输出空字符串。"
)

_FENCE_LINE = re.compile(r"^```[^\n]*$")


def _prompt(path: str, language: str, prefix: str, suffix: str) -> str:
    return (
        f"文件：{path or '（未知）'}\n"
        f"语言：{language or 'text'}\n\n"
        "【光标之前的代码】\n"
        f"{prefix}\n"
        "【光标位置】\n"
        f"{suffix}\n"
        "【光标之后的代码结束】"
    )


def _clean(raw: str) -> str:
    """Reduce a chat answer to the text that should appear at the caret."""
    lines = raw.replace("\r\n", "\n").split("\n")
    # Models add a fence despite the instruction; drop a wrapping one (with its
    # language tag) rather than inserting backticks into the buffer.
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    # Leading blank lines are noise: the caret already marks where text resumes.
    while lines and not lines[0].strip():
        lines.pop(0)
    lines = lines[:MAX_OUTPUT_LINES]
    while lines and not lines[-1].strip():
        lines.pop()
    text = "\n".join(lines)
    return text[:MAX_OUTPUT_CHARS].rstrip()


def _text_of(content: Any) -> str:
    """Flatten LangChain's str-or-content-blocks reply into plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
            else:
                parts.append(str(part))
        return " ".join(part for part in parts if part)
    return str(content or "")


def _failure_detail(exc: Exception) -> str:
    """Short, actionable text for the ghost-text notice in the toolbar."""
    name = type(exc).__name__
    if "Timeout" in name:
        return "模型响应超时，请稍后重试"
    if "Authentication" in name or "Permission" in name:
        return "模型鉴权失败，请检查设置中的 API Key"
    if "RateLimit" in name:
        return "模型限流，请稍后重试"
    return "模型调用失败，请检查设置中的模型配置"


def complete_code(*, path: str, language: str, prefix: str, suffix: str) -> dict[str, str]:
    """Ask the configured chat model to continue the buffer at the caret."""
    if not prefix.strip() and not suffix.strip():
        raise InvalidInput("empty buffer")

    prefix = prefix[-MAX_PREFIX_CHARS:]
    suffix = suffix[:MAX_SUFFIX_CHARS]

    # Short budget on purpose: a completion that needs thinking is not a
    # completion. The 20s cap bounds provider stalls (ghost text is cancelled
    # client-side on the next keystroke, but the request should not linger).
    model = model_config.build_chat_model(temperature=0.1, max_tokens=256, timeout=20.0)
    try:
        reply = model.invoke(
            [
                ("system", SYSTEM_PROMPT.format(lines=MAX_OUTPUT_LINES)),
                ("human", _prompt(path, language, prefix, suffix)),
            ]
        )
    except Exception as exc:  # provider auth, quota, timeout, network
        log.warning("completion model call failed: %s", exc)
        raise AppError(_failure_detail(exc), 502) from exc
    completion = _clean(_text_of(getattr(reply, "content", "")))

    # Chat models sometimes echo what already follows the caret. Inserting that
    # would duplicate the text the user is about to type (or has typed already).
    if completion and suffix.startswith(completion):
        completion = ""
    return {"completion": completion}


__all__ = [
    "MAX_PREFIX_CHARS",
    "MAX_SUFFIX_CHARS",
    "complete_code",
]
