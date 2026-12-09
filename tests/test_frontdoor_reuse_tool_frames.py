"""复用车道必须自己收尾：执行过工具就补一条终态帧。

实盘缺陷（2026-12-09，会话 web:ceo-ae8892674768）：模型带 `reuse_args=true` 又给了显式
入参，`_frontdoor_reuse_args_execution` 的执行分支跑完工具只返回结果文本，调用方照旧
直接 `return` —— 于是这一跳只发过 `tool_start`，永远没有 `tool_result`/`tool_error`：
浏览器那行一直转圈，会话侧的在飞表也留一条 `running`，直到回合收尾兜底才被接住。

这组用例守两件事：
1. 执行过工具的复用分支必须把"执行结果状态"交接出去，收尾据此补帧，且**帧与账本同源**；
2. 没执行过工具的复用分支（没有暂存、契约缺失）不许凭空补帧。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from g3ku.runtime import tool_arg_stash
from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps
from g3ku.runtime.frontdoor.tool_contract import _render_frontdoor_contract_summary
from g3ku.runtime.tool_contract_block import render_tool_contract_block

TOOL_ID = "filesystem_write"
FINGERPRINT = "tcf:" + "d" * 16


def _presence_message() -> dict[str, Any]:
    return {
        "role": "tool",
        "name": "load_tool_context",
        "tool_call_id": "call-load-1",
        "content": json.dumps(
            {
                "ok": True,
                "tool_id": TOOL_ID,
                "tool_context_fingerprint": FINGERPRINT,
                "content": render_tool_contract_block(TOOL_ID, FINGERPRINT, "# filesystem_write\n契约正文"),
            },
            ensure_ascii=False,
        ),
    }


def _carrier(*, hop: int, staged: list[dict[str, Any]], scope_key: str) -> dict[str, Any]:
    container: dict[str, Any] = {}
    for entry in staged:
        container, _item, _count = tool_arg_stash.stage_args(
            container,
            scope_key=scope_key,
            args=dict(entry),
            fingerprint=FINGERPRINT,
            staged_hop=hop - 1,
        )
    return tool_arg_stash.build_carrier(container, hop=hop)


def _ops(captured: list[dict[str, Any]]) -> CeoFrontDoorRuntimeOps:
    ops = CeoFrontDoorRuntimeOps.__new__(CeoFrontDoorRuntimeOps)

    async def _emit_progress(_self, on_progress, content, *, event_kind=None, event_data=None, tool_hint=False):
        if callable(on_progress):
            captured.append(
                {
                    "content": str(content or ""),
                    "event_kind": str(event_kind or ""),
                    "event_data": dict(event_data or {}),
                }
            )

    ops._emit_progress = _emit_progress.__get__(ops, CeoFrontDoorRuntimeOps)  # type: ignore[attr-defined]
    return ops


async def _capture(_content, **_kwargs) -> None:  # noqa: ANN001
    return None


@pytest.mark.asyncio
async def test_explicit_args_reuse_records_status_and_emits_one_terminal_frame() -> None:
    """带 reuse 又给显式入参：执行过就要收尾，帧里带 result 与同一个 call id。"""
    captured: list[dict[str, Any]] = []
    ops = _ops(captured)
    scope_key = tool_arg_stash.session_scope_key("web:shared", TOOL_ID)
    carrier = _carrier(hop=3, staged=[{"value": "a"}], scope_key=scope_key)
    runtime_context = {
        "session_key": "web:shared",
        "runtime_session": SimpleNamespace(session_key="web:shared", _frontdoor_tool_arg_stash=carrier),
        "tool_arg_stash_carrier": carrier,
    }

    async def _execute_one(arguments: dict) -> tuple[str, str]:
        return json.dumps({"ok": True, "value": (arguments or {}).get("value")}, ensure_ascii=False), "success"

    content = await ops._frontdoor_reuse_args_execution(
        tool_name=TOOL_ID,
        arguments={"reuse_args": True, "value": "a"},
        state={"messages": [_presence_message()]},
        runtime_context=runtime_context,
        execute_one=_execute_one,
        call_id="call-reuse-1",
    )
    assert content is not None

    status = await ops._conclude_frontdoor_reuse_call(
        _capture,
        runtime_context=runtime_context,
        tool_name=TOOL_ID,
        tool_call_id="call-reuse-1",
        result_text=content,
    )

    assert status == "success"
    assert len(captured) == 1, "一条 call id 恰好一条终态帧"
    assert captured[0]["event_kind"] == "tool_result"
    assert captured[0]["event_data"]["tool_call_id"] == "call-reuse-1"
    assert captured[0]["content"] == content


@pytest.mark.asyncio
async def test_batch_reuse_with_one_failure_emits_an_error_frame() -> None:
    """整批里有一项失败：帧与账本都按 error，不能让界面画成 √。"""
    captured: list[dict[str, Any]] = []
    ops = _ops(captured)
    scope_key = tool_arg_stash.session_scope_key("web:shared", TOOL_ID)
    carrier = _carrier(hop=3, staged=[{"value": "a"}, {"value": "boom"}], scope_key=scope_key)
    runtime_context = {
        "session_key": "web:shared",
        "runtime_session": SimpleNamespace(session_key="web:shared", _frontdoor_tool_arg_stash=carrier),
        "tool_arg_stash_carrier": carrier,
    }

    async def _execute_one(arguments: dict) -> tuple[str, str]:
        if str((arguments or {}).get("value")) == "boom":
            return '{"ok": false, "error": "disk full"}', "error"
        return '{"ok": true}', "success"

    content = await ops._frontdoor_reuse_args_execution(
        tool_name=TOOL_ID,
        arguments={"reuse_args": True},
        state={"messages": [_presence_message()]},
        runtime_context=runtime_context,
        execute_one=_execute_one,
        call_id="call-reuse-2",
    )
    assert content is not None

    status = await ops._conclude_frontdoor_reuse_call(
        _capture,
        runtime_context=runtime_context,
        tool_name=TOOL_ID,
        tool_call_id="call-reuse-2",
        result_text=content,
    )

    assert status == "error"
    assert len(captured) == 1
    assert captured[0]["event_kind"] == "tool_error"
    assert captured[0]["event_data"]["tool_call_id"] == "call-reuse-2"


@pytest.mark.asyncio
async def test_reuse_without_execution_emits_no_frame() -> None:
    """没有暂存可跑：只回执不动工具，补帧会凭空长出一行没有开头的结果行。"""
    captured: list[dict[str, Any]] = []
    ops = _ops(captured)
    runtime_context = {
        "session_key": "web:shared",
        "runtime_session": SimpleNamespace(session_key="web:shared", _frontdoor_tool_arg_stash={}),
        "tool_arg_stash_carrier": {},
    }

    async def _execute_one(arguments: dict) -> tuple[str, str]:
        raise AssertionError("这一档不该执行任何工具")

    content = await ops._frontdoor_reuse_args_execution(
        tool_name=TOOL_ID,
        arguments={"reuse_args": True},
        state={"messages": [_presence_message()]},
        runtime_context=runtime_context,
        execute_one=_execute_one,
        call_id="call-reuse-3",
    )
    assert content is not None

    status = await ops._conclude_frontdoor_reuse_call(
        _capture,
        runtime_context=runtime_context,
        tool_name=TOOL_ID,
        tool_call_id="call-reuse-3",
        result_text=content,
    )

    assert captured == [], "没执行过工具就不许发终态帧"
    assert status in {"success", "error"}, "账本状态仍按回执文本判"


@pytest.mark.asyncio
async def test_a_plain_call_never_records_a_reuse_execution() -> None:
    """普通调用（没打 reuse 标记）不走这条道，也就没有可补的帧。"""
    captured: list[dict[str, Any]] = []
    ops = _ops(captured)
    runtime_context = {
        "session_key": "web:shared",
        "runtime_session": SimpleNamespace(session_key="web:shared", _frontdoor_tool_arg_stash={}),
        "tool_arg_stash_carrier": {},
    }

    content = await ops._frontdoor_reuse_args_execution(
        tool_name=TOOL_ID,
        arguments={"value": "a"},
        state={"messages": [_presence_message()]},
        runtime_context=runtime_context,
        execute_one=lambda _arguments: None,  # type: ignore[arg-type,return-value]
        call_id="call-plain-1",
    )

    assert content is None
    assert ops._frontdoor_reuse_execution_status(runtime_context, "call-plain-1") == ""
    assert captured == []
    assert _render_frontdoor_contract_summary({"callable_tool_names": ["exec"]})
