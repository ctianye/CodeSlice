"""Model settings, connectivity test and local Ollama embedding presets."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.deps import TokenDep
from app.indexing.indexer import start_index_job
from app.models import catalog, embeddings
from app.models import config as model_config
from app.services import ollama
from app.storage import repo

router = APIRouter(prefix="/settings", tags=["settings"])

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


class ChatBody(BaseModel):
    protocol: str | None = None
    model: str | None = None
    base_url: str | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1024, le=262144)
    context_window: int | None = Field(default=None, ge=catalog.MIN_CONTEXT_WINDOW, le=catalog.MAX_CONTEXT_WINDOW)
    system_prompt: str | None = Field(default=None, max_length=20000)
    qa_prompt: str | None = Field(default=None, max_length=20000)
    note_prompt: str | None = Field(default=None, max_length=20000)
    api_key: str | None = None


class EmbeddingBody(BaseModel):
    model: str | None = None
    base_url: str | None = None
    dimensions: int | None = None
    api_key: str | None = None


class SettingsBody(BaseModel):
    chat: ChatBody | None = None
    embedding: EmbeddingBody | None = None


class ModelsBody(BaseModel):
    """Optional overrides so the list can be tested before saving a config."""

    protocol: str | None = None
    base_url: str | None = None
    api_key: str | None = None


@router.get("/model")
def get_model_settings(_: TokenDep) -> dict[str, Any]:
    return model_config.public_settings()


@router.post("/models")
def list_available_models(body: ModelsBody, _: TokenDep) -> dict[str, Any]:
    """Models under the given (or currently saved) endpoint + key."""
    cfg = model_config.load_settings().chat
    protocol = body.protocol or cfg.protocol
    if protocol not in ("openai-compatible", "anthropic"):
        raise HTTPException(status_code=400, detail=f"unsupported protocol: {protocol}")
    base_url = body.base_url if body.base_url is not None else cfg.base_url
    api_key = (body.api_key or "").strip() or model_config.get_api_key("chat")
    if not api_key:
        raise HTTPException(status_code=400, detail="api key not configured")
    models = catalog.list_models(protocol, base_url, api_key)
    return {"models": models, "count": len(models)}


@router.put("/model")
def put_model_settings(body: SettingsBody, _: TokenDep) -> dict[str, Any]:
    old_embedding = model_config.load_settings().embedding
    payload: dict[str, Any] = {}
    if body.chat is not None:
        payload["chat"] = {k: v for k, v in body.chat.model_dump().items() if v is not None}
    if body.embedding is not None:
        payload["embedding"] = {k: v for k, v in body.embedding.model_dump().items() if v is not None}
    model_config.update_settings(payload)
    if body.chat is not None and body.chat.max_tokens is not None:
        # The runtime agent's node budget must match the visible model setting.
        from app.agent import node_config

        node_config.save_node("agent", {"max_tokens": body.chat.max_tokens})
    new_embedding = model_config.load_settings().embedding
    if body.embedding is not None and new_embedding is not None and embeddings.is_configured():
        old_identity = (old_embedding.model, old_embedding.base_url, old_embedding.dims) if old_embedding else None
        new_identity = (new_embedding.model, new_embedding.base_url, new_embedding.dims)
        if old_identity != new_identity or body.embedding.api_key:
            for project in repo.list_projects():
                start_index_job(int(project["id"]), queue_after_current=True)
    return model_config.public_settings()


@router.delete("/model/key")
def clear_key(_: TokenDep, slot: str = "chat") -> dict[str, bool]:
    model_config.delete_api_key(slot)
    return {"ok": True}


@router.post("/model/test")
def test_model(_: TokenDep) -> dict[str, Any]:
    return model_config.test_model()


class OllamaPullBody(BaseModel):
    # No free-form model name: the service validates against its preset list too,
    # but rejecting here keeps a bad request from ever opening an SSE stream.
    model: str = Field(min_length=1, max_length=120)


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@router.get("/ollama/status")
def ollama_status(_: TokenDep) -> dict[str, Any]:
    """Probe the local Ollama daemon (~1.5s). Always 200, even when absent."""
    return ollama.status()


@router.get("/ollama/pull")
def ollama_pull_status(_: TokenDep) -> dict[str, Any]:
    """Current background pull state, used when the settings panel is reopened."""
    return ollama.pull_status()


@router.post("/ollama/pull")
def ollama_pull(body: OllamaPullBody, _: TokenDep) -> StreamingResponse:
    """Start one background download and stream its progress as SSE."""
    if body.model not in ollama.PRESET_MODELS:
        raise HTTPException(status_code=400, detail=f"unsupported model: {body.model}")
    try:
        ollama.start_pull(body.model)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None

    stream: Iterator[str] = (_sse(event) for event in ollama.stream_pull_status(body.model))
    return StreamingResponse(stream, media_type="text/event-stream", headers=SSE_HEADERS)
