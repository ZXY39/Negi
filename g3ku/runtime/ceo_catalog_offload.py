"""CEO 会话目录构建的事件循环卸载层。

`build_ceo_session_catalog` 需要遍历全部 CEO/渠道会话——含数十 MB 的转录
文件（冷缓存时逐行 JSON 解析）。它发生在 `/ws/ceo` 连接（每次重连两次）
与 `GET /api/ceo/sessions` 等路径上。若留在事件循环里同步执行，期间整个
web 服务停摆：任务大厅的 `/api/tasks`、`worker-status`、任务列表 WS 握手
全部挂起——即"切回任务大厅卡顿"的根因（浏览器标签页休眠唤醒后 CEO WS
重连，冷缓存目录构建独占事件循环数秒到数十秒）。

本模块提供：

- 专用单线程执行器 `run_off_event_loop`：目录构建/转录加载统一在此串行
  执行，事件循环只做 `await`，不再被同步 CPU/磁盘工作独占。
- 短 TTL 目录缓存 + 代际号：一次 WS 连接内的两次目录构建、以及紧随其后的
  发布/REST 调用直接命中缓存；写侧（新建/重命名/删除会话）经
  `store_ceo_catalog_cache` 刷新缓存并提升代际，使在途异步构建的过期结果
  不会被写回。

注意：`SessionManager` 无内置并发保护，目录构建又在工作线程读取会话对象，
因此 `SessionManager.get_or_create` 的加载路径加了锁，避免同一会话被两个
线程重复加载成两个分叉对象。
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

from g3ku.runtime.web_ceo_sessions import build_ceo_session_catalog

_T = TypeVar('_T')

# 会话 IO 执行器：转录加载/目录构建/握手恢复都在这里跑。4 个 worker 让不同会话
# 的冷加载可以并行；同一会话的重复加载由 SessionManager 的 per-key 锁 +
# double-check 收敛成一个对象，不会分叉。
_CEO_SESSION_IO_EXECUTOR = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix='ceo-session-io',
)

_CATALOG_CACHE_TTL_SECONDS = 3.0
_catalog_cache_lock = threading.Lock()
# 单条目目录缓存：(monotonic_built_at, catalog, built_for_active_session_id)。
# 目录本体与 active 会话无关，原先按 active_session_id 分 key 导致每次切会话都重建
# （热 47ms / 冷 382ms）；返回时按请求的 active 重算 is_active，不把某次请求的
# active 标记写回缓存。TTL 仍保留 3s（写侧另有代际失效），见报告里的取舍说明。
_catalog_cache: tuple[float, dict[str, Any], str] | None = None
# 代际号：写侧刷新缓存时递增，废弃所有在途异步构建的存储意图。
_catalog_generation = 0
# 全进程同一时刻只跑一次冷构建：不同 active 会话的握手与 REST activate 会同时
# miss，目录本体与 active 无关，重复构建没有意义。
_CATALOG_INFLIGHT_KEY = ""
_catalog_inflight: dict[str, asyncio.Future] = {}


def _catalog_with_active_session(catalog: dict[str, Any], active_session_id: str) -> dict[str, Any]:
    """按请求的 active 会话重算 is_active / active_session_id / active_session_family。

    返回浅拷贝：items 与 channel_groups[].items 逐条复制，绝不改写缓存里的目录本体。
    非目录形状的字典（测试/占位载荷）原样返回，保持旧缓存语义。
    """
    if not isinstance(catalog, dict) or 'items' not in catalog:
        return catalog
    target = str(active_session_id or '').strip()
    if str(catalog.get('active_session_id') or '').strip() == target:
        # 目录就是按这个 active 构建的：原样返回，保持调用方按 identity 判缓存命中的契约。
        return catalog

    def _flagged(rows: Any) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for raw in list(rows or []):
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            item['is_active'] = str(item.get('session_id') or '').strip() == target
            result.append(item)
        return result

    adjusted = dict(catalog)
    adjusted['items'] = _flagged(catalog.get('items'))
    channel_groups: list[dict[str, Any]] = []
    channel_items: list[dict[str, Any]] = []
    for raw_group in list(catalog.get('channel_groups') or []):
        if not isinstance(raw_group, dict):
            continue
        group = dict(raw_group)
        group['items'] = _flagged(raw_group.get('items'))
        channel_groups.append(group)
        channel_items.extend(group['items'])
    adjusted['channel_groups'] = channel_groups
    if '_channel_items' in catalog:
        adjusted['_channel_items'] = [dict(item) for item in channel_items]
    adjusted['active_session_id'] = target
    adjusted['active_session_family'] = (
        'channel' if target in {str(item.get('session_id') or '') for item in channel_items} else 'local'
    )
    return adjusted


async def run_off_event_loop(func: Callable[[], _T]) -> _T:
    """在 CEO 会话 IO 专用线程执行同步工作，事件循环仅等待结果。"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_CEO_SESSION_IO_EXECUTOR, func)


def peek_ceo_catalog_cache(active_session_id: str) -> dict[str, Any] | None:
    """TTL 内命中返回目录（按请求的 active 重算标记），否则 None（不触发构建）。"""
    key = str(active_session_id or '').strip()
    with _catalog_cache_lock:
        entry = _catalog_cache
        if entry is None:
            return None
        built_at, catalog, built_for = entry
        if time.monotonic() - built_at > _CATALOG_CACHE_TTL_SECONDS:
            return None
    if not isinstance(catalog, dict):
        return None
    if built_for == key:
        return catalog
    return _catalog_with_active_session(catalog, key)


def store_ceo_catalog_cache(active_session_id: str, catalog: dict[str, Any]) -> None:
    """写侧同步构建完成后调用：写入缓存并提升代际。

    提升代际会使所有在途异步构建（构建开始于本次写操作之前）放弃写回，
    防止过期目录覆盖写侧刚产出的新目录。
    """
    global _catalog_cache, _catalog_generation
    key = str(active_session_id or '').strip()
    with _catalog_cache_lock:
        _catalog_generation += 1
        if isinstance(catalog, dict):
            _catalog_cache = (time.monotonic(), catalog, key)


def invalidate_ceo_catalog_cache() -> None:
    global _catalog_cache, _catalog_generation
    with _catalog_cache_lock:
        _catalog_generation += 1
        _catalog_cache = None


async def build_ceo_session_catalog_async(
    session_manager: Any,
    *,
    active_session_id: str,
    is_running_resolver: Callable[[str], bool] | None = None,
    status_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """事件循环友好版目录构建：TTL 命中直接返回，未命中在专用线程构建。"""
    cached = peek_ceo_catalog_cache(active_session_id)
    if cached is not None:
        return cached
    key = str(active_session_id or '').strip()
    inflight = _catalog_inflight.get(_CATALOG_INFLIGHT_KEY)
    if inflight is not None:
        return _catalog_with_active_session(await asyncio.shield(inflight), key)
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    _catalog_inflight[_CATALOG_INFLIGHT_KEY] = future
    try:
        with _catalog_cache_lock:
            generation = _catalog_generation
        catalog = await run_off_event_loop(
            lambda: build_ceo_session_catalog(
                session_manager,
                active_session_id=active_session_id,
                is_running_resolver=is_running_resolver,
                status_resolver=status_resolver,
            )
        )
        with _catalog_cache_lock:
            global _catalog_cache
            if generation == _catalog_generation:
                # 记录构建时的 active：同一 active 的重复调用仍拿回同一个对象
                # （旧测试与调用方按 identity 判缓存命中），其它 active 走重算副本。
                _catalog_cache = (time.monotonic(), catalog, key)
        future.set_result(catalog)
        return catalog
    except Exception as exc:
        future.set_exception(exc)
        raise
    finally:
        _catalog_inflight.pop(_CATALOG_INFLIGHT_KEY, None)


def build_ceo_session_catalog_cached(
    session_manager: Any,
    *,
    active_session_id: str,
    is_running_resolver: Callable[[str], bool] | None = None,
    status_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """同步上下文（发布路径）用：TTL 命中免构建，未命中就地构建并写缓存。"""
    cached = peek_ceo_catalog_cache(active_session_id)
    if cached is not None:
        return cached
    catalog = build_ceo_session_catalog(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=is_running_resolver,
        status_resolver=status_resolver,
    )
    store_ceo_catalog_cache(active_session_id, catalog)
    return catalog
