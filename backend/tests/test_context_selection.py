"""Token-budgeted history selection: pairing, pinning and summary coverage."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent import context as ctx
from app.agent import tokens


def _tool_call(call_id: str, path: str = "pkg/a.py") -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": "read_file", "args": {"path": path}, "id": call_id}],
    )


def test_group_units_keeps_tool_pairs_together():
    messages = [
        HumanMessage(content="q1"),
        _tool_call("c1"),
        ToolMessage(content="file body", tool_call_id="c1"),
        AIMessage(content="answer"),
        HumanMessage(content="q2"),
    ]
    units = ctx.group_units(messages)
    assert [len(unit) for unit in units] == [1, 2, 1, 1]
    assert isinstance(units[1][1], ToolMessage)


def test_selection_never_splits_a_tool_pair():
    messages = [
        HumanMessage(content="q1"),
        _tool_call("c1"),
        ToolMessage(content="x" * 5_000, tool_call_id="c1"),
        AIMessage(content="answer one"),
        HumanMessage(content="q2"),
        AIMessage(content="answer two"),
    ]
    selected = ctx.select_history(messages, budget_tokens=100_000, keep_recent_turns=1)
    call_ids = {
        call["id"]
        for message in selected
        if isinstance(message, AIMessage)
        for call in (message.tool_calls or [])
    }
    tool_ids = {message.tool_call_id for message in selected if isinstance(message, ToolMessage)}
    assert call_ids and call_ids == tool_ids
    assert isinstance(selected[1], AIMessage) and isinstance(selected[2], ToolMessage)


def test_selection_pins_the_newest_turn_and_drops_old_ones_when_tight():
    messages = [
        HumanMessage(content="q1"),
        AIMessage(content="a1 " * 2_000),
        HumanMessage(content="q2"),
        AIMessage(content="a2"),
    ]
    selected = ctx.select_history(messages, budget_tokens=200, keep_recent_turns=1)
    contents = [getattr(message, "content", "") for message in selected]
    assert "q2" in contents and "a2" in contents
    assert "q1" not in contents


def test_summary_skips_covered_turns():
    messages = [
        HumanMessage(content="q1"),
        AIMessage(content="a1"),
        HumanMessage(content="q2"),
        AIMessage(content="a2"),
    ]
    selected = ctx.select_history(
        messages,
        budget_tokens=100_000,
        summary={"summary_md": "old", "covered_turns": 1},
        keep_recent_turns=2,
    )
    contents = [getattr(message, "content", "") for message in selected]
    assert contents == ["q2", "a2"]


def test_selection_does_not_start_mid_turn():
    messages = [
        HumanMessage(content="q1"),
        AIMessage(content="a1 " * 4_000),
        HumanMessage(content="q2"),
        AIMessage(content="a2"),
    ]
    tail_cost = tokens.estimate_messages_tokens(messages[2:])
    answer_cost = tokens.estimate_messages_tokens(messages[1:2])
    selected = ctx.select_history(
        messages,
        budget_tokens=tail_cost + answer_cost,
        keep_recent_turns=1,
    )
    assert [getattr(message, "content", "") for message in selected] == ["q2", "a2"]


def test_summary_never_hides_the_newest_turn():
    messages = [
        HumanMessage(content="q1"),
        AIMessage(content="a1"),
        HumanMessage(content="q2"),
        AIMessage(content="a2"),
    ]
    selected = ctx.select_history(
        messages,
        budget_tokens=100_000,
        summary={"summary_md": "old", "covered_turns": 99},
        keep_recent_turns=2,
    )
    contents = [getattr(message, "content", "") for message in selected]
    assert contents == ["q2", "a2"]


def test_selection_stays_under_budget_when_it_can():
    messages = []
    for index in range(8):
        messages.append(HumanMessage(content=f"question {index} " + "x" * 400))
        messages.append(AIMessage(content=f"answer {index} " + "y" * 400))
    budget = 1_200
    selected = ctx.select_history(messages, budget_tokens=budget, keep_recent_turns=2)
    assert tokens.estimate_messages_tokens(selected) <= budget
    # The newest pair always survives.
    assert selected[-2].content.startswith("question 7")
    assert selected[-1].content.startswith("answer 7")


def test_system_with_summary_appends_only_when_present():
    assert ctx.system_with_summary("base", None) == "base"
    merged = ctx.system_with_summary("base", {"summary_md": "## 已确认结论\n- x"})
    assert merged.startswith("base")
    assert "已确认结论" in merged


def test_tool_digest_covers_only_the_requested_turns():
    messages = [
        HumanMessage(content="q1"),
        _tool_call("c1", "pkg/a.py"),
        ToolMessage(content="pkg/a.py:1-200（共 300 行）\nbody", tool_call_id="c1"),
        AIMessage(content="a1"),
        HumanMessage(content="q2"),
        _tool_call("c2", "pkg/b.py"),
        ToolMessage(content="pkg/b.py:1-40（共 40 行）", tool_call_id="c2"),
        AIMessage(content="a2"),
    ]

    first = ctx.tool_digest(messages, 1, 1)
    assert first.startswith("- read_file(pkg/a.py)")
    assert "pkg/a.py:1-200" in first
    assert "pkg/b.py" not in first

    second = ctx.tool_digest(messages, 2, 2)
    assert second.startswith("- read_file(pkg/b.py)")
    assert ctx.tool_digest(messages, 3, 3) == ""
