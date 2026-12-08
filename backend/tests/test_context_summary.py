"""Summary compression: storage, incremental folding and the HTTP surface."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.errors import InvalidInput
from app.services import context_summary
from app.storage import repo


class FakeModel:
    def __init__(self) -> None:
        self.calls: list[list[object]] = []

    def invoke(self, messages):
        self.calls.append(list(messages))
        return SimpleNamespace(content="## 已确认结论\n- 旧对话的结论\n\n## 涉及文件与符号\n- pkg/a.py")


@pytest.fixture
def fake_model(monkeypatch):
    model = FakeModel()
    monkeypatch.setattr(
        context_summary.model_config,
        "build_chat_model",
        lambda **_: model,
    )
    return model


def _seed(conversation: dict, turns: int = 4) -> None:
    for index in range(turns):
        repo.add_message(conversation["id"], "user", f"问题 {index}")
        repo.add_message(conversation["id"], "assistant", f"回答 {index}")


def test_compress_folds_older_turns_and_keeps_raw_messages(conversation, fake_model):
    _seed(conversation, turns=4)
    before = repo.list_messages(conversation["id"])

    result = context_summary.compress(conversation["id"], keep_recent_turns=2)

    assert result["covered_turns"] == 2
    assert result["covered_messages"] == 4
    assert "已确认结论" in result["summary_md"]
    assert repo.get_conversation_summary(conversation["id"]) is not None
    # Compression never deletes history: the UI still shows every turn.
    assert len(repo.list_messages(conversation["id"])) == len(before) == 8
    assert len(fake_model.calls) == 1


def test_second_compress_without_new_turns_is_a_noop(conversation, fake_model):
    _seed(conversation, turns=4)
    first = context_summary.compress(conversation["id"], keep_recent_turns=2)
    second = context_summary.compress(conversation["id"], keep_recent_turns=2)
    assert second["covered_turns"] == first["covered_turns"]
    assert len(fake_model.calls) == 1


def test_incremental_compress_feeds_the_previous_summary(conversation, fake_model):
    _seed(conversation, turns=4)
    context_summary.compress(conversation["id"], keep_recent_turns=2)
    _seed_more = ("问题 4", "回答 4")
    repo.add_message(conversation["id"], "user", _seed_more[0])
    repo.add_message(conversation["id"], "assistant", _seed_more[1])

    result = context_summary.compress(conversation["id"], keep_recent_turns=2)

    assert result["covered_turns"] == 3
    source = str(fake_model.calls[-1][-1])
    assert "【已有摘要】" in source
    assert "问题 2" in source
    assert "问题 3" not in source  # still inside the verbatim recent window


def test_compress_refuses_a_short_conversation(conversation, fake_model):
    _seed(conversation, turns=2)
    with pytest.raises(InvalidInput):
        context_summary.compress(conversation["id"], keep_recent_turns=2)
    assert not fake_model.calls


def test_auto_compress_respects_the_budget_threshold(conversation, fake_model):
    _seed(conversation, turns=6)
    assert context_summary.auto_compress(conversation["id"], 50, 100) is None
    assert not fake_model.calls
    seen: list[tuple[int, int]] = []
    assert (
        context_summary.auto_compress(
            conversation["id"],
            95,
            100,
            tool_digest_loader=lambda start, end: seen.append((start, end)) or "",
        )
        is not None
    )
    assert seen == [(1, 2)]
    assert len(fake_model.calls) == 1
    assert context_summary.auto_compress(conversation["id"], 100, 0) is None


def test_restore_removes_the_summary(conversation, fake_model):
    _seed(conversation, turns=4)
    context_summary.compress(conversation["id"], keep_recent_turns=2)
    context_summary.restore(conversation["id"])
    assert repo.get_conversation_summary(conversation["id"]) is None


def test_usage_snapshot_reports_breakdown(conversation, fake_model):
    _seed(conversation, turns=4)
    context_summary.compress(conversation["id"], keep_recent_turns=2)
    snapshot = context_summary.usage_snapshot(conversation["id"])

    assert snapshot["context_window"] > 0
    assert snapshot["turns"] == {"total": 4, "covered": 2, "kept": 2}
    assert snapshot["summary"]["covered_turns"] == 2
    assert snapshot["estimated"]["summary"] > 0
    assert snapshot["estimated"]["tools"] > 0
    assert 0 <= snapshot["last_context_pct"] <= 100


def test_usage_snapshot_separates_actual_from_estimated_counts(conversation):
    repo.add_message(conversation["id"], "user", "q")
    repo.add_message(
        conversation["id"],
        "assistant",
        "a",
        meta={"usage": {"input_tokens": 500, "source": "estimate"}},
    )
    estimated = context_summary.usage_snapshot(conversation["id"])
    assert estimated["last_input_tokens"] is None
    assert estimated["last_usage_tokens"] == 500
    assert estimated["last_usage_source"] == "estimate"

    repo.add_message(
        conversation["id"],
        "assistant",
        "b",
        meta={"usage": {"input_tokens": 900, "source": "provider"}},
    )
    actual = context_summary.usage_snapshot(conversation["id"])
    assert actual["last_input_tokens"] == 900
    assert actual["last_usage_source"] == "provider"


def test_compress_includes_tool_digest(conversation, fake_model):
    _seed(conversation, turns=4)
    seen: list[tuple[int, int]] = []

    def loader(start: int, end: int) -> str:
        seen.append((start, end))
        return "- read_file(pkg/sample.py) → pkg/sample.py:1-30（共 30 行）"

    context_summary.compress(conversation["id"], keep_recent_turns=2, tool_digest_loader=loader)

    assert seen == [(1, 2)]
    source = str(fake_model.calls[-1][-1])
    assert "【工具调用摘录】" in source
    assert "pkg/sample.py:1-30" in source


def test_compress_keeps_working_when_the_digest_loader_fails(conversation, fake_model):
    _seed(conversation, turns=4)

    def boom(start: int, end: int) -> str:
        raise RuntimeError("checkpoint unavailable")

    result = context_summary.compress(conversation["id"], keep_recent_turns=2, tool_digest_loader=boom)
    assert result["covered_turns"] == 2


def test_compress_endpoint_roundtrip(client, conversation, fake_model):
    _seed(conversation, turns=4)
    resp = client.post(
        f"/api/conversations/{conversation['id']}/compress",
        json={"keep_recent_turns": 2},
    )
    assert resp.status_code == 200
    assert resp.json()["covered_turns"] == 2

    context = client.get(f"/api/conversations/{conversation['id']}/context").json()
    assert context["turns"]["covered"] == 2
    assert context["summary"]["covered_turns"] == 2

    assert client.delete(f"/api/conversations/{conversation['id']}/compress").json() == {"ok": True}
    assert client.get(f"/api/conversations/{conversation['id']}/context").json()["summary"] is None


def test_compress_endpoint_uses_checkpoint_tool_digest(client, conversation, fake_model, monkeypatch):
    from app.api import conversations as conversations_api

    monkeypatch.setattr(
        conversations_api.agent_graph,
        "tool_digest_for",
        lambda conversation_id, start, end: "- read_file(pkg/a.py) → 20 行",
    )
    _seed(conversation, turns=4)

    resp = client.post(
        f"/api/conversations/{conversation['id']}/compress",
        json={"keep_recent_turns": 2},
    )
    assert resp.status_code == 200
    source = str(fake_model.calls[-1][-1])
    assert "read_file(pkg/a.py)" in source


def test_compress_endpoint_validates_keep_recent(client, conversation):
    resp = client.post(
        f"/api/conversations/{conversation['id']}/compress",
        json={"keep_recent_turns": 0},
    )
    assert resp.status_code == 422
