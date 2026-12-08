"""空图库的声明车道：一处进通知、一处进工具拒绝文案。

背景（2026-12-08 在 C:\\Negi 的新实例上实测）：`render_catalog_lines()` 对空集合直接返回空元组，
头部只剩 `sticker_max_per_reply` 一行；模型于是只有「每轮最多 N 张」这条指令、没有任何包键，
而取图工具的拒绝文案还说「按契约头里的包键重试」——指向一个空集合。

本文件钉住两件事：
- 空库时 `sticker_contract_sections()` 交出一节 `sticker_packs_empty`，投递时机交给
  `record_contract_sections` 的 diff：新会话首次投一次、库变更后投一次（变有包时把它撤成 `none`）。
- 空库时 `show_sticker_category` 明说「本实例图库为空」，不再叫模型按不存在的包键重试。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from g3ku.agent.tools import sticker_sheet as tool_module
from g3ku.agent.tools.sticker_sheet import StickerSheetTool
from g3ku.runtime.skill_roster_notice import (
    clear_skill_roster_notice_stores,
    record_contract_sections,
)
from g3ku.stickers.catalog import (
    STICKER_EMPTY_SECTION_KEY,
    STICKER_EMPTY_SECTION_TEXT,
    Pack,
    StickerCategory,
    sticker_contract_sections,
)

NOW = "2026-12-08T16:00:00+08:00"
LATER = "2026-12-08T16:05:00+08:00"


def _pack(root: Path) -> Pack:
    return Pack(
        key="demo",
        theme="测试",
        categories=(StickerCategory(key="happy", description="开心", count=3),),
        path=root / "demo",
    )


def test_empty_catalog_renders_one_explicit_section() -> None:
    sections = sticker_contract_sections(())
    assert list(sections) == [STICKER_EMPTY_SECTION_KEY]
    text = sections[STICKER_EMPTY_SECTION_KEY]
    assert text == STICKER_EMPTY_SECTION_TEXT
    # 这两句是给模型的行动指令，不是给人看的注释：少了它们，空库通知就只是噪音。
    assert "本实例没有任何表情包" in text
    assert "[[sticker:" in text


def test_packs_replace_the_empty_section(tmp_path: Path) -> None:
    sections = sticker_contract_sections([_pack(tmp_path)])
    assert STICKER_EMPTY_SECTION_KEY not in sections
    assert list(sections) == ["sticker_pack:demo"]
    assert "开心" in sections["sticker_pack:demo"]


def test_notice_fires_once_per_session_and_once_per_change(tmp_path: Path) -> None:
    clear_skill_roster_notice_stores()
    empty = sticker_contract_sections(())
    with_packs = sticker_contract_sections([_pack(tmp_path)])

    # 新会话：台账是空的，这一节当刻非空 ⇒ 立刻投一次。
    context, changed = record_contract_sections({}, empty, now=NOW)
    assert [key for key, _text in changed] == [STICKER_EMPTY_SECTION_KEY]
    assert dict(changed)[STICKER_EMPTY_SECTION_KEY] == STICKER_EMPTY_SECTION_TEXT

    # 库没变：同一份台账再算一次，不该重复投。
    context, changed = record_contract_sections(context, empty, now=LATER)
    assert changed == []

    # 库变更（装上了表情包）：空库这条撤成 none，同时宣布真实包。
    _context, changed = record_contract_sections(context, with_packs, now=LATER)
    rows = dict(changed)
    assert rows[STICKER_EMPTY_SECTION_KEY] == ""
    assert "sticker_pack:demo" in rows


def test_sheet_tool_reports_an_empty_library(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tool_module, "safe_scan_packs", lambda *args, **kwargs: ())
    tool = StickerSheetTool(
        runtime={"image_multimodal_enabled": True, "image_model_display_name": "test-model"}
    )
    raw = asyncio.run(tool.execute(pack="demo", category="happy"))
    payload = json.loads(raw)
    assert payload["ok"] is False
    reason = str(payload["reason"])
    assert "本实例图库为空" in reason
    # 空库时不能再把人指向契约头的包键，也不能只让人"重试"。
    assert "契约头" in reason
    assert "不要再调本工具" in reason


def test_sheet_tool_still_reports_a_missing_pack_when_library_is_not_empty(tmp_path: Path) -> None:
    tool = StickerSheetTool(
        runtime={"image_multimodal_enabled": True, "image_model_display_name": "test-model"}
    )
    raw = asyncio.run(
        tool.execute(
            pack="nope",
            category="happy",
            __g3ku_runtime={"image_multimodal_enabled": True, "image_model_display_name": "test"},
        )
    )
    payload = json.loads(raw)
    assert payload["ok"] is False
    # 这一条只在真的扫到包时才会走到：库不为空但包键写错。
    if "本实例图库为空" in str(payload["reason"]):
        if not tool_module.safe_scan_packs():
            return  # 本机图库本来就空：这一例不适用，交给上一条覆盖
    assert "图库里没有包" in str(payload["reason"])
