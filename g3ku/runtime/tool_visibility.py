from __future__ import annotations

from typing import Any

CEO_FIXED_BUILTIN_TOOL_NAMES: tuple[str, ...] = (
    "create_async_task",
    "task_summary",
    "task_list",
    "task_progress",
    "load_skill_context",
    "load_tool_context",
    "exec",
    # exec 截断/外置后的续读原语：走候选车道时第一次调用只交回契约，每次续读都白跑
    # 一轮模型请求。用法说明住在工具 description 与 toolskill，不需要契约投递那一跳。
    "content_open",
    "content_search",
    # 前门高频消息与文件原语：候选车道第一次调用只交回契约，每次写文件/发消息都白跑
    # 一轮模型请求。节点侧 send_message 是 NodeRunner 注入的内部工具，不进这份名单。
    "send_message",
    "filesystem_write",
    "filesystem_edit",
    "filesystem_copy",
    "filesystem_move",
    "filesystem_delete",
    "filesystem_propose_patch",
    "filesystem_stat",
    "memory_update",
    "memory_note",
    # 关键词检索只对同步了记忆的调用方有意义（搜不到就是搜不到），可见性另按记忆域收口；
    # 常驻只省掉契约投递那一跳。
    "memory_search",
    # 选图是每轮都要现取的回合内动作：走候选车道时第一次调用只交回契约、不渲染拼图，
    # 等于每次精确选图都白跑一轮模型请求。
    "show_sticker_category",
    # 前门查询/展示类工具没有 toolskills/SKILL.md 正文：候选车道投递的契约里 content 为空，
    # 只有参数表，first call 仍要白跑一轮。常驻只作用于前门；节点道继续按契约在场判定。
    "list_sessions",
    "register_stickers",
    "task_failed_nodes",
    "task_node_detail",
    "view_message_history",
)

NODE_FIXED_BUILTIN_TOOL_NAMES: tuple[str, ...] = (
    "submit_final_result",
    "spawn_child_nodes",
    "exec",
    # 与 exec 同档：截断复开提醒指向这两个工具，不能再要一跳契约投递。
    "content_open",
    "content_search",
    # 节点每次写文件都要先用上的文件原语，与前门同档常驻；allowed_roles 仍决定可见性。
    "filesystem_write",
    "filesystem_edit",
    "filesystem_copy",
    "filesystem_move",
    "filesystem_delete",
    "filesystem_propose_patch",
    "filesystem_stat",
    # 记忆工具在节点道也常驻：节点第一次读 note / 写记忆不需要先 load_tool_context。
    # `memory_update` 的位置权限仍由 `_node_visible_tool_names` 收口（只有同步记忆的根节点可见）；
    # `memory_note` 仍按 RBAC。两者常驻不等于扩权。
    "memory_note",
    "memory_update",
    "memory_search",
    "load_skill_context",
    "load_tool_context",
)

# 循环自己注入的控制信号：正文由代码写好，模型没有可读的 toolskill，因此「契约在场」
# 与「暂存入参」对它们都不成立。它们不在 `NODE_FIXED_BUILTIN_TOOL_NAMES` 里——那颗名单
# 同时是 RBAC/可见性口径的"常驻内置"，把控制信号塞进去会改到别的判据。
NODE_CONTROL_SIGNAL_TOOL_NAMES: tuple[str, ...] = (
    "submit_message_distribution",
    "submit_notice_inspection_decision",
)

# 两条车道共用的无契约信号：静默/异步控制 + 加载器（加载器自己就是送契约的那一跳）
# + 常驻的时钟与定时唤醒（它们没有 toolskill，契约块永远不会出现在请求视图里）。
#
# 这几个名字的正本在 `main/runtime/tool_names.py`。这里不 import 它：
# `base → tool_visibility → main.runtime…` 会经 `main/__init__.py` 绕回 `base`，是个真循环。
# 等价性由 `tests/resources/test_reuse_args_surface.py` 逐名钉住——漂移在测试里红，而不是
# 悄悄少加/多加一个字段。
_NO_CONTRACT_SIGNAL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "silent",
        "time",
        "schedule_wake",
        "wait_tool_execution",
        "stop_tool_execution",
        "load_tool_context",
        "load_tool_context_v2",
        "load_skill_context",
        "load_skill_context_v2",
        # 群聊主动 @：合成常驻实例，没有 toolskill；由 SYNTHETIC_RESIDENT_TOOL_NAMES
        # 注入，不走契约在场判据。
        "mention_member",
    }
)

# 按车道的答案：节点道**不能**整份复用前门名单。`task_summary` 这类在前门是常驻内置、
# 在节点道仍是带 toolskill 的资源工具；只把它塞进 NEVER_CONTRACT、又不加入
# NODE_FIXED_BUILTIN，冲动路径不送契约、callable 也拿不到名字，Stage 5 的在场闸门一上
# 就成批失能（D13）。要节点常驻的工具必须逐个加入 NODE_FIXED_BUILTIN。
CEO_NEVER_CONTRACT_TOOL_NAMES: frozenset[str] = (
    frozenset(CEO_FIXED_BUILTIN_TOOL_NAMES) | _NO_CONTRACT_SIGNAL_TOOL_NAMES
)
NODE_NEVER_CONTRACT_TOOL_NAMES: frozenset[str] = (
    frozenset(NODE_FIXED_BUILTIN_TOOL_NAMES)
    | frozenset(NODE_CONTROL_SIGNAL_TOOL_NAMES)
    | _NO_CONTRACT_SIGNAL_TOOL_NAMES
)

# `reuse_args` 的豁免面用两条车道的并集：字段只是入参传输优化，多豁免一个名字
# 只是少一次优化，误加入一个有契约的名字则是给模型一个永不兑现的承诺。
NON_HYDRATABLE_TOOL_NAMES: frozenset[str] = (
    CEO_NEVER_CONTRACT_TOOL_NAMES | NODE_NEVER_CONTRACT_TOOL_NAMES
)


def _normalized_tool_name(value: Any) -> str:
    return str(value or "").strip()


def normalized_tool_name_list(values: list[Any] | tuple[Any, ...] | None) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw_value in list(values or []):
        value = _normalized_tool_name(raw_value)
        if not value or value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def normalized_tool_name_set(values: list[Any] | tuple[Any, ...] | set[Any] | None) -> set[str]:
    return set(normalized_tool_name_list(list(values or [])))


def fixed_builtin_tool_name_set_for_actor_role(actor_role: str) -> set[str]:
    normalized_role = _normalized_tool_name(actor_role).lower()
    if normalized_role == "ceo":
        return normalized_tool_name_set(CEO_FIXED_BUILTIN_TOOL_NAMES)
    if normalized_role in {"execution", "inspection"}:
        return normalized_tool_name_set(NODE_FIXED_BUILTIN_TOOL_NAMES)
    return set()


__all__ = [
    "CEO_FIXED_BUILTIN_TOOL_NAMES",
    "CEO_NEVER_CONTRACT_TOOL_NAMES",
    "NODE_CONTROL_SIGNAL_TOOL_NAMES",
    "NODE_FIXED_BUILTIN_TOOL_NAMES",
    "NODE_NEVER_CONTRACT_TOOL_NAMES",
    "NON_HYDRATABLE_TOOL_NAMES",
    "fixed_builtin_tool_name_set_for_actor_role",
    "normalized_tool_name_list",
    "normalized_tool_name_set",
]
