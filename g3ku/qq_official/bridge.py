"""botpy-bound network runtime for the QQ official adapter.

This is the ONLY module that imports ``qq-botpy``, and it does so lazily, so
the rest of g3ku has no hard dependency on it. Everything on the g3ku side is
done through the generic External Agent API over loopback (see
``g3ku/qq_official/client.py``); this file only wires botpy events to that
client and QQ message posting back out.

Real-device seam: the botpy SDK surface is verified against ``qq-botpy==1.2.1`` —
``on_<event>`` handler dispatch, message field names (``group_openid``,
``author.user_openid``, ``guild_id``/``channel_id``/``id``/``content``), the
``attachments`` list on inbound messages (``content_type`` / ``url`` /
``filename`` — image and file payloads are downloaded and forwarded to
``/api/v1`` as ``data_base64`` attachments, see docs/architecture/external-agent-api.md
「回合契约」), and ``post_message`` / ``post_group_message`` /
``post_c2c_message`` / ``post_dms`` signatures. `GROUP_MESSAGE_CREATE` (the
platform's full-group-message event when the group grants「获取群内全部消息」)
is absent from that SDK release and upstream master; the bridge installs the
parser on ``ConnectionState`` before constructing the client, so the event
reaches ``on_group_message_create`` instead of being dropped as unknown. Outbound media uploads go
through ``file_data`` (base64) on the same `/files` routes: botpy's
``post_group_file`` / ``post_c2c_file`` wrappers only expose the ``url``
parameter, which the platform fetches itself (public reachability required),
so the bridge reuses the SDK's own ``Route`` and auth headers but posts the
upload on its own media client — the SDK's single ``Client(timeout=...)`` knob
(5s by default) applies to every API call including text messages, and an
upload needs a budget derived from the payload size instead. See
docs/architecture/external-agent-api.md「内置官方 QQ 适配器」.
IMPORTANT: ``Client.run()`` is a blocking entry point
(``loop.run_until_complete``) that raises ``RuntimeError: This event loop is
already running`` inside the web runtime's live loop — this bridge therefore
uses the async entry (``async with client: await client.start(...)``), sharing
the uvicorn loop so handlers can drive the loopback ``/api/v1`` client
directly. The remaining unknown is live QQ gateway behavior (credential
validation, intents/event subscription), which needs a real AppID/AppSecret.
All logic reachable without a QQ account (mapping, client, service,
provisioning, bridge wiring) is unit-tested elsewhere.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import mimetypes
import random
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
from loguru import logger

from g3ku.qq_official.client import ExternalApiClient
from g3ku.qq_official.group_history import (
    CONSUMED_RETENTION_DAYS,
    DEFAULT_HISTORY_MAX_GB,
    DEFAULT_SCAN_MAX_MINUTES,
    DEFAULT_SCAN_MIN_MINUTES,
    HISTORY_RETENTION_DAYS,
    GroupHistoryStore,
    group_history_root,
    list_group_histories,
)
from g3ku.qq_official.messages import (
    OUTBOUND_EVENT,
    bridge_id_for_app_id,
    external_key_for_c2c,
    external_key_for_group,
    external_key_for_guild,
    external_key_for_guild_dm,
    idempotency_key_for,
    is_deliverable_event,
    parse_external_key,
    render_qq_markdown,
)

StateCallback = Callable[[str, str], None]


class QqGatewaySessionEndedError(RuntimeError):
    """网关会话列表排空后的到期重登，不是故障。

    QQ 网关按约 1 小时用 close 4009（"Session timed out"）判 wss 会话过期，botpy
    于是把它那一份 ``_session_list`` 跑空；桥只跑一份列表（见 ``run_qq_official_bridge``
    的 ``ret_coro`` 注释），所以列表一空就得整体重登换新列表。实盘两个号各 36 次、
    间隔 60 分钟，服务层要把它和真崩溃分开记，否则折叠规则永远不生效、每小时往
    ``console.log`` 灌一份全栈，面板还每小时闪一次 ``error``。
    """


_BOTPY_TASK_PREFIX = "[botpy]"
_BOTPY_CORO_QUALNAMES = {
    "ConnectionSession._runner",
    "BotWebSocket.ws_connect",
    "BotWebSocket._send_heart",
    "Client._run_event",
}

# 入站附件上限，镜像 /api/v1 的双上限（``g3ku/runtime/api/external_v1.py``：
# 图片沿用 ``WEB_CEO_IMAGE_UPLOAD_MAX_BYTES``，其余文件类附件放宽到 20MiB）；
# 超限附件在服务端会被 413 拒绝，这里按 kind 预过滤并提前截断下载。
_MAX_INBOUND_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_INBOUND_FILE_BYTES = 20 * 1024 * 1024
_MAX_INBOUND_ATTACHMENTS = 4
# 入站合并窗：QQ 把用户"一起发的几条"拆成独立事件（实盘文本→文件 2.96~4.69s、
# 文本→图片 4.69s、附件→附件 0.45~0.79s）。首条若立即提交，回合在后续内容到达
# 前就已起跑，后面的文件只能由排队车道当下一轮输入。窗内同会话的消息合成一次
# 提交：正文按到达顺序拼接、附件合并。窗口从窗内首条起算 5s，尾条之后再等 1s，
# 最长 8s（用户连续发很多条时不会无限推迟）。
_INBOUND_COALESCE_SECONDS = 5.0
_INBOUND_COALESCE_QUIET_SECONDS = 1.0
_INBOUND_COALESCE_MAX_SECONDS = 8.0
# 随 @ 一起提交的未读区间上限（JSON 字符）。服务端 digest 正文上限是 512k，
# 这里留出块头与附件的余量：超了就从尾部保留、把丢弃区间报给模型，而不是让
# 整个 @ 提交被 413 拒掉。
_UNREAD_DIGEST_MAX_CHARS = 400_000
_MEDIA_DOWNLOAD_CHUNK_BYTES = 64 * 1024
# QQ 媒体 URL 在事件落地的那一瞬间不一定可读（实测同一条语音链接先失败、几分钟后
# 返回 200 audio/mp3），所以取一次不算数：允许一次短延时重试。
_ATTACHMENT_DOWNLOAD_MAX_ATTEMPTS = 2
_ATTACHMENT_DOWNLOAD_RETRY_DELAY_SECONDS = 1.5
# 出站附件：桥从本机签名媒体 URL 取字节的下载上限。超过即降级为签名链接文本，
# 不向平台发起必然失败的上传。这条闸门按**实测**的平台边界取值，而不是按平台文档：
# 文档写的是图片/语音 20MB、视频 30MB、文件 200MB 的软限制，实盘在同一发 `file_data`
# （base64）直传上，请求体到 10MiB 上下就被拒（文件档 9.7MiB 请求体回 500/850012，
# 图片档 15.7MiB 回 400/40093011，22.5MiB 起网关直接 413），文档那几档说的是回源/分片
# 道。回退的 `url` 道在这台机器上永远失败（签名链接是回环地址，QQ 服务器取不到），
# 所以 `file_data` 被拒就是这一发的终局，本地封顶比它紧一些换的是少挨一次 3~5 秒的注定失败往返。
_MAX_OUTBOUND_ATTACHMENT_BYTES = 10 * 1024 * 1024

# 媒体上传的预算不能借 SDK 那枚全局超时：``botpy.Client`` 的 timeout 默认 5 秒，套在桥
# 的每一个 API 请求上（文本消息也是它），且 ``http.request`` 对超时只打一条 WARNING 就返回
# ``None``。上传预算按请求体字节数推导——固定开销（握手与网关收下整段 base64 后落
# 媒体存储）加上按可接受的最低上行吞吐折算的传输时间；低于该吞吐就该判失败，而不是
# 无限等。固定开销这一档目前只有握手的实测（本机到 api.sgroup.qq.com 的 DNS+TLS
# 0.56s），网关落媒体要多久靠 ``qq-official file_data uploaded`` 逐发记录的实耗重定。
# 上限由上面的下载封顶决定：10MiB 原始文件的 base64 请求体约 13.3MiB，预算 42s，
# 且只发生在带附件的那一发上。
_MEDIA_UPLOAD_FIXED_BUDGET_SECONDS = 15.0
_MEDIA_UPLOAD_MIN_THROUGHPUT_BYTES_PER_SECOND = 512 * 1024

# 上传的失败是**单发级抖动**，不是持续故障：实测同一条入站（同一个 msg_id）连发三次，
# 中间那一发被平台 500/850012 拒掉，前后两发都成功；另一段 16:10:55 失败、16:10:57
# 的下一发就成功。1~3 秒的退避就覆盖得住这种抖动；持续几分钟的故障救不回来，那种
# 由失败回灌（ack 带 `attachment_failures`）交给模型决定。重试只在这一个函数里收口，
# 判定见 `_upload_media_data`：传输异常/超时、429、5xx、平台 code 850012 重试；
# 其余 4xx（40093011 档位过大、40093010、413）换一次结果一样，不重试。
_MEDIA_UPLOAD_MAX_ATTEMPTS = 3
_MEDIA_UPLOAD_RETRY_DELAYS = (1.0, 3.0)
# 一次 `deliver()` 内所有附件共用的退避预算：4 个文件最坏多花十几秒，而不是四倍。
# 预算耗尽时剩余附件只发一发，失败照常回灌。
_MEDIA_UPLOAD_RETRY_WAIT_BUDGET_SECONDS = 12.0

# 签名媒体链接指向回环地址时，平台的 url 回源道在这台机器上必然 400/40093010：
# 省掉这次注定失败、还要等 1~3 秒的往返，把失败原因如实交给回灌。
_LOOPBACK_MEDIA_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback_media_url(url: str) -> bool:
    try:
        host = str(urlparse(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOOPBACK_MEDIA_HOSTS

# SDK 那枚默认 5 秒的超时对**文本消息**太紧：实测群聊一发被动回复的 POST 会跑过 5 秒，
# SDK 于是吞掉超时返回 None，桥只能记一次「无回执」——平台其实收了（用户在群里看得到），
# 而出站幂等闸门为了不发第二份就把它按 `unconfirmed` 销账。日志窗口里这类无回执 2/74 发，
# 每次都让一份已经生成的回复变成"送达与否无从判断"。文本道不需要上传量级的预算，
# 但需要比握手（0.56s）宽出余量：取 15 秒，是 SDK 默认的 3 倍，也是上传固定开销那一档。
# 真卡住的 POST 最多占住这条会话的 pump 15 秒（pump 单会话串行），毒消息预算仍是 5 次。
_BRIDGE_HTTP_TIMEOUT_SECONDS = 15


def _media_upload_timeout(body_bytes: int) -> float:
    """一次 ``file_data`` 上传的读写预算（秒）；连接超时另按 5 秒判死。"""
    transfer = body_bytes / _MEDIA_UPLOAD_MIN_THROUGHPUT_BYTES_PER_SECOND
    return _MEDIA_UPLOAD_FIXED_BUDGET_SECONDS + transfer


# 语音转写进正文时带来源标记：不带标记，听错的语音和手打文字在模型眼里无法区分，
# 它就没办法说"你刚发的语音里那句我没听清"。识别失败另起一行措辞——把失败也写成
# "机器识别结果：" 等于让模型把一句失败说明当成用户说的话。
_VOICE_TRANSCRIPT_PREFIX = "用户语音，机器识别结果："
_VOICE_FAILURE_PREFIX = "用户语音，机器识别失败："
# 附件取不到时也要给用户留一句话：纯图片/文件消息在下载失败或超限时正文与附件都是空的，
# 没有这行就会在 on_incoming 的早退里整条消失（"发了东西然后什么都没有"）。只报名字与
# 形态，绝不把带签名的媒体 URL 写进模型正文。
_ATTACHMENT_FAILURE_PREFIX = "用户附件，机器取不到："

# QQ 官方附件的 content_type 是**类别词**而不是 MIME：实盘一条语音收到的是
# `['voice']`（18:05:42），而 `startswith("audio/")` 永远不命中它，语音于是
# 被当文件转发、从来进不了转写道。两种形状都认，因为别处仍可能给 MIME。
_AUDIO_CONTENT_TYPES = {"voice", "audio", "sound", "speech"}
_IMAGE_CONTENT_TYPES = {"image", "picture", "photo"}
_VIDEO_CONTENT_TYPES = {"video"}


def _content_kind(content_type: str) -> str:
    """'image' | 'audio' | 'video' | 'other' from whatever the platform put there."""
    value = str(content_type or "").strip().lower()
    if not value:
        return "other"
    if value in _AUDIO_CONTENT_TYPES or value.startswith("audio/"):
        return "audio"
    if value in _IMAGE_CONTENT_TYPES or value.startswith("image/"):
        return "image"
    if value in _VIDEO_CONTENT_TYPES or value.startswith("video/"):
        return "video"
    return "other"


def _declared_mime(content_type: str) -> str:
    """The label only when it actually is a MIME type; QQ sends category words
    there, and forwarding `'voice'` as a mime_type misleads the server-side
    descriptor and the file-name extension guess."""
    value = str(content_type or "").strip().lower()
    return value if "/" in value else ""


# 小表情/表情包在官方协议里是**正文里的占位符**：实测一条纯表情包消息的 content 就是
# ``<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">``（ext 是 base64 的 ``{"text":""}``），
# 真正的图在同一条消息的 attachments 里。原样转发会让模型和网页都读到一段协议标记。
_FACE_MARKUP_RE = re.compile(r'<faceType=\d+,faceId="[^"]*"(?:,ext="[^"]*")?>')
_FACE_PLACEHOLDER = "[表情]"


def _normalize_face_markup(text: str, *, has_image_attachment: bool) -> str:
    """Drop QQ face placeholders; keep one readable token when no image carries it."""
    if "<faceType=" not in text:
        return text
    replacement = "" if has_image_attachment else _FACE_PLACEHOLDER
    return _FACE_MARKUP_RE.sub(replacement, text).strip()


# 平台的图片档（file_type=1）只保证 png/jpg；gif 实测也能画成图片。其余栅格格式
# （实测 .webp 表情包）先转码再上传，否则平台按"任意文件"渲染/拒收。
_PLATFORM_IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")


def _platform_image_bytes(data: bytes) -> tuple[bytes, str]:
    """Transcode a raster image the platform image lane cannot render into png/gif.

    Returns ``(bytes, mime)``; an empty mime means the bytes go up unchanged.
    """
    if not data or data.startswith(_PLATFORM_IMAGE_MAGIC):
        return data, ""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - 没有 Pillow 时保持原字节
        return data, ""
    try:
        with Image.open(io.BytesIO(data)) as image:
            frames = int(getattr(image, "n_frames", 1) or 1)
            if frames > 1:
                images = []
                for index in range(frames):
                    image.seek(index)
                    images.append(image.convert("RGBA").convert("P", palette=Image.ADAPTIVE))
                output = io.BytesIO()
                images[0].save(
                    output, format="GIF", save_all=True, append_images=images[1:], loop=0
                )
                return output.getvalue(), "image/gif"
            output = io.BytesIO()
            image.convert("RGBA").save(output, format="PNG")
            return output.getvalue(), "image/png"
    except Exception as exc:  # noqa: BLE001 - 转码失败不该吞掉附件
        logger.warning("qq-official image transcode failed ({}); sending original bytes", exc)
        return data, ""


# 平台媒体上传接口把 ``file_name`` 定为「分片上传或者二进制上传时必填」。不带这一枚时
# 收件端只显示「未命名」，同一回合连发几份文件就无从区分（实盘 22 发 file_type=4 全走这
# 一档）。长度上限文档没给，收在一个明显不会触顶的量级：只截外显名，不动上传字节。
_MAX_UPLOAD_FILE_NAME_CHARS = 120
_UPLOAD_FILE_NAME_ILLEGAL = '\\/:*?"<>|'


def _upload_file_name(name: str) -> str:
    """外显名：剥掉路径与控制字符，把收件端存盘时非法的字符换成下划线，保住后缀。"""
    raw = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    raw = "".join(
        "_" if char in _UPLOAD_FILE_NAME_ILLEGAL else char
        for char in raw
        if char >= " " and char != "\x7f"
    ).strip()
    if not raw:
        return ""
    if len(raw) <= _MAX_UPLOAD_FILE_NAME_CHARS:
        return raw
    suffix = Path(raw).suffix
    if len(suffix) >= _MAX_UPLOAD_FILE_NAME_CHARS:
        return raw[:_MAX_UPLOAD_FILE_NAME_CHARS]
    stem = raw[: _MAX_UPLOAD_FILE_NAME_CHARS - len(suffix)].rstrip(" ")
    return f"{stem}{suffix}"


# pump 重连退避。SSE 流断开（服务端事件循环阻塞超过读超时、网络抖动、进程重启）
# 后必须自动重连：pump 一旦终结且不再重建，该会话的所有主动推送（心跳升级、
# cron 提醒、任务终态）都会永久滞留在服务端事件缓冲里，形成"能收不能发"的
# 僵尸渠道。旧实现只打一条日志就结束任务，注释承诺的 reconnect loop 并不存在。
_PUMP_RECONNECT_INITIAL_BACKOFF_SECONDS = 1.0
_PUMP_RECONNECT_MAX_BACKOFF_SECONDS = 60.0
# 同一条事件连续投递失败达到上限后跳过：投递失败不推进 seq，重连后服务端按
# last_seq 重放本条自动重试；但毒消息（如目标永久 4xx）不能把 pump 卡死在
# 同一条上，达到上限记 error 后放弃并继续消费后续事件。
_PUMP_DELIVER_MAX_ATTEMPTS = 5

# 群聊回复走平台的被动回复车道：入站 @消息的消息 id 在窗口内可以回它几发。不带
# ``msg_id`` 的形状按平台规则算**主动消息**，需要单独具备的「主动消息」权限——实盘群
# 目标没有它：每一次 POST 都被判 400 / code 40034105「主动消息失败, 无权限」，5 次投递
# 预算打穿后按 ``undeliverable`` 销账，形态是"网页有完整回复、群里什么都没有"（同形状
# 在单聊实测 66/66 发得出去，所以被动参数只给群聊这一条已经不通的车道）。两档上限都
# 抄平台口径：窗口 5 分钟、同一 msg_id 最多回 5 次，且相同 msg_id+msg_seq 重复发送会
# 失败——所以每一发换新 seq，超窗或回满就落回主动形状，而不是拿必然被拒的参数占住预算。
_PASSIVE_REPLY_WINDOW_SECONDS = 5 * 60.0
_PASSIVE_REPLY_MAX_PER_MESSAGE = 5
# 被动引用按目标数增长（一个群一条），LRU 兜住长期不再回复的键。
_PASSIVE_REF_TARGETS_MAX = 256

# 主动消息的额度：平台口径是单关系 20/qpm、每日 1000 条/目标。额度只对**主动形状**
# 计费——被动回复不占主动额度，所以下面这套节流只在没有窗口参数的那一发上生效。
# 每分钟留出余量（15 而不是 20）：平台同时还有 Bot 维度 60/qpm 与其它会话在共用。
_ACTIVE_SEND_PER_MINUTE = 15
_ACTIVE_SEND_PER_DAY = 1000
_ACTIVE_SEND_WINDOW_SECONDS = 60.0

# 不值得再花的投递预算：这几类失败重放多少次结果都一样，一次就够。
# 其余（网络、无回执、429、5xx、文案认不出的 4xx）照旧吃满 5 次预算。
_NON_RETRYABLE_SEND_KINDS = frozenset(
    {"passive_expired", "passive_exhausted", "passive_invalid", "active_denied", "quota_exhausted"}
)

# 桥侧周期 pending 对账：GET /outbox/pending 不再是启动一次性动作。服务端重启
# 落在 cron 触发与产出之间时，启动预热会扑空（账本尚空），滞留推送稍后才入账
# ——2026-09-14 23:00 定时日报正是这样丢掉的。周期对账为「有 pending 记录且无
# 存活 pump」的会话重建 pump，让 SSE 重放把账补齐。
_PENDING_RECONCILE_INTERVAL_SECONDS = 30.0
# outbox_id 维度投递历史（有界 LRU）：acked 集防服务端对账/重放副本重复投递；
# attempts 计数跨 seq 封顶同一 id 的总尝试次数（重放副本 seq 不同，per-seq
# failed_attempts 会对每个副本重新计数）；unconfirmed 集拦住「已发出但没等到回执」
# 那条的重放副本，见 ``DeliveryUnconfirmedError`` 与 pump 的出站幂等闸门。
_PUMP_OUTBOX_HISTORY_MAX_IDS = 1024


class DeliveryUnconfirmedError(RuntimeError):
    """渠道 API 无回执：请求已经写进这条连接，只是没等到响应。

    botpy 的 http 层把 ``asyncio.TimeoutError`` 转成一条 WARNING 后返回 ``None``，
    所以到这里已经分辨不出「没送达」与「送达了但回执丢了」。重放会给出第二份逐字
    相同的答案，因此 pump 把带 ``outbox_id`` 的这类失败记进投递历史并跳过后续副本；
    连接建立前的失败（``ClientConnectorError`` 一类）照旧走重放重试，不受这道闸影响。
    """


class MediaUploadError(RuntimeError):
    """一发附件投递的终态失败，带着可以原样回灌给模型的事实。

    ``stage`` 四档：``too_large``（本地 10MiB 封顶）/ ``download``（签名链接取不到
    字节）/ ``upload``（平台媒体上传被拒或没有回执）/ ``media_message``（拿到
    ``file_info`` 之后富媒体消息那一发失败）。``attempts`` 是这一发实际发了几次
    （含首次）；``http_status`` / ``platform_code`` / ``platform_message`` 只在平台
    给了对应读数时存在——传输异常那条只有异常文本。
    """

    def __init__(
        self,
        stage: str,
        message: str,
        *,
        http_status: int | None = None,
        platform_code: int | None = None,
        platform_message: str = "",
        attempts: int = 0,
    ) -> None:
        super().__init__(message)
        self.stage = str(stage or "upload")
        self.http_status = http_status
        self.platform_code = platform_code
        self.platform_message = str(platform_message or "")
        self.attempts = int(attempts or 0)


@dataclass(slots=True)
class DeliveryResult:
    """``deliver()`` 的回执：正文形状 + 需要回灌给模型的附件失败记录。

    附件失败不再只是日志里的一行：正文已经送达时模型看不到"文件没到"，也就没有
    机会重发或告知用户。``attachment_failures`` 由 pump 带进 outbox ack，服务端
    据此唤醒会话；条目形状见 ``_deliver_attachment`` 的失败记录。
    """

    shape: str = ""
    attachment_failures: list[dict[str, Any]] = field(default_factory=list)


def _platform_error_fields(payload: dict[str, Any] | None, text: str) -> tuple[int | None, str]:
    """从平台回包或 botpy 异常文本里取 ``(code, message)``；取不到就留空。"""
    if isinstance(payload, dict):
        try:
            code = int(payload.get("code"))
        except (TypeError, ValueError):
            code = None
        message = str(payload.get("message") or payload.get("msg") or "").strip()
        if message or code is not None:
            return code, message or str(text or "")[:200]
    raw = str(text or "")
    match = re.search(r"\b(\d{5,10})\b", raw)
    return (int(match.group(1)) if match else None), raw[:200]


def _upload_failure_parts(
    http_status: int | None, platform_code: int | None, platform_message: str
) -> str:
    """回灌与日志共用的一行平台读数，不带任何签名 URL。"""
    parts: list[str] = []
    if http_status is not None:
        parts.append(f"HTTP {http_status}")
    if platform_code is not None:
        parts.append(f"code={platform_code}")
    if platform_message:
        parts.append(f'"{platform_message}"')
    return " ".join(parts) or "transport error"


def _upload_failure_label(error: MediaUploadError) -> str:
    return _upload_failure_parts(
        error.http_status, error.platform_code, error.platform_message
    )


class ChannelSendError(RuntimeError):
    """渠道发送失败的归类，决定 pump 还要不要为这一发继续花投递预算。

    botpy 的 http 层把 HTTP 400 也抛成 ``ServerError``——只带平台文案、不带数字码，
    所以这里只能按文案认两类确定性失败（``passive_expired`` 窗口过期、
    ``active_denied`` 目标没有主动消息权限）。文案认不出的一律按 ``transient`` 处理：
    宁可多试几次，也不要把一次网络抖动判成永久失败。``rate_limited`` 是本地节流器
    自己抛的（还没发出去），同样可重试。
    """

    def __init__(
        self,
        kind: str,
        detail: str,
        *,
        shape: str = "",
        passive_window_open: bool = False,
    ) -> None:
        super().__init__(detail)
        self.kind = kind
        self.shape = str(shape or "").strip()
        self.passive_window_open = bool(passive_window_open)


# 平台文案里的确定性失败标记：认不出就不当确定性失败（见 ``ChannelSendError``）。
# botpy 的 http 层把 HTTP 400 也抛成不带数字码的 ``ServerError``，所以只能按文案认：
# - 40034128「回复消息失败，被动回复时间或者次数超过限制」：回满 5 次/超窗，重放无用；
# - 40034024「回复消息的msg_id无效或越权」：拿非 @ 群消息（或越权消息）当被动目标；
# - 40034005「回复消息msg_id已过期」：窗口过期。
# 40054005（重复 seq）不在此列：桥每次调用 ``_passive_reply_kwargs`` 都递增 seq，
# 重放会换新 seq，重试是对的。
_ACTIVE_DENIED_MARKERS = ("无权限",)
_PASSIVE_EXHAUSTED_MARKERS = ("被动回复", "次数")
_PASSIVE_INVALID_MARKERS = ("无效或越权",)
_PASSIVE_EXPIRED_MARKERS = ("msg_id", "过期")


def _classify_send_failure(exc: Exception) -> str:
    text = str(exc)
    if any(marker in text for marker in _ACTIVE_DENIED_MARKERS):
        return "active_denied"
    lowered = text.lower()
    if all(marker in lowered for marker in _PASSIVE_EXHAUSTED_MARKERS):
        return "passive_exhausted"
    if any(marker in lowered for marker in _PASSIVE_INVALID_MARKERS):
        return "passive_invalid"
    if all(marker in lowered for marker in _PASSIVE_EXPIRED_MARKERS):
        return "passive_expired"
    return "transient"


# 平台对 markdown 形状的拒绝（``Markdown参数…`` / ``markdown内容…`` 一族文案）。
# 这是唯一一类"同一份正文换成纯文本形状就可能发出去"的平台拒绝。
_MARKDOWN_REJECTION_MARKERS = ("markdown",)


def _is_markdown_rejection(exc: Exception) -> bool:
    lowered = str(exc).lower()
    return any(marker in lowered for marker in _MARKDOWN_REJECTION_MARKERS)


def _send_failure(kind: str, external_key: str, exc: Exception, passive: dict[str, Any]) -> ChannelSendError:
    """分档平台异常并落那条 `send failed` 日志，返回要抛的异常（调用方 raise）。"""
    failure = _classify_send_failure(exc)
    logger.warning(
        "qq-official send failed kind={} shape={} target={} ({})",
        failure,
        "passive" if passive else "active",
        external_key,
        str(exc)[:200],
    )
    return ChannelSendError(
        failure,
        f"{kind} send failed ({failure}): {exc}",
        shape="passive" if passive else "active",
        passive_window_open=bool(passive),
    )


def _lru_remember(mapping: "OrderedDict[str, Any]", key: str, value: Any = None, *, limit: int = _PUMP_OUTBOX_HISTORY_MAX_IDS) -> None:
    """Bounded LRU write: remember ``key`` and evict the oldest beyond limit."""
    mapping[key] = value
    mapping.move_to_end(key)
    while len(mapping) > max(1, int(limit)):
        mapping.popitem(last=False)


@dataclass(slots=True)
class _SendPacer:
    """按目标给**主动**消息计数并节流。

    被动回复不占主动额度，所以只有拿不到窗口参数的那一发才过这里。撞到分钟档就抛
    ``rate_limited``（pump 按重连退避重试，天然不会齐发）；撞到日档是 ``quota_exhausted``
    ——那条今天没机会了，不该继续烧预算。
    """

    windows: dict[str, list[float]] = field(default_factory=dict)
    daily: dict[str, list] = field(default_factory=dict)

    def _prune(self, target: str, now: float) -> list[float]:
        recent = [stamp for stamp in self.windows.get(target, []) if now - stamp < _ACTIVE_SEND_WINDOW_SECONDS]
        self.windows[target] = recent
        return recent

    def _today(self, target: str) -> list:
        day = time.strftime("%Y-%m-%d")
        entry = self.daily.get(target)
        if not isinstance(entry, list) or entry[0] != day:
            entry = [day, 0]
            self.daily[target] = entry
        return entry

    def check(self, target: str) -> str:
        """返回 "" 表示可以发；否则返回该拒绝的 kind。"""
        now = time.monotonic()
        if len(self._prune(target, now)) >= _ACTIVE_SEND_PER_MINUTE:
            return "rate_limited"
        if int(self._today(target)[1]) >= _ACTIVE_SEND_PER_DAY:
            return "quota_exhausted"
        return ""

    def record(self, target: str) -> None:
        now = time.monotonic()
        self._prune(target, now).append(now)
        entry = self._today(target)
        entry[1] = int(entry[1]) + 1


@dataclass(slots=True)
class _BridgeDeliveryState:
    """一个号的投递账本，活过一轮 QQ 网关登录。

    账本必须比桥活得久，因为「这条已经送过了」的证据在别的地方一律留不住：服务端
    的事件缓冲（`g3ku.runtime.external_events` 的 hub）长在 web 进程里，桥重登不动
    它；账本的 ack 墓碑每小时随 `compact_outbox` 落盘，桥侧也拿不到持久读数。账本
    长在桥的闭包里时，每次重登都同时抹掉游标与去重集，于是新 pump 只能以
    ``last_seq=0`` 连上 SSE，缓冲里整段历史被重新交给桥——已投递且已销账的回复再投
    一遍（实盘 2026-10-12：03:29:14 网关到期重登，03:59:50 一次 `pump connecting
    last_seq=0` 打出三条 `qq-official delivered`，其中两条是 02:33:43 与 02:40:12
    已 ack 过的回答；账本里那一会话只剩 03:59:48 那一条 `reply.final`）。
    """

    # external_key -> session_id
    sessions: dict[str, str] = field(default_factory=dict)
    # session_id -> 本号最后一次成功投递（或判定跳过）的 hub seq
    seqs: dict[str, int] = field(default_factory=dict)
    # outbox_id 维度投递历史：acked 集跳过对账/重放产生的已销账副本；attempts 跨
    # seq 封顶同一 id 的总投递尝试（毒消息副本不随每份新 seq 重新获得完整预算）；
    # unconfirmed 集是「这条已经发过一份、只是没拿到回执」的凭据，重放副本据此不再
    # 第二次 POST（代价是该条可能真空未达，换掉的是每条无回执都可能翻倍）。
    acked_outbox_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    outbox_attempts: OrderedDict[str, int] = field(default_factory=OrderedDict)
    unconfirmed_outbox_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    # external_key -> [入站消息 id, 下一个 msg_seq, 被动窗口截止（monotonic 秒）]
    passive_refs: OrderedDict[str, list] = field(default_factory=OrderedDict)
    # 主动消息的分钟档与日档计数（被动回复不过这里）
    pacer: _SendPacer = field(default_factory=_SendPacer)
    # 本号 Master openid 集合（小写）：service.sync 与桥共享、跨登录存活。owner
    # 变更由 sync 直接刷新而不重启桥；群历史 is_master 读它，不读启动拷贝。
    owner_ids: set[str] = field(default_factory=set)


_DELIVERY_STATES: dict[str, _BridgeDeliveryState] = {}


def bridge_delivery_state(bridge_id: str) -> _BridgeDeliveryState:
    """按 bridge_id 取该号的投递账本（一个 AppID 一份，号与号之间不共享）。"""
    key = str(bridge_id or "")
    state = _DELIVERY_STATES.get(key)
    if state is None:
        state = _BridgeDeliveryState()
        _DELIVERY_STATES[key] = state
    return state


def reset_bridge_delivery_state() -> None:
    """Test hook: 丢掉所有号的账本（进程级状态需要这条隔离缝，同
    ``external_events.reset_session_event_hubs``）。"""
    _DELIVERY_STATES.clear()


def _note_passive_ref(state: _BridgeDeliveryState, external_key: str, event_id: Any) -> None:
    """记下入站消息 id——它是这一轮所有回复的被动窗口凭据。

    消息 id 此前只用来拼幂等键，用完就丢，于是每一发回复都只能以主动消息形状发出。
    """
    msg_id = str(event_id or "").strip()
    if not msg_id:
        return
    _lru_remember(
        state.passive_refs,
        external_key,
        [msg_id, 1, time.monotonic() + _PASSIVE_REPLY_WINDOW_SECONDS],
        limit=_PASSIVE_REF_TARGETS_MAX,
    )


def _passive_reply_kwargs(
    state: _BridgeDeliveryState, kind: str, external_key: str
) -> dict[str, Any]:
    """取这一发的被动回复参数；不给就是主动形状（平台按主动消息判，要权限）。

    每发换新 ``msg_seq``：相同的 msg_id+msg_seq 重复发送会被平台拒掉，而投递失败后
    pump 的重放正是"同一 msg_id 的下一发"。窗口外或回满上限时把这条引用摘掉。
    """
    if kind != "group":
        return {}
    ref = state.passive_refs.get(external_key)
    if not isinstance(ref, list):
        return {}
    msg_id, next_seq, deadline = ref
    if time.monotonic() >= float(deadline) or int(next_seq) > _PASSIVE_REPLY_MAX_PER_MESSAGE:
        state.passive_refs.pop(external_key, None)
        return {}
    ref[1] = int(next_seq) + 1
    return {"msg_id": str(msg_id), "msg_seq": int(next_seq)}


def _gate_active_send(
    state: _BridgeDeliveryState, kind: str, external_key: str, passive: dict[str, Any]
) -> None:
    """主动形状的那一发先过额度闸；被动回复不占主动额度，直接放行。"""
    if passive or kind not in ("group", "c2c"):
        return
    blocked = state.pacer.check(external_key)
    if blocked:
        raise ChannelSendError(
            blocked,
            f"active send {blocked} for {external_key}",
            shape="active",
            passive_window_open=False,
        )


def _is_botpy_task(task: asyncio.Task) -> bool:
    """True for tasks botpy spawned on the shared loop.

    botpy creates its runner/heartbeat/websocket receive loops with
    ``ensure_future`` / ``create_task`` and never cancels them: on a bridge
    stop they would keep the QQ websocket alive. Detection: the ``[botpy]``
    task-name prefix (event handler tasks), the known botpy coroutine
    qualnames, or a coroutine defined inside the ``botpy`` package.
    """
    if task is asyncio.current_task():
        return False
    if str(task.get_name() or "").startswith(_BOTPY_TASK_PREFIX):
        return True
    coro = task.get_coro()
    if str(getattr(coro, "__qualname__", "") or "") in _BOTPY_CORO_QUALNAMES:
        return True
    filename = str(getattr(getattr(coro, "cr_code", None), "co_filename", "") or "")
    if not filename:
        return False
    return "botpy" in {part.lower() for part in filename.replace("\\", "/").split("/")}


def _create_media_client() -> httpx.AsyncClient:
    """Dedicated client for downloading inbound QQ media (separate from the
    loopback /api/v1 client so a slow CDN never blocks turn submission)."""
    return httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0), follow_redirects=True)


async def _download_attachment_bytes(
    client: httpx.AsyncClient, url: str, *, max_bytes: int
) -> bytes | None:
    """Fetch one attachment; ``None`` on transport errors, non-200, or when the
    stream exceeds the per-kind /api/v1 cap.

    QQ media URLs are not always readable at the instant the event lands: a voice
    note that failed here with an empty exception string at 17:40:55 returned
    ``200 audio/mp3`` when the same URL was fetched minutes later. One retry is
    therefore part of the contract, not a nicety — without it a pure voice message
    degrades into nothing at all.
    """
    data, _failure = await _download_attachment_bytes_with_reason(
        client, url, max_bytes=max_bytes
    )
    return data


async def _download_attachment_bytes_with_reason(
    client: httpx.AsyncClient, url: str, *, max_bytes: int
) -> tuple[bytes | None, str]:
    """同 ``_download_attachment_bytes``，但把失败档位带出来。

    返回 ``(bytes, "")`` 或 ``(None, "too_large" | "download")``。出站附件要区分
    「本地 10MiB 封顶」与「签名链接取不到」——前者模型该压小或换文件，后者可以
    重发一次碰运气。
    """
    for attempt in range(1, _ATTACHMENT_DOWNLOAD_MAX_ATTEMPTS + 1):
        try:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    logger.warning(
                        "qq-official attachment download returned status {} for {}",
                        response.status_code,
                        url,
                    )
                    return None, "download"
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes(_MEDIA_DOWNLOAD_CHUNK_BYTES):
                    total += len(chunk)
                    if total > max_bytes:
                        logger.warning(
                            "qq-official attachment exceeds {} bytes and was skipped: {}",
                            max_bytes,
                            url,
                        )
                        return None, "too_large"
                    chunks.append(chunk)
                return b"".join(chunks), ""
        except httpx.HTTPError as exc:
            # 异常类型必须进日志：h11 送上来的 httpx.HTTPError 可以有空 __str__，
            # 只打 {} 会留一条读不出任何信息的 WARNING（实盘就是这样）。
            if attempt >= _ATTACHMENT_DOWNLOAD_MAX_ATTEMPTS:
                logger.warning(
                    "qq-official attachment download failed for {}: {}: {}",
                    url,
                    type(exc).__name__,
                    exc,
                )
                return None, "download"
            logger.info(
                "qq-official attachment download attempt {} failed ({}: {}); retrying in {:.1f}s",
                attempt,
                type(exc).__name__,
                exc,
                _ATTACHMENT_DOWNLOAD_RETRY_DELAY_SECONDS,
            )
            await asyncio.sleep(_ATTACHMENT_DOWNLOAD_RETRY_DELAY_SECONDS)
    return None, "download"


def _attachment_name(item: Any, content_type: str) -> str:
    name = str(getattr(item, "filename", "") or "").strip()
    if name:
        return name
    extension = mimetypes.guess_extension(content_type) or ".png"
    attachment_id = str(getattr(item, "id", "") or "").strip() or "image"
    return f"qq-{attachment_id}{extension}"


async def _collect_attachments(
    media_client: httpx.AsyncClient, message: Any
) -> tuple[list[dict[str, str]], list[str]]:
    """Download the attachments referenced by a botpy message.

    Returns ``(/api/v1 attachment payloads, voice transcript lines)``.

    botpy exposes ``message.attachments`` items with ``content_type`` / ``url``
    / ``filename`` / ``id``. All items with absolute http(s) URLs are
    forwarded: ``image/*`` as ``kind:"image"``, everything else (documents,
    archives, ...) as ``kind:"file"`` — the server stores non-image files and
    surfaces them to the model as local-path notes. Failures degrade to
    text-only delivery; a message that is *only* attachments and yields nothing
    is named and submitted by ``on_incoming`` instead of being dropped.

    ``audio/*`` is the exception: forwarded as a file it reaches the model as
    one local-path line and the utterance itself is lost, so when local
    speech-to-text is ready the bytes are transcribed here and the text is
    returned instead of an attachment. Enabled but not installed yet -- a fresh
    device whose first voice arrives over QQ before anyone opened the composer --
    asks the engine for the artifacts in the background and keeps this clip on the
    file lane, because a turn must not wait minutes on a download. With
    speech-to-text switched off, audio keeps its old file treatment
    byte-for-byte and nothing is fetched: the switch is the operator's permission,
    not a suggestion, and the feature must never make an existing deployment see
    less than it used to.
    """
    from g3ku.stt import engine as stt_engine

    payloads: list[dict[str, str]] = []
    voice_lines: list[str] = []
    raw_items = list(getattr(message, "attachments", None) or [])
    if raw_items:
        # 平台到底给什么 content_type 只能这样看见：语音这条道的所有判据都挂在它上面，
        # 而事件本身不落在任何日志里（17:40 那次"没反应"事后无从区分"事件没到"与
        # "附件取不到"）。
        logger.info(
            "qq-official message {} carries {} attachment(s): {}",
            getattr(message, "id", ""),
            len(raw_items),
            [str(getattr(item, "content_type", "") or "") for item in raw_items],
        )
    if not raw_items:
        return payloads, voice_lines
    try:
        stt_ready = await stt_engine.inbound_voice_enabled()
    except Exception as exc:
        # 读配置只是想知道"要不要转写"，它不该把整条附件道打死：读不到就按 STT 不可用
        # 处理，音频照旧作为文件转发（与下载失败同一档降级）。没有配置的设备（CI 上没有
        # `.g3ku/config.json`）以前是九条附件用例一起抛在这里。
        logger.warning(
            "qq-official inbound STT gate unavailable ({}); forwarding attachments as files",
            type(exc).__name__,
        )
        stt_ready = False
    for item in raw_items:
        if len(payloads) >= _MAX_INBOUND_ATTACHMENTS:
            logger.warning(
                "qq-official message {} carries more than {} attachments; extras skipped",
                getattr(message, "id", ""),
                _MAX_INBOUND_ATTACHMENTS,
            )
            break
        content_type = str(getattr(item, "content_type", "") or "").strip().lower()
        url = str(getattr(item, "url", "") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            continue
        kind = _content_kind(content_type)
        if kind == "other":
            filename = str(getattr(item, "filename", "") or "").strip()
            kind = _content_kind(str(mimetypes.guess_type(filename)[0] or ""))
        is_image = kind == "image"
        is_audio = kind == "audio"
        max_bytes = _MAX_INBOUND_IMAGE_BYTES if is_image else _MAX_INBOUND_FILE_BYTES
        data = await _download_attachment_bytes(media_client, url, max_bytes=max_bytes)
        if not data:
            if is_audio and stt_ready:
                # 纯语音消息取不到字节时，正文与附件都是空的，on_incoming 会直接早退
                # ——用户端就是"发了东西然后什么都没有"。留下一行失败说明，回合照常提交。
                voice_lines.append(f"{_VOICE_FAILURE_PREFIX}语音附件下载失败")
            continue
        if not is_audio and stt_engine.is_voice_payload(data):
            # 标签不可信时按字节兜底：语音条的真身是腾讯 silk，content_type 却
            # 可能是 'voice' 之外的任何东西（含留空）。
            is_audio = True
        if is_audio and stt_ready:
            # 'voice' 不是 MIME，直接拿去猜扩展名会得到 .png（语音条被命名成图片）。
            name = _attachment_name(item, _declared_mime(content_type) or "audio/wav")
            result = await stt_engine.transcribe_bytes(
                data, filename=name, mime_type=_declared_mime(content_type), source="qq-voice"
            )
            if result.ok and result.text:
                voice_lines.append(f"{_VOICE_TRANSCRIPT_PREFIX}{result.text}")
                if result.wav_bytes:
                    # 让用户能回放原语音。存的必须是引擎解码后的 WAV 而不是收到的
                    # 字节：QQ 语音条是腾讯 silk，浏览器播不出来。
                    payloads.append(
                        {
                            "kind": "audio",
                            "name": f"{Path(name).stem or 'qq-voice'}.wav",
                            "mime_type": "audio/wav",
                            "data_base64": base64.b64encode(result.wav_bytes).decode("ascii"),
                        }
                    )
            else:
                logger.warning(
                    "qq-official voice {} was not transcribed: {} ({})",
                    name,
                    result.error_code,
                    result.error,
                )
                voice_lines.append(
                    f"{_VOICE_FAILURE_PREFIX}{result.error or result.error_code}"
                )
            continue
        # 未就绪不代表这台机器不打算就绪：渠道语音是新设备第一次碰到那 157 MB 的入口。
        # 在这里提一次后台取得（单飞、冷却、开关都归引擎判），这一条仍按文件车道走——
        # 下载要几分钟，一个回合不能等它，下一条语音就能转写。
        if is_audio:
            await stt_engine.request_provisioning(source="qq-voice")
        # 走文件车道时同理：类别词不能当 MIME 用，扩展名要按识别出的媒体形态兜。
        declared = _declared_mime(content_type)
        # 猜扩展名用可猜的 MIME（guess_extension('audio/x-silk') 是 None → 会退回 .png）；
        # 对外声明的 mime_type 仍只在真是 MIME 时才填。
        fallback_mime = declared or ("audio/wav" if is_audio else "application/octet-stream")
        payloads.append(
            {
                "kind": "image" if is_image else "file",
                "name": _attachment_name(item, fallback_mime),
                "mime_type": declared or "application/octet-stream",
                "data_base64": base64.b64encode(data).decode("ascii"),
            }
        )
    return payloads, voice_lines


_MENTION_TAG_RE = re.compile(r"<@!?([A-Za-z0-9_=-]{8,128})>")
_MENTION_PROBE_REMAINING = 50


def _content_mention_ids(content: Any) -> set[str]:
    return {match.group(1) for match in _MENTION_TAG_RE.finditer(str(content or ""))}


def _mention_ids_of(item: Any) -> set[str]:
    """一条 mention 上可能同时挂着群内 openid 与全局 bot id，全部收下再判。

    平台给机器人 mention 的 ``member_openid`` 与 ``me().id`` 不一定同一命名空间；
    只取第一个命中的属性会让正文 id 与 mentions id 对不上，差集规则把别的机器人
    当成自己。
    """
    ids: set[str] = set()
    for attr in ("member_openid", "user_openid", "id", "union_openid"):
        value = str(getattr(item, attr, "") or "").strip()
        if value:
            ids.add(value)
    return ids


def _message_mention_ids(message: Any) -> set[str]:
    ids: set[str] = set()
    for item in list(getattr(message, "mentions", None) or []):
        ids.update(_mention_ids_of(item))
    return ids


def _short_mention_id(value: Any) -> str:
    text = str(value or "").strip()
    return text[-6:] if len(text) > 6 else text


def _is_bot_mentioned(message: Any) -> bool:
    """无身份时的快速判据：``content`` 里的 <@id> 减去 ``mentions``。

    全量档的 ``mentions`` 可能包含机器人自身，单靠差集会漏；生产路径必须用
    ``_bot_mention_ids(..., bot_id=..., bot_name=...)``。本函数只保留给无身份
    场景，唯一 bot mention 时按兜底判真。@all 不是直接 @，不走进这条判据。
    """
    return bool(_bot_mention_ids(message))


def _bot_mention_ids(
    message: Any,
    *,
    bot_id: str = "",
    bot_name: str = "",
) -> set[str]:
    content_ids = _content_mention_ids(getattr(message, "content", ""))
    mention_ids = _message_mention_ids(message)
    found = content_ids - mention_ids
    normalized_bot_id = str(bot_id or "").strip()
    normalized_bot_name = str(bot_name or "").strip()
    if normalized_bot_id and normalized_bot_id in content_ids:
        found.add(normalized_bot_id)
    bot_mention_groups: list[set[str]] = []
    for item in list(getattr(message, "mentions", None) or []):
        if not bool(getattr(item, "bot", False)):
            continue
        ids = _mention_ids_of(item)
        if not ids:
            continue
        bot_mention_groups.append(ids)
        username = str(getattr(item, "username", "") or "").strip()
        id_match = bool(normalized_bot_id and normalized_bot_id in ids)
        name_match = bool(
            normalized_bot_name
            and username
            and username.casefold() == normalized_bot_name.casefold()
        )
        if id_match or name_match:
            found.update(ids)
            continue
        if normalized_bot_name and username and username.casefold() != normalized_bot_name.casefold():
            # 明确是另一个机器人：正文与 mentions 的 id 命名空间不一致时，差集
            # 也可能把它错算成自己。平台昵称对不上就不认。
            found.difference_update(ids)
    if not normalized_bot_id and not normalized_bot_name and not found and len(bot_mention_groups) == 1:
        # 身份完全拿不到时才按「唯一被 @ 的机器人」兜底；已知身份后绝不再猜，
        # 否则同群第二个机器人会把本机叫醒。
        found.update(bot_mention_groups[0])
    return found


def _mention_label_map(message: Any, *, bot_ids: set[str], bot_name: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    for raw in list(getattr(message, "raw_mentions", None) or []):
        if not isinstance(raw, dict):
            continue
        ids = {
            str(raw.get(attr) or "").strip()
            for attr in ("member_openid", "user_openid", "id", "union_openid")
        } - {""}
        if not ids:
            continue
        username = str(raw.get("username") or "").strip()
        label = username or ("机器人" if bool(raw.get("bot")) else "成员")
        for mention_id in ids:
            labels[mention_id] = label
    for item in list(getattr(message, "mentions", None) or []):
        ids = _mention_ids_of(item)
        if not ids:
            continue
        username = str(getattr(item, "username", "") or "").strip()
        label = username or ("机器人" if bool(getattr(item, "bot", False)) else "成员")
        for mention_id in ids:
            labels.setdefault(mention_id, label)
    for item in bot_ids:
        labels[item] = str(bot_name or "").strip() or "机器人"
    return labels


def _normalize_mention_tags(message: Any, *, bot_ids: set[str], bot_name: str) -> str:
    labels = _mention_label_map(message, bot_ids=bot_ids, bot_name=bot_name)
    text = str(getattr(message, "content", "") or "")
    for mention_id, label in sorted(labels.items(), key=lambda pair: len(pair[0]), reverse=True):
        text = text.replace(f"<@!{mention_id}>", f"@{label}").replace(f"<@{mention_id}>", f"@{label}")
    # 最后兜底：不把任何原始 openid 形状的 @ 标记留给模型或历史文件。
    return re.sub(r"<@!?[A-Za-z0-9_=-]{8,128}>", "@成员", text).strip()


def _enrich_group_message(message: Any, payload: dict[str, Any]) -> Any:
    """botpy 的 GroupMessage 只保留 member_openid；补回昵称、角色与原始上下文。"""
    author = payload.get("author") if isinstance(payload, dict) else None
    if isinstance(author, dict) and getattr(message, "author", None) is not None:
        for attr in ("username", "member_role", "id", "bot"):
            value = author.get(attr)
            if value not in (None, ""):
                try:
                    setattr(message.author, attr, value)
                except Exception:  # noqa: BLE001 - 只做尽力增强，不阻断消息
                    pass
    if isinstance(payload, dict):
        raw_mentions = payload.get("mentions")
        if isinstance(raw_mentions, list):
            try:
                message.raw_mentions = list(raw_mentions)
            except Exception:  # noqa: BLE001
                pass
            for item, raw in zip(list(getattr(message, "mentions", None) or []), raw_mentions):
                if not isinstance(raw, dict):
                    continue
                for attr in ("id", "username", "bot", "member_openid", "user_openid", "union_openid"):
                    value = raw.get(attr)
                    if value not in (None, ""):
                        try:
                            setattr(item, attr, value)
                        except Exception:  # noqa: BLE001
                            pass
        try:
            message.msg_elements = list(payload.get("msg_elements") or [])
            message.message_scene = dict(payload.get("message_scene") or {})
        except Exception:  # noqa: BLE001
            pass
    return message


def _install_botpy_group_message_parser() -> bool:
    """qq-botpy 1.2.1 没有 ``GROUP_MESSAGE_CREATE`` 的解析器。

    群管理里把「机器人可获取的群聊消息范围」设成「获取群内全部消息」后，平台把
    该群所有消息（含 @ 机器人的消息）改走 ``GROUP_MESSAGE_CREATE``，不再发
    ``GROUP_AT_MESSAGE_CREATE``。SDK 的网关对未知事件只打一行
    ``_parser unknown event group_message_create.`` 就丢弃，于是全量档下群聊整条
    静默。PyPI 上 qq-botpy 的最后一版就是 1.2.1，上游 master 也没有这个解析器，
    因此在桥里补一个（上游以后加了就跳过）。intent 不用改：该事件属于
    ``GROUP_AND_C2C_EVENT``（1<<25），现有 ``public_messages=True`` 已覆盖。

    ``GROUP_AT_MESSAGE_CREATE`` 也换成同一套带昵称/角色的解析器：只修全量事件
    时，切回「最近 10 条」档昵称又会丢。
    """
    try:
        from botpy.connection import ConnectionState
        from botpy.message import GroupMessage
    except Exception:  # noqa: BLE001 - 单测里的假 botpy 没有 connection 子模块
        return False
    if getattr(ConnectionState, "_g3ku_enriched_group_parser", False):
        return False

    def parse_group_message_create(self, payload):
        data = payload.get("d", {}) if isinstance(payload, dict) else {}
        message = _enrich_group_message(
            GroupMessage(self.api, payload.get("id", None), data), data
        )
        self._dispatch("group_message_create", message)

    def parse_group_at_message_create(self, payload):
        data = payload.get("d", {}) if isinstance(payload, dict) else {}
        message = _enrich_group_message(
            GroupMessage(self.api, payload.get("id", None), data), data
        )
        self._dispatch("group_at_message_create", message)

    ConnectionState.parse_group_message_create = parse_group_message_create
    ConnectionState.parse_group_at_message_create = parse_group_at_message_create
    ConnectionState._g3ku_enriched_group_parser = True
    return True


@dataclass
class _InboundBatch:
    """合并窗内同一会话的入站消息（提交前只存在于内存）。"""

    first_at: float
    last_at: float
    texts: list[str] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)
    event_ids: list[str] = field(default_factory=list)
    sender: dict[str, str] = field(default_factory=dict)
    chat_type: str = ""


def _batch_idempotency_key(event_ids: list[str]) -> str:
    """窗内全部事件 id 决定幂等键：同一批重投（平台重放）才不会绕过服务端去重。

    单条消息沿用 ``qq-<id>`` 的既有形状；多条合并时取窗口内全部 id 的摘要，
    避免拿首/尾单条 id 当键——那会让同批重投在服务端被当成新消息。
    """
    ids = [str(item or "").strip() for item in event_ids if str(item or "").strip()]
    if not ids:
        return ""
    if len(ids) == 1:
        return idempotency_key_for(ids[0])
    digest = hashlib.sha1("\x1f".join(ids).encode("utf-8")).hexdigest()[:24]
    return f"qq-batch-{digest}"


def _limited_unread_rows(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int] | None]:
    """未读区间超预算时只保留尾部，并说清丢了哪一段。

    未读是随 @ 消息一起提交的，服务端有 512k 字符上限；整段超限会让这一发直接
    413，等于 @ 消息也发不出去。所以丢前段、留最近的（模型最可能需要回应的），
    丢弃区间写进 ``omitted``，服务端把它渲染进块头——不静默丢内容。
    """
    if not rows:
        return [], None
    kept: list[dict[str, Any]] = []
    used = 0
    index = len(rows) - 1
    while index >= 0:
        cost = len(json.dumps(rows[index], ensure_ascii=False)) + 1
        if kept and used + cost > _UNREAD_DIGEST_MAX_CHARS:
            break
        kept.append(rows[index])
        used += cost
        index -= 1
    kept.reverse()
    dropped = rows[: index + 1]
    if not dropped:
        return kept, None
    return kept, {
        "from": int(dropped[0].get("n") or 0),
        "to": int(dropped[-1].get("n") or 0),
        "count": len(dropped),
    }


async def run_qq_official_bridge(
    *,
    app_id: str,
    app_secret: str,
    sandbox: bool,
    token: str,
    base_url: str,
    on_state: StateCallback,
    history_max_bytes: int = int(DEFAULT_HISTORY_MAX_GB * 1024**3),
    scan_min_minutes: float = DEFAULT_SCAN_MIN_MINUTES,
    scan_max_minutes: float = DEFAULT_SCAN_MAX_MINUTES,
    history_retention_days: int = HISTORY_RETENTION_DAYS,
    consumed_retention_days: int = CONSUMED_RETENTION_DAYS,
    owner_openids: list[str] | None = None,
    inbound_coalesce_seconds: float | None = None,
) -> None:
    """Run until cancelled/error. ``on_state`` reports coarse status.

    ``inbound_coalesce_seconds`` 覆盖合并窗时长；``None`` 用模块默认值，
    0 表示逐条立即提交（测试与对时延敏感的自定义部署用）。
    """
    try:
        import botpy
    except Exception as exc:  # noqa: BLE001
        on_state("error", f"botpy 未安装（pip install qq-botpy）: {exc}")
        return

    # ``ConnectionState`` 在构造时用 inspect 收集 ``parse_*``，所以必须在
    # ``QqOfficialClient`` 实例化之前装好。
    if _install_botpy_group_message_parser():
        logger.info("qq-official installed GROUP_MESSAGE_CREATE parser for qq-botpy")

    try:
        intents = botpy.Intents(public_guild_messages=True, direct_message=True, public_messages=True)
    except TypeError as exc:
        on_state("error", f"botpy Intents 与当前 qq-botpy 版本不兼容: {exc}")
        return

    client = ExternalApiClient(base_url=base_url, token=token)
    media_client = _create_media_client()
    # 投递账本按号取，跨登录存活（见 ``_BridgeDeliveryState``）：pump 因此从上一次
    # 成功投递的 seq 续拉，而不是每次重登都从 0 重放整段服务端缓冲。
    state = bridge_delivery_state(bridge_id_for_app_id(app_id))
    sessions = state.sessions
    seqs = state.seqs
    acked_outbox_ids = state.acked_outbox_ids
    outbox_attempts = state.outbox_attempts
    unconfirmed_outbox_ids = state.unconfirmed_outbox_ids
    # pump 句柄属于这一轮登录，随桥的 finally 一起取消，绝不跨登录复用任务。
    pumps: set[asyncio.Task] = set()
    pump_tasks: dict[str, asyncio.Task] = {}
    # owner 视图按号共享、跨登录存活：启动灌入一次（直接 run 桥的测试不经 service），
    # 运行期由 service.sync_from_config 刷新；is_master 读 state.owner_ids 而非局部拷贝。
    state.owner_ids.clear()
    state.owner_ids.update(
        str(item or "").strip().lower()
        for item in list(owner_openids or [])
        if str(item or "").strip()
    )
    history_stores: dict[str, GroupHistoryStore] = {}
    digest_tasks: dict[str, asyncio.Task] = {}
    bot_identity: dict[str, str] = {"id": "", "username": ""}
    last_identity_report: tuple[str, str] = ("", "")
    coalesce_seconds = (
        _INBOUND_COALESCE_SECONDS
        if inbound_coalesce_seconds is None
        else max(0.0, float(inbound_coalesce_seconds))
    )
    # 合并窗只活在这一次登录里：桥终止时窗内未提交的消息随 finally 尽力补投。
    inbound_batches: dict[str, _InboundBatch] = {}
    inbound_flushers: dict[str, asyncio.Task] = {}

    async def _history_cleanup_loop() -> None:
        while True:
            await asyncio.sleep(3600.0)
            for store in list(history_stores.values()):
                try:
                    await asyncio.to_thread(store.enforce_limits)
                except Exception:  # noqa: BLE001 - cleanup must survive one bad group
                    logger.exception("qq-official group history cleanup failed")

    async def on_incoming(
        external_key: str,
        text: str,
        event_id: str,
        attachments: list[dict[str, str]] | None = None,
        voice_lines: list[str] | None = None,
        attachment_names: list[str] | None = None,
        sender: dict[str, str] | None = None,
        chat_type: str = "",
    ) -> bool:
        """并入该会话的合并窗；窗满后一次提交。

        QQ 把用户"一起发的几条"拆成独立事件（实盘文本→文件 2.96~4.69s、文本→
        图片 4.69s、附件→附件 0.45~0.79s）。首条若立即提交，回合在后续内容到达
        前就已起跑，后面的文件只能由排队车道当下一轮输入——这正是"第一个触发、
        后面的内容等下一跳"的来源。窗内消息合成一次提交：正文按到达顺序拼接、
        附件合并、幂等键覆盖窗内全部事件 id。
        """
        parts = [str(text or "").strip()]
        # 语音转出的文字并入正文：QQ 语音往往是口语化的独立内容，并入而不是
        # 另起回合，用户才有"发了一段话 + 一段语音"的连贯语义。
        parts.extend(str(line or "").strip() for line in (voice_lines or []))
        merged_text = "\n".join(part for part in parts if part)
        payloads = [item for item in list(attachments or []) if isinstance(item, dict)]
        if not merged_text and not payloads:
            if attachment_names:
                # 一条纯附件消息在所有附件都取不到时（QQ 的媒体 URL 带签名且会过期）
                # 正文与附件同时为空。以前这里直接 return，用户端就是"发了张图，什么
                # 都没有"。契约要求纯附件消息照常提交，所以补一行点名式的说明再提交；
                # 混合正文的场景不加注，保持"降级为仅文本提交"原样。
                named = "、".join([name for name in attachment_names if name][:3]) or f"{len(attachment_names)} 项"
                merged_text = f"{_ATTACHMENT_FAILURE_PREFIX}{named}：均未能取到"
            else:
                # 空消息不建批，也不带未读（那一份留给定时 digest 兜底）。
                return True
        batch = inbound_batches.get(external_key)
        if event_id and batch is not None and str(event_id) in batch.event_ids:
            # 全量档下同一条消息可能被两个事件送到（@ 与普通群消息共用消息 id）：
            # 窗内按事件 id 去重，避免同一句话进两次提交。
            return True
        now = time.monotonic()
        if batch is None:
            batch = _InboundBatch(first_at=now, last_at=now)
            inbound_batches[external_key] = batch
        batch.last_at = now
        if merged_text:
            batch.texts.append(merged_text)
        if payloads:
            batch.attachments.extend(payloads)
        if event_id:
            batch.event_ids.append(str(event_id))
        if sender:
            batch.sender = dict(sender)
        if chat_type:
            batch.chat_type = str(chat_type)
        if coalesce_seconds <= 0.0:
            inbound_batches.pop(external_key, None)
            await _submit_inbound_batch(external_key, batch)
            return True
        _ensure_inbound_flusher(external_key)
        return True

    def _ensure_inbound_flusher(external_key: str) -> None:
        existing = inbound_flushers.get(external_key)
        if existing is not None and not existing.done():
            return
        inbound_flushers[external_key] = asyncio.create_task(
            _flush_inbound_loop(external_key),
            name=f"qq-official-inbound:{external_key}",
        )

    async def _flush_inbound_loop(external_key: str) -> None:
        cancelled = False
        # 尾条静默窗不短于合并窗本身：短窗（测试/对时延敏感的自定义部署）下
        # 不该再额外多等 1s。
        quiet_seconds = min(_INBOUND_COALESCE_QUIET_SECONDS, coalesce_seconds)
        try:
            while True:
                batch = inbound_batches.get(external_key)
                if batch is None:
                    return
                now = time.monotonic()
                deadline = min(
                    batch.first_at + _INBOUND_COALESCE_MAX_SECONDS,
                    max(
                        batch.first_at + coalesce_seconds,
                        batch.last_at + quiet_seconds,
                    ),
                )
                if now >= deadline:
                    break
                await asyncio.sleep(deadline - now)
            batch = inbound_batches.pop(external_key, None)
            if batch is not None:
                await _submit_inbound_batch(external_key, batch)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            inbound_flushers.pop(external_key, None)
            # 收口与新消息到达只差一个事件循环 tick：留下未收的批要重新拉起
            # flusher。取消（桥终止）时留给 finally 里的补投，不在这里续跑。
            if not cancelled and external_key in inbound_batches:
                _ensure_inbound_flusher(external_key)

    async def _submit_inbound_batch(external_key: str, batch: _InboundBatch) -> None:
        unread_store: GroupHistoryStore | None = None
        unread_state: dict[str, Any] | None = None
        try:
            session_id = sessions.get(external_key)
            if session_id is None:
                session_id = await client.ensure_session(external_key, chat_type=batch.chat_type or None)
                sessions[external_key] = session_id
            # 先记下窗内最后一条入站消息的 id，回复它的那几发才拿得到被动窗口参数。
            # 回合回复通常在入站后几秒落地（实盘 9 秒），远在窗口之内；不记就只能
            # 走主动消息形状。合并窗内后面还有消息时，最后一条才是最新的引用。
            _note_passive_ref(state, external_key, batch.event_ids[-1] if batch.event_ids else "")
            # 每次提交都幂等校验 pump 存活：pump 意外终结（如 shutdown 竞态取消）时
            # 靠下一条用户消息自愈，而不是让该会话的出站永久无人消费。
            _spawn_pump(session_id, external_key)
            # 群里的「未读」随这一发一起走：@ 是唯一需要模型立刻看见历史的时刻，而
            # 心跳要等会话空闲才注入，长回合下 @ 回合自己看不到前面说过什么。取的是
            # 同一个 history store 的未消费区间，所以这一发送过之后不再生成 digest
            # 事件（下面标消费），同一区间不会既随 @ 又走心跳。
            #
            # 这里不看 `groupScanMin/MaxMinutes`：那是「不 @ 时多久汇总一次」的随机
            # 间隔，@ 是显式的即时请求，等它没有意义。代价是要和定时器抢：取区间时
            # 在 digest 锁内把区间占住（`pending_n`），定时器那一拍就会按既有的
            # 「上一份没消费不叠发」判据让路；提交成功即销账并重抽间隔，失败释放占用。
            unread_payload: dict[str, Any] | None = None
            if batch.chat_type == "group":
                resolved_unread = await _store_for_group(external_key)
                if resolved_unread is not None:
                    unread_store, unread_session_id = resolved_unread
                    unread_state = _digest_state(unread_session_id)
                    async with unread_state["lock"]:
                        unread_rows, unread_stats = await asyncio.to_thread(
                            unread_store.build_digest
                        )
                        kept_rows, dropped = _limited_unread_rows(unread_rows)
                        if kept_rows:
                            unread_payload = {"messages": kept_rows}
                            if dropped is not None:
                                unread_payload["omitted"] = dropped
                            unread_state["pending_n"] = int(unread_stats.n_end or 0)
            # 会话正忙、消息已排队（`status:"queued"`）时桥保持静默：排队条目在转录里是
            # durable 的 `pending` 行，会话回到空闲后由派发通道照常接住，追发的用户已经
            # 看得见自己那条消息，再回一句机器话只是噪音。`receipt` 仍留在 /api/v1 的
            # 响应里给对接方读（网页与 MCP 网关用它分辨"追加还是撞车"）。
            response = await client.send_message(
                session_id,
                "\n".join(batch.texts).strip(),
                # 绝不回退到 external_key 当幂等键：external_key 对同一用户恒定，
                # 缺事件 id 的消息会用它撞掉该用户第一条消息的幂等位并被永久丢弃。
                # 没有幂等键时提交不带键的请求，服务端按新消息处理。
                idempotency_key=_batch_idempotency_key(batch.event_ids) or None,
                attachments=batch.attachments or None,
                sender=batch.sender or None,
                metadata={"chat_type": batch.chat_type} if batch.chat_type else None,
                unread_digest=unread_payload,
            )
            if unread_payload is not None and unread_store is not None:
                # 提交成功（含 `queued`：那一份在转录里已是 durable 的 pending 行）才销账。
                # 失败不销账，未读自然留给下一份定时 digest 兜底。
                consumed_n = max(int(item.get("n") or 0) for item in unread_payload["messages"])
                if consumed_n > 0:
                    await asyncio.to_thread(unread_store.mark_consumed, consumed_n)
                if unread_state is not None:
                    # 这一发已经把区间交给运行时的，占用解除；随机间隔从此刻重抽，
                    # 下一次定时汇总不与刚发出去的这批重叠。
                    unread_state["pending_n"] = 0
                    unread_state["next_interval_seconds"] = 0.0
                    unread_state["wake"].set()
            payload = response if isinstance(response, dict) else {}
            if payload.get("binding"):
                # 绑定码的确认与排队回执共用 `receipt` 这一个字段，但只有前者要投给用户：
                # 绑定不创建回合、不入转录，私聊里发完码若一句都不回，操作者无从知道码
                # 是注册成功、作废了、还是失败了。
                receipt = str(payload.get("receipt") or "").strip()
                if receipt:
                    try:
                        await deliver(external_key, receipt)
                    except Exception:  # noqa: BLE001 - 回执失败不影响码本身的处理
                        logger.warning("qq-official failed to deliver binding receipt to {}", external_key)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 单批提交失败不能带走泵/桥
            if unread_state is not None:
                # 释放占用：否则区间被这份失败的提交钉住，定时 digest 再也发不出来。
                unread_state["pending_n"] = 0
            logger.exception(
                "qq-official inbound submit failed for {} ({} message(s))",
                external_key,
                len(batch.event_ids) or 1,
            )

    async def _store_for_group(external_key: str) -> tuple[GroupHistoryStore, str] | None:
        session_id = sessions.get(external_key)
        if session_id is None:
            session_id = await client.ensure_session(external_key, chat_type="group")
            if not session_id:
                return None
            sessions[external_key] = session_id
        store = history_stores.get(session_id)
        if store is None:
            store = GroupHistoryStore(
                root=group_history_root(session_id, create=True),
                app_id=app_id,
                external_key=external_key,
                session_key=session_id,
                max_bytes=history_max_bytes,
                retention_days=history_retention_days,
                consumed_retention_days=consumed_retention_days,
            )
            store.ensure()
            store.write_meta()
            history_stores[session_id] = store
        return store, session_id

    async def _record_group_message(message) -> None:
        external_key = external_key_for_group(getattr(message, "group_openid", ""))
        resolved = await _store_for_group(external_key)
        if resolved is None:
            return
        store, session_id = resolved
        attachments, voice_lines = await _collect_attachments(media_client, message)
        text = _normalize_face_markup(
            _content_of(message),
            has_image_attachment=any(
                str(item.get("kind") or "") == "image" for item in attachments
            ),
        )
        if voice_lines:
            text = "\n".join([text, *[line for line in voice_lines if line]]).strip()
        media: list[dict[str, Any]] = []
        for item in attachments:
            raw = str(item.get("data_base64") or "").strip()
            if not raw:
                continue
            try:
                data = base64.b64decode(raw)
            except Exception:  # noqa: BLE001
                continue
            media.append(
                {
                    "kind": str(item.get("kind") or "file"),
                    "name": str(item.get("name") or "file"),
                    "mime": str(item.get("mime_type") or "application/octet-stream"),
                    "data": data,
                }
            )
        sender = _sender_of(message, "group")
        sender_id = str(sender.get("id") or "")
        # 非 @ 消息也记被动引用：digest 在 5 分钟窗口内回复时仍可走被动形状，
        # 不必依赖群主动消息权限。
        _note_passive_ref(state, external_key, getattr(message, "id", ""))
        await asyncio.to_thread(
            store.append,
            text=text,
            sender_id=sender_id,
            sender_name=str(sender.get("name") or ""),
            role=str(sender.get("role") or ""),
            is_master=sender_id.lower() in state.owner_ids,
            files=media,
            message_id=str(getattr(message, "id", "") or ""),
        )
        _ensure_digest_task(session_id)

    def _ensure_digest_task(session_id: str) -> None:
        existing = digest_tasks.get(session_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            _digest_loop(session_id), name=f"qq-official-digest:{session_id}"
        )
        digest_tasks[session_id] = task
        task.add_done_callback(lambda _task, key=session_id: digest_tasks.pop(key, None))

    digest_runtime: dict[str, dict[str, Any]] = {}

    def _digest_state(session_id: str) -> dict[str, Any]:
        state = digest_runtime.get(session_id)
        if state is None:
            state = {
                "lock": asyncio.Lock(),
                "wake": asyncio.Event(),
                "pending_n": 0,
                "pending_since": 0.0,
                "next_interval_seconds": 0.0,
                "retry_requested": False,
            }
            digest_runtime[session_id] = state
        return state

    def _digest_interval_seconds() -> float:
        low = max(0.0, float(scan_min_minutes))
        high = max(low, float(scan_max_minutes))
        return max(1.0, random.uniform(low, high) * 60.0)

    async def _send_digest_now(
        session_id: str, store: GroupHistoryStore, *, source: str
    ) -> bool:
        state = _digest_state(session_id)
        async with state["lock"]:
            state["retry_requested"] = False
            consumed = await asyncio.to_thread(store.last_consumed_n)
            if state["pending_n"] > 0:
                if consumed < state["pending_n"]:
                    # 已有一份 digest 在等注入；定时器与重试共用同一判据，不叠发。
                    return False
                state["pending_n"] = 0
            rows, stats = await asyncio.to_thread(store.build_digest)
            if not rows:
                return False
            interval_seconds = _digest_interval_seconds()
            payload = {
                "digest_id": f"qq-digest:{session_id}:{stats.n_end}",
                "window_start": stats.window_start,
                "window_end": stats.window_end,
                "message_count": stats.message_count,
                "file_count": stats.file_count,
                "participant_count": stats.participant_count,
                "has_master": stats.has_master,
                "n_start": stats.n_start,
                "n_end": stats.n_end,
                "messages": rows,
                # 心跳回合用这个值告诉模型：再有新的全局消息时，下一次汇总大约在多久后。
                "next_push_in_seconds": round(interval_seconds, 1),
            }
            try:
                response = await client.send_digest(session_id, payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the pending digest for retry
                logger.warning(
                    "qq-official digest enqueue failed for {} ({}): {}; retrying in 30s",
                    session_id, source, exc,
                )
                state["retry_requested"] = True
                return False
            if not bool(response.get("ok")):
                state["retry_requested"] = True
                return False
            state["pending_n"] = stats.n_end
            state["pending_since"] = time.monotonic()
            state["next_interval_seconds"] = interval_seconds
            logger.info(
                "qq-official digest queued session={} range={}-{} messages={} files={} master={} source={} next_push_in={:.1f}s",
                session_id, stats.n_start, stats.n_end, stats.message_count,
                stats.file_count, stats.has_master, source, interval_seconds,
            )
            return True

    async def _digest_loop(session_id: str) -> None:
        store = history_stores.get(session_id)
        if store is None:
            return
        state = _digest_state(session_id)
        interval_seconds = _digest_interval_seconds()
        while True:
            if state.get("retry_requested"):
                await asyncio.sleep(30.0)
                await _send_digest_now(session_id, store, source="retry")
            else:
                try:
                    await asyncio.wait_for(state["wake"].wait(), timeout=interval_seconds)
                    state["wake"].clear()
                except asyncio.TimeoutError:
                    # 入站合并窗未收口时先不推 digest：心跳先起一轮会把窗内的
                    # @ 消息挤成下一轮（窗本身最长 8s，等它收口即可）。
                    while any(
                        sessions.get(pending_key) == session_id
                        for pending_key in list(inbound_batches)
                    ):
                        await asyncio.sleep(0.5)
                    await _send_digest_now(session_id, store, source="timer")
            while state["pending_n"] > 0:
                consumed = await asyncio.to_thread(store.last_consumed_n)
                elapsed = time.monotonic() - state["pending_since"]
                if consumed >= state["pending_n"]:
                    state["pending_n"] = 0
                    break
                if elapsed < 600.0:
                    await asyncio.sleep(15.0)
                    continue
                # 心跳排队超过 10 分钟仍未注入：允许重发同一区间；重复事件由
                # heartbeat dedupe key 吸收，真丢失则这次会重新入队。
                state["pending_n"] = 0
                break
            interval_seconds = float(
                state.pop("next_interval_seconds", 0.0) or _digest_interval_seconds()
            )

    def _absolute_media_url(url: str) -> str:
        """Event attachment URLs are root-relative signed viewer paths; the
        platform-facing upload/download calls need an absolute URL. Joining
        happens against the base_url ORIGIN only: ``base_url`` carries the
        ``/api/v1`` suffix while the media viewer lives under the web root
        (``/api/ceo/...``)."""
        raw = str(url or "").strip()
        if not raw:
            return ""
        if raw.lower().startswith(("http://", "https://")):
            return raw
        parsed = urlparse(str(base_url))
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return f"{origin}{raw if raw.startswith('/') else '/' + raw}"

    def _media_file_type(mime_type: str, *, inline_media: bool) -> int:
        """平台档位。图片一律内联；音频与视频按**引用形态**分气泡与文件。

        描述符的 ``kind`` 只有 image/file 两值，分不开「放成语音条」与「把文件给我」；
        唯一记录了这个意图的位置是模型写的 markdown 语法形态（``![...]`` 与
        ``[...](path)``），提取时原样带在 ``inline_media`` 上。
        """
        mime = str(mime_type or "").lower()
        if mime.startswith("image/"):
            return 1  # 图片（平台支持 png/jpg）
        if not inline_media:
            return 4  # 任意文件（docx/pdf/zip，以及点名要文件形态的音视频）
        if mime == "video/mp4":
            return 2  # 视频
        if mime.startswith("audio/"):
            return 3  # 语音
        return 4

    def _media_files_route(kind: str, target: dict[str, str]) -> Any:
        from botpy.http import Route  # 惰性：botpy 只在桥运行时可用

        if kind == "group":
            return Route(
                "POST", "/v2/groups/{group_openid}/files", group_openid=target["group_openid"]
            )
        return Route("POST", "/v2/users/{openid}/files", openid=target["user_openid"])

    async def _upload_media_data(
        kind: str,
        target: dict[str, str],
        data: bytes,
        file_type: int,
        file_name: str = "",
        *,
        name: str = "",
        retry_wait_budget: dict[str, float] | None = None,
    ) -> str:
        """``file_data``（base64）直传媒体，返回 ``file_info``；失败抛 ``MediaUploadError``。

        botpy 的 ``post_group_file`` / ``post_c2c_file`` 只暴露 ``url`` 参数——那
        条路径由 QQ 服务器回源下载，要求本服务端公网可达；``file_data`` 不回源，
        服务端只监听回环地址时同样成立。这一发不走 botpy 的 ``http.request``：SDK
        把 ``Client(timeout=...)``（默认 5 秒，桥构造时抬到 ``_BRIDGE_HTTP_TIMEOUT_SECONDS``）
        那一枚套在桥的每一个 API 请求上，
        而媒体上传的预算和一条文本消息的预算不是同一回事；它超时也只打一条 SDK
        自己的 WARNING 就返回 ``None``，桥侧连失败原因都拿不到。这里沿用 SDK 的
        Route（域名与路径参数）和它的鉴权头续期，把 POST 发到桥自己的媒体 client
        上，预算由 ``_media_upload_timeout`` 按请求体字节数推导。

        重试判定收在**这一个函数**里：传输异常/超时、HTTP 429、HTTP 5xx、平台
        code ``850012`` 重试；其余 4xx（``40093011`` 档位过大、``40093010``、
        ``413``）换一次结果一样，一次就抛。退避等待从 ``retry_wait_budget`` 里扣，
        预算耗尽时这一发不再重试——一次 ``deliver()`` 里所有附件共用一份预算。

        ``file_name`` 是收件端看到的文件名，由调用方按档位决定要不要带（见
        ``_deliver_attachment``）；空串时不写这个键，请求体形状与带名之前一致。
        ``name`` 只进重试日志，让实盘那行能点名是哪个附件。
        """
        file_data = base64.b64encode(data).decode("ascii")
        body = {"file_type": file_type, "file_data": file_data, "srv_send_msg": False}
        if file_name:
            body["file_name"] = file_name
        budget = _media_upload_timeout(len(file_data))
        route = _media_files_route(kind, target)
        label = name or file_name or "attachment"
        attempts = 0
        while True:
            attempts += 1
            started = time.perf_counter()
            http_status: int | None = None
            platform_code: int | None = None
            platform_message = ""
            retryable = False
            try:
                await bridge_api._http.check_session()
                route.is_sandbox = bridge_api._http.is_sandbox
                response = await media_client.post(
                    route.url,
                    json=body,
                    headers=dict(bridge_api._http._headers or {}),
                    timeout=httpx.Timeout(budget, connect=5.0),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 传输异常可重试
                platform_message = str(exc) or type(exc).__name__
                retryable = True
                elapsed = time.perf_counter() - started
                logger.warning(
                    "qq-official file_data media upload failed after {:.1f}s "
                    "(budget {:.1f}s, attempt {}/{}, {})",
                    elapsed,
                    budget,
                    attempts,
                    _MEDIA_UPLOAD_MAX_ATTEMPTS,
                    exc,
                )
            else:
                try:
                    uploaded = response.json()
                except ValueError:
                    uploaded = None
                file_info = ""
                if isinstance(uploaded, dict):
                    file_info = str(uploaded.get("file_info") or "").strip()
                if file_info:
                    # 逐发实耗是这条车道的读数：预算的固定开销档靠它重定。`file_type=` 是这一发
                    # 落进平台哪一档媒体（1 图/2 视频/3 语音/4 文件）的唯一落点——音频到底按
                    # 语音还是按文件递出去，事后只有这行能证。
                    logger.info(
                        "qq-official file_data uploaded {} bytes (file_type={}) in {:.1f}s (budget {:.1f}s)",
                        len(file_data),
                        file_type,
                        time.perf_counter() - started,
                        budget,
                    )
                    return file_info
                http_status = int(response.status_code)
                platform_code, platform_message = _platform_error_fields(
                    uploaded if isinstance(uploaded, dict) else None, response.text
                )
                retryable = (
                    http_status == 429
                    or http_status >= 500
                    or platform_code == 850012
                )
                logger.warning(
                    "qq-official file_data media upload rejected status={} body={} after {:.1f}s "
                    "(budget {:.1f}s, attempt {}/{})",
                    http_status,
                    str(response.text)[:200],
                    time.perf_counter() - started,
                    budget,
                    attempts,
                    _MEDIA_UPLOAD_MAX_ATTEMPTS,
                )
            error = MediaUploadError(
                "upload",
                "file_data upload failed: "
                f"{_upload_failure_parts(http_status, platform_code, platform_message)}",
                http_status=http_status,
                platform_code=platform_code,
                platform_message=platform_message,
                attempts=attempts,
            )
            if not retryable or attempts >= _MEDIA_UPLOAD_MAX_ATTEMPTS:
                raise error
            delay = _MEDIA_UPLOAD_RETRY_DELAYS[
                min(attempts - 1, len(_MEDIA_UPLOAD_RETRY_DELAYS) - 1)
            ]
            delay *= random.uniform(0.75, 1.25)
            if retry_wait_budget is not None:
                remaining = float(retry_wait_budget.get("wait_left", 0.0))
                if remaining <= 0.0:
                    logger.warning(
                        "qq-official file_data retry budget exhausted for {} after {} attempt(s); not retrying",
                        label,
                        attempts,
                    )
                    raise error
                delay = min(delay, remaining)
                retry_wait_budget["wait_left"] = max(0.0, remaining - delay)
            logger.warning(
                "qq-official file_data retry {}/{} for {} after {}",
                attempts + 1,
                _MEDIA_UPLOAD_MAX_ATTEMPTS,
                label,
                _upload_failure_label(error),
            )
            await asyncio.sleep(delay)

    async def _upload_media_url(
        kind: str, target: dict[str, str], url: str, file_type: int
    ) -> str:
        """回退路径：平台按 URL 回源下载（要求本服务端公网可达）。失败抛错。"""
        try:
            if kind == "group":
                media = await bridge_api.post_group_file(
                    group_openid=target["group_openid"],
                    file_type=file_type,
                    url=url,
                    srv_send_msg=False,
                )
            else:
                media = await bridge_api.post_c2c_file(
                    openid=target["user_openid"],
                    file_type=file_type,
                    url=url,
                    srv_send_msg=False,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("qq-official url media upload failed ({})", exc)
            code, message = _platform_error_fields(None, str(exc))
            raise MediaUploadError(
                "upload",
                f"url upload failed: {exc}",
                platform_code=code,
                platform_message=message,
                attempts=1,
            ) from exc
        file_info = str(media.get("file_info") or "").strip() if isinstance(media, dict) else ""
        if not file_info:
            raise MediaUploadError(
                "upload",
                "url upload returned no file_info",
                platform_message="empty file_info",
                attempts=1,
            )
        return file_info

    async def _deliver_attachment(
        kind: str,
        target: dict[str, str],
        external_key: str,
        attachment: dict[str, Any],
        *,
        retry_wait_budget: dict[str, float] | None = None,
    ) -> dict[str, Any] | None:
        """Send one attachment as a real QQ file/media message.

        ``None`` means delivered; otherwise the returned failure record is handed
        to ``deliver`` (and from there to the outbox ack), while the caller still
        degrades the attachment to a signed-URL text line.

        group/c2c：桥先从本机签名媒体 URL 取字节，再以 ``file_data``（base64）
        直传给平台媒体上传接口——不回源、不要求公网可达；``file_data`` 被拒时
        回退平台回源上传（``url`` 路径）。签名链接指向回环地址时这一发在平台侧
        必然失败，跳过回退、把原因如实写进失败记录。拿到 ``file_info`` 后以
        ``msg_type=7`` 富媒体消息发出。
        guild/guilddm：平台没有文件接口，图片用 ``file_image`` 字节直发，其余降级。
        """
        name = str(attachment.get("name") or "attachment")
        url = _absolute_media_url(str(attachment.get("url") or ""))
        mime = str(attachment.get("mime_type") or "").lower()
        kind_value = str(
            attachment.get("kind") or ("image" if mime.startswith("image/") else "file")
        )
        try:
            size_value = int(attachment.get("size") or 0)
        except (TypeError, ValueError):
            size_value = 0
        file_type = 0
        stage = "download"
        started = time.perf_counter()

        def _failure(
            failure_stage: str,
            *,
            attempts: int = 1,
            http_status: int | None = None,
            platform_code: int | None = None,
            platform_message: str = "",
            url_fallback: str = "",
            elapsed: float | None = None,
        ) -> dict[str, Any]:
            """一条可原样回灌的失败记录；没有的读数不补占位符。"""
            record: dict[str, Any] = {
                "name": name,
                "kind": kind_value,
                "mime_type": mime,
                "size": size_value,
                "file_type": file_type,
                "stage": failure_stage,
                "attempts": max(1, int(attempts or 1)),
                "elapsed_seconds": float(
                    elapsed if elapsed is not None else time.perf_counter() - started
                ),
                "failed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            if http_status is not None:
                record["http_status"] = int(http_status)
            if platform_code is not None:
                record["platform_code"] = int(platform_code)
            if platform_message:
                record["platform_message"] = str(platform_message)[:500]
            if url_fallback:
                record["url_fallback"] = str(url_fallback)[:300]
            return record

        if not url:
            logger.warning("qq-official attachment {} carries no url; degrading", name)
            return _failure(
                "download",
                platform_message="attachment carries no url",
            )
        try:
            if kind in ("group", "c2c"):
                file_type = _media_file_type(
                    mime, inline_media=bool(attachment.get("inline_media"))
                )
                stage = "download"
                data, download_failure = await _download_attachment_bytes_with_reason(
                    media_client, url, max_bytes=_MAX_OUTBOUND_ATTACHMENT_BYTES
                )
                if not data:
                    raise MediaUploadError(
                        "too_large" if download_failure == "too_large" else "download",
                        "signed media download failed or exceeds the outbound attachment cap",
                    )
                if file_type == 1:
                    converted, converted_mime = _platform_image_bytes(data)
                    if converted_mime:
                        logger.info(
                            "qq-official converted image attachment {} to {}", name, converted_mime
                        )
                        data = converted
                # 只有「任意文件」那一档在收件端显示文件名。图片/语音/视频渲染成内联
                # 卡片，带名会让平台按后缀去校验这一发字节（图片转码后的后缀与原文件名
                # 已经不一致），那两档的请求体形状保持不动。
                upload_name = _upload_file_name(name) if file_type == 4 else ""
                stage = "upload"
                upload_started = time.perf_counter()
                upload_error: MediaUploadError | None = None
                try:
                    file_info = await _upload_media_data(
                        kind,
                        target,
                        data,
                        file_type,
                        upload_name,
                        name=name,
                        retry_wait_budget=retry_wait_budget,
                    )
                except MediaUploadError as exc:
                    upload_error = exc
                    file_info = ""
                url_fallback = ""
                if not file_info:
                    if _is_loopback_media_url(url):
                        # QQ 服务器回源取不到回环地址：这一发在平台侧必然 400/40093010。
                        url_fallback = (
                            "skipped (loopback media origin; the platform cannot fetch it)"
                        )
                        logger.info(
                            "qq-official skipped url media upload for {} (loopback media origin)",
                            name,
                        )
                    else:
                        try:
                            file_info = await _upload_media_url(kind, target, url, file_type)
                        except MediaUploadError as exc:
                            url_fallback = _upload_failure_label(exc)
                            logger.warning(
                                "qq-official url media upload failed for {} ({})",
                                name,
                                url_fallback,
                            )
                if not file_info:
                    error = upload_error or MediaUploadError(
                        "upload", "media upload failed on both file_data and url paths"
                    )
                    logger.warning(
                        "qq-official attachment upload failed for {} ({}); degrading to text link",
                        name,
                        str(error),
                    )
                    return _failure(
                        "upload",
                        attempts=error.attempts or 1,
                        http_status=error.http_status,
                        platform_code=error.platform_code,
                        platform_message=error.platform_message or str(error),
                        url_fallback=url_fallback,
                        elapsed=time.perf_counter() - upload_started,
                    )
                stage = "media_message"
                if kind == "group":
                    media_passive = _passive_reply_kwargs(state, kind, external_key)
                    _gate_active_send(state, kind, external_key, media_passive)
                    try:
                        result = await bridge_api.post_group_message(
                            group_openid=target["group_openid"],
                            msg_type=7,
                            media={"file_info": file_info},
                            **media_passive,
                        )
                    except (asyncio.CancelledError, DeliveryUnconfirmedError):
                        raise
                    except Exception as exc:
                        failure = _classify_send_failure(exc)
                        raise ChannelSendError(
                            failure,
                            f"group media send failed ({failure}): {exc}",
                            shape="passive" if media_passive else "active",
                            passive_window_open=bool(media_passive),
                        ) from exc
                    if not media_passive:
                        state.pacer.record(external_key)
                else:
                    result = await bridge_api.post_c2c_message(
                        openid=target["user_openid"],
                        msg_type=7,
                        media={"file_info": file_info},
                    )
                if result is None:
                    raise RuntimeError("unconfirmed media message (empty API response)")
                logger.info(
                    "qq-official delivered {} attachment {} (file_type={})", kind, name, file_type
                )
                return None
            if mime.startswith("image/"):
                file_type = 1
                stage = "download"
                data, download_failure = await _download_attachment_bytes_with_reason(
                    media_client, url, max_bytes=_MAX_OUTBOUND_ATTACHMENT_BYTES
                )
                if not data:
                    raise MediaUploadError(
                        "too_large" if download_failure == "too_large" else "download",
                        "image attachment download failed",
                    )
                converted, converted_mime = _platform_image_bytes(data)
                if converted_mime:
                    logger.info(
                        "qq-official converted image attachment {} to {}", name, converted_mime
                    )
                    data = converted
                stage = "media_message"
                if kind == "guild":
                    result = await bridge_api.post_message(
                        channel_id=target["channel_id"], file_image=data
                    )
                else:
                    result = await bridge_api.post_dms(
                        guild_id=target["guild_id"], file_image=data
                    )
                if result is None:
                    raise RuntimeError("unconfirmed guild media message (empty API response)")
                logger.info("qq-official delivered {} image attachment {}", kind, name)
                return None
            logger.warning(
                "qq-official has no file API for {} targets; attachment {} degraded to text link",
                kind,
                name,
            )
            return _failure(
                "media_message",
                platform_message="no file API for guild/guilddm targets",
            )
        except (asyncio.CancelledError, ChannelSendError):
            # 额度/确定性失败必须让整条事件走 pump 的重试与判毒，不能降级成链接文本
            # ——降级会把它当成"发出去了"，额度闸就此被绕过。
            raise
        except MediaUploadError as exc:
            logger.warning(
                "qq-official attachment delivery failed for {} ({}); degrading to text link",
                name,
                exc,
            )
            return _failure(
                exc.stage,
                attempts=exc.attempts or 1,
                http_status=exc.http_status,
                platform_code=exc.platform_code,
                platform_message=exc.platform_message or str(exc),
            )
        except Exception as exc:  # noqa: BLE001 - degrade to signed-URL text line
            logger.warning(
                "qq-official attachment delivery failed for {} ({}); degrading to text link",
                name,
                exc,
            )
            return _failure(stage, platform_message=str(exc)[:200])

    async def _deliver_trailing(
        kind: str,
        target: dict[str, str],
        external_key: str,
        attachments: list[dict[str, Any]],
        *,
        retry_wait_budget: dict[str, float] | None = None,
    ) -> None:
        """Send ``after_text`` attachments once the reply body is out.

        Failures stay silent on purpose: a signed download link where a sticker
        should have been is worse than no sticker at all. 表情包失败只记日志，
        不进货真价实的 ``attachment_failures``——丢一个表情不值得一次唤醒。
        """
        for attachment in attachments:
            failure = await _deliver_attachment(
                kind,
                target,
                external_key,
                attachment,
                retry_wait_budget=retry_wait_budget,
            )
            if failure is None:
                continue
            logger.warning(
                "qq-official dropped trailing attachment {} for {} ({})",
                str(attachment.get("name") or "attachment"),
                external_key,
                str(failure.get("stage") or "unknown"),
            )

    async def _post_markdown_body(
        kind: str, target: dict[str, str], text: str, passive: dict[str, Any]
    ) -> Any:
        """群/单聊正文走 markdown 形状。传了 markdown 后 ``content`` 字段必须留空。"""
        payload: dict[str, Any] = {
            "markdown": {"content": render_qq_markdown(text)},
            "msg_type": 2,
            **passive,
        }
        if kind == "group":
            return await bridge_api.post_group_message(group_openid=target["group_openid"], **payload)
        return await bridge_api.post_c2c_message(openid=target["user_openid"], **payload)

    async def _post_plain_body(
        kind: str, target: dict[str, str], text: str, passive: dict[str, Any]
    ) -> Any:
        """markdown 被平台拒时的兜底形状（频道两支从一开始就走这条）。"""
        payload: dict[str, Any] = {"content": text, "msg_type": 0, **passive}
        if kind == "group":
            return await bridge_api.post_group_message(group_openid=target["group_openid"], **payload)
        return await bridge_api.post_c2c_message(openid=target["user_openid"], **payload)

    async def deliver(
        external_key: str,
        text: str,
        attachments: list[dict[str, Any]] | None = None,
        mentions: list[str] | None = None,
    ) -> DeliveryResult:
        kind, target = parse_external_key(external_key)
        if kind not in ("group", "c2c", "guild", "guilddm"):
            logger.warning("qq-official cannot deliver to target external_key={}", external_key)
            return DeliveryResult()
        mention_ids = [
            str(item or "").strip()
            for item in list(mentions or [])
            if re.fullmatch(r"[0-9a-fA-F]{8,128}", str(item or "").strip())
        ]
        incoming = [item for item in list(attachments or []) if isinstance(item, dict)]
        # 附件默认先于正文投递；`after_text` 的（表情包）反过来，等正文发完再发，
        # 否则用户先收到一张图、再收到那句话。
        leading = [item for item in incoming if not item.get("after_text")]
        trailing = [item for item in incoming if item.get("after_text")]
        # 一次投递里的所有附件共用一份退避预算：4 个文件最坏多花十几秒，而不是四倍。
        retry_wait_budget = {"wait_left": _MEDIA_UPLOAD_RETRY_WAIT_BUDGET_SECONDS}
        # 附件先于正文投递；失败的附件降级为签名下载链接行并入正文，用户至少
        # 拿得到可下载的链接，同时把失败记录带回给调用方（ack 回灌给模型）。
        # 全部附件成功且正文为空时不再补发空文本消息。
        fallback_lines: list[str] = []
        attachment_failures: list[dict[str, Any]] = []
        for attachment in leading:
            failure = await _deliver_attachment(
                kind,
                target,
                external_key,
                attachment,
                retry_wait_budget=retry_wait_budget,
            )
            if failure is None:
                continue
            attachment_failures.append(failure)
            name = str(attachment.get("name") or "attachment")
            fallback_lines.append(f"📎 {name}: {_absolute_media_url(str(attachment.get('url') or ''))}")
        body = "\n".join(part for part in [str(text or "").strip(), *fallback_lines] if part).strip()
        if not body:
            # 纯表情回合：正文为空，但 after_text 附件仍要发。
            await _deliver_trailing(
                kind, target, external_key, trailing, retry_wait_budget=retry_wait_budget
            )
            return DeliveryResult(attachment_failures=attachment_failures)
        passive: dict[str, Any] = {}
        if kind == "group":
            passive = _passive_reply_kwargs(state, kind, external_key)
        _gate_active_send(state, kind, external_key, passive)
        # 群 @ 只支持 markdown（msg_type=2）：<qqbot-at-user id="member_openid" />。
        tag_line = " ".join(f'<qqbot-at-user id="{item}" />' for item in mention_ids)
        outbound_text = f"{tag_line}\n{body}" if (kind == "group" and tag_line) else body
        use_markdown = kind in ("group", "c2c")
        sent_format = "text"
        try:
            if use_markdown:
                result = await _post_markdown_body(kind, target, outbound_text, passive)
                sent_format = "markdown"
            elif kind == "guild":
                result = await bridge_api.post_message(channel_id=target["channel_id"], content=body)
            else:
                result = await bridge_api.post_dms(guild_id=target["guild_id"], content=body)
        except (asyncio.CancelledError, DeliveryUnconfirmedError):
            raise
        except Exception as exc:
            if not (use_markdown and _is_markdown_rejection(exc)):
                raise _send_failure(kind, external_key, exc, passive) from exc
            # 平台拒了 markdown 形状：同一份正文换回纯文本再发一次。不回落的话这一发
            # 会被判成 transient、吃满 5 次预算后按 undeliverable 销账，用户一条都收不到。
            logger.warning(
                "qq-official markdown rejected for {} ({}); retrying as text",
                external_key,
                str(exc)[:200],
            )
            if kind == "group":
                passive = _passive_reply_kwargs(state, kind, external_key)
            try:
                # 回落走纯文本时丢掉 @ 标签：文本形状本来就不支持 @，把标签原样发出去
                # 只会让用户看见一串 `<qqbot-at-user …>`。
                result = await _post_plain_body(kind, target, body, passive)
            except (asyncio.CancelledError, DeliveryUnconfirmedError):
                raise
            except Exception as fallback_exc:
                raise _send_failure(kind, external_key, fallback_exc, passive) from fallback_exc
            sent_format = "text"
        if not passive and kind in ("group", "c2c"):
            state.pacer.record(external_key)
        # botpy 的 http 层对请求超时只打一条 WARNING 就返回 None（吞掉
        # asyncio.TimeoutError）：无回执必须视为投递失败抛出，不能记一次假成功。
        # 抛的是 ``DeliveryUnconfirmedError``——pump 据此把这条 outbox 标记成
        # 「已发出、回执未知」，重放副本不再第二次 POST。
        if result is None:
            raise DeliveryUnconfirmedError(
                f"qq-official delivery unconfirmed (empty API response) for target {external_key}"
            )
        message_id = ""
        if isinstance(result, dict):
            message_id = str(result.get("id") or result.get("message_id") or "").strip()
        # 送达回执：排查"发没发出去"时以这行为准（published to hub 不代表送达）。
        # format 这一栏分正文形状：`markdown` 是 msg_type=2，`text` 是纯文本（频道两支
        # 与 markdown 被拒后的回落）。passive 那一栏分 `<消息id>#<seq>`（被动回复）与
        # `-`（主动消息形状）——群目标被平台按主动消息拒投（40034105）时，只有这行能说明
        # 那一发是出了窗口。
        logger.info(
            "qq-official delivered {} message to {} (id={}, format={}, attachments={}, passive={})",
            kind,
            external_key,
            message_id or "-",
            sent_format,
            len([item for item in list(attachments or []) if isinstance(item, dict)]),
            f"{passive['msg_id']}#{passive['msg_seq']}" if passive else "-",
        )
        await _deliver_trailing(
            kind, target, external_key, trailing, retry_wait_budget=retry_wait_budget
        )
        return DeliveryResult(
            shape="passive" if passive else "active",
            attachment_failures=attachment_failures,
        )

    async def _pump(session_id: str, external_key: str) -> None:
        """Per-session SSE consumer with a real reconnect loop.

        投递语义：只有 deliver 成功（或事件被判定不可投递/毒消息达到重试上限）
        才推进 ``seqs``；失败时跳出重连，服务端按 last_seq 重放，本条自动重试，
        重试节奏随重连退避（1s→60s 封顶）递增。SSE 干净结束（服务端重启）同样
        重连，绝不静默终结任务。

        唯一的例外是无回执失败（``DeliveryUnconfirmedError``）：请求已经发给渠道，
        重放只会给出第二份逐字相同的答案，所以带 ``outbox_id`` 的这类事件被记进
        ``unconfirmed_outbox_ids``，其重放副本直接按 ``unconfirmed`` 终态销账。
        """
        backoff = _PUMP_RECONNECT_INITIAL_BACKOFF_SECONDS
        failed_seq = 0
        failed_attempts = 0
        while True:
            seen = seqs.get(session_id, 0)
            try:
                # 排查"入站正常、出站黑洞"的唯一分界证据：这条在意味着任务真的在跑，
                # 缺席就意味着 pump 从未被执行（任务没被调度），而不是连上了没事件。
                logger.info(
                    "qq-official pump connecting session={} last_seq={}",
                    session_id,
                    seen,
                )
                async for event in client.stream_events(session_id, last_seq=seen):
                    seq = int(event.get("seq") or seen)
                    event_type = str(event.get("type") or "")
                    text = str(event.get("text") or "").strip()
                    raw_attachments = event.get("attachments")
                    attachments = (
                        [item for item in raw_attachments if isinstance(item, dict)]
                        if isinstance(raw_attachments, list)
                        else []
                    )
                    raw_mentions = event.get("mentions")
                    mentions = (
                        [str(item or "").strip() for item in raw_mentions if str(item or "").strip()]
                        if isinstance(raw_mentions, list)
                        else []
                    )
                    if not is_deliverable_event(event_type) or (not text and not attachments):
                        seqs[session_id] = seq
                        backoff = _PUMP_RECONNECT_INITIAL_BACKOFF_SECONDS
                        continue
                    target_key = external_key
                    # 回合回复也带 outbox_id（relay 发布前登记进账本）：去重与销账
                    # 必须按同一条 id 走，否则重放副本会被当成新消息重复投递。
                    outbox_id = str(event.get("outbox_id") or "").strip()
                    if event_type == OUTBOUND_EVENT:
                        target_key = str(event.get("external_key") or external_key)
                    if outbox_id and outbox_id in acked_outbox_ids:
                        # 已送达并销账的 id：服务端对账/重放产生的副本直接跳过，
                        # 只推进 seq（否则周期对账会造成重复推送）。
                        seqs[session_id] = seq
                        backoff = _PUMP_RECONNECT_INITIAL_BACKOFF_SECONDS
                        continue
                    if outbox_id and outbox_id in unconfirmed_outbox_ids:
                        # 出站幂等闸门：上一份 POST 已发给渠道、只是没等到回执，
                        # 这里再发就是给用户第二份逐字相同的回答。按 unconfirmed
                        # 终态销账；销账失败也只多一条 pending 记录，副本仍被这道闸
                        # 拦住（凭据在本进程的投递历史里）。
                        logger.warning(
                            "qq-official suppressed replayed send for outbox {} (previous attempt unconfirmed, seq {})",
                            outbox_id,
                            seq,
                        )
                        try:
                            await client.ack_outbox(
                                session_id, outbox_id, status="unconfirmed"
                            )
                        except Exception as exc:  # noqa: BLE001 - 销账失败不影响本条已判定
                            logger.warning(
                                "qq-official unconfirmed ack failed for {}: {}",
                                outbox_id,
                                exc,
                            )
                        seqs[session_id] = seq
                        backoff = _PUMP_RECONNECT_INITIAL_BACKOFF_SECONDS
                        continue
                    if outbox_id and int(outbox_attempts.get(outbox_id, 0)) >= _PUMP_DELIVER_MAX_ATTEMPTS:
                        # per-seq 预算已被之前的副本耗尽：同 id 的后续副本零尝试
                        # 丢弃，防毒消息随每份新 seq 重新获得完整重试预算。
                        logger.error(
                            "qq-official dropping duplicate copy of undeliverable outbox {} for session {} (seq {})",
                            outbox_id,
                            session_id,
                            seq,
                        )
                        seqs[session_id] = seq
                        backoff = _PUMP_RECONNECT_INITIAL_BACKOFF_SECONDS
                        continue
                    try:
                        delivery = await deliver(
                            target_key, text, attachments, mentions=mentions
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - retry via reconnect replay
                        failure_kind = str(getattr(exc, "kind", "") or "transient")
                        failure_shape = str(getattr(exc, "shape", "") or "")
                        passive_window_open = bool(getattr(exc, "passive_window_open", False))
                        deterministic = failure_kind in _NON_RETRYABLE_SEND_KINDS
                        if outbox_id:
                            _lru_remember(
                                outbox_attempts,
                                outbox_id,
                                int(outbox_attempts.get(outbox_id, 0)) + 1,
                            )
                            if isinstance(exc, DeliveryUnconfirmedError):
                                _lru_remember(unconfirmed_outbox_ids, outbox_id)
                        failed_attempts = (
                            1
                            if deterministic
                            else (failed_attempts + 1 if seq == failed_seq else 1)
                        )
                        failed_seq = seq
                        logger.exception(
                            "qq-official deliver failed for session {} seq {} (attempt {}/{}, kind={})",
                            session_id,
                            seq,
                            failed_attempts,
                            _PUMP_DELIVER_MAX_ATTEMPTS,
                            failure_kind,
                        )
                        if not deterministic and failed_attempts < _PUMP_DELIVER_MAX_ATTEMPTS:
                            # 重连后由服务端按 last_seq 重放本条；外层循环负责记一条
                            # `event pump error ... reconnecting` 与退避。
                            raise
                        if deterministic:
                            logger.error(
                                "qq-official dropping undeliverable event seq {} for session {} (kind={}, no retry)",
                                seq,
                                session_id,
                                failure_kind,
                            )
                        else:
                            logger.error(
                                "qq-official dropping undeliverable event seq {} for session {} after {} attempts",
                                seq,
                                session_id,
                                failed_attempts,
                            )
                        if outbox_id:
                            # 账本不再有年龄上限，投递预算就是它唯一的上界：判毒后
                            # 按终态销账。不销的话，一次进程重启（per-id 计数随进程
                            # 消失，实测网关每小时那次重登已不再清它）就让一个平台
                            # 永久拒绝的目标重新拿到 5 次预算。
                            try:
                                await client.ack_outbox(
                                    session_id,
                                    outbox_id,
                                    status="undeliverable",
                                    kind=failure_kind,
                                    detail=str(exc),
                                    shape=failure_shape,
                                    passive_window_open=passive_window_open,
                                    text_preview=text,
                                )
                            except Exception as exc:  # noqa: BLE001 - 销账失败只多几份副本
                                logger.warning(
                                    "qq-official undeliverable ack failed for {}: {}",
                                    outbox_id,
                                    exc,
                                )
                            else:
                                _lru_remember(acked_outbox_ids, outbox_id)
                        seqs[session_id] = seq
                        failed_seq, failed_attempts = 0, 0
                        backoff = _PUMP_RECONNECT_INITIAL_BACKOFF_SECONDS
                        continue
                    seqs[session_id] = seq
                    failed_seq, failed_attempts = 0, 0
                    backoff = _PUMP_RECONNECT_INITIAL_BACKOFF_SECONDS
                    if outbox_id:
                        try:
                            await client.ack_outbox(
                                session_id,
                                outbox_id,
                                shape=delivery.shape,
                                attachment_failures=delivery.attachment_failures or None,
                            )
                        except Exception as exc:  # noqa: BLE001 - ack 失败不影响本条已送达
                            # 代价是下次重启后本条可能重复投递一次（at-least-once）。
                            logger.warning(
                                "qq-official outbox ack failed for {} ({}); may redeliver after restart",
                                outbox_id,
                                exc,
                            )
                        else:
                            # 仅 ack 成功才记入去重集：服务端仍视为 pending 而
                            # 对账重放时，本桥进程内跳过重复副本；ack 失败不入
                            # 集，副本可再投（保持 at-least-once）。
                            _lru_remember(acked_outbox_ids, outbox_id)
                # SSE 流干净结束（服务端重启/空闲关闭）：同样必须重连续拉。
                logger.warning(
                    "qq-official event stream ended for session {}; reconnecting",
                    session_id,
                )
            except asyncio.CancelledError:
                raise
            except httpx.TimeoutException as exc:  # noqa: BLE001 - idle stream is routine, replay covers it
                # 读超时只代表这条流安静得过头（事件循环被大会话转录重写占住、代理掐线）：
                # 重连按 last_seq 重放积压，不丢投递。真故障仍走下面的 exception 栈。
                logger.warning(
                    "qq-official event stream idle timeout for session {} ({}); reconnecting in {:.0f}s",
                    session_id,
                    type(exc).__name__,
                    backoff,
                )
            except Exception:  # noqa: BLE001 - reconnect loop keeps the pump alive
                logger.exception(
                    "qq-official event pump error for session {}; reconnecting in {:.0f}s",
                    session_id,
                    backoff,
                )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, _PUMP_RECONNECT_MAX_BACKOFF_SECONDS)

    def _note_pump_exit(session_id: str, task: asyncio.Task) -> None:
        """pump 的死因必须留痕：实测它能在打完一条 `pump connecting` 之后静默结束，
        当时只能靠数 18790 的 ESTABLISHED 连接才判断出来。正是这条回执点名了真凶——
        入站消息建好 pump 0.3 秒后出现的 ``cancelled`` 来自桥自身被重启，而不是任务
        建在了别的 loop 上（见 service.py ``stop()`` 不清签名的理由）。
        """
        if task.cancelled():
            logger.warning("qq-official pump cancelled for session {}", session_id)
            return
        error = None
        try:
            error = task.exception()
        except Exception:  # noqa: BLE001 - done callback must never raise
            pass
        if error is not None:
            logger.warning("qq-official pump exited with error for session {}: {}", session_id, error)

    def _spawn_pump(session_id: str, external_key: str) -> bool:
        """Spawn the session pump if absent/dead; True when a new task was created."""
        existing = pump_tasks.get(session_id)
        if existing is not None and not existing.done():
            return False
        task = asyncio.create_task(_pump(session_id, external_key), name=f"qq-official-pump:{session_id}")
        pump_tasks[session_id] = task
        pumps.add(task)
        task.add_done_callback(pumps.discard)
        task.add_done_callback(lambda finished: _note_pump_exit(session_id, finished))
        return True

    async def _reconcile_pending_pumps() -> None:
        """按持久 outbox 的 pending 清单为无存活 pump 的会话建 pump。

        启动时跑一次（进程重启后 sessions 映射清空，pump 只等下一条入站消息才
        建；在那之前服务端启动重放进 hub 的滞留推送没有消费者），随后由常驻
        循环周期调用：服务端重启窗口里账本可能为空导致启动首跑扑空，滞留推送
        稍后才入账（2026-09-14 日报事故）。list 失败只记 warning——对账是兜底
        路径，绝不能让循环或桥启动因它而死。
        """
        try:
            pending = await client.list_pending_outbox()
        except Exception as exc:  # noqa: BLE001 - 对账失败不阻断桥运行
            # 空 str 的异常（如 httpx.ReadTimeout）会把这行打成 "skipped: " 无从判型，
            # 类型名必须跟着走。
            logger.warning("qq-official pending outbox reconcile skipped: {}: {}", type(exc).__name__, exc)
            return
        spawned = 0
        for item in pending:
            pending_session = str(item.get("session_id") or "").strip()
            pending_key = str(item.get("external_key") or "").strip()
            if not pending_session or not pending_key:
                continue
            sessions.setdefault(pending_key, pending_session)
            if _spawn_pump(pending_session, pending_key):
                spawned += 1
        if spawned:
            # 只计真正新建的 pump：常驻对账每 30s 跑一次，幂等重建不得刷假日志。
            logger.info("qq-official spawned {} pump(s) from pending outbox entries", spawned)

    async def _pending_reconcile_loop() -> None:
        while True:
            await asyncio.sleep(_PENDING_RECONCILE_INTERVAL_SECONDS)
            try:
                await _reconcile_pending_pumps()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - reconcile loop must survive
                logger.exception("qq-official pending outbox reconcile pass failed")

    class QqOfficialClient(botpy.Client):
        async def _refresh_bot_identity(self):
            nonlocal last_identity_report
            try:
                me = await self.api.me()
            except Exception as exc:  # noqa: BLE001 - identity lookup is best effort
                logger.warning("qq-official failed to read bot profile: {}", exc)
                return
            if isinstance(me, dict):
                bot_identity["id"] = str(me.get("id") or me.get("union_openid") or "").strip() or bot_identity.get("id", "")
                bot_identity["username"] = str(me.get("username") or "").strip() or bot_identity.get("username", "")
            else:
                bot_identity["id"] = str(getattr(me, "id", "") or "").strip() or bot_identity.get("id", "")
                bot_identity["username"] = (
                    str(getattr(me, "username", "") or "").strip() or bot_identity.get("username", "")
                )
            if not bot_identity.get("id") and not bot_identity.get("username"):
                return
            signature = (bot_identity.get("id", ""), bot_identity.get("username", ""))
            if signature == last_identity_report:
                return
            reporter = getattr(client, "report_identity", None)
            if not callable(reporter):
                return
            try:
                await reporter(bot_id=signature[0], nickname=signature[1])
            except Exception as exc:  # noqa: BLE001 - identity report must not kill the bridge
                logger.warning("qq-official identity report failed: {}", exc)
                return
            last_identity_report = signature
            logger.info(
                "qq-official bot identity loaded: id={} username={}",
                signature[0],
                signature[1],
            )

        async def _identity_poll(self):
            while True:
                await asyncio.sleep(60.0)
                await self._refresh_bot_identity()

        async def on_ready(self):
            nonlocal identity_task
            await self._refresh_bot_identity()
            if identity_task is None or identity_task.done():
                identity_task = asyncio.create_task(
                    self._identity_poll(), name=f"qq-official-identity:{app_id}"
                )
            on_state("connected", "")

        async def _dispatch(
            self,
            external_key: str,
            message,
            *,
            chat_type: str,
        ) -> bool:
            attachments, voice_lines = await _collect_attachments(media_client, message)
            return await on_incoming(
                external_key,
                _normalize_face_markup(
                    _content_of(message),
                    has_image_attachment=any(
                        str(item.get("kind") or "") == "image" for item in attachments
                    ),
                ),
                getattr(message, "id", ""),
                attachments,
                voice_lines,
                [
                    str(getattr(item, "filename", "") or "").strip()
                    for item in (getattr(message, "attachments", None) or [])
                ],
                _sender_of(message, chat_type),
                chat_type,
            )

        async def _dispatch_group(self, message):
            external_key = external_key_for_group(getattr(message, "group_openid", ""))
            # 未读区间不再单独推心跳：提交这一批时由 `_submit_inbound_batch` 取同一份
            # 未消费区间随消息带上（服务端渲染成前置块），提交成功后再标记消费。
            await self._dispatch(external_key, message, chat_type="group")

        async def _background_group_message(self, message):
            # 非 @ 消息只做历史记录，不调用 /messages、不创建回合。
            await _record_group_message(message)

        async def on_group_at_message_create(self, message):
            at_bot_ids = _bot_mention_ids(
                message,
                bot_id=bot_identity.get("id", ""),
                bot_name=bot_identity.get("username", ""),
            )
            message.content = _normalize_mention_tags(
                message,
                bot_ids=at_bot_ids,
                bot_name=bot_identity.get("username", ""),
            )
            await self._dispatch_group(message)

        async def on_group_message_create(self, message):
            # 全量档下平台用这个事件替代 GROUP_AT_MESSAGE_CREATE（@ 消息也走它）。
            # 两条道共用消息 id 幂等键，平台万一两个事件都发也不会起两轮。
            direct_ids = _bot_mention_ids(
                message,
                bot_id=bot_identity.get("id", ""),
                bot_name=bot_identity.get("username", ""),
            )
            global _MENTION_PROBE_REMAINING
            if _MENTION_PROBE_REMAINING > 0:
                mentions = list(getattr(message, "mentions", None) or [])
                logger.info(
                    "qq-official mention probe: content_ids={} mention_ids={} bot_flags={} direct={} known_bot={} self_id={} self_name={} mention_detail={} content_len={}",
                    sorted(_short_mention_id(item) for item in _content_mention_ids(getattr(message, "content", ""))),
                    sorted(_short_mention_id(item) for item in _message_mention_ids(message)),
                    sum(1 for item in mentions if bool(getattr(item, "bot", False))),
                    sorted(_short_mention_id(item) for item in direct_ids),
                    bool(bot_identity.get("id")),
                    _short_mention_id(bot_identity.get("id", "")),
                    str(bot_identity.get("username", "") or "")[:24],
                    [
                        "{}:{}:{}".format(
                            ",".join(sorted(_short_mention_id(value) for value in _mention_ids_of(item))) or "-",
                            "bot" if bool(getattr(item, "bot", False)) else "user",
                            str(getattr(item, "username", "") or "")[:24] or "-",
                        )
                        for item in mentions
                    ],
                    len(str(getattr(message, "content", "") or "")),
                )
                _MENTION_PROBE_REMAINING -= 1
            message.content = _normalize_mention_tags(
                message,
                bot_ids=direct_ids,
                bot_name=bot_identity.get("username", ""),
            )
            if direct_ids:
                await self._dispatch_group(message)
                return
            await self._background_group_message(message)

        async def on_c2c_message_create(self, message):
            await self._dispatch(
                external_key_for_c2c(_openid_of(message)), message, chat_type="dm"
            )

        async def on_at_message_create(self, message):
            await self._dispatch(
                external_key_for_guild(
                    getattr(message, "guild_id", ""), getattr(message, "channel_id", "")
                ),
                message,
                chat_type="guild",
            )

        async def on_direct_message_create(self, message):
            await self._dispatch(
                external_key_for_guild_dm(
                    getattr(message, "guild_id", ""),
                    getattr(getattr(message, "author", None), "id", ""),
                ),
                message,
                chat_type="guild_dm",
            )

    def _content_of(message: Any) -> str:
        content = getattr(message, "content", "")
        return str(content or "").strip()

    def _sender_of(message: Any, chat_type: str) -> dict[str, str]:
        """发送者身份；群消息的昵称/角色由桥的兼容解析器从原始 payload 补回。"""
        author = getattr(message, "author", None) or {}
        if chat_type == "group":
            return {
                "id": str(getattr(author, "member_openid", "") or "").strip(),
                "name": str(getattr(author, "username", "") or "").strip(),
                "role": str(getattr(author, "member_role", "") or "").strip(),
            }
        if chat_type == "dm":
            return {
                "id": str(
                    getattr(author, "user_openid", "") or getattr(author, "id", "") or ""
                ).strip(),
                "name": str(getattr(author, "username", "") or "").strip(),
                "role": "",
            }
        member = getattr(message, "member", None)
        name = str(getattr(author, "username", "") or "").strip() or str(
            getattr(member, "nick", "") or ""
        ).strip()
        return {"id": str(getattr(author, "id", "") or "").strip(), "name": name, "role": ""}

    def _openid_of(message: Any) -> str:
        author = getattr(message, "author", None) or {}
        return str(getattr(author, "user_openid", "") or getattr(author, "id", "") or "").strip()

    bridge_api: Any = None
    reconcile_task: asyncio.Task | None = None
    cleanup_task: asyncio.Task | None = None
    identity_task: asyncio.Task | None = None

    # 重启后没有新入站也要继续处理上次留下的未消费历史。
    for _session_key, _root in list_group_histories(app_id):
        if _session_key in history_stores:
            continue
        _store = GroupHistoryStore(
            root=_root,
            app_id=app_id,
            session_key=_session_key,
            max_bytes=history_max_bytes,
            retention_days=history_retention_days,
            consumed_retention_days=consumed_retention_days,
        )
        _store.ensure()
        history_stores[_session_key] = _store
        _ensure_digest_task(_session_key)
    cleanup_task = asyncio.create_task(
        _history_cleanup_loop(), name="qq-official-history-cleanup"
    )

    try:
        bridge_client = QqOfficialClient(
            intents=intents,
            timeout=_BRIDGE_HTTP_TIMEOUT_SECONDS,
            is_sandbox=sandbox,
            ext_handlers=False,
        )
        bridge_api = getattr(bridge_client, "api", None)
        await _reconcile_pending_pumps()  # 启动首跑（原预热），失败不阻断启动
        # 常驻对账在进入 botpy 网关前拉起：登录期间也在轮询，「服务端晚于桥
        # 就绪/首跑扑空」的窗口由 30s 后的下一轮自动补齐。
        reconcile_task = asyncio.create_task(
            _pending_reconcile_loop(), name="qq-official-pending-reconcile"
        )
        on_state("connecting", "waiting for QQ gateway")
        # NOTE: botpy's ``Client.run()`` is blocking (``run_until_complete`` on the
        # loop captured at construction) and raises "This event loop is already
        # running" when awaited inside the web runtime's live loop. The async
        # entry below keeps botpy on the same loop as uvicorn.
        async with bridge_client:
            # ``ret_coro=True`` 不是可选的：botpy 的 ``_pool_init`` 用
            # ``while not self._closed: await multi_run()`` 驱动，而 ``multi_run``
            # 第一次就把它自己的 ``_session_list`` 原地 pop 空，之后每次返回的都是
            # 一个从不挂起的协程 —— 那个 while 就成了持有 GIL 的忙等，实测把 web 的
            # 事件循环整钉 20 分钟（单核 92%，连 /api/bootstrap/exit 都无人处理）。
            # 所以一份会话列表只跑一次，跑完就交给 ``service._run`` 的退避重连，
            # 由它重新登录换一份新列表。
            gateway = await bridge_client.start(appid=app_id, secret=app_secret, ret_coro=True)
            await gateway
            raise QqGatewaySessionEndedError("QQ 网关会话全部结束，需重新登录")
    finally:
        # 合并窗里未提交的入站消息：先停 flusher，再尽力补投一次。窗口本身只有几秒，
        # 停桥/重登撞上它的概率不低；丢了就是用户那条消息永远没有回合。
        flushers = list(inbound_flushers.values())
        for task in flushers:
            task.cancel()
        for key, batch in list(inbound_batches.items()):
            inbound_batches.pop(key, None)
            if not batch.texts and not batch.attachments:
                continue
            try:
                await asyncio.wait_for(_submit_inbound_batch(key, batch), timeout=3.0)
            except Exception as exc:  # noqa: BLE001 - 停桥时补投是尽力而为
                logger.warning("qq-official pending inbound flush failed for {}: {}", key, exc)
        # 对账循环是本模块定义的普通任务，_is_botpy_task 收割器认不出它，
        # 必须显式取消。
        if reconcile_task is not None:
            reconcile_task.cancel()
        if cleanup_task is not None:
            cleanup_task.cancel()
        if identity_task is not None:
            identity_task.cancel()
        for pump in list(pumps):
            pump.cancel()
        for task in list(digest_tasks.values()):
            task.cancel()
        # botpy's websocket/heartbeat/runner tasks survive the cancellation of
        # ``start()`` (its ``asyncio.wait`` does not cancel its children, and the
        # ws rides a dedicated aiohttp session that ``Client.close()`` cannot
        # reach) — reap them here so a stop/restart really drops the connection.
        leftovers = [task for task in asyncio.all_tasks(asyncio.get_running_loop()) if _is_botpy_task(task)]
        for task in leftovers:
            task.cancel()
        reap = list(pumps) + list(digest_tasks.values()) + leftovers + flushers + ([reconcile_task] if reconcile_task is not None else []) + ([cleanup_task] if cleanup_task is not None else []) + ([identity_task] if identity_task is not None else [])
        if reap:
            await asyncio.gather(*reap, return_exceptions=True)
        await media_client.aclose()
        await client.close()
