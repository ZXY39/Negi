"""turn-only 提示的文案契约。

文案是对模型的硬约束，措辞变更必须有测试兜住：期望值取用户确认的字面量
（独立来源），不拿构造函数自己的输出当期望，否则改错也测不出来。
"""

from main.runtime.turn_overlay import build_node_turn_only_overlay

EXPECTED_FULL_OVERLAY = (
    "处理上方消息的内容前注意以下点：\n"
    "- 必须参考上方或者通知中相关的一个或多个记忆，如果记忆带有notes则**必须**读取相关note 正文，"
    "不得只看简要说明，**注意如果note已经在之前读取过，正文在上下文中可读，则不允许重复读取**，"
    "如果记忆存在错误则提交修改。\n"
    "- 必须读取描述上有关的skills作为参考或者标准\n"
    "- 注意评估任务是否需要派子Agents节点完成"
)

EXPECTED_FULL_OVERLAY_WITH_SEARCH = (
    "处理上方消息的内容前注意以下点：\n"
    "- 必须参考上方或者通知中相关的一个或多个记忆，如果归并区有有关联的关键词则用memory_search工具搜索，"
    "如果记忆带有notes则**必须**读取相关note 正文，"
    "不得只看简要说明，**注意如果note已经在之前读取过，正文在上下文中可读，则不允许重复读取**，"
    "如果记忆存在错误则提交修改。\n"
    "- 必须读取描述上有关的skills作为参考或者标准\n"
    "- 注意评估任务是否需要派子Agents节点完成"
)


def test_full_turn_only_overlay_matches_the_agreed_wording():
    assert build_node_turn_only_overlay(memory_synced=True, can_delegate=True) == EXPECTED_FULL_OVERLAY


def test_turn_only_overlay_with_keywords_matches_the_agreed_wording():
    assert build_node_turn_only_overlay(
        memory_synced=True,
        can_delegate=True,
        memory_text="260101:一条记忆\n## 归并记忆\n下面每行是一条关键词。\n- 260101 测试关键词",
    ) == EXPECTED_FULL_OVERLAY_WITH_SEARCH


def test_turn_only_overlay_drops_bullets_the_node_cannot_use():
    text = build_node_turn_only_overlay(memory_synced=False, can_delegate=False)
    assert text.splitlines() == [
        "处理上方消息的内容前注意以下点：",
        "- 必须读取描述上有关的skills作为参考或者标准",
    ]
