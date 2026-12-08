"""Inline AI completion used by the editor's Tab suggestions."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.api.deps import TokenDep
from app.services import completion

router = APIRouter(prefix="/completion", tags=["completion"])


class CompletionBody(BaseModel):
    # The body is the editor buffer around the caret; the path is only prompt
    # context (a language hint), never a filesystem lookup.
    path: str = Field(default="", max_length=500)
    language: str = Field(default="", max_length=50)
    prefix: str = Field(default="", max_length=completion.MAX_PREFIX_CHARS + 2000)
    suffix: str = Field(default="", max_length=completion.MAX_SUFFIX_CHARS + 2000)


@router.post("")
def complete(body: CompletionBody, _: TokenDep) -> dict[str, Any]:
    return completion.complete_code(
        path=body.path,
        language=body.language,
        prefix=body.prefix,
        suffix=body.suffix,
    )
