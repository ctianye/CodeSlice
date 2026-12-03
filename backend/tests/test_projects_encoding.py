"""GBK/GB18030 源码不该被当成二进制文件（回归：adc.c 打不开）。"""

from __future__ import annotations

from pathlib import Path

C_SOURCE_HEAD = """\
/****************************************************************
  Copyright (C), FORYOU GE Co., Ltd All rights reserved.
  FileName      : ADC.c
  Function List :      //主要函数及其功能
    1. ADC_Init():AD口初始化
    2. ADC_8b():ADC8位值读取
    3. ADC_12b():ADC12位值读取
*****************************************************************/
#include "adc.h"

/* 配置ADC0通道，选择参考电压，采样时间设置为最长，保证采样精度 */
void ADC_Init(void)
{
    ADC0_SC1A = 0x1F;          /* 单端输入，通道0 */
    while ((ADC0_SC1A & 0x80) == 0) { ; }
}

/* ADC8位值读取：取高8位，右对齐 */
uint8_t ADC_8b(void)
{
    return (uint8_t)(ADC0_RA >> 0);
}
"""


def _file_url(project_id: int) -> str:
    return f"/api/projects/{project_id}/file"


def test_gbk_c_source_opens_as_text(client, project):
    """GBK 编码的 .c 必须以 text 返回，中文不能变成替换字符。"""
    root = Path(project["path"])
    (root / "adc.c").write_bytes(C_SOURCE_HEAD.encode("gbk"))

    body = client.get(_file_url(project["id"]), params={"path": "adc.c"}).json()

    assert body["binary"] is False
    assert body["language"] == "c"
    assert "\ufffd" not in body["content"]
    assert "ADC_Init():AD口初始化" in body["content"]
    assert "/* 配置ADC0通道，选择参考电压" in body["content"]
    assert body["content"].count("\n") == C_SOURCE_HEAD.count("\n")


def test_gbk_write_back_keeps_gbk_bytes(client, project):
    """在 GBK 文件里改一行再存，落盘仍是 GBK，不会悄悄转成 UTF-8。"""
    root = Path(project["path"])
    path = root / "adc.c"
    path.write_bytes(C_SOURCE_HEAD.encode("gbk"))

    read = client.get(_file_url(project["id"]), params={"path": "adc.c"}).json()
    edited = read["content"].replace("/* 单端输入，通道0 */", "/* 单端输入，通道0，12位精度 */")
    written = client.put(
        _file_url(project["id"]),
        json={"path": "adc.c", "content": edited, "expected_mtime": read["mtime"]},
    )
    assert written.status_code == 200

    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")  # 没有变成 UTF-8 BOM 文件
    decoded = raw.decode("gbk")
    assert "12位精度" in decoded
    assert "\ufffd" not in decoded

    again = client.get(_file_url(project["id"]), params={"path": "adc.c"}).json()
    assert again["content"] == edited
    assert again["binary"] is False


def test_utf8_bom_is_text_and_bom_is_stripped(client, project):
    root = Path(project["path"])
    (root / "main.c").write_bytes(b"\xef\xbb\xbf" + "/* 主函数 */\nint main(void) { return 0; }\n".encode())

    body = client.get(_file_url(project["id"]), params={"path": "main.c"}).json()
    assert body["binary"] is False
    assert body["content"].startswith("/* 主函数 */")


def test_binary_bytes_without_text_suffix_stay_binary(client, project):
    """没有 NUL、还能按 GB18030 解码的数据块，不该因为后缀是 .dat 变成文本。"""
    root = Path(project["path"])
    blob = "你的数据".encode("gb18030") * 400
    assert b"\x00" not in blob
    (root / "payload.dat").write_bytes(blob)
    (root / "payload.txt").write_bytes(blob)

    dat = client.get(_file_url(project["id"]), params={"path": "payload.dat"}).json()
    txt = client.get(_file_url(project["id"]), params={"path": "payload.txt"}).json()

    assert dat["binary"] is True
    assert dat["content"] == ""
    assert txt["binary"] is False  # 明确的文本后缀才做 GB18030 回退


def test_utf16_and_control_heavy_data_are_binary(client, project):
    root = Path(project["path"])
    (root / "notes.txt").write_bytes("中文笔记\n".encode("utf-16"))
    (root / "dump.bin").write_bytes(bytes(range(1, 32)) * 200)

    utf16 = client.get(_file_url(project["id"]), params={"path": "notes.txt"}).json()
    dump = client.get(_file_url(project["id"]), params={"path": "dump.bin"}).json()

    assert utf16["binary"] is True
    assert dump["binary"] is True
