from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from g3ku.agent.tools.base import Tool
from g3ku.runtime.wake_clock import clock_payload, resolve_wake_moment
from main.models import (
    NodeEvidenceItem,
    SpawnChildResult,
    SpawnChildSpec,
    build_execution_policy_schema,
)
from main.runtime.tool_names import (
    ENTER_WAIT_TOOL_NAME,
    FINAL_RESULT_TOOL_NAME,
    SCHEDULE_WAKE_TOOL_NAME,
    SEND_MESSAGE_TOOL_NAME,
    SILENT_TOOL_NAME,
    TIME_TOOL_NAME,
    VIEW_MESSAGE_HISTORY_TOOL_NAME,
)


def build_detail_level_schema(*, description: str) -> dict[str, Any]:
    return {
        'type': 'string',
        'enum': ['summary', 'full'],
        'description': str(description or '').strip() or 'Choose summary for lightweight detail or full for the complete payload.',
    }


class SilentTool(Tool):
    """本轮对用户保持静默的收尾信号。

    替代旧的 `[G3KU_SILENT]` / `HEARTBEAT_OK` 文案出口：那两条要求模型把整条输出
    恰好等于哨兵串，实盘 11 次尝试全部写成「正文 + 空行 + 哨兵」而静默失败。调工具
    把「不外发」变成一个与正文彼此独立的通道，正文照常进上下文，于是同一动作既是
    静默也是痕迹。参数落进转录行，审计与后续轮次都能读到判据。

    「静默」的范围是**整轮**，而两条车道的可见性不一样：Web 把整轮折成一行「静默消息」，
    正文仍在 DOM 里但要用户点开才看得见；渠道端只在收尾那跳按 `message_end` 投递一次，
    静默就整条不发（`g3ku/transports/channel_session.py`），随工具一起给出的正文从来
    没到过渠道。所以实盘出现过「本轮已通过正文说明」这种自述——它在 Web 上像真的，在
    渠道上从不成立。判据不能只靠提示词讲道理：`pending_reply_chars` 让前门在回执里
    交出运行时才知道的被压字数，节点侧没有这个读数就不带该字段。
    """

    hide_universal_timeout_parameter = True

    def __init__(
        self,
        pending_reply_chars: Callable[[], int] | None = None,
        source_key_provider: Callable[[], str] | None = None,
    ) -> None:
        self._pending_reply_chars = pending_reply_chars
        self._source_key_provider = source_key_provider

    @property
    def name(self) -> str:
        return SILENT_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            'End this turn with nothing delivered. The scope is the whole turn, not just the reply '
            'you are about to write: text you gave alongside a tool call in an earlier hop of this '
            'turn reaches a chat channel only in the closing hop, and on web the turn survives as '
            'one collapsed line the user has to open. Call it only when this turn leaves no result '
            'the user still needs and no question of theirs unanswered. When another reply already '
            'covered the deliverable, name it in `superseded_by`. `reason` is recorded on the turn '
            'and read back to you on later turns; it is not shown to the user. While the user is '
            'waiting on an answer, reply normally instead - never use this to withhold a result.'
        )

    @property
    def model_description(self) -> str:
        return (
            'End this turn with nothing delivered. This covers the whole turn: text you wrote '
            'alongside a tool call earlier in this same turn is not delivered either - a chat '
            'channel only receives your closing hop, and on web the turn is one collapsed line the '
            'user must open. Call it only when this turn has no result the user still needs and no '
            'question of theirs is unanswered; if another reply already covered the deliverable, '
            'name it in `superseded_by`. When the user is waiting on an answer, reply normally.'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'type': 'object',
            'properties': {
                'reason': {
                    'type': 'string',
                    'description': (
                        'Why nothing is being delivered. Recorded on the turn and quoted back to you '
                        'on later turns; it is not shown to the user.'
                    ),
                    'minLength': 1,
                },
                'subject': {
                    'type': 'string',
                    'description': 'What is being silenced, usually a task or event id.',
                },
                'superseded_by': {
                    'type': 'string',
                    'description': 'Id of the later reply that already covered this deliverable.',
                },
            },
            'required': ['reason'],
        }

    @property
    def model_parameters(self) -> dict[str, Any]:
        return {
            'type': 'object',
            'properties': {
                'reason': {
                    'type': 'string',
                    'description': 'Why nothing is delivered this turn.',
                    'minLength': 1,
                },
                'subject': {
                    'type': 'string',
                    'description': 'Task or event id being silenced.',
                },
                'superseded_by': {
                    'type': 'string',
                    'description': 'Id of the later reply that already covered it.',
                },
            },
            'required': ['reason'],
        }

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        errors = super().validate_params(params)
        if not str((params or {}).get('reason') or '').strip():
            errors.append('reason must not be empty')
        return errors

    async def execute(
        self,
        reason: str = '',
        subject: str = '',
        superseded_by: str = '',
        **kwargs: Any,
    ) -> str:
        _ = kwargs
        payload: dict[str, Any] = {
            'silenced': True,
            'reason': str(reason or '').strip(),
            'subject': str(subject or '').strip(),
            'superseded_by': str(superseded_by or '').strip(),
        }
        pending = self._pending_undelivered_chars()
        if pending > 0:
            payload['undelivered_text_chars'] = pending
        source_key = self._current_source_key()
        if source_key:
            payload['source_key'] = source_key
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def _current_source_key(self) -> str:
        """这次静默是为哪个源做的：`cron:<job_id>` / `task:<id>`，取不到就留空。

        痕迹族自己声明的寿命是"到 subject 对应任务终态"，所以寿命必须是运行时能查的
        键，不能是模型写的自由文本 —— 实测 240 组里只有 1 组的 subject 是任务 id，
        其余 239 组因此永不退休，跨压缩逐字累积。
        """
        provider = self._source_key_provider
        if not callable(provider):
            return ''
        try:
            value = str(provider() or '').strip()
        except Exception:  # noqa: BLE001 - 来源读数缺失不许影响收尾本身
            return ''
        return value

    def _pending_undelivered_chars(self) -> int:
        """本轮已经给出、静默之后不会送到用户眼前的正文字数；拿不到读数就报 0。"""
        provider = self._pending_reply_chars
        if not callable(provider):
            return 0
        try:
            value = int(provider() or 0)
        except Exception:  # noqa: BLE001 - 观测值缺失不许影响收尾本身
            return 0
        return value if value > 0 else 0


class EnterWaitTool(Tool):
    """停靠直到收到一条消息。

    判据只有一条：信箱里有符合条件的未读时**不睡**，立即把它们注入本回合；
    否则本回合结束、节点进入 `waiting_explicit`，任意一条后续消息都会唤醒它。
    子节点的 `child_final` 是否攒齐由 `spawn_child_nodes.wait_all_children`
    决定，停靠本身不再选策略。

    `waiting_for` 是给运行时的**活性声明**，不改变唤醒判据（任何消息仍能叫醒）：
    声明了内部节点，停靠就成了等待图的一条边，两个节点互等会被环检测直接打破；
    声明了 `session:<短标识>` 或 `frontdoor` 则是等外部消息，不成边；
    被等的节点终态或判停时，等待方立刻收到一条带原因的通知，而不是等到失速告警。
    那条通知只发给"这次确实收不到结果"的人：父节点由自己的 `child_final` /
    `child_abnormal_pause` 覆盖，豁免按投递回执算，在两个 sink 里定（见
    `MainRuntimeService._notify_node_waiters`）。

    `tool` 是唯一**可证伪**的一档：它声明"本节点自己的后台工作会叫醒我"，
    所以停靠那一刻要查后台台账，本节点名下没有活跃作业/进程就直接打回。`frontdoor`
    声明的是"会有人来"，运行时刻无法验证，因此不设这道闸。
    """

    hide_universal_timeout_parameter = True

    def __init__(self, park: Callable[..., Awaitable[dict[str, Any]]]) -> None:
        self._park = park

    @property
    def name(self) -> str:
        return ENTER_WAIT_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            'Stop this turn and wait until a message wakes you. If qualifying mail is already '
            'waiting, this does not park you — it injects that mail and the turn continues. '
            '`note` is echoed back to you once on wake so you remember what you were waiting for. '
            '`waiting_for` names who can wake you: a node id or list of ids (your parent, a '
            'sibling, or a descendant deeper than your own children), `parent`, `frontdoor`, or '
            '`session:<short id>` when you are waiting on a human or a peer session. External '
            'targets never become wait-graph edges. Your own children need no declaration — their '
            '`child_final` reaches you anyway. Declaring it lets the runtime break a mutual wait '
            'and lets you hear immediately when the node you wait for ends or gets paused instead '
            'of waiting for nothing; leaving it out keeps the old "any message wakes me" behaviour '
            'with no liveness guarantee. '
            'Use `tool` when your own background work (a handed-off tool job or an '
            '`exec background=true` process) is what will wake you: the runtime verifies you '
            'actually own running background work and refuses the park when you do not. '
            'Do not use `frontdoor` for tool output — `frontdoor` claims a human will answer, '
            'and nothing verifies that claim. '
            'Do not call this while you still have work you can do now.'
        )

    @property
    def model_description(self) -> str:
        return (
            'Park until a message wakes you. `note` is echoed once on wake. `waiting_for` names '
            'who can wake you (node ids, `parent`, `frontdoor`, `session:<short id>`, or `tool` '
            'for your own running background work).'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'type': 'object',
            'properties': {
                'note': {
                    'type': 'string',
                    'description': 'What you are waiting for. Echoed back once when you wake.',
                },
                'waiting_for': {
                    'type': ['string', 'array'],
                    'items': {'type': 'string'},
                    'description': (
                        'Who can wake you: node ids you may receive from, `parent`, `frontdoor`, '
                        '`session:<short id>`, or `tool` when your own background tool job or '
                        'background process is what will wake you. Omit when you genuinely wait '
                        'for any message.'
                    ),
                },
            },
            'required': [],
        }

    async def execute(self, note: str = '', waiting_for: Any = None, **kwargs: Any) -> str:
        _ = kwargs
        result = await self._park(note=str(note or '').strip(), waiting_for=waiting_for)
        return json.dumps(result, ensure_ascii=False, sort_keys=True)


class TimeTool(Tool):
    """当前时刻的权威读数。

    两条车道共用同一个实例，无任何依赖注入：节点与前门都只是"问一次表"。它存在的理由是
    上下文里没有时钟——消息不带时刻时，模型只能按消息顺序和记忆里的工作流猜"现在几点"，
    实盘就出现过角色把场景时间写成真实时刻、以及心算 epoch 毫秒算错归属日期。
    """

    hide_universal_timeout_parameter = True
    # 纯读，重放不产生任何副作用。
    rerun_safe = True

    @property
    def name(self) -> str:
        return TIME_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            'Read the wall clock. Returns `now` (local time with its UTC offset), `utc`, `epoch_ms`, '
            'and `weekday`. Nothing in your context tells you what time it is: message order is not a '
            'clock, and converting an epoch value in your head is unreliable. Ask before you reason '
            'about real time — judging a deadline, stamping a record, or setting a wake-up. One read '
            'per decision is enough; the clock does not move inside a turn.'
        )

    @property
    def model_description(self) -> str:
        return (
            'Read the wall clock: `now` (local time with UTC offset), `utc`, `epoch_ms`, `weekday`. '
            'Your context carries no clock — ask it instead of converting timestamps by hand.'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {'type': 'object', 'properties': {}, 'required': []}

    async def execute(self, **kwargs: Any) -> str:
        _ = kwargs
        return json.dumps(clock_payload(), ensure_ascii=False, sort_keys=True)


class ScheduleWakeTool(Tool):
    """给自己设一次唤醒：到点后收到一条带着 `note` 的消息。

    它存在的理由是 `enter_wait` 只能被消息叫醒，而场上唯一"按真实时钟推进"的角色（报时节点
    那一类）此前只能用 `exec Start-Sleep` 当时钟：那既占一个执行槽，又会被任何重启打断，而
    恢复后模型重新发一次**完整时长**的睡眠，下一次到点就被一路往后推。唤醒时刻必须落在耐久
    载体上（节点落 timer 表、会话落一次性任务），而不是活在某个协程里。

    `rerun_safe`：两条车道的写点都是"每个调用方至多一份待触发唤醒"的 upsert/replace，重放
    只会换掉同一份，不会排进第二次。
    """

    hide_universal_timeout_parameter = True
    rerun_safe = True
    NOTE_LIMIT = 500

    def __init__(self, arm: Callable[..., Awaitable[dict[str, Any]]], *, allow_recurring: bool = False) -> None:
        self._arm = arm
        # 周期档只开节点道：会话道的自醒仍走 cron 一次性 `at`（合同不变）。
        self._allow_recurring = bool(allow_recurring)

    @property
    def name(self) -> str:
        return SCHEDULE_WAKE_TOOL_NAME

    @property
    def description(self) -> str:
        modes = '`after_seconds` or `at`'
        repeat = 'You keep at most one pending one-shot wake-up — arming again replaces it, and nothing repeats unless you arm it again.'
        if self._allow_recurring:
            modes = '`after_seconds`, `at`, `every_seconds`, or `cron_expr`'
            repeat = (
                'You keep at most one pending one-shot wake-up and one recurring schedule; arming '
                'again replaces only the same kind, and the two never overwrite each other. A '
                'recurring schedule (`every_seconds` >= 60, or a minute-grained `cron_expr` with '
                'optional `tz`) re-arms itself after each fire — you do not arm it again.'
            )
        return (
            f'Arm a wake-up for yourself: `note` (what to do when it fires) plus exactly one of '
            f'{modes}. Take `at` from the time tool instead of computing it, and it '
            f'must still be in the future. {repeat} Arming does not end this turn '
            'and does not make you wait: stop working when you have nothing left to do until it '
            'fires. The deadline is durable, so it still fires when this process restarts first — '
            'that is what it replaces sleeping inside a long-running command, whose deadline is lost.'
        )

    @property
    def model_description(self) -> str:
        if self._allow_recurring:
            return (
                'Arm a self-wake with exactly one of `after_seconds`, a future `at`, `every_seconds` '
                '(>= 60), or `cron_expr` (optional `tz`); one-shot and recurring are kept separately, '
                'recurring re-arms itself, it does not end this turn, and survives a restart.'
            )
        return (
            'Arm one self-wake with exactly one of `after_seconds` or a future `at` (take `at` from '
            'the time tool, never compute it); it replaces your previous pending wake-up, does not '
            'end this turn, and survives a restart.'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        properties: dict[str, Any] = {
            'note': {
                'type': 'string',
                'minLength': 1,
                'maxLength': self.NOTE_LIMIT,
                'description': 'What to do when it fires. Delivered to you verbatim.',
            },
            'after_seconds': {
                'type': 'integer',
                'minimum': 1,
                'description': 'Delay from now, in seconds.',
            },
            'at': {
                'type': 'string',
                'description': 'Absolute future time, written the way the time tool prints it.',
            },
        }
        if self._allow_recurring:
            properties['every_seconds'] = {
                'type': 'integer',
                'minimum': 60,
                'description': 'Recurring interval in seconds (at least 60). Re-arms itself after each fire.',
            }
            properties['cron_expr'] = {
                'type': 'string',
                'description': 'Recurring cron expression, e.g. "0 6 * * *" (minute-grained). Re-arms itself.',
            }
            properties['tz'] = {
                'type': 'string',
                'description': 'IANA time zone for cron_expr only, e.g. "Asia/Shanghai".',
            }
        return {
            'type': 'object',
            'properties': properties,
            'required': ['note'],
        }

    async def execute(
        self,
        note: str = '',
        at: Any = None,
        after_seconds: Any = None,
        every_seconds: Any = None,
        cron_expr: Any = None,
        tz: Any = None,
        **kwargs: Any,
    ) -> str:
        _ = kwargs
        body = str(note or '').strip()
        truncated = len(body) > self.NOTE_LIMIT
        if truncated:
            body = body[: self.NOTE_LIMIT].rstrip()
        if not body:
            return json.dumps(
                {
                    'armed': False,
                    'error': 'note is required — it is the only thing you will have when the wake-up fires.',
                },
                ensure_ascii=False,
                sort_keys=True,
            )

        has_recurring = every_seconds not in (None, '') or bool(str(cron_expr or '').strip())
        has_once = at not in (None, '') or after_seconds not in (None, '')
        if has_recurring and has_once:
            return json.dumps(
                {
                    'armed': False,
                    'error': 'Give exactly one of `at`, `after_seconds`, `every_seconds`, `cron_expr`.',
                },
                ensure_ascii=False,
                sort_keys=True,
            )

        if has_recurring:
            if not self._allow_recurring:
                return json.dumps(
                    {
                        'armed': False,
                        'error': 'Recurring schedules are only available on task nodes; here arm a one-shot `at`/`after_seconds`.',
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            from g3ku.cron.schedule_math import resolve_recurring_wake

            schedule, wake_at_ms, refusal = resolve_recurring_wake(
                every_seconds=every_seconds, cron_expr=cron_expr, tz=tz,
            )
            if refusal:
                return json.dumps({'armed': False, 'error': refusal}, ensure_ascii=False, sort_keys=True)
            payload = dict(
                await self._arm(
                    wake_at_ms=int(wake_at_ms),
                    note=body,
                    kind='recurring',
                    schedule_kind=str(schedule.kind),
                    every_ms=int(schedule.every_ms or 0),
                    cron_expr=str(schedule.expr or ''),
                    tz=str(schedule.tz or ''),
                ) or {}
            )
        else:
            wake_at_ms, refusal = resolve_wake_moment(at=at, after_seconds=after_seconds)
            if refusal:
                return json.dumps({'armed': False, 'error': refusal}, ensure_ascii=False, sort_keys=True)
            payload = dict(await self._arm(wake_at_ms=int(wake_at_ms), note=body) or {})

        payload.setdefault('armed', str(payload.get('error') or '').strip() == '')
        if truncated:
            payload['note_truncated'] = True
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


class SendMessageTool(Tool):
    """给父节点、子节点/后代、同级节点、前门 agent、或操作员 chatbox 线程发一条消息。

    一次可发给多个目标；投递逐目标独立判定。发送本身不会让发送方停靠；需要等
    回应时另行调用 `enter_wait`。工具不做寻址判定：合法目标与关系由运行时的
    投递入口算，越址时回执逐目标给 reason 并附一句重新定位提示。
    """

    hide_universal_timeout_parameter = True

    def __init__(self, deliver: Callable[..., Awaitable[dict[str, Any]]]) -> None:
        self._deliver = deliver

    @property
    def name(self) -> str:
        return SEND_MESSAGE_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            'Send a message to your parent node, to execution nodes below you, to a sibling, to a '
            'descendant acceptance node, (root or any execution node) to the front-door agent, to '
            'any session by its short id (`session:<short id>`), or '
            'to the Master\'s chat box (`chatbox`: the web input box on your node detail page — use '
            'it when a chat-box message asks you to answer there). Each target is '
            'judged on its own: a terminal target rejects and says so, a paused target still accepts '
            'a machine message (that is how it gets unstuck), a target awaiting acceptance queues a '
            'parent message without waking it (it is consumed only if the submission is rejected and '
            'the node is reactivated; the receipt says so), and an out-of-scope target is rejected '
            'with a reason plus a hint to re-check ids in your context or re-locate them with '
            'view_node_tree / view_message_history. Node ids may be written bare or with the `node:` prefix; '
            'spacing and full-width colons are normalized. A `task:` id is not a node address here, '
            'and a bare id is always a node — a session needs the `session:` prefix. '
            'Sending does not make you wait; call `enter_wait` when you need a reply. Large bodies '
            'belong in `ref`; the message itself should stay a summary.'
        )

    @property
    def model_description(self) -> str:
        return (
            'Message your parent, execution descendants, a sibling, a descendant verifier, the '
            'front door, the session that asked you, or the Master\'s chat box. A target awaiting '
            'acceptance queues parent messages without waking it.'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'type': 'object',
            'properties': {
                'to': {
                    'type': ['string', 'array'],
                    'items': {'type': 'string'},
                    'description': (
                        "`parent`, `frontdoor`, `chatbox`, `session:<short id>` (any session), a "
                        "node id you may message, or a list of them. Node ids may be bare or "
                        "`node:`-prefixed; a bare id is never a session. Stray spaces are accepted."
                    ),
                    'minLength': 1,
                },
                'content': {'type': 'string', 'minLength': 1, 'description': 'Message body.'},
                'ref': {
                    'type': 'string',
                    'description': 'Optional pointer to a large artifact; keep `content` a summary then.',
                },
            },
            'required': ['to', 'content'],
        }

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        errors = super().validate_params(params)
        if not str((params or {}).get('content') or '').strip():
            errors.append('content must not be empty')
        return errors

    async def execute(
        self,
        to: Any = None,
        content: str = '',
        ref: str = '',
        **kwargs: Any,
    ) -> str:
        _ = kwargs
        result = await self._deliver(
            to=to,
            content=str(content or '').strip(),
            ref=str(ref or '').strip(),
        )
        return json.dumps(result, ensure_ascii=False, sort_keys=True)


class ViewMessageHistoryTool(Tool):
    """本节点收到的全部消息台账（只读，返回可 content_open 的引用）。"""

    hide_universal_timeout_parameter = True

    def __init__(self, history: Callable[..., Awaitable[dict[str, Any]]]) -> None:
        self._history = history

    @property
    def name(self) -> str:
        return VIEW_MESSAGE_HISTORY_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            'Read every message this node has received since it was created, as a JSON artifact '
            'reference you can open with content_open/content_search. Includes notices already '
            'consumed and dropped from the live context. The artifact opens with a reply_guide; '
            'each record carries reply_id (paste it into send_message(to=...) to reply), the '
            'receive time, sender label, message id, content, status (delivered/consumed/'
            'merged/superseded/pending_append) and source. An empty reply_id means that row has '
            'no direct reply lane.'
        )

    @property
    def model_description(self) -> str:
        return 'Message history for this node; returns an artifact ref.'

    @property
    def parameters(self) -> dict[str, Any]:
        return {'type': 'object', 'properties': {}, 'required': []}

    async def execute(self, **kwargs: Any) -> str:
        _ = kwargs
        result = await self._history()
        return json.dumps(result, ensure_ascii=False, sort_keys=True)


class SpawnChildNodesTool(Tool):
    hide_universal_timeout_parameter = True
    # 拆掉阻塞承诺后本工具只做"创建 + 交棒"，毫秒级返回，不再需要豁免通用超时：
    # 子节点的运行时长与父节点的工具调用无关。
    # 重跑按 tool_call_id 命中父节点 metadata 里的 spawn_operations 记录：同一 call id
    # 只返回同一批创建回执，不会再物化一批子节点。
    rerun_safe = True

    def __init__(
        self,
        spawn_callback: Callable[
            [list[SpawnChildSpec], str | None, bool], Awaitable[list[SpawnChildResult]]
        ],
    ) -> None:
        self._spawn_callback = spawn_callback

    @property
    def name(self) -> str:
        return 'spawn_child_nodes'

    @property
    def description(self) -> str:
        return (
            'Create child nodes and hand them to the scheduler. The call returns as soon as they '
            'exist — it does NOT wait for them, and it does not contain their results. Each child '
            'reports its terminal result to you as a child_final message; call enter_wait to be '
            'woken when a message arrives. `wait_all_children=true` keeps this batch quiet: each '
            'child_final still lands in your mailbox and is read on any turn that runs for another '
            'reason, but the batch does not wake you until its last created execution child is '
            'terminal; default false lets every result wake you as it lands. Only mutually independent '
            'branches belong in one batch; a node that consumes its siblings\' outputs must be '
            'created in a later call, after you have received those siblings\' results. Write '
            'acceptance criteria in a child\'s `acceptance_prompt` to give that child an acceptance '
            'node; it is created with the child and runs after the child submits. A child marked '
            '`continuous` always gets an acceptance node, even without `acceptance_prompt`.'
        )

    @property
    def model_description(self) -> str:
        return (
            'Create child nodes for delegated work and return immediately with their ids. One call = '
            'one batch (no ordering); results arrive later as child_final messages — call enter_wait '
            'to wait for mail. Set `wait_all_children` to avoid being woken by individual results: '
            'they are still read on your next turn, and you are woken once when the last child '
            'finishes. Never put a node that consumes its siblings’ outputs in the same '
            'batch; create it after you have their results. Optional per-child `seed_tools` seeds '
            'those tool contracts into the child’s first request. Per child, '
            '`acceptance_prompt` alone adds an acceptance node that judges it independently after it '
            'submits; writing the criteria is the whole opt-in, and leaving it out is not an answer - '
            'judge the two conditions in your prompt, and never count your own self-check as that '
            'verdict. Set `continuous` on children that must stay alive and wake on messages or '
            'events; those always get an acceptance node.'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        child_schema = {
            'type': 'object',
            'properties': {
                'goal': {
                    'type': 'string',
                    'description': 'Goal for the child node.',
                },
                'prompt': {
                    'type': 'string',
                    'description': (
                        'Prompt for the child node. Pass file paths, directory paths, artifact/content references, search clues, and delivery expectations only; '
                        'do not inline large source bodies.'
                    ),
                },
                'execution_policy': build_execution_policy_schema(
                    description=(
                        'Execution strategy for the child node. Choose it based on the child goal itself rather than the parent node: '
                        '`focus` means only the highest-value, strictly necessary actions for the goal; '
                        '`coverage` means still start with the highest-value actions, then expand scope when the child goal explicitly needs broader coverage.'
                    ),
                ),
                'acceptance_prompt': {
                    'type': 'string',
                    'description': (
                        'Acceptance criteria for this child. Writing them is what spawns its '
                        'acceptance node; leave it empty to verify inline yourself, except for a '
                        'continuous child which always gets one. The acceptance '
                        'node activates only after this child pipeline is terminal - never spawn a '
                        'sibling acceptance node in the same batch for it.'
                    ),
                },
                'continuous': {
                    'type': 'boolean',
                    'description': (
                        'Mark this child as a continuous (standby) node: it keeps running and wakes '
                        'on messages/events instead of finishing once. A continuous child always '
                        'gets an acceptance node, created automatically when you do not write '
                        '`acceptance_prompt`; that node decides whether a submitted result really '
                        'ends the responsibility. Omit for one-shot children.'
                    ),
                },
                'seed_tools': {
                    'type': 'array',
                    'description': (
                        'Optional. Tool names whose contracts should be delivered in this child node\'s first '
                        'request so the first call can execute directly. Runtime filters by the node\'s role and '
                        'reports every dropped name back on this child. Omit when unsure.'
                    ),
                    'items': {
                        'type': 'string',
                    },
                },
            },
            'required': ['goal', 'prompt', 'execution_policy'],
        }
        return {
            'type': 'object',
            'properties': {
                'children': {
                    'type': 'array',
                    'description': (
                        'One batch of children created together (no ordering guarantee). The call returns as soon as '
                        'they exist; each child reports its result later as a child_final message. Put only mutually '
                        'independent, ready branches in one batch. A child that depends on other children’s outputs '
                        '(e.g. an acceptance/verification/aggregation node for its siblings) must be created in a separate '
                        'later call, after you have received those results.'
                    ),
                    'items': child_schema,
                    'minItems': 1,
                },
                'wait_all_children': {
                    'type': 'boolean',
                    'description': (
                        'When true, this batch does not wake you for individual child_final messages: '
                        'they are still injected on any turn that runs for another reason, and you are '
                        'woken when the last created execution child is terminal. Default false: each '
                        'result wakes you as it arrives.'
                    ),
                },
            },
            'required': ['children'],
        }

    @property
    def model_parameters(self) -> dict[str, Any]:
        child_schema = {
            'type': 'object',
            'properties': {
                'goal': {'type': 'string'},
                'prompt': {'type': 'string'},
                'execution_policy': build_execution_policy_schema(
                    description='How broadly the child should explore the task.',
                ),
                'acceptance_prompt': {'type': 'string'},
                'continuous': {'type': 'boolean'},
                'seed_tools': {
                    'type': 'array',
                    'items': {'type': 'string'},
                },
            },
            'required': ['goal', 'prompt', 'execution_policy'],
        }
        return {
            'type': 'object',
            'properties': {
                'children': {
                    'type': 'array',
                    'description': (
                        'One concurrent batch (no ordering). Independent ready branches only; a child that consumes '
                        'its siblings’ outputs (e.g. acceptance) must go in a separate later batch.'
                    ),
                    'items': child_schema,
                    'minItems': 1,
                },
                'wait_all_children': {'type': 'boolean'},
            },
            'required': ['children'],
        }

    async def execute(
        self,
        children: list[dict[str, Any]],
        wait_all_children: bool = False,
        __g3ku_runtime: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> str:
        runtime = __g3ku_runtime if isinstance(__g3ku_runtime, dict) else {}
        if not runtime:
            fallback = kwargs.get('__g3ku_runtime')
            runtime = fallback if isinstance(fallback, dict) else {}
        # 入口剥掉已退出模型面的 `requires_acceptance`：派生与否只看 `acceptance_prompt`，
        # 陈旧调用凭这个键建不出没有判据的验收节点。历史轮重放仍按显式开关读。
        specs = [
            SpawnChildSpec.model_validate(
                {key: value for key, value in item.items() if key != 'requires_acceptance'}
                if isinstance(item, dict)
                else item
            )
            for item in list(children or [])
        ]
        batch_id = str(runtime.get('current_tool_call_id') or '')
        results = await self._spawn_callback(
            specs,
            batch_id or None,
            bool(wait_all_children),
        )
        created: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for index, item in enumerate(results):
            goal = str(item.goal or (specs[index].goal if index < len(specs) else '') or '').strip()
            if str(item.state or '').strip() == 'rejected' or bool(item.review_blocked):
                rejected.append(
                    {
                        'goal': goal,
                        'gate': str(item.gate or ('review' if item.review_blocked else 'unknown')).strip(),
                        'reason': str(item.reject_reason or item.node_output or '').strip(),
                    }
                )
                continue
            created_item = {
                'node_id': str(item.child_node_id or '').strip(),
                'goal': goal,
                'acceptance_node_id': str(item.acceptance_node_id or '').strip(),
            }
            if bool(getattr(item, 'acceptance_auto_created', False)):
                created_item['acceptance_auto_created'] = True
            # acceptance_note 与 auto_created 解耦：连续子节点的软拒绝原因也走这一字段。
            acceptance_note = str(getattr(item, 'acceptance_note', '') or '').strip()
            if acceptance_note:
                created_item['acceptance_note'] = acceptance_note
            created.append(created_item)
        if created and wait_all_children:
            summary = (
                f'已创建 {len(created)} 个子节点；结果会逐条落信箱但不会逐条唤醒你，任何原因醒来都会读到，'
                '本批最后一个结束后统一唤醒；需要停靠时调用 enter_wait，不要轮询。'
            )
        elif created:
            summary = (
                f'已创建 {len(created)} 个子节点；结果会随每个子节点结束逐条以 child_final 送达，'
                '需要停靠时调用 enter_wait，不要轮询。'
            )
        else:
            summary = '没有创建任何子节点。'
        if rejected:
            summary += f' 另有 {len(rejected)} 个候选被拒绝（见 rejected）。'
        return json.dumps(
            {
                'created': created,
                'rejected': rejected,
                'batch_id': batch_id,
                'wait_all_children': bool(wait_all_children),
                'summary': summary,
            },
            ensure_ascii=False,
        )


class SubmitFinalResultTool(Tool):
    hide_universal_timeout_parameter = True

    def __init__(
        self,
        submit_callback: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        *,
        node_kind: str,
    ) -> None:
        self._submit_callback = submit_callback
        self._node_kind = str(node_kind or '').strip().lower() or 'execution'

    @property
    def name(self) -> str:
        return FINAL_RESULT_TOOL_NAME

    @property
    def description(self) -> str:
        if self._node_kind == 'acceptance':
            return (
                'Submit this turn\'s acceptance verdict. Make it the only tool call in the turn. '
                'verdict=pass ends the inspected node as successful; verdict=reject sends the feedback back '
                'and the inspected node retries; verdict=reject_no_progress additionally pauses the inspected '
                'node as abnormal, so use it only when the new submission shows no real change against the '
                'previous rejection.'
            )
        return (
            'Submit the final structured result for the current execution node. '
            'Use this only when you are ready to end the node, and make it the only tool call in the turn. '
            'If the node has an acceptance reviewer, the submission enters acceptance instead of ending the node.'
        )

    @property
    def model_description(self) -> str:
        if self._node_kind == 'acceptance':
            return (
                'Submit the acceptance verdict: pass | reject | reject_no_progress, plus feedback. '
                'feedback must explain what is still wrong for reject-like verdicts. The tool returns '
                '{outcome, submission_id, acceptance_node_id}.'
            )
        return (
            'Submit the current result: summary, answer, evidence, remaining_work. '
            'The tool returns {outcome, submission_id, acceptance_node_id}.'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        if self._node_kind == 'acceptance':
            return {
                'type': 'object',
                'properties': {
                    'verdict': {
                        'type': 'string',
                        'enum': ['pass', 'reject', 'reject_no_progress'],
                        'description': (
                            'pass: the submission meets the acceptance criteria. '
                            'reject: repairable rejection with concrete feedback. '
                            'reject_no_progress: the submission repeats a previously rejected flaw without '
                            'meaningful change; the inspected node is paused for an operator.'
                        ),
                    },
                    'feedback': {
                        'type': 'string',
                        'description': 'What is still wrong and what must change. Required for reject verdicts.',
                    },
                },
                'required': ['verdict', 'feedback'],
            }
        return {
            'type': 'object',
            'properties': {
                'summary': {
                    'type': 'string',
                    'description': 'Short conclusion for the node result.',
                    'minLength': 1,
                },
                'answer': {
                    'type': 'string',
                    'description': 'Final answer body for the node.',
                },
                'evidence': {
                    'type': 'array',
                    'description': 'Structured evidence supporting the submitted result.',
                    'items': {
                        'type': 'object',
                        'properties': {
                            'kind': {'type': 'string', 'enum': ['file', 'artifact', 'url']},
                            'path': {'type': 'string'},
                            'ref': {'type': 'string'},
                            'start_line': {'type': 'integer', 'minimum': 1},
                            'end_line': {'type': 'integer', 'minimum': 1},
                            'note': {'type': 'string'},
                        },
                        'required': ['kind'],
                    },
                },
                'remaining_work': {
                    'type': 'array',
                    'description': 'Remaining work items, if any. Informational only.',
                    'items': {'type': 'string'},
                },
            },
            'required': ['summary', 'answer'],
        }

    @property
    def model_parameters(self) -> dict[str, Any]:
        parameters = self.parameters
        for prop in parameters.get('properties', {}).values():
            prop.pop('description', None)
        return parameters

    async def execute(self, **kwargs: Any) -> dict[str, Any]:
        if self._node_kind == 'acceptance':
            payload = {
                'verdict': str(kwargs.get('verdict') or '').strip().lower(),
                'feedback': str(kwargs.get('feedback') or '').strip(),
            }
        else:
            payload = {
                'summary': str(kwargs.get('summary') or '').strip(),
                'answer': str(kwargs.get('answer') or ''),
                'evidence': [
                    NodeEvidenceItem.model_validate(item).model_dump(mode='json')
                    for item in list(kwargs.get('evidence') or [])
                    if isinstance(item, dict)
                ],
                'remaining_work': [str(item or '').strip() for item in list(kwargs.get('remaining_work') or [])],
            }
        return await self._submit_callback(payload)
