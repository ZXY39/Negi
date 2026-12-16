from __future__ import annotations

import json
from types import SimpleNamespace

from g3ku.agent.tools.memory_update import MemoryUpdateTool
from g3ku.runtime.frontdoor._ceo_runtime_ops import (
    CeoFrontDoorRuntimeOps,
    _provider_visible_tool_contract,
)


def test_memory_update_schema_exposes_both_areas_and_scope() -> None:
    tool = MemoryUpdateTool(manager=object())

    assert tool.name == "memory_update"
    assert list(tool.parameters["properties"].keys()) == [
        "content",
        "retired_content",
        "retired_memory_ids",
        "scope",
    ]
    assert tool.parameters["required"] == ["scope"]
    assert tool.parameters["properties"]["scope"]["enum"] == ["global", "private"]


def test_memory_update_provider_visible_schema_uses_both_areas_and_scope() -> None:
    tool = MemoryUpdateTool(manager=object())

    _description, schema = _provider_visible_tool_contract(tool)

    assert isinstance(schema, dict)
    assert list((schema.get("properties") or {}).keys()) == [
        "content",
        "retired_content",
        "retired_memory_ids",
        "scope",
    ]
    assert schema.get("required") == ["scope"]


def test_memory_update_keeps_the_one_call_rule_on_the_provider_surface() -> None:
    """实盘：38 条记忆要求被发成 38 次调用，队列行边到边被 1 秒节拍切成两批，内部 agent 因此多跑一轮。

    规则只能钉在函数级 description：字段级 description 在 provider 边界会被剥掉，写在那里等于没写。
    模型可见文案是英文的（`runtime-overview.md` 那条约束用英文落在清单与类两处），所以这里钉的是
    英文原句，并顺手确认中文没有回流到这一面。
    """
    tool = MemoryUpdateTool(manager=object())

    description, _schema = _provider_visible_tool_contract(tool)

    assert "One call covers many needs" in description
    assert "This only submits it" in description
    assert "never say it is saved, revised or removed" in description
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in description)


def test_frontdoor_selected_tool_schemas_strip_provider_unsupported_combinators() -> None:
    runner = object.__new__(CeoFrontDoorRuntimeOps)
    runner._loop = SimpleNamespace(tools={"memory_update": MemoryUpdateTool(manager=object())})

    tool_schemas = runner._selected_tool_schemas(["memory_update"])

    assert len(tool_schemas) == 1
    parameters = dict((tool_schemas[0].get("function") or {}).get("parameters") or {})
    assert "anyOf" not in parameters
    assert "oneOf" not in parameters
    assert "allOf" not in parameters
    assert list((parameters.get("properties") or {}).keys()) == [
        "content",
        "retired_content",
        "retired_memory_ids",
        "scope",
    ]


async def test_memory_update_enqueues_through_the_write_lane() -> None:
    """The CEO has one entry point: a forget request is a request like any other, and
    the memory agent - not this tool - decides that it becomes a deletion."""
    calls = []

    class _FakeManager:
        async def enqueue_write_request(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True, "request_id": "req_1", "status": "queued"}

    tool = MemoryUpdateTool(manager=_FakeManager())

    payload = json.loads(
        await tool.execute(
            content="忘掉我喜欢简洁回答这条偏好",
            scope="global",
            __g3ku_runtime={"session_key": "cli:demo"},
        )
    )

    assert payload["status"] == "queued"
    assert calls[0]["trigger_source"] == "memory_update_tool"
    assert calls[0]["decision_source"] == "user"
    assert calls[0]["memory_domain"] == "global"
    assert calls[0]["payload_text"] == "忘掉我喜欢简洁回答这条偏好"


def test_memory_update_refuses_an_empty_request_and_a_missing_scope() -> None:
    tool = MemoryUpdateTool(manager=object())

    assert tool.validate_params({"content": "   ", "scope": "global"}) == [
        "content or retired_content must not be empty"
    ]
    assert tool.validate_params({"content": "记住甲"}) == ["missing required scope"]
    assert tool.validate_params({"content": "记住甲", "scope": "shared"}) == [
        "scope must be one of ['global', 'private']"
    ]
    assert tool.validate_params({"content": "记住甲", "scope": "private"}) == []
    assert tool.validate_params({"retired_memory_ids": ["abc"], "scope": "global"}) == [
        "retired_memory_ids needs retired_content: say what to change about them"
    ]
    assert tool.validate_params(
        {"retired_content": "改掉这条", "retired_memory_ids": ["abc"], "scope": "global"}
    ) == []
