"""GBK 源码在索引、Agent 工具、锚点、diff 里都要按文本处理。"""

from __future__ import annotations

from pathlib import Path

from app.agent import tools
from app.core.db import get_conn
from app.indexing import indexer
from app.services import anchors

C_SOURCE = """\
/* 采集电池电压，滤波 8 次后右移 3 位求平均 */
static uint16_t adc_sample_0(void)
{
    uint16_t sum = 0U;   /* 累加器：12 位结果最大 4095 */
    return sum;
}

/* 使能 ADC0 时钟，选择总线时钟作为转换时钟源 */
void ADC_Init(void)
{
    PCC_ADC0 |= 0x80000000U;
}
"""


def _write_gbk(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.write_bytes(text.replace("\n", "\r\n").encode("gbk"))
    return path


def test_index_stores_chinese_from_gbk_source(project):
    """搜索索引里存的是中文，不是中文形状的替换字符。"""
    root = Path(project["path"])
    _write_gbk(root, "adc.c", C_SOURCE)

    indexer.index_project(project["id"], force=True)
    with get_conn() as conn:
        rows = conn.execute("SELECT content FROM chunks WHERE path = 'adc.c'").fetchall()

    assert rows, "adc.c 没有被索引"
    text = "\n".join(row["content"] for row in rows)
    assert "\ufffd" not in text
    assert "采集电池电压" in text
    assert "转换时钟源" in text


def test_agent_read_file_returns_chinese(project):
    root = Path(project["path"])
    _write_gbk(root, "adc.c", C_SOURCE)

    out = tools._read_file(root, "adc.c")
    assert "\ufffd" not in out
    assert "采集电池电压" in out
    assert out.splitlines()[1].startswith("    1│")


def test_agent_write_keeps_gbk(project):
    root = Path(project["path"])
    path = _write_gbk(root, "adc.c", C_SOURCE)
    new_content = C_SOURCE.replace("滤波 8 次", "滤波 16 次")

    tools._write_file(root, "adc.c", new_content)

    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    decoded = raw.decode("gbk")
    assert "滤波 16 次" in decoded
    assert "\ufffd" not in decoded


def test_anchor_snippet_is_readable(project):
    root = Path(project["path"])
    _write_gbk(root, "adc.c", C_SOURCE)

    snippet = anchors.extract_snippet(root, "adc.c", 1, 3)
    assert snippet is not None
    assert "采集电池电压" in snippet
    assert "\ufffd" not in snippet
