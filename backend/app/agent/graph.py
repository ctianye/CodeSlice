"""LangGraph agent workflow for CodeSlice.

Graph shape::

    START → ensure_graph → prepare → agent ─┬─(read-only calls)──→ run_readonly_batch ─┐
                                            │                                          │
                                            ├─(other calls)──────→ run_one ────────────┤
                                            │                                          └→ agent
                                            └─(final answer)─────→ finalize → END

``ensure_graph`` keeps the code knowledge graph in step with the index, so a turn
never answers from a structure that no longer matches the code.
``prepare`` builds the system prompt and retrieves context for this turn, plus the
graph neighbourhood of an anchor node when the user asked about one.
``agent`` streams the model answer (tokens go out as custom stream events).
``run_readonly_batch`` executes every read-only call in one node run: those tools
have no side effects, so the one-call-at-a-time rule below does not apply to them
and forcing a full agent round trip per call only adds latency.
``run_one`` executes exactly **one** side-effecting tool call per node run so a
resumed approval cannot re-run a previous side effect: for ``write_file`` /
``run_command`` it calls ``interrupt()`` *before* touching the filesystem, so the
re-run on resume reaches the side effect exactly once.

Events written through ``get_stream_writer`` are forwarded verbatim by the SSE
endpoint (see ``app/api/conversations.py``).
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Iterator
from typing import Annotated, Any, TypedDict

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt

from app.agent import checkpoints, node_config, prompts
from app.agent import context as context_select
from app.agent import tokens as token_est
from app.agent import tools as agent_tools
from app.core.errors import ConfigMissing, NotFound
from app.graph import service as graph_service
from app.models import config as model_config
from app.retrieval import hybrid
from app.services import context_summary, git_service, notegen, paths, textio
from app.storage import repo

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 10
MAX_HISTORY_MESSAGES = 30


def _history_window(messages: list[AnyMessage]) -> list[AnyMessage]:
    """The tail of the conversation, never dropping the question being answered.

    A tool-heavy turn spends its whole window on tool traffic: thirty messages of
    ``read_file`` results push the user's request out of ``history[-30:]``, and the
    model is left answering nothing — it ends up telling the user that their
    message "only contains tool output, no question". Pinning the newest
    HumanMessage keeps the window anchored to what was actually asked.
    """
    if len(messages) <= MAX_HISTORY_MESSAGES:
        return list(messages)
    window = list(messages[-MAX_HISTORY_MESSAGES:])
    question = next((message for message in reversed(messages) if isinstance(message, HumanMessage)), None)
    if question is not None and all(candidate is not question for candidate in window):
        # Swap in the question and drop the oldest tail entry, so pinning it does
        # not push the window one message past its own cap.
        window = [question, *window[1:]]
    return window

# Tools that only read the project, so they can never need an approval prompt and
# can safely run several per node.
READONLY_TOOLS = frozenset(
    {
        "list_files",
        "read_file",
        "search_code",
        "git_diff",
        "graph_query",
        "graph_path",
        "graph_neighbors",
        "graph_rationale",
    }
)


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    project_id: int
    conversation_id: str
    project_name: str
    mode: str
    file_path: str | None
    start_line: int | None
    end_line: int | None
    selected_code: str | None
    query: str
    use_context: bool
    # Set when the turn was started from a graph node ("ask about this node").
    # The id is the builder's node id; the context is pre-rendered neighbourhood
    # text, so ``prepare`` does not have to reload the graph.
    graph_anchor: str | None
    graph_context: str
    system: str
    context: str
    citations: list[dict[str, Any]]
    pending_calls: list[dict[str, Any]]
    session_approvals: list[str]
    tool_rounds: int
    # True when the turn ran out of tool rounds before the model produced a
    # plain answer; ``finalize`` then asks for a summary instead of giving up.
    rounds_exhausted: bool
    last_ai: dict[str, Any] | None
    # Usage of the newest model call in this turn plus cumulative output tokens.
    last_usage: dict[str, Any] | None
    turn_output_tokens: int
    model_calls: int
    error: str | None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _writer():
    """Return a callable for custom stream events (no-op outside a stream)."""
    try:
        from langgraph.config import get_stream_writer

        return get_stream_writer()
    except Exception:  # pragma: no cover - direct invoke() has no writer

        def _noop(payload: dict[str, Any]) -> None:
            return None

        return _noop


def _emit(event: dict[str, Any]) -> None:
    with contextlib.suppress(Exception):  # pragma: no cover - invoke() has no writer
        _writer()(event)


def _text_of(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return str(content or "")


MAX_SNIPPET_LINES = 200

# ``interrupt()`` re-executes the node from the top on resume, so anything emitted
# before it would be sent twice. Remember which approval requests the client has
# already seen and stay silent the second time.
_emitted_interrupts: set[tuple[str, str]] = set()
_emitted_lock = threading.Lock()


def _emit_interrupt(conversation_id: str, payload: dict[str, Any]) -> None:
    key = (conversation_id, str(payload.get("id") or ""))
    with _emitted_lock:
        if key in _emitted_interrupts:
            return
        _emitted_interrupts.add(key)
    _emit({"type": "approval_required", **payload})


def _forget_interrupt(conversation_id: str, interrupt_id: str) -> None:
    with _emitted_lock:
        _emitted_interrupts.discard((conversation_id, str(interrupt_id)))


def _read_snippet(root, rel_path: str, start: int | None, end: int | None) -> str | None:
    """Load the bound line range so a line-only anchor still shows real code."""
    if not rel_path:
        return None
    try:
        path = paths.resolve_in_project(root, rel_path)
    except Exception:
        return None
    if not path.is_file():
        return None
    text = textio.read_text_str(path)
    if text is None:
        return None
    lines = text.splitlines()
    first = max(1, int(start or 1))
    last = int(end or (first + MAX_SNIPPET_LINES - 1))
    last = min(last, first + MAX_SNIPPET_LINES - 1, len(lines))
    if first > len(lines):
        return None
    return "\n".join(lines[first - 1 : last])


def _citation_from_chunk(chunk: dict[str, Any]) -> dict[str, Any]:
    return {
        "path": chunk["path"],
        "start_line": int(chunk["start_line"]),
        "end_line": int(chunk["end_line"]),
        "symbol": chunk.get("symbol"),
    }


def _dedupe_citations(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, int, int]] = set()
    out = []
    for item in items:
        key = (item["path"], int(item["start_line"]), int(item["end_line"]))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


# --------------------------------------------------------------------------- #
# nodes
# --------------------------------------------------------------------------- #
def _node_config(node_id: str) -> dict[str, Any]:
    """Effective config for one node; defaults if the stored row is unusable."""
    try:
        return node_config.get_config(node_id)
    except Exception:  # pragma: no cover - config is best effort
        log.warning("could not read node config for %s", node_id, exc_info=True)
        return dict(node_config.NODES[node_id]["defaults"])


def _extra_prompt() -> str | None:
    """The agent node's extra instruction, passed to the prompt builder."""
    text = str(_node_config("agent").get("extra_prompt") or "").strip()
    return text or None


def _max_tool_rounds() -> int:
    """Rounds cap: the stricter of the agent and run_one node values.

    Both nodes expose the knob because both sit in the reasoning/tool loop, so the
    effective limit is the smaller one and neither panel value is inert.
    """
    try:
        agent_value = int(_node_config("agent").get("max_tool_rounds") or MAX_TOOL_ROUNDS)
        tool_value = int(_node_config("run_one").get("max_tool_rounds") or MAX_TOOL_ROUNDS)
    except Exception:  # pragma: no cover
        return MAX_TOOL_ROUNDS
    return max(1, min(30, min(agent_value, tool_value)))


def _apply_model_name(model: Any, name: str) -> Any:
    """Point an already-built chat model at another model id.

    ``model_config.build_chat_model`` builds from the saved provider settings and
    its signature must stay as it is, so the per-node override is applied on the
    instance instead. Pydantic copies keep every other field (key, base_url,
    timeouts) intact; anything unexpected keeps the model as configured.
    """
    if not name:
        return model
    try:
        fields = getattr(type(model), "model_fields", {}) or {}
        key = "model_name" if "model_name" in fields else ("model" if "model" in fields else None)
        if key is None or str(getattr(model, key, "")) == name:
            return model
        return model.model_copy(update={key: name})
    except Exception:  # pragma: no cover - a model id is never worth failing a turn
        log.warning("could not override model name to %s", name, exc_info=True)
        return model


def _build_model(config: dict[str, Any], stream_usage: bool | None = True) -> Any:
    """Build the chat model with the agent node's temperature/token budget.

    Test doubles monkeypatch ``build_chat_model`` with a zero-argument callable, so
    a signature mismatch falls back to the plain call instead of failing the turn.
    """
    kwargs: dict[str, Any] = {}
    temperature = config.get("temperature")
    if isinstance(temperature, (int, float)) and not isinstance(temperature, bool):
        kwargs["temperature"] = float(temperature)
    max_tokens = config.get("max_tokens")
    if isinstance(max_tokens, int) and not isinstance(max_tokens, bool):
        kwargs["max_tokens"] = max_tokens
    if stream_usage is not None:
        kwargs["stream_usage"] = stream_usage
    try:
        model = model_config.build_chat_model(**kwargs)
    except TypeError:  # a stubbed builder without the override parameters
        model = model_config.build_chat_model()
    return _apply_model_name(model, str(config.get("model") or "").strip())


# Gateways that reject ``stream_options`` fail the request before any token is
# emitted; the agent retries once without usage instead of losing the answer.
_STREAM_USAGE_HINTS = ("stream_options", "include_usage", "stream_usage")


def _looks_like_stream_usage_error(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(hint in text for hint in _STREAM_USAGE_HINTS)


def _stream_into(stream: Any) -> tuple[AIMessageChunk | None, float | None, Exception | None]:
    """Consume a stream, emitting text deltas; hand partial results back on error."""
    accumulated: AIMessageChunk | None = None
    first_token_at: float | None = None
    try:
        for chunk in stream:
            accumulated = chunk if accumulated is None else accumulated + chunk
            delta = _text_of(chunk)
            if delta:
                if first_token_at is None:
                    first_token_at = time.monotonic()
                _emit({"type": "token", "delta": delta})
    except Exception as exc:
        return accumulated, first_token_at, exc
    return accumulated, first_token_at, None


def _usage_details(message: Any) -> dict[str, Any]:
    """Exact provider counts when reported; ``source`` marks which part is exact."""
    usage = getattr(message, "usage_metadata", None)
    if isinstance(usage, dict):
        raw_in = usage.get("input_tokens")
        raw_out = usage.get("output_tokens")
        if isinstance(raw_in, int) or isinstance(raw_out, int):
            input_tokens = int(raw_in or 0)
            output_tokens = int(raw_out or 0)
            return {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": int(usage.get("total_tokens") or input_tokens + output_tokens),
                "source": "provider",
            }
    meta = getattr(message, "response_metadata", None)
    token_usage = meta.get("token_usage") if isinstance(meta, dict) else None
    if not isinstance(token_usage, dict):
        token_usage = meta.get("usage") if isinstance(meta, dict) else None
    if isinstance(token_usage, dict):
        raw_in = token_usage.get("prompt_tokens", token_usage.get("input_tokens"))
        raw_out = token_usage.get("completion_tokens", token_usage.get("output_tokens"))
        if isinstance(raw_in, int) or isinstance(raw_out, int):
            input_tokens = int(raw_in or 0)
            output_tokens = int(raw_out or 0)
            return {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": int(token_usage.get("total_tokens") or input_tokens + output_tokens),
                "source": "provider",
            }
    return {}


def _usage_event(
    message: Any,
    payload: list[AnyMessage],
    *,
    started: float,
    first_token_at: float | None,
    finished: float,
    config: dict[str, Any],
    state: AgentState,
    kind: str = "answer",
    tools_bound: bool = True,
) -> dict[str, Any]:
    """One ``usage`` event: latency, throughput and how full the window is."""
    details = _usage_details(message)
    input_tokens = details.get("input_tokens")
    output_tokens = details.get("output_tokens")
    if not isinstance(input_tokens, int):
        input_tokens = token_est.estimate_messages_tokens(payload)
        if tools_bound:
            input_tokens += token_est.estimate_tool_tokens(agent_tools.bound_tools())
        details["source"] = "estimate"
    if not isinstance(output_tokens, int):
        output_tokens = token_est.estimate_text_tokens(_text_of(message))
        details["source"] = "estimate"
    total_tokens = details.get("total_tokens")
    if not isinstance(total_tokens, int):
        total_tokens = input_tokens + output_tokens

    chat = model_config.load_settings().chat
    context_window = max(1, int(chat.context_window))
    generation_seconds = max(0.001, finished - (first_token_at if first_token_at is not None else started))
    turn_output = int(state.get("turn_output_tokens") or 0) + output_tokens
    calls = int(state.get("model_calls") or 0) + 1
    return {
        "type": "usage",
        "kind": kind,
        "model": str(config.get("model") or chat.model or ""),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "context_window": context_window,
        "context_used": input_tokens,
        "context_pct": round(min(100.0, input_tokens / context_window * 100), 1),
        "ttft_ms": int((first_token_at - started) * 1000) if first_token_at is not None else None,
        "duration_ms": int((finished - started) * 1000),
        "tokens_per_second": round(output_tokens / generation_seconds, 1) if output_tokens else None,
        "turn_output_tokens": turn_output,
        "model_calls": calls,
        "source": details.get("source", "estimate"),
    }


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def ensure_graph(state: AgentState) -> dict[str, Any]:
    """Make sure the code graph matches the current index before the turn runs.

    Cheap when nothing changed: the freshness check is one query over the chunk
    ids and hashes. Doing it here rather than inside ``prepare`` keeps that node
    focused on prompt assembly, and keeps a slow rebuild visible as its own status
    stage instead of appearing to be "retrieving".
    """
    config = _node_config("ensure_graph")
    if not bool(config.get("enabled", True)):
        return {}
    project = repo.get_project(int(state["project_id"]))
    if project is None:
        raise NotFound("project not found")
    root = paths.resolve_root(project["path"])
    started = time.monotonic()
    _emit({"type": "status", "stage": "graph", "detail": "检查知识图谱"})
    try:
        graph, rebuilt = graph_service.load_fresh(int(state["project_id"]), root)
    except Exception as exc:  # a broken graph must not cost the user their turn
        log.warning("graph refresh failed", exc_info=True)
        node_config.record_run("ensure_graph", last_error=f"{type(exc).__name__}: {exc}")
        return {}
    node_config.record_run(
        "ensure_graph",
        last_duration_ms=_elapsed_ms(started),
        rebuilt=rebuilt,
        nodes=len(graph.get("nodes") or []),
        edges=len(graph.get("edges") or []),
    )
    return {}


def prepare(state: AgentState) -> dict[str, Any]:
    project = repo.get_project(int(state["project_id"]))
    if project is None:
        raise NotFound("project not found")
    root = paths.resolve_root(project["path"])
    query = state.get("query") or ""
    # Node config is read per run so a change in the workflow panel applies to the
    # very next turn; a bad stored row must not break the turn, hence the fallback.
    config = _node_config("prepare")
    top_k = max(1, min(20, int(config.get("retrieval_top_k") or 6)))

    # Last turn's prompt was close to the usable budget: fold the oldest turns
    # into a summary before building this prompt. Failures only mean the
    # selection below has less room, never that the question goes unanswered.
    conversation_id = state.get("conversation_id")
    last_usage = state.get("last_usage")
    if conversation_id and isinstance(last_usage, dict):
        used = last_usage.get("input_tokens")
        chat = model_config.load_settings().chat
        budget = token_est.prompt_budget(chat.context_window, chat.max_tokens)
        if isinstance(used, int) and used >= int(budget * context_summary.AUTO_COMPRESS_PCT / 100):
            _emit({"type": "status", "stage": "summarize", "detail": "上下文接近上限，正在压缩较早对话"})
            checkpoint_messages = list(state.get("messages") or [])
            context_summary.auto_compress(
                str(conversation_id),
                used,
                budget,
                tool_digest_loader=lambda start, end: context_select.tool_digest(
                    checkpoint_messages, start, end
                ),
            )
    # Snippet conversations look only at the selected code unless the user turned
    # on "联系上下文": retrieving neighbours made the answer drift into other files.
    snippet = state.get("mode") == "snippet" and bool(state.get("file_path"))
    use_context = bool(state.get("use_context"))
    retrieve = bool(query.strip()) and (not snippet or use_context)

    _emit({"type": "status", "stage": "retrieve", "detail": "检索相关代码" if retrieve else "读取选中的代码"})

    chunks: list[dict[str, Any]] = []
    if retrieve:
        if snippet:
            found = hybrid.search(int(state["project_id"]), query, top_k=top_k)
            same_file = [c for c in found if c["path"] == state["file_path"]]
            chunks = same_file or found[:4]
        else:
            chunks = hybrid.search(int(state["project_id"]), query, top_k=top_k)

    # Keep the prompt context broad enough to answer, while showing only its
    # strongest source locations in the chat UI.
    citations = [_citation_from_chunk(c) for c in chunks][:4]
    for citation in citations:
        _emit({"type": "citation", **citation})

    branch = None
    if config.get("include_git_branch", True):
        try:
            status = git_service.current_state(root)
            if status.get("is_repo"):
                branch = status.get("branch")
        except Exception:  # pragma: no cover - git is optional
            branch = None

    selected_code = state.get("selected_code")
    if not selected_code and snippet:
        selected_code = _read_snippet(root, state["file_path"], state.get("start_line"), state.get("end_line"))

    # Graph context: when the turn came from a node ("ask about this"), render its
    # neighbourhood. When it did not, a structural hit for the question is still
    # useful alongside the vector hits — the two retrieve different things
    # (literal similarity vs. actual connections), so this adds rather than
    # replaces.
    graph_context = ""
    anchor = state.get("graph_anchor")
    try:
        if anchor:
            graph_context = graph_service.context_for_node(
                int(state["project_id"]),
                root,
                anchor,
                depth=int(config.get("graph_depth") or 2),
                token_budget=int(config.get("graph_token_budget") or 1200),
            )
        elif bool(config.get("include_graph_context", True)) and query.strip():
            graph_context = graph_service.context_for_question(
                int(state["project_id"]),
                root,
                query,
                mode=str(config.get("graph_mode") or "bfs"),
                depth=int(config.get("graph_depth") or 3),
                token_budget=int(config.get("graph_token_budget") or 1200),
            )
    except Exception:  # pragma: no cover - the graph is an enhancement, not a requirement
        log.warning("could not build graph context", exc_info=True)
        graph_context = ""

    system = prompts.build_system_prompt(
        mode=state.get("mode") or "project",
        file_path=state.get("file_path"),
        start_line=state.get("start_line"),
        end_line=state.get("end_line"),
        selected_code=selected_code,
        context=hybrid.context_for_prompt(chunks),
        graph_context=graph_context,
        project_name=project["name"],
        git_branch=branch,
        use_context=use_context,
        extra_prompt=_extra_prompt(),
        custom_system_prompt=model_config.load_settings().chat.system_prompt,
        custom_qa_prompt=model_config.load_settings().chat.qa_prompt,
    )
    node_config.record_run(
        "prepare",
        last_chunks=len(chunks),
        last_top_k=top_k,
        last_graph_chars=len(graph_context),
    )
    return {
        "system": system,
        "context": hybrid.context_for_prompt(chunks),
        "graph_context": graph_context,
        "citations": citations,
        "project_name": project["name"],
        "pending_calls": [],
        "tool_rounds": 0,
        "last_usage": None,
        "turn_output_tokens": 0,
        "model_calls": 0,
    }


def agent(state: AgentState) -> dict[str, Any]:
    _emit({"type": "status", "stage": "plan", "detail": "模型生成回答"})
    config = _node_config("agent")
    started = time.monotonic()
    model = _build_model(config)
    tools = agent_tools.bound_tools()
    bound = model.bind_tools(tools)

    # History is chosen by token budget, not message count: the newest turns and
    # the current question are pinned, older ones join if they fit, and a stored
    # summary replaces the turns it already covers.
    chat = model_config.load_settings().chat
    summary = repo.get_conversation_summary(state["conversation_id"]) if state.get("conversation_id") else None
    system_text = context_select.system_with_summary(state.get("system") or prompts.BASE, summary)
    history_budget = token_est.prompt_budget(chat.context_window, chat.max_tokens)
    history_budget -= token_est.estimate_text_tokens(system_text)
    history_budget -= token_est.estimate_tool_tokens(tools)
    history = context_select.select_history(
        list(state.get("messages") or []),
        budget_tokens=max(1024, history_budget),
        summary=summary,
        keep_recent_turns=4,
    )
    payload: list[AnyMessage] = [
        SystemMessage(content=system_text),
        *history,
    ]

    accumulated, first_token_at, error = _stream_into(bound.stream(payload))
    if (
        error is not None
        and accumulated is None
        and first_token_at is None
        and _looks_like_stream_usage_error(error)
    ):
        # Nothing was shown yet, so one clean retry cannot duplicate output.
        log.warning("provider rejected stream usage; retrying without it")
        try:
            retry_bound = _build_model(config, stream_usage=False).bind_tools(agent_tools.bound_tools())
            accumulated, first_token_at, error = _stream_into(retry_bound.stream(payload))
        except Exception as build_exc:  # pragma: no cover - construction failure
            error = build_exc
    if error is not None:
        log.error("model call failed", exc_info=error)
        node_config.record_run(
            "agent",
            last_duration_ms=_elapsed_ms(started),
            last_error=f"{type(error).__name__}: {error}",
        )
        return {"error": f"{type(error).__name__}: {error}", "pending_calls": []}

    if accumulated is None:
        node_config.record_run("agent", last_duration_ms=_elapsed_ms(started), last_error="model returned no output")
        return {"error": "model returned no output", "pending_calls": []}

    usage = _usage_event(
        accumulated,
        payload,
        started=started,
        first_token_at=first_token_at,
        finished=time.monotonic(),
        config=config,
        state=state,
    )
    _emit(usage)

    message = AIMessage(
        content=accumulated.content,
        tool_calls=list(getattr(accumulated, "tool_calls", []) or []),
        additional_kwargs=getattr(accumulated, "additional_kwargs", {}) or {},
        id=accumulated.id,
    )
    calls = [
        {
            "name": call["name"],
            "args": dict(call.get("args") or {}),
            "id": call.get("id") or f"call-{i}",
        }
        for i, call in enumerate(message.tool_calls)
    ]
    if calls:
        _emit({"type": "status", "stage": "execute", "detail": f"准备执行 {len(calls)} 个工具"})

    rounds = int(state.get("tool_rounds") or 0) + 1
    max_rounds = _max_tool_rounds()
    exhausted = rounds > max_rounds
    if exhausted:
        calls = []
        _emit(
            {
                "type": "status",
                "stage": "summarize",
                "detail": f"工具调用已达上限（{max_rounds} 轮），改为整理已读内容作答",
            }
        )

    node_config.record_run(
        "agent",
        last_tokens=usage["total_tokens"],
        last_ttft_ms=usage["ttft_ms"],
        last_tokens_per_second=usage["tokens_per_second"],
        last_duration_ms=_elapsed_ms(started),
        last_tool_calls=len(calls),
        last_round=rounds,
    )
    return {
        "messages": [message],
        "pending_calls": calls,
        "tool_rounds": rounds,
        "rounds_exhausted": exhausted,
        "last_ai": {"content": _text_of(message), "tool_calls": calls},
        "last_usage": usage,
        "turn_output_tokens": usage["turn_output_tokens"],
        "model_calls": usage["model_calls"],
    }


def run_readonly_batch(state: AgentState) -> dict[str, Any]:
    """Run every queued read-only call in one node execution.

    ``run_one`` deliberately does one call per node run so an approval cannot
    replay a side effect. Read-only calls have no side effect to replay, so this
    node runs the whole batch at once: exploring a graph otherwise costs one full
    model round trip per lookup.
    """
    calls = list(state.get("pending_calls") or [])
    if not calls:
        return {"pending_calls": []}

    project = repo.get_project(int(state["project_id"]))
    if project is None:
        raise NotFound("project not found")
    root = paths.resolve_root(project["path"])

    messages: list[AnyMessage] = []
    citations = list(state.get("citations") or [])
    for call in calls:
        name = call["name"]
        args = call.get("args") or {}
        call_id = call.get("id") or f"call-{len(messages)}"
        _emit({"type": "tool_call", "name": name, "args": args, "call_id": call_id})
        result = agent_tools.run_tool(name, args, root, int(state["project_id"]))
        ok = not result.startswith(("工具执行失败", "工具执行异常", "已拒绝执行"))
        summary = result.splitlines()[0][:200] if result else ""
        _emit({"type": "tool_result", "call_id": call_id, "ok": ok, "summary": summary})
        messages.append(ToolMessage(content=result, tool_call_id=call_id))

        if name == "read_file" and ok:
            try:
                start = int(args.get("start_line") or 1)
                end = int(args.get("end_line") or start)
                citations.append(
                    {"path": str(args["path"]), "start_line": start, "end_line": end, "symbol": None}
                )
                _emit({"type": "citation", **citations[-1]})
            except Exception:  # pragma: no cover - a bad citation line is not worth failing
                pass

    node_config.record_run("run_readonly_batch", last_calls=len(calls))
    return {
        "messages": messages,
        "pending_calls": [],
        "citations": _dedupe_citations(citations),
    }


def run_one(state: AgentState) -> dict[str, Any]:
    calls = list(state.get("pending_calls") or [])
    if not calls:
        return {"messages": []}
    call = calls[0]
    rest = calls[1:]
    name = call["name"]
    args = call.get("args") or {}
    call_id = call.get("id") or "call-0"

    project = repo.get_project(int(state["project_id"]))
    if project is None:
        raise NotFound("project not found")
    root = paths.resolve_root(project["path"])
    session_approvals = list(state.get("session_approvals") or [])
    config = _node_config("run_one")

    approved = name not in agent_tools.DANGEROUS_TOOLS or name in session_approvals
    readonly = name in READONLY_TOOLS
    if readonly and bool(config.get("auto_approve_readonly_tools", True)):
        # Read-only tools never interrupt today (they are not in DANGEROUS_TOOLS),
        # so this is a future-proof switch, not a behaviour change: when it is on
        # the call counts as pre-approved and no prompt could ever appear.
        approved = True
    elif readonly:
        # Turning it off only records that the call ran unreviewed; asking for
        # approval on every list_files would make the agent unusable.
        log.debug("read-only tool %s ran without auto approval", name)

    if name in ("run_command", "write_file") and not approved:
        # "总是允许" rules persist per project: a command glob for run_command,
        # a path glob for write_file (both are matched by match_rule).
        subject = str(args.get("command") or "") if name == "run_command" else str(args.get("path") or "")
        try:
            rule = agent_tools.match_rule(subject, repo.list_rules(int(state["project_id"])))
            approved = rule is not None
        except Exception:  # pragma: no cover
            approved = False

    if not approved:
        payload = agent_tools.preview_for_approval(name, args, root)
        interrupt_payload = {
            "id": call_id,
            "kind": "write_file" if name == "write_file" else "run_command",
            "payload": {**payload, "tool_call_id": call_id},
        }
        _emit_interrupt(state["conversation_id"], interrupt_payload)
        decision = interrupt(interrupt_payload)
        _forget_interrupt(state["conversation_id"], call_id)
        action = (decision or {}).get("decision", "deny")
        note = (decision or {}).get("note")
        repo.add_approval(state["conversation_id"], call_id, interrupt_payload["kind"], action, note)
        if action in ("deny", "cancelled"):
            text = (
                "用户拒绝了这次操作"
                + (f"（{note}）" if note else "")
                + "。请换一种不需要该操作的方式，或说明需要用户手动完成。"
            )
            _emit({"type": "tool_result", "call_id": call_id, "ok": False, "summary": "用户拒绝"})
            return {
                "messages": [ToolMessage(content=text, tool_call_id=call_id)],
                "pending_calls": rest,
                "session_approvals": session_approvals,
            }
        if action == "approve_session":
            # Session-scoped: every later call of the same tool skips the prompt.
            session_approvals.append(name)
        if action == "approve_always":
            # Persisted rule for this exact subject. Deliberately NOT added to
            # session_approvals: "总是允许" is narrower than "本会话允许" and must
            # not silently unlock unrelated paths/commands.
            pattern = (decision or {}).get("remember_pattern")
            if not pattern:
                pattern = str(args.get("command") or "") if name == "run_command" else str(args.get("path") or "")
            if pattern:
                with contextlib.suppress(Exception):  # pragma: no cover - rule is a convenience
                    repo.create_rule(
                        int(state["project_id"]),
                        pattern=pattern,
                        scope="always",
                        needs_confirm=False,
                    )

    _emit(
        {
            "type": "tool_call",
            "name": name,
            "args": args,
            "call_id": call_id,
        }
    )
    result = agent_tools.run_tool(name, args, root, int(state["project_id"]))
    ok = not result.startswith(("工具执行失败", "工具执行异常", "已拒绝执行"))
    summary = result.splitlines()[0][:200] if result else ""
    _emit({"type": "tool_result", "call_id": call_id, "ok": ok, "summary": summary})
    node_config.record_run(
        "run_one",
        last_tool=name,
        last_ok=ok,
        last_round=int(state.get("tool_rounds") or 0),
        remaining_calls=len(rest),
    )

    citations = list(state.get("citations") or [])
    if name == "read_file" and ok:
        try:
            start = int(args.get("start_line") or 1)
            end = int(args.get("end_line") or start)
            citations.append({"path": str(args["path"]), "start_line": start, "end_line": end, "symbol": None})
            _emit({"type": "citation", **citations[-1]})
        except Exception:  # pragma: no cover
            pass

    return {
        "messages": [ToolMessage(content=result, tool_call_id=call_id)],
        "pending_calls": rest,
        "session_approvals": session_approvals,
        "citations": _dedupe_citations(citations),
    }


EXHAUSTED_SUMMARY_PROMPT = (
    "工具调用次数已经用完，这一轮还没有给出回答。不要再调用工具，请直接根据上面已经读到的内容作答；"
    "如果确实缺少信息，就说明还缺什么，并给出目前能确认的结论。"
)


def _text_only_history(messages: list[AnyMessage]) -> list[AnyMessage]:
    """History with the tool traffic stripped.

    The summary retry runs a model with no tools bound, so replaying assistant
    messages that carry ``tool_calls`` (and the ``ToolMessage`` answers to them)
    would be rejected by strict providers, and is meaningless without the tools.
    """
    kept: list[AnyMessage] = []
    for message in messages:
        if isinstance(message, ToolMessage):
            continue
        if isinstance(message, AIMessage):
            text = _text_of(message).strip()
            if text:
                kept.append(AIMessage(content=text))
            continue
        if isinstance(message, SystemMessage):
            continue
        kept.append(message)
    return kept


def _tool_digest(messages: list[AnyMessage], *, limit: int = 12, chars: int = 700) -> str:
    """Compact recap of what the tools returned, keeping the retry grounded."""
    parts: list[str] = []
    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        body = _text_of(message).strip()
        if body:
            parts.append(body[:chars])
    return "\n\n".join(parts[-limit:])


def _summary_after_exhausted_rounds(state: AgentState) -> str:
    """One tool-free call so a turn cut off by the round cap still answers.

    Running out of ``max_tool_rounds`` used to end the turn on an assistant
    message that only carried ``tool_calls``. ``finalize`` then found no text at
    all and replaced a turn that had already read plenty of files with the
    generic "no valid content" apology. Asking once more, without tools, turns
    that dead end into the answer the user was waiting for.
    """
    messages = list(state.get("messages") or [])
    config = _node_config("agent")
    try:
        # Same model settings as the turn that produced these messages: the
        # finalize node has no model/temperature/max_tokens of its own. Usage is
        # estimated here: the retry is a rescue, not worth a stream_options retry.
        model = _build_model(config, stream_usage=False)
    except Exception:  # pragma: no cover - a broken config keeps the apology path
        log.warning("could not build a model for the exhausted-round summary", exc_info=True)
        return ""

    payload: list[AnyMessage] = [
        SystemMessage(content=state.get("system") or prompts.BASE),
        *_text_only_history(_history_window(messages)),
    ]
    digest = _tool_digest(messages)
    if digest:
        payload.append(HumanMessage(content=f"本轮已经读到的内容摘录：\n\n{digest}"))
    payload.append(HumanMessage(content=EXHAUSTED_SUMMARY_PROMPT))

    # Stream the retry like a normal answer: the user has already waited through
    # the whole tool loop, and a silent pause followed by a wall of text reads as
    # a hang. ``_emit`` is the same channel ``agent`` uses for its tokens.
    started = time.monotonic()
    accumulated, first_token_at, error = _stream_into(model.stream(payload))
    if error is not None:
        log.warning("exhausted-round summary call failed", exc_info=error)
        return ""
    if accumulated is not None:
        _emit(
            _usage_event(
                accumulated,
                payload,
                started=started,
                first_token_at=first_token_at,
                finished=time.monotonic(),
                config=config,
                state=state,
                kind="summary",
                tools_bound=False,
            )
        )
    return _text_of(accumulated).strip()


def finalize(state: AgentState) -> dict[str, Any]:
    messages = list(state.get("messages") or [])
    last_ai = None
    text_carrying_ai = None
    for message in reversed(messages):
        if not isinstance(message, AIMessage):
            continue
        if not message.tool_calls:
            last_ai = message
            break
        # A message that asked for tools can still carry text; keep the newest
        # one as a fallback for turns that never reached a plain answer.
        if text_carrying_ai is None and _text_of(message).strip():
            text_carrying_ai = message
    exhausted = bool(state.get("rounds_exhausted"))
    # A message that carried tool_calls was on its way to another tool, not to an
    # answer, so its text is a preamble ("我先看一下项目结构"). Only an exhausted
    # turn may fall back to it; on any other path (for example the provider failed
    # mid-turn) serving the preamble would hide the failure from the user.
    chosen = last_ai if last_ai is not None else (text_carrying_ai if exhausted else None)
    text = _text_of(chosen) if chosen is not None else ""
    citations = _dedupe_citations(list(state.get("citations") or []))
    meta: dict[str, Any] = {"stages": ["retrieve", "plan", "execute", "summarize"]}
    last_usage = state.get("last_usage")
    if isinstance(last_usage, dict):
        # Kept per message so the statistics survive a reload, not just the stream.
        meta["usage"] = last_usage
    # A message that carried tool_calls was on its way to another tool, not to an
    # answer: its text is a preamble ("我先看一下项目结构"), so an exhausted turn
    # must still summarise instead of handing that preamble over as the answer.
    answered_plainly = last_ai is not None and text.strip()
    if exhausted and not answered_plainly:
        summary = _summary_after_exhausted_rounds(state)
        if summary.strip():
            text = summary
    if not text.strip():
        if exhausted:
            text = (
                f"抱歉，工具调用已达上限（{_max_tool_rounds()} 轮），这一轮没能给出完整回答。"
                "可以把问题拆小一些再问，或调高 agent 节点的 max_tool_rounds 后重试。"
            )
            _emit({"type": "error", "detail": "tool rounds exhausted"})
        else:
            text = "抱歉，这一轮没有生成有效内容，请重试或把问题描述得更具体一些。"
            _emit({"type": "error", "detail": "empty model output"})
    saved = repo.add_message(state["conversation_id"], "assistant", text, citations=citations or None, meta=meta)
    _emit({"type": "message", "message": saved})
    config = _node_config("finalize")
    retitled = False
    if bool(config.get("auto_retitle", True)):
        retitled = _retitle_placeholder(state["conversation_id"], text)
    node_config.record_run("finalize", last_chars=len(text), last_citations=len(citations), retitled=retitled)
    return {"citations": citations}


def _retitle_placeholder(conversation_id: str, answer: str) -> bool:
    """Replace an auto-generated title with one that names the knowledge point.

    A conversation is created before the user has asked anything, so its title is
    a placeholder ("关于 README.md 第 357-359 行", "全项目对话"). Once an answer
    exists, the first line of it says what the session is actually about. User
    renames are never overwritten — only the app's own placeholders are.

    Returns whether the title actually changed.
    """
    try:
        conversation = repo.get_conversation(conversation_id)
        if conversation is None or not notegen.is_auto_title(conversation.get("title")):
            return False
        title = notegen.title_for_conversation(conversation_id, answer)
        if not title:
            return False
        repo.rename_conversation(conversation_id, title)
        _emit({"type": "status", "stage": "title", "detail": title})
        return True
    except Exception:  # a nicer title is never worth failing the turn
        log.warning("conversation retitle failed", exc_info=True)
        return False


# --------------------------------------------------------------------------- #
# graph
# --------------------------------------------------------------------------- #
def _after_agent(state: AgentState) -> str:
    if state.get("error"):
        return "finalize"
    calls = state.get("pending_calls") or []
    if not calls:
        return "finalize"
    # Everything the model asked for is side-effect free, so the whole batch can
    # run in one node instead of one model round trip per lookup.
    if all(call.get("name") in READONLY_TOOLS for call in calls):
        return "run_readonly_batch"
    return "run_one"


def _after_tool(state: AgentState) -> str:
    if state.get("pending_calls"):
        return "run_one"
    return "agent"


def _after_batch(state: AgentState) -> str:
    # The batch always drains ``pending_calls``, so this always returns to the
    # model; the conditional edge is kept explicit for symmetry with _after_tool.
    if state.get("pending_calls"):
        return "run_readonly_batch"
    return "agent"


_compiled = None


def build_graph():
    global _compiled
    if _compiled is not None:
        return _compiled
    graph = StateGraph(AgentState)
    graph.add_node("ensure_graph", ensure_graph)
    graph.add_node("prepare", prepare)
    graph.add_node("agent", agent)
    graph.add_node("run_readonly_batch", run_readonly_batch)
    graph.add_node("run_one", run_one)
    graph.add_node("finalize", finalize)

    graph.add_edge(START, "ensure_graph")
    graph.add_edge("ensure_graph", "prepare")
    graph.add_edge("prepare", "agent")
    graph.add_conditional_edges(
        "agent",
        _after_agent,
        {
            "run_readonly_batch": "run_readonly_batch",
            "run_one": "run_one",
            "finalize": "finalize",
        },
    )
    graph.add_conditional_edges(
        "run_readonly_batch",
        _after_batch,
        {"run_readonly_batch": "run_readonly_batch", "agent": "agent"},
    )
    graph.add_conditional_edges("run_one", _after_tool, {"run_one": "run_one", "agent": "agent"})
    graph.add_edge("finalize", END)
    _compiled = graph.compile(checkpointer=checkpoints.get_saver())
    return _compiled


def _config(conversation_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": conversation_id}}


def tool_digest_for(conversation_id: str, start_turn: int, end_turn: int) -> str:
    """Tool-call recap for compression, read from the conversation checkpoint.

    The manual compression route has no graph state in hand; this loads it so the
    summary can still mention the files read and commands run while covering
    those turns. Any failure yields an empty digest, never a failed compression.
    """
    try:
        snapshot = build_graph().get_state(_config(conversation_id))
        messages = list(snapshot.values.get("messages") or []) if snapshot.values else []
    except Exception:  # pragma: no cover - compression still works without it
        log.warning("could not read checkpoint for tool digest", exc_info=True)
        return ""
    return context_select.tool_digest(messages, start_turn, end_turn)


# --------------------------------------------------------------------------- #
# public API used by the SSE routes
# --------------------------------------------------------------------------- #
def start_turn(
    conversation_id: str,
    text: str,
    use_context: bool = False,
    graph_anchor: str | None = None,
) -> Iterator[dict[str, Any]]:
    conversation = repo.get_conversation(conversation_id)
    if conversation is None:
        raise NotFound("conversation not found")
    try:
        model_config.build_chat_model()
    except ConfigMissing:
        raise

    repo.add_message(conversation_id, "user", text, meta={"graph_anchor": graph_anchor} if graph_anchor else None)
    user_message = HumanMessage(content=text)

    snapshot = build_graph().get_state(_config(conversation_id))
    has_history = bool(snapshot.values.get("messages")) if snapshot.values else False

    inputs: dict[str, Any]
    if has_history:
        inputs = {
            "messages": [user_message],
            "query": text,
            "use_context": use_context,
            "graph_anchor": graph_anchor,
            "citations": [],
            "error": None,
        }
    else:
        inputs = {
            "messages": [user_message],
            "query": text,
            "use_context": use_context,
            "graph_anchor": graph_anchor,
            "graph_context": "",
            "project_id": int(conversation["project_id"]),
            "conversation_id": conversation_id,
            "mode": conversation.get("mode") or "snippet",
            "file_path": conversation.get("file_path"),
            "start_line": conversation.get("start_line"),
            "end_line": conversation.get("end_line"),
            "selected_code": conversation.get("selected_code"),
            "citations": [],
            "session_approvals": [],
            "tool_rounds": 0,
            "error": None,
        }
    yield from _stream(inputs, conversation_id)


def resume_turn(
    conversation_id: str,
    interrupt_id: str,
    decision: str,
    remember_pattern: str | None = None,
    note: str | None = None,
) -> Iterator[dict[str, Any]]:
    conversation = repo.get_conversation(conversation_id)
    if conversation is None:
        raise NotFound("conversation not found")
    payload = {"decision": decision, "remember_pattern": remember_pattern, "note": note}
    yield from _stream(Command(resume=payload), conversation_id)


def _stream(inputs: Any, conversation_id: str) -> Iterator[dict[str, Any]]:
    graph = build_graph()
    config = _config(conversation_id)
    try:
        for event in graph.stream(inputs, config=config, stream_mode="custom"):
            if isinstance(event, dict):
                yield event
    except Exception as exc:
        log.exception("agent stream failed")
        yield {"type": "error", "detail": f"{type(exc).__name__}: {exc}"[:400]}
    yield {"type": "done"}


def pending_interrupt(conversation_id: str) -> dict[str, Any] | None:
    """Return the approval request waiting for this thread, if any."""
    try:
        snapshot = build_graph().get_state(_config(conversation_id))
    except Exception:  # pragma: no cover
        return None
    tasks = getattr(snapshot, "tasks", None) or ()
    for task in tasks:
        for item in getattr(task, "interrupts", ()) or ():
            value = getattr(item, "value", None)
            if isinstance(value, dict) and value.get("id"):
                return value
    return None


def reset_thread(conversation_id: str) -> None:
    with contextlib.suppress(Exception):  # pragma: no cover - best effort cleanup
        checkpoints.delete_thread(conversation_id)
