"""Rendering of node-mailbox messages as model-visible text.

The mailbox row keeps the raw body; the relation label and source id are
rendered at injection time. Keeping the prefix out of storage means:

* the sender's content stays byte-stable for fingerprints and history;
* a replay/archive can re-render the same header from the row;
* the notice tail window can compare bodies after stripping the one-line
  header instead of comparing a prefixed text with a raw one.
"""

from __future__ import annotations

import re
from typing import Any

from main.runtime.node_message_kind import (
    KIND_ACCEPTANCE_VERDICT,
    KIND_CHATBOX_DIRECT,
    KIND_CHILD_ABNORMAL_PAUSE,
    KIND_CHILD_FINAL,
    KIND_CHILD_PROGRESS,
    KIND_FRONTDOOR_NOTICE,
    KIND_PARENT_NOTICE,
    KIND_PEER_NOTICE,
    KIND_PROCESS_EXIT,
    KIND_TOOL_JOB_FINISHED,
    KIND_USER_DIRECT,
    KIND_WAKE_TIMER,
)

_LABEL_BY_KIND = {
    KIND_PARENT_NOTICE: '来自父节点',
    KIND_CHILD_PROGRESS: '来自子节点',
    KIND_CHILD_FINAL: '来自子节点',
    KIND_CHILD_ABNORMAL_PAUSE: '来自子节点',
    KIND_PEER_NOTICE: '来自同级节点',
    KIND_ACCEPTANCE_VERDICT: '来自验收节点',
    KIND_FRONTDOOR_NOTICE: '来自会话',
    KIND_USER_DIRECT: '来自用户',
    KIND_CHATBOX_DIRECT: '来自输入框',
    # 唤醒通知走「来自系统」这一档，不是漏填：`_PREFIX_RE` 只认这个家族里的标签，
    # 而 notice tail 的去重与被验节点的正文比对都靠 `strip_node_message_prefix` 剥这一行。
    # 给新 kind 起一个新前缀（例如「来自定时器」）会让剥前缀那条路认不出这行，
    # 于是同一份唤醒在尾块里既算"原文"又算"未消费通知"。
    KIND_WAKE_TIMER: '来自系统',
    # 进程退出与唤醒同属"来自系统"家族：前缀行必须落在 _PREFIX_RE 认识的标签里，
    # 否则尾块去重与剥前缀会认不出这条通知。
    KIND_PROCESS_EXIT: '来自系统',
    # 节点后台工具作业终态与进程退出同属"来自系统"家族：前缀行必须落在
    # _PREFIX_RE 认识的标签里，否则尾块去重与剥前缀会认不出这条通知。
    KIND_TOOL_JOB_FINISHED: '来自系统',
}

_PREFIX_RE = re.compile(
    r'^来自(?:父节点|子节点|同级节点|验收节点|会话|用户|输入框|系统)'
    r'(?:，ID是[^，\n]+)?，内容为：$'
)


def message_label(kind: str, *, system_relay: bool = False) -> str:
    if system_relay:
        return '来自系统'
    return _LABEL_BY_KIND.get(str(kind or '').strip(), '来自系统')


# 前门直接问哪个节点，就该由那个节点自己答，不必把话经父节点转到根节点再出口。
# 这句只挂在带 `payload.expects_reply` 的通知行上（运行时投递时写，模型传不了），
# 由渲染层每跳补：台账正文与 fingerprint 都不动，删掉这里等于摘掉这句。
FRONTDOOR_REPLY_TAIL = (
    'This message came from the front door and expects an answer on the message lane: '
    '`send_message(to="frontdoor", content=...)`. Text you write in your own turn does not '
    'reach the front door.'
)

# 同一机制的第三条车道：来信来自**别的会话**（不是本任务的归属会话）时，回投必须
# 用来信签名里的会话 id，`frontdoor` 只会回到任务归属会话、发信方收不到。与上面两条
# 尾句同机制：标记由运行时在投递时写进 `payload.reply_session_short_id`（模型传不了），
# 渲染时每跳重算，台账正文与 fingerprint 一字不动。
SESSION_REPLY_TAIL = (
    'This message came from session {short_id}, not from the session that owns this task. '
    'Answer it with `send_message(to="session:{short_id}", content=...)`; do not answer with '
    'to="frontdoor" — that reaches the task\'s owning session, not the sender.'
)

# 同一机制的第二条车道：chatbox（节点详情页输入框）来的消息要求回投到操作员
# 专属线程，而不是 frontdoor 会话。与 FRONTDOOR_REPLY_TAIL 一样按行上的 payload
# 标记每跳重算，台账正文与 fingerprint 一字不动。
CHATBOX_REPLY_TAIL = (
    "This message came from the Master's chat box on your node detail page and expects an "
    'answer in that same thread: `send_message(to="chatbox", content=...)`. Text you write '
    "in your own turn does not reach the Master's chat box."
)

# 验收镜像行的定位说明：正文是被验执行节点收到的原信，镜像行挂在验收节点信箱里，
# 验收方注入时若不加说明会把"发给被验节点的要求"误读成"发给验收方的新指令"。
# 与前两条尾句同机制：按行上的 `payload.mirrored_from` 每跳重算，台账正文与
# fingerprint 一字不动。
ACCEPTANCE_MIRROR_TAIL = (
    'This message was addressed to the inspected execution node while it waits for your '
    'verdict; the runtime mirrored it into your mailbox so you can judge with it in view. '
    'It is not a new instruction to you: if it changes the requirements, reject the current '
    'submission and tell the node to continue per this message; if it does not, keep verifying.'
)

# 未检验汇报的临时提示：发送方是执行节点、且它自己还挂着一颗检验（验收）节点时，这条
# 主动发来的消息是中途汇报，其中的结论/读数可能尚未被那颗检验节点判定。收件人（父节点）
# 若不加说明会把它当成"已完成的结果"直接汇总。与上面三条尾句同机制：标记由运行时在
# 投递时写进 `payload.source_awaits_inspection`（模型传不了），渲染时每跳重算，
# 台账正文与 fingerprint 一字不动。
SOURCE_AWAITS_INSPECTION_TAIL = (
    'The sender is an execution node that has an inspection (acceptance) node of its own. '
    'This is an interim report: its conclusions and numbers may not have been verified by '
    'that inspection node yet. Do not treat it as a verified final result, and do not fold '
    'it into a delivery before its own verdict arrives.'
)


def notification_mirrored_from(record: Any) -> str:
    """镜像行的来源标记：返回被验节点信箱里的原行 id，非镜像行返回空串。"""
    payload = record.get('payload') if isinstance(record, dict) else getattr(record, 'payload', None)
    if not isinstance(payload, dict):
        return ''
    return str(payload.get('mirrored_from') or '').strip()


def notification_is_acceptance_handoff(record: Any) -> bool:
    """验收交接单标记：执行节点提交待验交付时由运行时写入，模型无法声明。

    这一行只服务验收判定（指针 + 摘要），执行节点「发出」与验收节点「接收」两侧
    的节点详情都不列行、不计条数；台账与模型上下文照常保留。
    """
    payload = record.get('payload') if isinstance(record, dict) else getattr(record, 'payload', None)
    return bool(payload.get('acceptance_handoff')) if isinstance(payload, dict) else False


def notification_is_acceptance_verdict(record: Any) -> bool:
    """打回裁决行：验收节点判定本次提交不合格时由运行时投给被验节点。

    双方（验收节点「发出」、被验节点「接收」）的节点详情消息列表都不列行、不计
    条数——这类行现在改由「提交输出 / 验收结果」两区按裁决历史陈列。台账行、
    模型上下文与唤醒语义照常保留，过滤只发生在展示读数上。
    """
    if isinstance(record, dict):
        kind = str(record.get('kind') or '').strip()
    else:
        kind = str(getattr(record, 'kind', '') or '').strip()
    return kind == KIND_ACCEPTANCE_VERDICT


def notification_is_wait_graph_notice(record: Any) -> bool:
    """等待图兜底通知标记：强制唤醒停靠节点时由运行时写入，模型无法声明。

    这一行只服务被唤醒的那个节点（解释它为什么被叫醒），节点详情不列行、不计条数；
    台账、模型上下文与唤醒语义照常保留，过滤只发生在展示读数上。
    """
    payload = record.get('payload') if isinstance(record, dict) else getattr(record, 'payload', None)
    return bool(payload.get('wait_graph_notice')) if isinstance(payload, dict) else False


def notification_expects_reply(record: Any) -> bool:
    """通知行是否带「要求回投」标记：只读 payload，正文一个字都不参与判定。"""
    payload = record.get('payload') if isinstance(record, dict) else getattr(record, 'payload', None)
    return bool(payload.get('expects_reply')) if isinstance(payload, dict) else False


def notification_reply_via(record: Any) -> str:
    """通知行的回投车道标记：``chatbox`` 表示回投操作员线程，其余值不挂尾句。"""
    payload = record.get('payload') if isinstance(record, dict) else getattr(record, 'payload', None)
    if not isinstance(payload, dict):
        return ''
    value = str(payload.get('reply_via') or '').strip().lower()
    return value if value == 'chatbox' else ''


def notification_source_session_id(record: Any) -> str:
    """来信的发信会话短标识；只读 payload，存量行没有这个键读作空串。"""
    payload = record.get('payload') if isinstance(record, dict) else getattr(record, 'payload', None)
    if not isinstance(payload, dict):
        return ''
    return str(payload.get('source_session_short_id') or '').strip()


def notification_reply_session_id(record: Any) -> str:
    """来信要求的回投会话短标识；只在发信会话不是本任务归属会话时由运行时写。"""
    payload = record.get('payload') if isinstance(record, dict) else getattr(record, 'payload', None)
    if not isinstance(payload, dict):
        return ''
    return str(payload.get('reply_session_short_id') or '').strip()


# 待验交付交接单（执行节点 → 验收节点）的正文骨架：读写两侧共用这几个字面量，
# 免得「写的人改一句、解析的人按旧格式读」。`_acceptance_handoff_message` 造它，
# `parse_acceptance_handoff_body` 读它（节点详情「提交输出」区按它还原每次提交的
# 摘要与载荷 ref）。
ACCEPTANCE_HANDOFF_LEAD = '执行节点提交了新的待验交付。'
ACCEPTANCE_HANDOFF_REF_PREFIX = '待验提交结果载荷 ref：'
ACCEPTANCE_HANDOFF_SUMMARY_PREFIX = '提交摘要：'
ACCEPTANCE_HANDOFF_TAIL = '只判该 ref 指向的当前提交'


def parse_acceptance_handoff_body(message: Any) -> tuple[str, str]:
    """从交接单正文里取出 `(摘要, 载荷 ref)`；格式不认识时返回 ('', '')。"""
    text = str(message or '')
    if not text:
        return '', ''
    ref = ''
    for line in text.splitlines():
        if line.startswith(ACCEPTANCE_HANDOFF_REF_PREFIX):
            ref = line[len(ACCEPTANCE_HANDOFF_REF_PREFIX):].strip()
            break
    summary = ''
    summary_at = text.find(ACCEPTANCE_HANDOFF_SUMMARY_PREFIX)
    if summary_at >= 0:
        rest = text[summary_at + len(ACCEPTANCE_HANDOFF_SUMMARY_PREFIX):]
        tail_at = rest.find(ACCEPTANCE_HANDOFF_TAIL)
        if tail_at >= 0:
            rest = rest[:tail_at]
        summary = rest.strip()
    if ref in {'', '(none)'}:
        ref = ''
    if summary == '(empty)':
        summary = ''
    return summary, ref


MESSAGE_HISTORY_REPLY_GUIDE = (
    'To reply to a message below, call send_message(to=<reply_id>, content=...). '
    'reply_id is node:<id>, session:<short id>, chatbox, or frontdoor. '
    'An empty reply_id means there is no direct reply lane for that row; do not infer one '
    'from the `from` label.'
)


def notification_reply_id(record: Any) -> str:
    """Address to paste into ``send_message(to=...)`` when replying to a notice.

    Priority matches the live reply tails in :func:`render_node_message_text`:
    chatbox > cross-session session > node source > frontdoor. Acceptance verdicts
    carry their verifier's node id but that node cannot be messaged, so they get
    no address — rework goes through the acceptance loop, not ``send_message``.
    Both mailbox rows (objects with ``payload``) and archived ledger records
    (plain dicts) are accepted; the latter have no payload and fall back to
    ``source_node_id``.
    """
    if isinstance(record, dict):
        payload = record.get('payload')
        source_node_id = str(record.get('source_node_id') or '').strip()
        kind = str(record.get('kind') or '').strip()
    else:
        payload = getattr(record, 'payload', None)
        source_node_id = str(getattr(record, 'source_node_id', '') or '').strip()
        kind = str(getattr(record, 'kind', '') or '').strip()
    data = payload if isinstance(payload, dict) else {}
    if str(data.get('reply_via') or '').strip().lower() == 'chatbox':
        return 'chatbox'
    reply_session = str(data.get('reply_session_short_id') or '').strip()
    if reply_session:
        return f'session:{reply_session}'
    if kind == KIND_ACCEPTANCE_VERDICT:
        return ''
    if source_node_id:
        return source_node_id
    if data.get('expects_reply'):
        return 'frontdoor'
    return ''


def notification_source_awaits_inspection(record: Any) -> bool:
    """发送方是否「自己还挂着检验节点」：只读 payload，正文一个字都不参与判定。

    标记由运行时在投递时写入（`deliver_node_message`），模型无法声明；存量行没有这个
    键，读作假，于是渲染层对旧数据保持原样。
    """
    payload = record.get('payload') if isinstance(record, dict) else getattr(record, 'payload', None)
    return bool(payload.get('source_awaits_inspection')) if isinstance(payload, dict) else False


def render_node_message_text(
    *,
    kind: str,
    source_node_id: str = '',
    message: str,
    system_relay: bool = False,
    expects_reply: bool = False,
    reply_via: str = '',
    mirrored_from: str = '',
    source_awaits_inspection: bool = False,
    source_session_short_id: str = '',
    reply_session_short_id: str = '',
) -> str:
    body = str(message or '').strip()
    label = message_label(kind, system_relay=system_relay)
    # 前门来信没有发信节点，ID 位填发信会话的短标识（形状不变，`_PREFIX_RE` 照认）。
    source = str(source_node_id or '').strip() or str(source_session_short_id or '').strip()
    header = f'{label}，ID是{source}，内容为：' if source else f'{label}，内容为：'
    if not body:
        return header
    text = f'{header}\n{body}'
    reply_session = str(reply_session_short_id or '').strip()
    if reply_via == 'chatbox':
        text = f'{text}\n{CHATBOX_REPLY_TAIL}'
    elif reply_session:
        text = f'{text}\n{SESSION_REPLY_TAIL.format(short_id=reply_session)}'
    elif expects_reply:
        text = f'{text}\n{FRONTDOOR_REPLY_TAIL}'
    elif str(mirrored_from or '').strip():
        text = f'{text}\n{ACCEPTANCE_MIRROR_TAIL}'
    # 未检验提示与前三条并存而不是互斥：前三条讲「怎么回信」，这条讲「这条能不能当
    # 结论用」，同一行可以两者都成立（例如前门问进度、而发信节点还在等验收）。
    if source_awaits_inspection:
        text = f'{text}\n{SOURCE_AWAITS_INSPECTION_TAIL}'
    return text


def strip_node_message_prefix(text: Any) -> str:
    """Return the raw body when ``text`` is a rendered mailbox message.

    Only the exact one-line header is removed. A real user message that merely
    mentions a node in its body is left untouched.
    """
    value = str(text or '').strip()
    if not value:
        return ''
    first, separator, remainder = value.partition('\n')
    if separator and _PREFIX_RE.match(first.strip()):
        return remainder.strip()
    return value


__all__ = [
    'ACCEPTANCE_HANDOFF_LEAD',
    'ACCEPTANCE_HANDOFF_REF_PREFIX',
    'ACCEPTANCE_HANDOFF_SUMMARY_PREFIX',
    'ACCEPTANCE_HANDOFF_TAIL',
    'MESSAGE_HISTORY_REPLY_GUIDE',
    'message_label',
    'notification_is_acceptance_handoff',
    'notification_is_acceptance_verdict',
    'notification_mirrored_from',
    'notification_reply_id',
    'notification_reply_session_id',
    'notification_source_awaits_inspection',
    'notification_source_session_id',
    'notification_is_wait_graph_notice',
    'parse_acceptance_handoff_body',
    'render_node_message_text',
    'strip_node_message_prefix',
]
