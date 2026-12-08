"""Agent graph behaviour with a scripted fake model (no network, no API key).

Covers the parts that are easy to break: prompt assembly, citation events,
the approval interrupt, resume decisions and command-rule memory.
"""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, AnyMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import BaseTool

from app.agent import graph as agent_graph
from app.storage import repo


class ScriptedModel(BaseChatModel):
    """Yields a fixed sequence of messages, streaming the text of each one."""

    script: list[AIMessage]
    calls: list[list[BaseMessage]] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: list[BaseTool] | Any, **kwargs: Any) -> ScriptedModel:
        return self

    def _next(self, messages: list[BaseMessage]) -> AIMessage:
        self.calls.append(list(messages))
        if not self.script:
            return AIMessage(content="（脚本已用尽）")
        return self.script.pop(0)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        message = self._next(messages)
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._next(messages)
        text = message.content if isinstance(message.content, str) else ""
        tool_chunks = [
            {
                "name": call["name"],
                "args": __import__("json").dumps(call.get("args") or {}, ensure_ascii=False),
                "id": call.get("id") or f"call_{i}",
                "index": i,
            }
            for i, call in enumerate(message.tool_calls)
        ]
        if text:
            for piece in (text[: len(text) // 2], text[len(text) // 2 :]):
                if piece:
                    yield ChatGenerationChunk(message=AIMessageChunk(content=piece))
        if tool_chunks:
            yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=tool_chunks))


@pytest.fixture
def scripted(monkeypatch):
    """Install a scripted model and return a setter for the next replies."""

    def install(messages: list[AIMessage]) -> ScriptedModel:
        model = ScriptedModel(script=list(messages))
        monkeypatch.setattr(agent_graph.model_config, "build_chat_model", lambda: model)
        return model

    return install


def _drain(conversation_id: str, text: str) -> list[dict[str, Any]]:
    return list(agent_graph.start_turn(conversation_id, text))


def _resume(conversation_id: str, interrupt_id: str, decision: str, **kw) -> list[dict[str, Any]]:
    return list(agent_graph.resume_turn(conversation_id, interrupt_id, decision, **kw))


def test_plain_answer_streams_tokens_and_persists(project, conversation, scripted):
    scripted([AIMessage(content="这是一个解释。")])
    events = _drain(conversation["id"], "解释一下 bar")

    types = [e["type"] for e in events]
    assert "status" in types
    assert "token" in types
    assert types[-1] == "done"
    assert any("这是" in e.get("delta", "") for e in events if e["type"] == "token")

    saved = repo.list_messages(conversation["id"])
    assert [m["role"] for m in saved] == ["user", "assistant"]
    assert "解释" in saved[1]["content"]


def test_graph_anchor_is_saved_for_later_navigation(project, conversation, scripted):
    scripted([AIMessage(content="这是节点的解释。")])
    list(agent_graph.start_turn(conversation["id"], "解释这个节点", graph_anchor="pkg/sample.py::__file__"))
    saved = repo.list_messages(conversation["id"])
    assert saved[0]["meta"]["graph_anchor"] == "pkg/sample.py::__file__"


def test_note_anchor_context_reaches_chat_model(project, conversation, scripted):
    note = repo.create_note(project["id"], "专属笔记主题", "仅笔记中存在的关系说明")
    model = scripted([AIMessage(content="笔记解释。")])
    list(agent_graph.start_turn(conversation["id"], "解释笔记", graph_anchor=f"note://{note['id']}"))
    assert any("仅笔记中存在的关系说明" in str(message.content) for call in model.calls for message in call)


def test_prompt_carries_selection_and_context(project, conversation, scripted):
    model = scripted([AIMessage(content="ok")])
    _drain(conversation["id"], "这段代码在做什么")
    system = str(model.calls[0][0].content)
    assert "pkg/sample.py" in system
    assert "def bar(self, x):" in system


def test_prepare_gives_structural_questions_a_module_overview(project, conversation, scripted, monkeypatch):
    """A shape question must not reach the model as "no matching nodes"."""
    graph = {
        "nodes": [
            {
                "id": "core.py::helper::1",
                "label": "helper",
                "path": "core.py",
                "kind": "function",
                "start_line": 1,
                "end_line": 4,
                "degree": 0,
                "community": 0,
            }
        ],
        "edges": [],
        "communities": [
            {
                "id": 0,
                "label": "core.py",
                "size": 12,
                "pooled": False,
                "hub": "core.py::file::__file__::1",
                "representative": "",
                "kind": "file",
            }
        ],
    }
    monkeypatch.setattr(agent_graph.graph_service, "load", lambda *args, **kwargs: graph)
    model = scripted([AIMessage(content="模块划分如下。")])

    _drain(conversation["id"], "整个项目的模块是怎么划分的")

    system = str(model.calls[0][0].content)
    assert "Module overview" in system
    assert "图中没有匹配的节点" not in system


def test_read_file_tool_emits_citation(project, conversation, scripted):
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"path": "pkg/sample.py", "start_line": 1, "end_line": 5},
                        "id": "call_1",
                    }
                ],
            ),
            AIMessage(content="文件开头是 docstring。"),
        ]
    )
    events = _drain(conversation["id"], "读一下文件开头")
    types = [e["type"] for e in events]
    assert "tool_call" in types
    assert "tool_result" in types
    citations = [e for e in events if e["type"] == "citation"]
    assert any(c["path"] == "pkg/sample.py" for c in citations)


def test_dangerous_tool_interrupts_then_executes_on_approve(project, conversation, scripted, monkeypatch):
    executed: list[str] = []
    real_run = agent_graph.agent_tools.run_tool

    def spy(name, args, root, project_id):
        executed.append(name)
        return real_run(name, args, root, project_id)

    monkeypatch.setattr(agent_graph.agent_tools, "run_tool", spy)

    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "pkg/gen.py", "content": "x = 1\n", "reason": "生成示例"},
                        "id": "call_w",
                    }
                ],
            ),
            AIMessage(content="已写入。"),
        ]
    )
    events = _drain(conversation["id"], "帮我写个文件")
    assert executed == []  # nothing ran before approval
    approval = next(e for e in events if e["type"] == "approval_required")
    assert approval["kind"] == "write_file"
    assert approval["payload"]["path"] == "pkg/gen.py"

    pending = agent_graph.pending_interrupt(conversation["id"])
    assert pending and pending["id"] == approval["id"]

    resumed = _resume(conversation["id"], approval["id"], "approve")
    assert executed == ["write_file"]
    assert any(e["type"] == "done" for e in resumed)
    assert (__import__("pathlib").Path(project["path"]) / "pkg" / "gen.py").exists()
    assert agent_graph.pending_interrupt(conversation["id"]) is None


def test_deny_skips_side_effect(project, conversation, scripted):
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "pkg/gen.py", "content": "x = 1\n", "reason": "r"},
                        "id": "call_d",
                    }
                ],
            ),
            AIMessage(content="好的，不写了。"),
        ]
    )
    events = _drain(conversation["id"], "写文件")
    approval = next(e for e in events if e["type"] == "approval_required")
    _resume(conversation["id"], approval["id"], "deny")
    assert not (__import__("pathlib").Path(project["path"]) / "pkg" / "gen.py").exists()


def test_approve_always_writes_command_rule(project, conversation, scripted):
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "run_command",
                        "args": {"command": "echo hi", "cwd": "."},
                        "id": "call_c",
                    }
                ],
            ),
            AIMessage(content="执行完成。"),
        ]
    )
    events = _drain(conversation["id"], "跑个命令")
    approval = next(e for e in events if e["type"] == "approval_required")
    assert approval["kind"] == "run_command"
    _resume(conversation["id"], approval["id"], "approve_always", remember_pattern="echo *")

    rules = repo.list_rules(project["id"])
    assert any(rule["pattern"] == "echo *" and rule["needs_confirm"] is False for rule in rules)


def test_matching_rule_skips_approval(project, conversation, scripted):
    repo.create_rule(project["id"], pattern="echo *", scope="always", needs_confirm=False)
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "run_command", "args": {"command": "echo bye"}, "id": "call_r"}],
            ),
            AIMessage(content="完成。"),
        ]
    )
    events = _drain(conversation["id"], "再跑一次")
    assert not any(e["type"] == "approval_required" for e in events)
    assert any(e["type"] == "tool_call" for e in events)


def test_approve_session_covers_later_calls(project, conversation, scripted):
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "pkg/a.py", "content": "a = 1\n", "reason": "r1"},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "pkg/b.py", "content": "b = 2\n", "reason": "r2"},
                        "id": "c2",
                    }
                ],
            ),
            AIMessage(content="两个都写好了。"),
        ]
    )
    events = _drain(conversation["id"], "写两个文件")
    first = next(e for e in events if e["type"] == "approval_required")
    resumed = list(agent_graph.resume_turn(conversation["id"], first["id"], "approve_session"))
    # The second write is auto-approved within the same turn.
    assert not any(e["type"] == "approval_required" for e in resumed)
    root = __import__("pathlib").Path(project["path"])
    assert (root / "pkg" / "a.py").exists() and (root / "pkg" / "b.py").exists()


def test_approve_always_for_write_file_is_path_scoped(project, conversation, scripted):
    """「总是允许」 for a file must not unlock a different file in the same turn."""
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "pkg/a.py", "content": "a = 1\n", "reason": "r1"},
                        "id": "a1",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "pkg/b.py", "content": "b = 2\n", "reason": "r2"},
                        "id": "b1",
                    }
                ],
            ),
            AIMessage(content="第二个文件需要你再确认。"),
        ]
    )
    events = _drain(conversation["id"], "写两个文件")
    first = next(e for e in events if e["type"] == "approval_required")
    resumed = _resume(conversation["id"], first["id"], "approve_always", remember_pattern="pkg/a.py")
    # pkg/b.py is a different path, so the graph stops for approval again.
    second = next(e for e in resumed if e["type"] == "approval_required")
    assert second["payload"]["path"] == "pkg/b.py"

    root = __import__("pathlib").Path(project["path"])
    assert (root / "pkg" / "a.py").exists()
    assert not (root / "pkg" / "b.py").exists()

    rules = repo.list_rules(project["id"])
    assert any(r["pattern"] == "pkg/a.py" and r["needs_confirm"] is False for r in rules), rules

    # Approving the second one now goes through and the rule set is unchanged.
    final = _resume(conversation["id"], second["id"], "approve")
    assert (root / "pkg" / "b.py").exists()
    assert any(e["type"] == "done" for e in final)


def test_saved_path_rule_skips_approval_next_turn(project, conversation, scripted):
    repo.create_rule(project["id"], pattern="pkg/gen.py", scope="always", needs_confirm=False)
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "pkg/gen.py", "content": "z = 3\n", "reason": "r"},
                        "id": "g1",
                    }
                ],
            ),
            AIMessage(content="已写入。"),
        ]
    )
    events = _drain(conversation["id"], "再写一次同样的文件")
    assert not any(e["type"] == "approval_required" for e in events)
    assert (__import__("pathlib").Path(project["path"]) / "pkg" / "gen.py").exists()


def test_exhausted_tool_rounds_summarises_instead_of_apologising(project, conversation, scripted, monkeypatch):
    """Running out of tool rounds must still answer, not emit the empty-turn apology.

    The turn used to end on an assistant message that only carried ``tool_calls``,
    so ``finalize`` found no text and replaced everything the agent had already
    read with "这一轮没有生成有效内容".
    """
    monkeypatch.setattr(agent_graph, "_max_tool_rounds", lambda: 1)
    model = scripted(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "pkg/sample.py"}, "id": "r1"}],
            ),
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "README.md"}, "id": "r2"}],
            ),
            AIMessage(content="基于已读内容：sample.py 定义了 Foo 类和 bar/baz 方法。"),
        ]
    )
    events = _drain(conversation["id"], "讲讲整个项目的框架")

    assert any(e["type"] == "done" for e in events)
    saved = repo.list_messages(conversation["id"])
    assert "没有生成有效内容" not in saved[-1]["content"]
    assert "Foo" in saved[-1]["content"]

    # The retry streams like a normal answer: the user waited through the whole
    # tool loop, so a silent pause followed by a wall of text reads as a hang.
    streamed = "".join(event.get("delta", "") for event in events if event["type"] == "token")
    assert "Foo" in streamed

    # The retry that produced the answer must not replay tool traffic, because it
    # runs a model with no tools bound.
    retry_payload = model.calls[-1]
    assert not any(isinstance(message, ToolMessage) for message in retry_payload)
    assert any("已经读到的内容摘录" in str(getattr(message, "content", "")) for message in retry_payload)


def test_history_window_keeps_the_question_behind_tool_traffic():
    """A tool-heavy turn must not push the user's request out of the window."""
    question = HumanMessage(content="讲一下整个项目的框架")
    messages: list[AnyMessage] = [question]
    for i in range(40):
        messages.append(
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "pkg/a.py"}, "id": f"c{i}"}])
        )
        messages.append(ToolMessage(content=f"file {i}", tool_call_id=f"c{i}"))

    window = agent_graph._history_window(messages)

    assert len(window) == agent_graph.MAX_HISTORY_MESSAGES
    assert window[0] is question
    # The newest end is what the model needs to continue from: pinning the question
    # must displace the oldest tail entry, not the freshest one.
    assert window[-1] is messages[-1]


def test_history_window_is_untouched_when_it_already_fits():
    messages = [HumanMessage(content="单选一段解释")]
    assert agent_graph._history_window(messages) == messages


def test_usage_event_prefers_provider_counts(conversation):
    from types import SimpleNamespace

    message = SimpleNamespace(
        content="答案",
        usage_metadata={"input_tokens": 1200, "output_tokens": 80, "total_tokens": 1280},
    )
    event = agent_graph._usage_event(
        message,
        [HumanMessage(content="问题")],
        started=10.0,
        first_token_at=10.5,
        finished=12.0,
        config={"model": "deepseek-chat"},
        state={"turn_output_tokens": 300, "model_calls": 2},
    )

    assert event["type"] == "usage" and event["kind"] == "answer"
    assert event["source"] == "provider"
    assert event["input_tokens"] == 1200
    assert event["ttft_ms"] == 500
    assert event["tokens_per_second"] == pytest.approx(80 / 1.5, abs=0.1)
    assert event["turn_output_tokens"] == 380
    assert event["model_calls"] == 3
    assert event["context_window"] >= 8_192


def test_usage_event_falls_back_to_estimates(conversation):
    from types import SimpleNamespace

    message = SimpleNamespace(content="中文回答" * 10)
    event = agent_graph._usage_event(
        message,
        [HumanMessage(content="请解释这段代码")],
        started=0.0,
        first_token_at=0.2,
        finished=1.2,
        config={},
        state={},
    )

    assert event["source"] == "estimate"
    assert event["input_tokens"] > 0
    assert event["output_tokens"] > 0
    assert event["kind"] == "answer"


def test_stream_usage_rejection_is_recognised():
    exc = RuntimeError("400: Unsupported parameter: 'stream_options' is not supported with this model.")
    assert agent_graph._looks_like_stream_usage_error(exc)
    assert not agent_graph._looks_like_stream_usage_error(RuntimeError("connection reset"))


def test_summary_replaces_covered_turns_in_the_prompt(project, conversation, scripted):
    model = scripted([AIMessage(content="a1"), AIMessage(content="a2"), AIMessage(content="a3")])
    _drain(conversation["id"], "问题一")
    _drain(conversation["id"], "问题二")
    repo.save_conversation_summary(conversation["id"], "## 已确认结论\n- 旧结论", covered_turns=1, covered_messages=2)

    _drain(conversation["id"], "问题三")

    payload = model.calls[-1]
    texts = [str(getattr(message, "content", "")) for message in payload]
    assert any("旧结论" in text for text in texts)
    assert not any("问题一" in text for text in texts)
    assert any("问题二" in text for text in texts)
    assert any("问题三" in text for text in texts)


def test_tool_digest_for_reads_checkpoint_tool_traffic(project, conversation, scripted):
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"path": "pkg/sample.py", "start_line": 1, "end_line": 5},
                        "id": "c1",
                    }
                ],
            ),
            AIMessage(content="读完了"),
        ]
    )
    _drain(conversation["id"], "读一下 sample")

    digest = agent_graph.tool_digest_for(conversation["id"], 1, 1)
    assert digest.startswith("- read_file(pkg/sample.py:1-5)")
    assert "pkg/sample.py:1-5" in digest
    assert agent_graph.tool_digest_for(conversation["id"], 2, 2) == ""


def test_question_reaches_the_model_after_many_tool_rounds(project, conversation, scripted, monkeypatch):
    """End to end: the model still sees the question on the last tool round."""
    monkeypatch.setattr(agent_graph, "MAX_HISTORY_MESSAGES", 4)
    model = scripted(
        [
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "pkg/sample.py"}, "id": f"r{i}"}])
            for i in range(3)
        ]
        + [AIMessage(content="基于已读内容的回答。")]
    )
    _drain(conversation["id"], "把整个项目框架讲一遍")

    last_payload = model.calls[-1]
    assert any(
        isinstance(message, HumanMessage) and "整个项目框架" in str(message.content) for message in last_payload
    )


def test_exhausted_rounds_replace_a_preamble_with_the_summary(project, conversation, scripted, monkeypatch):
    """A "let me look at the files first" preamble is not an answer."""
    monkeypatch.setattr(agent_graph, "_max_tool_rounds", lambda: 1)
    scripted(
        [
            AIMessage(
                content="我先看一下目录结构。",
                tool_calls=[{"name": "read_file", "args": {"path": "pkg/sample.py"}, "id": "p1"}],
            ),
            AIMessage(
                content="我继续看 README。",
                tool_calls=[{"name": "read_file", "args": {"path": "README.md"}, "id": "p2"}],
            ),
            AIMessage(content="收尾回答：sample.py 定义了 Foo 类，README 是文档。"),
        ]
    )

    _drain(conversation["id"], "讲讲整个项目的框架")

    saved = repo.list_messages(conversation["id"])
    assert "收尾回答" in saved[-1]["content"]
    assert "我先看一下目录结构" not in saved[-1]["content"]


def test_provider_error_after_a_preamble_does_not_serve_it_as_the_answer(project, conversation, monkeypatch):
    """A failure mid-turn must surface as an error, not ship the preamble.

    The preamble fallback exists for turns cut off by the round cap. Applying it
    to the error path hid provider failures and saved "我先看一下目录。" as the
    final answer, with no error event at all.
    """

    class PreambleThenBoom(ScriptedModel):
        def _stream(self, messages, *args, **kwargs):
            self.calls.append(list(messages))
            if len(self.calls) == 1:
                yield ChatGenerationChunk(message=AIMessageChunk(content="我先看一下目录。"))
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        tool_call_chunks=[
                            {"name": "read_file", "args": '{"path": "pkg/sample.py"}', "id": "c1", "index": 0}
                        ],
                    )
                )
                return
            raise RuntimeError("provider exploded")

    boom = PreambleThenBoom(script=[], calls=[])
    monkeypatch.setattr(agent_graph.model_config, "build_chat_model", lambda: boom)
    events = _drain(conversation["id"], "讲讲整个项目的框架")
    saved = repo.list_messages(conversation["id"])

    assert saved[-1]["content"] != "我先看一下目录。"
    assert "没有生成有效内容" in saved[-1]["content"]
    assert any(e["type"] == "error" and e.get("detail") == "empty model output" for e in events)


def test_exhausted_summary_reuses_the_agent_model_settings(project, conversation, scripted, monkeypatch):
    """The closing summary must use the agent node's model/temperature/budget.

    ``finalize`` only owns ``auto_retitle``; building from its config silently
    dropped every model override the user set on the agent node.
    """
    monkeypatch.setattr(agent_graph, "_max_tool_rounds", lambda: 1)
    seen: list[dict[str, Any]] = []
    real_build = agent_graph._build_model

    def spy(config: dict[str, Any]):
        seen.append(dict(config))
        return real_build(config)

    monkeypatch.setattr(agent_graph, "_build_model", spy)
    scripted(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "pkg/sample.py"}, "id": "r1"}],
            ),
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": "README.md"}, "id": "r2"}],
            ),
            AIMessage(content="收尾回答。"),
        ]
    )

    _drain(conversation["id"], "讲讲整个项目的框架")

    # Every build, including the closing summary, comes from the agent config.
    assert seen
    assert all("max_tokens" in config and "temperature" in config for config in seen)


def test_model_error_is_reported(project, conversation, monkeypatch):
    class Boom(ScriptedModel):
        def _stream(self, *args, **kwargs):
            raise RuntimeError("provider exploded")

    monkeypatch.setattr(agent_graph.model_config, "build_chat_model", lambda: Boom(script=[], calls=[]))
    events = _drain(conversation["id"], "hi")
    # The graph keeps the turn alive and finalizes with a fallback message.
    assert any(e["type"] == "done" for e in events)


def test_pending_interrupt_none_for_fresh_thread():
    assert agent_graph.pending_interrupt("no-such-thread") is None
