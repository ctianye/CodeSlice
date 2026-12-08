"""Model catalogue lookup and the context-window setting."""

from __future__ import annotations

import pytest

from app.models import catalog
from app.models import config as model_config


@pytest.fixture(autouse=True)
def _clear_catalog_cache():
    catalog.clear_cache()
    yield
    catalog.clear_cache()


def test_normalize_base_handles_gateways():
    assert catalog.normalize_base("openai-compatible", None) == "https://api.openai.com/v1"
    assert catalog.normalize_base("openai-compatible", "http://localhost:11434") == "http://localhost:11434/v1"
    assert catalog.normalize_base("openai-compatible", "https://host/v1/") == "https://host/v1"
    # Google's OpenAI-compatible surface has no /v1 segment to append.
    google = "https://generativelanguage.googleapis.com/v1beta/openai"
    assert catalog.normalize_base("openai-compatible", google) == google
    assert catalog.normalize_base("anthropic", None) == "https://api.anthropic.com/v1"
    assert catalog.normalize_base("anthropic", "https://proxy/anthropic") == "https://proxy/anthropic/v1"


def test_preset_context_window_is_substring_based():
    assert catalog.preset_context_window("deepseek-chat") == 131_072
    assert catalog.preset_context_window("claude-sonnet-4") == 200_000
    assert catalog.preset_context_window("gpt-4.1-mini") == 1_047_576
    assert catalog.preset_context_window("unknown-model") is None


def test_list_models_parses_windows_and_headers(monkeypatch):
    seen: dict[str, object] = {}

    def fake_get(url, headers):
        seen["url"] = url
        seen["headers"] = headers
        return {
            "object": "list",
            "data": [
                {"id": "deepseek-chat", "owned_by": "deepseek"},
                {"id": "custom-model", "context_length": 262_144},
                {"id": "vllm-model", "max_model_len": 32_768},
                {"id": "deepseek-chat", "owned_by": "duplicate"},
            ],
        }

    monkeypatch.setattr(catalog, "_get_json", fake_get)
    models = catalog.list_models("openai-compatible", "https://api.deepseek.com", "sk-test")

    assert seen["url"] == "https://api.deepseek.com/v1/models"
    assert seen["headers"] == {"Authorization": "Bearer sk-test"}
    by_id = {model["id"]: model for model in models}
    assert by_id["deepseek-chat"]["context_window"] == 131_072
    assert by_id["deepseek-chat"]["context_source"] == "preset"
    assert by_id["custom-model"]["context_window"] == 262_144
    assert by_id["custom-model"]["context_source"] == "api"
    assert by_id["vllm-model"]["context_window"] == 32_768
    assert len(models) == 3  # duplicate id collapsed


def test_list_models_uses_anthropic_headers(monkeypatch):
    seen: dict[str, object] = {}

    def fake_get(url, headers):
        seen["url"] = url
        seen["headers"] = headers
        # Anthropic's payload has no window field.
        return {"data": [{"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"}]}

    monkeypatch.setattr(catalog, "_get_json", fake_get)
    models = catalog.list_models("anthropic", None, "sk-ant")

    assert seen["url"] == "https://api.anthropic.com/v1/models"
    assert seen["headers"] == {"x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}
    assert models == [
        {
            "id": "claude-sonnet-4-5",
            "owned_by": "Claude Sonnet 4.5",
            "context_window": 200_000,
            "context_source": "preset",
        }
    ]


def test_list_models_is_cached(monkeypatch):
    calls = {"n": 0}

    def fake_get(url, headers):
        calls["n"] += 1
        return {"data": [{"id": "m"}]}

    monkeypatch.setattr(catalog, "_get_json", fake_get)
    assert catalog.list_models("openai-compatible", "https://host", "k")
    assert catalog.list_models("openai-compatible", "https://host", "k")
    assert calls["n"] == 1


def test_settings_expose_and_accept_context_window(client):
    initial = client.get("/api/settings/model").json()["chat"]
    assert initial["context_window"] == catalog.DEFAULT_CONTEXT_WINDOW

    saved = client.put(
        "/api/settings/model",
        json={"chat": {"context_window": 1_000_000}},
    )
    assert saved.status_code == 200
    assert saved.json()["chat"]["context_window"] == 1_000_000
    assert model_config.load_settings().chat.context_window == 1_000_000

    out_of_range = client.put("/api/settings/model", json={"chat": {"context_window": 4096}})
    assert out_of_range.status_code == 422

    client.put("/api/settings/model", json={"chat": {"context_window": catalog.DEFAULT_CONTEXT_WINDOW}})


def test_models_endpoint_uses_saved_key(client, monkeypatch):
    monkeypatch.setattr(model_config, "get_api_key", lambda slot: "sk-saved")
    monkeypatch.setattr(
        catalog,
        "list_models",
        lambda protocol, base_url, api_key: [{"id": "a", "context_window": 131_072}],
    )
    resp = client.post("/api/settings/models", json={})
    assert resp.status_code == 200
    assert resp.json()["count"] == 1


def test_models_endpoint_requires_a_key(client, monkeypatch):
    monkeypatch.setattr(model_config, "get_api_key", lambda slot: None)
    resp = client.post("/api/settings/models", json={})
    assert resp.status_code == 400
    assert "api key" in resp.json()["detail"]
