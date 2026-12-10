import asyncio
import atexit
import hashlib
import mimetypes
import os
import signal
import threading
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from loguru import logger

from g3ku.deployment.runtime_startup import auto_unlock_from_env
from g3ku.runtime.api import router as runtime_router
from g3ku.runtime.api.external_event_v1 import router as external_event_v1_router
from g3ku.runtime.api.external_v1 import router as external_v1_router
from g3ku.runtime.api.openai_compat import router as openai_compat_router
from g3ku.runtime.api.sandbox import router as sandbox_router
from g3ku.runtime.session_load_warmup import warm_session_load_paths
from g3ku.runtime import protected_processes
from g3ku.security import get_bootstrap_security_service
from g3ku.shells.web import ensure_web_runtime_services, shutdown_web_runtime
from g3ku.web.frontend_assets import ensure_frontend_vendor_assets, frontend_assets_available
from g3ku.web.launcher import (
    active_web_port,
    ensure_web_runtime_owned,
    release_web_start_lock,
    run_default_web_entrypoint,
    runtime_identity,
)
from g3ku.web.server_control import request_server_shutdown, set_server_instance
from g3ku.web.windows_asyncio import install_windows_connection_reset_filter
from g3ku.web.ws_compression import install_loopback_websocket_compression_policy
from main.api import router as main_router

mimetypes.add_type('text/css', '.css')
mimetypes.add_type('application/javascript', '.js')
os.environ.setdefault('G3KU_TASK_RUNTIME_ROLE', 'web')
# 回环来源关闭 permessage-deflate（远程保持现状）。在 app 导入期安装，普通
# `python -m uvicorn g3ku.web.main:app` 与官方启动器两条车道都生效。
install_loopback_websocket_compression_policy()

_SHUTDOWN_HOOKS_LOCK = threading.RLock()
_SHUTDOWN_HOOKS_INSTALLED = False
_RUNTIME_SHUTDOWN_LOOP: asyncio.AbstractEventLoop | None = None
_RUNTIME_WARMUP_TASK: asyncio.Task | None = None


async def _refresh_frontend_assets_in_background() -> None:
    try:
        await asyncio.to_thread(ensure_frontend_vendor_assets)
    except Exception as exc:
        logger.warning("frontend asset sync skipped: {}", exc)


async def _warm_web_runtime_services() -> None:
    try:
        await ensure_web_runtime_services()
    except Exception as exc:
        logger.warning('web runtime init on startup skipped: {}', exc)
        return
    # 目录构建是第一条 /ws/ceo 的固定成本；启动期先在同一份 transcript store 上
    # 构建一次并写进单条目缓存，客户端第一次连接只按 active 重算 is_active。
    try:
        from g3ku.runtime.ceo_catalog_offload import build_ceo_session_catalog_cached
        from g3ku.shells.web import get_agent

        agent = get_agent()
        transcript_store = getattr(agent, 'sessions', None)
        if transcript_store is not None:
            await asyncio.to_thread(
                build_ceo_session_catalog_cached,
                transcript_store,
                active_session_id='',
            )
    except Exception as exc:
        logger.debug('startup catalog warmup skipped: {}', exc)


def _set_runtime_shutdown_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    global _RUNTIME_SHUTDOWN_LOOP
    _RUNTIME_SHUTDOWN_LOOP = loop


def _schedule_runtime_shutdown(reason: str = "process_exit") -> bool:
    _ = reason
    request_server_shutdown()
    loop = _RUNTIME_SHUTDOWN_LOOP
    if loop is not None and loop.is_running() and not loop.is_closed():
        try:
            asyncio.run_coroutine_threadsafe(shutdown_web_runtime(), loop)
            return True
        except Exception as exc:
            logger.debug("runtime shutdown scheduling skipped: {}", exc)
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is not None and running_loop.is_running() and not running_loop.is_closed():
        try:
            running_loop.create_task(shutdown_web_runtime())
            return True
        except Exception as exc:
            logger.debug("runtime shutdown task scheduling skipped: {}", exc)
    return False


def _sync_runtime_shutdown(reason: str = "process_exit") -> None:
    if _schedule_runtime_shutdown(reason):
        return
    try:
        asyncio.run(shutdown_web_runtime())
    except RuntimeError:
        logger.debug("runtime shutdown fallback skipped because no compatible event loop was available")
    except Exception as exc:
        logger.debug("runtime shutdown fallback failed: {}", exc)


def _handle_process_shutdown_signal(signum, _frame) -> None:
    _sync_runtime_shutdown(f"signal:{int(signum)}")


def _install_process_shutdown_hooks() -> None:
    global _SHUTDOWN_HOOKS_INSTALLED
    with _SHUTDOWN_HOOKS_LOCK:
        if _SHUTDOWN_HOOKS_INSTALLED:
            return
        for signal_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            signal_value = getattr(signal, signal_name, None)
            if signal_value is None:
                continue
            try:
                signal.signal(signal_value, _handle_process_shutdown_signal)
            except Exception:
                continue
        atexit.register(_sync_runtime_shutdown, "atexit")
        _SHUTDOWN_HOOKS_INSTALLED = True


@asynccontextmanager
async def lifespan(_app: FastAPI):
    restore_asyncio_filter = install_windows_connection_reset_filter()
    _install_process_shutdown_hooks()
    _set_runtime_shutdown_loop(asyncio.get_running_loop())
    # 工作区所有权闸门：同一工作区只允许一个会干活的运行时。拿不到锁、也不是
    # 持锁者的 reload 子进程、又没有 G3KU_ALLOW_SECONDARY=1 时直接拒绝启动，
    # 而不是带着别人的会话去跑补放/定时/外发这些有副作用的启动车道。
    try:
        ensure_web_runtime_owned(port=active_web_port())
    except RuntimeError as exc:
        logger.error("web runtime refused to start: {}", exc)
        raise
    identity = runtime_identity()
    print(
        "[negi] workspace={workspace} data={data_root} port={port} owner={owner}".format(**identity),
        flush=True,
    )
    # 保护台账：自己与父链先登记，宿主进程终止护栏据此认身份（不靠命令行猜）。
    try:
        protected_processes.register("web", os.getpid(), source="startup")
        protected_processes.refresh_ancestors()
    except Exception as exc:
        logger.warning("protected process registration skipped: {}", exc)
    asset_refresh_task: asyncio.Task | None = None
    global _RUNTIME_WARMUP_TASK
    try:
        try:
            auto_unlock_from_env()
        except Exception as exc:
            logger.warning("runtime env unlock skipped: {}", exc)
        try:
            # 端口 bind 之前把恢复链路的懒加载一次付掉：生产实例只在启动时付，
            # 而不是用户第一次打开冷会话时付（见 g3ku/runtime/session_load_warmup.py）。
            await asyncio.to_thread(warm_session_load_paths)
        except Exception as exc:
            logger.debug('session load warmup skipped: {}', exc)
        # 运行服务与 catalog 也预热：第一条 /ws/ceo 不再替服务启动/目录构建付钱。
        # 有排队回合时预热可能被拖到数十秒，这里最多等 5 秒，超时后留在后台继续，
        # 端口照常先起（与原先"网页先起"的取舍一致）。
        warmup_task = asyncio.create_task(_warm_web_runtime_services())
        try:
            await asyncio.wait_for(asyncio.shield(warmup_task), timeout=5.0)
        except asyncio.TimeoutError:
            logger.info('web runtime warmup still running after 5s; continuing in background')
        _RUNTIME_WARMUP_TASK = warmup_task
        try:
            if frontend_assets_available():
                asset_refresh_task = asyncio.create_task(_refresh_frontend_assets_in_background())
                # 端口 bind 前等它收尾（最多 5s）：资源刷新会占事件循环/CPU，
                # 第一条 WS 连接正好落在它上面时，连 accept 都要排队数百毫秒。
                try:
                    await asyncio.wait_for(asyncio.shield(asset_refresh_task), timeout=5.0)
                except asyncio.TimeoutError:
                    logger.info('frontend asset refresh still running after 5s; continuing in background')
            else:
                await asyncio.to_thread(ensure_frontend_vendor_assets)
        except Exception as exc:
            logger.warning("frontend asset sync skipped: {}", exc)

        yield
    finally:
        # 启动被取消（超时、Ctrl+C、测试里的 wait_for）时这里的 await 会立刻
        # 抛 CancelledError；锁的释放放在内层 finally，保证任何出口都先放锁。
        try:
            warmup_task = _RUNTIME_WARMUP_TASK
            _RUNTIME_WARMUP_TASK = None
            if warmup_task is not None and not warmup_task.done():
                warmup_task.cancel()
                with suppress(asyncio.CancelledError):
                    await warmup_task
            if asset_refresh_task is not None and not asset_refresh_task.done():
                asset_refresh_task.cancel()
                with suppress(asyncio.CancelledError):
                    await asset_refresh_task
            await shutdown_web_runtime()
        finally:
            release_web_start_lock()
            _set_runtime_shutdown_loop(None)
            restore_asyncio_filter()


app = FastAPI(title='G3ku Web GUI', lifespan=lifespan)
# 先于下面所有 @app.middleware 注册：后声明者在最外层，慢请求计时须包住压缩花销。
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
app.include_router(main_router, prefix='/api')
app.include_router(runtime_router, prefix='/api')
app.include_router(sandbox_router, prefix='/api')
app.include_router(external_v1_router, prefix='/api/v1')
app.include_router(external_event_v1_router, prefix='/api/v1')
# OpenAI-compatible gateway mounts under /api/v1 so OpenAI SDK clients work
# with base_url=http://host:port/api/v1 and the 423 lock middleware applies.
app.include_router(openai_compat_router, prefix='/api/v1')


@app.middleware("http")
async def bootstrap_lock_middleware(request: Request, call_next):
    path = str(request.url.path or "")
    is_api_path = path == "/api" or path.startswith("/api/")
    if is_api_path and not path.startswith("/api/bootstrap"):
        security = get_bootstrap_security_service()
        if not security.is_unlocked():
            return JSONResponse(
                status_code=423,
                content={
                    "detail": "project_locked",
                    "mode": security.status().get("mode"),
                },
            )
    return await call_next(request)


# 日志审计 5xx 发射：审计端点自身的失败不回灌事件池（防自激循环）。
_AUDIT_5XX_SKIP_PREFIXES = ("/api/audit",)


def _emit_web_api_audit_event(path: str, status_code: int, note: str = "") -> None:
    """尽力而为：Web API 5xx 写一条日志审计事件（失败绝不阻塞宿主流程）。"""
    try:
        normalized_path = str(path or "")
        if not normalized_path.startswith("/api/"):
            return
        if normalized_path.startswith(_AUDIT_5XX_SKIP_PREFIXES):
            return
        from g3ku.audit_events import emit_audit_event

        emit_audit_event(
            "web_api",
            "error",
            "web_api_5xx",
            f"接口返回 {int(status_code)}：{normalized_path[:120]}",
            detail={
                "path": normalized_path[:300],
                "status_code": int(status_code),
                "note": str(note or "")[:200],
            },
        )
    except Exception:
        pass


@app.middleware("http")
async def audit_error_capture_middleware(request: Request, call_next):
    """捕获未处理异常与 5xx 响应并发射审计事件；绝不吞掉异常/响应。"""
    path = str(request.url.path or "")
    try:
        response = await call_next(request)
    except Exception:
        _emit_web_api_audit_event(path, 500, "unhandled exception")
        raise
    if response.status_code >= 500:
        _emit_web_api_audit_event(path, response.status_code)
    return response


# 操作员判据：浏览器"点了没反应"到底是服务端让等，还是页面自己卡。慢请求在这里留一行，
# 事后可与网页侧的时间对账，不需要操作员在场蹲点。
# 只写日志、不改响应、不计数；阈值以下与非 /api 路径（页面本身、静态资源）一律不记。
# 计时覆盖不了 WebSocket（/api/ws/*、/ws/ceo）——http 中间件不参与 WebSocket 升级。
_SLOW_REQUEST_LOG_MS = 1000.0


def _log_slow_web_request(method: str, path: str, status_code: int, elapsed_ms: float) -> bool:
    """超过 _SLOW_REQUEST_LOG_MS 的 API 请求写一行日志；返回是否写了这行。"""
    normalized_path = str(path or '')
    if elapsed_ms < _SLOW_REQUEST_LOG_MS or not normalized_path.startswith('/api'):
        return False
    logger.info(
        'slow web request: {} {} -> {} in {:.0f} ms',
        str(method or '').upper(),
        normalized_path,
        int(status_code),
        float(elapsed_ms),
    )
    return True


# 必须写在最后：`@app.middleware` 把新项插进 `user_middleware` 头部，Starlette 构建时
# 又从后往前套，所以**后声明的在最外层**。写在 423 闸门之前就只有路由处理时间被计量，
# 闸门本身和审计层的花销都不在这行数里，而那正是浏览器实际等待的一部分。
@app.middleware("http")
async def slow_request_log_middleware(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    _log_slow_web_request(
        request.method,
        str(request.url.path or ''),
        response.status_code,
        (time.perf_counter() - started) * 1000,
    )
    return response

WEB_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = WEB_DIR / 'frontend'
FRONTEND_ENTRY = FRONTEND_DIR / 'org_graph.html'
# catch-all 路由只交付静态资源；未列出的后缀回落到 SPA 入口，避免误提交的
# 调试导出物（.txt/.py 等）被任何未认证客户端直接下载。
FRONTEND_ASSET_SUFFIXES = frozenset(
    {'.js', '.css', '.html', '.json', '.ico', '.svg', '.png', '.woff', '.woff2', '.ttf'}
)
FRONTEND_NO_CACHE_HEADERS = {
    'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
    'Pragma': 'no-cache',
    'Expires': '0',
}
# 资产允许存储但每次校验：FileResponse 自带 ETag/Last-Modified，no-store 会让它们失效、
# 每次刷新全量重下整份前端；no-cache 保留 304 车道且更新即生效。
FRONTEND_ASSET_CACHE_HEADERS = {
    'Cache-Control': 'no-cache',
}


def _safe_child_file(base_dir: Path, relative_path: str) -> Path:
    base_dir = base_dir.resolve()
    candidate = (base_dir / relative_path).resolve()
    try:
        candidate.relative_to(base_dir)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail='Not found') from exc
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail=f'Frontend asset not found at {candidate}')
    return candidate


def _frontend_index_response() -> FileResponse:
    if not FRONTEND_ENTRY.exists():
        raise HTTPException(status_code=404, detail=f'Frontend not found at {FRONTEND_ENTRY}')
    return FileResponse(str(FRONTEND_ENTRY), headers=FRONTEND_NO_CACHE_HEADERS)


@app.get('/')
async def serve_frontend_root():
    return _frontend_index_response()


def _frontend_asset_etag(stat_result: os.stat_result) -> str:
    etag_base = f'{stat_result.st_mtime}-{stat_result.st_size}'
    return f'"{hashlib.md5(etag_base.encode(), usedforsecurity=False).hexdigest()}"'


@app.get('/{full_path:path}')
async def serve_frontend_file(full_path: str, request: Request):
    if full_path == 'api' or full_path.startswith('api/'):
        raise HTTPException(status_code=404, detail='Not found')
    candidate = (FRONTEND_DIR / full_path).resolve()
    try:
        candidate.relative_to(FRONTEND_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail='Not found') from exc
    if (
        candidate.exists()
        and candidate.is_file()
        and candidate.suffix.lower() in FRONTEND_ASSET_SUFFIXES
    ):
        # Starlette FileResponse 只发 ETag 头、不答条件请求，304 车道须在这里补。
        etag = _frontend_asset_etag(candidate.stat())
        offered = request.headers.get('if-none-match', '')
        if any(tag.strip().removeprefix('W/') == etag for tag in offered.split(',')):
            return Response(status_code=304, headers={**FRONTEND_ASSET_CACHE_HEADERS, 'ETag': etag})
        return FileResponse(str(candidate), headers=FRONTEND_ASSET_CACHE_HEADERS)
    return _frontend_index_response()


def run():
    run_default_web_entrypoint()


def run_server(*, host: str, port: int, reload: bool, log_level: str = 'info') -> None:
    _install_process_shutdown_hooks()
    if reload:
        uvicorn.run('g3ku.web.main:app', host=host, port=port, reload=True, log_level=log_level)
        return
    config = uvicorn.Config(app, host=host, port=port, reload=False, log_level=log_level)
    server = uvicorn.Server(config)
    set_server_instance(server)
    try:
        server.run()
    finally:
        set_server_instance(None)


if __name__ == '__main__':
    run()
