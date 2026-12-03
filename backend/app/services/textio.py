"""Text decoding for source files that may not be UTF-8.

Chinese Windows toolchains (Keil, IAR, Eclipse CDT) save ``.c``/``.h`` as GBK.
A strict UTF-8 assumption turns those files into a wall of U+FFFD, which reaches
the search index, the graph, notes and the agent tools. Everything that reads
project text goes through :func:`read_text`, so the encoding decision happens in
one place.
"""

from __future__ import annotations

from pathlib import Path

from app.indexing.languages import EXT_TO_LANGUAGE

# GB18030 回退的适用范围：明确的文本类文件才尝试。没有 NUL 的二进制块
# （.dat、对象文件）不该被"解码成功"的假象骗成文本。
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


def is_text_name(name: str) -> bool:
    """Suffixes allowed to fall back to GB18030."""
    suffix = Path(name).suffix.lower()
    return suffix == "" or suffix in TEXT_SUFFIXES


def has_blob_bytes(sample: bytes) -> bool:
    """NUL 和控制字符是硬信号：任何编码的文本都不会这样分布。"""
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    controls = sum(1 for byte in sample if byte < 9 or 13 < byte < 32)
    return controls / len(sample) > 0.05


def decode_bytes(raw: bytes, encoding: str) -> str:
    """Decode strictly, tolerating a character cut in half by a read limit."""
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError as exc:
        if len(raw) > 4 and exc.start >= len(raw) - 4:
            return raw[: exc.start].decode(encoding)
        raise


def decode_text(raw: bytes, *, allow_legacy: bool = True) -> tuple[str, str] | None:
    """Decode bytes as text; ``None`` means the bytes are not text.

    ``utf-8-sig`` drops a BOM for free. GB18030 is a strict superset of GBK, so
    it covers the GB2312/GBK sources an older Windows toolchain leaves behind.
    Returns ``(text, encoding)``.
    """
    if not raw:
        return "", "utf-8"
    try:
        return decode_bytes(raw, "utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        pass
    if not allow_legacy:
        return None
    try:
        return decode_bytes(raw, "gb18030"), "gb18030"
    except UnicodeDecodeError:
        return None


def read_text(path: Path, *, name: str | None = None) -> tuple[str, str] | None:
    """Read a project file as text, or ``None`` when it is not text."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if has_blob_bytes(raw[:8192]):
        return None
    return decode_text(raw, allow_legacy=is_text_name(name or path.name))


def read_text_str(path: Path, *, name: str | None = None) -> str | None:
    """Decoder for callers that only need the string."""
    decoded = read_text(path, name=name)
    return decoded[0] if decoded else None


def existing_encoding(path: Path) -> str:
    """Encoding a file is currently in, used to keep a write-back byte-compatible."""
    decoded = read_text(path, name=path.name)
    return decoded[1] if decoded else "utf-8"


def encode_for_write(target: Path, text: str) -> bytes:
    """Bytes that keep the file in its current encoding when possible."""
    encoding = existing_encoding(target)
    try:
        return text.encode(encoding)
    except UnicodeEncodeError:
        return text.encode("utf-8")
