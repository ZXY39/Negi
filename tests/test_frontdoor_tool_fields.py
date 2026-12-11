"""工具字段助手：路径与 exec 的一句子动机，三条车道（在飞帧/账本/持久化）共用同一份口径。

它的存在理由是「同一次调用在两条渲染车道上标题不一致」：实时帧带 `arguments_path` /
`tool_purpose`，账本尾巴只有一条被截断的 `arguments_text`，于是同一颗 chip 两份标题。
抽成纯函数之后，`_ceo_support`（发帧侧）与 `turns.py`（账本侧）调的是同一段判据。

这两组用例只钉抽取规则本身：
- 能捕获：path/paths/operations 的取法与 exec purpose 的收敛规则回归；
- 遗漏：真实工具 schema 差异（由 `test_frontdoor_tool_start_turn_seq.py` 的帧级用例兜）。
"""

from __future__ import annotations

from g3ku.runtime.frontdoor.tool_fields import tool_arguments_path, tool_display_purpose


def test_tool_arguments_path_reads_path_and_the_first_of_paths() -> None:
    assert tool_arguments_path({"path": "C:/x/app.py"}) == "C:/x/app.py"
    assert tool_arguments_path({"paths": ["C:/a.md", "C:/b.txt"]}) == "C:/a.md"
    # 前后空白不算路径内容：标题里多一个空格就会让扩展名取错。
    assert tool_arguments_path({"path": "  C:/x/app.py  "}) == "C:/x/app.py"


def test_tool_arguments_path_digs_into_file_operations() -> None:
    assert tool_arguments_path({"operations": [{"source": "C:/a.txt", "destination": "C:/b.txt"}]}) == "C:/a.txt"
    # 只有 destination 时也要给出一个真实文件名，否则标题退回裸工具名。
    assert tool_arguments_path({"operations": [{"destination": "C:/b.xlsx"}]}) == "C:/b.xlsx"
    assert tool_arguments_path({"operations": ["C:/c.txt"]}) == "C:/c.txt"


def test_tool_arguments_path_returns_empty_when_there_is_no_file_argument() -> None:
    assert tool_arguments_path({}) == ""
    assert tool_arguments_path({"command": "ls"}) == ""
    assert tool_arguments_path({"paths": []}) == ""
    assert tool_arguments_path({"operations": []}) == ""


def test_tool_display_purpose_is_exec_only() -> None:
    assert tool_display_purpose("exec", {"purpose": "检查测试"}) == "检查测试"
    # purpose 是 exec 独有的参数：别的工具即使带同名键也不改标题。
    assert tool_display_purpose("content_open", {"path": "C:/a.md", "purpose": "x"}) == ""
    assert tool_display_purpose("exec", {"command": "ls"}) == ""


def test_tool_display_purpose_collapses_whitespace_into_one_line() -> None:
    # 标题是一行读物：模型写进换行/多空格也要压成单空格。
    assert tool_display_purpose("exec", {"purpose": "  跑  测试\n然后 收尾 "}) == "跑 测试 然后 收尾"
