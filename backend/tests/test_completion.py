"""POST /api/completion：鉴权、上下文边界与回答清洗。"""

from __future__ import annotations

from app.services import completion


class _Reply:
    def __init__(self, content: object) -> None:
        self.content = content


class _FakeModel:
    def __init__(self, content: object) -> None:
        self.content = content
        self.calls: list[list[tuple[str, str]]] = []

    def invoke(self, messages: list[tuple[str, str]]) -> _Reply:
        self.calls.append(messages)
        return _Reply(self.content)


def _stub(monkeypatch, content: object) -> _FakeModel:
    fake = _FakeModel(content)
    monkeypatch.setattr(completion.model_config, "build_chat_model", lambda **kwargs: fake)
    return fake


def test_completion_returns_cleaned_text(client, monkeypatch):
    fake = _stub(monkeypatch, "```python\n    return value\n\n```")
    resp = client.post(
        "/api/completion",
        json={
            "path": "pkg/sample.py",
            "language": "python",
            "prefix": "def answer():\n",
            "suffix": "\n",
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"completion": "    return value"}

    # The prompt carries the caret boundary and the surrounding text.
    system, human = fake.calls[0]
    assert system[0] == "system"
    assert human[0] == "human"
    assert "def answer():" in human[1]
    assert "【光标位置】" in human[1]


def test_completion_drops_suffix_echo(client, monkeypatch):
    """A model that repeats what already follows the caret must not duplicate it."""
    _stub(monkeypatch, "return x")
    resp = client.post(
        "/api/completion",
        json={"path": "a.py", "language": "python", "prefix": "def f():\n    ", "suffix": "return x\n"},
    )
    assert resp.status_code == 200
    assert resp.json()["completion"] == ""


def test_completion_clips_context(monkeypatch):
    """Defence in depth: the service clips even if a caller skips the body limit."""
    fake = _stub(monkeypatch, "pass")
    prefix = "x = 1\n" * 5000
    completion.complete_code(path="a.py", language="python", prefix=prefix, suffix="")
    human = fake.calls[0][1][1]
    assert len(human) < completion.MAX_PREFIX_CHARS + 2000


def test_completion_requires_token(client, monkeypatch):
    _stub(monkeypatch, "pass")
    client.headers.pop("X-Session-Token", None)
    resp = client.post(
        "/api/completion",
        json={"path": "a.py", "language": "python", "prefix": "a", "suffix": ""},
    )
    assert resp.status_code == 401


def test_completion_rejects_empty_buffer(client, monkeypatch):
    _stub(monkeypatch, "pass")
    resp = client.post("/api/completion", json={"path": "a.py", "prefix": "  \n", "suffix": ""})
    assert resp.status_code == 400
    assert "empty buffer" in resp.json()["detail"]


def test_completion_maps_provider_auth_error(client, monkeypatch):
    """Provider failures surface as actionable text, not a bare 500."""

    class _BoomModel:
        def invoke(self, _messages):
            raise type("OpenAIAuthenticationError", (RuntimeError,), {})("401")

    monkeypatch.setattr(completion.model_config, "build_chat_model", lambda **kwargs: _BoomModel())
    resp = client.post(
        "/api/completion",
        json={"path": "a.py", "language": "python", "prefix": "def f():", "suffix": "\n"},
    )
    assert resp.status_code == 502
    assert "鉴权" in resp.json()["detail"]
