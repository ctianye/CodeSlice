"""Projects, file tree, file content and git endpoints."""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.api.deps import ProjectDep, TokenDep
from app.core.config import settings
from app.core.errors import InvalidInput, NotFound
from app.indexing.indexer import clear_index, start_index_job, stop_project_watcher, watch_project
from app.indexing.languages import EXT_TO_LANGUAGE, detect_language
from app.services import git_service, paths, revisions, scm
from app.storage import repo

router = APIRouter(prefix="/projects", tags=["projects"], dependencies=[])


class ProjectCreate(BaseModel):
    path: str = Field(min_length=1)
    name: str | None = None


@router.post("")
def create_project(body: ProjectCreate, _: TokenDep) -> dict[str, Any]:
    root = paths.resolve_root(body.path)
    existing = repo.find_project_by_path(str(root))
    if existing:
        repo.touch_project(existing["id"])
        return existing
    name = (body.name or root.name or str(root)).strip()
    return repo.create_project(name, str(root))


@router.get("")
def list_projects(_: TokenDep) -> list[dict[str, Any]]:
    return repo.list_projects()


@router.get("/{project_id}")
def get_project(project: ProjectDep, _: TokenDep) -> dict[str, Any]:
    return project


@router.delete("/{project_id}")
def delete_project(project: ProjectDep, _: TokenDep) -> dict[str, bool]:
    stop_project_watcher(project["id"])
    clear_index(project["id"])
    repo.delete_project(project["id"])
    return {"ok": True}


def _build_tree(directory: Path, root: Path, depth: int, level: int = 0) -> list[dict[str, Any]]:
    try:
        entries = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except OSError as exc:
        raise InvalidInput(f"cannot read directory: {exc}") from None

    out: list[dict[str, Any]] = []
    for entry in entries:
        if len(out) >= settings.max_tree_entries:
            break
        if entry.name in paths.DEFAULT_IGNORES or entry.name.startswith(".git"):
            continue
        try:
            is_dir = entry.is_dir()
        except OSError:
            continue
        rel = entry.relative_to(root).as_posix()
        node: dict[str, Any] = {"name": entry.name, "path": rel, "is_dir": is_dir, "children": None}
        if is_dir and level + 1 < depth:
            node["children"] = _build_tree(entry, root, depth, level + 1)
        out.append(node)
    return out


@router.get("/{project_id}/tree")
def get_tree(
    project: ProjectDep,
    _: TokenDep,
    path: str = Query(default=""),
    depth: int = Query(default=2, ge=0, le=4),
) -> list[dict[str, Any]]:
    root = paths.resolve_root(project["path"])
    directory = paths.resolve_in_project(root, path)
    if not directory.is_dir():
        raise InvalidInput(f"not a directory: {path}")
    if depth <= 0:
        return []
    return _build_tree(directory, root, depth)


# 回退到 GB18030 的适用范围：只对明确的文本类文件启用。中文 Windows 上的
# Keil/IAR/Eclipse CDT 默认用 GBK 写 .c/.h，这些源码必须按文本打开；而没有
# NUL 的二进制块（.dat、对象文件）不该被"解码成功"的假象骗成文本。
TEXT_SUFFIXES = set(EXT_TO_LANGUAGE) | {
    ".txt",
    ".text",
    ".log",
    ".ini",
    ".cfg",
    ".conf",
    ".bat",
    ".cmd",
    ".mk",
    ".mak",
    ".cmake",
    ".s",
    ".asm",
    ".ld",
    ".map",
    ".csv",
    ".tsv",
    ".xml",
    ".srt",
    ".v",
    ".sv",
    ".vhd",
    ".vhdl",
    ".m",
    ".mm",
    ".r",
    ".pl",
}


def _decode_bytes(raw: bytes, encoding: str) -> str:
    """Decode strictly, tolerating a character cut in half by the read limit."""
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError as exc:
        # 读取上限会切断最后一个多字节字符，那是文件太大，不是二进制。
        if len(raw) > 4 and exc.start >= len(raw) - 4:
            return raw[: exc.start].decode(encoding)
        raise


def _is_text_suffix(name: str) -> bool:
    suffix = Path(name).suffix.lower()
    return suffix == "" or suffix in TEXT_SUFFIXES


def _decode_text(raw: bytes, *, allow_legacy: bool) -> tuple[str, str] | None:
    """Decode bytes as text; ``None`` means the bytes are not text.

    ``utf-8-sig`` loses the BOM for free. GB18030 is a strict superset of GBK,
    so it covers the GB2312/GBK sources an older Windows toolchain leaves behind
    without a second attempt. Returns ``(text, encoding)``.
    """
    if not raw:
        return "", "utf-8"
    try:
        return _decode_bytes(raw, "utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        pass
    if not allow_legacy:
        return None
    try:
        return _decode_bytes(raw, "gb18030"), "gb18030"
    except UnicodeDecodeError:
        return None


def _has_blob_bytes(sample: bytes) -> bool:
    """NUL 和控制字符是硬信号：任何编码的文本都不会这样分布。"""
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    controls = sum(1 for byte in sample if byte < 9 or 13 < byte < 32)
    return controls / len(sample) > 0.05


def _existing_encoding(target: Path) -> str:
    """Encoding a file is currently in, used to keep a write-back byte-compatible."""
    try:
        with target.open("rb") as handle:
            head = handle.read(settings.max_file_bytes)
    except OSError:
        return "utf-8"
    decoded = _decode_text(head, allow_legacy=True)
    return decoded[1] if decoded else "utf-8"


@router.get("/{project_id}/file")
def get_file(project: ProjectDep, _: TokenDep, path: str = Query(min_length=1)) -> dict[str, Any]:
    root = paths.resolve_root(project["path"])
    target = paths.resolve_in_project(root, path)
    if not target.is_file():
        raise NotFound(f"file not found: {path}")
    stat = target.stat()
    truncated = stat.st_size > settings.max_file_bytes
    binary = target.suffix.lower() in paths.BINARY_SUFFIXES
    raw = b""
    text = ""
    if not binary:
        with target.open("rb") as handle:
            raw = handle.read(settings.max_file_bytes)
        decoded = _decode_text(raw, allow_legacy=_is_text_suffix(target.name))
        if decoded is None or _has_blob_bytes(raw[:8192]):
            binary = True
        else:
            text, _encoding = decoded
    rel = target.relative_to(root).as_posix()
    return {
        "path": rel,
        "language": "binary" if binary else detect_language(rel, text),
        "content": text,
        "size": stat.st_size,
        "mtime": stat.st_mtime,
        "truncated": truncated,
        "binary": binary,
    }


class FileWrite(BaseModel):
    path: str = Field(min_length=1)
    content: str
    # 打开文件时拿到的 mtime；给了就要做冲突检测
    expected_mtime: float | None = None


# Markdown 预览里 <img src> 只能走查询参数鉴权，允许的图片后缀。
ASSET_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg"}
MAX_ASSET_BYTES = 8 * 1024 * 1024


@router.put("/{project_id}/file")
def put_file(project: ProjectDep, _: TokenDep, body: FileWrite) -> dict[str, Any]:
    """Write a text file back to disk and return the same shape as ``GET /file``."""
    root = paths.resolve_root(project["path"])
    target = paths.resolve_in_project(root, body.path)
    if not target.exists():
        raise NotFound(f"file not found: {body.path}")
    if target.is_dir():
        raise InvalidInput(f"not a file: {body.path}")
    if target.suffix.lower() in paths.BINARY_SUFFIXES:
        raise InvalidInput("binary files are read-only")

    # 以原编码写回：GBK 工程里的 .c 编辑一次不该被悄悄改成 UTF-8（会让别人的
    # 编译器/IDE 变乱码）。编辑器里新打的字符能按原编码表示时就保持原编码，
    # 表示不了才升级到 UTF-8。
    encoding = _existing_encoding(target)
    try:
        data = body.content.encode(encoding)
    except UnicodeEncodeError:
        encoding = "utf-8"
        data = body.content.encode("utf-8")

    size = len(data)
    if size > settings.max_file_bytes:
        raise InvalidInput(f"file too large: {size} bytes")

    if body.expected_mtime is not None and abs(target.stat().st_mtime - body.expected_mtime) > 0.001:
        raise InvalidInput("file changed on disk since it was opened")

    # 写原始字节：不做换行转换、不自动补尾换行。
    target.write_bytes(data)
    stat = target.stat()
    rel = target.relative_to(root).as_posix()
    repo.touch_project(project["id"])
    return {
        "path": rel,
        "language": detect_language(rel, body.content),
        "content": body.content,
        "size": size,
        "mtime": stat.st_mtime,
        "truncated": False,
        "binary": False,
    }


@router.get("/{project_id}/asset")
def get_asset(
    project: ProjectDep,
    token: str | None = Query(default=None),
    path: str = Query(min_length=1),
) -> Response:
    """Serve a raw image for Markdown ``<img src>`` tags.

    The renderer cannot attach ``X-Session-Token`` to an image request, so this
    endpoint accepts the token as a query parameter instead.
    """
    if not token or token != settings.token:
        raise HTTPException(status_code=401, detail="invalid token")

    root = paths.resolve_root(project["path"])
    target = paths.resolve_in_project(root, path)
    if not target.is_file():
        raise NotFound(f"file not found: {path}")

    suffix = target.suffix.lower()
    if suffix not in ASSET_SUFFIXES:
        raise InvalidInput(f"unsupported asset type: {suffix}")

    size = target.stat().st_size
    if size > MAX_ASSET_BYTES:
        raise InvalidInput(f"asset too large: {size} bytes")

    raw = target.read_bytes()
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return Response(content=raw, media_type=media_type, headers={"Cache-Control": "no-cache"})


@router.get("/{project_id}/git/status")
def git_status(project: ProjectDep, _: TokenDep) -> dict[str, Any]:
    root = paths.resolve_root(project["path"])
    try:
        return git_service.current_state(root)
    except Exception:
        return {
            "is_repo": False,
            "branch": None,
            "head": None,
            "dirty": False,
            "staged": [],
            "modified": [],
            "untracked": [],
        }


@router.get("/{project_id}/git/branches")
def git_branches(project: ProjectDep, _: TokenDep) -> dict[str, Any]:
    """Branches, remote branches and tags — the entries of the version switcher."""
    root = paths.resolve_root(project["path"])
    return git_service.refs(root)


@router.get("/{project_id}/git/rev")
def git_rev(project: ProjectDep, _: TokenDep, ref: str = Query(min_length=1)) -> dict[str, Any]:
    """Pin a ref to the exact commit it points at *now*.

    The UI keeps the sha, not the branch name: a branch that advances later must
    not silently change what the user is reading.
    """
    root = paths.resolve_root(project["path"])
    resolved = revisions.resolve(root, ref)
    if resolved is None:
        raise NotFound(f"unknown revision: {ref}")
    return resolved


@router.get("/{project_id}/git/commits")
def git_commits(
    project: ProjectDep,
    _: TokenDep,
    limit: int = Query(default=30, ge=1, le=100),
    skip: int = Query(default=0, ge=0, le=5000),
    path: str = Query(default=""),
    topo: bool = Query(default=False),
) -> dict[str, Any]:
    root = paths.resolve_root(project["path"])
    return git_service.log(root, limit=limit, skip=skip, rel_path=path or None, topo=topo)


@router.get("/{project_id}/git/tree")
def git_tree(
    project: ProjectDep,
    _: TokenDep,
    rev: str = Query(min_length=1),
    path: str = Query(default=""),
    depth: int = Query(default=2, ge=0, le=4),
) -> list[dict[str, Any]]:
    root = paths.resolve_root(project["path"])
    try:
        return revisions.list_tree(root, rev, path, depth)
    except revisions.RevisionTooLarge as exc:
        raise InvalidInput(str(exc)) from None
    except revisions.RevisionError as exc:
        raise NotFound(str(exc)) from None


@router.get("/{project_id}/git/file")
def git_file(
    project: ProjectDep,
    _: TokenDep,
    rev: str = Query(min_length=1),
    path: str = Query(min_length=1),
) -> dict[str, Any]:
    """One file as it existed at ``rev`` (read-only; nothing is written back)."""
    root = paths.resolve_root(project["path"])
    try:
        return revisions.read_file(root, rev, path)
    except revisions.RevisionTooLarge as exc:
        raise InvalidInput(str(exc)) from None
    except revisions.RevisionError as exc:
        raise NotFound(str(exc)) from None


@router.get("/{project_id}/git/changes")
def git_changes(
    project: ProjectDep,
    _: TokenDep,
    rev: str = Query(default=""),
) -> dict[str, Any]:
    """Read-only change set: a commit vs its parent, or the work tree vs HEAD."""
    root = paths.resolve_root(project["path"])
    try:
        return scm.changes(root, rev or None)
    except git_service.GitError as exc:
        raise NotFound(str(exc)) from None


@router.get("/{project_id}/git/pair")
def git_pair(
    project: ProjectDep,
    _: TokenDep,
    path: str = Query(min_length=1),
    rev: str = Query(default=""),
) -> dict[str, Any]:
    """Both sides of one file for the diff editor (old buffer and new buffer)."""
    root = paths.resolve_root(project["path"])
    try:
        return scm.file_pair(root, rev or None, path)
    except git_service.GitOutputLimit as exc:
        raise InvalidInput(str(exc)) from None
    except git_service.GitError as exc:
        raise NotFound(str(exc)) from None


@router.get("/{project_id}/git/diff")
def git_diff(project: ProjectDep, _: TokenDep, path: str = Query(default="")) -> dict[str, Any]:
    root = paths.resolve_root(project["path"])
    rel = None
    if path:
        rel = paths.resolve_in_project(root, path).relative_to(root).as_posix()
    return {"path": rel, "diff": git_service.diff(root, rel)}


@router.post("/{project_id}/open")
def open_project(project: ProjectDep, _: TokenDep) -> dict[str, Any]:
    repo.touch_project(project["id"])
    watch_project(project["id"])
    start_index_job(project["id"])
    return repo.get_project(project["id"]) or project
