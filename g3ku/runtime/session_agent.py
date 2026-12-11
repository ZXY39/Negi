from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from loguru import logger

from g3ku.core.events import AgentEvent
from g3ku.core.messages import AssistantMessage, UserInputMessage
from g3ku.core.results import RunResult
from g3ku.core.state import AgentState, StructuredError
from g3ku.prompt_trace import render_output_trace
from g3ku.providers.fallback import MODEL_RETRY_LIVE_STATES
from g3ku.runtime import skill_roster_notice as _skill_roster_notice
from g3ku.runtime import tool_arg_stash as _tool_arg_stash
from g3ku.runtime.attachments import (
    channel_attachment_descriptors,
    strip_channel_attachment_note,
)
from g3ku.runtime.cancellation import ToolCancellationToken
from g3ku.runtime.frontdoor.message_builder import (
    MEMORY_SNAPSHOT_ADOPTION_TOKEN_COMPRESSION,
    _memory_view_for_session,
    adopt_memory_snapshot,
    adopt_persona,
    refresh_memory_scope_for_fresh_turn,
)
from g3ku.runtime.frontdoor.state_models import CeoFrontdoorInterrupted
from g3ku.runtime.frontdoor.turns import (
    TOOL_INTERRUPTED_FINISH_REASON,
    apply_frontdoor_turn_tool_terminal,
    frontdoor_turns_for_turn,
    interrupt_open_tools_in_turns,
    normalize_frontdoor_turns,
)
from g3ku.runtime.reasoning_clock import ReasoningSecondsClock

_CONTROL_TOOL_NAMES = {"stop_tool_execution"}
_LEGACY_CONTROL_TOOL_NAMES = {"wait_tool_execution", "stop_tool_execution"}
_TRANSCRIPT_TURN_ID_KEY = "_transcript_turn_id"
_TRANSCRIPT_BATCH_ID_KEY = "_transcript_batch_id"
_TRANSCRIPT_STATE_KEY = "_transcript_state"
_TRANSCRIPT_STATE_PENDING = "pending"
_TRANSCRIPT_STATE_PAUSED = "paused"
_TRANSCRIPT_STATE_INTERRUPTED = "interrupted"
_TRANSCRIPT_STATE_COMPLETED = "completed"
# 可见回合因模型/供应商错误终止：用户行落终态，退出 pending 队列语义。
# 它不再被重投（消息已在失败请求的请求体里），错误行在下一次 prepare 时对账进续跑种子。
_TRANSCRIPT_STATE_FAILED = "failed"
# 轮级用量热缓存的条数上限：在飞轮与刚收尾那一帧要读，更早的轮从请求工件取。
_TURN_USAGE_MEMORY_ENTRIES = 64


def trim_turn_usage_cache(usage: Any) -> None:
    """按插入顺序丢掉最旧的轮级用量条目，把缓存压在 `_TURN_USAGE_MEMORY_ENTRIES` 条内。

    累加侧每个回合留一条，摘除侧原本只有截断路径会 pop，不封顶就等于按会话长度线性涨
    常驻内存（实测一条记录约 270 B，5k 回合的会话 1.3 MB）。读侧只在"这一轮"上取值，
    更早的轮由请求工件给出合计，所以掉旧条目与重启后内存为空是同一种形状。
    """
    if not isinstance(usage, dict) or len(usage) <= _TURN_USAGE_MEMORY_ENTRIES:
        return
    for stale_turn_id in list(usage)[: len(usage) - _TURN_USAGE_MEMORY_ENTRIES]:
        usage.pop(stale_turn_id, None)
# 回合失败时把本轮已落盘的内部提示词（心跳/cron 的规则 system + 事件束 user）翻成
# discarded，使其退出后续可重放上下文。这些消息在模型调用前就写盘（见
# _persist_internal_prompt_messages），失败回合若不回收会在每一轮请求体里反复堆积
# （实测单会话累积到占上下文 38.8%）。原始 jsonl 行保留，仅改 metadata 状态。
_TRANSCRIPT_STATE_DISCARDED = "discarded"
# 失败回合写进转录的助手行来源标记。它不是对用户的回答：待重投判据（见
# `_rehydrate_queued_follow_ups`）按它把该轮从"已回答"里摘出去。
_TRANSCRIPT_ERROR_REPLY_SOURCE = "runtime_error"
_TRANSCRIPT_PAUSED_ARCHIVE_SOURCE = "manual_pause_archive"
# 手动上下文压缩的运行态：由 api/ceo_sessions 写、由 frontdoor_inbound_hold() 读。
# 常量放在运行层，是为了让四条入站车道问的是同一个字段名（api 层依赖运行层，反向不行）。
MANUAL_COMPRESSION_STATE_ATTR = "_manual_context_compression"
MANUAL_COMPRESSION_RUNNING = "running"
# 手动压缩自己失败（provider 拒、异常）用这一档，不复用 paused：paused 只描述"操作员取消了
# 在跑的压缩"这件真发生过的事，把失败写成暂停会让操作员去找一个从没按下的按钮。
MANUAL_COMPRESSION_FAILED = "failed"
# 失败不是"可以接着走"的空闲边界：压缩失败后排队中的补充消息不自动开跑，直到操作员
# 发起下一个可见用户回合（或重新发起压缩）。只在内存里：它挡的是同进程里的自动排水
# （压缩收尾 / WS 重连），durable 队列本身保持原样。
QUEUED_FOLLOW_UP_COMPRESSION_FAILURE_HOLD_ATTR = "_queued_follow_up_compression_failure_hold"
# 操作员按下暂停之后那一次接棒用的来源名。只有它绕过手动暂停闸门：暂停正是排队条目
# 一直在等的"本轮结束"，不放行它，条目会永远挂在输入区上方（服务端等下一次可见回合，
# 浏览器只发没有 runtime_sent_at 的本地草稿）。其余"回到空闲"的缝——重连、心跳/cron
# 唤醒、压缩收尾、关机后的启动重放——照旧不自动起回合。
QUEUED_FOLLOW_UP_MANUAL_PAUSE_SOURCE = "manual_pause"
# 排队补充的发送时机。缺省（无此标记）= 插话：当前轮在工具批次结束后就收尾，本条作为
# 下一轮的第一条输入。带此标记 = after_turn：不参与跳界，等当前轮自然结束才被 drain
# 接走。两者都落在同一个 durable 队列里：浏览器关掉、刷新或切到别的会话都不影响投递。
QUEUED_FOLLOW_UP_AFTER_TURN_KEY = "_queued_follow_up_after_turn"
# 待重印的 provider tools[] 标记：手动压缩跑在回合外、够不到 preflight，所以由 api 层挂
# 一个标记，下一跳的清单定形把它当成重印边界消费掉（内联压缩自带 token_compression 信号）。
PENDING_PROVIDER_BUNDLE_RECOMMIT_ATTR = "_pending_provider_bundle_recommit"
# _internal_prompt_message_metadata 写入的内部提示词种类；翻转 discarded 时按此匹配，
# 避免误伤同 turn 的助手错误行（其 metadata 无 internal_prompt_kind）。
_INTERNAL_PROMPT_KINDS = frozenset(
    {"heartbeat_rule", "heartbeat_event_bundle", "cron_rule", "cron_event_bundle"}
)
_TASK_ID_PATTERN = re.compile(r"task:[A-Za-z0-9][\w:-]*")


@dataclass(slots=True)
class InternalPromptInjectionResult:
    """心跳/cron 内部提示词是否已经进入会话上下文。

    ``event_bundle_added`` 是内存上下文的事实：模型下一跳会看到它。``persisted``
    只表示转录写盘成功；写盘失败不回滚内存注入，否则重试会叠第二份事件束。
    """

    event_bundle_added: bool = False
    event_bundle_already_present: bool = False
    persisted: bool = False
    event_dedupe_keys: tuple[str, ...] = ()
    error: str = ""


class InternalPromptInjectionError(RuntimeError):
    """事件束没有进入上下文；调用方可以保留事件并重试注入。"""

    def __init__(self, message: str, *, result: InternalPromptInjectionResult | None = None) -> None:
        super().__init__(message)
        self.result = result


_ASSISTANT_STREAM_FLUSH_WINDOW_SECONDS = 0.075
# 思考分片比正文碎得多（实测短回答也吃掉 102 个分片），所以窗口放宽到 250ms：
# 一屏能读完一行，帧数又不会把 WS 打成每秒十几帧。
_ASSISTANT_REASONING_FLUSH_WINDOW_SECONDS = 0.25
# 快照里那一行思考的硬上限，超出即截断（展开看全文只在流式期间走内存，不落盘）。
_ASSISTANT_REASONING_TAIL_LINE_CHARS = 180
# 上下文压缩区分线：转录里一条 UI-only 的 system 行，永久标出「已折叠的历史」与
# 「之后新回合」的分界。手动压缩由 API 层写，自动（发送时）压缩由回合收尾写。
CONTEXT_COMPRESSION_MARKER_KIND = "context_compression"
CONTEXT_COMPRESSION_MARKER_LABELS = {
    "completed": "会话已压缩",
    "paused": "压缩已暂停",
    "failed": "压缩失败",
}


# 回合 finalize 尾部（转录落盘 → 记忆复核簿记 → 终态 emit）的慢阈值。正常情况
# 这一段全是本地 I/O 与队列推送，远低于 1 秒；超过阈值说明某个 await 异常。
# 2026-09 的 cron 派发挂起事故里挂起点只能靠外部看门狗 dump await 链定位，
# 这里补上「慢但最终返回了」场景的分阶段证据。
_TURN_TAIL_SLOW_WARN_SECONDS = 30.0


class _TurnTailProfiler:
    """Stage timer for the post-model finalize tail of a completed turn.

    Each ``mark`` closes one named stage; ``warn_if_slow`` logs a per-stage
    breakdown when the whole tail exceeds the threshold. A stage that never
    completes (a wedged await) is what the cron dispatch watchdog and the
    bridge slow-prompt watchdog dump live stacks for — this profiler covers
    the complementary "slow but eventually returned" case, so maintainers can
    tell transcript persistence, memory-review bookkeeping and the terminal
    emit chain apart without guessing.
    """

    def __init__(self, *, session_key: str, threshold_s: float = _TURN_TAIL_SLOW_WARN_SECONDS) -> None:
        self._session_key = str(session_key or "")
        self._threshold_s = float(threshold_s)
        self._started = time.monotonic()
        self._last = self._started
        self._stages: list[tuple[str, float]] = []

    def mark(self, stage: str) -> None:
        now = time.monotonic()
        self._stages.append((stage, now - self._last))
        self._last = now

    def warn_if_slow(self) -> None:
        total = time.monotonic() - self._started
        if total < self._threshold_s:
            return
        breakdown = (
            " | ".join(f"{name}={seconds:.1f}s" for name, seconds in self._stages)
            or "<no stage completed>"
        )
        logger.warning(
            "turn finalize tail slow for session {}: total={:.1f}s (threshold {:.0f}s) | {}",
            self._session_key,
            total,
            self._threshold_s,
            breakdown,
        )


# User-facing message shown when a turn fails. The raw exception text is kept
# for operators (error file / transcript metadata / "error" event) but never
# surfaced to channel users verbatim.
TURN_FAILED_FRIENDLY_TEXT = (
    "这一轮处理没有完成，请稍后重试；如果反复出现，请查看任务面板或错误日志了解详情。"
)

# Session-key namespaces that run the CEO frontdoor and therefore participate in
# the persisted frontdoor continuity lifecycle (completed-continuity snapshot
# write + restore). This used to be web-only, which meant a channel session
# (china:*) lost its entire baseline on process restart; the first post-restart
# internal (cron/heartbeat) turn then rebuilt the prompt with no base system
# prompt. Continuity must apply to every frontdoor session regardless of the
# channel it arrived on.
_FRONTDOOR_CONTINUITY_SESSION_KEY_PREFIXES = ("web:", "china:", "cron:", "ext:")

# 恢复 trace 时最多只读最新 N 份请求工件。真实语料里恢复侧基线与工件永远对不上
# （写侧折叠内部提示、心跳工件混在同一目录、基线尾部是工具结果那一跳，见
# note g3ku_session_load_perf），逐份扫完整个目录只会白付读盘+classify；限窗后
# 结果仍是「匹配不上 → 清空 trace」，与全扫一致。设成负数即退回全扫（回滚开关）。
_FRONTDOOR_RESTORE_ARTIFACT_SCAN_LIMIT = 3


def _frontdoor_continuity_session_key(session_key: str) -> bool:
    key = str(session_key or "").strip()
    return any(
        key.startswith(prefix) for prefix in _FRONTDOOR_CONTINUITY_SESSION_KEY_PREFIXES
    )


class RuntimeAgentSession:
    """Primary AgentSession implementation backed by the runtime engine."""

    def __init__(
        self,
        loop,
        *,
        session_key: str,
        channel: str,
        chat_id: str,
        memory_channel: str | None = None,
        memory_chat_id: str | None = None,
        defer_restore: bool = False,
    ):
        self._loop = loop
        self._channel = channel
        self._chat_id = chat_id
        self._memory_channel = str(memory_channel or channel or "unknown")
        self._memory_chat_id = str(memory_chat_id or chat_id or "unknown")
        self._multi_agent_runner = getattr(loop, "multi_agent_runner", None)
        self._state = AgentState(
            session_key=session_key,
            system_prompt="",
            model=str(getattr(loop, "model", "")),
            reasoning_effort=getattr(loop, "reasoning_effort", None),
        )
        self._listeners: set[Callable[[AgentEvent], Awaitable[None] | None]] = set()
        self._last_prompt: str | UserInputMessage = ""
        self._event_log: list[dict] = []
        self._pending_tool_call_names: dict[str, str] = {}
        self._pending_tool_name_calls: dict[str, deque[str]] = {}
        # 在飞工具的账本形状明细：刷新重连与手动暂停要能把这几行原样重建出来，
        # 而 `_pending_tool_call_names` 只有 id→名字，撑不起一行工具卡。
        self._pending_tool_call_details: dict[str, dict[str, Any]] = {}
        self._tool_seq: int = 0
        self._active_cancel_token: ToolCancellationToken | None = None
        self._tool_job_runner = None
        self._tool_job_notify_tasks: set[asyncio.Task[Any]] = set()
        self._preserved_inflight_turn: dict[str, Any] | None = None
        self._follow_up_transition_snapshot: dict[str, Any] | None = None
        self._paused_execution_context: dict[str, Any] | None = None
        self._interrupted_turn_recovery: dict[str, Any] | None = None
        self._frontdoor_turns: list[dict[str, Any]] = []
        self._compression_state: dict[str, Any] = {}
        self._semantic_context_state: dict[str, Any] = {}
        self._frontdoor_repair_required_tool_items: list[dict[str, Any]] = []
        self._frontdoor_repair_required_skill_items: list[dict[str, Any]] = []
        self._frontdoor_selection_debug: dict[str, Any] = {}
        self._frontdoor_request_body_messages: list[dict[str, Any]] = []
        # 图片保留台账与附录锚点：durable 基线仍是纯文本，像素按台账在装配期重展开。
        self._frontdoor_image_ledger: list[dict[str, Any]] = []
        self._frontdoor_image_anchor: int | None = None
        self._frontdoor_image_last_shrink_reason: str = ""
        self._frontdoor_history_shrink_reason: str = ""
        self._frontdoor_pending_shrink_reason: str = ""
        self._frontdoor_token_preflight_diagnostics: dict[str, Any] = {}
        self._frontdoor_model_retry_status: dict[str, Any] | None = None
        # 本轮是否真实发生过内联 token 压缩（任一请求 applied 即置位，轮首清零）。
        # 只表达“当轮压缩事件”，与跨轮残留的 _frontdoor_history_shrink_reason 不同。
        self._frontdoor_token_compression_applied_turn: bool = False
        # 长期记忆快照的会话级冻结值：注入侧只读它，改写只发生在采纳点
        # （会话首请求 / 压缩轮末 / 手动压缩成功后）。None = 本会话尚未采纳。
        self._frontdoor_memory_snapshot_text: str | None = None
        self._frontdoor_memory_snapshot_adopted_at: str = ""
        self._frontdoor_memory_snapshot_adoption_reason: str = ""
        self._frontdoor_compression_generation_seq: int = 0
        self._active_frontdoor_compression_generation: int | None = None
        self._cancelled_frontdoor_compression_generations: set[int] = set()
        self._frontdoor_actual_request_path: str = ""
        # durable 基线的写入代号：只在唯一前进点 `_persist_frontdoor_actual_request` 递增。
        # 手动压缩拿它做"我读到的基线还是不是当前基线"的判定——渠道回合注册在 None 键上，
        # pause 既停不掉它也等不到它（external_turns 模块 docstring），所以压缩在途时
        # 完全可能有一个用旧种子组装的回合先/后落盘（实盘：17,956 tok 摘要 18 秒后被
        # 115,338 tok 覆盖）。没有这条判定，闸门只能挡住"新起的回合"，挡不住"已经在跑的回合"。
        self._frontdoor_baseline_revision: int = 0
        self._frontdoor_actual_request_history: list[dict[str, Any]] = []
        self._frontdoor_previous_actual_request_path: str = ""
        self._frontdoor_previous_actual_request_history: list[dict[str, Any]] = []
        self._frontdoor_prompt_cache_key_hash: str = ""
        self._frontdoor_actual_request_hash: str = ""
        self._frontdoor_actual_request_message_count: int = 0
        self._frontdoor_actual_tool_schema_hash: str = ""
        self._frontdoor_capability_snapshot_exposure_revision: str = ""
        self._frontdoor_visible_tool_ids: list[str] = []
        self._frontdoor_visible_skill_ids: list[str] = []
        self._frontdoor_provider_tool_schema_names: list[str] = []
        self._frontdoor_restore_source: str = "none"
        self._frontdoor_baseline_sync_decision: str = ""
        self._frontdoor_completed_continuity_bridge_pending: bool = False
        self._last_stop_reason: str = ""
        self._active_turn_id: str | None = None
        # 每轮可见 frontdoor 请求的累计 token 用量（turn_id -> {input_tokens, output_tokens, cache_hit_tokens, call_count}）。
        # 只在内存中累积、O(1) 更新，供气泡下方实时展示，不做磁盘读取。
        self._frontdoor_turn_usage: dict[str, dict[str, int]] = {}
        self._active_batch_id: str | None = None
        self._active_user_batch_inputs: list[UserInputMessage] = []
        # 接棒任务（唤醒/压缩/重连结束后替队列起回合）在本会话内单实例：
        # 多个触发点只合并成一次检查，不叠加模型轮次。
        self._queued_follow_up_dispatch_task: asyncio.Task[Any] | None = None
        self._queued_follow_up_dispatch_sources: set[str] = set()
        self._last_verified_task_ids: list[str] = []
        self._last_dispatched_task_ids: list[str] = []
        self._assistant_stream_seq: int = 0
        self._assistant_stream_pending_text: str = ""
        self._assistant_stream_last_emitted_text: str = ""
        self._assistant_stream_last_emit_monotonic: float = 0.0
        self._assistant_stream_flush_task: asyncio.Task[Any] | None = None
        self._assistant_segment_open: bool = False
        # 思维链实时车道：只活在内存里，全文永不落盘（见 `_assistant_reasoning_snapshot`）。
        self._reasoning_text: str = ""
        self._reasoning_pending: str = ""
        self._reasoning_seq: int = 0
        self._reasoning_attempt: int = 0
        # 秒表在共用模块里（节点轮次那条车道用的是同一份口径），这里只挂实例。
        self._reasoning_clock: ReasoningSecondsClock = ReasoningSecondsClock()
        self._reasoning_last_emit_monotonic: float = 0.0
        self._reasoning_flush_task: asyncio.Task[Any] | None = None
        # 回合级累计（多跳回合那一行要报整回合，不只是最后一跳）；按 turn_id 划界，
        # 不依赖各处 reset 的调用顺序。
        self._reasoning_turn_key: str = ""
        self._reasoning_chars_total: int = 0
        self._reasoning_est_tokens_total: int = 0
        self._turn_lock = asyncio.Lock()
        # 读盘恢复不在构造函数里做：构造只做内存初始化（asyncio 对象必须留在事件
        # 循环线程创建），恢复由 `restore_persistent_state()` 在调用侧执行；握手路径
        # 把它 offload 到 CEO 会话 IO 执行器，避免阻塞事件循环。
        self._persistent_state_restore_lock = threading.Lock()
        self._persistent_state_restored = False
        # 直接构造（历史用法）仍在构造期恢复；runtime_manager 走 defer_restore=True，
        # 把这次读盘留给调用侧 offload（WS 握手）。
        if not defer_restore:
            self.restore_persistent_state()

    @property
    def state(self) -> AgentState:
        return self._state

    def subscribe(self, listener: Callable[[AgentEvent], Awaitable[None] | None]):
        self._listeners.add(listener)

        def _unsubscribe() -> None:
            self._listeners.discard(listener)

        return _unsubscribe

    def state_dict(self) -> dict:
        data = asdict(self._state)
        data["session_id"] = self._state.session_key
        data["pending_tool_calls"] = sorted(self._state.pending_tool_calls)
        if self._state.last_error is not None:
            data["last_error"] = asdict(self._state.last_error)
        if self._last_stop_reason:
            data["stop_reason"] = self._last_stop_reason
        # 回合外的手动压缩没有 inflight turn 可挂载进度，state 快照是它唯一的实时通道。
        compression = self._compression_snapshot()
        if compression:
            data["compression"] = compression
        return data

    @staticmethod
    def _normalized_name_list(values: Any, *, sort_values: bool = False) -> list[str]:
        normalized: list[str] = []
        for raw in list(values or []):
            name = str(raw or "").strip()
            if not name or name in normalized:
                continue
            normalized.append(name)
        if sort_values:
            return sorted(normalized)
        return normalized

    @staticmethod
    def _restorable_frontdoor_request_body_messages(
        request_messages: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        from g3ku.runtime.web_ceo_sessions import restorable_frontdoor_request_body_messages

        return restorable_frontdoor_request_body_messages(request_messages)

    @staticmethod
    def _frontdoor_actual_request_history_record_from_payload(
        payload: dict[str, Any],
        *,
        artifact_path: str,
    ) -> dict[str, Any]:
        return {
            "path": str(artifact_path or "").strip(),
            "request_id": str(payload.get("request_id") or "").strip(),
            "created_at": str(payload.get("created_at") or "").strip(),
            "persisted_at": str(payload.get("persisted_at") or "").strip(),
            "turn_id": str(payload.get("turn_id") or "").strip(),
            "actual_request_hash": str(payload.get("actual_request_hash") or "").strip(),
            "actual_request_message_count": int(payload.get("actual_request_message_count") or 0),
            "actual_tool_schema_hash": str(payload.get("actual_tool_schema_hash") or "").strip(),
            "prompt_cache_key_hash": str(payload.get("prompt_cache_key_hash") or "").strip(),
            "provider_model": str(payload.get("provider_model") or "").strip(),
        }

    @classmethod
    def _frontdoor_request_body_match_normalized_value(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                str(key): cls._frontdoor_request_body_match_normalized_value(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [cls._frontdoor_request_body_match_normalized_value(item) for item in value]
        if isinstance(value, str):
            return value.replace("\r\n", "\n").rstrip()
        return value

    @classmethod
    def _frontdoor_request_body_messages_match(
        cls,
        first: list[dict[str, Any]] | None,
        second: list[dict[str, Any]] | None,
    ) -> bool:
        first_records = [dict(item) for item in list(first or []) if isinstance(item, dict)]
        second_records = [dict(item) for item in list(second or []) if isinstance(item, dict)]
        if len(first_records) != len(second_records):
            return False
        return all(
            cls._frontdoor_request_body_match_normalized_value(left)
            == cls._frontdoor_request_body_match_normalized_value(right)
            for left, right in zip(first_records, second_records)
        )

    @staticmethod
    def _frontdoor_actual_request_payload_from_path(request_path: str) -> dict[str, Any]:
        path = Path(str(request_path or "").strip())
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return dict(payload) if isinstance(payload, dict) else {}

    @staticmethod
    def _frontdoor_actual_request_trace_candidate_paths(
        *,
        actual_request_path: str,
        actual_request_history: list[dict[str, Any]] | None,
    ) -> list[str]:
        candidates: list[str] = []
        for raw_path in [
            str(actual_request_path or "").strip(),
            *[
                str(item.get("path") or "").strip()
                for item in list(actual_request_history or [])
                if isinstance(item, dict)
            ],
        ]:
            if not raw_path or raw_path in candidates:
                continue
            candidates.append(raw_path)
        return candidates

    def _clear_frontdoor_actual_request_trace(self) -> None:
        self._frontdoor_actual_request_path = ""
        self._frontdoor_actual_request_history = []
        self._frontdoor_prompt_cache_key_hash = ""
        self._frontdoor_actual_request_hash = ""
        self._frontdoor_actual_request_message_count = 0
        self._frontdoor_actual_tool_schema_hash = ""

    def _apply_frontdoor_actual_request_trace_from_payload(
        self,
        payload: dict[str, Any] | None,
        *,
        artifact_path: str,
    ) -> bool:
        if not isinstance(payload, dict) or not payload:
            return False
        history_record = self._frontdoor_actual_request_history_record_from_payload(
            payload,
            artifact_path=str(artifact_path or "").strip(),
        )
        actual_request_path = str(artifact_path or "").strip()
        self._frontdoor_actual_request_path = actual_request_path
        self._frontdoor_actual_request_history = [history_record]
        self._frontdoor_prompt_cache_key_hash = str(
            payload.get("prompt_cache_key_hash") or history_record.get("prompt_cache_key_hash") or ""
        ).strip()
        self._frontdoor_actual_request_hash = str(
            payload.get("actual_request_hash") or history_record.get("actual_request_hash") or ""
        ).strip()
        self._frontdoor_actual_request_message_count = int(
            payload.get("actual_request_message_count")
            or history_record.get("actual_request_message_count")
            or 0
        )
        self._frontdoor_actual_tool_schema_hash = str(
            payload.get("actual_tool_schema_hash") or history_record.get("actual_tool_schema_hash") or ""
        ).strip()
        return True

    def _frontdoor_actual_request_trace_is_usable(self) -> bool:
        restored_baseline = [
            dict(item)
            for item in list(getattr(self, "_frontdoor_request_body_messages", []) or [])
            if isinstance(item, dict)
        ]
        if not restored_baseline:
            return False
        candidate_paths = self._frontdoor_actual_request_trace_candidate_paths(
            actual_request_path=str(getattr(self, "_frontdoor_actual_request_path", "") or "").strip(),
            actual_request_history=[
                dict(item)
                for item in list(getattr(self, "_frontdoor_actual_request_history", []) or [])
                if isinstance(item, dict)
            ],
        )
        for candidate_path in candidate_paths:
            payload = self._frontdoor_actual_request_payload_from_path(candidate_path)
            if not payload:
                continue
            request_messages = [
                dict(item)
                for item in list(payload.get("request_messages") or [])
                if isinstance(item, dict)
            ]
            durable_messages = self._restorable_frontdoor_request_body_messages(request_messages)
            if not self._frontdoor_request_body_messages_match(restored_baseline, durable_messages):
                continue
            return self._apply_frontdoor_actual_request_trace_from_payload(
                payload,
                artifact_path=candidate_path,
            )
        return False

    def _restore_frontdoor_actual_request_trace_from_matching_artifact(self, session_key: str) -> bool:
        try:
            from g3ku.runtime.web_ceo_sessions import actual_request_dir_for_session
        except Exception:
            return False
        restored_baseline = [
            dict(item)
            for item in list(getattr(self, "_frontdoor_request_body_messages", []) or [])
            if isinstance(item, dict)
        ]
        if not restored_baseline:
            return False
        request_dir = actual_request_dir_for_session(session_key, create=False)
        if not request_dir.exists():
            return False
        try:
            artifact_paths = sorted(request_dir.glob("*.json"), reverse=True)
        except Exception:
            return False
        scan_limit = int(_FRONTDOOR_RESTORE_ARTIFACT_SCAN_LIMIT)
        if scan_limit >= 0:
            artifact_paths = artifact_paths[:scan_limit]
        for artifact_path in artifact_paths:
            payload = self._frontdoor_actual_request_payload_from_path(str(artifact_path.resolve()))
            if not payload:
                continue
            request_messages = [
                dict(item)
                for item in list(payload.get("request_messages") or [])
                if isinstance(item, dict)
            ]
            durable_messages = self._restorable_frontdoor_request_body_messages(request_messages)
            if not self._frontdoor_request_body_messages_match(restored_baseline, durable_messages):
                continue
            return self._apply_frontdoor_actual_request_trace_from_payload(
                payload,
                artifact_path=str(artifact_path.resolve()),
            )
        return False

    def _recompute_frontdoor_completed_continuity_bridge_pending(
        self,
        *,
        source: str,
        allow_continuity_bridge: bool,
    ) -> None:
        latest_history = [
            dict(item)
            for item in list(getattr(self, "_frontdoor_actual_request_history", []) or [])
            if isinstance(item, dict)
        ]
        bridge_path = str(getattr(self, "_frontdoor_actual_request_path", "") or "").strip()
        if not bridge_path and latest_history:
            bridge_path = str(latest_history[-1].get("path") or "").strip()
        self._frontdoor_completed_continuity_bridge_pending = bool(
            allow_continuity_bridge
            and str(source or "").strip() in {"paused_snapshot", "inflight_snapshot", "completed_continuity"}
            and bridge_path
            and Path(bridge_path).exists()
            and self._frontdoor_capability_snapshot_exposure_revision
            and self._frontdoor_provider_tool_schema_names
        )

    def _enrich_restored_frontdoor_actual_request_trace(
        self,
        *,
        session_key: str,
        source: str,
        allow_continuity_bridge: bool,
    ) -> None:
        if not self._frontdoor_actual_request_trace_is_usable():
            if not self._restore_frontdoor_actual_request_trace_from_matching_artifact(session_key):
                self._clear_frontdoor_actual_request_trace()
        self._recompute_frontdoor_completed_continuity_bridge_pending(
            source=source,
            allow_continuity_bridge=allow_continuity_bridge,
        )

    def _restore_frontdoor_state_from_payload(
        self,
        payload: dict[str, Any] | None,
        *,
        source: str,
        allow_continuity_bridge: bool,
    ) -> bool:
        if not isinstance(payload, dict) or not payload:
            return False
        frontdoor_request_body_messages = self._restorable_frontdoor_request_body_messages(
            payload.get("frontdoor_request_body_messages")
        )
        if not frontdoor_request_body_messages:
            return False
        self._frontdoor_request_body_messages = list(frontdoor_request_body_messages)
        self._frontdoor_history_shrink_reason = str(
            payload.get("frontdoor_history_shrink_reason") or ""
        ).strip()
        self._frontdoor_token_preflight_diagnostics = dict(
            payload.get("frontdoor_token_preflight_diagnostics") or {}
        )
        self._frontdoor_turns = normalize_frontdoor_turns(payload.get("frontdoor_turns"))
        actual_request_path = str(
            payload.get("frontdoor_actual_request_path") or payload.get("actual_request_path") or ""
        ).strip()
        actual_request_history = [
            dict(item)
            for item in list(
                payload.get("frontdoor_actual_request_history") or payload.get("actual_request_history") or []
            )
            if isinstance(item, dict)
        ]
        self._frontdoor_actual_request_path = actual_request_path
        self._frontdoor_actual_request_history = actual_request_history
        # 摘要任务随进程一起没了，所以恢复回来的 `running` 一定是假的——不挡在这里，
        # 已经把它写进连续性文件的会话每次重启都会重新钉住那条「上下文压缩中」。
        self._compression_state = self._adopt_compression_state(
            payload.get("compression_state") or payload.get("compression") or {}
        )
        self._semantic_context_state = dict(payload.get("semantic_context_state") or {})
        self._frontdoor_capability_snapshot_exposure_revision = str(
            payload.get("capability_snapshot_exposure_revision") or ""
        ).strip()
        self._frontdoor_visible_tool_ids = self._normalized_name_list(payload.get("visible_tool_ids"))
        self._frontdoor_visible_skill_ids = self._normalized_name_list(payload.get("visible_skill_ids"))
        # 一次性提示的台账：基线里已经带着投过的那条提示，台账跟着基线走才不会
        # 重启后重复投、也不会截断后把名字永久忘掉。**载荷没带这个键时不动**——
        # 有些基线载荷（如手动压缩重写出来的那份）本来就不带它，无条件覆盖等于把
        # 台账抹掉，压缩那一跳就没有名字可搬，退场判定也会误读成"全部不可读"。
        if "skill_roster_notice_context" in payload:
            _skill_roster_notice.set_notice_context(
                f"session:{str(getattr(getattr(self, 'state', None), 'session_key', '') or '').strip()}",
                payload.get("skill_roster_notice_context"),
            )
        # 入参暂存与 roster 同一条纪律：**载荷没带这个键时不动**。基线载荷里缺键不等于
        # "模型没暂存过任何东西"，覆盖成空会把刚拿到的可复用入参抹掉；而带键时按归一化
        # 形状收，脏条目不进执行侧。跳序与条目同刻还原——只还原条目不还原跳序，重启后
        # 第一跳就会把"上一跳刚暂存的"判成过期（或反过来判成还没到期）。
        if "tool_arg_stash" in payload or "tool_arg_stash_hop" in payload:
            self._frontdoor_tool_arg_stash = _tool_arg_stash.build_carrier(
                payload.get("tool_arg_stash"),
                hop=_tool_arg_stash.read_hop(payload),
            )
        self._frontdoor_provider_tool_schema_names = self._normalized_name_list(
            payload.get("provider_tool_schema_names")
        )
        # 台账与 roster 同一条纪律：载荷没带这个键时不动，缺键不等于"没有保留过图"。
        if "frontdoor_image_ledger" in payload:
            from g3ku.runtime.image_retention import normalize_ledger

            self._frontdoor_image_ledger = normalize_ledger(payload.get("frontdoor_image_ledger"))
            anchor = payload.get("frontdoor_image_anchor")
            self._frontdoor_image_anchor = int(anchor) if isinstance(anchor, int) and anchor >= 0 else None
        # 钉住的头部原文与重印代数：载荷没带这些键时不动——手动压缩重写出来的那份本来就不带，
        # 覆盖成空等于下一跳整段重渲头部（头部一改就顶掉身后全部前缀）。
        if "pinned_contract_text" in payload or "skill_roster_epoch" in payload:
            from g3ku.runtime.frontdoor.tool_contract import restore_pinned_contract_state

            restore_pinned_contract_state(
                self,
                session_key=str(getattr(getattr(self, "state", None), "session_key", "") or "").strip(),
                text=payload.get("pinned_contract_text"),
                revision=payload.get("pinned_contract_revision"),
                skill_ids=payload.get("pinned_contract_skill_ids"),
                epoch=payload.get("skill_roster_epoch"),
            )
        # 钉住整表的载体：载荷真带了路径才动，且只在进程内载体为空时覆盖（与钉住头部同一条
        # 纪律）——本回合刚跨过重印边界时属性里那份是刚重渲的，被旧文件盖回去等于抹掉重印。
        if "pinned_tool_bundle_path" in payload:
            from g3ku.runtime.frontdoor.pinned_tool_bundle import restore_pinned_tool_bundle_state

            restore_pinned_tool_bundle_state(
                self,
                session_key=str(getattr(getattr(self, "state", None), "session_key", "") or "").strip(),
                path=payload.get("pinned_tool_bundle_path"),
                revision=payload.get("pinned_tool_bundle_revision"),
            )
        self._frontdoor_model_retry_status = None
        self._frontdoor_restore_source = str(source or "none").strip() or "none"
        self._frontdoor_baseline_sync_decision = str(
            payload.get("frontdoor_baseline_sync_decision") or ""
        ).strip()
        last_history = actual_request_history[-1] if actual_request_history else {}
        self._frontdoor_prompt_cache_key_hash = str(
            payload.get("frontdoor_prompt_cache_key_hash")
            or payload.get("prompt_cache_key_hash")
            or last_history.get("prompt_cache_key_hash")
            or ""
        ).strip()
        self._frontdoor_actual_request_hash = str(
            payload.get("frontdoor_actual_request_hash")
            or payload.get("actual_request_hash")
            or last_history.get("actual_request_hash")
            or ""
        ).strip()
        self._frontdoor_actual_request_message_count = int(
            payload.get("frontdoor_actual_request_message_count")
            or payload.get("actual_request_message_count")
            or last_history.get("actual_request_message_count")
            or 0
        )
        self._frontdoor_actual_tool_schema_hash = str(
            payload.get("frontdoor_actual_tool_schema_hash")
            or payload.get("actual_tool_schema_hash")
            or last_history.get("actual_tool_schema_hash")
            or ""
        ).strip()
        self._recompute_frontdoor_completed_continuity_bridge_pending(
            source=source,
            allow_continuity_bridge=allow_continuity_bridge,
        )
        return True

    def apply_history_truncation_state(
        self,
        payload: dict[str, Any] | None,
        *,
        removed_turn_ids: list[str] | None = None,
    ) -> None:
        """把编辑重发/Fork 截断后的连续性状态应用到 live 会话对象（就地变更）。

        调用方必须已持有 ``_turn_lock``。``payload`` 携带非空基线时走既有
        continuity 恢复路径；空基线（截断到会话开头）显式重置全部 frontdoor
        状态，让下一轮走无基线 cold 路径。无论哪个分支都清理轮级缓存，
        保证被截断轮次的内存状态不会泄漏进下一轮。
        """
        restored = False
        if isinstance(payload, dict) and payload:
            restored = self._restore_frontdoor_state_from_payload(
                payload,
                source="completed_continuity",
                allow_continuity_bridge=False,
            )
        if not restored:
            self._frontdoor_request_body_messages = []
            self._frontdoor_history_shrink_reason = str(
                (payload or {}).get("frontdoor_history_shrink_reason") or ""
            ).strip()
            self._frontdoor_pending_shrink_reason = ""
            self._frontdoor_token_preflight_diagnostics = {}
            self._frontdoor_actual_request_path = ""
            self._frontdoor_actual_request_history = []
            self._frontdoor_turns = []
            self._compression_state = {}
            self._semantic_context_state = {}
            self._frontdoor_model_retry_status = None
            self._frontdoor_prompt_cache_key_hash = ""
            self._frontdoor_actual_request_hash = ""
            self._frontdoor_actual_request_message_count = 0
            self._frontdoor_actual_tool_schema_hash = ""
            self._frontdoor_restore_source = "none"
            self._frontdoor_baseline_sync_decision = ""
            self._frontdoor_token_compression_applied_turn = False
            # 空基线载荷里这三份名单本来就是空的，但恢复路径读到空基线就早退
            # （`_restore_frontdoor_state_from_payload`），一份都没落到会话对象上。
            # 不补这一步，截断后那一跳继续沿用截断前钉住的 `tools[]` 与头部名单：
            # 派发面点到的新名字不在清单里，得先 load 一次才调得动。按当轮全集重播种
            # 多付的是 `system` + `tools[]` 那一截字节，正文本来就已随基线清空重付。
            # 截断到会话开头：基线里没有那条提示，台账也必须回到"没投过"，否则那个名字
            # 从此再不会出现（只清历史不清台账 = 永久遗忘）。
            _skill_roster_notice.set_notice_context(
                f"session:{str(getattr(getattr(self, 'state', None), 'session_key', '') or '').strip()}",
                _skill_roster_notice.drop_records_after(
                    (payload or {}).get("skill_roster_notice_context"),
                    cutoff_iso=str((payload or {}).get("updated_at") or "").strip(),
                ),
            )
            # 同一刀也要落在暂存上：留着截断点之后暂存的入参，等于让一段已被抹掉的
            # "将来"还能被执行一次。
            self._frontdoor_tool_arg_stash = _tool_arg_stash.build_carrier(
                _tool_arg_stash.drop_staged_after(
                    _tool_arg_stash.carrier_container(payload or {}),
                    cutoff_iso=str((payload or {}).get("updated_at") or "").strip(),
                ),
                hop=_tool_arg_stash.read_hop(payload),
            )
            self._frontdoor_visible_tool_ids = self._normalized_name_list(
                (payload or {}).get("visible_tool_ids")
            )
            self._frontdoor_visible_skill_ids = self._normalized_name_list(
                (payload or {}).get("visible_skill_ids")
            )
            self._frontdoor_provider_tool_schema_names = self._normalized_name_list(
                (payload or {}).get("provider_tool_schema_names")
            )
            self._frontdoor_capability_snapshot_exposure_revision = str(
                (payload or {}).get("capability_snapshot_exposure_revision") or ""
            ).strip()
            from g3ku.runtime.frontdoor.tool_contract import drop_pinned_contract_state

            drop_pinned_contract_state(self, session_key=self._state.session_key)
        self._frontdoor_previous_actual_request_path = ""
        self._frontdoor_previous_actual_request_history = []
        self._frontdoor_completed_continuity_bridge_pending = False
        self._frontdoor_selection_debug = {}
        self._frontdoor_repair_required_tool_items = []
        self._frontdoor_repair_required_skill_items = []
        # 轮级缓存清理：被截断轮次的任何内存状态都不得残留。
        removed = {
            str(item or "").strip()
            for item in list(removed_turn_ids or [])
            if str(item or "").strip()
        }
        for turn_id in removed:
            self._frontdoor_turn_usage.pop(turn_id, None)
        try:
            self._state.queued_follow_up_messages.clear()
        except Exception:
            pass
        self._preserved_inflight_turn = None
        self._follow_up_transition_snapshot = None
        self.clear_paused_execution_context()
        try:
            self._state.messages.clear()
        except Exception:
            pass
        self._active_turn_id = None
        self._clear_user_batch_context()
        self._last_verified_task_ids = []
        self._last_dispatched_task_ids = []
        self._assistant_stream_pending_text = ""
        self._assistant_stream_last_emitted_text = ""
        self._assistant_segment_open = False

    def _restore_frontdoor_state_from_latest_actual_request_artifact(self, session_key: str) -> bool:
        try:
            from g3ku.runtime.web_ceo_sessions import actual_request_dir_for_session
        except Exception:
            return False
        request_dir = actual_request_dir_for_session(session_key, create=False)
        if not request_dir.exists():
            return False
        try:
            artifact_paths = sorted(request_dir.glob("*.json"), reverse=True)
        except Exception:
            return False
        for artifact_path in artifact_paths:
            try:
                payload = json.loads(artifact_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            request_messages = [
                dict(item)
                for item in list(payload.get("request_messages") or [])
                if isinstance(item, dict)
            ]
            durable_messages = self._restorable_frontdoor_request_body_messages(request_messages)
            if not durable_messages:
                continue
            history_record = self._frontdoor_actual_request_history_record_from_payload(
                payload,
                artifact_path=str(artifact_path.resolve()),
            )
            return self._restore_frontdoor_state_from_payload(
                {
                    "frontdoor_request_body_messages": durable_messages,
                    "frontdoor_history_shrink_reason": str(
                        payload.get("frontdoor_history_shrink_reason") or ""
                    ).strip(),
                    "frontdoor_token_preflight_diagnostics": dict(
                        payload.get("frontdoor_token_preflight_diagnostics") or {}
                    ),
                    "frontdoor_actual_request_path": str(artifact_path.resolve()),
                    "frontdoor_actual_request_history": [history_record],
                    "prompt_cache_key_hash": str(payload.get("prompt_cache_key_hash") or "").strip(),
                    "actual_request_hash": str(payload.get("actual_request_hash") or "").strip(),
                    "actual_request_message_count": int(payload.get("actual_request_message_count") or 0),
                    "actual_tool_schema_hash": str(payload.get("actual_tool_schema_hash") or "").strip(),
                },
                source="actual_request_artifact",
                allow_continuity_bridge=False,
            )
        return False

    def restore_persistent_state(self) -> str:
        """执行读盘恢复：frontdoor 连续性、崩溃回合标记、排队条目接回。

        构造只做内存初始化，这三步原本在 `__init__` 里同步跑，冷会话会把握手
        事件循环堵上数秒。幂等且线程安全：并发握手对同一会话只会真正执行一次，
        后到者等锁后直接返回；`SessionRuntimeManager.get_or_create` 默认仍调用它，
        非握手入口的既有语义不变。
        """
        with self._persistent_state_restore_lock:
            if self._persistent_state_restored:
                return self._frontdoor_restore_source
            self._restore_frontdoor_persistent_state()
            self._recover_interrupted_primary_turn()
            self._rehydrate_queued_follow_ups()
            self._persistent_state_restored = True
            return self._frontdoor_restore_source

    def _restore_frontdoor_persistent_state(self) -> str:
        session_key = str(self._state.session_key or "").strip()
        if not _frontdoor_continuity_session_key(session_key):
            self._frontdoor_restore_source = "none"
            return "none"
        if getattr(self._loop, "sessions", None) is None:
            self._frontdoor_restore_source = "none"
            return "none"
        try:
            from g3ku.runtime.web_ceo_sessions import (
                read_completed_continuity_snapshot,
                read_inflight_turn_snapshot,
                read_paused_execution_context,
            )
        except Exception:
            self._frontdoor_restore_source = "none"
            return "none"
        candidates = (
            ("paused_snapshot", read_paused_execution_context(session_key), True),
            ("inflight_snapshot", read_inflight_turn_snapshot(session_key), True),
            ("completed_continuity", read_completed_continuity_snapshot(session_key), True),
        )
        for source, payload, allow_bridge in candidates:
            if self._restore_frontdoor_state_from_payload(
                payload,
                source=source,
                allow_continuity_bridge=allow_bridge,
            ):
                self._enrich_restored_frontdoor_actual_request_trace(
                    session_key=session_key,
                    source=source,
                    allow_continuity_bridge=allow_bridge,
                )
                return self._frontdoor_restore_source
        if self._restore_frontdoor_state_from_latest_actual_request_artifact(session_key):
            return self._frontdoor_restore_source
        self._frontdoor_restore_source = "none"
        self._frontdoor_completed_continuity_bridge_pending = False
        return "none"

    def _consume_completed_continuity_bridge(self) -> dict[str, Any]:
        """续跑首跳把上一跳的钉住名单与曝光锚带给这一跳；能力集变化不再摘掉它。

        `tools[]` 只在重印边界（token 压缩、手动压缩、空闲窗口第一跳）改名册，而重启不是
        边界——摘名等于在这一跳重铺清单，身后全部存活正文跟着重付（实盘对照：纯重启那一跳
        835 uncached，同时带能力变化那一跳 10,452）。权限收回的承载点是执行准入与尾块
        `denied_tools`，见 `tool-and-skill-system.md`「Provider Tool Surface」。

        带不带来得起来只由结构性判据决定（上一跳 artifact 还在盘、名单与锚非空），那一条
        已由 `_recompute_frontdoor_completed_continuity_bridge_pending` 把守，这里不叠第二道。
        """
        if not self._frontdoor_completed_continuity_bridge_pending:
            return {"carried": False}
        self._frontdoor_completed_continuity_bridge_pending = False
        return {
            "carried": True,
            "exposure_revision": str(self._frontdoor_capability_snapshot_exposure_revision or ""),
            "provider_tool_schema_names": list(self._frontdoor_provider_tool_schema_names),
        }

    def _sync_completed_continuity_snapshot(self, *, source_reason: str, internal_turn: bool = False) -> None:
        session_key = str(self._state.session_key or "").strip()
        if not _frontdoor_continuity_session_key(session_key):
            return
        try:
            from g3ku.runtime.web_ceo_sessions import write_completed_continuity_snapshot
        except Exception:
            logger.debug("Completed continuity sync unavailable for {}", session_key)
            return
        payload: dict[str, Any] | None = None
        try:
            shrink_reason = str(getattr(self, "_frontdoor_history_shrink_reason", "") or "").strip()
            if not shrink_reason:
                shrink_reason = str(getattr(self, "_frontdoor_pending_shrink_reason", "") or "").strip()
            payload = {
                "frontdoor_request_body_messages": [
                    dict(item)
                    for item in list(getattr(self, "_frontdoor_request_body_messages", []) or [])
                    if isinstance(item, dict)
                ],
                "frontdoor_history_shrink_reason": shrink_reason,
                "frontdoor_token_preflight_diagnostics": copy.deepcopy(
                    getattr(self, "_frontdoor_token_preflight_diagnostics", None) or {}
                ),
                "frontdoor_actual_request_path": str(
                    getattr(self, "_frontdoor_actual_request_path", "") or ""
                ).strip(),
                "frontdoor_actual_request_history": [
                    dict(item)
                    for item in list(getattr(self, "_frontdoor_actual_request_history", []) or [])
                    if isinstance(item, dict)
                ],
                "frontdoor_turns": normalize_frontdoor_turns(
                    getattr(self, "_frontdoor_turns", None)
                ),
                # 每跳的观测读数（在场三档 / 清扫计数）。CEO-only 回合既没有 task/node 帧，
                # 请求工件里又只有 request_messages——不在这份载荷里落盘，读数就只活在内存。
                "frontdoor_selection_debug": copy.deepcopy(
                    getattr(self, "_frontdoor_selection_debug", None) or {}
                ),
                "compression_state": copy.deepcopy(getattr(self, "_compression_state", None) or {}),
                "semantic_context_state": copy.deepcopy(
                    getattr(self, "_semantic_context_state", None) or {}
                ),
                "capability_snapshot_exposure_revision": str(
                    getattr(self, "_frontdoor_capability_snapshot_exposure_revision", "") or ""
                ).strip(),
                "visible_tool_ids": list(
                    self._normalized_name_list(getattr(self, "_frontdoor_visible_tool_ids", []))
                ),
                "visible_skill_ids": list(
                    self._normalized_name_list(getattr(self, "_frontdoor_visible_skill_ids", []))
                ),
                # 新增可读 skill 的一次性提示台账：重启/续跑后靠它不重复投。
                "skill_roster_notice_context": _skill_roster_notice.notice_context_for(
                    f"session:{str(session_key or '').strip()}"
                ),
                # 入参暂存（`reuse_args` 的可复用面）与 roster 同一条路落盘：不落盘的后果
                # 不是"少一份状态"，而是模型下一跳填了 reuse_args 却被告知没有可复用入参。
                # 容器与跳序两个键：侧车是白名单装配的，少列一个就静默不落盘。
                "tool_arg_stash": _tool_arg_stash.carrier_container(
                    getattr(self, "_frontdoor_tool_arg_stash", {}) or {}
                ),
                "tool_arg_stash_hop": _tool_arg_stash.read_hop(
                    getattr(self, "_frontdoor_tool_arg_stash", {}) or {}
                ),
                "provider_tool_schema_names": list(
                    self._normalized_name_list(
                        getattr(self, "_frontdoor_provider_tool_schema_names", [])
                    )
                ),
                # 图片保留台账：不落盘的话重启后像素无法重展开，模型手里只剩路径。
                "frontdoor_image_ledger": copy.deepcopy(
                    getattr(self, "_frontdoor_image_ledger", []) or []
                ),
                "frontdoor_image_anchor": getattr(self, "_frontdoor_image_anchor", None),
                # 钉进头部的静态声明原文与它的重印代数。不落盘的话，重启后第一跳只能按当轮
                # 可见集重渲头部——可见集在停机期间动过一次（增删 skill）就让头部少一行或多
                # 一行，头部一改身后全部前缀重付。名单过期本身由一次性提示与
                # `load_skill_context` 三态回执承载，不是重渲头部的理由。
                "pinned_contract_text": str(
                    getattr(self, "_frontdoor_pinned_contract_text", "") or ""
                ),
                "pinned_contract_revision": str(
                    getattr(self, "_frontdoor_pinned_contract_revision", "") or ""
                ).strip(),
                # 钉住整表本体不在侧车里——它约 16 KB，而基线载荷每跳都可能重写。侧车只带
                # 路径与内容 revision（先例：`frontdoor_actual_request_path`），重启后按这对
                # 值把文件读回来。
                "pinned_tool_bundle_path": str(
                    getattr(self, "_frontdoor_pinned_tool_bundle_path", "") or ""
                ).strip(),
                "pinned_tool_bundle_revision": str(
                    getattr(self, "_frontdoor_pinned_tool_bundle_revision", "") or ""
                ).strip(),
                "pinned_contract_skill_ids": list(
                    self._normalized_name_list(
                        getattr(self, "_frontdoor_pinned_contract_skill_ids", [])
                    )
                ),
                "skill_roster_epoch": int(
                    getattr(self, "_frontdoor_skill_roster_epoch", 0) or 0
                ),
                "frontdoor_restore_source": str(
                    getattr(self, "_frontdoor_restore_source", "none") or "none"
                ).strip()
                or "none",
                "frontdoor_baseline_sync_decision": str(
                    getattr(self, "_frontdoor_baseline_sync_decision", "") or ""
                ).strip(),
                "source_reason": str(source_reason or "").strip(),
            }
            write_completed_continuity_snapshot(session_key, payload)
        except Exception:
            logger.debug("Skipped completed continuity sync for {}", session_key)
            return
        # 每轮边界快照：与 completed continuity sidecar 同一份载荷按当前 turn_id upsert。
        # 同轮多次写互相覆盖，轮末 finalize 的写入即该轮终态；为编辑重发/Fork 提供
        # "截止该轮"的精确截断数据源。best-effort：失败只影响截断资格，不影响回合。
        # 内部轮（heartbeat/cron）不写：它们没有可点击的用户消息，却按同一个窗口修剪，
        # 心跳跑得比用户回合密，会把用户轮的快照全挤掉。
        try:
            from g3ku.runtime.web_ceo_sessions import write_turn_boundary_snapshot

            turn_id = str(getattr(self, "_active_turn_id", "") or "").strip()
            if turn_id and not internal_turn and isinstance(payload, dict) and payload:
                write_turn_boundary_snapshot(session_key, turn_id, payload)
        except Exception:
            logger.debug("Skipped turn boundary snapshot for {}", session_key)

    def paused_execution_context_snapshot(self) -> dict[str, Any] | None:
        if self._paused_execution_context is not None:
            return copy.deepcopy(self._paused_execution_context)
        session_key = str(self._state.session_key or "").strip()
        if not session_key.startswith("web:"):
            return None
        try:
            from g3ku.runtime.web_ceo_sessions import read_paused_execution_context

            snapshot = read_paused_execution_context(session_key)
        except Exception:
            logger.debug("paused execution context restore skipped for {}", session_key)
            return None
        if isinstance(snapshot, dict) and snapshot:
            self._paused_execution_context = copy.deepcopy(snapshot)
            return copy.deepcopy(self._paused_execution_context)
        return None

    def _set_paused_execution_context(self, snapshot: dict[str, Any] | None) -> None:
        self._paused_execution_context = copy.deepcopy(snapshot) if isinstance(snapshot, dict) and snapshot else None
        self._sync_persisted_paused_execution_context()

    def clear_paused_execution_context(self) -> None:
        self._paused_execution_context = None
        self._sync_persisted_paused_execution_context()

    def _preserve_frontdoor_actual_request_trace_for_next_visible_turn(self) -> None:
        actual_request_path = str(getattr(self, "_frontdoor_actual_request_path", "") or "").strip()
        actual_request_history = [
            dict(item)
            for item in list(getattr(self, "_frontdoor_actual_request_history", []) or [])
            if isinstance(item, dict)
        ]
        if actual_request_path or actual_request_history:
            self._frontdoor_previous_actual_request_path = actual_request_path
            self._frontdoor_previous_actual_request_history = actual_request_history

    def _normalize_live_context(self, live_context: dict[str, str] | None) -> dict[str, str]:
        current_channel = str(getattr(self, "_channel", "") or "cli").strip() or "cli"
        current_chat_id = str(getattr(self, "_chat_id", "") or "direct").strip() or "direct"
        current_memory_channel = (
            str(getattr(self, "_memory_channel", "") or current_channel).strip() or current_channel
        )
        current_memory_chat_id = (
            str(getattr(self, "_memory_chat_id", "") or current_chat_id).strip() or current_chat_id
        )
        payload = live_context if isinstance(live_context, dict) else {}
        return {
            "channel": str(payload.get("channel") or current_channel).strip() or current_channel,
            "chat_id": str(payload.get("chat_id") or current_chat_id).strip() or current_chat_id,
            "memory_channel": str(payload.get("memory_channel") or current_memory_channel).strip()
            or current_memory_channel,
            "memory_chat_id": str(payload.get("memory_chat_id") or current_memory_chat_id).strip()
            or current_memory_chat_id,
        }

    def _apply_live_context(self, live_context: dict[str, str] | None) -> None:
        normalized = self._normalize_live_context(live_context)
        self._channel = normalized["channel"]
        self._chat_id = normalized["chat_id"]
        self._memory_channel = normalized["memory_channel"]
        self._memory_chat_id = normalized["memory_chat_id"]

    def _now(self) -> str:
        return datetime.now().isoformat()

    @staticmethod
    def _history_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, str):
                    text = item.strip()
                    if text:
                        parts.append(text)
                    continue
                if not isinstance(item, dict):
                    continue
                text = item.get("text", item.get("content", ""))
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
            return "\n".join(parts).strip()
        return str(content or "")

    @staticmethod
    def _turn_metadata_value(message: dict[str, Any], key: str) -> str:
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        return str(metadata.get(key) or "").strip()

    @classmethod
    def _message_turn_id(cls, message: dict[str, Any]) -> str:
        return cls._turn_metadata_value(message, _TRANSCRIPT_TURN_ID_KEY)

    @classmethod
    def _message_transcript_state(cls, message: dict[str, Any]) -> str:
        return cls._turn_metadata_value(message, _TRANSCRIPT_STATE_KEY)

    @classmethod
    def _message_batch_id(cls, message: dict[str, Any]) -> str:
        return cls._turn_metadata_value(message, _TRANSCRIPT_BATCH_ID_KEY)

    @staticmethod
    def _build_turn_metadata(
        metadata: dict[str, Any] | None,
        *,
        turn_id: str,
        transcript_state: str,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        payload = dict(metadata or {})
        payload[_TRANSCRIPT_TURN_ID_KEY] = str(turn_id or "").strip()
        payload[_TRANSCRIPT_STATE_KEY] = str(transcript_state or "").strip()
        resolved_batch_id = str(batch_id or payload.get(_TRANSCRIPT_BATCH_ID_KEY) or "").strip()
        if resolved_batch_id:
            payload[_TRANSCRIPT_BATCH_ID_KEY] = resolved_batch_id
        return payload

    @staticmethod
    def _internal_prompt_message_metadata(
        *,
        source: str,
        internal_prompt_kind: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "source": str(source or "").strip().lower(),
            "prompt_visible": True,
            "ui_visible": False,
            "internal_prompt_kind": str(internal_prompt_kind or "").strip(),
        }
        for key, value in dict(extra or {}).items():
            if value in (None, "", [], {}):
                continue
            payload[str(key)] = value
        return payload

    @staticmethod
    def _new_turn_id() -> str:
        return uuid.uuid4().hex[:16]

    @staticmethod
    def _new_batch_id() -> str:
        return uuid.uuid4().hex[:16]

    @staticmethod
    def _serialize_pending_interrupts(values: list[Any]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for raw in list(values or []):
            items.append(
                {
                    "id": str(getattr(raw, "interrupt_id", getattr(raw, "id", "")) or ""),
                    "value": getattr(raw, "value", None),
                }
            )
        return items

    @staticmethod
    def _normalize_verified_task_ids(values: Any) -> list[str]:
        items = list(values) if isinstance(values, (list, tuple, set)) else [values]
        normalized: list[str] = []
        for raw in items:
            task_id = str(raw or "").strip()
            if not task_id.startswith("task:") or task_id in normalized:
                continue
            normalized.append(task_id)
        return normalized

    def _turn_dispatched_task_ids(self) -> list[str]:
        """本回合派发出的任务号：取自运行时自己写的工具结果，不经存在性闸门。

        与 `verified_task_ids` 的分工是一条轴：verified 要进模型可见的派发尾注，
        所以必须证那行真的存在；这里的句柄是给外部调用方接着用的，工具结果里
        写了什么号就是什么号。闸门版在实盘 3 次派发里只落了 1 次。
        """
        return self._normalize_verified_task_ids(getattr(self, "_last_dispatched_task_ids", None))

    @classmethod
    def _extract_task_ids_from_text(cls, value: Any) -> list[str]:
        return cls._normalize_verified_task_ids(_TASK_ID_PATTERN.findall(str(value or "")))

    def _successful_async_dispatch_task_ids(self, interaction_flow: list[dict[str, Any]]) -> list[str]:
        task_ids: list[str] = []
        for item in reversed(list(interaction_flow or [])):
            if str(item.get("tool_name") or "").strip() != "create_async_task":
                continue
            if str(item.get("status") or "").strip().lower() != "success":
                continue
            for candidate in (
                item.get("text"),
                item.get("output_text"),
                item.get("output_preview_text"),
                item.get("arguments_text"),
            ):
                for task_id in self._extract_task_ids_from_text(candidate):
                    if task_id not in task_ids:
                        task_ids.append(task_id)
        return task_ids

    @classmethod
    def _task_ids_from_turns(cls, turns: list[dict[str, Any]] | None) -> list[str]:
        task_ids: list[str] = []
        for turn in list(turns or []):
            if not isinstance(turn, dict):
                continue
            for tool in list(turn.get("tools") or []):
                if not isinstance(tool, dict):
                    continue
                for candidate in (
                    tool.get("output_text"),
                    tool.get("output_preview_text"),
                    tool.get("arguments_text"),
                ):
                    for task_id in cls._extract_task_ids_from_text(candidate):
                        if task_id not in task_ids:
                            task_ids.append(task_id)
        return task_ids

    def _recover_dispatched_async_runtime_error(
        self,
        exc: Exception,
        *,
        interaction_flow: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        from g3ku.providers.fallback import is_internal_runtime_model_error

        if not is_internal_runtime_model_error(exc):
            return None
        task_ids = self._successful_async_dispatch_task_ids(interaction_flow)
        if not task_ids:
            return None
        primary_task_id = task_ids[0]
        fallback_text = (
            f"后台任务已经建立，任务号 `{primary_task_id}`。"
            "当前回写遇到暂时异常，但后台任务仍在运行，完成后会继续同步结果。"
        )
        recovered_visible_text = self._best_effort_async_dispatch_visible_text(task_ids=task_ids)
        if recovered_visible_text:
            if any(task_id in recovered_visible_text for task_id in task_ids):
                recovered_text = recovered_visible_text
            else:
                recovered_text = f"{recovered_visible_text}\n\n{fallback_text}"
        else:
            recovered_text = fallback_text
        return {
            "text": recovered_text,
            "task_ids": task_ids,
        }

    def _best_effort_async_dispatch_visible_text(self, *, task_ids: list[str]) -> str:
        return str(self._state.latest_message or "").strip()

    def _ensure_user_turn_id(self, user_input: UserInputMessage, *, reuse_active: bool = True) -> str:
        metadata = dict(user_input.metadata or {})
        # 心跳 / cron 是独立回合，不继承可见轮的 active id：两轮共用一个 turn_id 会把
        # 上一轮的正文与工具并进本轮的 turns 账本（frontdoor_turns 按 turn_id 切片），
        # 网页按 turn 画轨道时就会把上一轮的中途输出与工具再重复画一遍。续跑轮复用
        # 被截断回合 id 的行为由 `_adopt_interrupted_turn_id_for_resume` 显式覆盖。
        internal_prompt = self._internal_prompt_source(user_input) is not None
        active_turn_id = self._active_turn_id if (reuse_active and not internal_prompt) else None
        turn_id = str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or active_turn_id or "").strip()
        if not turn_id:
            turn_id = self._new_turn_id()
        if metadata.get(_TRANSCRIPT_TURN_ID_KEY) != turn_id:
            metadata[_TRANSCRIPT_TURN_ID_KEY] = turn_id
            user_input.metadata = metadata
        self._active_turn_id = turn_id
        return turn_id

    def _ensure_user_batch_id(self, user_input: UserInputMessage, *, batch_id: str | None = None) -> str:
        metadata = dict(user_input.metadata or {})
        resolved_batch_id = str(
            batch_id
            or metadata.get(_TRANSCRIPT_BATCH_ID_KEY)
            or self._active_batch_id
            or ""
        ).strip()
        if not resolved_batch_id:
            resolved_batch_id = self._new_batch_id()
        if metadata.get(_TRANSCRIPT_BATCH_ID_KEY) != resolved_batch_id:
            metadata[_TRANSCRIPT_BATCH_ID_KEY] = resolved_batch_id
            user_input.metadata = metadata
        self._active_batch_id = resolved_batch_id
        return resolved_batch_id

    def _configure_user_batch(
        self,
        user_inputs: list[UserInputMessage],
        *,
        batch_id: str | None = None,
    ) -> list[UserInputMessage]:
        configured: list[UserInputMessage] = []
        resolved_batch_id = str(batch_id or "").strip() or None
        for item in list(user_inputs or []):
            if not isinstance(item, UserInputMessage):
                continue
            self._ensure_user_turn_id(item, reuse_active=False)
            resolved_batch_id = self._ensure_user_batch_id(item, batch_id=resolved_batch_id)
            configured.append(item)
        self._active_user_batch_inputs = list(configured)
        self._active_batch_id = str(resolved_batch_id or "").strip() or None
        return configured

    def _current_user_batch_inputs(self, fallback_user_input: UserInputMessage | None = None) -> list[UserInputMessage]:
        if self._active_user_batch_inputs:
            return list(self._active_user_batch_inputs)
        return [fallback_user_input] if isinstance(fallback_user_input, UserInputMessage) else []

    def _clear_user_batch_context(self) -> None:
        self._active_user_batch_inputs = []
        self._active_batch_id = None

    def _batch_query_text(self, user_inputs: list[UserInputMessage]) -> str:
        parts: list[str] = []
        for user_input in list(user_inputs or []):
            text = self._history_text(getattr(user_input, "content", ""))
            if text.strip():
                parts.append(text)
        return "\n\n".join(parts).strip()

    def _current_turn_id(self, prompt: Any | None = None) -> str:
        current = self._last_prompt if prompt is None else prompt
        if isinstance(current, UserInputMessage):
            # 内部轮（心跳/cron）与可见轮同一套判据，见 `_ensure_user_turn_id`。
            return self._ensure_user_turn_id(current)
        return str(self._active_turn_id or "").strip()

    def _turn_usage_payload(self, turn_id: str) -> dict[str, int] | None:
        """本轮已累计的 frontdoor 用量，规范化成可直接挂到 transcript 与事件上的字典。

        没有累计（新会话的第一回合在 prompt 之前会话对象还不存在时也会走到）返回 None，
        调用方据此不写 usage 键——把空数字对外播报比不播更坏。
        """
        if not turn_id:
            return None
        entry = (getattr(self, "_frontdoor_turn_usage", None) or {}).get(turn_id)
        if not isinstance(entry, dict):
            return None
        if not any(int(entry.get(field) or 0) for field in ("input_tokens", "output_tokens", "cache_hit_tokens")):
            return None
        payload = {
            "input_tokens": int(entry.get("input_tokens") or 0),
            "output_tokens": int(entry.get("output_tokens") or 0),
            "cache_hit_tokens": int(entry.get("cache_hit_tokens") or 0),
            "call_count": int(entry.get("call_count") or 0),
        }
        if "thinking_tokens" in entry:
            # provider 报过的思考 token 真值随 usage 一起出：转录行的 `thinking.tokens`
            # 读它，历史那一行才去得了「~」估算标记。没报的保持缺键，不写 0。
            payload["thinking_tokens"] = int(entry.get("thinking_tokens") or 0)
        return payload

    def _sticker_sheet_turn_text_prefix(self, text: str, turn_id: str) -> str:
        """只调用了成功 ``show_sticker_category`` 的那几轮，正文垫在出站正文前面。

        那一跳的正文是给用户看的答复（"找到了，这组表情挺全…"），而最终输出只带最后一跳；
        渠道端按 ``message_end`` 投递，不垫回去用户就只收到收尾那一句和一张图。
        只改这一处出站正文：转录行与模型上下文仍各自保存模型原文。
        """
        raw = str(text or "")
        turn_key = str(turn_id or "").strip()
        if not raw or not turn_key:
            return raw
        parts: list[str] = []
        for turn in frontdoor_turns_for_turn(getattr(self, "_frontdoor_turns", None), turn_key):
            tools = list(turn.get("tools") or [])
            if not tools:
                continue
            if not all(
                str(tool.get("tool_name") or "").strip() == "show_sticker_category"
                and str(tool.get("status") or "").strip().lower() != "error"
                for tool in tools
            ):
                continue
            part = str(turn.get("text") or "").strip()
            if part and part not in raw and part not in parts:
                parts.append(part)
        if not parts:
            return raw
        return "\n\n".join([*parts, raw])

    @classmethod
    def _find_transcript_user_index(cls, persisted_session: Any, *, turn_id: str) -> int | None:
        normalized_turn_id = str(turn_id or "").strip()
        if not normalized_turn_id:
            return None
        messages = list(getattr(persisted_session, "messages", []) or [])
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if not isinstance(message, dict):
                continue
            if str(message.get("role") or "").strip().lower() != "user":
                continue
            if cls._message_turn_id(message) != normalized_turn_id:
                continue
            return index
        return None

    @staticmethod
    def _message_top_level_turn_id(message: dict[str, Any]) -> str:
        return str(message.get("turn_id") or "").strip()

    @classmethod
    def _find_archived_paused_assistant_index(cls, persisted_session: Any, *, turn_id: str) -> int | None:
        normalized_turn_id = str(turn_id or "").strip()
        if not normalized_turn_id:
            return None
        messages = list(getattr(persisted_session, "messages", []) or [])
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if not isinstance(message, dict):
                continue
            if str(message.get("role") or "").strip().lower() != "assistant":
                continue
            metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
            if str(metadata.get("source") or "").strip().lower() != "manual_pause_archive":
                continue
            if cls._message_top_level_turn_id(message) != normalized_turn_id:
                continue
            return index
        return None

    @classmethod
    def _find_resumable_paused_archive_turn_id(cls, persisted_session: Any) -> str:
        """转录尾部仍是暂停归档行时，返回它所属回合的 turn_id，否则返回空。

        停机账本只记会话键、暂停 sidecar 在 `pause(manual=True)` 收尾时就被删掉，所以
        被截断回合的 turn_id 在重启后只有这条 `manual_pause_archive` 行还带着。只认最后
        一条助手行：它后面已经出现过别的助手行，说明这条请求已被别的回合接手。
        """
        messages = list(getattr(persisted_session, "messages", []) or [])
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if not isinstance(message, dict):
                continue
            if str(message.get("role") or "").strip().lower() != "assistant":
                continue
            metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
            is_archive = str(metadata.get("source") or "").strip().lower() == "manual_pause_archive"
            still_paused = str(message.get("status") or "").strip().lower() == _TRANSCRIPT_STATE_PAUSED
            if not is_archive or not still_paused:
                return ""
            return cls._message_top_level_turn_id(message)
        return ""

    def _adopt_interrupted_turn_id_for_resume(self, user_input: UserInputMessage) -> str:
        """续跑轮复用被截断回合的 turn_id，让一个请求在转录里只留一行回复。

        只在 `heartbeat_reason` 单独成束为 `shutdown_resume` / `turn_interrupted` 时认领：
        与终态/失速事件混成一束时（reason 变 `mixed`）这一轮答的不只是用户那条被截断的
        提问，并进气泡等于把别人的回复挂到用户的提问下面。混合束的收口仍由
        `_persist_turn_transcript` 按 `turn_interrupted_turn_id` 完成。
        """
        metadata = dict(getattr(user_input, "metadata", None) or {})
        if not bool(metadata.get("heartbeat_internal")):
            return ""
        heartbeat_reason = str(metadata.get("heartbeat_reason") or "").strip().lower()
        if heartbeat_reason not in {"shutdown_resume", "turn_interrupted"}:
            return ""
        active_turn_id = str(self._active_turn_id or "").strip()
        input_turn_id = str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip()
        # `_persist_internal_prompt_messages` 会先为本条心跳输入生成一个内部 turn_id；
        # 那是隐藏规则/事件束行的 id，不是用户被截断回合的 id，可以在这一条车道覆盖。
        # 已有且不属于本输入的 active id 说明有真回合在跑，不能抢。
        if active_turn_id and input_turn_id != active_turn_id:
            return ""
        if heartbeat_reason == "turn_interrupted":
            turn_id = str(metadata.get("turn_interrupted_turn_id") or "").strip()
            if not turn_id:
                recovery = getattr(self, "_interrupted_turn_recovery", None)
                if isinstance(recovery, dict):
                    turn_id = str(recovery.get("turn_id") or "").strip()
            if not turn_id:
                try:
                    persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
                    rows = list(getattr(persisted_session, "messages", None) or [])
                    row = self._latest_unanswered_interrupted_user_row(persisted_session, rows)
                    turn_id = self._message_turn_id(row) if isinstance(row, dict) else ""
                except Exception:
                    turn_id = ""
        else:
            try:
                persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
                turn_id = self._find_resumable_paused_archive_turn_id(persisted_session)
            except Exception:
                turn_id = ""
        if not turn_id:
            return ""
        metadata[_TRANSCRIPT_TURN_ID_KEY] = turn_id
        user_input.metadata = metadata
        self._active_turn_id = turn_id
        self._seed_turn_usage_from_artifacts(turn_id)
        return turn_id

    def _bound_turn_usage_cache(self) -> None:
        """轮级用量是热缓存：只有正在飞的轮与刚收尾那一帧读它，更早的轮由请求工件给。"""
        trim_turn_usage_cache(getattr(self, "_frontdoor_turn_usage", None))

    def _seed_turn_usage_from_artifacts(self, turn_id: str) -> None:
        """把截断前那几跳的用量接回累加器，续跑轮的数字才接着涨而不是从 0 重来。

        `_frontdoor_turn_usage` 只在内存里、重启即空，而同一 turn_id 的历史合计由请求工件
        给出（会话快照重建读的就是这份）。只在认领时读一次，不进轮内热路径。
        """
        if not isinstance(getattr(self, "_frontdoor_turn_usage", None), dict):
            self._frontdoor_turn_usage = {}
        if turn_id in self._frontdoor_turn_usage:
            return
        try:
            from g3ku.runtime.web_ceo_sessions import read_session_turn_token_usage

            entry = (read_session_turn_token_usage(self._state.session_key) or {}).get(turn_id)
        except Exception:
            return
        if isinstance(entry, dict) and entry:
            self._frontdoor_turn_usage[turn_id] = dict(entry)
            self._bound_turn_usage_cache()

    def _overwrite_archived_paused_assistant_row(
        self,
        persisted_session: Any,
        *,
        index: int,
        assistant_text: str,
        assistant_payload: dict[str, Any],
    ) -> None:
        """续跑轮的回复就地写回暂停归档行，取代在尾部另起一行。

        `status: paused` 与 `metadata.history_visible: False` 随 metadata 整体换掉——
        留着前者气泡一直显示已暂停，留着后者这条回复不进模型种子。
        """
        messages = getattr(persisted_session, "messages", None)
        if not isinstance(messages, list):
            return
        row = dict(messages[index])
        payload = dict(assistant_payload or {})
        row["content"] = assistant_text
        row["timestamp"] = self._now()
        row["turn_id"] = str(payload.get("turn_id") or "")
        row["metadata"] = dict(payload.get("metadata") or {})
        row.pop("status", None)
        for key in ("usage", "compression"):
            if isinstance(payload.get(key), dict):
                row[key] = dict(payload[key])
            else:
                row.pop(key, None)
        messages[index] = row
        if hasattr(persisted_session, "updated_at"):
            persisted_session.updated_at = datetime.now()

    def _complete_paused_user_message_for_turn(self, persisted_session: Any, turn_id: str) -> int:
        """把这条请求自己的暂停用户行升成 completed：续跑轮就是它的接手者。

        内部回合走不到 `_complete_lingering_paused_user_messages`（那段只挂在可见用户回合
        分支上），留着 paused 会让 `_reconcile_paused_user_turns_into_seed` 在之后每一轮把
        这条已回答的提问重新补进请求体尾部。只按 turn_id 精确升这一条，不做全局清扫。
        """
        messages = getattr(persisted_session, "messages", None)
        if not isinstance(messages, list) or not turn_id:
            return 0
        flipped = 0
        for index, raw in enumerate(list(messages)):
            if not isinstance(raw, dict):
                continue
            if str(raw.get("role") or "").strip().lower() != "user":
                continue
            if self._message_turn_id(raw) != turn_id:
                continue
            metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            if str(metadata.get(_TRANSCRIPT_STATE_KEY) or "").strip().lower() != _TRANSCRIPT_STATE_PAUSED:
                continue
            updated = dict(raw)
            updated_metadata = dict(metadata)
            updated_metadata[_TRANSCRIPT_STATE_KEY] = _TRANSCRIPT_STATE_COMPLETED
            updated["metadata"] = updated_metadata
            messages[index] = updated
            flipped += 1
        return flipped

    def _upsert_transcript_user_message(
        self,
        *,
        persisted_session: Any,
        user_input: UserInputMessage,
        user_text: str,
        transcript_state: str,
    ) -> None:
        turn_id = self._ensure_user_turn_id(user_input)
        batch_id = self._ensure_user_batch_id(user_input)
        metadata = self._build_turn_metadata(
            dict(user_input.metadata or {}),
            turn_id=turn_id,
            transcript_state=transcript_state,
            batch_id=batch_id,
        )
        user_input.metadata = metadata
        existing_index = self._find_transcript_user_index(persisted_session, turn_id=turn_id)
        if existing_index is None:
            persisted_session.add_message(
                "user",
                user_text,
                attachments=list(user_input.attachments or []),
                metadata=metadata,
            )
            return
        existing = dict(persisted_session.messages[existing_index])
        existing["content"] = user_text
        existing["attachments"] = list(user_input.attachments or [])
        existing["metadata"] = metadata
        if not str(existing.get("timestamp") or "").strip():
            existing["timestamp"] = self._now()
        persisted_session.messages[existing_index] = existing
        if hasattr(persisted_session, "updated_at"):
            persisted_session.updated_at = datetime.now()

    def _complete_lingering_paused_user_messages(self, persisted_session: Any) -> int:
        """一个用户可见回合正常完成后，把仍残留 paused 状态的转录用户条目提升为 completed。

        paused 条目由 `_persist_manual_pause_user_messages` 写入：手动暂停的回合不会
        再走完成路径，也没有其他路径把它们推进到 completed。而
        `_reconcile_paused_user_turns_into_seed`（frontdoor 续跑种子对账）会在每个回合
        开始时把所有 prompt-visible 的 paused 用户消息补到种子尾部——于是卡在 paused
        的历史消息会在之后每一轮的请求体尾部、紧邻当前用户消息且没有任何助手回复地
        反复出现，制造“从未被回答的用户提问”的假象，诱导模型重复处理早已回答过的
        问题（详见 docs/architecture/context-and-cache-troubleshooting.md 的“残留
        paused 转录条目”陷阱）。当一个新的用户回合正常完成时，这些残留条目要么已经
        被对账进本轮或前几轮的种子并得到处理，要么已被新输入取代，应随回合完成退役。

        注意：运行时错误路径不能调用本方法——出错回合的请求体未必完成基线回写，
        此时把 paused 条目提升为 completed 会让对账机制停止补发，用户消息可能从此
        在模型上下文里消失。"""
        flipped = 0
        messages = getattr(persisted_session, "messages", None)
        if not isinstance(messages, list):
            return 0
        for index, raw in enumerate(list(messages)):
            if not isinstance(raw, dict):
                continue
            if str(raw.get("role") or "").strip().lower() != "user":
                continue
            metadata = raw.get("metadata")
            if not isinstance(metadata, dict):
                continue
            if str(metadata.get(_TRANSCRIPT_STATE_KEY) or "").strip().lower() != _TRANSCRIPT_STATE_PAUSED:
                continue
            updated = dict(raw)
            updated_metadata = dict(metadata)
            updated_metadata[_TRANSCRIPT_STATE_KEY] = _TRANSCRIPT_STATE_COMPLETED
            updated["metadata"] = updated_metadata
            messages[index] = updated
            flipped += 1
        if flipped:
            logger.debug(
                "Completed {} lingering paused transcript user message(s) for {}",
                flipped,
                self._state.session_key,
            )
        return flipped

    def _retire_consumed_pending_user_messages(self, persisted_session: Any) -> int:
        """回合正常完成后，把**本轮真的接走过**的 pending 用户行翻成 completed。

        pending 行是排队队列的 durable 记录：`queue_follow_up_batch` 入队时写它，
        `_rehydrate_queued_follow_ups` 在会话重建时按它接回队列。回合完成时内存队列
        里已经没有这一条，说明本进程不再打算派发它（已被某轮消费，或被更新的输入取
        代）；行留在 pending 只会让下一次重建把它当作从未回答的提问重新投喂。

        只认本轮批次里的行（`_active_user_batch_inputs`：主输入 + 本轮 drain 进来的
        补充）。实盘 ``web:ceo-f2fa04192251``：一个回合被取消后既没落助手行、用户行也
        没被升态，之后 08:57 的心跳回合把这条与本批无关的 pending 行退役成了 completed
        ——这条提问就此同时失去回答与重投资格。孤儿 pending 行的终态只能由真正回答它的
        那一轮授予。

        主要漏点是内部（心跳/cron）回合：它在 prepare 阶段清空批次上下文，完成时又
        整段跳过用户行回写，于是它中途消费的 follow-up 行永远停在 pending。补充消息
        现在只在回合开始时被接走（工具边界不再并进同轮），所以接走它的那一轮一定把
        它带在 `_active_user_batch_inputs` 里，这条车道仍然覆盖得到。

        与 `_complete_lingering_paused_user_messages` 同一条硬约束：只在正常完成路径
        调用。错误/取消路径的内存队列可能仍持有这些条目，提前翻体会让 durable 那一
        半失去真相，消息从此在模型上下文里消失。"""
        messages = getattr(persisted_session, "messages", None)
        if not isinstance(messages, list):
            return 0
        live_turn_ids = {
            self._user_input_turn_id(item)
            for item in list(self._state.queued_follow_up_messages or [])
            if self._user_input_turn_id(item)
        }
        batch_turn_ids = {
            self._user_input_turn_id(item)
            for item in list(self._current_user_batch_inputs(None) or [])
            if self._user_input_turn_id(item)
        }
        flipped = 0
        for index, raw in enumerate(list(messages)):
            if not isinstance(raw, dict):
                continue
            if str(raw.get("role") or "").strip().lower() != "user":
                continue
            metadata = raw.get("metadata")
            if not isinstance(metadata, dict):
                continue
            if str(metadata.get(_TRANSCRIPT_STATE_KEY) or "").strip().lower() != _TRANSCRIPT_STATE_PENDING:
                continue
            turn_id = str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip()
            if turn_id and turn_id in live_turn_ids:
                continue
            if not turn_id or turn_id not in batch_turn_ids:
                continue
            updated = dict(raw)
            updated_metadata = dict(metadata)
            updated_metadata[_TRANSCRIPT_STATE_KEY] = _TRANSCRIPT_STATE_COMPLETED
            updated["metadata"] = updated_metadata
            messages[index] = updated
            flipped += 1
        if flipped:
            logger.info(
                "Retired {} consumed pending transcript user message(s) for {}",
                flipped,
                self._state.session_key,
            )
        return flipped

    def _settle_unanswered_user_inputs(
        self,
        user_input: UserInputMessage,
        *,
        persisted_session: Any = None,
    ) -> int:
        """把失败回合本批用户行落 `failed` 终态，返回落态条数。

        `pending` 的旧含义是"内存队列还打算派发它"；失败回合的输入已经进了失败请求的
        请求体（续跑基线），继续留在队列只会让下一次激活把同一句话再发一遍。终态化之后
        重连/启动/下一轮都不会再接回它；错误信息由 frontdoor prepare 的对账进入下一轮
        上下文，模型从中断处自行决定继续或说明。
        """
        if persisted_session is None:
            try:
                persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
            except Exception:
                logger.debug(
                    "failed turn user row settlement skipped for {}",
                    self._state.session_key,
                )
                return 0
        settled = 0
        for item in self._current_user_batch_inputs(user_input):
            if not isinstance(item, UserInputMessage):
                continue
            text = self._history_text(item.content)
            if not text.strip() and not item.attachments:
                continue
            turn_id = self._user_input_turn_id(item)
            if not turn_id:
                continue
            index = self._find_transcript_user_index(persisted_session, turn_id=turn_id)
            rows = getattr(persisted_session, "messages", None)
            if index is None or not isinstance(rows, list) or index >= len(rows):
                continue
            row = rows[index]
            if not isinstance(row, dict):
                continue
            current_state = self._message_transcript_state(row).strip().lower()
            if current_state == _TRANSCRIPT_STATE_FAILED:
                continue
            if current_state != _TRANSCRIPT_STATE_PENDING:
                # 成功收尾/暂停归档等其它终态不允许被失败路径降级。
                continue
            if self._mark_transcript_user_state(
                persisted_session,
                turn_id=turn_id,
                state=_TRANSCRIPT_STATE_FAILED,
                persist=False,
            ):
                settled += 1
        if settled:
            try:
                self._loop.sessions.save(persisted_session)
            except Exception:
                logger.debug(
                    "failed turn user row settlement save skipped for {}",
                    self._state.session_key,
                )
            logger.info(
                "Settled {} failed user message(s) for {} after turn failure",
                settled,
                self._state.session_key,
            )
        return settled

    def _mirror_completed_continuity_as_turn_boundary(self, *, session_key: str, turn_id: str) -> None:
        """失败轮的边界快照 = 基线在上一成功轮停下的那份样子。

        截断资格取的是 **prev_turn** 的快照（`web_ceo_history_edit.py:206`），所以失败轮
        自己不写快照，被吃掉的是"它后面那条消息"的编辑重发/Fork 资格。空基线不写：
        那会让截断把会话清成零上下文。best-effort，失败只影响截断资格。
        """
        try:
            from g3ku.runtime.web_ceo_sessions import (
                read_completed_continuity_snapshot,
                write_turn_boundary_snapshot,
            )

            payload = read_completed_continuity_snapshot(session_key) or {}
            if not list(payload.get("frontdoor_request_body_messages") or []):
                return
            write_turn_boundary_snapshot(session_key, turn_id, payload)
        except Exception:
            logger.debug("Failed-turn boundary snapshot skipped for {}", session_key)

    def _discard_internal_prompt_messages(
        self,
        persisted_session: Any,
        turn_id: str,
        *,
        preserve_kinds: set[str] | frozenset[str] | None = None,
    ) -> int:
        """把指定 turn 的内部提示词消息（心跳/cron 规则 system + 事件束 user）翻成 discarded。

        这些消息在模型调用前就由 `_persist_internal_prompt_messages` 以 completed 落盘；
        回合失败时若不回收，会在之后每一轮请求体里反复堆积。翻成 discarded 后
        `is_prompt_visible_message` 会将其排除出可重放上下文（jsonl 原始行保留以备审计）。

        只匹配带 `internal_prompt_kind` 的内部提示词行，避免误伤同 turn 的助手错误行。
        """
        resolved_turn_id = str(turn_id or "").strip()
        if not resolved_turn_id:
            return 0
        messages = getattr(persisted_session, "messages", None)
        if not isinstance(messages, list):
            return 0
        flipped = 0
        for index, raw in enumerate(list(messages)):
            if not isinstance(raw, dict):
                continue
            metadata = raw.get("metadata")
            if not isinstance(metadata, dict):
                continue
            if str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip() != resolved_turn_id:
                continue
            kind = str(metadata.get("internal_prompt_kind") or "").strip()
            if kind not in _INTERNAL_PROMPT_KINDS:
                continue
            if preserve_kinds and kind in preserve_kinds:
                continue
            if str(metadata.get(_TRANSCRIPT_STATE_KEY) or "").strip().lower() == _TRANSCRIPT_STATE_DISCARDED:
                continue
            updated = dict(raw)
            updated_metadata = dict(metadata)
            updated_metadata[_TRANSCRIPT_STATE_KEY] = _TRANSCRIPT_STATE_DISCARDED
            updated["metadata"] = updated_metadata
            messages[index] = updated
            flipped += 1
        if flipped:
            if hasattr(persisted_session, "updated_at"):
                persisted_session.updated_at = datetime.now()
            logger.debug(
                "Discarded {} internal prompt transcript message(s) for failed turn {} ({})",
                flipped,
                resolved_turn_id,
                self._state.session_key,
            )
        return flipped

    @staticmethod
    def _transcript_has_assistant_row_for_turn(persisted_session: Any, turn_id: str) -> bool:
        """该轮是否已经在转录里写了自己的收尾行（归档行本身不算）。"""
        resolved_turn_id = str(turn_id or "").strip()
        if not resolved_turn_id:
            return False
        messages = getattr(persisted_session, "messages", None)
        if not isinstance(messages, list):
            return False
        for raw in list(messages):
            if not isinstance(raw, dict):
                continue
            if str(raw.get("role") or "").strip().lower() != "assistant":
                continue
            metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            if str(metadata.get("source") or "").strip().lower() == "follow_up_archive":
                continue
            if str(raw.get("turn_id") or "").strip() == resolved_turn_id:
                return True
        return False

    async def _archive_inflight_assistant_for_follow_up_ui_history(
        self,
        *,
        snapshot_override: dict[str, Any] | None = None,
        pending_follow_up_turn_ids: set[str] | None = None,
    ) -> Any | None:
        snapshot = copy.deepcopy(snapshot_override) if isinstance(snapshot_override, dict) else self._current_inflight_turn_snapshot()
        if not isinstance(snapshot, dict) or not snapshot:
            return None
        source = str(snapshot.get("source") or "").strip().lower()
        if source in {"heartbeat", "cron", "approval"}:
            return None
        snapshot_turns = normalize_frontdoor_turns(snapshot.get("frontdoor_turns"))
        compression = (
            copy.deepcopy(snapshot.get("compression"))
            if isinstance(snapshot.get("compression"), dict)
            else {}
        )
        assistant_text = str(snapshot.get("assistant_text") or "").strip()
        if not assistant_text and not snapshot_turns and not compression:
            return None
        # 没有正文可归档就落空正文：占位文案不是内容，落进转录后会变成一条永远停在
        # 「处理中…」的假消息。空正文由 follow_up_interrupt 交给前端按「无最终正文」画。
        archived_text = assistant_text
        archived_from_turn_id = str(snapshot.get("turn_id") or "").strip()
        metadata = {
            "source": "follow_up_archive",
            "prompt_visible": False,
            "ui_visible": True,
            "history_visible": True,
            "archived_follow_up_turn": True,
        }
        if archived_from_turn_id:
            metadata["archived_from_turn_id"] = archived_from_turn_id
        if not archived_text:
            metadata["follow_up_interrupt"] = True
        archived_task_ids = self._task_ids_from_turns(snapshot_turns)
        if archived_task_ids:
            metadata["task_ids"] = archived_task_ids
        try:
            persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
            if archived_from_turn_id and self._transcript_has_assistant_row_for_turn(
                persisted_session,
                archived_from_turn_id,
            ):
                # 这一轮已经写了自己的收尾行（正常答完或暂停归档）：再补一条归档行就是
                # 同一段历史的第二份表示，占位行那条旧形态只服务「同轮内插话」。
                return None
            last_message = (
                persisted_session.messages[-1]
                if getattr(persisted_session, "messages", None)
                else None
            )
            if isinstance(last_message, dict):
                last_metadata = dict(last_message.get("metadata") or {})
                if (
                    str(last_message.get("role") or "").strip().lower() == "assistant"
                    and str(last_metadata.get("source") or "").strip().lower() == "follow_up_archive"
                    and str(last_metadata.get("archived_from_turn_id") or "").strip() == archived_from_turn_id
                    and str(last_message.get("content") or "") == archived_text
                ):
                    return persisted_session
            archive_turn_id = (
                f"{archived_from_turn_id}:followup:{self._new_turn_id()}"
                if archived_from_turn_id
                else f"followup:{self._new_turn_id()}"
            )
            assistant_payload: dict[str, Any] = {
                "turn_id": archive_turn_id,
                "metadata": metadata,
            }
            if compression:
                assistant_payload["compression"] = compression
            persisted_session.add_message("assistant", archived_text, **assistant_payload)
            if isinstance(getattr(persisted_session, "messages", None), list) and persisted_session.messages:
                archived_message = persisted_session.messages.pop()
                insert_index = len(persisted_session.messages)
                target_turn_ids = {
                    str(item or "").strip()
                    for item in list(pending_follow_up_turn_ids or set())
                    if str(item or "").strip()
                }
                if target_turn_ids:
                    for index, raw in enumerate(list(persisted_session.messages or [])):
                        if not isinstance(raw, dict):
                            continue
                        if str(raw.get("role") or "").strip().lower() != "user":
                            continue
                        if self._message_turn_id(raw) not in target_turn_ids:
                            continue
                        insert_index = index
                        break
                persisted_session.messages.insert(insert_index, archived_message)
            self._loop.sessions.save(persisted_session)
            return persisted_session
        except Exception:
            logger.debug("Skipped follow-up archive persistence for {}", self._state.session_key)
        return None

    def _capture_follow_up_transition_snapshot(self) -> None:
        snapshot = self._current_inflight_turn_snapshot()
        if not isinstance(snapshot, dict) or not snapshot:
            return
        source = str(snapshot.get("source") or "").strip().lower()
        status = str(snapshot.get("status") or "").strip().lower()
        if source in {"heartbeat", "cron", "approval"}:
            return
        if status not in {"running", "in_progress", "active"}:
            return
        if (
            not str(snapshot.get("assistant_text") or "").strip()
            and not normalize_frontdoor_turns(snapshot.get("frontdoor_turns"))
            and not isinstance(snapshot.get("compression"), dict)
        ):
            return
        self._follow_up_transition_snapshot = copy.deepcopy(snapshot)

    async def archive_follow_up_chain_transition(
        self,
        *,
        pending_follow_up_turn_ids: set[str] | None = None,
    ) -> Any | None:
        snapshot = copy.deepcopy(self._follow_up_transition_snapshot) if isinstance(self._follow_up_transition_snapshot, dict) else None
        self._follow_up_transition_snapshot = None
        if not isinstance(snapshot, dict) or not snapshot:
            return None
        return await self._archive_inflight_assistant_for_follow_up_ui_history(
            snapshot_override=snapshot,
            pending_follow_up_turn_ids=pending_follow_up_turn_ids,
        )

    def _archive_paused_execution_context_rows(self) -> str:
        """把被中断回合的执行上下文落成转录行（同步体，已取消的任务里也能调）。

        返回 ``archived``（写了行）/ ``skipped``（按快照条件不该写）/ ``failed``（本该写
        却没写成）；只有 ``failed`` 需要给 UI 发持久化告警，所以异步包装层保留在外面。
        """
        snapshot = self.paused_execution_context_snapshot()
        if not isinstance(snapshot, dict) or not snapshot:
            return "skipped"
        if str(snapshot.get("status") or "").strip().lower() != "paused":
            return "skipped"
        source = str(snapshot.get("source") or "").strip().lower()
        if source == "approval":
            # 审批轮是可见用户轮的续跑段，用户侧已有自己的行；再归档一行会画成两条。
            return "skipped"
        # 内部轮的用户行（规则行 + 事件束）不可见、也不参与重投，归档行只需要
        # turn_id 与工具轨道；可见用户轮仍要求提问行在场，避免给空气泡补壳。
        internal_turn = source in {"heartbeat", "cron"}
        user_message = snapshot.get("user_message") if isinstance(snapshot.get("user_message"), dict) else None
        if not internal_turn:
            if not isinstance(user_message, dict):
                return "skipped"
            if not str(user_message.get("content") or "").strip() and not list(user_message.get("attachments") or []):
                return "skipped"
        turn_id = str(snapshot.get("turn_id") or "").strip()
        if not turn_id:
            return "skipped"
        raw_assistant_text = str(snapshot.get("assistant_text") or "").strip()
        snapshot_turns = normalize_frontdoor_turns(snapshot.get("frontdoor_turns"))
        inflight_tools = [
            dict(item)
            for item in list(snapshot.get("inflight_tools") or [])
            if isinstance(item, dict) and str(item.get("tool_call_id") or "").strip()
        ]
        if internal_turn and not raw_assistant_text and not snapshot_turns and not inflight_tools:
            # 内部轮没有可见用户行可依赖：空暂停只会给安静的后台轮加一条「已暂停」。
            return "skipped"
        assistant_text = raw_assistant_text or "已暂停"
        compression = (
            copy.deepcopy(snapshot.get("compression"))
            if isinstance(snapshot.get("compression"), dict)
            else {}
        )
        metadata = {
            "history_visible": False,
            "source": "manual_pause_archive",
            "archived_paused_turn": True,
        }
        # 被暂停掐掉的那几条工具永远不会走完工具周期，也就永远进不了账本；把它们按
        # 暂停态钉在这一行上，快照投影才会把它们画回这一回合，刷新后也还在。
        paused_tools = [{**item, "status": "paused"} for item in inflight_tools]
        if paused_tools:
            metadata["paused_tools"] = paused_tools
        archived_task_ids = self._task_ids_from_turns(snapshot_turns)
        if archived_task_ids:
            metadata["task_ids"] = archived_task_ids
        assistant_payload: dict[str, Any] = {
            "turn_id": turn_id,
            "status": "paused",
            "metadata": metadata,
        }
        if compression:
            assistant_payload["compression"] = compression
        try:
            persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
            existing_index = self._find_archived_paused_assistant_index(persisted_session, turn_id=turn_id)
            if existing_index is None:
                persisted_session.add_message("assistant", assistant_text, **assistant_payload)
                # 暂停时排队补充的用户行已经先落盘：归档行要搬回本轮最后一行之后，
                # 否则会被随后新轮收尾的竖插挤到转录最末（刷新后「已暂停」跑到下面）。
                self._relocate_transcript_assistant_row(persisted_session, turn_id)
            else:
                archived_message = dict(persisted_session.messages[existing_index])
                archived_message["content"] = assistant_text
                archived_message["turn_id"] = turn_id
                archived_message["status"] = "paused"
                archived_message["metadata"] = metadata
                if compression:
                    archived_message["compression"] = compression
                else:
                    archived_message.pop("compression", None)
                persisted_session.messages[existing_index] = archived_message
                if hasattr(persisted_session, "updated_at"):
                    persisted_session.updated_at = datetime.now()
            if self._state.session_key.startswith("web:"):
                from g3ku.runtime.web_ceo_sessions import ensure_ceo_session_metadata

                ensure_ceo_session_metadata(persisted_session)
            self._loop.sessions.save(persisted_session)
            return "archived"
        except Exception:
            return "failed"

    async def _archive_paused_execution_context_for_ui_history(self) -> None:
        if self._archive_paused_execution_context_rows() == "failed":
            await self._emit(
                "message_delta",
                channel="analysis",
                kind="persistence_warning",
                text="Paused assistant history archival failed; the paused bubble is still available in snapshot state.",
            )

    def _archive_interrupted_turn_body_before_cancel(self) -> None:
        """取消/暂停落在收尾窗口时，先把本轮已经流出去的可见正文落成转录行。

        `_prompt_locked` 只有正常收尾那一条路给助手回复 durable 行。实盘
        ``web:ceo-f2fa04192251`` 的 ``ce31e1d391034cf7``：最后一跳 07:35:22.926
        ``outcome=completed`` 且正文已流式到界面，回合却没走到 `_persist_turn_transcript`，
        于是刷新后气泡消失；那条 pending 用户行又在 08:57:22 被下一轮成功回合的退役判据升成
        completed，这条提问在转录里从此既没有回答也不再会被接回。

        写的是手动暂停同一形状的行（``status=paused`` + ``manual_pause_archive``），续跑回合
        才按 turn_id 就地替换它而不是另起一个气泡。没出过正文就不写：那种 pending 行要留给
        `_rehydrate_queued_follow_ups` 接回重投；内部轮没有可重投的 pending 用户行，只要出过
        正文就同样按这个形状归档。
        """
        if not bool(getattr(self, "_assistant_segment_open", False)):
            return
        if not str(self._state.latest_message or "").strip():
            return
        try:
            if self._paused_execution_context is None:
                self._set_paused_execution_context(
                    self._build_execution_context_snapshot(
                        allow_manual_pause=True,
                        status_override="paused",
                    )
                )
            if self._archive_paused_execution_context_rows() == "failed":
                logger.error(
                    "Interrupted turn archive persistence failed for {}",
                    self._state.session_key,
                )
        except Exception:
            logger.exception("Interrupted turn archive failed for {}", self._state.session_key)

    async def _persist_pending_user_message(self, *, user_input: UserInputMessage, user_text: str) -> Any | None:
        return await self._persist_pending_user_messages(user_inputs=[user_input])

    async def _persist_pending_user_messages(self, *, user_inputs: list[UserInputMessage]) -> Any | None:
        normalized_inputs = [
            item
            for item in list(user_inputs or [])
            if isinstance(item, UserInputMessage)
        ]
        if not normalized_inputs:
            return None
        visible_texts = [
            self._history_text(item.content)
            for item in normalized_inputs
            if self._history_text(item.content).strip() or item.attachments
        ]
        if not visible_texts and not any(item.attachments for item in normalized_inputs):
            return None
        persisted_session = None
        try:
            persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
            for item in normalized_inputs:
                user_text = self._history_text(item.content)
                if not user_text.strip() and not item.attachments:
                    continue
                self._upsert_transcript_user_message(
                    persisted_session=persisted_session,
                    user_input=item,
                    user_text=user_text,
                    transcript_state=_TRANSCRIPT_STATE_PENDING,
                )
            if self._state.session_key.startswith("web:"):
                from g3ku.runtime.web_ceo_sessions import update_ceo_session_after_turn

                update_ceo_session_after_turn(
                    persisted_session,
                    user_text=visible_texts[-1] if visible_texts else "",
                    assistant_text="",
                    route_kind="",
                )
            self._loop.sessions.save(persisted_session)
        except Exception as exc:
            logger.warning(
                "Pending transcript persistence skipped for {}: {}", self._state.session_key, exc
            )
        return persisted_session

    @staticmethod
    def _normalize_event_dedupe_keys(value: Any) -> tuple[str, ...]:
        raw_items = value if isinstance(value, (list, tuple, set)) else [value]
        keys: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            key = str(item or "").strip()
            if key and key not in seen:
                seen.add(key)
                keys.append(key)
        return tuple(keys)

    @staticmethod
    def _internal_prompt_text_present(
        persisted_session: Any,
        *,
        kind: str,
        text: str,
    ) -> bool:
        from g3ku.runtime.web_ceo_sessions import is_prompt_visible_message

        expected_kind = str(kind or "").strip()
        expected_text = str(text or "").strip()
        if not expected_kind or not expected_text:
            return False
        for message in list(getattr(persisted_session, "messages", []) or []):
            if not isinstance(message, dict):
                continue
            if not is_prompt_visible_message(message):
                continue
            metadata = message.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            if str(metadata.get("internal_prompt_kind") or "").strip() != expected_kind:
                continue
            if str(message.get("content") or "").strip() == expected_text:
                return True
        return False

    async def _persist_internal_prompt_messages(
        self,
        *,
        user_input: UserInputMessage,
        internal_source: str,
    ) -> InternalPromptInjectionResult | None:
        normalized_source = str(internal_source or "").strip().lower()
        if normalized_source not in {"heartbeat", "cron"}:
            return None
        result = InternalPromptInjectionResult()
        persisted_session = None
        try:
            from g3ku.runtime.web_ceo_sessions import injected_heartbeat_event_keys

            persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
            turn_id = self._ensure_user_turn_id(user_input)
            base_metadata = self._build_turn_metadata(
                {},
                turn_id=turn_id,
                transcript_state=_TRANSCRIPT_STATE_COMPLETED,
            )
            prompt_metadata = dict(user_input.metadata or {})
            if normalized_source == "heartbeat":
                rule_text = str(prompt_metadata.get("heartbeat_stable_rules_text") or "").strip()
                event_text = str(
                    prompt_metadata.get("heartbeat_event_bundle_text")
                    or self._history_text(user_input.content)
                    or ""
                ).strip()
                event_keys = self._normalize_event_dedupe_keys(
                    prompt_metadata.get("heartbeat_event_dedupe_keys")
                )
                result.event_dedupe_keys = event_keys
                already_injected = bool(
                    event_keys
                    and set(event_keys).issubset(injected_heartbeat_event_keys(persisted_session))
                )
                if rule_text and not self._internal_prompt_text_present(
                    persisted_session,
                    kind="heartbeat_rule",
                    text=rule_text,
                ):
                    # user 角色：这一行下一回合就成历史中段的 system，而严格网关只允许
                    # 一份首位 system；ui_visible=False 的 metadata 让它继续算内部行。
                    persisted_session.add_message(
                        "user",
                        rule_text,
                        metadata={
                            **base_metadata,
                            **self._internal_prompt_message_metadata(
                                source=normalized_source,
                                internal_prompt_kind="heartbeat_rule",
                            ),
                        },
                    )
                if already_injected:
                    # 同一事件束只能进入上下文一次。这里不再添加；调用方据此消费队列。
                    result.event_bundle_already_present = True
                elif event_text:
                    persisted_session.add_message(
                        "user",
                        event_text,
                        metadata={
                            **base_metadata,
                            **self._internal_prompt_message_metadata(
                                source=normalized_source,
                                internal_prompt_kind="heartbeat_event_bundle",
                                extra={
                                    "heartbeat_internal": True,
                                    "heartbeat_event_dedupe_keys": list(event_keys),
                                },
                            ),
                        },
                    )
                    result.event_bundle_added = True
            elif normalized_source == "cron":
                cron_job_id = str(prompt_metadata.get("cron_job_id") or "").strip()
                from g3ku.runtime.frontdoor._ceo_support import CeoFrontDoorSupport

                cron_system_message = CeoFrontDoorSupport._cron_internal_system_message(prompt_metadata)
                cron_event_message = CeoFrontDoorSupport._cron_internal_event_message(
                    prompt_metadata,
                    reminder_text=str(self._history_text(user_input.content) or "").strip(),
                )
                rule_text = (
                    str(cron_system_message.get("content") or "").strip()
                    if isinstance(cron_system_message, dict)
                    else ""
                )
                event_text = (
                    str(cron_event_message.get("content") or "").strip()
                    if isinstance(cron_event_message, dict)
                    else ""
                )
                if rule_text:
                    persisted_session.add_message(
                        "user",
                        rule_text,
                        metadata={
                            **base_metadata,
                            **self._internal_prompt_message_metadata(
                                source=normalized_source,
                                internal_prompt_kind="cron_rule",
                                extra={"cron_job_id": cron_job_id},
                            ),
                        },
                    )
                if event_text:
                    persisted_session.add_message(
                        "user",
                        event_text,
                        metadata={
                            **base_metadata,
                            **self._internal_prompt_message_metadata(
                                source=normalized_source,
                                internal_prompt_kind="cron_event_bundle",
                                extra={"cron_internal": True, "cron_job_id": cron_job_id},
                            ),
                        },
                    )
                    result.event_bundle_added = True
            self._loop.sessions.save(persisted_session)
            result.persisted = True
        except Exception as exc:
            result.error = str(exc)
            logger.warning(
                "Internal prompt transcript persistence skipped for {}: {}", self._state.session_key, exc
            )
        return result

    @staticmethod
    def _normalize_web_uploads(uploads: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for raw in list(uploads or []):
            if not isinstance(raw, dict):
                continue
            path = str(raw.get("path") or "").strip()
            if not path:
                continue
            item = {
                "path": path,
                "name": str(raw.get("name") or "").strip() or path,
                "mime_type": str(raw.get("mime_type") or raw.get("mimeType") or "").strip(),
                "kind": str(raw.get("kind") or "").strip(),
            }
            size = raw.get("size")
            if isinstance(size, (int, float)):
                item["size"] = int(size)
            items.append(item)
        return items

    def _pending_user_message_snapshot(self) -> dict[str, Any] | None:
        user_messages = self._pending_user_messages_snapshot()
        if not user_messages:
            return None
        return copy.deepcopy(user_messages[-1])

    def _serialize_visible_user_input_snapshot(
        self,
        user_input: UserInputMessage | Any,
    ) -> dict[str, Any] | None:
        attachments: list[dict[str, Any]] = []
        timestamp: str | None = None
        turn_id = ""
        if isinstance(user_input, UserInputMessage):
            if self._internal_prompt_source(user_input) is not None:
                return None
            metadata = dict(user_input.metadata or {})
            raw_text = metadata.get("web_ceo_raw_text")
            if isinstance(raw_text, str):
                text = raw_text
            else:
                # 渠道入站的正文里混着模型可见的附件说明行。这一帧同时喂实时气泡与
                # 在飞列表预览，所以剥说明与抬附件都走快照车道同一个作者，
                # 否则同一句话在回合进行中与刷新后会长成两样。
                text = strip_channel_attachment_note(
                    self._history_text(user_input.content),
                    metadata,
                )
            attachments = self._normalize_web_uploads(metadata.get("web_ceo_uploads"))
            if not attachments:
                attachments = channel_attachment_descriptors(
                    metadata,
                    self._state.session_key,
                )
            timestamp = user_input.timestamp
            turn_id = str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip()
        else:
            text = self._history_text(user_input)
        if not text.strip() and not attachments:
            return None
        payload: dict[str, Any] = {"role": "user", "content": text}
        if attachments:
            payload["attachments"] = attachments
        if isinstance(timestamp, str) and timestamp.strip():
            payload["timestamp"] = timestamp.strip()
        if turn_id:
            payload["turn_id"] = turn_id
        return payload

    def _pending_user_messages_snapshot(self) -> list[dict[str, Any]]:
        prompt = self._last_prompt
        fallback_user_input = (
            prompt
            if isinstance(prompt, UserInputMessage) and self._internal_prompt_source(prompt) is None
            else None
        )
        current_batch = self._current_user_batch_inputs(fallback_user_input)
        if current_batch:
            return [
                payload
                for payload in (
                    self._serialize_visible_user_input_snapshot(item)
                    for item in current_batch
                )
                if isinstance(payload, dict)
            ]
        serialized = self._serialize_visible_user_input_snapshot(prompt)
        return [serialized] if isinstance(serialized, dict) else []

    def _internal_prompt_source(self, prompt: Any | None = None) -> str | None:
        current = self._last_prompt if prompt is None else prompt
        if not isinstance(current, UserInputMessage):
            return None
        metadata = dict(current.metadata or {})
        if bool(metadata.get("heartbeat_internal")):
            return "heartbeat"
        if bool(metadata.get("cron_internal")):
            return "cron"
        return None

    def _is_heartbeat_internal_prompt(self, prompt: Any | None = None) -> bool:
        return self._internal_prompt_source(prompt) == "heartbeat"

    def _interaction_flow_snapshot(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        default_source = self._internal_prompt_source() or "user"
        for raw in self._event_log:
            if not isinstance(raw, dict):
                continue
            event_type = str(raw.get("type") or "").strip()
            payload = raw.get("payload")
            event_payload = payload if isinstance(payload, dict) else {}
            event_data = event_payload.get("data") if isinstance(event_payload.get("data"), dict) else {}

            def _event_value(key: str) -> Any:
                if key in event_data and event_data.get(key) is not None:
                    return event_data.get(key)
                if key in event_payload and event_payload.get(key) is not None:
                    return event_payload.get(key)
                return None

            if event_type == "tool_execution_update" and bool(event_data.get("watchdog")):
                continue
            if event_type == "tool_execution_start":
                status = "running"
                is_update = False
            elif event_type == "tool_execution_update":
                status = "running"
                is_update = True
            elif event_type == "tool_execution_end":
                status = "error" if bool(event_payload.get("is_error")) else "success"
                is_update = False
            else:
                continue
            items.append(
                {
                    "status": status,
                    "tool_name": str(_event_value("tool_name") or "tool").strip() or "tool",
                    "text": str(event_payload.get("text") or "").strip(),
                    "timestamp": str(raw.get("timestamp") or "").strip(),
                    "tool_call_id": str(_event_value("tool_call_id") or "").strip(),
                    "arguments_text": str("" if _event_value("arguments_text") is None else _event_value("arguments_text")).strip(),
                    "output_text": str("" if _event_value("output_text") is None else _event_value("output_text")).strip(),
                    "output_preview_text": str(
                        "" if _event_value("output_preview_text") is None else _event_value("output_preview_text")
                    ).strip(),
                    "output_ref": str(_event_value("output_ref") or "").strip(),
                    "started_at": str(_event_value("started_at") or "").strip(),
                    "finished_at": str(_event_value("finished_at") or "").strip(),
                    "is_error": bool(event_payload.get("is_error")),
                    "is_update": is_update,
                    "kind": str(event_payload.get("kind") or "").strip(),
                    "source": str(event_payload.get("source") or event_data.get("source") or default_source).strip()
                    or default_source,
                    "recovery_decision": str(_event_value("recovery_decision") or "").strip(),
                    "lost_result_summary": str(_event_value("lost_result_summary") or "").strip(),
                    "related_tool_call_ids": [
                        str(raw_id or "").strip()
                        for raw_id in list(_event_value("related_tool_call_ids") or [])
                        if str(raw_id or "").strip()
                    ],
                    "attempted_tools": [
                        str(raw_name or "").strip()
                        for raw_name in list(_event_value("attempted_tools") or [])
                        if str(raw_name or "").strip()
                    ],
                    "evidence": [
                        dict(entry)
                        for entry in list(_event_value("evidence") or [])
                        if isinstance(entry, dict)
                    ],
                }
            )
            elapsed_seconds = event_data.get("elapsed_seconds", event_payload.get("elapsed_seconds"))
            if isinstance(elapsed_seconds, (int, float)):
                items[-1]["elapsed_seconds"] = float(elapsed_seconds)
        return items

    def _compression_has_live_host(self) -> bool:
        """`running` 只能由活的宿主持有：回合在跑，或本机手动压缩任务在跑。

        被放弃的那一轮会按图状态把 running 覆盖回来，连续性快照再原样存盘——于是会话
        早就停了，状态还说"在压"，界面上那条线永远钉着，长按重压也被它一起拒掉。
        """
        if bool(getattr(self._state, "is_running", False)):
            return True
        if str(getattr(self._state, "status", "") or "").strip().lower() == "running":
            return True
        manual = getattr(self, MANUAL_COMPRESSION_STATE_ATTR, None)
        return isinstance(manual, dict) and str(manual.get("status") or "").strip().lower() == "running"

    def _adopt_compression_state(self, candidate: Any) -> dict[str, Any]:
        """唯一的写入形状：没有活宿主就不接受 `running`，其余状态原样收下。"""
        state = dict(candidate) if isinstance(candidate, dict) else {}
        if str(state.get("status") or "").strip().lower() == "running" and not self._compression_has_live_host():
            return {}
        return state

    def _compression_snapshot(self) -> dict[str, Any]:
        raw = getattr(self, "_compression_state", None)
        if not isinstance(raw, dict):
            return {}
        snapshot = {
            "status": str(raw.get("status") or "").strip(),
            "text": str(raw.get("text") or "").strip(),
            "source": str(raw.get("source") or "").strip(),
            "needs_recheck": bool(raw.get("needs_recheck")),
        }
        # 分块压缩的单块进度：前端按这两个数画「上下文分块压缩中（i/x）」。
        # 单发压缩没有块号，字段缺失即沿用普通「上下文压缩中」。
        for key in ("chunk_index", "chunk_count"):
            value = raw.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                snapshot[key] = value
        phase = str(raw.get("phase") or "").strip().lower()
        if phase:
            snapshot["phase"] = phase
        if (
            not snapshot["status"]
            and not snapshot["text"]
            and not snapshot["source"]
            and not snapshot["needs_recheck"]
            and "chunk_index" not in snapshot
        ):
            return {}
        return snapshot

    def _refresh_memory_scope_for_fresh_turn(self) -> None:
        """应用跨回合的记忆分域/本地同步变化，并重置一次性记忆增量游标。"""
        memory_manager = getattr(self._loop, "memory_manager", None)
        if memory_manager is None:
            return
        memory_view = _memory_view_for_session(self._loop, self._state.session_key)
        if not refresh_memory_scope_for_fresh_turn(
            self,
            memory_manager=memory_manager,
            memory_view=memory_view,
        ):
            return
        scope = _skill_roster_notice.session_scope_key(self._state.session_key)
        if scope:
            _skill_roster_notice.reset_memory_cursor(scope)

    def _memory_review_manager(self) -> Any | None:
        """本会话可写的记忆管理器：本地 → 本地；群 → 本群；私密 → 本私聊。

        无路由（旧装配/测试替身）时退回本地管理器，保持既有行为。
        """
        local_manager = getattr(self._loop, "memory_manager", None)
        if local_manager is None:
            return None
        view = _memory_view_for_session(self._loop, self._state.session_key)
        if view is None:
            return local_manager
        return getattr(view, "review_manager", None)

    _MEMORY_FLUSH_SLOW_SECONDS = 30.0

    def _schedule_memory_review_flush_after_compression(self) -> None:
        """把压缩轮的记忆冲刷挪出交付路径：本轮正文先投递，批次的活随后跑。

        冲刷内部照旧一次跑完（先应用批次、再换头部版本），挪开的只是它站在
        `message_end` 前面这件事：实测一次压缩轮的批次把交付压后 696.7 秒，而记忆
        更新另有通知带出，用户不必在回复前等它。同一会话同时只跑一个，后到的并入
        下一次压缩轮——复核窗口是耐久行，不冲这一次不会丢内容。
        """
        running = getattr(self, "_memory_flush_task", None)
        if running is not None and not running.done():
            logger.debug(
                f"memory compression flush already running for {self._state.session_key}: "
                "this review window rides the next compression turn"
            )
            return
        task = asyncio.create_task(self._memory_review_flush_task())
        self._memory_flush_task = task

    async def _memory_review_flush_task(self) -> None:
        started = time.monotonic()
        try:
            await self._flush_memory_review_after_compression()
        except Exception as exc:  # noqa: BLE001 - 后台失败只记账，不许把异常甩给事件循环
            logger.warning(f"memory compression flush failed for {self._state.session_key}: {exc}")
        finally:
            if getattr(self, "_memory_flush_task", None) is asyncio.current_task():
                self._memory_flush_task = None
        elapsed = time.monotonic() - started
        if elapsed >= self._MEMORY_FLUSH_SLOW_SECONDS:
            logger.warning(
                f"memory compression flush finished off the delivery path for "
                f"{self._state.session_key}: {elapsed:.1f}s "
                f"(threshold {self._MEMORY_FLUSH_SLOW_SECONDS:.0f}s)"
            )

    async def _flush_memory_review_after_compression(self) -> None:
        """压缩轮末：先冲刷复核窗口，再把头部基座更新到最新文档。

        顺序是这套规则本身：`run_due_batch_once()` 会同步应用记忆批次改写 `MEMORY.md`，
        所以冲刷必须在前；压缩把提示行整段重写，头部那一块在这里换一次版本，之后仍冻结。
        游标同时对齐到最新修订：基座已经包含这些行，不再作为增量重投。
        """
        memory_manager = getattr(self._loop, "memory_manager", None)
        if memory_manager is None:
            return
        memory_view = _memory_view_for_session(self._loop, self._state.session_key)
        review_manager = (
            getattr(memory_view, "review_manager", None)
            if memory_view is not None
            else memory_manager
        )
        try:
            if review_manager is not None:
                flush_result = await review_manager.flush_review_window(
                    session_key=self._state.session_key,
                    trigger_source="token_compression",
                )
                if str(flush_result.get("status") or "").strip() == "queued":
                    await review_manager.run_due_batch_once()
        except Exception:
            await self._emit(
                "message_delta",
                channel="analysis",
                kind="persistence_warning",
                text="Memory compression flush failed; turn history is still available in session transcript.",
            )
        adopt_memory_snapshot(
            self,
            memory_manager=memory_manager,
            reason=MEMORY_SNAPSHOT_ADOPTION_TOKEN_COMPRESSION,
            memory_view=memory_view,
        )
        adopt_persona(
            self,
            memory_manager=memory_manager,
            reason=MEMORY_SNAPSHOT_ADOPTION_TOKEN_COMPRESSION,
            memory_view=memory_view,
        )
        scope = _skill_roster_notice.session_scope_key(
            getattr(self._state, "session_key", "")
        )
        if scope:
            _skill_roster_notice.reset_memory_cursor(scope)
            _skill_roster_notice.reset_persona_cursor(scope)

    def append_context_compression_marker(
        self,
        *,
        state: str,
        source: str,
        stats: dict[str, Any] | None = None,
        persisted_session: Any | None = None,
    ) -> bool:
        """在转录末尾落一条上下文压缩区分线，把已折叠的历史与之后的新回合永久分开。

        UI-only：prompt_visible=False 让模型侧看不到它，ui_visible=True 让快照放行。
        传入 persisted_session 时由调用方负责 save（回合收尾本来就是一次整体落盘）。
        """
        normalized_state = str(state or "").strip().lower()
        label = CONTEXT_COMPRESSION_MARKER_LABELS.get(normalized_state)
        if not label:
            return False
        owns_store = persisted_session is None
        store = getattr(self._loop, "sessions", None)
        if owns_store and store is None:
            return False
        session_key = str(self._state.session_key or "").strip()
        if not session_key:
            return False
        try:
            target = persisted_session if persisted_session is not None else store.get_or_create(session_key)
            target.add_message(
                "system",
                label,
                metadata={
                    "kind": CONTEXT_COMPRESSION_MARKER_KIND,
                    "compression_state": normalized_state,
                    "source": str(source or "").strip().lower(),
                    "prompt_visible": False,
                    "ui_visible": True,
                    "stats": dict(stats or {}),
                },
            )
            if owns_store:
                store.save(target)
        except Exception:
            logger.opt(exception=True).warning("Failed to persist context compression marker")
            return False
        return True

    async def emit_context_compression_marker(
        self,
        *,
        state: str,
        source: str,
        stats: dict[str, Any] | None = None,
        persisted_session: Any | None = None,
    ) -> bool:
        """落一条终态区分线，同时把它广播给实时车道；线没落成就完全不广播。

        这一行本身只活在转录里，整页重建才画得出来；实时车道上「压缩进行中」的线一收，
        操作者看到的就是空白 —— 自动压缩的进行中与完成之间可以隔着一整轮工具调用。
        """
        wrote = self.append_context_compression_marker(
            state=state,
            source=source,
            stats=stats,
            persisted_session=persisted_session,
        )
        if wrote:
            # stats 与转录行同源、同一次落盘：实时车道靠里面的 turn_id 把线插回它属于的那一
            # 回合，而不是追到 feed 尾部。
            await self._emit(
                "context_compression_marker",
                compression_state=state,
                source=source,
                stats=dict(stats or {}),
            )
        return wrote

    async def announce_context_compression_boundary(
        self,
        *,
        turn_id: str,
        boundary_turn_seq: int,
    ) -> None:
        """把压缩边界广播给实时车道，同时把标记行当场记进内存账——但不单独落盘。

        区分线要停在回合工具轨迹中间，就必须在摘要落地那一刻把边界送出去；等收尾再发的话，
        压缩之后跑出来的那一截已经全画在线上方了。行也一样：只等收尾落行的话，
        长回合中途一刷新，这条线就凭空消失到收尾为止。所以行在这里就 append 进内存账
        （快照直接从内存账读转录，刷新当场可见），整份转录的重写仍由回合收尾或下一次
        会话保存顺带完成——不为此多做一次全量写盘。收尾路径凭
        `_frontdoor_compression_marker_appended_turn` 标志跳过重复落行；append 没写成时
        标志不置位，收尾照旧补落，行为退回原样。转录行没落成（进程中途死掉且此后再无
        保存）时刷新仍会把这条线撤掉：行才是事实源，帧只负责提前画。
        """
        stats: dict[str, Any] = {"boundary_turn_seq": int(boundary_turn_seq or 0)}
        normalized_turn_id = str(turn_id or "").strip()
        if normalized_turn_id:
            stats["turn_id"] = normalized_turn_id
        store = getattr(self._loop, "sessions", None)
        session_key = str(self._state.session_key or "").strip()
        if store is not None and session_key:
            try:
                if self.append_context_compression_marker(
                    state="completed",
                    source="auto",
                    stats=dict(stats),
                    persisted_session=store.get_or_create(session_key),
                ):
                    self._frontdoor_compression_marker_appended_turn = normalized_turn_id
            except Exception:
                logger.opt(exception=True).warning(
                    "Failed to stage context compression marker at announce"
                )
        await self._emit(
            "context_compression_marker",
            compression_state="completed",
            source="auto",
            stats=stats,
        )

    async def stage_context_compression_failure_marker(
        self,
        *,
        turn_id: str,
        error_text: str = "",
    ) -> bool:
        """自动压缩失败也落一条看得见的线：行先进内存账，帧同时广播，整份转录随收尾写盘。

        失败没有改写基线，所以这条线不带边界（`boundary_turn_seq` 缺席，前端按所在回合放）。
        同一回合只记一条：一次回合里多跳预检都失败时，重复的失败线只会把正文挤下去。
        """
        normalized_turn_id = str(turn_id or "").strip()
        if not normalized_turn_id:
            return False
        if (
            str(getattr(self, "_frontdoor_failed_compression_marker_turn", "") or "").strip()
            == normalized_turn_id
        ):
            return False
        stats: dict[str, Any] = {"turn_id": normalized_turn_id}
        detail = str(error_text or "").strip()
        if detail:
            stats["error_text"] = detail
        store = getattr(self._loop, "sessions", None)
        session_key = str(self._state.session_key or "").strip()
        wrote = False
        if store is not None and session_key:
            try:
                wrote = self.append_context_compression_marker(
                    state="failed",
                    source="auto",
                    stats=dict(stats),
                    persisted_session=store.get_or_create(session_key),
                )
            except Exception:
                logger.opt(exception=True).warning(
                    "Failed to stage context compression failure marker"
                )
        if not wrote:
            return False
        self._frontdoor_failed_compression_marker_turn = normalized_turn_id
        await self._emit(
            "context_compression_marker",
            compression_state="failed",
            source="auto",
            stats=stats,
        )
        return True

    def _begin_frontdoor_compression_generation(self) -> int:
        self._frontdoor_compression_generation_seq = int(self._frontdoor_compression_generation_seq or 0) + 1
        generation_id = self._frontdoor_compression_generation_seq
        self._active_frontdoor_compression_generation = generation_id
        self._cancelled_frontdoor_compression_generations.discard(generation_id)
        return generation_id

    def _finish_frontdoor_compression_generation(self, generation_id: int) -> None:
        try:
            normalized_generation_id = int(generation_id or 0)
        except (TypeError, ValueError):
            normalized_generation_id = 0
        if normalized_generation_id <= 0:
            return
        if self._active_frontdoor_compression_generation == normalized_generation_id:
            self._active_frontdoor_compression_generation = None
        self._cancelled_frontdoor_compression_generations.discard(normalized_generation_id)

    def _cancel_active_frontdoor_compression_generation(self) -> None:
        generation_id = self._active_frontdoor_compression_generation
        if generation_id is None:
            return
        self._frontdoor_pending_shrink_reason = "token_compression"
        self._cancelled_frontdoor_compression_generations.add(generation_id)

    def _is_frontdoor_compression_generation_cancelled(self, generation_id: int) -> bool:
        try:
            normalized_generation_id = int(generation_id or 0)
        except (TypeError, ValueError):
            return False
        if normalized_generation_id <= 0:
            return False
        return normalized_generation_id in self._cancelled_frontdoor_compression_generations

    def frontdoor_inbound_hold(self) -> str:
        """入站车道唯一要问的问题：现在能不能为该会话起一个前门回合。空串=可以。

        不能只问 running：手动压缩跑在回合外，而 `pause(manual=True)` 只在点击那一刻
        会话正在跑时才叫（api/ceo_sessions 的 `pause_first`），所以压缩在途时
        `is_running`/`status` 与空闲会话完全同形。实盘后果：13:05:31 起压缩，13:06:01
        的渠道消息照常起回合，13:06:28 落地的 17,956 tok 摘要在 13:06:46 被该回合用
        30 秒前的种子写的 115,338 tok 基线覆盖，收口水位线选择器一起消失。靠 pause 兜底
        也不解决：渠道侧的回合注册在 `None` 键上，pause 既停不掉它也等不到它
        （见 external_turns 模块 docstring）。

        自动压缩不算 hold：它在回合内部跑，那时本来就有回合在跑，判成 hold 会让自动车道
        自己等自己。

        还有一个窗口只看 running 也漏：`_prompt_locked` 成功路径在 persist 转录之前就把
        `is_running`/`status` 复位，之后才做压缩后的 memory review 冲刷并 emit
        `message_end`——这段尾慢时（实盘 196.8s：2026-10-18 23:02 ext:qq-official 会话）
        会话与空闲同形，但 `_turn_lock` 仍被本回合持有。窗口内 submit 走 started 起了
        并发回合，其 executor 的 relay 与本回合 relay 同收一次 `message_end`，同一条
        reply.final 双登记双投递（outbox 两条不同 id，闸门拦不住）。所以锁被持有也判
        hold：窗口内的新消息回到 follow-up 排队，由仍在跑的回合链自己排水投递。"""
        status = str(getattr(self._state, "status", "") or "").strip().lower()
        if bool(getattr(self._state, "is_running", False)) or status == "running":
            return "turn_running"
        turn_lock = getattr(self, "_turn_lock", None)
        if turn_lock is not None and turn_lock.locked():
            return "turn_running"
        manual = getattr(self, MANUAL_COMPRESSION_STATE_ATTR, None)
        if isinstance(manual, dict) and str(manual.get("status") or "").strip().lower() == MANUAL_COMPRESSION_RUNNING:
            return "manual_context_compression"
        return ""

    def _cancel_assistant_stream_flush_task(self) -> None:
        task = self._assistant_stream_flush_task
        self._assistant_stream_flush_task = None
        if task is not None and not task.done():
            task.cancel()

    def _reset_assistant_stream_state(self) -> None:
        self._cancel_assistant_stream_flush_task()
        self._assistant_stream_seq = 0
        self._assistant_stream_pending_text = ""
        self._assistant_stream_last_emitted_text = ""
        self._assistant_stream_last_emit_monotonic = 0.0
        self._assistant_segment_open = False
        self._reset_assistant_reasoning_state()

    def _schedule_assistant_stream_flush(self) -> None:
        task = self._assistant_stream_flush_task
        if task is not None and not task.done():
            return
        self._assistant_stream_flush_task = asyncio.create_task(self._delayed_assistant_stream_flush())

    async def _delayed_assistant_stream_flush(self) -> None:
        try:
            await asyncio.sleep(_ASSISTANT_STREAM_FLUSH_WINDOW_SECONDS)
            await self._flush_assistant_text_delta(force=False)
        except asyncio.CancelledError:
            return
        finally:
            current = asyncio.current_task()
            if self._assistant_stream_flush_task is current:
                self._assistant_stream_flush_task = None

    async def _flush_assistant_text_delta(self, *, force: bool) -> None:
        text = str(self._assistant_stream_pending_text or "")
        if not text:
            return
        if not force and text == self._assistant_stream_last_emitted_text:
            return
        turn_id = self._current_turn_id()
        if not turn_id:
            return
        source = self._internal_prompt_source() or "user"
        self._assistant_stream_seq += 1
        self._assistant_stream_last_emitted_text = text
        self._assistant_stream_pending_text = ""
        try:
            self._assistant_stream_last_emit_monotonic = asyncio.get_running_loop().time()
        except RuntimeError:
            self._assistant_stream_last_emit_monotonic = 0.0
        self._sync_persisted_inflight_turn()
        await self._emit(
            "assistant_stream_delta",
            turn_id=turn_id,
            source=source,
            text=text,
            seq=self._assistant_stream_seq,
        )

    async def _handle_assistant_text_delta(self, text: str) -> None:
        normalized_text = str(text or "")
        if not normalized_text:
            return
        if not self._assistant_segment_open:
            # 正文首帧就是"这一跳想完了"的锚点：不在这儿停表，工具执行与正文流式
            # 期间每次状态快照都会把新的秒数重画进思考行（界面读起来是思考一直在涨）。
            self._reasoning_close_segment()
            self._state.latest_message = ""
            self._assistant_segment_open = True
        current_text = str(self._state.latest_message or "")
        next_text = current_text + normalized_text
        if next_text == current_text:
            return
        self._state.latest_message = next_text
        self._assistant_stream_pending_text = next_text
        try:
            now = asyncio.get_running_loop().time()
        except RuntimeError:
            now = 0.0
        if (
            self._assistant_stream_seq <= 0
            or self._assistant_stream_last_emit_monotonic <= 0.0
            or (now - self._assistant_stream_last_emit_monotonic) >= _ASSISTANT_STREAM_FLUSH_WINDOW_SECONDS
        ):
            await self._flush_assistant_text_delta(force=True)
            return
        self._schedule_assistant_stream_flush()

    def _begin_assistant_text_segment(self) -> None:
        # 模型调用开始标记段边界：驻留文本不清空，等新一段首个流式
        # delta 到达再整体覆盖，避免工具执行期间气泡空白。
        self._assistant_segment_open = False

    async def _discard_assistant_text_segment(self) -> None:
        """丢弃已流出的半截正文（断流重试前调用）：清空可见文本并关闭段边界。

        与 `_begin_assistant_text_segment` 不同：那个只等下一段首帧覆盖，这里要求旧文本
        立刻从驻留状态和界面上消失。seq 不回退——前端按 seq 排帧。
        """
        self._cancel_assistant_stream_flush_task()
        self._assistant_stream_pending_text = ""
        self._assistant_stream_last_emitted_text = ""
        self._assistant_segment_open = False
        self._state.latest_message = ""
        await self._emit_state_snapshot()

    # --- 思维链实时车道（只服务"这一跳在算什么"的进度显示）-------------------
    # 与正文那条车道刻意不同：正文帧是"整段权威覆盖"，思考帧是 append-only 增量。
    # 按整段口径发思考会把一个回合推到 MB 级（实测一跳 8.6-9.5K 字符 × ~1100 帧），
    # 而且每帧都会顺带把 inflight 快照整份重写一次盘。
    def _cancel_assistant_reasoning_flush_task(self) -> None:
        task = self._reasoning_flush_task
        self._reasoning_flush_task = None
        if task is not None and not task.done():
            task.cancel()

    def _reset_assistant_reasoning_state(self) -> None:
        self._cancel_assistant_reasoning_flush_task()
        self._reasoning_text = ""
        self._reasoning_pending = ""
        self._reasoning_seq = 0
        self._reasoning_attempt = 0
        self._reasoning_clock.reset_segment()
        self._reasoning_last_emit_monotonic = 0.0

    def _reasoning_touch_turn(self) -> str:
        """按 turn_id 划累计口径的边界：换回合即清零，不依赖各处 reset 的调用顺序。"""
        turn_id = str(self._current_turn_id() or "")
        if str(self._reasoning_turn_key or "") != turn_id:
            self._reasoning_turn_key = turn_id
            self._reasoning_clock.reset_totals()
            self._reasoning_chars_total = 0
            self._reasoning_est_tokens_total = 0
        return turn_id

    def _reasoning_close_segment(self) -> None:
        """把当前这一段思考的耗时并进本回合累计，然后停表。

        一个回合常有好几跳（心跳、工具回合），每跳都重新想一遍；界面上那一行要报
        整回合累计，不是只有最后一跳。秒表本身见 `reasoning_clock`，节点轮次那条车道
        读的是同一份口径。
        """
        if not self._reasoning_clock.close_segment():
            return
        chars, est_tokens = self._reasoning_estimate()
        self._reasoning_chars_total = int(self._reasoning_chars_total or 0) + chars
        self._reasoning_est_tokens_total = int(self._reasoning_est_tokens_total or 0) + est_tokens

    def _reasoning_total_seconds(self) -> float:
        self._reasoning_touch_turn()
        return self._reasoning_clock.total_seconds()

    def _assistant_reasoning_turn_summary(self) -> dict[str, Any]:
        """回合终态落进转录行的那份读数（只有标量，思考全文永不落盘）。"""
        self._reasoning_close_segment()
        seconds = round(float(self._reasoning_clock.total_seconds() or 0.0), 1)
        chars = int(self._reasoning_chars_total or 0)
        if not seconds and not chars:
            return {}
        return {"seconds": seconds, "chars": chars, "est_tokens": int(self._reasoning_est_tokens_total or 0)}

    def _begin_assistant_reasoning_segment(self) -> None:
        """每次 provider attempt 一段：上一发的思考绝不与这一发拼接。

        同跳重发与换链降级都会重放整条思考，段号变了前端就整段重来，
        段号没变才按 `seq` 追加——这是同一类"叠两份"事故在正文车道上的老教训。
        """
        self._cancel_assistant_reasoning_flush_task()
        # 先把上一发收进它自己的回合，再划回合边界：反了会把上一回合的尾巴算进这一轮。
        self._reasoning_close_segment()
        self._reasoning_touch_turn()
        self._reasoning_attempt += 1
        self._reasoning_text = ""
        self._reasoning_pending = ""
        self._reasoning_clock.begin_segment()
        self._reasoning_last_emit_monotonic = 0.0

    def _reasoning_seconds(self) -> float:
        """这一段走了多久＝该跳请求起点 → 最后一个思维块到达（口径在 `reasoning_clock`）。"""
        return self._reasoning_clock.segment_seconds()

    def _reasoning_running_totals(self) -> tuple[float, int, int]:
        """(累计秒, 累计字符, 累计估算 token)＝已收口的各段 + 正在发的这一段。"""
        segment_chars, segment_est = self._reasoning_estimate()
        return (
            self._reasoning_total_seconds(),
            int(self._reasoning_chars_total or 0) + segment_chars,
            int(self._reasoning_est_tokens_total or 0) + segment_est,
        )

    def _reasoning_estimate(self) -> tuple[int, int]:
        """(字符数, 估算 token)。token 是估算：provider 的 usage 只在流尾给，
        且不少网关连 `completion_tokens_details.reasoning_tokens` 都不报。"""
        text = str(self._reasoning_text or "")
        if not text:
            return 0, 0
        from g3ku.runtime.context.summarizer import estimate_tokens

        return len(text), int(estimate_tokens(text) or 0)

    def _schedule_assistant_reasoning_flush(self) -> None:
        task = self._reasoning_flush_task
        if task is not None and not task.done():
            return
        self._reasoning_flush_task = asyncio.create_task(self._delayed_assistant_reasoning_flush())

    async def _delayed_assistant_reasoning_flush(self) -> None:
        try:
            await asyncio.sleep(_ASSISTANT_REASONING_FLUSH_WINDOW_SECONDS)
            await self._flush_assistant_reasoning()
        except asyncio.CancelledError:
            return
        finally:
            current = asyncio.current_task()
            if self._reasoning_flush_task is current:
                self._reasoning_flush_task = None

    async def _flush_assistant_reasoning(self) -> None:
        delta = str(self._reasoning_pending or "")
        if not delta:
            return
        turn_id = self._current_turn_id()
        if not turn_id:
            return
        self._reasoning_pending = ""
        self._reasoning_seq += 1
        try:
            self._reasoning_last_emit_monotonic = asyncio.get_running_loop().time()
        except RuntimeError:
            self._reasoning_last_emit_monotonic = 0.0
        seconds, chars, est_tokens = self._reasoning_running_totals()
        # 这里不调 `_sync_persisted_inflight_turn()`：正文那次 flush 顺带落盘是按 75ms 档设计的，
        # 思考按 4 帧/秒落盘等于把每帧的快照整份重写一遍。
        await self._emit(
            "assistant_reasoning_delta",
            turn_id=turn_id,
            source=self._internal_prompt_source() or "user",
            attempt=self._reasoning_attempt,
            seq=self._reasoning_seq,
            delta=delta,
            chars=chars,
            est_tokens=est_tokens,
            seconds=round(seconds, 1),
        )

    async def _handle_assistant_reasoning_delta(self, text: str) -> None:
        normalized_text = str(text or "")
        if not normalized_text:
            return
        self._reasoning_text = str(self._reasoning_text or "") + normalized_text
        self._reasoning_pending = str(self._reasoning_pending or "") + normalized_text
        try:
            now = asyncio.get_running_loop().time()
        except RuntimeError:
            now = 0.0
        # 思维表的终点：每到一个思维块往前推一格，之后模型写工具参数或正文都不再推。
        self._reasoning_clock.note_chunk(now)
        if (
            self._reasoning_seq <= 0
            or self._reasoning_last_emit_monotonic <= 0.0
            or (now - self._reasoning_last_emit_monotonic) >= _ASSISTANT_REASONING_FLUSH_WINDOW_SECONDS
        ):
            await self._flush_assistant_reasoning()
            return
        self._schedule_assistant_reasoning_flush()

    def _assistant_reasoning_snapshot(self) -> dict[str, Any]:
        """快照里只放有界标量 + 一行尾文本，供重连时恢复这一行；全文永不落盘。"""
        if self._reasoning_attempt <= 0:
            return {}
        seconds, chars, est_tokens = self._reasoning_running_totals()
        if not chars:
            return {}
        tail_line = str((str(self._reasoning_text or "").rstrip().splitlines() or [""])[-1])
        return {
            "attempt": int(self._reasoning_attempt),
            "seconds": round(seconds, 1),
            "chars": int(chars),
            "est_tokens": int(est_tokens),
            "tail_line": tail_line[:_ASSISTANT_REASONING_TAIL_LINE_CHARS],
        }

    def manual_pause_waiting_reason(self) -> bool:
        return False

    def _set_manual_pause_waiting_reason(self, enabled: bool) -> None:
        _ = enabled

    def _persisted_manual_pause_waiting_reason(self) -> bool:
        return False

    def _clear_manual_pause_waiting_reason_for_user_turn(self) -> None:
        return

    def _resolve_progress_tool_target(self, data: dict[str, Any]) -> tuple[str, str]:
        tool_name = str(data.get("tool_name") or "").strip()
        tool_call_id = self._event_tool_call_id(data)
        if tool_call_id:
            tool_name = self._pending_tool_call_names.get(tool_call_id, "") or tool_name
        if tool_name and not tool_call_id:
            tool_call_id = self._peek_pending_tool_call_id(tool_name)
        if not tool_name and len(self._pending_tool_call_names) == 1:
            tool_call_id, tool_name = next(iter(self._pending_tool_call_names.items()))
        return self._normalize_tool_name(tool_name), tool_call_id

    def _resolve_control_tool_target(
        self,
        *,
        tool_name: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        target_tool_name = str((payload or {}).get("tool_name") or "").strip()
        target_tool_call_id = (
            self._peek_pending_tool_call_id(target_tool_name) if target_tool_name else ""
        )
        return (
            self._normalize_tool_name(target_tool_name or tool_name),
            target_tool_call_id,
        )

    def _build_execution_context_snapshot(
        self,
        *,
        allow_manual_pause: bool = False,
        status_override: str | None = None,
    ) -> dict[str, Any] | None:
        if not allow_manual_pause and self.manual_pause_waiting_reason():
            return None
        status = str(status_override or self._state.status or "").strip().lower()
        if self._state.is_running and status not in {"paused", "error", "completed"}:
            status = "running"
        if not (self._state.is_running or status in {"running", "paused", "error"}):
            return None
        compression = self._compression_snapshot()
        snapshot: dict[str, Any] = {
            "status": status or ("running" if self._state.is_running else "idle"),
            "compression": compression,
        }
        if self._frontdoor_turns:
            snapshot["frontdoor_turns"] = copy.deepcopy(self._frontdoor_turns)
        # 账本只在工具周期收尾才写 `tools[]`，所以正在跑的那几条在账本里根本不存在。
        # 它们随在飞快照一起走：刷新重连要靠它重建工具行，手动暂停要靠它归档成暂停态。
        inflight_tools = [
            dict(detail)
            for detail in (self._pending_tool_call_details or {}).values()
            if isinstance(detail, dict)
        ]
        if inflight_tools:
            snapshot["inflight_tools"] = inflight_tools
        turn_id = self._current_turn_id()
        if turn_id:
            snapshot["turn_id"] = turn_id
        turn_usage = (getattr(self, "_frontdoor_turn_usage", None) or {}).get(turn_id)
        if turn_usage:
            snapshot["usage"] = copy.deepcopy(turn_usage)
        # 思维链那一行只在这条快照里存活（有界标量 + 一行尾文本），落盘前会被剥掉：
        # 刷新重连要能恢复"跑到哪了"，但持久侧车不该变成思考的存档。
        reasoning_snapshot = self._assistant_reasoning_snapshot()
        if reasoning_snapshot:
            snapshot["reasoning"] = reasoning_snapshot
        prompt = self._last_prompt
        prompt_source = self._internal_prompt_source(prompt)
        if prompt_source is not None:
            snapshot["source"] = prompt_source
        user_messages = self._pending_user_messages_snapshot()
        if user_messages:
            snapshot["user_messages"] = copy.deepcopy(user_messages)
        user_message = self._pending_user_message_snapshot()
        if user_message is not None:
            snapshot["user_message"] = user_message
        if self._state.latest_message:
            snapshot["assistant_text"] = str(self._state.latest_message)
        if self._state.last_error is not None:
            snapshot["last_error"] = asdict(self._state.last_error)
        repair_required_tool_items = [
            dict(item)
            for item in list(getattr(self, "_frontdoor_repair_required_tool_items", []) or [])
            if isinstance(item, dict)
        ]
        if repair_required_tool_items:
            snapshot["repair_required_tool_items"] = repair_required_tool_items
        repair_required_skill_items = [
            dict(item)
            for item in list(getattr(self, "_frontdoor_repair_required_skill_items", []) or [])
            if isinstance(item, dict)
        ]
        if repair_required_skill_items:
            snapshot["repair_required_skill_items"] = repair_required_skill_items
        from g3ku.runtime.web_ceo_sessions import strip_multimodal_blocks_from_message_records

        frontdoor_request_body_messages = strip_multimodal_blocks_from_message_records(
            [
                dict(item)
                for item in list(getattr(self, "_frontdoor_request_body_messages", []) or [])
                if isinstance(item, dict)
            ]
        )
        if frontdoor_request_body_messages:
            snapshot["frontdoor_request_body_messages"] = frontdoor_request_body_messages
        frontdoor_history_shrink_reason = str(
            getattr(self, "_frontdoor_history_shrink_reason", "") or ""
        ).strip()
        if frontdoor_history_shrink_reason:
            snapshot["frontdoor_history_shrink_reason"] = frontdoor_history_shrink_reason
        frontdoor_token_preflight_diagnostics = copy.deepcopy(
            getattr(self, "_frontdoor_token_preflight_diagnostics", None) or {}
        )
        if frontdoor_token_preflight_diagnostics:
            snapshot["frontdoor_token_preflight_diagnostics"] = frontdoor_token_preflight_diagnostics
        model_retry_status = getattr(self, "_frontdoor_model_retry_status", None)
        if (
            isinstance(model_retry_status, dict)
            and str(model_retry_status.get("state") or "").strip() in MODEL_RETRY_LIVE_STATES
        ):
            snapshot["model_retry_status"] = copy.deepcopy(model_retry_status)
        frontdoor_selection_debug = getattr(self, "_frontdoor_selection_debug", None)
        if isinstance(frontdoor_selection_debug, dict) and frontdoor_selection_debug:
            snapshot["frontdoor_selection_debug"] = copy.deepcopy(frontdoor_selection_debug)
        actual_request_path = str(getattr(self, "_frontdoor_actual_request_path", "") or "").strip()
        if actual_request_path:
            snapshot["actual_request_path"] = actual_request_path
        prompt_cache_key_hash = str(getattr(self, "_frontdoor_prompt_cache_key_hash", "") or "").strip()
        if prompt_cache_key_hash:
            snapshot["prompt_cache_key_hash"] = prompt_cache_key_hash
        actual_request_hash = str(getattr(self, "_frontdoor_actual_request_hash", "") or "").strip()
        if actual_request_hash:
            snapshot["actual_request_hash"] = actual_request_hash
        actual_request_message_count = int(getattr(self, "_frontdoor_actual_request_message_count", 0) or 0)
        if actual_request_message_count:
            snapshot["actual_request_message_count"] = actual_request_message_count
        actual_tool_schema_hash = str(getattr(self, "_frontdoor_actual_tool_schema_hash", "") or "").strip()
        if actual_tool_schema_hash:
            snapshot["actual_tool_schema_hash"] = actual_tool_schema_hash
        actual_request_history = getattr(self, "_frontdoor_actual_request_history", None)
        if isinstance(actual_request_history, list) and actual_request_history:
            snapshot["actual_request_history"] = copy.deepcopy(actual_request_history)
        frontdoor_restore_source = str(getattr(self, "_frontdoor_restore_source", "none") or "none").strip() or "none"
        if frontdoor_restore_source != "none":
            snapshot["frontdoor_restore_source"] = frontdoor_restore_source
        frontdoor_baseline_sync_decision = str(
            getattr(self, "_frontdoor_baseline_sync_decision", "") or ""
        ).strip()
        if frontdoor_baseline_sync_decision:
            snapshot["frontdoor_baseline_sync_decision"] = frontdoor_baseline_sync_decision
        if (
            not compression
            and "turn_id" not in snapshot
            and "frontdoor_turns" not in snapshot
            and "source" not in snapshot
            and "user_message" not in snapshot
            and "assistant_text" not in snapshot
            and "last_error" not in snapshot
            and "repair_required_tool_items" not in snapshot
            and "repair_required_skill_items" not in snapshot
            and "frontdoor_request_body_messages" not in snapshot
            and "frontdoor_history_shrink_reason" not in snapshot
            and "frontdoor_token_preflight_diagnostics" not in snapshot
            and "model_retry_status" not in snapshot
            and "frontdoor_selection_debug" not in snapshot
            and "actual_request_path" not in snapshot
            and "prompt_cache_key_hash" not in snapshot
            and "actual_request_hash" not in snapshot
            and "actual_request_message_count" not in snapshot
            and "actual_tool_schema_hash" not in snapshot
            and "actual_request_history" not in snapshot
        ):
            return None
        return snapshot

    def _current_inflight_turn_snapshot(self) -> dict[str, Any] | None:
        return self._build_execution_context_snapshot()

    def preserved_inflight_turn_snapshot(self) -> dict[str, Any] | None:
        if self._preserved_inflight_turn is None:
            return None
        return copy.deepcopy(self._preserved_inflight_turn)

    def inflight_turn_snapshot(self) -> dict[str, Any] | None:
        if self.manual_pause_waiting_reason():
            return None
        snapshot = self._current_inflight_turn_snapshot()
        if snapshot is not None:
            return snapshot
        if self._preserved_inflight_turn is not None:
            return copy.deepcopy(self._preserved_inflight_turn)
        return None

    def clear_preserved_inflight_turn(self) -> None:
        if self._preserved_inflight_turn is None:
            return
        self._preserved_inflight_turn = None
        self._sync_persisted_inflight_turn()

    @staticmethod
    def _parse_progress_payload(content: Any) -> dict[str, Any] | None:
        if not isinstance(content, str):
            return None
        text = content.strip()
        if not text or text[:1] not in {"{", "["}:
            return None
        try:
            parsed = json.loads(text)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _register_pending_tool_call(self, tool_name: str, data: dict[str, Any] | None = None) -> str:
        normalized = self._normalize_tool_name(tool_name)
        call_id = self._event_tool_call_id(data)
        if not call_id:
            self._tool_seq += 1
            call_id = f"{normalized}:{self._tool_seq}"
        else:
            self._discard_pending_tool_call(call_id)
        self._pending_tool_call_names[call_id] = normalized
        self._pending_tool_name_calls.setdefault(normalized, deque()).append(call_id)
        payload = data if isinstance(data, dict) else {}
        detail: dict[str, Any] = {
            "tool_call_id": call_id,
            "tool_name": normalized,
            "status": "running",
            "arguments_text": str(payload.get("arguments_text") or ""),
            "started_at": self._now(),
        }
        # 标题数据跟着在飞明细走：账本尾巴那一行只有被截断的 `arguments_text`（hint
        # 串），没有这两个键就只能画成「写入文件 / 调用 exec 工具」。只在非空时写入，
        # 保持「没有这些键」的旧形状不变。
        arguments_path = str(payload.get("arguments_path") or "").strip()
        if arguments_path:
            detail["arguments_path"] = arguments_path
        tool_purpose = str(payload.get("tool_purpose") or "").strip()
        if tool_purpose:
            detail["tool_purpose"] = tool_purpose
        self._pending_tool_call_details[call_id] = detail
        return call_id

    def _settle_unfinished_inflight_tool_calls(
        self,
        *,
        reason: str = TOOL_INTERRUPTED_FINISH_REASON,
    ) -> list[dict[str, Any]]:
        """回合收尾兜底：没拿到终态帧的在飞工具一律落成 `interrupted` 并释放。

        这一跳治的是"脏状态只活在进程内存里"：`_pending_tool_call_details` 只在暂停与
        重建路径上被清空，正常/异常/被打断的收尾都留着它，于是那条工具在内存里永远
        `running`，每轮重建都被挂成新的加载行，直到重启进程——刷新治不了、它也不报错。
        收尾时按回合把它落终态，并同步盖回账本里同一次调用那一行，用户看到的是
        「未收尾」而不是凭空消失。
        """
        now = str(self._now())
        leftovers: list[dict[str, Any]] = []
        for call_id, detail in list((self._pending_tool_call_details or {}).items()):
            if not isinstance(detail, dict):
                continue
            status = str(detail.get("status") or "").strip().lower()
            if status not in {"running", "queued"}:
                continue
            leftovers.append(
                {
                    **dict(detail),
                    "status": "interrupted",
                    "finished_at": str(detail.get("finished_at") or "") or now,
                    "finish_reason": str(reason or TOOL_INTERRUPTED_FINISH_REASON),
                }
            )
            # 留痕：不写日志的话，兜底只会把"某类工具不回写终态"这个缺陷一直盖住。
            logger.warning(
                "Frontdoor turn settled a tool call without a terminal frame "
                "(session_key={}, turn_id={}, tool_call_id={}, tool_name={}, previous_status={})",
                self._state.session_key,
                str(self._current_turn_id() or ""),
                call_id,
                str(detail.get("tool_name") or ""),
                status,
            )
        if leftovers:
            turn_id = str(self._current_turn_id() or "").strip()
            settled_turns, _ = interrupt_open_tools_in_turns(
                getattr(self, "_frontdoor_turns", None),
                turn_id=turn_id,
                finished_at=now,
                reason=reason,
            )
            self._frontdoor_turns = settled_turns
        self._state.pending_tool_calls.clear()
        self._pending_tool_call_names.clear()
        self._pending_tool_name_calls.clear()
        self._pending_tool_call_details.clear()
        return leftovers

    def _resolve_completed_tool_call(self, tool_name: str, data: dict[str, Any] | None = None) -> tuple[str, str]:
        normalized = self._normalize_tool_name(tool_name)
        explicit_call_id = self._event_tool_call_id(data)
        if explicit_call_id:
            resolved_name = self._pending_tool_call_names.get(explicit_call_id, normalized)
            self._discard_pending_tool_call(explicit_call_id)
            return resolved_name or normalized, explicit_call_id
        fallback_call_id = self._peek_pending_tool_call_id(normalized)
        if fallback_call_id:
            self._discard_pending_tool_call(fallback_call_id)
            return normalized, fallback_call_id
        if not tool_name and len(self._pending_tool_call_names) == 1:
            only_call_id, only_tool_name = next(iter(self._pending_tool_call_names.items()))
            self._discard_pending_tool_call(only_call_id)
            return only_tool_name, only_call_id
        return normalized, f"{normalized}:{self._tool_seq + 1}"

    async def _emit(self, event_type: str, **payload):
        event = AgentEvent(type=event_type, timestamp=self._now(), payload=payload)
        self._state.event_count += 1
        self._event_log.append({"type": event.type, "timestamp": event.timestamp, "payload": dict(event.payload)})
        for listener in list(self._listeners):
            result = listener(event)
            if hasattr(result, "__await__"):
                await result
        return event

    def _tool_job_store(self):
        service = getattr(self._loop, "main_task_service", None)
        return getattr(service, "store", None)

    def _tool_job_heartbeat(self):
        return getattr(self._loop, "web_session_heartbeat", None)

    def _notify_tool_jobs_changed(self, items: list[dict[str, Any]]) -> None:
        try:
            task = asyncio.create_task(
                self._emit_tool_jobs_changed(items),
                name=f"tool-jobs-changed:{self._state.session_key}",
            )
        except RuntimeError:
            return
        self._tool_job_notify_tasks.add(task)
        task.add_done_callback(self._tool_job_notify_tasks.discard)

    def _notify_tool_job_finished(self, item: dict[str, Any]) -> None:
        self._apply_tool_job_terminal_to_frontdoor_turns(item)
        try:
            task = asyncio.create_task(
                self._emit_tool_jobs_changed(self.list_tool_jobs(), finished=item),
                name=f"tool-job-finished:{self._state.session_key}",
            )
        except RuntimeError:
            return
        self._tool_job_notify_tasks.add(task)
        task.add_done_callback(self._tool_job_notify_tasks.discard)

    def _apply_tool_job_terminal_to_frontdoor_turns(self, item: dict[str, Any]) -> None:
        """会话侧的后台作业终态回写：把账本里那次调用从 `background` 盖成终态。

        节点车道由 `record_node_tool_job_terminal` 覆盖同一 tool_call，会话车道没有等价物；
        不补这一跳的话交棒那一行会永远停在 `background`，刷新后仍是"还在后台"。
        """
        call_id = str((item or {}).get("tool_call_id") or "").strip()
        if not call_id:
            return
        try:
            from g3ku.runtime.tool_jobs import TOOL_JOB_STATUS_SUCCESS
        except Exception:
            return
        job_status = str((item or {}).get("status") or "").strip().lower()
        self._frontdoor_turns = apply_frontdoor_turn_tool_terminal(
            getattr(self, "_frontdoor_turns", None),
            tool_call_id=call_id,
            status="success" if job_status == TOOL_JOB_STATUS_SUCCESS else "error",
            finished_at=str((item or {}).get("finished_at") or ""),
            elapsed_seconds=(item or {}).get("elapsed_seconds"),
            output_text=self._tool_job_result_preview(str((item or {}).get("job_id") or "")),
        )
        try:
            self._sync_completed_continuity_snapshot(source_reason="tool_job_terminal")
        except Exception:
            logger.debug(
                "tool job terminal continuity sync failed for {}",
                self._state.session_key,
                exc_info=True,
            )

    def _tool_job_result_preview(self, job_id: str) -> str:
        """终态回执正文从 `tool_jobs` 行读：交棒那一跳写进账本的是 `[BACKGROUND] …` 占位。"""
        normalized_job_id = str(job_id or "").strip()
        if not normalized_job_id:
            return ""
        store = self._tool_job_store()
        getter = getattr(store, "get_tool_job", None) if store is not None else None
        if not callable(getter):
            return ""
        try:
            row = getter(normalized_job_id)
        except Exception:
            logger.debug("tool job row lookup failed for {}", normalized_job_id, exc_info=True)
            return ""
        return str((row or {}).get("result_preview") or "") if isinstance(row, dict) else ""

    async def _emit_tool_jobs_changed(
        self,
        items: list[dict[str, Any]],
        *,
        finished: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self._emit(
                "tool_jobs_changed",
                count=len(items),
                items=list(items or []),
                finished=dict(finished) if isinstance(finished, dict) else None,
            )
        except Exception:
            logger.debug("tool_jobs_changed emit failed for {}", self._state.session_key, exc_info=True)

    def _tool_job_runner_instance(self):
        runner = getattr(self, "_tool_job_runner", None)
        if runner is None:
            from g3ku.runtime.tool_jobs import ToolJobRunner

            runner = ToolJobRunner(
                session_key=self._state.session_key,
                store_getter=self._tool_job_store,
                heartbeat_getter=self._tool_job_heartbeat,
                # 帧里的 items 必须和 GET 同源：作业变化时也要带上磁盘里的 exec 后台进程，
                # 否则一次作业帧就会把前端气泡中的进程行整批冲掉。
                changed_callback=lambda _items: self._notify_tool_jobs_changed(
                    self.list_tool_jobs()
                ),
                finished_callback=self._notify_tool_job_finished,
            )
            self._tool_job_runner = runner
        return runner

    def start_tool_job(self, **kwargs):
        return self._tool_job_runner_instance().start_job(**kwargs)

    async def wait_tool_job(self, job, timeout_seconds: float):
        return await self._tool_job_runner_instance().wait_first(job, timeout_seconds)

    def list_tool_jobs(self) -> list[dict[str, Any]]:
        runner = getattr(self, "_tool_job_runner", None)
        items = runner.list_jobs(self._state.session_key) if runner is not None else []
        try:
            from g3ku.runtime.tool_jobs import owned_process_items

            items = [*items, *owned_process_items(self._state.session_key)]
        except Exception:
            logger.debug(
                "owned process listing failed for {}",
                self._state.session_key,
                exc_info=True,
            )
        return items

    def notify_background_items_changed(self) -> None:
        """exec 后台进程启动/停止后，让气泡与其它标签页立即重取列表。"""
        self._notify_tool_jobs_changed(self.list_tool_jobs())

    def adopt_owned_process(self, *, entry: dict[str, Any], process: Any) -> None:
        """接管一个 `exec background=true` 起的进程：它自然退出时也投一条终态事件。"""
        self._tool_job_runner_instance().adopt_owned_process(entry=entry, process=process)

    async def stop_tool_job(self, job_id: str) -> dict[str, Any]:
        return await self._tool_job_runner_instance().stop_job(job_id)

    async def cancel_tool_jobs(self, *, reason: str = "session_deleted", suppress_event: bool = True) -> int:
        runner = getattr(self, "_tool_job_runner", None)
        if runner is None:
            return 0
        return await runner.cancel_all(reason=reason, suppress_event=suppress_event)

    def _sync_persisted_inflight_turn(self) -> None:
        session_key = str(self._state.session_key or "").strip()
        if not session_key.startswith("web:"):
            return
        try:
            from g3ku.runtime.web_ceo_sessions import (
                is_restorable_inflight_turn_snapshot,
                write_inflight_turn_snapshot,
            )

            snapshot = self.inflight_turn_snapshot()
            if not is_restorable_inflight_turn_snapshot(snapshot):
                snapshot = None
            write_inflight_turn_snapshot(session_key, snapshot)
        except Exception:
            logger.debug("Skipped persisted inflight turn sync for {}", session_key)

    def _sync_persisted_paused_execution_context(self) -> None:
        session_key = str(self._state.session_key or "").strip()
        if not session_key.startswith("web:"):
            return
        try:
            from g3ku.runtime.web_ceo_sessions import (
                is_restorable_inflight_turn_snapshot,
                write_paused_execution_context,
            )

            snapshot = copy.deepcopy(self._paused_execution_context)
            if not is_restorable_inflight_turn_snapshot(snapshot):
                snapshot = None
            write_paused_execution_context(session_key, snapshot)
        except Exception:
            logger.debug("Skipped paused execution context sync for {}", session_key)

    def _resolve_silent_reply(self) -> bool:
        """本轮是否静默：唯一真相源是 `silent` 工具信号。

        以前这里比较的是输出文本（`[G3KU_SILENT]` 精确相等、`HEARTBEAT_OK`），而实盘
        扫 160,675 条 assistant 消息的结果是精确匹配 0 次、失败 11 次且形态全部为
        「正文 + 空行 + 哨兵」—— 文案一条通道承载不了"这段留下但别发"这个意图。
        工具信号由 runner 回填（`_apply_silent_signal_to_session`），此处拿不到本轮
        工具调用，所以只能走这条通道。
        """
        return bool(getattr(self, "_last_silent_reply", False))

    def _resolve_reasoning_only_reask_exhausted(self) -> bool:
        """本轮是不是"重问过一次仍然只想不写"收的口——同样只由 runner 回填通道判定。"""
        return bool(getattr(self, "_last_reasoning_only_retry_exhausted", False))

    def _resolve_follow_up_interrupt(self) -> bool:
        """本轮是不是在工具批次边界被待发送补充消息接管而收的口。

        它与"模型选择静默"共用投递闸门（`silent_reply`），但呈现不同：这一轮已经跑过
        的工具与中途文本要按正常回合留着，不能被画成静默折叠行。
        """
        return bool(getattr(self, "_last_follow_up_interrupt", False))

    def _silent_reply_metadata(self, output: str) -> tuple[dict[str, Any], str]:
        """静默回合的落盘元数据与痕迹正文；非静默时返回 ``({}, output)``。

        痕迹行必须 ``prompt_visible=True``：下一轮的模型要靠它看见"上次对哪个任务选了
        静默"才谈得上反悔 —— 取消机器闸门之后这是唯一兜底。静默回合照样落一行，
        本轮的工具轨迹随 `frontdoor_turns` 由回合 id 关联，Web 刷新后才画得出折叠行。
        """
        if not self._resolve_silent_reply():
            return {}, str(output or "")
        metadata: dict[str, Any] = {
            "prompt_visible": True,
            "ui_visible": True,
            "silent_reply": True,
        }
        if self._resolve_follow_up_interrupt():
            # 呈现判据：刷新后这一行仍要画成正常结束回合，而不是静默折叠行。
            metadata["follow_up_interrupt"] = True
        for key, attr in (
            ("silent_reason", "_last_silent_reason"),
            ("silent_subject", "_last_silent_subject"),
            ("silent_superseded_by", "_last_silent_superseded_by"),
        ):
            value = str(getattr(self, attr, "") or "").strip()
            if value:
                metadata[key] = value
        return metadata, str(output or "")

    def _relocate_transcript_assistant_row(self, persisted_session: Any, turn_id: str) -> None:
        """把刚 append 的收尾行搬回本轮最后一行之后（只有后面还排着别的行时才搬）。

        补充消息入队时就落 pending 用户行，而收尾行要到轮末才写；不搬的话转录物理顺序
        是 [提问, 排队补充, 答复]，界面重放、历史编辑与 Fork 都会看到错序，编辑排队行
        时截断还会把排在后面的上一轮答复当成被删轮一起切掉。
        """
        resolved_turn_id = str(turn_id or "").strip()
        messages = getattr(persisted_session, "messages", None)
        if not resolved_turn_id or not isinstance(messages, list) or not messages:
            return
        last_own_index = -1
        # 不含刚 append 的那一行：它自己也带本轮的 turn_id，会把目标位置推到末尾。
        for index, raw in enumerate(list(messages)[:-1]):
            if not isinstance(raw, dict):
                continue
            row_turn_id = str(raw.get("turn_id") or "").strip() or self._message_turn_id(raw)
            if row_turn_id == resolved_turn_id:
                last_own_index = index
        target_index = last_own_index + 1
        if target_index <= 0 or target_index >= len(messages) - 1:
            return
        relocated = messages.pop()
        messages.insert(target_index, relocated)

    async def _persist_turn_transcript(
        self,
        *,
        user_input: UserInputMessage,
        user_text: str,
        assistant_text: str,
        interaction_flow: list[dict[str, Any]],
        internal_source: str | None,
        route_kind: str,
        assistant_metadata: dict[str, Any] | None = None,
        retire_lingering_transcript_rows: bool = False,
        promote_user_transcript_rows: bool = True,
    ) -> Any | None:
        # 转录里不能留原始标记：历史回放与导出读的是这段文本，而标记是模型/运行时
        # 之间的传输细节。这里换成图片 markdown，与实时帧用同一次确定性选图。
        from g3ku.stickers import render_marker_images

        assistant_text = render_marker_images(assistant_text)
        persisted_session = None
        try:
            persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
            if internal_source is None:
                visible_user_texts: list[str] = []
                for current_input in self._current_user_batch_inputs(user_input):
                    current_text = self._history_text(current_input.content)
                    if not current_text.strip() and not current_input.attachments:
                        continue
                    if promote_user_transcript_rows:
                        self._upsert_transcript_user_message(
                            persisted_session=persisted_session,
                            user_input=current_input,
                            user_text=current_text,
                            transcript_state=_TRANSCRIPT_STATE_COMPLETED,
                        )
                    visible_user_texts.append(current_text)
                if visible_user_texts:
                    user_text = visible_user_texts[-1]
                if retire_lingering_transcript_rows:
                    # 仅在正常完成路径清理残留 paused 条目；错误路径的请求体未必完成
                    # 基线回写，提前退役会让暂停消息从模型上下文永久消失。
                    self._complete_lingering_paused_user_messages(persisted_session)
            if retire_lingering_transcript_rows:
                # 排队行的退役对用户可见与内部回合都要做：上面整段被 internal 分支跳过，
                # 而心跳/cron 回合同样会在 prepare 阶段消费排队的 follow-up。
                self._retire_consumed_pending_user_messages(persisted_session)
            assistant_payload: dict[str, Any] = {}
            compression = self._compression_snapshot()
            if compression:
                assistant_payload["compression"] = compression
            metadata_payload = dict(assistant_metadata or {})
            if internal_source is not None:
                metadata_payload.setdefault("source", internal_source)
            verified_task_ids = self._normalize_verified_task_ids(self._last_verified_task_ids)
            if verified_task_ids:
                metadata_payload["task_ids"] = verified_task_ids
            turn_id = self._current_turn_id(user_input)
            turn_usage: dict[str, Any] = {}
            if turn_id:
                assistant_payload["turn_id"] = turn_id
                # 轮次 token 用量随 transcript 持久化：frontdoor 请求工件会被修剪，
                # transcript 级 usage 才是历史气泡悬停展示的稳定数据源。
                turn_usage = self._turn_usage_payload(turn_id)
                if turn_usage:
                    assistant_payload["usage"] = turn_usage
            # 思考读数随 transcript 持久化，历史气泡才一直有「思考 Ns」这一行。
            # 只落标量：思考全文留在内存里，刷新后那一行不再可展开（操作者裁定）。
            thinking_summary = self._assistant_reasoning_turn_summary()
            if isinstance(turn_usage, dict):
                reported_thinking = int(turn_usage.get("thinking_tokens") or 0)
                if reported_thinking > 0:
                    # provider 真报了就落真值，前端据此去掉「~」；没报的一律留估算标记。
                    thinking_summary = {**thinking_summary, "tokens": reported_thinking}
            if thinking_summary:
                assistant_payload["thinking"] = thinking_summary
            if metadata_payload:
                assistant_payload["metadata"] = metadata_payload
            archived_index = (
                self._find_archived_paused_assistant_index(persisted_session, turn_id=turn_id)
                if turn_id
                else None
            )
            if self._state.session_key.startswith("web:"):
                # 一条可见回复落盘 = 未读序号 +1；覆盖暂停归档行也算（正文确实变了）。
                # 必须与这条 assistant 行同一次 save：失败只记日志，不能打断回合。
                from g3ku.runtime.web_ceo_sessions import bump_ceo_session_reply_seq

                try:
                    bump_ceo_session_reply_seq(persisted_session)
                except Exception:
                    logger.exception("reply_seq bump failed for {}", self._state.session_key)
            if archived_index is None:
                persisted_session.add_message("assistant", assistant_text, **assistant_payload)
                # 本轮之后已经排进别的行（插话时先落盘的排队用户行）时搬回逻辑位置：
                # 物理顺序必须与回合归属一致，否则截断/重放/Fork 都会读到错序。
                self._relocate_transcript_assistant_row(persisted_session, turn_id)
            else:
                self._overwrite_archived_paused_assistant_row(
                    persisted_session,
                    index=archived_index,
                    assistant_text=assistant_text,
                    assistant_payload=assistant_payload,
                )
                self._complete_paused_user_message_for_turn(persisted_session, turn_id)
            interrupted_turn_id = str(metadata_payload.get("turn_interrupted_turn_id") or "").strip()
            if interrupted_turn_id:
                self._complete_interrupted_user_messages(
                    persisted_session,
                    turn_id=interrupted_turn_id,
                    persist=False,
                )
            # 发送时（自动）压缩在收尾处落线：区分线以上是这轮被折进摘要的历史。
            if str(getattr(self, "_frontdoor_compressed_turn_id", "") or "").strip() == turn_id and turn_id:
                setattr(self, "_frontdoor_compressed_turn_id", "")
                boundary_turn_seq = int(
                    getattr(self, "_frontdoor_compression_boundary_turn_seq", 0) or 0
                )
                setattr(self, "_frontdoor_compression_boundary_turn_seq", 0)
                marker_stats: dict[str, Any] = {
                    "turn_id": turn_id,
                    "boundary_turn_seq": boundary_turn_seq,
                }
                # 摘要落地那一刻行已经随 announce 记进内存账，本次收尾写盘顺带把它持久化；
                # 只有那条道没写成（标志未置位）才在这里补落，避免同一回合落出两条线。
                if str(getattr(self, "_frontdoor_compression_marker_appended_turn", "") or "").strip() == turn_id:
                    setattr(self, "_frontdoor_compression_marker_appended_turn", "")
                else:
                    await self.emit_context_compression_marker(
                        state="completed",
                        source="auto",
                        stats=marker_stats,
                        persisted_session=persisted_session,
                    )
            if self._state.session_key.startswith("web:"):
                from g3ku.runtime.web_ceo_sessions import update_ceo_session_after_turn

                update_ceo_session_after_turn(
                    persisted_session,
                    user_text="" if internal_source is not None else user_text,
                    assistant_text=assistant_text,
                    route_kind=str(route_kind or ""),
                )
            self._loop.sessions.save(persisted_session)
            if self._state.session_key.startswith("web:"):
                # 写盘即发布：目录补丁不再依赖「谁开过页面谁盯着」，后台回合
                # （渠道 / 心跳 / cron / 审批续跑）跑完也要让未读角标亮起来。
                from g3ku.runtime.ceo_catalog_publish import publish_ceo_session_patch

                publish_ceo_session_patch(self._state.session_key)
        except Exception:
            # 这条车道过去只往 UI 发一个 analysis 事件，日志里什么都不留：实盘出现过
            # "回合正常收尾、正文进了模型上下文、转录里却没有那一行" 且无法归因。
            logger.exception("Transcript persistence failed for {}", self._state.session_key)
            await self._emit(
                "message_delta",
                channel="analysis",
                kind="persistence_warning",
                text="Session transcript persistence failed; response is still available in-memory.",
            )
        return persisted_session

    async def _emit_state_snapshot(self):
        self._sync_persisted_inflight_turn()
        await self._emit("state_snapshot", state=self.state_dict())

    async def _persist_manual_pause_user_messages(self) -> None:
        user_inputs = [
            item
            for item in self._current_user_batch_inputs(
                self._last_prompt if isinstance(self._last_prompt, UserInputMessage) else None
            )
            if isinstance(item, UserInputMessage)
        ]
        if not user_inputs:
            prompt = self._last_prompt
            fallback = (
                prompt
                if isinstance(prompt, UserInputMessage)
                else UserInputMessage(content=self._history_text(prompt))
            )
            user_inputs = [fallback]
        if any(self._internal_prompt_source(item) is not None for item in user_inputs):
            return
        visible_texts = [
            self._history_text(item.content)
            for item in user_inputs
            if self._history_text(item.content).strip() or item.attachments
        ]
        if not visible_texts and not any(item.attachments for item in user_inputs):
            return
        try:
            persisted_session = self._loop.sessions.get_or_create(self._state.session_key)
            for item in user_inputs:
                user_text = self._history_text(item.content)
                if not user_text.strip() and not item.attachments:
                    continue
                self._upsert_transcript_user_message(
                    persisted_session=persisted_session,
                    user_input=item,
                    user_text=user_text,
                    transcript_state=_TRANSCRIPT_STATE_PAUSED,
                )
            if self._state.session_key.startswith("web:"):
                from g3ku.runtime.web_ceo_sessions import update_ceo_session_after_turn

                update_ceo_session_after_turn(
                    persisted_session,
                    user_text=visible_texts[-1] if visible_texts else "",
                    assistant_text="",
                    route_kind="",
                )
            self._loop.sessions.save(persisted_session)
        except Exception:
            await self._emit(
                "message_delta",
                channel="analysis",
                kind="persistence_warning",
                text="Manual pause transcript persistence failed; the paused user message is still available in-memory.",
            )

    async def _handle_progress(
        self,
        content: str,
        *,
        tool_hint: bool = False,
        deep_progress: bool = False,
        event_kind: str | None = None,
        event_data=None,
    ) -> None:
        kind = event_kind or ("tool_plan" if tool_hint else "deep_progress" if deep_progress else "progress")
        data = event_data if isinstance(event_data, dict) else {}
        tool_name = str(data.get("tool_name") or "").strip() or "tool"
        source = self._internal_prompt_source() or "user"

        if kind == "tool_start":
            await self._flush_assistant_text_delta(force=True)
            if tool_name in _LEGACY_CONTROL_TOOL_NAMES:
                return
            call_id = self._register_pending_tool_call(tool_name, data)
            self._state.pending_tool_calls.add(call_id)
            await self._emit(
                "tool_execution_start",
                tool_name=tool_name,
                tool_call_id=call_id,
                text=str(content or ""),
                kind=kind,
                source=source,
                data=data,
            )
            await self._emit_state_snapshot()
            return

        if kind == "tool_result":
            payload = self._parse_progress_payload(content)
            payload_status = str((payload or {}).get("status") or "").strip().lower()
            if tool_name in _LEGACY_CONTROL_TOOL_NAMES:
                resolved_tool_name, call_id = self._resolve_control_tool_target(
                    tool_name=tool_name,
                    payload=payload,
                )
                if call_id:
                    self._state.pending_tool_calls.discard(call_id)
                await self._emit(
                    "tool_execution_end",
                    tool_name=resolved_tool_name,
                    tool_call_id=call_id,
                    text=str(content or ""),
                    kind=kind,
                    is_error=payload_status in {"stopped", "failed", "error", "not_found", "unavailable"},
                    source=source,
                    data=data,
                )
                await self._emit_state_snapshot()
                return
            tool_name, call_id = self._resolve_completed_tool_call(tool_name, data)
            self._state.pending_tool_calls.discard(call_id)
            await self._emit(
                "tool_execution_end",
                tool_name=tool_name,
                tool_call_id=call_id,
                text=str(content or ""),
                kind=kind,
                is_error=False,
                source=source,
                data=data,
            )
            await self._emit_state_snapshot()
            return

        if kind == "tool_background":
            # 交棒成后台作业的那一跳：调用在会话侧已经结束（真结果由作业终态另行投递），
            # 必须清掉在飞条目并给前端一个终态帧，否则它会一直挂在 `inflight_tools` 里，
            # 被每个在飞回合载荷再挂一遍成 `running` 行。
            tool_name, call_id = self._resolve_completed_tool_call(tool_name, data)
            self._state.pending_tool_calls.discard(call_id)
            await self._emit(
                "tool_execution_end",
                tool_name=tool_name,
                tool_call_id=call_id,
                text=str(content or ""),
                kind=kind,
                is_error=False,
                background_handoff=True,
                source=source,
                data=data,
            )
            await self._emit_state_snapshot()
            return

        if kind == "tool_error":
            if tool_name in _LEGACY_CONTROL_TOOL_NAMES:
                payload = self._parse_progress_payload(content)
                resolved_tool_name, call_id = self._resolve_control_tool_target(
                    tool_name=tool_name,
                    payload=payload,
                )
                if call_id:
                    self._state.pending_tool_calls.discard(call_id)
                error = StructuredError(
                    code="tool_error",
                    message=str(content or f"{resolved_tool_name} failed"),
                    recoverable=True,
                    source="tool",
                    details={"tool_name": resolved_tool_name, "tool_call_id": call_id, **data},
                )
                self._state.last_error = error
                await self._emit(
                    "tool_execution_end",
                    tool_name=resolved_tool_name,
                    tool_call_id=call_id,
                    text=error.message,
                    kind=kind,
                    is_error=True,
                    source=source,
                    data=data,
                )
                await self._emit(
                    "error",
                    code=error.code,
                    message=error.message,
                    recoverable=error.recoverable,
                    source=error.source,
                    details=error.details,
                )
                await self._emit_state_snapshot()
                return
            tool_name, call_id = self._resolve_completed_tool_call(tool_name, data)
            self._state.pending_tool_calls.discard(call_id)
            error = StructuredError(
                code="tool_error",
                message=str(content or f"{tool_name} failed"),
                recoverable=True,
                source="tool",
                details={"tool_name": tool_name, "tool_call_id": call_id, **data},
            )
            self._state.last_error = error
            await self._emit(
                "tool_execution_end",
                tool_name=tool_name,
                tool_call_id=call_id,
                text=error.message,
                kind=kind,
                is_error=True,
                source=source,
                data=data,
            )
            await self._emit(
                "error",
                code=error.code,
                message=error.message,
                recoverable=error.recoverable,
                source=error.source,
                details=error.details,
            )
            await self._emit_state_snapshot()
            return

        if kind in {"tool_plan", "browser_runtime_bootstrap", "browser_command_status", "tool"}:
            resolved_tool_name, call_id = self._resolve_progress_tool_target(data)
            await self._emit(
                "tool_execution_update",
                kind=kind,
                tool_name=resolved_tool_name,
                tool_call_id=call_id,
                text=str(content or ""),
                source=source,
                data=data,
            )
            return

        if kind == "analysis":
            # 进行中的思考气泡只显示最新一段，避免跨迭代累加堆叠。
            text = str(content or "").strip()
            current = str(self._state.latest_message or "")
            if text and text != current:
                self._state.latest_message = text
                self._assistant_stream_pending_text = text
                self._assistant_stream_last_emitted_text = ""
                self._assistant_segment_open = False
                await self._emit_state_snapshot()

        channel = "analysis" if kind == "analysis" else "deep_progress" if (deep_progress or kind == "deep_progress") else "progress"
        await self._emit(
            "message_delta",
            channel=channel,
            kind=kind,
            text=str(content or ""),
            data=data,
        )

    async def _run_message(self, user_input: UserInputMessage) -> str:
        self._multi_agent_runner = getattr(self._loop, "multi_agent_runner", None)
        if self._multi_agent_runner is None:
            raise RuntimeError("Main frontdoor runtime is required but was not initialized.")
        return await self._multi_agent_runner.run_turn(
            user_input=user_input,
            session=self,
            on_progress=self._handle_progress,
        )

    async def _pause_for_frontdoor_interrupt(self, exc: CeoFrontdoorInterrupted) -> RunResult:
        serialized_interrupts = self._serialize_pending_interrupts(exc.interrupts)
        interrupt_values = dict(exc.values or {}) if isinstance(exc.values, dict) else {}
        compression_state = interrupt_values.get("compression_state")
        repair_required_tool_items = interrupt_values.get("repair_required_tool_items")
        repair_required_skill_items = interrupt_values.get("repair_required_skill_items")
        frontdoor_selection_debug = interrupt_values.get("frontdoor_selection_debug")
        preserved_compression_state = getattr(self, "_compression_state", None)
        preserved_repair_required_tool_items = getattr(self, "_frontdoor_repair_required_tool_items", None)
        preserved_repair_required_skill_items = getattr(self, "_frontdoor_repair_required_skill_items", None)
        preserved_frontdoor_selection_debug = getattr(self, "_frontdoor_selection_debug", None)
        self._compression_state = (
            dict(compression_state)
            if isinstance(compression_state, dict)
            else dict(preserved_compression_state)
            if isinstance(preserved_compression_state, dict)
            else {}
        )
        self._semantic_context_state = {}
        self._frontdoor_repair_required_tool_items = [
            dict(item)
            for item in list(repair_required_tool_items or preserved_repair_required_tool_items or [])
            if isinstance(item, dict)
        ]
        self._frontdoor_repair_required_skill_items = [
            dict(item)
            for item in list(repair_required_skill_items or preserved_repair_required_skill_items or [])
            if isinstance(item, dict)
        ]
        self._frontdoor_selection_debug = (
            dict(frontdoor_selection_debug)
            if isinstance(frontdoor_selection_debug, dict)
            else dict(preserved_frontdoor_selection_debug)
            if isinstance(preserved_frontdoor_selection_debug, dict)
            else {}
        )
        self._state.is_running = False
        self._state.paused = True
        self._state.status = "paused"
        self._state.latest_message = ""
        self._reset_assistant_stream_state()
        self._state.last_error = None
        self._state.pending_tool_calls.clear()
        self._pending_tool_call_names.clear()
        self._pending_tool_name_calls.clear()
        self._pending_tool_call_details.clear()
        self._state.pending_interrupts = serialized_interrupts
        self._set_paused_execution_context(
            {
                **(self._build_execution_context_snapshot(allow_manual_pause=True, status_override="paused") or {}),
                "source": "approval",
                "interrupts": serialized_interrupts,
                "graph_state": {"version": 2, "state": dict(getattr(exc, "resume_state", None) or {})},
            }
        )
        await self._emit("frontdoor_interrupt", interrupts=serialized_interrupts)
        await self._emit_state_snapshot()
        return RunResult(output="", events=list(self._event_log))

    @staticmethod
    def _sanitized_error_log_filename_fragment(session_key: str) -> str:
        sanitized = re.sub(r"[:/\\]+", "-", str(session_key or "").strip()).strip("-_ ")
        if not sanitized:
            sanitized = "unknown"
        return sanitized

    @staticmethod
    def _last_tool_interaction_summary(interaction_flow: list[dict[str, Any]] | None) -> str:
        items = [item for item in list(interaction_flow or []) if isinstance(item, dict)]
        if not items:
            return ""
        latest = items[-1]
        parts = [
            f"tool_name={str(latest.get('tool_name') or '').strip() or 'tool'}",
            f"status={str(latest.get('status') or '').strip() or 'unknown'}",
        ]
        for key in ("tool_call_id", "arguments_text", "output_preview_text"):
            value = latest.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if not text:
                continue
            if len(text) > 240:
                text = text[:240] + "..."
            parts.append(f"{key}={text}")
        is_error = latest.get("is_error")
        if is_error is not None:
            parts.append(f"is_error={bool(is_error)}")
        return " | ".join(parts)

    def _resolve_runtime_error_dir(self) -> Path:
        """Resolve the ``.g3ku/errors`` directory for the active runtime workspace.

        Prefers the loop's real workspace (production ``AgentRuntimeEngine``),
        then the session manager's workspace, then the configured workspace path,
        and finally the current working directory. Never falls back to the source
        tree, so error logs follow the runtime workspace instead of the repo.
        Best-effort: any failure degrades to the next candidate.
        """
        loop = getattr(self, "_loop", None)
        candidates = (
            getattr(loop, "workspace", None),
            getattr(getattr(loop, "sessions", None), "workspace", None),
            getattr(getattr(loop, "app_config", None), "workspace_path", None),
        )
        for candidate in candidates:
            if not candidate:
                continue
            try:
                return Path(candidate) / ".g3ku" / "errors"
            except (TypeError, ValueError):
                continue
        return Path.cwd() / ".g3ku" / "errors"

    @staticmethod
    def _turn_failed_reply(error_message: str) -> str:
        detail = str(error_message or "").strip() or TURN_FAILED_FRIENDLY_TEXT
        return f"这一轮处理失败：{detail}"

    async def _publish_channel_failure_notice(self, text: str) -> None:
        """Hand a terminal turn failure to the channel that owns the session.

        The same line already reaches the transcript and the web feed, so a
        channel session that stays silent after a failed turn leaves the user
        with no reason (2026-10-16 live: three MemoryError turns in 8 minutes,
        nothing delivered to QQ). The notice rides the shared outbound drain, so
        it is sanitized, registered in the durable outbox and replayed on bridge
        reconnect exactly like a turn reply; only ``ext:`` sessions have that
        delivery path. Never raises: the caller is propagating the turn's own
        exception, and a lost notice must not replace it.
        """
        session_key = str(self._state.session_key or "").strip()
        try:
            from g3ku.runtime.external_sessions import publish_channel_notice
            from g3ku.runtime.session_keys import EXTERNAL_SESSION_KEY_PREFIX

            if not session_key.startswith(EXTERNAL_SESSION_KEY_PREFIX):
                return
            await publish_channel_notice(
                getattr(self._loop, "bus", None),
                session_key,
                text,
                source="turn_failed",
            )
        except Exception as exc:  # noqa: BLE001 - the notice must not mask the failure
            logger.warning(
                "channel failure notice publish skipped for {} ({})",
                session_key,
                exc,
            )

    def _persist_runtime_error_file(
        self,
        exc: Exception,
        *,
        user_text: str,
        interaction_flow: list[dict[str, Any]] | None,
        internal_source: str | None,
        route_kind: str,
    ) -> None:
        """Best-effort persistence of an unhandled turn exception to .g3ku/errors/.

        Writes timestamp / session_key / route_kind / internal_source / exception
        type+message / user_text / last tool interaction summary plus the full
        traceback. Never raises: a failed write must not disturb the reply flow.
        """
        if not isinstance(exc, BaseException):
            return
        try:
            import traceback as _traceback

            session_key = str(self._state.session_key or "").strip() or "unknown"
            timestamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
            filename_fragment = self._sanitized_error_log_filename_fragment(session_key)
            error_dir = self._resolve_runtime_error_dir()
            error_dir.mkdir(parents=True, exist_ok=True)
            target = error_dir / f"{timestamp}-{filename_fragment}.log"
            traceback_text = "".join(
                _traceback.format_exception(type(exc), exc, exc.__traceback__)
            ).rstrip()
            summary = self._last_tool_interaction_summary(interaction_flow)
            lines = [
                f"timestamp={self._now()}",
                f"session_key={session_key}",
                f"route_kind={str(route_kind or '').strip()}",
                f"internal_source={str(internal_source or 'user').strip()}",
                f"exception_type={exc.__class__.__module__}.{exc.__class__.__qualname__}",
                f"exception_message={str(exc).strip()}",
                f"user_text={str(user_text or '').strip()}",
            ]
            if summary:
                lines.append(f"last_tool_interaction={summary}")
            target.write_text("\n".join(lines) + "\n\n" + traceback_text + "\n", encoding="utf-8")
            logger.info("Persisted runtime error for {} to {}", session_key, str(target))
        except Exception:
            logger.debug(
                "Failed to persist runtime error log for {}",
                str(getattr(self._state, "session_key", "") or "")[:80],
            )

    async def _prompt_locked(
        self,
        user_input: UserInputMessage,
        *,
        persist_transcript: bool = True,
        live_context: dict[str, str] | None = None,
        internal_prompt_already_persisted: bool = False,
        preserve_internal_event_bundle: bool = False,
    ) -> RunResult:
        from g3ku.shells.web import refresh_web_agent_runtime

        self._apply_live_context(live_context)
        await refresh_web_agent_runtime(force=False, reason="prompt")
        internal_source = self._internal_prompt_source(user_input)
        heartbeat_internal = internal_source == "heartbeat"
        cron_internal = internal_source == "cron"
        reset_frontdoor_turn_state = internal_source in {None, "heartbeat", "cron"}
        if internal_source is None:
            # 可见用户回合是唯一能解除"压缩失败保持"的操作：这一轮自己的批次会接走
            # 排队条目，之后队列恢复正常排水。心跳/cron 不解除。
            self.release_queued_follow_ups_after_compression_failure()
            await self._archive_paused_execution_context_for_ui_history()
            self._clear_manual_pause_waiting_reason_for_user_turn()
            if not self._active_user_batch_inputs or self._active_user_batch_inputs[-1] is not user_input:
                self._configure_user_batch([user_input])
        else:
            self._clear_user_batch_context()
            if internal_source == "heartbeat":
                self._adopt_interrupted_turn_id_for_resume(user_input)
        if internal_source is not None:
            current_snapshot = self._current_inflight_turn_snapshot()
            current_source = str((current_snapshot or {}).get("source") or "").strip().lower()
            if current_snapshot is not None and current_source != internal_source:
                self._preserved_inflight_turn = copy.deepcopy(current_snapshot)
        else:
            self._preserved_inflight_turn = None
        if reset_frontdoor_turn_state:
            self._refresh_memory_scope_for_fresh_turn()
        cancel_token = self._loop.create_session_cancellation_token(self._state.session_key)
        self._active_cancel_token = cancel_token
        try:
            self._ensure_user_turn_id(user_input)
            if internal_source is None:
                self._ensure_user_batch_id(user_input)
            self._last_prompt = user_input
            self._event_log = []
            self._last_stop_reason = ""
            self._pending_tool_call_names.clear()
            self._pending_tool_name_calls.clear()
            if reset_frontdoor_turn_state:
                # Fresh visible turns and internal heartbeat/cron turns each start from
                # their own frontdoor runtime window.
                if internal_source is None:
                    self._preserve_frontdoor_actual_request_trace_for_next_visible_turn()
                self._frontdoor_selection_debug = {}
                self._frontdoor_actual_request_path = ""
                self._frontdoor_actual_request_history = []
                self._frontdoor_prompt_cache_key_hash = ""
                self._frontdoor_actual_request_hash = ""
                self._frontdoor_actual_request_message_count = 0
                self._frontdoor_actual_tool_schema_hash = ""
                self._frontdoor_model_retry_status = None
                self._frontdoor_token_compression_applied_turn = False
            self._state.is_running = True
            self._state.paused = False
            self._state.status = "running"
            self._state.latest_message = ""
            self._reset_assistant_stream_state()
            self._state.last_error = None
            self._state.pending_tool_calls.clear()
            self._state.pending_interrupts = []
            self._last_verified_task_ids = []
            self._last_dispatched_task_ids = []
            if persist_transcript:
                if internal_source is None:
                    # 接回不能只长在会话重建上：同进程里失败回合留下的 pending 行没有
                    # 第二个读者。放在可见用户回合分支，是为了让待重投的输入不会被
                    # 心跳/cron 认领（内部回合走的不是这条路）。队列非空时自身短路。
                    self._rehydrate_queued_follow_ups()
                    await self._persist_pending_user_messages(
                        user_inputs=self._current_user_batch_inputs(user_input),
                    )
                elif not internal_prompt_already_persisted:
                    persisted_internal_prompt = await self._persist_internal_prompt_messages(
                        user_input=user_input,
                        internal_source=internal_source,
                    )
                    if internal_source == "cron" and persisted_internal_prompt is None:
                        raise RuntimeError("cron internal prompt persistence failed")

            await self._emit("agent_start", session_key=self._state.session_key, trigger="prompt")
            await self._emit("turn_start", session_key=self._state.session_key)
            await self._emit_state_snapshot()

            output = await self._run_message(user_input)
        except asyncio.CancelledError:
            terminal_stop_already_applied = (
                self._last_stop_reason == "user_pause"
                or str(self._state.status or "").strip().lower() in {"completed", "idle"}
            )
            if terminal_stop_already_applied:
                self._state.is_running = False
                raise
            already_paused = bool(self._state.paused) or str(self._state.status or "").strip().lower() == "paused"
            self._state.is_running = False
            self._state.paused = True
            self._state.status = "paused"
            self._archive_interrupted_turn_body_before_cancel()
            # 打断同样是一次收尾：被掐掉的工具再也等不到终态帧，不在这里落终态，
            # 它们会跟着会话一起留在内存里当僵尸行。
            self._settle_unfinished_inflight_tool_calls(reason="turn_cancelled")
            if not already_paused:
                # 与手动暂停同一条确认帧：带 turn_id 前端才认领得到「已暂停」那一回合。
                cancelled_turn_id = str(self._active_turn_id or "").strip()
                await self._emit(
                    "control_ack",
                    action="pause",
                    accepted=True,
                    **({"turn_id": cancelled_turn_id} if cancelled_turn_id else {}),
                )
            await self._emit("agent_end", session_key=self._state.session_key, status="paused")
            if not already_paused:
                await self._emit_state_snapshot()
            raise
        except CeoFrontdoorInterrupted as exc:
            return await self._pause_for_frontdoor_interrupt(exc)
        except Exception as exc:
            interaction_flow = self._interaction_flow_snapshot()
            user_text = self._history_text(user_input.content)
            recovered_dispatch = self._recover_dispatched_async_runtime_error(
                exc,
                interaction_flow=interaction_flow,
            )
            if recovered_dispatch is not None:
                output = str(recovered_dispatch.get("text") or "").strip()
                task_ids = self._normalize_verified_task_ids(recovered_dispatch.get("task_ids"))
                logger.opt(exception=exc).error(
                    "Recovered async dispatch turn after internal runtime error "
                    "(session_key={}, route_kind={}, internal_source={}, task_ids={})",
                    self._state.session_key,
                    str(getattr(self, "_last_route_kind", "") or ""),
                    internal_source or "user",
                    ",".join(task_ids),
                )
                # 与普通轮末收尾一致：该轮的最终回复就是这个可见输出本身。
                assistant = AssistantMessage(content=output, timestamp=self._now())
                self._state.messages.append(assistant)
                self._cancel_assistant_stream_flush_task()
                self._assistant_stream_pending_text = ""
                self._state.latest_message = output
                self._state.is_running = False
                self._state.status = "completed"
                self._state.last_error = None
                self._state.pending_tool_calls.clear()
                # 走恢复分支的这一轮也已经结束，别把在飞工具留成僵尸行。
                self._settle_unfinished_inflight_tool_calls()
                self._last_verified_task_ids = list(task_ids)
                self._last_dispatched_task_ids = list(task_ids)
                silent_reply = self._resolve_silent_reply()
                if getattr(self._loop, "prompt_trace", False):
                    logger.info(render_output_trace(output))
                if persist_transcript:
                    assistant_metadata = {
                        "task_ids": task_ids,
                        "reason": "async_dispatch_runtime_recovered",
                    }
                    silent_metadata, silent_trace_text = self._silent_reply_metadata(output)
                    assistant_metadata.update(silent_metadata)
                    if heartbeat_internal:
                        turn_interrupted_turn_id = str(
                            (user_input.metadata or {}).get("turn_interrupted_turn_id") or ""
                        ).strip()
                        if turn_interrupted_turn_id:
                            assistant_metadata["turn_interrupted_turn_id"] = turn_interrupted_turn_id
                    if cron_internal:
                        assistant_metadata["source"] = "cron"
                        assistant_metadata["cron_job_id"] = str(
                            (user_input.metadata or {}).get("cron_job_id") or ""
                        ).strip()
                    await self._persist_turn_transcript(
                        user_input=user_input,
                        user_text=user_text,
                        assistant_text=silent_trace_text,
                        interaction_flow=interaction_flow,
                        internal_source=internal_source,
                        route_kind=str(getattr(self, "_last_route_kind", "") or ""),
                        assistant_metadata=assistant_metadata,
                    )
                final_turn_id = self._current_turn_id(user_input)
                # 出站正文（web final 帧 + 渠道 reply.final）补齐表情轮那段正文；
                # 转录行仍写 output 原文。
                outbound_text = str(output or "") if silent_reply else self._sticker_sheet_turn_text_prefix(
                    str(output or ""), final_turn_id
                )
                await self._emit(
                    "message_end",
                    role="assistant",
                    text=outbound_text,
                    silent_reply=silent_reply,
                    silent_reason=str(getattr(self, "_last_silent_reason", "") or ""),
                    follow_up_interrupt=self._resolve_follow_up_interrupt(),
                    heartbeat_internal=heartbeat_internal,
                    heartbeat_reason=str((user_input.metadata or {}).get("heartbeat_reason") or "").strip(),
                    source=internal_source or "user",
                    turn_id=final_turn_id,
                    usage=self._turn_usage_payload(final_turn_id),
                    dispatched_task_ids=self._turn_dispatched_task_ids(),
                )
                if internal_source is None:
                    self.clear_paused_execution_context()
                await self._emit("turn_end", session_key=self._state.session_key, status="completed")
                await self._emit("agent_end", session_key=self._state.session_key, status="completed")
                await self._emit_state_snapshot()
                return RunResult(output="" if silent_reply else output, is_silent_reply=silent_reply, events=list(self._event_log), reasoning_only_reask_exhausted=self._resolve_reasoning_only_reask_exhausted())
            logger.opt(exception=exc).error(
                "Runtime agent turn failed "
                "(session_key={}, route_kind={}, internal_source={})",
                self._state.session_key,
                str(getattr(self, "_last_route_kind", "") or ""),
                internal_source or "user",
            )
            self._state.is_running = False
            self._state.status = "error"
            self._cancel_assistant_stream_flush_task()
            self._assistant_stream_pending_text = ""
            # 抛异常结束同样是收尾：这一轮不会再有工具终态帧，兜底落终态并释放。
            self._settle_unfinished_inflight_tool_calls(reason="turn_failed")
            error_message = str(exc).strip()
            if not error_message:
                if isinstance(exc, MemoryError):
                    error_message = "运行时内存不足，未能完成当前轮次"
                else:
                    error_message = exc.__class__.__name__ or "unknown error"
            if isinstance(exc, StructuredError):
                error = exc
            elif all(hasattr(exc, key) for key in ("code", "message", "recoverable")):
                error_details: dict[str, Any] = {}
                exc_status = getattr(exc, "status", None)
                if exc_status is not None:
                    error_details["error_status"] = exc_status
                exc_kind = str(getattr(exc, "kind", "") or "").strip()
                if exc_kind:
                    error_details["error_kind"] = exc_kind
                error = StructuredError(
                    code=str(getattr(exc, "code", "") or "legacy_session_error"),
                    message=str(getattr(exc, "message", "") or error_message),
                    recoverable=bool(getattr(exc, "recoverable", True)),
                    details=error_details,
                )
            else:
                error = StructuredError(
                    code="legacy_session_error",
                    message=error_message,
                    recoverable=True,
                )
            self._state.last_error = error
            # Users see the complete error text so a failed turn explains itself
            # instead of collapsing into a bare "Error:" or a generic message.
            # The raw exception text also stays in the error file, the transcript
            # metadata and the "error" event for operators.
            if isinstance(exc, MemoryError):
                error_reply = "运行时内存不足，未能完成当前轮次"
            else:
                error_reply = self._turn_failed_reply(error_message)
            self._state.latest_message = error_reply
            await self._publish_channel_failure_notice(error_reply)
            self._persist_runtime_error_file(
                exc,
                user_text=user_text,
                interaction_flow=interaction_flow,
                internal_source=internal_source,
                route_kind=str(getattr(self, "_last_route_kind", "") or ""),
            )
            if persist_transcript:
                assistant_metadata = {
                    "source": _TRANSCRIPT_ERROR_REPLY_SOURCE,
                    "error_code": error.code,
                    "error_message": error.message,
                    "recoverable": error.recoverable,
                }
                # 透传结构化 provider 错误信号（HTTP 状态 / 异常类别），供运维与下游分支。
                for detail_key in ("error_status", "error_kind"):
                    detail_value = (error.details or {}).get(detail_key)
                    if detail_value not in (None, ""):
                        assistant_metadata[detail_key] = detail_value
                if cron_internal:
                    assistant_metadata["cron_job_id"] = str((user_input.metadata or {}).get("cron_job_id") or "").strip()
                persisted_session = await self._persist_turn_transcript(
                    user_input=user_input,
                    user_text=user_text,
                    assistant_text=error_reply,
                    interaction_flow=interaction_flow,
                    internal_source=internal_source,
                    route_kind=str(getattr(self, "_last_route_kind", "") or ""),
                    assistant_metadata=assistant_metadata,
                    promote_user_transcript_rows=False,
                )
                # 失败回合：回收本轮已落盘的内部提示词（心跳/cron 规则 system + 事件束
                # user），翻成 discarded 使其退出后续可重放上下文，避免反复堆积。助手错误
                # 行不带 internal_prompt_kind，不会被误伤；jsonl 原始行保留以备审计。
                if persisted_session is not None and internal_source is not None:
                    self._discard_internal_prompt_messages(
                        persisted_session,
                        self._current_turn_id(user_input),
                        preserve_kinds=(
                            {"heartbeat_event_bundle"}
                            if preserve_internal_event_bundle
                            else None
                        ),
                    )
                    self._loop.sessions.save(persisted_session)
                if internal_source is None:
                    # 失败回合不重投：本批用户消息已经在失败请求的请求体里（续跑基线），
                    # 再排一次会让模型看到两条相同的提问。用户行落 failed 终态、退出
                    # pending 队列；错误行由下一次 prepare 对账进上下文。
                    self._settle_unanswered_user_inputs(
                        user_input,
                        persisted_session=persisted_session,
                    )
                    failed_turn_id = str(self._active_turn_id or "").strip()
                    if failed_turn_id:
                        self._mirror_completed_continuity_as_turn_boundary(
                            session_key=self._state.session_key,
                            turn_id=failed_turn_id,
                        )
            await self._emit(
                "error",
                code=error.code,
                message=error.message,
                recoverable=error.recoverable,
                source="runtime",
                turn_id=str(self._active_turn_id or "").strip(),
                turn_source=str(internal_source or "user").strip().lower() or "user",
                # 本批用户消息已经随失败请求进了上下文，不再重投。前端靠这份读数把
                # 「插话」提交的本地在飞副本退役，避免服务端队列清空后留下幽灵 chip。
                user_messages=self._pending_user_messages_snapshot(),
            )
            await self._emit("agent_end", session_key=self._state.session_key, status="error")
            await self._emit_state_snapshot()
            raise
        else:
            tail_profiler = _TurnTailProfiler(session_key=self._state.session_key)
            silent_reply = self._resolve_silent_reply()
            assistant = AssistantMessage(content="" if silent_reply else output, timestamp=self._now())
            self._state.messages.append(assistant)
            self._cancel_assistant_stream_flush_task()
            self._assistant_stream_pending_text = ""
            self._state.latest_message = "" if silent_reply else output
            self._state.is_running = False
            self._state.status = "completed"
            self._state.pending_tool_calls.clear()
            # 收尾最后一件事：把没拿到终态帧的在飞工具落终态并释放。放在这里而不是
            # 只放在暂停路径，是因为实盘僵尸行来自"正常结束但某条工具没回写"。
            self._settle_unfinished_inflight_tool_calls()
            user_text = self._history_text(user_input.content)
            interaction_flow = self._interaction_flow_snapshot()
            if getattr(self._loop, "prompt_trace", False):
                logger.info(render_output_trace(output))
            persisted_session = None
            # 内部轮的空输出只在“纯 ACK、没有可见工作”时才算无事可画。被补充消息
            # 在工具边界接管的回合虽然也没有最终正文，但它跑过的工具与中途文字已经
            # 出现在界面上；丢这一行等于让整段在刷新/重连后消失。
            should_persist_transcript_reply = persist_transcript and not (
                internal_source is not None
                and not str(output or "").strip()
                and not self._resolve_follow_up_interrupt()
            )
            if should_persist_transcript_reply:
                assistant_metadata = None
                if internal_source is not None:
                    assistant_metadata = {
                        "source": internal_source,
                        "prompt_visible": True,
                        "ui_visible": True,
                    }
                    if heartbeat_internal:
                        turn_interrupted_turn_id = str(
                            (user_input.metadata or {}).get("turn_interrupted_turn_id") or ""
                        ).strip()
                        if turn_interrupted_turn_id:
                            assistant_metadata["turn_interrupted_turn_id"] = turn_interrupted_turn_id
                    if cron_internal:
                        assistant_metadata["cron_job_id"] = str((user_input.metadata or {}).get("cron_job_id") or "").strip()
                if silent_reply:
                    silent_metadata, silent_trace_text = self._silent_reply_metadata(output)
                    assistant_metadata = {**(assistant_metadata or {}), **silent_metadata}
                else:
                    silent_trace_text = output
                persisted_session = await self._persist_turn_transcript(
                    user_input=user_input,
                    user_text=user_text,
                    assistant_text=silent_trace_text,
                    interaction_flow=interaction_flow,
                    internal_source=internal_source,
                    route_kind=str(getattr(self, "_last_route_kind", "") or ""),
                    assistant_metadata=assistant_metadata,
                    retire_lingering_transcript_rows=True,
                )
                tail_profiler.mark("persist_transcript")
                if (
                    not silent_reply
                    and getattr(self._loop, "memory_manager", None) is not None
                    and not str(getattr(self._state, "session_key", "") or "").startswith("internal:")
                ):
                    # Memory review mirrors the user-visible surface: internal
                    # heartbeat/cron turns only expose the assistant reply and the
                    # visible stage rail, never the hidden event-bundle prompt.
                    if internal_source is None:
                        user_messages = [
                            self._history_text(item.content)
                            for item in self._current_user_batch_inputs(user_input)
                            if self._history_text(item.content).strip()
                        ]
                    else:
                        user_messages = []
                    try:
                        review_turn_id = self._current_turn_id(user_input)
                        # 记忆窗口收"用户实际看到的那版"：标记换成发送痕迹，没发出去的
                        # 那行也如实记成未发出，而不是让摘要模型去读一段标记语法。
                        from g3ku.audit_events import emit_audit_event
                        from g3ku.stickers import resolve_reply_stickers

                        review_reply = resolve_reply_stickers(output)
                        if review_reply.undelivered:
                            emit_audit_event(
                                "stickers",
                                "warning",
                                "sticker_send_failed",
                                "表情包未发出："
                                + "、".join(review_reply.undelivered)[:160],
                                detail={
                                    "session_key": self._state.session_key,
                                    "turn_id": review_turn_id,
                                    "targets": list(review_reply.undelivered),
                                },
                            )
                        # 失败不再静默：键与原因挂进通知台账，下一跳由
                        # _apply_frontdoor_skill_roster_notice 并进 [RUNTIME_NOTICE]
                        # 的「上一轮未发出的表情包」节。每轮整表替换（空表＝清掉遗留
                        # 挂账），所以通知语义始终是"上一轮"。
                        _skill_roster_notice.record_sticker_failures(
                            _skill_roster_notice.session_scope_key(self._state.session_key),
                            [
                                {"key": key, "reason": reason}
                                for key, reason in zip(
                                    review_reply.undelivered,
                                    review_reply.undelivered_reasons,
                                )
                            ],
                        )
                        review_manager = self._memory_review_manager()
                        if review_manager is not None:
                            await review_manager.record_turn_for_review(
                                session_key=self._state.session_key,
                                turn_id=review_turn_id,
                                user_messages=user_messages,
                                assistant_text=review_reply.memory_text,
                                turns=frontdoor_turns_for_turn(
                                    getattr(self, "_frontdoor_turns", None),
                                    review_turn_id,
                                ),
                            )
                    except Exception:
                        await self._emit(
                            "message_delta",
                            channel="analysis",
                            kind="persistence_warning",
                            text="Memory review enqueue failed; turn history is still available in session transcript.",
                        )
                    tail_profiler.mark("record_turn_for_review")
                if getattr(self._loop, "memory_manager", None) is not None:
                    # 只在本轮真实发生内联 token 压缩时冲刷复核窗口。
                    # _frontdoor_history_shrink_reason 是“baseline 为何比上一轮短”的
                    # 粘滞解释，会跨轮残留，不能当作本轮压缩事件信号。
                    if bool(getattr(self, "_frontdoor_token_compression_applied_turn", False)):
                        self._schedule_memory_review_flush_after_compression()
                        tail_profiler.mark("memory_review_flush")
            final_turn_id = self._current_turn_id(user_input)
            # 同正常收尾：出站正文补齐表情轮那段正文，转录仍写 output 原文。
            outbound_text = str(output or "") if silent_reply else self._sticker_sheet_turn_text_prefix(
                str(output or ""), final_turn_id
            )
            await self._emit(
                "message_end",
                role="assistant",
                text=outbound_text,
                silent_reply=silent_reply,
                silent_reason=str(getattr(self, "_last_silent_reason", "") or ""),
                follow_up_interrupt=self._resolve_follow_up_interrupt(),
                heartbeat_internal=heartbeat_internal,
                heartbeat_reason=str((user_input.metadata or {}).get("heartbeat_reason") or "").strip(),
                source=internal_source or "user",
                turn_id=final_turn_id,
                usage=self._turn_usage_payload(final_turn_id),
                dispatched_task_ids=self._turn_dispatched_task_ids(),
            )
            tail_profiler.mark("emit_message_end")
            if internal_source is None:
                self.clear_paused_execution_context()
            await self._emit("turn_end", session_key=self._state.session_key, status="completed")
            await self._emit("agent_end", session_key=self._state.session_key, status="completed")
            await self._emit_state_snapshot()
            tail_profiler.mark("emit_terminal_events")
            tail_profiler.warn_if_slow()
            return RunResult(output="" if silent_reply else output, is_silent_reply=silent_reply, events=list(self._event_log), reasoning_only_reask_exhausted=self._resolve_reasoning_only_reask_exhausted())
        finally:
            if self._active_cancel_token is cancel_token:
                self._active_cancel_token = None
            self._active_turn_id = None
            self._clear_user_batch_context()
            self._loop.release_session_cancellation_token(self._state.session_key, cancel_token)

    async def prompt(
        self,
        message: str | UserInputMessage,
        *,
        persist_transcript: bool = True,
        live_context: dict[str, str] | None = None,
    ) -> RunResult:
        async with self._turn_lock:
            user_input = message if isinstance(message, UserInputMessage) else UserInputMessage(content=str(message))
            if self._internal_prompt_source(user_input) is None:
                self._configure_user_batch([user_input])
            return await self._prompt_locked(
                user_input,
                persist_transcript=persist_transcript,
                live_context=live_context,
            )

    async def prompt_heartbeat(
        self,
        message: str | UserInputMessage,
        *,
        on_injected: Callable[[InternalPromptInjectionResult], Awaitable[None]] | None = None,
        already_injected: bool = False,
    ) -> RunResult:
        """心跳回合的唯一入口：注入成功后才跑模型，失败不跑。

        `on_injected` 在同一把 turn lock 内、模型调用前执行；心跳服务在这里消费
        队列/源表。注入成功之后模型再失败，不会再回到注入点重试。
        """
        async with self._turn_lock:
            user_input = message if isinstance(message, UserInputMessage) else UserInputMessage(content=str(message))
            if self._internal_prompt_source(user_input) != "heartbeat":
                raise ValueError("prompt_heartbeat_requires_heartbeat_input")
            if not already_injected:
                result = await self._persist_internal_prompt_messages(
                    user_input=user_input,
                    internal_source="heartbeat",
                )
                if result is None or not (
                    result.event_bundle_added or result.event_bundle_already_present
                ):
                    raise InternalPromptInjectionError(
                        "heartbeat event bundle was not injected",
                        result=result,
                    )
                if on_injected is not None:
                    try:
                        await on_injected(result)
                    except Exception:
                        # 注入已经成功；回调（队列/源表消费）失败不能把事件束撤回。
                        logger.exception(
                            "heartbeat injection callback failed for {}",
                            self._state.session_key,
                        )
            return await self._prompt_locked(
                user_input,
                persist_transcript=True,
                internal_prompt_already_persisted=True,
                preserve_internal_event_bundle=True,
            )

    def _normalize_user_batch_inputs(
        self,
        messages: list[str | UserInputMessage],
    ) -> list[UserInputMessage]:
        normalized_inputs: list[UserInputMessage] = []
        for raw in list(messages or []):
            item = raw if isinstance(raw, UserInputMessage) else UserInputMessage(content=str(raw))
            if self._internal_prompt_source(item) is not None:
                raise ValueError("prompt_batch_user_messages_only")
            text = self._history_text(item.content)
            if not text.strip() and not item.attachments:
                continue
            normalized_inputs.append(item)
        return normalized_inputs

    def _assign_transcript_batch_without_activating(
        self,
        user_inputs: list[UserInputMessage],
        *,
        batch_id: str | None = None,
    ) -> list[UserInputMessage]:
        resolved_batch_id = str(batch_id or "").strip() or self._new_batch_id()
        prepared: list[UserInputMessage] = []
        for item in list(user_inputs or []):
            if not isinstance(item, UserInputMessage):
                continue
            metadata = dict(item.metadata or {})
            turn_id = str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip() or self._new_turn_id()
            metadata[_TRANSCRIPT_TURN_ID_KEY] = turn_id
            metadata[_TRANSCRIPT_BATCH_ID_KEY] = resolved_batch_id
            item.metadata = metadata
            prepared.append(item)
        return prepared

    @staticmethod
    def _user_input_turn_id(user_input: UserInputMessage | None) -> str:
        if not isinstance(user_input, UserInputMessage):
            return ""
        metadata = dict(user_input.metadata or {})
        return str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip()

    async def prompt_batch(
        self,
        messages: list[str | UserInputMessage],
        *,
        persist_transcript: bool = True,
        live_context: dict[str, str] | None = None,
    ) -> RunResult:
        normalized_inputs = self._normalize_user_batch_inputs(messages)
        if not normalized_inputs:
            raise ValueError("prompt_batch_requires_messages")
        combined_query_text = self._batch_query_text(normalized_inputs)
        last_input = normalized_inputs[-1]
        async with self._turn_lock:
            # 批次上下文是共享运行态：写它必须与回合同锁。锁外配置会让等锁的第二批
            # 在第一批还没收尾时就覆盖 `_active_user_batch_inputs`——第一批的恢复、
            # 转录升态和工具边界于是都按第二批判，两个回合互相踩。
            batch_id = self._new_batch_id()
            self._configure_user_batch(normalized_inputs, batch_id=batch_id)
            last_metadata = dict(last_input.metadata or {})
            if combined_query_text:
                last_metadata["web_ceo_batch_query_text"] = combined_query_text
                last_input.metadata = last_metadata
            return await self._prompt_locked(
                last_input,
                persist_transcript=persist_transcript,
                live_context=live_context,
            )

    async def queue_follow_up_batch(
        self,
        messages: list[str | UserInputMessage],
        *,
        persist_transcript: bool = True,
        after_turn: bool = False,
    ) -> list[UserInputMessage]:
        """把补充消息放进 durable 队列。

        ``after_turn=True`` 表示\"本轮结束后发送\"：条目只等当前轮自然收尾，不参与工具
        批次边界的跳界（``has_queued_follow_up_messages`` 不看它）。缺省是插话：当前轮
        在下一个工具批次结束时收尾，本条成为下一轮的第一条输入。两种形态共用同一个
        durable 队列与 drain 车道，因此浏览器刷新/切页不会改变投递结果。
        """
        normalized_inputs = self._normalize_user_batch_inputs(messages)
        if not normalized_inputs:
            return []
        self._capture_follow_up_transition_snapshot()
        queued_inputs = self._assign_transcript_batch_without_activating(normalized_inputs)
        if after_turn:
            for item in queued_inputs:
                metadata = dict(item.metadata or {})
                metadata[QUEUED_FOLLOW_UP_AFTER_TURN_KEY] = True
                item.metadata = metadata
        self._state.queued_follow_up_messages.extend(queued_inputs)
        if persist_transcript:
            await self._persist_pending_user_messages(user_inputs=queued_inputs)
        return list(queued_inputs)

    def withdraw_queued_follow_up(self, turn_id: str) -> bool:
        """把一条还没被任何回合接走的补充消息从队列里撤回，返回是否撤到。

        内存队列与转录里的 pending 行必须一起删：只删内存，重启时
        ``_rehydrate_queued_follow_ups`` 会照原样把它接回来；只删转录，本回合结束时
        drain 仍会把内存里那条发出去。队列里没有这个 turn_id 就返回失败——那说明它
        已被 take/drain 接走，删它等于删一条已经回答过的用户消息。
        """
        key = str(self._state.session_key or "").strip()
        target = str(turn_id or "").strip()
        if not key or not target:
            return False
        queued = list(self._state.queued_follow_up_messages or [])
        kept = [item for item in queued if self._user_input_turn_id(item) != target]
        if len(kept) == len(queued):
            return False
        self._state.queued_follow_up_messages[:] = kept
        try:
            persisted_session = self._loop.sessions.get_or_create(key)
        except Exception:
            logger.debug("queued follow-up withdraw transcript step skipped for {}", key)
            return True
        rows = getattr(persisted_session, "messages", None)
        if not isinstance(rows, list):
            return True
        remaining = [
            row
            for row in rows
            if not (
                isinstance(row, dict)
                and str(row.get("role") or "").strip().lower() == "user"
                and str((row.get("metadata") or {}).get(_TRANSCRIPT_STATE_KEY) or "").strip().lower()
                == _TRANSCRIPT_STATE_PENDING
                and str((row.get("metadata") or {}).get(_TRANSCRIPT_TURN_ID_KEY) or "").strip() == target
            )
        ]
        if len(remaining) == len(rows):
            return True
        from g3ku.runtime.web_ceo_history_edit import _recompute_session_counters

        persisted_session.messages = remaining
        _recompute_session_counters(persisted_session, remaining)
        persisted_session.updated_at = datetime.now()
        try:
            self._loop.sessions.save(persisted_session)
        except Exception:
            logger.debug("queued follow-up withdraw save failed for {}", key)
        return True

    def has_queued_follow_up_messages(self) -> bool:
        """本轮工具批次结束后有没有必须立刻跳界的补充消息（插话）。

        这是跳界的唯一判据：有插话 ⇒ 当前轮在工具批次结束后就地收尾，补充消息作为
        下一轮的输入发出。它只看不取，取走仍由 `_run_user_turn` 的 drain 车道负责。
        ``after_turn`` 条目（本轮结束后发送）不在这里返回 True——它们等的就是这一轮
        自然跑完，不能被工具边界提前截停。
        """
        return any(
            isinstance(item, UserInputMessage)
            and not bool((item.metadata or {}).get(QUEUED_FOLLOW_UP_AFTER_TURN_KEY))
            for item in list(self._state.queued_follow_up_messages or [])
        )

    def discard_follow_up_transition_snapshot(self) -> None:
        """被打断的那一轮自己会收尾成行，不再需要为它补一条过渡占位行。

        占位行是给"同轮内插话"准备的：那种形态下这一段永远不会有自己的回合行。工具边界
        收尾后这一轮有正经的收尾行与轨道，快照再落一份就是同一段正文两份。
        """
        self._follow_up_transition_snapshot = None

    def has_any_queued_follow_up_messages(self) -> bool:
        """队列里有没有任何待接走条目（插话与 after_turn 都算）。

        「本轮结束」的边界——手动暂停、关机——用它判断要不要请求接棒；工具批次边界的
        跳界判据仍是 ``has_queued_follow_up_messages``，只认插话条目。
        """
        return any(
            isinstance(item, UserInputMessage)
            for item in list(self._state.queued_follow_up_messages or [])
        )

    def drain_queued_follow_up_messages(self) -> list[UserInputMessage]:
        queued_inputs = [
            item
            for item in list(self._state.queued_follow_up_messages or [])
            if isinstance(item, UserInputMessage)
        ]
        self._state.queued_follow_up_messages.clear()
        return queued_inputs

    @classmethod
    def _answered_turn_ids_from_rows(
        cls,
        rows: Any,
        *,
        excluded_sources: tuple[str, ...] = (_TRANSCRIPT_ERROR_REPLY_SOURCE,),
    ) -> set[str]:
        normalized_excluded = {
            str(source or "").strip().lower() for source in excluded_sources if source
        }
        answered_turn_ids: set[str] = set()
        for row in list(rows or []):
            if not isinstance(row, dict) or str(row.get("role") or "").strip().lower() != "assistant":
                continue
            row_metadata = row.get("metadata")
            row_source = (
                str(row_metadata.get("source") or "").strip().lower()
                if isinstance(row_metadata, dict)
                else ""
            )
            if row_source in normalized_excluded:
                # 错误回复只证明"这一轮跑坏了"，暂停归档也不是对用户的回答。
                continue
            turn_id = str(
                row.get("turn_id")
                or ((row.get("metadata") or {}).get(_TRANSCRIPT_TURN_ID_KEY))
                or ""
            ).strip()
            if turn_id:
                answered_turn_ids.add(turn_id)
        return answered_turn_ids

    @classmethod
    def _turn_has_answered_assistant_row(
        cls,
        rows: Any,
        turn_id: str,
        *,
        excluded_sources: tuple[str, ...] = (_TRANSCRIPT_ERROR_REPLY_SOURCE,),
    ) -> bool:
        normalized_turn_id = str(turn_id or "").strip()
        return bool(normalized_turn_id) and normalized_turn_id in cls._answered_turn_ids_from_rows(
            rows,
            excluded_sources=excluded_sources,
        )

    @classmethod
    def _runtime_error_reply_turn_ids(cls, rows: Any) -> set[str]:
        """带错误回复行的 turn_id。

        这类回合已经实际跑过：用户消息进了失败的请求体，错误行也落了盘。旧契约让
        用户行继续停在 pending（队列的 durable 记录），新契约把它当失败终态收口，
        否则升级前的遗留行会被 `_rehydrate_queued_follow_ups` 重新接回并重投。
        """
        turn_ids: set[str] = set()
        for row in list(rows or []):
            if not isinstance(row, dict) or str(row.get("role") or "").strip().lower() != "assistant":
                continue
            metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            if str(metadata.get("source") or "").strip().lower() != _TRANSCRIPT_ERROR_REPLY_SOURCE:
                continue
            if metadata.get("history_visible") is False or metadata.get("prompt_visible") is False:
                continue
            turn_id = str(row.get("turn_id") or metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip()
            if turn_id:
                turn_ids.add(turn_id)
        return turn_ids

    @staticmethod
    def _iso_epoch(value: Any) -> float | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    @classmethod
    def _latest_iso_timestamp(cls, *values: Any) -> str:
        best_value = ""
        best_epoch: float | None = None
        for value in values:
            text = str(value or "").strip()
            if not text:
                continue
            epoch = cls._iso_epoch(text)
            if epoch is None:
                if not best_value:
                    best_value = text
                continue
            if best_epoch is None or epoch > best_epoch:
                best_epoch = epoch
                best_value = text
        return best_value

    def _mark_transcript_user_state(
        self,
        persisted_session: Any,
        *,
        turn_id: str,
        state: str,
        persist: bool = True,
    ) -> bool:
        index = self._find_transcript_user_index(persisted_session, turn_id=turn_id)
        if index is None:
            return False
        rows = getattr(persisted_session, "messages", None)
        if not isinstance(rows, list) or index >= len(rows):
            return False
        row = rows[index]
        if not isinstance(row, dict):
            return False
        current_state = self._message_transcript_state(row).strip().lower()
        normalized_state = str(state or "").strip().lower()
        if current_state == normalized_state:
            return True
        updated = dict(row)
        metadata = dict(row.get("metadata") or {})
        metadata[_TRANSCRIPT_STATE_KEY] = normalized_state
        updated["metadata"] = metadata
        rows[index] = updated
        if hasattr(persisted_session, "updated_at"):
            persisted_session.updated_at = datetime.now()
        if persist:
            try:
                self._loop.sessions.save(persisted_session)
            except Exception:
                logger.debug(
                    "interrupted turn user row state save skipped for {}",
                    self._state.session_key,
                )
        return True

    def _complete_interrupted_user_messages(
        self,
        persisted_session: Any,
        *,
        turn_id: str = "",
        persist: bool = True,
    ) -> int:
        target_turn_id = str(turn_id or "").strip()
        recovery = getattr(self, "_interrupted_turn_recovery", None)
        if not target_turn_id and isinstance(recovery, dict):
            target_turn_id = str(recovery.get("turn_id") or "").strip()
        if not target_turn_id:
            return 0
        completed = self._mark_transcript_user_state(
            persisted_session,
            turn_id=target_turn_id,
            state=_TRANSCRIPT_STATE_COMPLETED,
            persist=persist,
        )
        if completed and isinstance(recovery, dict):
            if str(recovery.get("turn_id") or "").strip() == target_turn_id:
                self._interrupted_turn_recovery = None
        return 1 if completed else 0

    def _set_interrupted_turn_recovery(
        self,
        row: dict[str, Any],
        *,
        last_activity_at: str,
    ) -> None:
        turn_id = self._message_turn_id(row)
        if not turn_id:
            return
        self._interrupted_turn_recovery = {
            "turn_id": turn_id,
            "last_activity_at": str(last_activity_at or row.get("timestamp") or ""),
            "detected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "user_message": str(row.get("content") or ""),
        }

    def _latest_unanswered_interrupted_user_row(
        self,
        persisted_session: Any,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if not isinstance(row, dict) or str(row.get("role") or "").strip().lower() != "user":
                continue
            if self._message_transcript_state(row).strip().lower() != _TRANSCRIPT_STATE_INTERRUPTED:
                continue
            turn_id = self._message_turn_id(row)
            if not turn_id:
                continue
            if self._turn_has_answered_assistant_row(
                rows,
                turn_id,
                excluded_sources=(
                    _TRANSCRIPT_ERROR_REPLY_SOURCE,
                    _TRANSCRIPT_PAUSED_ARCHIVE_SOURCE,
                ),
            ):
                self._mark_transcript_user_state(
                    persisted_session,
                    turn_id=turn_id,
                    state=_TRANSCRIPT_STATE_COMPLETED,
                )
                continue
            return row
        return None

    def _recover_interrupted_primary_turn(self) -> None:
        """把崩溃时正在跑的主输入标成 interrupted，而不是接回排队队列。"""
        session_key = str(self._state.session_key or "").strip()
        if not session_key or getattr(self._loop, "sessions", None) is None:
            return
        try:
            from g3ku.runtime.web_ceo_sessions import (
                read_inflight_turn_snapshot,
                read_paused_execution_context,
            )
        except Exception:
            return
        # 手动暂停与优雅停机已有自己的续跑车道；这里只认异常退出留下的 inflight sidecar。
        try:
            if read_paused_execution_context(session_key) is not None:
                return
            snapshot = read_inflight_turn_snapshot(session_key)
        except Exception:
            return
        try:
            persisted_session = self._loop.sessions.get_or_create(session_key)
            rows = list(getattr(persisted_session, "messages", None) or [])
        except Exception:
            logger.debug("interrupted turn recovery skipped for {}", session_key)
            return
        # 上一次启动已经标过 interrupted、但事件尚未走完的行：没有 sidecar 也要继续唤醒。
        latest_interrupted_row = self._latest_unanswered_interrupted_user_row(
            persisted_session,
            rows,
        )
        if not isinstance(snapshot, dict) or not snapshot:
            if latest_interrupted_row is not None:
                self._set_interrupted_turn_recovery(latest_interrupted_row, last_activity_at="")
            return
        if str(snapshot.get("status") or "").strip().lower() == _TRANSCRIPT_STATE_PAUSED:
            return
        turn_id = str(snapshot.get("turn_id") or "").strip()
        if not turn_id:
            if latest_interrupted_row is not None:
                self._set_interrupted_turn_recovery(latest_interrupted_row, last_activity_at="")
            return
        if self._turn_has_answered_assistant_row(
            rows,
            turn_id,
            excluded_sources=(
                _TRANSCRIPT_ERROR_REPLY_SOURCE,
                _TRANSCRIPT_PAUSED_ARCHIVE_SOURCE,
            ),
        ):
            self._mark_transcript_user_state(
                persisted_session,
                turn_id=turn_id,
                state=_TRANSCRIPT_STATE_COMPLETED,
            )
            self._interrupted_turn_recovery = None
            return
        index = self._find_transcript_user_index(persisted_session, turn_id=turn_id)
        row = rows[index] if index is not None and index < len(rows) else None
        if not isinstance(row, dict):
            row = latest_interrupted_row
        if not isinstance(row, dict):
            return
        state = self._message_transcript_state(row).strip().lower()
        if state not in {_TRANSCRIPT_STATE_PENDING, _TRANSCRIPT_STATE_INTERRUPTED}:
            if latest_interrupted_row is not None:
                self._set_interrupted_turn_recovery(latest_interrupted_row, last_activity_at="")
            return
        if state == _TRANSCRIPT_STATE_PENDING:
            self._mark_transcript_user_state(
                persisted_session,
                turn_id=turn_id or self._message_turn_id(row),
                state=_TRANSCRIPT_STATE_INTERRUPTED,
            )
        snapshot_activity = (
            snapshot.get("persisted_at")
            if self._message_turn_id(row) == turn_id
            else ""
        )
        last_activity_at = self._latest_iso_timestamp(
            snapshot_activity,
            row.get("timestamp"),
            rows[-1].get("timestamp") if rows and isinstance(rows[-1], dict) else "",
        )
        self._set_interrupted_turn_recovery(row, last_activity_at=last_activity_at)

    def interrupted_turn_recovery_state(self) -> dict[str, Any] | None:
        state = getattr(self, "_interrupted_turn_recovery", None)
        return dict(state) if isinstance(state, dict) else None

    def _rehydrate_queued_follow_ups(self) -> int:
        """把转录里仍是 pending 的用户条目接回内存队列，返回接回的条数。

        队列的 durable 那一半本来就在盘上：`queue_follow_up_batch` 入队时写一条
        `_transcript_state=pending` 的用户行，回合真跑起来后 `_persist_turn_transcript`
        按同一个 turn_id 把它升成 completed。缺的只有读它的人——此前
        `_TRANSCRIPT_STATE_PENDING` 全仓零读者，所以重启后队列归零，那条消息停在转录里
        显示成"已发送"，却再也不会被回答。

        已经有助手行的 turn 不接回：那一轮已经答过，只是崩在状态翻转之前，重发就是重复回答。

        带 `runtime_error` 助手行的 pending 行是旧契约留下的失败回合：用户消息已经在失败
        请求的请求体里，接回重投就是同一句话问两遍。这里把它落 `failed` 终态并跳过，
        升级前的遗留数据也按新契约收口。"""
        session_key = str(self._state.session_key or "").strip()
        if not session_key or getattr(self._loop, "sessions", None) is None:
            return 0
        if list(self._state.queued_follow_up_messages or []):
            return 0
        try:
            persisted_session = self._loop.sessions.get_or_create(session_key)
            rows = list(getattr(persisted_session, "messages", None) or [])
        except Exception:
            logger.debug("queued follow-up rehydrate skipped for {}", session_key)
            return 0
        answered_turn_ids = self._answered_turn_ids_from_rows(rows)
        failed_turn_ids = self._runtime_error_reply_turn_ids(rows)
        # 本轮自己的批次不能接回：它已经被 `_run_user_turn` 的 drain 接走，转录行要等
        # 本轮答完才升 completed，这期间按 pending 接回会让本轮误以为还有一条补充，
        # 在第一批工具结束后静默收尾，同一句话再被下一轮问一遍。
        active_turn_ids = {
            str((getattr(item, "metadata", None) or {}).get(_TRANSCRIPT_TURN_ID_KEY) or "").strip()
            for item in (getattr(self, "_active_user_batch_inputs", None) or [])
            if isinstance(item, UserInputMessage)
        }
        restored: list[UserInputMessage] = []
        settled_failed = 0
        for row in rows:
            if not isinstance(row, dict) or str(row.get("role") or "") != "user":
                continue
            metadata = dict(row.get("metadata") or {})
            if str(metadata.get(_TRANSCRIPT_STATE_KEY) or "").strip().lower() != _TRANSCRIPT_STATE_PENDING:
                continue
            turn_id = str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip()
            if turn_id and turn_id in active_turn_ids:
                continue
            if turn_id and turn_id in failed_turn_ids:
                if self._mark_transcript_user_state(
                    persisted_session,
                    turn_id=turn_id,
                    state=_TRANSCRIPT_STATE_FAILED,
                    persist=False,
                ):
                    settled_failed += 1
                continue
            if turn_id and turn_id in answered_turn_ids:
                continue
            content = str(row.get("content") or "")
            attachments = list(row.get("attachments") or [])
            if not content.strip() and not attachments:
                continue
            restored.append(
                UserInputMessage(
                    content=content,
                    attachments=attachments,
                    metadata=metadata,
                    # 接回的是 durable 行：送达时间沿用行上的原始时间。丢掉它会让 inflight
                    # 快照把很久以前排队的消息报成刚发送，前端也就无法按时间落位气泡。
                    timestamp=str(row.get("timestamp") or "").strip() or None,
                )
            )
        if settled_failed:
            try:
                self._loop.sessions.save(persisted_session)
            except Exception:
                logger.debug("failed user row settlement save skipped for {}", session_key)
            logger.info(
                "Settled {} legacy failed user message(s) during rehydrate for {}",
                settled_failed,
                session_key,
            )
        if restored:
            self._state.queued_follow_up_messages.extend(restored)
            # 重启后"突然回答一条旧消息"必须有迹可循：运营看到的是这一行，而不是
            # 转录里一条一直停在 pending 的静默消息。
            logger.info(
                "Rehydrated {} queued follow-up message(s) for {}",
                len(restored),
                session_key,
            )
        return len(restored)

    def hold_queued_follow_ups_after_compression_failure(self) -> None:
        """压缩失败后保持停手：自动排水（收尾 / WS 重连）不得从这里起回合。"""
        setattr(self, QUEUED_FOLLOW_UP_COMPRESSION_FAILURE_HOLD_ATTR, True)

    def release_queued_follow_ups_after_compression_failure(self) -> None:
        """下一个可见用户回合或新一轮压缩解除失败保持。"""
        setattr(self, QUEUED_FOLLOW_UP_COMPRESSION_FAILURE_HOLD_ATTR, False)

    def _queued_follow_up_dispatch_blocker(self, *, source: str = "") -> str:
        """空闲排水此刻为什么不能起回合。空串=可以。

        顺序即优先级：运行中/压缩/锁被持有 → 压缩失败保持 → 审批 → 手动暂停。
        手动暂停的判据要留到下一次可见回合：`pause(manual=True)` 收尾会把
        `_state.paused` 清回 false，只靠状态位判不出来；`_last_stop_reason`
        由下一个可见回合在 `_prompt_locked` 开头复位。
        手动暂停那两档只挡"回到空闲"的自动接棒，不挡暂停自己那一次
        （source=QUEUED_FOLLOW_UP_MANUAL_PAUSE_SOURCE）：操作员点暂停之前用插话交给
        运行时的条目，等的就是本轮结束，而 `pause` 已经通过 `cancel_session_tasks`
        停掉了 WS 回合链，链尾那次 drain 不会再跑。放行它，暂停才是这一轮真正的结束；
        不放行，那条消息在服务端与浏览器两侧都没有归属，只会一直挂在输入区上方。
        """
        hold = self.frontdoor_inbound_hold()
        if hold:
            return f"held:{hold}"
        if getattr(self, QUEUED_FOLLOW_UP_COMPRESSION_FAILURE_HOLD_ATTR, False):
            return "held:compression_failed"
        if list(self._state.pending_interrupts or []):
            return "tool_approval_pending"
        if str(source or "").strip() == QUEUED_FOLLOW_UP_MANUAL_PAUSE_SOURCE:
            return ""
        if bool(getattr(self._state, "paused", False)) or str(
            getattr(self._state, "status", "") or ""
        ).strip().lower() == "paused":
            return "paused"
        if str(getattr(self, "_last_stop_reason", "") or "").strip() == "user_pause":
            return "paused"
        return ""

    async def dispatch_queued_follow_ups_if_idle(self, *, source: str = "") -> dict[str, Any]:
        """会话回到空闲时把排队中的消息发出去。返回派发读数。

        排水通道本来只有两条，且都长在请求处理里：WS 的回合链
        （api/websocket_ceo `_run_user_turn`）和 external 的 `_drain_queued_follow_ups`。
        于是"没有客户端在等回包"的场合——手动压缩刚结束、浏览器刷新过、进程重启过——
        排队的消息会一直躺在队列里。这里补第三条通道：谁让会话变空闲，谁在自己的收尾调用它。

        一次调用会连续接走多批：正常收尾后复查队列，期间新到的消息立刻成为下一批；
        一批失败、被暂停/审批/压缩挡住就停手，不把失败批次当热重试。手动暂停那档只挡
        自动接棒：`source=QUEUED_FOLLOW_UP_MANUAL_PAUSE_SOURCE`（操作员按下暂停后由
        web 车道请求的那一次）放行，让已经交给运行时的插话条目接着成为新一轮的输入。

        出站沿用渠道自己那条路：`make_session_event_relay` 只要 session_key 和 turn_id
        就能把 reply.final 发到该会话的 hub，QQ 桥的 SSE pump 照收（cron 就是这个形状）。
        web 会话不需要额外投递：WS 的订阅是 socket 级而非按消息的，转录与会话摘要负责重连。
        外部会话还会在 `ExternalTurnService` 里登记这次批次，状态/暂停接口按同一个
        turn_id 找得到它。

        异常路径按条目在转录里的真实状态结算：仍是 pending（或没有 durable 行）的
        条目回到队首，`completed`/`failed`/`paused`/`interrupted` 保留终态不重投。
        取消同样不重投：整批已经交给本回合，暂停/中断交给既有恢复路径。"""
        session_key = str(self._state.session_key or "").strip()
        counters = {
            "queued": 0,
            "started": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "restored": 0,
        }
        turn_ids: list[str] = []
        output = ""
        while True:
            blocker = self._queued_follow_up_dispatch_blocker(source=source)
            if blocker:
                return self._queued_follow_up_dispatch_result(
                    counters,
                    reason=blocker,
                    source=source,
                    turn_ids=turn_ids,
                    output=output,
                )
            queued = self.drain_queued_follow_up_messages()
            if not queued:
                return self._queued_follow_up_dispatch_result(
                    counters,
                    reason="" if counters["started"] else "empty",
                    source=source,
                    turn_ids=turn_ids,
                    output=output,
                )
            # 队列被接走这一刻广播一次 state：候选条来自 state 帧的整表替换，
            # 只在回合收尾才推会让条目在整段回合里挂着可点，而服务端早已不持有它。
            await self._emit_queued_follow_up_state_snapshot(
                on_cancel=lambda: self._restore_queued_follow_ups_front(queued)
            )

            turn_id = self._user_input_turn_id(queued[-1]) or uuid.uuid4().hex
            counters["queued"] += len(queued)
            unsubscribe: Callable[[], Any] | None = None
            hub: Any = None
            external_service: Any = None
            try:
                from g3ku.runtime.external_events import (
                    get_session_event_hub,
                    make_session_event_relay,
                )

                # 排队补发的回复同样要有兜底：这条车道没有 HTTP 提交方，external_key 只能
                # 从注册表取（取不到就是孤儿转录，只走内存投递）。
                route_key = ""
                try:
                    from g3ku.runtime.external_sessions import get_external_session_registry

                    entry = get_external_session_registry().get_by_session_key(session_key)
                    route_key = str(getattr(entry, "external_key", "") or "")
                except Exception:
                    route_key = ""
                relay = make_session_event_relay(
                    session_key, turn_id=turn_id, external_key=route_key
                )
                unsubscribe = self.subscribe(relay)
                hub = get_session_event_hub(session_key)
                hub.publish("turn.started", turn_id=turn_id)
            except Exception:
                logger.debug("queued follow-up relay unavailable for {}", session_key)
            external_service = self._register_queued_follow_up_external_turn(
                turn_id,
                source=source,
            )
            counters["started"] += 1

            try:
                try:
                    result = await self.prompt_batch(queued)
                finally:
                    # 订阅必须随这次派发结束：留在 self._listeners 里会让之后每一个回合的
                    # 事件继续往这个已终局的 turn_id 上灌。
                    if callable(unsubscribe):
                        try:
                            unsubscribe()
                        except Exception:
                            logger.debug(
                                "queued follow-up relay unsubscribe failed for {}",
                                session_key,
                            )
            except asyncio.CancelledError:
                # 取消不重投：整批已经交给本回合；暂停/中断的输入由既有恢复路径接手。
                # 每个 started 仍必须有一个终态，否则渠道 pump 会把这次派发当成悬挂回合。
                counters["cancelled"] += 1
                self._publish_queued_follow_up_terminal(hub, turn_id, status="cancelled")
                self._settle_queued_follow_up_external_turn(
                    external_service, turn_id, status="cancelled"
                )
                logger.info(
                    "Queued follow-up dispatch cancelled for {} ({} message(s)); "
                    "claimed batch left to the existing recovery lane",
                    session_key,
                    len(queued),
                )
                raise
            except Exception as exc:
                restored = self._restore_unclaimed_queued_follow_ups(queued)
                counters["restored"] += len(restored)
                counters["failed"] += 1
                self._publish_queued_follow_up_terminal(hub, turn_id, status="failed")
                self._settle_queued_follow_up_external_turn(
                    external_service, turn_id, status="failed"
                )
                if restored:
                    # 失败回合自己的 state 帧发生在回挂之前；回挂后要再推一帧，
                    # 否则候选条要等下一次无关事件才重新出现。
                    await self._emit_queued_follow_up_state_snapshot()
                logger.warning(
                    "Queued follow-up dispatch failed for {} ({} of {} message(s) restored): {}",
                    session_key,
                    len(restored),
                    len(queued),
                    exc,
                )
                return self._queued_follow_up_dispatch_result(
                    counters,
                    reason="dispatch_failed",
                    source=source,
                    turn_ids=turn_ids,
                    output=output,
                )

            counters["completed"] += len(queued)
            turn_ids.append(turn_id)
            output = str(getattr(result, "output", "") or "")
            self._publish_queued_follow_up_terminal(hub, turn_id, status="completed")
            self._settle_queued_follow_up_external_turn(
                external_service, turn_id, status="completed"
            )
            logger.info(
                "Dispatched {} queued follow-up message(s) for {} ({})",
                len(queued),
                session_key,
                source or "idle",
            )
            # 正常收尾后回到循环顶部复查：期间新入队的消息成为下一批。
            # 下一批不等待任何请求方，因此这里没有额外 await 窗口。

    async def _emit_queued_follow_up_state_snapshot(
        self,
        *,
        on_cancel: Callable[[], Any] | None = None,
    ) -> None:
        emit_state = getattr(self, "_emit_state_snapshot", None)
        if not callable(emit_state):
            return
        try:
            await emit_state()
        except asyncio.CancelledError:
            # 还没发 turn.started 就被取消：整批算未认领，按原 ID 回到队首。
            if callable(on_cancel):
                on_cancel()
            raise
        except Exception:
            logger.debug(
                "queued follow-up state snapshot skipped for {}",
                self._state.session_key,
            )

    @staticmethod
    def _queued_follow_up_dispatch_result(
        counters: dict[str, int],
        *,
        reason: str,
        source: str,
        turn_ids: list[str],
        output: str,
    ) -> dict[str, Any]:
        return {
            "dispatched": int(counters.get("completed") or 0),
            "reason": reason,
            "source": source,
            "turn_id": turn_ids[-1] if turn_ids else "",
            "turn_ids": list(turn_ids),
            "output": output,
            "queued": int(counters.get("queued") or 0),
            "started": int(counters.get("started") or 0),
            "completed": int(counters.get("completed") or 0),
            "failed": int(counters.get("failed") or 0),
            "cancelled": int(counters.get("cancelled") or 0),
            "restored": int(counters.get("restored") or 0),
            "batches": int(counters.get("started") or 0),
        }

    def _restore_unclaimed_queued_follow_ups(
        self,
        queued: list[UserInputMessage],
    ) -> list[UserInputMessage]:
        """失败后只把从未被本回合接走的条目放回队首。

        判据读转录真实状态，不读入队时复制的 metadata：真实错误路径已经把本批
        用户行落 `failed`（`_settle_unanswered_user_inputs`），把它们再排一次就是
        同一句话问两遍；暂停/中断行属于既有恢复路径，也不能当新输入重跑副作用。
        没有 durable 行（或没有 turn_id）的条目按未认领处理，宁可恢复一次也不吞消息。
        """
        states = self._queued_follow_up_transcript_states()
        restored: list[UserInputMessage] = []
        for item in list(queued or []):
            if not isinstance(item, UserInputMessage):
                continue
            turn_id = self._user_input_turn_id(item)
            state = str(states.get(turn_id) or "").strip().lower() if turn_id else ""
            if state and state != _TRANSCRIPT_STATE_PENDING:
                continue
            restored.append(item)
        self._restore_queued_follow_ups_front(restored)
        return restored

    def _queued_follow_up_transcript_states(self) -> dict[str, str]:
        session_key = str(self._state.session_key or "").strip()
        if not session_key or getattr(self._loop, "sessions", None) is None:
            return {}
        try:
            persisted_session = self._loop.sessions.get_or_create(session_key)
            rows = list(getattr(persisted_session, "messages", None) or [])
        except Exception:
            return {}
        states: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict) or str(row.get("role") or "").strip().lower() != "user":
                continue
            metadata = row.get("metadata")
            if not isinstance(metadata, dict):
                continue
            turn_id = str(metadata.get(_TRANSCRIPT_TURN_ID_KEY) or "").strip()
            if turn_id:
                states[turn_id] = self._message_transcript_state(row).strip().lower()
        return states

    def _register_queued_follow_up_external_turn(self, turn_id: str, *, source: str) -> Any | None:
        """外部会话的排队批次也进回合登记，状态/暂停接口才能按 turn_id 找到它。"""
        session_key = str(self._state.session_key or "").strip()
        if not session_key.startswith("ext:"):
            return None
        try:
            from g3ku.runtime.api.external_turns import get_external_turn_service
            from g3ku.runtime.external_sessions import get_external_session_registry

            entry = get_external_session_registry().get_by_session_key(session_key)
            if entry is None:
                return None
            service = get_external_turn_service()
            service.register_queued_batch_turn(
                turn_id=turn_id,
                session_key=session_key,
                bridge_id=str(getattr(entry, "bridge_id", "") or ""),
                external_key=str(getattr(entry, "external_key", "") or ""),
                source=source,
            )
            return service
        except Exception:
            logger.debug(
                "queued follow-up external turn registration skipped for {}", session_key
            )
            return None

    @staticmethod
    def _settle_queued_follow_up_external_turn(
        service: Any,
        turn_id: str,
        *,
        status: str,
    ) -> None:
        if service is None:
            return
        try:
            service.settle_queued_batch_turn(turn_id, status=status)
        except Exception:
            logger.debug("queued follow-up external turn settlement skipped for {}", turn_id)

    def _restore_queued_follow_ups_front(self, queued: list[UserInputMessage]) -> None:
        restored = [
            item
            for item in list(queued or [])
            if isinstance(item, UserInputMessage)
        ]
        if not restored:
            return
        remaining = list(self._state.queued_follow_up_messages or [])
        self._state.queued_follow_up_messages[:] = [*restored, *remaining]

    @staticmethod
    def _publish_queued_follow_up_terminal(
        hub: Any,
        turn_id: str,
        *,
        status: str,
    ) -> None:
        """渠道契约：每个回合恰好一个终局事件，派发出去的回合也不能只发 started。"""
        if hub is None:
            return
        try:
            if status == "failed":
                hub.publish("turn.failed", turn_id=turn_id)
            elif status == "cancelled":
                hub.publish("turn.completed", turn_id=turn_id, cancelled=True)
            else:
                hub.publish("turn.completed", turn_id=turn_id)
        except Exception:
            return

    def queued_follow_up_dispatch_pending(self) -> bool:
        task = getattr(self, "_queued_follow_up_dispatch_task", None)
        return isinstance(task, asyncio.Task) and not task.done()

    def request_queued_follow_up_dispatch(self, *, source: str = "") -> asyncio.Task[Any] | None:
        """请本会话的接棒任务去排水；已有在跑的任务就只记一次来源。

        单实例的原因：唤醒、cron、重连、压缩收尾可能在同一个空闲窗口各触发一次，
        每次各起一个任务会叠加模型轮次（后到的那个还会在别人持有批次时等锁）。
        执行时再问 hold 与队列，所以这里不预先掏空队列。

        任务登记在 `_active_tasks` 的会话键下，pause/cancel/shutdown 已有的
        `cancel_session_tasks` 因此能停掉它，不需要另建停止通道。
        """
        existing = getattr(self, "_queued_follow_up_dispatch_task", None)
        if isinstance(existing, asyncio.Task) and not existing.done():
            if source:
                self._queued_follow_up_dispatch_sources.add(source)
            return existing
        task = asyncio.create_task(self._run_queued_follow_up_dispatch(source=source))
        self._queued_follow_up_dispatch_task = task
        self._queued_follow_up_dispatch_sources = {source} if source else set()
        register = getattr(self._loop, "_register_active_task", None)
        if callable(register):
            register(self._state.session_key, task)
        task.add_done_callback(self._clear_queued_follow_up_dispatch_task)
        return task

    async def _run_queued_follow_up_dispatch(self, *, source: str) -> None:
        try:
            await self.dispatch_queued_follow_ups_if_idle(source=source)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Queued follow-up handoff failed for {}", self._state.session_key
            )

    def _clear_queued_follow_up_dispatch_task(self, task: asyncio.Task[Any]) -> None:
        if getattr(self, "_queued_follow_up_dispatch_task", None) is task:
            self._queued_follow_up_dispatch_task = None
            self._queued_follow_up_dispatch_sources = set()
        if not task.cancelled():
            try:
                task.exception()
            except Exception:
                pass

    async def continue_(self, *, live_context: dict[str, str] | None = None) -> RunResult:
        return await self.prompt(self._last_prompt, live_context=live_context)

    def steer(self, message: str | UserInputMessage) -> None:
        content = message.content if isinstance(message, UserInputMessage) else str(message)
        self._state.queued_steering_messages.append(UserInputMessage(content=content))

    def follow_up(self, message: str | UserInputMessage) -> None:
        content = message.content if isinstance(message, UserInputMessage) else str(message)
        self._state.queued_follow_up_messages.append(UserInputMessage(content=content))

    async def pause(self, *, manual: bool = False) -> None:
        self._frontdoor_model_retry_status = None
        self._state.paused = True
        self._state.is_running = False
        self._state.status = "paused"
        # 暂停正好落在自动压缩途中：区分线要停在「压缩已暂停」而不是无声消失，否则会
        # 留下一段既没有摘要也没有标记的历史。手动压缩走自己的收尾，不重复落线。
        pausing_active_compression = (
            manual and getattr(self, "_active_frontdoor_compression_generation", None) is not None
        )
        if pausing_active_compression:
            # 必须在取暂停快照之前先收掉进行中状态：快照会连同这一行的 `compression` 一起
            # 归档进转录，那份「还在压」是冻住的历史，之后谁也不会再来收这条线。
            self._compression_state = {}
        paused_snapshot = (
            self._build_execution_context_snapshot(allow_manual_pause=True, status_override="paused")
            if manual
            else None
        )
        # ack 必须带上这一轮的 turn_id：手动暂停没有 ceo.reply.final，前端只能靠这条
        # 确认帧把「已暂停」气泡和用户行认领到正确的回合上。缺了它，前端只能拿缓存里
        # 那条本地在飞帧（没有 turn_id）去猜，于是刚暂停那一回合的编辑/Fork 门槛永远
        # 落不到行上，只能刷新重取快照。
        paused_turn_id = str((paused_snapshot or {}).get("turn_id") or self._active_turn_id or "").strip()
        if manual:
            self._set_paused_execution_context(paused_snapshot)
        await self._emit_safe_stop_notice("pause")
        self._cancel_active_frontdoor_compression_generation()
        if self._active_cancel_token is not None:
            self._active_cancel_token.cancel(reason="用户已请求暂停，正在安全停止...")
        await self._loop.cancel_session_tasks(self._state.session_key)
        self._state.pending_tool_calls.clear()
        self._pending_tool_call_names.clear()
        self._pending_tool_name_calls.clear()
        self._pending_tool_call_details.clear()
        self._state.pending_interrupts = []
        self._preserved_inflight_turn = None
        if manual:
            await self._persist_manual_pause_user_messages()
            await self._archive_paused_execution_context_for_ui_history()
            self._state.paused = False
            self._state.status = "completed"
            self._last_stop_reason = "user_pause"
            self._sync_completed_continuity_snapshot(source_reason="manual_stop")
            self.clear_paused_execution_context()
            if pausing_active_compression:
                # 线跟着刚归档的那一回合落：turn_id 取自同一份暂停快照，也就是转录里
                # `manual_pause_archive` 那行用的同一个 id。
                compression_turn_id = str((paused_snapshot or {}).get("turn_id") or "").strip()
                await self.emit_context_compression_marker(
                    state="paused",
                    source="auto",
                    stats={"turn_id": compression_turn_id} if compression_turn_id else None,
                )
                # 摘要任务可能在 cancel_session_tasks 里被直接掐掉，来不及走自己的
                # finally；这里替它收口，否则下一回合会被一个已无人认领的代际挡住。
                self._compression_state = {}
                self._active_frontdoor_compression_generation = None
            # Manual pause persists the current prompt's transcript state using the
            # existing turn id so the pending user message can be updated in place.
            # Clear the active turn binding again afterwards so the next real user
            # message starts a fresh transcript turn instead of overwriting the
            # paused request that was just preserved.
            self._active_turn_id = None
        else:
            self._last_stop_reason = ""
        # 暂停先把 `is_running` 置 false：紧随其后的残留闸门可能把在飞快照整条掐掉，前端
        # 手里那条 inflight 也会被清空。这一轮的用户行于是没有任何地方可补——所以随确认帧
        # 带上它（只留前端认的字段），前端据它把本轮补回缓存，而不是整条条目被删。
        paused_user_messages = [
            {
                "role": "user",
                **{
                    key: item[key]
                    for key in (
                        "content",
                        "attachments",
                        "timestamp",
                        "turn_id",
                        "sender_label",
                        "sender_id",
                    )
                    if item.get(key) not in (None, "", [])
                },
            }
            for item in list((paused_snapshot or {}).get("user_messages") or [])
            if isinstance(item, dict) and str(item.get("role") or "").strip().lower() == "user"
        ]
        await self._emit(
            "control_ack",
            action="pause",
            accepted=True,
            source=self._internal_prompt_source() or "user",
            **({"turn_id": paused_turn_id} if paused_turn_id else {}),
            # 前端即使已经按残留闸门清掉在飞快照，也能凭这一行把本轮的用户气泡补回来。
            **({"user_messages": paused_user_messages} if paused_user_messages else {}),
            # 被掐掉的工具永远进不了账本，而暂停后前端会按缓存重建轨道：随确认帧把这几条
            # 送过去，暂停态的工具行才不会在收尾那一帧消失。
            **(
                {
                    "paused_tools": [
                        {**dict(item), "status": "paused"}
                        for item in list((paused_snapshot or {}).get("inflight_tools") or [])
                        if isinstance(item, dict) and str(item.get("tool_call_id") or "").strip()
                    ]
                }
                if list((paused_snapshot or {}).get("inflight_tools") or [])
                else {}
            ),
        )
        await self._emit_state_snapshot()

    async def resume(self, *, replan: bool = False, additional_context: str | None = None) -> RunResult:
        self._set_manual_pause_waiting_reason(False)
        if additional_context:
            await self._emit("control_ack", action="resume", accepted=True, replan=replan)
            await self._emit_state_snapshot()
            return await self.prompt_batch([UserInputMessage(content=str(additional_context or "").strip())])
        self._state.paused = False
        self._state.status = "running"
        await self._emit("control_ack", action="resume", accepted=True, replan=replan)
        await self._emit_state_snapshot()
        return RunResult(output="", events=list(self._event_log))

    async def resume_frontdoor_interrupt(
        self,
        *,
        resume_value: Any,
        live_context: dict[str, str] | None = None,
    ) -> RunResult:
        from g3ku.shells.web import refresh_web_agent_runtime

        async with self._turn_lock:
            self._apply_live_context(live_context)
            await refresh_web_agent_runtime(force=False, reason="resume_interrupt")
            runner = getattr(self._loop, "multi_agent_runner", None)
            if runner is None or not hasattr(runner, "resume_turn"):
                raise RuntimeError("frontdoor_interrupt_resume_unavailable")
            paused_snapshot = self.paused_execution_context_snapshot()
            if isinstance(paused_snapshot, dict):
                paused_turn_id = str(paused_snapshot.get("turn_id") or "").strip()
                if paused_turn_id and not str(self._active_turn_id or "").strip():
                    self._active_turn_id = paused_turn_id
            self._event_log = []
            self._state.is_running = True
            self._state.paused = False
            self._state.status = "running"
            self._frontdoor_model_retry_status = None
            self._state.latest_message = ""
            self._reset_assistant_stream_state()
            self._state.last_error = None
            self._state.pending_tool_calls.clear()
            self._pending_tool_call_names.clear()
            self._pending_tool_name_calls.clear()
            self._state.pending_interrupts = []
            await self._emit("control_ack", action="resume_interrupt", accepted=True)
            await self._emit_state_snapshot()
            try:
                output = await runner.resume_turn(
                    session=self,
                    resume_value=resume_value,
                    on_progress=self._handle_progress,
                )
            except CeoFrontdoorInterrupted as exc:
                return await self._pause_for_frontdoor_interrupt(exc)
            self.clear_paused_execution_context()
            self._state.is_running = False
            self._state.paused = False
            self._state.status = "completed"
            self._cancel_assistant_stream_flush_task()
            self._assistant_stream_pending_text = ""
            silent_reply = self._resolve_silent_reply()
            self._state.latest_message = "" if silent_reply else str(output or "")
            final_turn_id = self._current_turn_id()
            resume_user_input = self._last_prompt if isinstance(self._last_prompt, UserInputMessage) else None
            if str(output or "").strip():
                # 批准续跑回合的回复过去只发 message_end，从不写转录：这一轮的 durable 助手行
                # 永远缺席（刷新即消失），而它那条 pending 用户行之后会被别的成功回合退役成
                # completed。这里走与正常收尾同一条写行车道，终态由回答它的那一轮授予。
                assistant_metadata: dict[str, Any] | None = None
                assistant_trace_text = str(output or "")
                if silent_reply:
                    silent_metadata, assistant_trace_text = self._silent_reply_metadata(assistant_trace_text)
                    assistant_metadata = dict(silent_metadata)
                await self._persist_turn_transcript(
                    user_input=resume_user_input,
                    user_text=(
                        self._history_text(resume_user_input.content) if resume_user_input is not None else ""
                    ),
                    assistant_text=assistant_trace_text,
                    interaction_flow=self._interaction_flow_snapshot(),
                    internal_source=None,
                    route_kind=str(getattr(self, "_last_route_kind", "") or ""),
                    assistant_metadata=assistant_metadata,
                    retire_lingering_transcript_rows=True,
                )
            outbound_text = (
                str(output or "")
                if silent_reply
                else self._sticker_sheet_turn_text_prefix(str(output or ""), final_turn_id)
            )
            await self._emit(
                "message_end",
                role="assistant",
                text=outbound_text,
                silent_reply=silent_reply,
                silent_reason=str(getattr(self, "_last_silent_reason", "") or ""),
                follow_up_interrupt=self._resolve_follow_up_interrupt(),
                source="user",
                turn_id=final_turn_id,
                usage=self._turn_usage_payload(final_turn_id),
                dispatched_task_ids=self._turn_dispatched_task_ids(),
            )
            await self._emit_state_snapshot()
            return RunResult(output="" if silent_reply else str(output or ""), is_silent_reply=silent_reply, events=list(self._event_log), reasoning_only_reask_exhausted=self._resolve_reasoning_only_reask_exhausted())

    async def cancel(self, *, reason: str = "user_cancelled") -> None:
        await self._emit_safe_stop_notice("cancel")
        self._cancel_active_frontdoor_compression_generation()
        if self._active_cancel_token is not None:
            self._active_cancel_token.cancel(reason=reason or "用户已请求停止，正在安全停止...")
        await self._loop.cancel_session_tasks(self._state.session_key)
        self._set_manual_pause_waiting_reason(False)
        self._preserved_inflight_turn = None
        self.clear_paused_execution_context()
        self._last_stop_reason = ""
        self._state.is_running = False
        self._state.paused = False
        self._state.status = "idle"
        self._state.pending_tool_calls.clear()
        self._pending_tool_call_names.clear()
        self._pending_tool_name_calls.clear()
        self._pending_tool_call_details.clear()
        self._state.pending_interrupts = []
        await self._emit("control_ack", action="cancel", accepted=True, reason=reason)
        await self._emit_state_snapshot()

    async def _emit_safe_stop_notice(self, action: str) -> None:
        message = "用户已请求暂停，正在安全停止..." if action == "pause" else "用户已请求停止，正在安全停止..."
        if self._pending_tool_call_names:
            for call_id, tool_name in list(self._pending_tool_call_names.items()):
                await self._handle_progress(
                    message,
                    event_kind="tool",
                    event_data={"tool_name": tool_name, "tool_call_id": call_id},
                )
            return
        await self._emit(
            "message_delta",
            channel="progress",
            kind="progress",
            text=message,
            data={"action": action},
        )

    def set_model(self, model: str) -> None:
        self._state.model = model

    def set_reasoning_effort(self, level: str | None) -> None:
        self._state.reasoning_effort = level

    @staticmethod
    def _event_tool_call_id(data: dict[str, Any] | None) -> str:
        return str((data or {}).get("tool_call_id") or "").strip()

    @staticmethod
    def _normalize_tool_name(tool_name: str) -> str:
        return str(tool_name or "tool").strip() or "tool"

    def _peek_pending_tool_call_id(self, tool_name: str) -> str:
        normalized = self._normalize_tool_name(tool_name)
        pending = self._pending_tool_name_calls.get(normalized)
        while pending:
            call_id = str(pending[0] or "").strip()
            if call_id and self._pending_tool_call_names.get(call_id) == normalized:
                return call_id
            pending.popleft()
        if pending is not None and not pending:
            self._pending_tool_name_calls.pop(normalized, None)
        return ""

    def _discard_pending_tool_call(self, tool_call_id: str) -> None:
        call_id = str(tool_call_id or "").strip()
        if not call_id:
            return
        self._pending_tool_call_details.pop(call_id, None)
        tool_name = self._pending_tool_call_names.pop(call_id, "")
        if not tool_name:
            return
        pending = self._pending_tool_name_calls.get(tool_name)
        if pending is None:
            return
        filtered = deque(item for item in pending if str(item or "").strip() != call_id)
        if filtered:
            self._pending_tool_name_calls[tool_name] = filtered
        else:
            self._pending_tool_name_calls.pop(tool_name, None)
