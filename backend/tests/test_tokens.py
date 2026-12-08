"""Token estimates and the budget they drive."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent import tokens


def test_cjk_costs_about_one_token_per_char():
    assert tokens.estimate_text_tokens("") == 0
    assert tokens.estimate_text_tokens("你好世界") == 4
    assert tokens.estimate_text_tokens("你好，world") == 3 + 2  # 3 wide + 5 ASCII / 4


def test_ascii_is_about_four_chars_per_token():
    assert tokens.estimate_text_tokens("abcdefgh") == 2
    assert tokens.estimate_text_tokens("abcdefghi") == 3


def test_messages_include_overhead_and_tool_arguments():
    plain = HumanMessage(content="abcd")
    with_tool = AIMessage(
        content="abcd",
        tool_calls=[{"name": "read_file", "args": {"path": "pkg/a.py"}, "id": "c1"}],
    )
    assert tokens.estimate_message_tokens(plain) == tokens.MESSAGE_OVERHEAD + 1
    assert tokens.estimate_message_tokens(with_tool) > tokens.estimate_message_tokens(plain)
    assert tokens.estimate_messages_tokens([plain, ToolMessage(content="ok", tool_call_id="c1")]) >= 2 * (
        tokens.MESSAGE_OVERHEAD
    )


def test_prompt_budget_keeps_room_for_the_answer_and_a_margin():
    # 80% is the default ceiling even for a 1M window.
    assert tokens.prompt_budget(1_000_000, 32_768) == 800_000
    # A 128K window with a 32K answer keeps the output room, not 80%.
    assert tokens.prompt_budget(131_072, 32_768) == 131_072 - 32_768 - tokens.SAFETY_MARGIN
    # Tiny/absurd inputs still leave a usable prompt.
    assert tokens.prompt_budget(8_192, 262_144) >= 2_048
