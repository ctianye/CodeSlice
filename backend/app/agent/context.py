"""Token-budgeted history selection for one model call.

The old rule was "last 30 messages", which is unrelated to what a model can
hold and throws away whole earlier turns. This module keeps the pieces a turn
actually needs:

* the current question and the most recent turns, always;
* older turns that still fit the prompt budget, newest first;
* tool call/result pairs as one unit, so a strict provider never sees a
  ``ToolMessage`` whose ``AIMessage`` was dropped;
* when a stored summary exists, only the turns after it are considered.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage

from app.agent import tokens as token_est

SUMMARY_INTRO = (
    "下面是本次对话较早内容的压缩摘要，对应原文已从上下文中省略。"
    "回答时把它当作已经确认的背景，不要重复概括，也不要把它当作新一轮的问题。"
)

MAX_TOOL_DIGEST_CHARS = 6_000
MAX_TOOL_SUMMARY_CHARS = 160


def group_units(messages: list[AnyMessage]) -> list[list[AnyMessage]]:
    """Split history into units that must be kept or dropped together."""
    units: list[list[AnyMessage]] = []
    current: list[AnyMessage] | None = None
    for message in messages:
        if isinstance(message, SystemMessage):
            continue
        if isinstance(message, ToolMessage):
            if current is not None:
                current.append(message)
            else:  # orphan tool message: keep it isolated rather than crash
                units.append([message])
            continue
        if current is not None:
            units.append(current)
            current = None
        if isinstance(message, AIMessage) and getattr(message, "tool_calls", None):
            current = [message]
        else:
            units.append([message])
    if current is not None:
        units.append(current)
    return units


def _turn_markers(units: list[list[AnyMessage]]) -> list[int]:
    """For each unit, how many user turns it belongs to (1-based)."""
    markers: list[int] = []
    seen = 0
    for unit in units:
        seen += sum(1 for message in unit if isinstance(message, HumanMessage))
        markers.append(seen)
    return markers


def select_history(
    messages: list[AnyMessage],
    *,
    budget_tokens: int,
    summary: dict[str, Any] | None = None,
    keep_recent_turns: int = 4,
) -> list[AnyMessage]:
    units = group_units(messages)
    if not units:
        return []
    markers = _turn_markers(units)
    total_turns = markers[-1]
    # A repo turn can exist without a matching checkpoint message (a turn that
    # failed before the graph committed). Never let a summary hide the newest
    # turn: the question being answered must always be in the prompt.
    covered = min(int((summary or {}).get("covered_turns") or 0), max(0, total_turns - 1))

    start = 0
    while start < len(units) and markers[start] <= covered:
        start += 1
    units = units[start:]
    markers = markers[start:]
    if not units:
        return []

    keep = max(1, int(keep_recent_turns or 4))
    pin_from_turn = max(covered + 1, total_turns - keep + 1)
    pin_index = next((index for index, marker in enumerate(markers) if marker >= pin_from_turn), 0)
    tail = units[pin_index:]
    budget = max(512, int(budget_tokens or 0))
    used = token_est.estimate_messages_tokens([message for unit in tail for message in unit])

    # Older units are admitted contiguously from the newest end: a gap in the
    # middle would hand the model an answer without the question it belongs to.
    head = units[:pin_index]
    take_from = len(head)
    while take_from > 0:
        unit = head[take_from - 1]
        cost = token_est.estimate_messages_tokens(unit)
        if used + cost > budget:
            break
        used += cost
        take_from -= 1

    # Start at a turn boundary: an answer or tool result without the question it
    # belongs to reads as an orphan and wastes its tokens.
    while take_from < pin_index and not any(isinstance(message, HumanMessage) for message in units[take_from]):
        take_from += 1

    selected = head[take_from:] + tail
    return [message for unit in selected for message in unit]


def system_with_summary(system: str, summary: dict[str, Any] | None) -> str:
    body = str((summary or {}).get("summary_md") or "").strip()
    if not body:
        return system
    return f"{system}\n\n{SUMMARY_INTRO}\n\n{body}"


def _tool_target(name: str, args: dict[str, Any]) -> str:
    path = str(args.get("path") or "")
    if name == "read_file":
        start = args.get("start_line")
        end = args.get("end_line")
        if path and (start or end):
            return f"{path}:{start or 1}-{end or start or 1}"
        return path or "?"
    if name == "search_code":
        return str(args.get("query") or "?")
    if name == "graph_query":
        return str(args.get("question") or "?")
    if name == "graph_path":
        return f"{args.get('source') or '?'} → {args.get('target') or '?'}"
    if name in ("graph_neighbors", "graph_rationale"):
        return str(args.get("label") or "?")
    if name == "run_command":
        return str(args.get("command") or "?")
    if name == "git_diff":
        return path or "全项目"
    return path or str(args.get("reason") or "")


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        body = line.strip()
        if body:
            return body[:MAX_TOOL_SUMMARY_CHARS]
    return ""


def tool_digest(messages: list[AnyMessage], start_turn: int, end_turn: int) -> str:
    """One line per tool call made while covering turns ``start..end``.

    Tool traffic lives only in the LangGraph checkpoint, not in the message
    table, so without this the compression summary never learns which files were
    read or which commands were run. The digest is deliberately terse: the model
    folds it into the summary instead of replaying it.
    """
    units = group_units(messages)
    lines: list[str] = []
    seen: set[str] = set()
    turn = 0
    for unit in units:
        turn += sum(1 for message in unit if isinstance(message, HumanMessage))
        if turn < start_turn or turn > end_turn:
            continue
        head = unit[0]
        if not (isinstance(head, AIMessage) and getattr(head, "tool_calls", None)):
            continue
        results = {
            str(getattr(message, "tool_call_id", "")): message
            for message in unit[1:]
            if isinstance(message, ToolMessage)
        }
        for call in head.tool_calls:
            name = str(call.get("name") or "tool")
            target = _tool_target(name, dict(call.get("args") or {}))
            result = results.get(str(call.get("id") or ""))
            summary = _first_line(str(getattr(result, "content", "") or "")) if result is not None else ""
            line = f"- {name}({target})"
            if summary:
                line += f" → {summary}"
            if line in seen:
                continue
            seen.add(line)
            lines.append(line)
    if not lines:
        return ""
    text = "\n".join(lines)
    if len(text) <= MAX_TOOL_DIGEST_CHARS:
        return text
    cut = text.find("\n", len(text) - MAX_TOOL_DIGEST_CHARS)
    tail = text[cut + 1 :] if cut >= 0 else text[-MAX_TOOL_DIGEST_CHARS:]
    return "（更早的工具调用过长，以下保留靠近当前对话的部分）\n" + tail
