"""入口闸与终局投递等待的可观测性：两条原本完全静默的等待必须有读数。

来源：2026-12-08 `task:93f215c1db72` `node:3820faa6df41` 的 26 分钟静默停摆。
现场读数是互相矛盾的三样——节点行 `in_progress`、帧相位 `waiting_tool_results`、
四次唤醒全部 `in_flight`——却没有一行日志指向"谁在等、等了多久"：

- `_drive_scheduler_loop` 第一步就 `await wait_pending_terminal_messages()`，而它的
  `gather` 没有超时：任意一件终局投递挂住，整个派发循环永久停在第一步，零日志。
  超时只能放弃"等"，收工判据仍由 `has_pending_terminal_messages()` 挡住。
- 回合入口闸（`acquire_entry_slot`）的等待期没有任何读数：`entry_gate_queued` 只统计
  真正入队的人，卡在"准入之前/之中"的形态两不当；压力态收紧/放开也不留痕。

本文件锁定的只是**读数与有界等待**，不改调度语义。
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

import main.runtime.adaptive_tool_budget as budget_module
import main.runtime.node_runner as node_runner_module
from main.runtime.adaptive_tool_budget import AdaptiveToolBudgetController
from main.runtime.node_runner import NodeRunner


class _TerminalWaitHarness(NodeRunner):
    """只装载 `wait_pending_terminal_messages` 需要的那个集合。"""

    def __init__(self, tasks) -> None:
        self._pending_terminal_messages = set(tasks or ())


@pytest.mark.asyncio
async def test_pending_terminal_wait_times_out_and_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """一件投递挂住时，等待必须有界并留下可检索的读数。"""
    fake_logger = MagicMock()
    monkeypatch.setattr(node_runner_module, 'logger', fake_logger)
    stuck = asyncio.create_task(asyncio.sleep(3600), name='node-child-final:task:1:node:stuck')
    harness = _TerminalWaitHarness({stuck})
    try:
        flushed = await harness.wait_pending_terminal_messages(timeout_seconds=0.05)

        assert flushed is False
        # 收工判据不受超时影响：消息还在路上，任务就不能被当成"静止"收工。
        assert harness.has_pending_terminal_messages() is True
        warnings = [call for call in fake_logger.warning.call_args_list if 'undelivered' in str(call)]
        assert warnings, '超时必须有 WARNING 读数'
        rendered = ' '.join(str(part) for part in warnings[0].args)
        assert 'node:stuck' in rendered
    finally:
        stuck.cancel()
        await asyncio.gather(stuck, return_exceptions=True)


@pytest.mark.asyncio
async def test_pending_terminal_wait_returns_true_when_delivery_lands(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_logger = MagicMock()
    monkeypatch.setattr(node_runner_module, 'logger', fake_logger)
    delivery = asyncio.create_task(asyncio.sleep(0.02), name='node-child-final:task:1:node:ok')
    harness = _TerminalWaitHarness({delivery})

    flushed = await harness.wait_pending_terminal_messages(timeout_seconds=2.0)

    assert flushed is True
    assert harness.has_pending_terminal_messages() is False
    assert not [call for call in fake_logger.warning.call_args_list if 'undelivered' in str(call)]


def _controller(*, execution: int = 1) -> AdaptiveToolBudgetController:
    """只配 execution 一个角色：池子=该角色地板，第二个请求必然在闸外等。"""
    controller = AdaptiveToolBudgetController(normal_limit=6, step_up=1)
    controller.configure_entry_ceilings({'execution': execution})
    return controller


@pytest.mark.asyncio
async def test_entry_slot_wait_warns_when_the_gate_holds_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """被闸挡住的等待必须留痕：谁在等、池子什么形状、压力态是什么。"""
    fake_logger = MagicMock()
    monkeypatch.setattr(budget_module, 'logger', fake_logger)
    monkeypatch.setattr(budget_module, '_ENTRY_SLOT_WAIT_WARN_SECONDS', 0.05)
    monkeypatch.setattr(budget_module, '_ENTRY_SLOT_WAIT_REWARN_SECONDS', 5.0)
    controller = _controller(execution=1)
    await controller.acquire_entry_slot(role='execution')

    waiter = asyncio.create_task(controller.acquire_entry_slot(role='execution'))
    try:
        await asyncio.sleep(0.2)
        assert waiter.done() is False, '闸位已满，第二个请求必须真的在等'
        warnings = [call for call in fake_logger.warning.call_args_list if 'entry slot wait' in str(call)]
        assert warnings, '被闸挡住的等待必须有 WARNING 读数'
        rendered = ' '.join(str(part) for part in warnings[0].args)
        assert 'role=' in rendered and 'pressure_state=' in rendered
    finally:
        controller.release_entry_slot(role='execution')
        await asyncio.wait_for(waiter, timeout=1.0)


@pytest.mark.asyncio
async def test_entry_slot_wait_is_silent_when_the_slot_is_free(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_logger = MagicMock()
    monkeypatch.setattr(budget_module, 'logger', fake_logger)
    monkeypatch.setattr(budget_module, '_ENTRY_SLOT_WAIT_WARN_SECONDS', 0.05)
    controller = _controller(execution=4)

    await controller.acquire_entry_slot(role='execution')
    await asyncio.sleep(0.1)

    assert not [call for call in fake_logger.warning.call_args_list if 'entry slot wait' in str(call)]
    controller.release_entry_slot(role='execution')


def test_pressure_transition_logs_tightening_and_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """压力态收紧/放开各留一行；同态重复不刷日志。"""
    fake_logger = MagicMock()
    monkeypatch.setattr(budget_module, 'logger', fake_logger)
    controller = _controller(execution=2)

    controller.set_budget_state('normal')
    assert not fake_logger.warning.called and not fake_logger.info.called

    controller.set_budget_state('critical')
    tightened = [call for call in fake_logger.warning.call_args_list if 'entry gate tightened' in str(call)]
    assert tightened, '收紧必须留 WARNING'
    assert 'current=critical' in ' '.join(str(part) for part in tightened[0].args)

    fake_logger.reset_mock()
    controller.set_budget_state('critical')
    assert not fake_logger.warning.called, '同态重复不刷日志'

    controller.begin_easing()
    released = [call for call in fake_logger.info.call_args_list if 'entry gate released' in str(call)]
    assert released, '放开必须留 INFO'
    assert 'previous=critical' in ' '.join(str(part) for part in released[0].args)
