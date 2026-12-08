"""Model catalogue lookup for the configured provider endpoint.

The settings screen asks "which models does this base URL + API key expose?".
OpenAI-compatible gateways answer ``GET {base}/v1/models``; Anthropic answers
``GET {base}/v1/models`` with its own headers. Most responses carry no context
window, so a small preset table fills the gap and the user can always override
it in the settings form.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.errors import InvalidInput

DEFAULT_CONTEXT_WINDOW = 131_072
MIN_CONTEXT_WINDOW = 8_192
MAX_CONTEXT_WINDOW = 2_000_000

CACHE_TTL_SECONDS = 300.0
REQUEST_TIMEOUT_SECONDS = 8.0

# Most specific prefixes first: "gpt-4.1" must win over a bare "gpt-4" entry.
_PRESETS: tuple[tuple[str, int], ...] = (
    ("gpt-4.1", 1_047_576),
    ("gpt-5", 400_000),
    ("gpt-4o", 131_072),
    ("gpt-4-turbo", 131_072),
    ("o1", 200_000),
    ("o3", 200_000),
    ("o4", 200_000),
    ("claude", 200_000),
    ("gemini", 1_048_576),
    ("deepseek", 131_072),
    ("qwen", 131_072),
    ("qwq", 131_072),
    ("kimi", 262_144),
    ("moonshot", 131_072),
    ("glm", 131_072),
    ("minimax", 204_800),
    ("doubao", 262_144),
    ("llama", 131_072),
    ("mistral", 131_072),
    ("mixtral", 131_072),
    ("grok", 131_072),
)

_cache: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]]]] = {}
_cache_lock = threading.Lock()


def preset_context_window(model_id: str) -> int | None:
    """Best-effort window for a model id whose API response omits one."""
    name = (model_id or "").strip().lower()
    if not name:
        return None
    for prefix, window in _PRESETS:
        if prefix in name:
            return window
    return None


def clamp_context_window(value: int) -> int:
    return max(MIN_CONTEXT_WINDOW, min(MAX_CONTEXT_WINDOW, int(value)))


def normalize_base(protocol: str, base_url: str | None) -> str:
    """Turn the user's base URL into the root the ``/models`` path hangs off."""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        base = "https://api.anthropic.com" if protocol == "anthropic" else "https://api.openai.com"
    if protocol == "anthropic":
        return base if base.endswith("/v1") else f"{base}/v1"
    # OpenAI-compatible gateways (OpenAI, Ollama, vLLM, LiteLLM, DeepSeek, ...)
    # mount the API under /v1. Gateways that publish their own base (Google's
    # ``/v1beta/openai``, Azure-style paths) end in a segment we must not touch.
    if base.endswith("/v1") or "/v1/" in base or base.endswith("/openai"):
        return base
    return f"{base}/v1"


def _headers(protocol: str, api_key: str) -> dict[str, str]:
    if protocol == "anthropic":
        return {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    return {"Authorization": f"Bearer {api_key}"}


def _proxy_url(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return None
    for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        value = os.environ.get(key)
        if value and value.strip():
            return value.strip()
    return None


def _client(url: str) -> httpx.Client:
    """A client that cannot be broken by unrelated proxy variables.

    ``trust_env`` is off because httpx 0.28 rejects bracket IPv6 entries in
    ``NO_PROXY`` (``[::1]``) while building its default mounts, which would make
    model discovery fail over an unrelated shell setting. Proxy variables are
    applied explicitly instead, and loopback endpoints are never proxied.
    """
    options: dict[str, Any] = {"timeout": REQUEST_TIMEOUT_SECONDS, "trust_env": False}
    proxy = _proxy_url(url)
    if proxy:
        try:
            return httpx.Client(proxy=proxy, **options)
        except Exception:  # malformed proxy value: fall back to a direct call
            pass
    return httpx.Client(**options)


def _get_json(url: str, headers: dict[str, str]) -> Any:
    """Isolated so tests can stub the network without a live provider."""
    with _client(url) as client:
        response = client.get(url, headers=headers)
    if response.status_code >= 400:
        raise InvalidInput(f"模型列表接口返回 {response.status_code}：{_error_detail(response)}"[:400])
    try:
        return response.json()
    except ValueError as exc:
        raise InvalidInput("模型列表接口返回的不是 JSON") from exc


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return (response.text or "").strip()[:200]
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error)[:200]
        if error:
            return str(error)[:200]
        if body.get("detail"):
            return str(body["detail"])[:200]
    return str(body)[:200]


def _context_window(item: dict[str, Any]) -> int | None:
    """Read whichever field this gateway uses for the model's window."""
    nested = item.get("top_provider")
    meta = item.get("meta")
    candidates = (
        item.get("context_length"),
        item.get("context_window"),
        item.get("max_model_len"),
        item.get("max_input_tokens"),
        nested.get("context_length") if isinstance(nested, dict) else None,
        meta.get("n_ctx_train") if isinstance(meta, dict) else None,
    )
    for value in candidates:
        try:
            window = int(value)
        except (TypeError, ValueError):
            continue
        if window >= MIN_CONTEXT_WINDOW:
            return clamp_context_window(window)
    return None


def _entry(item: Any) -> dict[str, Any] | None:
    if isinstance(item, str):
        model_id = item.strip()
        if not model_id:
            return None
        window = preset_context_window(model_id)
        return {
            "id": model_id,
            "owned_by": None,
            "context_window": window,
            "context_source": "preset" if window else None,
        }
    if not isinstance(item, dict):
        return None
    model_id = item.get("id") or item.get("model") or item.get("name")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    model_id = model_id.strip()
    window = _context_window(item)
    source = "api"
    if window is None:
        window = preset_context_window(model_id)
        source = "preset" if window else None
    owned_by = item.get("owned_by") or item.get("provider") or item.get("display_name")
    return {
        "id": model_id,
        "owned_by": str(owned_by) if owned_by else None,
        "context_window": window,
        "context_source": source if window else None,
    }


def _payload_items(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "models"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def list_models(protocol: str, base_url: str | None, api_key: str) -> list[dict[str, Any]]:
    """Models exposed by one endpoint, newest call cached for a few minutes."""
    if not api_key:
        raise InvalidInput("api key not configured")
    base = normalize_base(protocol, base_url)
    key = (protocol, base, hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16])
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and cached[0] > now:
            return [dict(entry) for entry in cached[1]]

    try:
        payload = _get_json(f"{base}/models", _headers(protocol, api_key))
    except InvalidInput:
        raise
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise InvalidInput(f"无法连接模型列表接口：{type(exc).__name__}: {exc}"[:300]) from exc

    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    for item in _payload_items(payload):
        entry = _entry(item)
        if entry is None or entry["id"] in seen:
            continue
        seen.add(entry["id"])
        entries.append(entry)
    entries.sort(key=lambda entry: entry["id"].lower())

    with _cache_lock:
        _cache[key] = (now + CACHE_TTL_SECONDS, entries)
    return [dict(entry) for entry in entries]


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
