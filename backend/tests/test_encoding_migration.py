"""升级迁移：旧的乱码索引、图谱与锚点要自己修好，不用用户手动重建。"""

from __future__ import annotations

from pathlib import Path

from app.core.db import get_conn, write_conn
from app.graph import builder
from app.indexing import indexer
from app.services import anchors
from app.storage import repo

C_SOURCE = """\
/* 采集电池电压，滤波 8 次后右移 3 位求平均 */
static uint16_t adc_sample_0(void)
{
    uint16_t sum = 0U;
    return sum;
}
"""


def _write_gbk(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.write_bytes(text.replace("\n", "\r\n").encode("gbk"))
    return path


def test_stale_chunk_version_triggers_reindex(project):
    """chunk-v2 的旧摘要必须在下次索引时被当作过期，无需 force。"""
    root = Path(project["path"])
    _write_gbk(root, "adc.c", C_SOURCE)
    indexer.index_project(project["id"])

    # 模拟升级前的状态：摘要还是旧版本号，内容还是乱码。
    with write_conn() as conn:
        conn.execute(
            "UPDATE indexed_files SET hash = 'chunk-v2:deadbeef' WHERE project_id = ? AND path = 'adc.c'",
            (project["id"],),
        )
        conn.execute(
            "UPDATE chunks SET content = ? WHERE project_id = ? AND path = 'adc.c'",
            ("/* \ufffd\ufffd\u05b2\u03a5 */", project["id"]),
        )

    stats = indexer.index_project(project["id"])
    assert stats["files"] >= 1

    with get_conn() as conn:
        rows = conn.execute(
            "SELECT content, hash FROM chunks WHERE project_id = ? AND path = 'adc.c'",
            (project["id"],),
        ).fetchall()
    assert rows
    text = "\n".join(row["content"] for row in rows)
    assert "采集电池电压" in text
    assert "\ufffd" not in text
    with get_conn() as conn:
        row = conn.execute(
            "SELECT hash FROM indexed_files WHERE project_id = ? AND path = 'adc.c'", (project["id"],)
        ).fetchone()
    assert row["hash"].startswith(f"chunk-v{indexer.CHUNK_FORMAT_VERSION}:")


def test_collect_sources_hands_parser_utf8(project):
    """图谱拿到的是 UTF-8 字节，否则节点摘要里的中文全是替换字符。"""
    root = Path(project["path"])
    _write_gbk(root, "adc.c", C_SOURCE)

    sources = dict(builder.collect_sources(root))
    assert "adc.c" in sources
    data = sources["adc.c"]
    data.decode("utf-8")  # 不抛异常
    assert "\ufffd" not in data.decode("utf-8")
    assert "采集电池电压" in data.decode("utf-8")


def test_legacy_anchor_snapshot_is_rebased(project, conversation):
    """带乱码快照的老锚点，刷新时按原行号重新取快照，而不是报"已修改"。"""
    root = Path(project["path"])
    _write_gbk(root, "adc.c", C_SOURCE)

    anchor = repo.create_anchor(
        project_id=project["id"],
        conversation_id=conversation["id"],
        file_path="adc.c",
        start_line=1,
        end_line=3,
        snippet="/* \ufffd\ufffd\u05b2\u03a5\ufffd\ufffd\ufffd */",
        code_hash="deadbeef",
        commit_sha=None,
        symbol=None,
    )

    stats = anchors.rebase_legacy(project["id"])
    assert stats["rebased"] == 1

    fresh = repo.get_anchor(anchor["id"])
    assert fresh["status"] == "unchanged"
    assert "采集电池电压" in fresh["snippet"]
    assert "\ufffd" not in fresh["snippet"]


def test_refresh_rebases_then_reports_unchanged(project, conversation):
    root = Path(project["path"])
    _write_gbk(root, "adc.c", C_SOURCE)
    anchor = repo.create_anchor(
        project_id=project["id"],
        conversation_id=conversation["id"],
        file_path="adc.c",
        start_line=1,
        end_line=3,
        snippet="/* \ufffd\ufffd */",
        code_hash="deadbeef",
        commit_sha=None,
        symbol=None,
    )

    stats = anchors.refresh(project["id"])

    fresh = repo.get_anchor(anchor["id"])
    assert fresh["status"] == "unchanged"
    assert stats["unchanged"] == 1
    assert "采集电池电压" in fresh["snippet"]
