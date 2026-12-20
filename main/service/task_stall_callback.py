from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from main.service.task_terminal_callback import (
    TASK_TERMINAL_CALLBACK_PATH,
    resolve_task_terminal_callback_token,
    resolve_task_terminal_callback_url,
)

TASK_STALL_CALLBACK_PATH = "/api/internal/task-stall"
TASK_STALL_REASON_SUSPECTED_STALL = "suspected_stall"
TASK_STALL_REASON_USER_PAUSED = "user_paused"
# 非终态暂停节点全是会话自己停的 / 操作员手动停的：有意为之，不算失速。
# 归到这一档即不可行动（不投递、不重新计时），避免每 10 分钟戳一次"卡住了"。
TASK_STALL_REASON_NODES_PAUSED = "nodes_paused"
TASK_STALL_REASON_WORKER_UNAVAILABLE = "worker_unavailable"
TASK_STALL_REASON_CANCEL_REQUESTED = "cancel_requested"
TASK_STALL_REASON_NOT_IN_PROGRESS = "not_in_progress"
TASK_STALL_REASON_MISSING_TASK = "missing_task"
# 连续节点停在声明了外部唤醒源的 waiting_explicit：设计内待命，不投递也不重新计时。
TASK_STALL_REASON_DESIGNED_IDLE = "designed_idle"
# 中国渠道子系统移除后，`china:*` 会话只剩可读转录，没有活的投递路径。
LEGACY_UNDELIVERABLE_SESSION_PREFIX = "china:"


def task_notice_audience_ok(session_id: Any) -> bool:
    """这条任务的提醒事件有没有活的受众（`web:` 与 `ext:` 渠道会话都算）。

    失速提醒历史上被 `startswith("web:")` 挡成只发网页会话，而 `task_terminal` /
    `task_node_error` / `task_distribution_error` / `shutdown_resume` 四类都没有这个
    限制；渠道会话（`ext:qq-official:*`）静默一小时也无人告知。判据统一到这里，
    避免再被复制成第二份前缀白名单。
    """
    text = str(session_id or "").strip()
    if not text:
        return False
    return not text.startswith(LEGACY_UNDELIVERABLE_SESSION_PREFIX)

_TASK_STALL_REASONS = {
    TASK_STALL_REASON_SUSPECTED_STALL,
    TASK_STALL_REASON_USER_PAUSED,
    TASK_STALL_REASON_NODES_PAUSED,
    TASK_STALL_REASON_WORKER_UNAVAILABLE,
    TASK_STALL_REASON_CANCEL_REQUESTED,
    TASK_STALL_REASON_NOT_IN_PROGRESS,
    TASK_STALL_REASON_MISSING_TASK,
    TASK_STALL_REASON_DESIGNED_IDLE,
}


def _replace_callback_path(url: str, *, expected_path: str, target_path: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    path = str(parsed.path or "").strip()
    if path.endswith(expected_path):
        next_path = f"{path[: -len(expected_path)]}{target_path}"
    elif not path or path == "/":
        next_path = target_path
    else:
        return ""
    return urlunparse(parsed._replace(path=next_path))


def resolve_task_stall_callback_url(*, workspace: Path | str | None = None) -> str:
    terminal_url = resolve_task_terminal_callback_url(workspace=workspace)
    return _replace_callback_path(
        terminal_url,
        expected_path=TASK_TERMINAL_CALLBACK_PATH,
        target_path=TASK_STALL_CALLBACK_PATH,
    )


def resolve_task_stall_callback_token(*, workspace: Path | str | None = None) -> str:
    return resolve_task_terminal_callback_token(workspace=workspace)


def build_task_stall_dedupe_key(*, task_id: str, bucket_minutes: int, last_visible_output_at: str) -> str:
    return (
        f"task-stall:{str(task_id or '').strip()}:"
        f"{max(0, int(bucket_minutes or 0))}:{str(last_visible_output_at or '').strip()}"
    )


def _normalize_task_id(task_id: Any) -> str:
    text = str(task_id or "").strip()
    if text and not text.startswith("task:") and ":" not in text:
        return f"task:{text}"
    return text


def _coerce_positive_int(value: Any, *, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return max(0, int(default or 0))


def _normalize_iso(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _normalize_stall_detail(value: Any) -> dict[str, Any]:
    """停滞事实细节的收纳口：丢空值、限长，绝不发明读不到时的假数。

    缺哪块就不写哪块（会话据此知道"这一拍没有闸口读数"），不填 0——填 0 会被读成
    "闸口空闲"，而真实形态常常是"读数取不到"。
    """
    payload = value if isinstance(value, dict) else {}
    detail: dict[str, Any] = {}
    for key in ("entry_gate", "turn_queue", "upstream_rate", "lane"):
        block = payload.get(key)
        if not isinstance(block, dict):
            continue
        clean = {
            str(name): (_clip_scalar(inner) if not isinstance(inner, (dict, list)) else inner)
            for name, inner in block.items()
            if inner not in (None, "", {}, [])
        }
        if clean:
            detail[str(key)] = clean
    occupiers = payload.get("occupiers")
    if isinstance(occupiers, list) and occupiers:
        detail["occupiers"] = [
            {
                "task_id": str(item.get("task_id") or "").strip(),
                "running": _coerce_positive_int(item.get("running")),
                "queued": _coerce_positive_int(item.get("queued")),
            }
            for item in occupiers[:8]
            if isinstance(item, dict) and str(item.get("task_id") or "").strip()
        ]
    return detail


def _clip_scalar(value: Any) -> Any:
    if isinstance(value, str):
        return value[:200]
    return value


def normalize_task_stall_reason(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in _TASK_STALL_REASONS else TASK_STALL_REASON_SUSPECTED_STALL


def normalize_task_stall_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    source = payload if isinstance(payload, dict) else {}
    task_id = _normalize_task_id(source.get("task_id") or source.get("taskId"))
    session_id = str(source.get("session_id") or source.get("sessionId") or "").strip() or "web:shared"
    title = str(source.get("title") or task_id).strip() or task_id
    last_visible_output_at = _normalize_iso(
        source.get("last_visible_output_at") or source.get("lastVisibleOutputAt")
    )
    bucket_minutes = _coerce_positive_int(
        source.get("bucket_minutes") or source.get("bucketMinutes"),
        default=0,
    )
    stalled_minutes = _coerce_positive_int(
        source.get("stalled_minutes") or source.get("stalledMinutes"),
        default=bucket_minutes,
    )
    if not task_id or not last_visible_output_at or bucket_minutes <= 0:
        return {}
    # The dedupe key is always recomputed server-side as the canonical key.
    # Callers that supply their own dedupe_key/dedupeKey are ignored: variant
    # keys used to bypass exact-key dedupe and re-trigger stall notifications.
    dedupe_key = build_task_stall_dedupe_key(
        task_id=task_id,
        bucket_minutes=bucket_minutes,
        last_visible_output_at=last_visible_output_at,
    )
    return {
        "dedupe_key": dedupe_key,
        "task_id": task_id,
        "session_id": session_id,
        "title": title,
        "stalled_minutes": stalled_minutes,
        "bucket_minutes": bucket_minutes,
        "last_visible_output_at": last_visible_output_at,
        # 同一次静默窗口里这份通知是第几次送达（0 = 没有读数，渲染侧不印这行）。
        # 富化点在注入侧 `session_service._enrich_event_payload_for_lane`；这里保留字段
        # 是因为归一化白名单一旦把它漏掉，任何"先归一化再富化"的重排都会静默丢读数。
        "delivery_index": _coerce_positive_int(source.get("delivery_index") or source.get("deliveryIndex"), default=0),
        "reason": normalize_task_stall_reason(source.get("reason")),
        "brief_text": str(source.get("brief_text") or source.get("briefText") or "").strip(),
        # 停滞的**事实**细节（闸位/上游限流/谁占容量/卡在哪个相位）。这份只增判读材料，
        # 不承载动作建议；正文渲染见 `g3ku/heartbeat/prompt_lane.py::_task_stall_lines`。
        "stall_detail": _normalize_stall_detail(
            source.get("stall_detail") or source.get("stallDetail")
        ),
        "latest_node_summary": str(
            source.get("latest_node_summary") or source.get("latestNodeSummary") or ""
        ).strip(),
        "runtime_summary_excerpt": str(
            source.get("runtime_summary_excerpt") or source.get("runtimeSummaryExcerpt") or ""
        ).strip(),
        "perf_window_summary": str(
            source.get("perf_window_summary") or source.get("perfWindowSummary") or ""
        ).strip()[:400],
        "paused_nodes": [
            {
                "node_id": str(item.get("node_id") or item.get("nodeId") or "").strip(),
                "pause_reason": str(item.get("pause_reason") or item.get("pauseReason") or "").strip(),
                "remark": str(item.get("remark") or "").strip(),
            }
            for item in list(source.get("paused_nodes") or source.get("pausedNodes") or [])
            if isinstance(item, dict) and str(item.get("node_id") or item.get("nodeId") or "").strip()
        ],
    }
