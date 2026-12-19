"""新会话空态概览的聚合读面。

三条 token 车道互不重叠，各有各的账，形状也不同：

- 会话：`sessions/*.jsonl` 转录行上的 `usage`（按文件 size+mtime 增量重扫）；
- 任务：`task_model_calls` 的 `delta_usage`（按 seq 游标增量——任务行上的
  `token_usage` 汇总没有消耗时间，按日分桶只能靠调用行）；
- 记忆：`.g3ku/memory-requests/*.json` 的 `usage`（键名是 `cache_read_tokens`）。

重活一律不在请求路径上：后台线程按 TTL 增量刷新并把游标落盘，接口只读快照，
状态计数（会话/任务/订阅/后台作业等）每次请求现算——那些都是廉价的 COUNT。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger

from g3ku.runtime import owned_processes

USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_hit_tokens", "call_count")

_STATE_VERSION = 1
_STATE_FILENAME = "overview-usage.json"
_REFRESH_TTL_SECONDS = 30.0
_TREND_DAYS = 7
_DAY_KEEP = 30
_TASK_CALL_PAGE = 5000
_MEMORY_HEAD_BYTES = 8192
_MEMORY_TAIL_BYTES = 8192
_MEMORY_FULL_PARSE_LIMIT = 1_000_000
_MEMORY_DOMAIN_DIRNAMES = ("groups", "dms", "sessions", "tasks")

_CREATED_AT_RE = re.compile(r'"created_at"\s*:\s*"([^"]+)"')
_BATCH_OP_RE = re.compile(r'"batch_op"\s*:\s*"([^"]+)"')
_USAGE_BLOCK_RE = re.compile(r'"usage"\s*:\s*\{([^{}]*)\}')
_USAGE_NUMBER_RE = re.compile(
    r'"(input_tokens|output_tokens|cache_hit_tokens|cache_read_tokens|call_count)"\s*:\s*(\d+)'
)

_state_lock = threading.RLock()
_state: dict[str, Any] | None = None
_snapshot: dict[str, Any] | None = None
_snapshot_built_at = 0.0
_refreshing = False


def _blank_usage() -> dict[str, int]:
    return {field: 0 for field in USAGE_FIELDS}


def _coerce_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _usage_from_mapping(usage: Any) -> dict[str, int]:
    """把各车道形状不一的 usage 归一成同一套键。

    记忆车道的缓存键是 `cache_read_tokens`，会话/任务车道是 `cache_hit_tokens`；
    不归一的话三条卡片的缓存列根本对不上。
    """
    if not isinstance(usage, dict):
        return _blank_usage()
    cache_hit = _coerce_int(usage.get("cache_hit_tokens")) or _coerce_int(usage.get("cache_read_tokens"))
    call_count = _coerce_int(usage.get("call_count"))
    return {
        "input_tokens": _coerce_int(usage.get("input_tokens")),
        "output_tokens": _coerce_int(usage.get("output_tokens")),
        "cache_hit_tokens": cache_hit,
        "call_count": call_count if call_count else 1,
    }


def _add_usage(target: dict[str, int], usage: dict[str, int]) -> None:
    for field in USAGE_FIELDS:
        target[field] = _coerce_int(target.get(field)) + _coerce_int(usage.get(field))


def _total_tokens(usage: dict[str, Any]) -> int:
    return _coerce_int(usage.get("input_tokens")) + _coerce_int(usage.get("output_tokens")) + _coerce_int(
        usage.get("cache_hit_tokens")
    )


def _with_total(usage: dict[str, Any]) -> dict[str, Any]:
    payload = {field: _coerce_int(usage.get(field)) for field in USAGE_FIELDS}
    payload["total_tokens"] = _total_tokens(payload)
    return payload


def _today() -> date:
    return datetime.now().date()


def _day_key(value: Any) -> str:
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 else ""


def _prune_days(by_day: dict[str, Any], *, today: date) -> dict[str, dict[str, int]]:
    floor = (today - timedelta(days=_DAY_KEEP)).isoformat()
    return {
        day: {field: _coerce_int(values.get(field)) for field in USAGE_FIELDS}
        for day, values in by_day.items()
        if isinstance(values, dict) and str(day) >= floor
    }


def _normalize_usage_map(raw: Any) -> dict[str, dict[str, int]]:
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): {field: _coerce_int((values or {}).get(field)) for field in USAGE_FIELDS}
        for key, values in raw.items()
        if isinstance(values, dict)
    }


def _state_path(workspace: Path) -> Path:
    return workspace / ".g3ku" / _STATE_FILENAME


def _load_state(workspace: Path) -> dict[str, Any]:
    payload: Any = {}
    try:
        payload = json.loads(_state_path(workspace).read_text(encoding="utf-8"))
    except Exception:
        payload = {}
    if not isinstance(payload, dict) or _coerce_int(payload.get("version")) != _STATE_VERSION:
        payload = {}
    session_files = payload.get("session_files")
    memory_dirs = payload.get("memory_dirs")
    return {
        "version": _STATE_VERSION,
        "session_files": dict(session_files) if isinstance(session_files, dict) else {},
        "task_seq": _coerce_int(payload.get("task_seq")),
        "task_totals": _normalize_usage_map({"total": payload.get("task_totals")}).get("total", _blank_usage()),
        "task_by_day": _normalize_usage_map(payload.get("task_by_day")),
        "task_by_model": _normalize_usage_map(payload.get("task_by_model")),
        "memory_dirs": dict(memory_dirs) if isinstance(memory_dirs, dict) else {},
    }


def _persist_state(workspace: Path, state: dict[str, Any]) -> None:
    path = _state_path(workspace)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    except Exception:
        logger.debug("overview usage state persist skipped", exc_info=True)


def _scan_transcript(path: Path) -> tuple[dict[str, int], dict[str, dict[str, int]], int]:
    totals = _blank_usage()
    by_day: dict[str, dict[str, int]] = {}
    turns = 0
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except Exception:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("usage"), dict):
                continue
            usage = _usage_from_mapping(row.get("usage"))
            _add_usage(totals, usage)
            day = _day_key(row.get("timestamp"))
            if day:
                _add_usage(by_day.setdefault(day, _blank_usage()), usage)
            turns += 1
    return totals, by_day, turns


def _refresh_session_lane(workspace: Path, state: dict[str, Any], *, today: date) -> None:
    files = state["session_files"]
    seen: set[str] = set()
    sessions_dir = workspace / "sessions"
    try:
        paths = sorted(sessions_dir.glob("*.jsonl"))
    except OSError:
        paths = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        seen.add(path.name)
        entry = files.get(path.name)
        if (
            isinstance(entry, dict)
            and _coerce_int(entry.get("size")) == stat.st_size
            and float(entry.get("mtime") or 0.0) == stat.st_mtime
        ):
            continue
        try:
            totals, by_day, turns = _scan_transcript(path)
        except Exception:
            logger.debug("overview transcript scan skipped for {}", path.name, exc_info=True)
            continue
        files[path.name] = {
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "totals": totals,
            "by_day": _prune_days(by_day, today=today),
            "turns": turns,
        }
    for name in list(files):
        if name not in seen:
            files.pop(name, None)


def _refresh_task_lane(store: Any, state: dict[str, Any], *, today: date) -> None:
    if store is None:
        return
    after_seq = _coerce_int(state.get("task_seq"))
    totals = dict(state.get("task_totals") or _blank_usage())
    by_day = dict(state.get("task_by_day") or {})
    by_model = dict(state.get("task_by_model") or {})
    while True:
        try:
            rows = store.list_task_model_call_usage(after_seq=after_seq, limit=_TASK_CALL_PAGE)
        except Exception:
            logger.debug("overview task call scan skipped", exc_info=True)
            return
        if not rows:
            break
        for row in rows:
            after_seq = max(after_seq, _coerce_int(row.get("seq")))
            payload = row.get("payload")
            try:
                data = json.loads(payload) if isinstance(payload, str) else {}
            except Exception:
                data = {}
            if not isinstance(data, dict):
                data = {}
            delta = data.get("delta_usage")
            day = _day_key(row.get("created_at"))
            usage = _usage_from_mapping(delta) if isinstance(delta, dict) else None
            if usage:
                _add_usage(totals, usage)
                if day:
                    _add_usage(by_day.setdefault(day, _blank_usage()), usage)
            models = data.get("delta_usage_by_model")
            if isinstance(models, list) and models:
                for item in models:
                    if not isinstance(item, dict):
                        continue
                    key = str(item.get("model_key") or item.get("provider_model") or "unknown").strip() or "unknown"
                    _add_usage(by_model.setdefault(key, _blank_usage()), _usage_from_mapping(item))
            elif usage:
                _add_usage(by_model.setdefault("unknown", _blank_usage()), usage)
        if len(rows) < _TASK_CALL_PAGE:
            break
    state["task_seq"] = after_seq
    state["task_totals"] = totals
    state["task_by_day"] = _prune_days(by_day, today=today)
    state["task_by_model"] = by_model


def _memory_request_dirs(workspace: Path) -> list[Path]:
    dirs: list[Path] = []
    root = workspace / ".g3ku" / "memory-requests"
    if root.is_dir():
        dirs.append(root)
    for dirname in _MEMORY_DOMAIN_DIRNAMES:
        try:
            domains = sorted((workspace / "memory" / dirname).glob("*"))
        except OSError:
            continue
        for domain in domains:
            candidate = domain / ".g3ku" / "memory-requests"
            if candidate.is_dir():
                dirs.append(candidate)
    return dirs


def _usage_from_text(text: str) -> dict[str, int] | None:
    match = _USAGE_BLOCK_RE.search(text)
    if not match:
        return None
    numbers = {key: _coerce_int(value) for key, value in _USAGE_NUMBER_RE.findall(match.group(1))}
    if not numbers:
        return None
    return _usage_from_mapping(numbers)


def _read_memory_artifact(path: Path, size: int) -> dict[str, Any] | None:
    """只读头尾两段取 `created_at` / `batch_op` / `usage`。

    artifact 中间是整段请求与响应（实盘 13.6k 个文件共 2.7 GB），`usage` 与
    `usage_counted` 固定写在最末，`created_at` / `batch_op` 固定写在最前，所以
    头尾各 8 KB 就够；尾部没解析出 usage 而 `usage_counted` 又在场时退回整包解析。
    """
    try:
        with path.open("rb") as handle:
            head = handle.read(_MEMORY_HEAD_BYTES)
            if size > _MEMORY_HEAD_BYTES:
                handle.seek(max(0, size - _MEMORY_TAIL_BYTES))
                tail = handle.read()
            else:
                tail = head
    except OSError:
        return None
    head_text = head.decode("utf-8", "ignore")
    tail_text = tail.decode("utf-8", "ignore")
    batch_op = _BATCH_OP_RE.search(head_text)
    if not batch_op:
        return None
    created_at = _CREATED_AT_RE.search(head_text)
    usage = _usage_from_text(tail_text)
    if usage is None and "usage_counted" in tail_text and size <= _MEMORY_FULL_PARSE_LIMIT:
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            payload = None
        usage = _usage_from_mapping(payload.get("usage")) if isinstance(payload, dict) else None
    return {
        "batch_op": str(batch_op.group(1) or "").strip() or "unknown",
        "created_at": str(created_at.group(1) or "") if created_at else "",
        "usage": usage or _blank_usage(),
    }


def _refresh_memory_dir(directory: Path, entry: dict[str, Any], *, today: date) -> dict[str, Any]:
    totals = dict(entry.get("totals") or _blank_usage())
    by_day = dict(entry.get("by_day") or {})
    by_op = dict(entry.get("by_op") or {})
    requests = _coerce_int(entry.get("requests"))
    watermark = float(entry.get("watermark") or 0.0)
    files = _coerce_int(entry.get("files"))
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return entry
    stats: list[tuple[os.DirEntry[str], os.stat_result]] = []
    settled = 0
    for item in entries:
        if not item.name.endswith(".json"):
            continue
        try:
            stat = item.stat()
        except OSError:
            continue
        stats.append((item, stat))
        if stat.st_mtime <= watermark:
            settled += 1
    reset = settled != files
    if reset:
        # 已结算文件数对不上（删除或漏扫）：这一域整体重算，保证不重不漏。
        totals = _blank_usage()
        by_day = {}
        by_op = {}
        requests = 0
        watermark = 0.0
    started = time.time()
    newest = watermark
    scanned = 0
    for item, stat in stats:
        if stat.st_mtime <= watermark:
            continue
        scanned += 1
        newest = max(newest, stat.st_mtime)
        record = _read_memory_artifact(Path(item.path), stat.st_size)
        if record is None:
            continue
        usage = record["usage"]
        requests += 1
        _add_usage(totals, usage)
        day = _day_key(record["created_at"])
        if day:
            _add_usage(by_day.setdefault(day, _blank_usage()), usage)
        _add_usage(by_op.setdefault(record["batch_op"], _blank_usage()), usage)
    return {
        # 水位取"本轮开始"与"本轮吃到的最新 mtime"里更大的那个：下一轮只扫严格更新的
        # 文件，本轮已计过的不会二次计入；漏扫由下一轮的 settled/files 对账兜住。
        "watermark": max(started, newest),
        "files": scanned if reset else settled + scanned,
        "totals": totals,
        "by_day": _prune_days(by_day, today=today),
        "by_op": by_op,
        "requests": requests,
    }


def _refresh_memory_lane(workspace: Path, state: dict[str, Any], *, today: date) -> None:
    dirs_state = state["memory_dirs"]
    seen: set[str] = set()
    for directory in _memory_request_dirs(workspace):
        key = str(directory)
        seen.add(key)
        entry = dirs_state.get(key)
        dirs_state[key] = _refresh_memory_dir(
            directory,
            entry if isinstance(entry, dict) else {},
            today=today,
        )
    for key in list(dirs_state):
        if key not in seen:
            dirs_state.pop(key, None)


def _aggregate_memory_dirs(dirs_state: dict[str, Any]) -> tuple[dict[str, int], dict[str, Any], dict[str, Any], int]:
    totals = _blank_usage()
    by_day: dict[str, dict[str, int]] = {}
    by_op: dict[str, dict[str, int]] = {}
    requests = 0
    for entry in dirs_state.values():
        if not isinstance(entry, dict):
            continue
        _add_usage(totals, entry.get("totals") or {})
        requests += _coerce_int(entry.get("requests"))
        for day, usage in (entry.get("by_day") or {}).items():
            _add_usage(by_day.setdefault(str(day), _blank_usage()), usage or {})
        for op, usage in (entry.get("by_op") or {}).items():
            _add_usage(by_op.setdefault(str(op), _blank_usage()), usage or {})
    return totals, by_day, by_op, requests


def _snapshot_from_state(state: dict[str, Any], *, today: date) -> dict[str, Any]:
    session_totals = _blank_usage()
    session_by_day: dict[str, dict[str, int]] = {}
    session_turns = 0
    top_sessions: list[dict[str, Any]] = []
    for name, entry in state["session_files"].items():
        if not isinstance(entry, dict):
            continue
        totals = entry.get("totals") or {}
        _add_usage(session_totals, totals)
        session_turns += _coerce_int(entry.get("turns"))
        for day, usage in (entry.get("by_day") or {}).items():
            _add_usage(session_by_day.setdefault(str(day), _blank_usage()), usage or {})
        top_sessions.append({"file": str(name), **_with_total(totals)})
    top_sessions.sort(key=lambda item: _coerce_int(item.get("total_tokens")), reverse=True)

    memory_totals, memory_by_day, memory_by_op, memory_requests = _aggregate_memory_dirs(state["memory_dirs"])
    task_totals = state.get("task_totals") or _blank_usage()
    task_by_day = state.get("task_by_day") or {}
    task_by_model = state.get("task_by_model") or {}

    trend: list[dict[str, Any]] = []
    for offset in range(_TREND_DAYS - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        session_usage = session_by_day.get(day) or _blank_usage()
        task_usage = task_by_day.get(day) or _blank_usage()
        memory_usage = memory_by_day.get(day) or _blank_usage()
        combined = _blank_usage()
        for usage in (session_usage, task_usage, memory_usage):
            _add_usage(combined, usage)
        trend.append(
            {
                "date": day,
                "session": _with_total(session_usage),
                "task": _with_total(task_usage),
                "memory": _with_total(memory_usage),
                "total": _with_total(combined),
            }
        )

    total = _blank_usage()
    for usage in (session_totals, task_totals, memory_totals):
        _add_usage(total, usage)

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "usage": {
            "session": {
                **_with_total(session_totals),
                "today": _with_total(session_by_day.get(today.isoformat()) or _blank_usage()),
                "sessions": len(state["session_files"]),
                "turns": session_turns,
            },
            "task": {
                **_with_total(task_totals),
                "today": _with_total(task_by_day.get(today.isoformat()) or _blank_usage()),
                "by_model": {
                    key: _with_total(usage) for key, usage in sorted(
                        task_by_model.items(),
                        key=lambda item: _total_tokens(item[1]),
                        reverse=True,
                    )
                },
            },
            "memory": {
                **_with_total(memory_totals),
                "today": _with_total(memory_by_day.get(today.isoformat()) or _blank_usage()),
                "by_op": {key: _with_total(usage) for key, usage in memory_by_op.items()},
                "requests": memory_requests,
            },
            "total": _with_total(total),
        },
        "trend": trend,
        "top_sessions": top_sessions[:8],
    }


def _empty_snapshot() -> dict[str, Any]:
    return {
        "generated_at": "",
        "usage": {
            "session": {**_with_total(_blank_usage()), "today": _with_total(_blank_usage()), "sessions": 0, "turns": 0},
            "task": {**_with_total(_blank_usage()), "today": _with_total(_blank_usage()), "by_model": {}},
            "memory": {**_with_total(_blank_usage()), "today": _with_total(_blank_usage()), "by_op": {}, "requests": 0},
            "total": _with_total(_blank_usage()),
        },
        "trend": [],
        "top_sessions": [],
    }


def _refresh_worker(workspace: Path, store: Any) -> None:
    global _state, _snapshot, _snapshot_built_at, _refreshing
    try:
        with _state_lock:
            if _state is None:
                _state = _load_state(workspace)
            state = _state
        today = _today()
        _refresh_session_lane(workspace, state, today=today)
        _refresh_task_lane(store, state, today=today)
        _refresh_memory_lane(workspace, state, today=today)
        _persist_state(workspace, state)
        snapshot = _snapshot_from_state(state, today=today)
    except Exception:
        logger.exception("overview usage refresh failed")
        snapshot = None
    with _state_lock:
        if snapshot is not None:
            _snapshot = snapshot
            _snapshot_built_at = time.monotonic()
        _refreshing = False


def request_usage_snapshot(*, workspace: Path, store: Any) -> dict[str, Any]:
    """返回最近一份用量快照；过期就在后台线程起一次增量刷新，本调用不等待。

    首次调用还没有快照时返回全零骨架并立刻起刷新，前端据此显示"统计中"。
    """
    global _refreshing
    with _state_lock:
        snapshot = _snapshot
        stale = snapshot is None or (time.monotonic() - _snapshot_built_at) > _REFRESH_TTL_SECONDS
        start = stale and not _refreshing
        if start:
            _refreshing = True
    if start:
        threading.Thread(
            target=_refresh_worker,
            args=(workspace, store),
            name="ceo-overview-usage",
            daemon=True,
        ).start()
    payload = dict(snapshot or _empty_snapshot())
    payload["pending"] = snapshot is None
    return payload


def _session_counts(catalog: dict[str, Any]) -> dict[str, int]:
    items = list(catalog.get("items") or [])
    for group in list(catalog.get("channel_groups") or []):
        if isinstance(group, dict):
            items.extend(list(group.get("items") or []))
    counts = {"total": 0, "running": 0, "paused": 0, "error": 0, "idle": 0, "pending_interrupts": 0}
    for item in items:
        if not isinstance(item, dict):
            continue
        counts["total"] += 1
        status = str(item.get("status") or "").strip().lower()
        if bool(item.get("is_running")) or status == "running":
            counts["running"] += 1
        elif status == "paused":
            counts["paused"] += 1
        elif status == "error":
            counts["error"] += 1
        else:
            counts["idle"] += 1
        counts["pending_interrupts"] += _coerce_int(item.get("pending_interrupt_count"))
    return counts


def _task_counts(service: Any) -> dict[str, Any]:
    counts = {
        "total": 0,
        "standby": 0,
        "continuous": 0,
        "unread": 0,
        "paused": 0,
        "nodes": 0,
        "error_nodes": 0,
        "errors": 0,
        "retries": 0,
        "disk_usage_bytes": 0,
        "by_status": {},
        "failure_classes": {},
    }
    if service is None:
        return counts
    try:
        items = list(service.query_service.get_tasks(None, "all"))
    except Exception:
        logger.debug("overview task list skipped", exc_info=True)
        items = []
    by_status: Counter[str] = Counter()
    failure_classes: Counter[str] = Counter()
    for item in items:
        status = str(getattr(item, "status", "") or "").strip().lower() or "unknown"
        by_status[status] += 1
        counts["total"] += 1
        counts["standby"] += 1 if bool(getattr(item, "standby", False)) else 0
        counts["continuous"] += 1 if bool(getattr(item, "continuous", False)) else 0
        counts["unread"] += 1 if bool(getattr(item, "is_unread", False)) else 0
        counts["paused"] += 1 if bool(getattr(item, "is_paused", False)) else 0
        counts["nodes"] += _coerce_int(getattr(item, "node_count", 0))
        counts["error_nodes"] += _coerce_int(getattr(item, "error_node_count", 0))
        counts["errors"] += _coerce_int(getattr(item, "error_count", 0))
        counts["retries"] += _coerce_int(getattr(item, "retry_count", 0))
        counts["disk_usage_bytes"] += _coerce_int(getattr(item, "disk_usage_bytes", 0))
        if status == "failed":
            failure_class = str(getattr(item, "failure_class", "") or "").strip()
            if failure_class:
                failure_classes[failure_class] += 1
    counts["by_status"] = dict(by_status)
    counts["failure_classes"] = dict(failure_classes)
    return counts


def _memory_lane_status(workspace: Path) -> dict[str, Any]:
    queue_depth = 0
    failed_batches = 0
    dream_pending = 0
    dream_error = ""
    domains = 0
    roots = [workspace] + [
        domain
        for dirname in _MEMORY_DOMAIN_DIRNAMES
        for domain in sorted((workspace / "memory" / dirname).glob("*"))
        if domain.is_dir()
    ]
    for root in roots:
        memory_dir = root / "memory"
        if not memory_dir.is_dir():
            continue
        domains += 1
        queue_depth += _count_queue_rows(memory_dir / "queue.jsonl")
        failed_batches += _count_jsonl_rows(memory_dir / "failed.jsonl")
        try:
            state = json.loads((memory_dir / "dream_state.json").read_text(encoding="utf-8"))
        except Exception:
            state = None
        if isinstance(state, dict):
            dream_pending += len(list(state.get("pending_memory_ids") or [])) + len(
                list(state.get("pending_note_refs") or [])
            )
            dream_error = dream_error or str(state.get("last_error") or "").strip()
    return {
        "domains": domains,
        "queue_depth": queue_depth,
        "failed_batches": failed_batches,
        "dream_pending": dream_pending,
        "dream_last_error": dream_error,
    }


def _count_jsonl_rows(path: Path) -> int:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0
    return sum(1 for line in text.splitlines() if line.strip())


def _count_queue_rows(path: Path) -> int:
    """队列深度与记忆管理器同口径：`op=reflux` 的结算行不算待处理请求。"""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0
    rows = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except Exception:
            continue
        if isinstance(payload, dict) and str(payload.get("op") or "").strip().lower() == "reflux":
            continue
        rows += 1
    return rows


def attach_top_session_meta(
    rows: Any,
    *,
    catalog: dict[str, Any],
    session_manager: Any,
) -> list[dict[str, Any]]:
    """把用量快照里的转录文件名换成会话键与标题（前端据此渲染可点击的排行）。"""
    index: dict[str, dict[str, str]] = {}
    if session_manager is not None:
        items = list(catalog.get("items") or [])
        for group in list(catalog.get("channel_groups") or []):
            if isinstance(group, dict):
                items.extend(list(group.get("items") or []))
        for item in items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("session_id") or "").strip()
            if not key:
                continue
            try:
                name = Path(session_manager.get_path(key)).name
            except Exception:
                continue
            index[name] = {"session_id": key, "title": str(item.get("title") or "").strip()}
    result: list[dict[str, Any]] = []
    for row in list(rows or []):
        if not isinstance(row, dict):
            continue
        meta = index.get(str(row.get("file") or "")) or {"session_id": "", "title": ""}
        result.append({**row, **meta})
    return result


def build_overview_status(*, agent: Any, catalog: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """廉价状态计数：全部走 COUNT / 现成读面，随请求现算。"""
    # 延迟导入：tool_jobs 在进程里先被 main 那一侧拉起时，直接顶层导入会撞上循环。
    from g3ku.runtime.tool_jobs import TOOL_JOB_ACTIVE_STATUSES

    service = getattr(agent, "main_task_service", None) if agent is not None else None
    store = getattr(service, "store", None) if service is not None else None

    def _safe(getter, default):
        try:
            return getter()
        except Exception:
            logger.debug("overview status read skipped", exc_info=True)
            return default

    worker_payload = _safe(lambda: dict(service.worker_status_payload()), {}) if service is not None else {}
    subscriptions = _safe(lambda: list(store.list_event_subscriptions(include_removed=False)), [])
    tool_jobs_running = _safe(lambda: store.count_tool_jobs(statuses=tuple(TOOL_JOB_ACTIVE_STATUSES)), 0)
    owned = _safe(lambda: owned_processes.list_all_owned(alive_only=True), [])
    node_pauses = _safe(lambda: store.count_task_node_pauses(), 0)
    node_pauses_undelivered = _safe(lambda: store.count_task_node_pauses(undelivered_only=True), 0)
    stall_alerts = _safe(lambda: store.count_pending_task_stall_outbox(), 0)

    return {
        "sessions": _session_counts(catalog),
        "tasks": _task_counts(service),
        "attention": {
            "node_pauses": node_pauses,
            "node_pauses_undelivered": node_pauses_undelivered,
            "stall_alerts": stall_alerts,
        },
        "worker": {
            "online": bool(worker_payload.get("worker_online")),
            "state": str(worker_payload.get("worker_state") or ""),
            "last_seen_at": str(worker_payload.get("worker_last_seen_at") or ""),
            "tool_pressure_state": str(worker_payload.get("tool_pressure_state") or ""),
            "tool_running": _coerce_int(worker_payload.get("tool_pressure_running_count")),
            "tool_waiting": _coerce_int(worker_payload.get("tool_pressure_waiting_count")),
            "node_running": _coerce_int(worker_payload.get("node_queue_running_count")),
            "node_waiting": _coerce_int(worker_payload.get("node_queue_waiting_count")),
            "entry_gate_queued": _coerce_int(worker_payload.get("entry_gate_queued_total")),
        },
        "memory": _memory_lane_status(workspace),
        "subscriptions": {
            "total": len(subscriptions),
            "enabled": sum(1 for row in subscriptions if bool((row or {}).get("enabled"))),
        },
        "tool_jobs": {
            "running": tool_jobs_running,
            "owned_processes": len(owned),
        },
    }
