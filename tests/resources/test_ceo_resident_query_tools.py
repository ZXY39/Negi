from __future__ import annotations

from types import SimpleNamespace

from g3ku.runtime.frontdoor import _ceo_create_agent_impl as create_agent_impl
from g3ku.runtime.tool_visibility import (
    CEO_FIXED_BUILTIN_TOOL_NAMES,
    NODE_NEVER_CONTRACT_TOOL_NAMES,
    fixed_builtin_tool_name_set_for_actor_role,
)

# 前门查询/展示类工具没有 toolskills/SKILL.md 正文：走候选车道时第一次调用只交回契约、
# 正文为空，等于每次查询都白跑一轮模型请求。它们在前门直接可调用，节点道仍按契约在场判定。
RESIDENT_QUERY_TOOL_NAMES = (
    "list_sessions",
    "register_stickers",
    "task_failed_nodes",
    "task_node_detail",
    "view_message_history",
)


def test_resident_query_tools_are_frontdoor_fixed_builtins() -> None:
    for name in RESIDENT_QUERY_TOOL_NAMES:
        assert name in CEO_FIXED_BUILTIN_TOOL_NAMES, name
        assert name in fixed_builtin_tool_name_set_for_actor_role("ceo"), name


def test_resident_query_tools_stay_hydratable_on_the_node_lane() -> None:
    """前门常驻不能外溢到节点道：那批名字在节点上仍要靠契约块在场（D13）。"""
    for name in RESIDENT_QUERY_TOOL_NAMES:
        assert name not in NODE_NEVER_CONTRACT_TOOL_NAMES, name


def test_frontdoor_callable_keeps_resident_query_tools_without_contract_blocks() -> None:
    runner = create_agent_impl.CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    state = {
        "tool_names": list(RESIDENT_QUERY_TOOL_NAMES),
        "rbac_visible_tool_names": list(RESIDENT_QUERY_TOOL_NAMES),
        "messages": [],
    }

    callable_names = runner._frontdoor_callable_tool_names_for_state(state)

    for name in RESIDENT_QUERY_TOOL_NAMES:
        assert name in callable_names, name
