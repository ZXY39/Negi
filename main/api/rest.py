from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import PlainTextResponse

from g3ku.content import artifact_ref_from_id
from g3ku.shells.web import get_agent, is_no_ceo_model_configured_error
from main.errors import TaskModelConfigError

router = APIRouter()


def _service():
    try:
        agent = get_agent()
    except Exception as exc:
        if not is_no_ceo_model_configured_error(exc):
            raise
        raise HTTPException(status_code=503, detail='no_model_configured') from exc
    service = getattr(agent, 'main_task_service', None)
    if service is None:
        raise HTTPException(status_code=503, detail='main_task_service_unavailable')
    return service


def _ensure_task_route_id(task_id: str) -> str:
    if task_id == 'summary':
        raise HTTPException(status_code=404, detail='task_not_found')
    return task_id


def _task_control_error_status(detail: str) -> int:
    return 503 if detail in {'task_worker_offline', 'task_worker_starting', 'task_worker_stale'} else 400


def _content_action(action, *args, **kwargs):
    """内容 ref 失效是常态（临时产物/artifact 已被清理），不能让 FileNotFoundError
    逃到中间件——那会被记成 web_api_5xx 审计事件并淹没日志板块。"""
    try:
        return action(*args, **kwargs)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={'code': 'content_not_found', 'message': str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={'code': 'content_ref_invalid', 'message': str(exc)},
        ) from exc


@router.get('/tasks')
async def list_tasks(session_id: str = Query('web:shared'), scope: int = Query(1)):
    service = _service()
    await service.startup()
    normalized_session_id = str(session_id or 'web:shared').strip() or 'web:shared'
    effective_session_id = None if normalized_session_id.lower() == 'all' else normalized_session_id

    def _items_payload() -> list[dict[str, object]]:
        # REST 外部契约保持 scope 整数（前端任务大厅在用），内部映射成
        # query_service 的状态/未读过滤；未知 scope 按不过滤处理（与旧口径一致）。
        scope_value = int(scope)
        status = {1: 'all', 2: 'in_progress', 3: 'failed'}.get(scope_value, 'all')
        unread_only = scope_value == 4
        items = service.query_service.get_tasks(effective_session_id, status, unread_only=unread_only)
        return [item.model_dump(mode='json') for item in items]

    # 查询与序列化是同步 CPU/IO 重活：卸载到线程池，避免独占事件循环
    # 把 worker-status/WS 握手等轻请求一起挂起（任务大厅返回卡顿的根因）。
    items, worker_payload = await asyncio.gather(
        asyncio.to_thread(_items_payload),
        asyncio.to_thread(service.worker_status_payload),
    )
    return {
        'ok': True,
        'session_id': 'all' if effective_session_id is None else effective_session_id,
        'scope': int(scope),
        'items': items,
        **worker_payload,
    }


@router.get('/tasks/worker-status')
async def get_task_worker_status():
    service = _service()
    await service.startup()
    payload = await asyncio.to_thread(service.worker_status_payload)
    # 本进程（web）自己的长块账本。`payload['debug']` 里那份是 worker 进程的，
    # 判"这次请求慢在谁身上"要的是服务这个浏览器请求的那个进程：它的 sqlite.query.*
    # 与 query_service/runtime_service 段名、各自毫秒、以及发生在哪一刻。
    # 200 ms 以下不入账，取一份是内存读，不加查询路径。
    return {
        'ok': True,
        **payload,
        'web_long_blocks': service.runtime_debug_recorder.snapshot(),
        'web_worst_long_blocks': service.runtime_debug_recorder.worst_snapshot(),
    }


@router.get('/tasks/search')
async def search_tasks(
    q: str = Query(''),
    session_id: str = Query('web:shared'),
    limit: int = Query(200, ge=1, le=500),
):
    """任务大厅搜索：ID / 标题 / 初始提示词子串匹配，只回 id 集合。

    声明必须排在 `/tasks/{task_id}` 之前，否则会被它当成 task_id 吞掉。
    匹配扫描是整表 payload 读，卸载到线程池并走存储层的一次性只读连接；
    前端拿 id 集合过滤已加载列表，不在这条响应里搬 user_request。"""
    service = _service()
    await service.startup()
    normalized_query = str(q or '').strip()
    normalized_session_id = str(session_id or 'web:shared').strip() or 'web:shared'
    effective_session_id = None if normalized_session_id.lower() == 'all' else normalized_session_id
    payload = await asyncio.to_thread(
        service.query_service.search_tasks,
        normalized_query,
        effective_session_id,
        limit=int(limit),
    )
    return {'ok': True, 'query': normalized_query, **payload}


@router.get('/tasks/{task_id}')
async def get_task(
    task_id: str,
    mark_read: bool = Query(False),
    model_call_limit: int | None = Query(None),
):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    if mark_read:
        # mark_read 会经 registry 推送 task.summary.patch（asyncio.Queue 只能
        # 由事件循环线程操作），必须留在循环内执行；纯读的快照构建造到线程池。
        service.log_service.mark_task_read(task_id)
    payload = await asyncio.to_thread(
        service.get_task_detail_payload,
        task_id,
        mark_read=False,
        model_call_limit=model_call_limit,
    )
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, **payload}


@router.get('/tasks/{task_id}/model-config')
async def get_task_model_config(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    payload = await asyncio.to_thread(service.get_task_model_config_payload, service.normalize_task_id(task_id))
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, **payload}


@router.patch('/tasks/{task_id}/model-config')
async def update_task_model_config(task_id: str, payload: dict = Body(...)):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    body = payload if isinstance(payload, dict) else {}
    execution = body.get('execution_route_entries', body.get('executionRouteEntries'))
    inspection = body.get('inspection_route_entries', body.get('inspectionRouteEntries'))
    try:
        result = await asyncio.to_thread(
            service.update_task_model_config,
            service.normalize_task_id(task_id),
            execution_route_entries=execution,
            inspection_route_entries=inspection,
        )
    except TaskModelConfigError as exc:
        if exc.code in {'model_key_not_found', 'group_key_not_found'}:
            status = 404
        elif exc.code == 'model_key_disabled':
            status = 409
        else:
            status = 400
        detail: dict[str, str] = {'code': exc.code, 'message': exc.message}
        if exc.model_key:
            detail['model_key'] = exc.model_key
        if exc.group_key:
            detail['group_key'] = exc.group_key
        raise HTTPException(status_code=status, detail=detail) from exc
    if result is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, **result}


@router.get('/tasks/{task_id}/token-ledger')
async def get_task_token_ledger(
    task_id: str,
    limit: int = Query(300),
):
    """Token 统计窗口的手动刷新取数口：任务级总量 + 按模型明细 + 最近 limit 条调用。

    整份任务详情带的是全量账本（实盘单任务 6.79 MB / 6.5s），刷新只补窗口要渲染的列。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(
        service.get_task_token_ledger_payload,
        task_id,
        model_call_limit=limit,
    )
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, **payload}


@router.get('/tasks/{task_id}/model-call-page')
async def get_task_model_call_page(
    task_id: str,
    page: int = Query(1, ge=1),
    size: int = Query(100, ge=1, le=200),
    anchor: int | None = Query(None),
):
    """模型调用明细的按页取数口：一页明细 + 锚点下的总条数/总页数，不带按模型 rollup。

    前端底栏的"共 N 页"用快照计数显示，点了才按 `page` 取；`anchor` 是进入翻页态时的
    账本尾部 seq，服务端在它之下计数与偏移，页数才不会随新到达的调用往后漂。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(
        service.get_task_model_call_page_payload,
        task_id,
        page=page,
        size=size,
        anchor_seq=anchor,
    )
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, **payload}


@router.get('/tasks/{task_id}/tree-snapshot')
async def get_task_tree_snapshot(
    task_id: str,
    max_nodes: int | None = Query(None),
    after_node_id: str | None = Query(None),
):
    """整树快照；max_nodes 分块（按稳定排序切片）供大树打开的分块加载。

    响应带 truncated / total_node_count / next_after_node_id：前端以
    `after_node_id=next_after_node_id` 续传，直至 truncated=false。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(
        service.get_task_tree_snapshot_payload,
        task_id,
        max_nodes=max_nodes,
        after_node_id=str(after_node_id or '').strip(),
    )
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return payload


@router.get('/tasks/{task_id}/tree-reconciliation')
async def get_task_tree_reconciliation(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(service.get_task_tree_reconciliation_payload, task_id)
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return payload


@router.get('/tasks/{task_id}/nodes/{node_id}')
async def get_task_node_detail(
    task_id: str,
    node_id: str,
    detail_level: str = Query('summary'),
):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(service.node_detail, task_id, node_id, detail_level=detail_level)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=404, detail='node_not_found')
    _slim_node_detail_http_payload(payload)
    return payload


# 节点 input 正文在 HTTP 车道上只发这么长的头段：`input_ref` 始终保留，完整正文走
# content 车道。实盘根节点那一份是 3.82 MB，占 full 档响应（23.3 MB）的 16%。
_NODE_DETAIL_HTTP_INPUT_CHARS = 400


def _slim_node_detail_http_payload(payload: dict) -> None:
    """HTTP 车道裁掉浏览器从不读的字段；agent 面的 `task_node_detail` 工具不受影响。

    实盘 `task:93f215c1db72` 根节点 full 档 23.3 MB 里，下面这几项在前端
    `g3ku/web/frontend/**/*.js` 的引用数是 **0**：

    - `input_preview`（5.63 MB，与 `input` 是同一个字符串的第二份；前端只读树节点的
      `node.input`，不读 `detail.input`）
    - `latest_tool_calls_full`（agent 面排查用，网页时间线不读）
    - `spawn_review_rounds`（实盘 183 轮 864 KB，屏上只是折叠行；走自己的窄车道
      `/spawn-rounds` 落地，与 error-log / chatbox 同批）

    加上把 `input` 收成头段，这一档从 23.3 MB 降到 ~1 MB 量级。裁剪只发生在 HTTP
    边界：`runtime_service.node_detail` 的返回形状不变，工具与单测读到的仍是全量。
    """
    item = payload.get('item')
    if not isinstance(item, dict):
        return
    item.pop('input_preview', None)
    item.pop('spawn_review_rounds', None)
    text = item.get('input')
    if isinstance(text, str) and len(text) > _NODE_DETAIL_HTTP_INPUT_CHARS:
        item['input'] = f'{text[:_NODE_DETAIL_HTTP_INPUT_CHARS].rstrip()}...'
    summary = item.get('execution_trace_summary')
    if isinstance(summary, dict):
        summary.pop('latest_tool_calls_full', None)


@router.get('/tasks/{task_id}/nodes/{node_id}/spawn-rounds')
async def get_task_node_spawn_rounds(task_id: str, node_id: str):
    """派生记录窄口：详情响应不再带这一块（实盘 864 KB），它与 error-log / chatbox 同批落地。"""
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(service.get_node_spawn_review_rounds_payload, task_id, node_id)
    if payload is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    return payload


@router.get('/tasks/{task_id}/nodes/{node_id}/messages')
async def get_task_node_messages(task_id: str, node_id: str):
    """节点消息窄口：只回 message_list + sent_message_list，不解析轨迹。

    settle 轮询的取数道：轮询只判「那条消息落账没」，full 详情的多 MB 轨迹
    对它是纯浪费；契约见 docs/architecture/web-and-admin.md「Node Detail
    Trace Turn Window And Narrow Lanes Contract」。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(service.get_node_messages_payload, task_id, node_id)
    if payload is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    return payload


@router.get('/tasks/{task_id}/nodes/{node_id}/message-page')
async def get_task_node_message_page(
    task_id: str,
    node_id: str,
    direction: str = Query('inbox'),
    before: str = Query(''),
    limit: int = Query(200, ge=1, le=500),
):
    """「加载更多消息」的分页口：返回 `before` 之后（更旧）的最多 `limit` 条。

    详情随包只带最近一窗消息（正文是载荷里最大的一块），更早的按 notification_id
    游标在这里现取；契约见 docs/architecture/web-and-admin.md「Node Detail Trace
    Turn Window And Narrow Lanes Contract」。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(
        service.get_node_message_page_payload,
        task_id,
        node_id,
        direction=direction,
        before=before,
        limit=limit,
    )
    if payload is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    return payload


@router.get('/tasks/{task_id}/nodes/{node_id}/trace-turns')
async def get_task_node_trace_turns(
    task_id: str,
    node_id: str,
    before_seq: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
):
    """full 档轮次窗口的分页口：返回 before_seq 之前的最多 limit 轮（老→新）。

    「加载更早轮次」按 execution_trace_ref 现解析轨迹 artifact 切页；
    `before_seq=0` 退化为最新窗口。契约见 web-and-admin.md「Node Detail
    Trace Turn Window And Narrow Lanes Contract」。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(
        service.get_node_trace_turns_payload,
        task_id,
        node_id,
        before_seq=before_seq,
        limit=limit,
    )
    if payload is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    return payload


@router.get('/tasks/{task_id}/nodes/{node_id}/tool-arguments')
async def get_task_node_tool_arguments(
    task_id: str,
    node_id: str,
    tool_call_id: str = Query(''),
):
    """窄口：一次工具调用的完整入参。摘要档工具步只带 160 字预览时按 call id 回取。"""
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(
        service.get_node_tool_arguments_payload,
        task_id,
        node_id,
        str(tool_call_id or '').strip(),
    )
    if payload is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    if not payload.get('found'):
        raise HTTPException(status_code=404, detail='tool_arguments_not_found')
    return payload


@router.get('/tasks/{task_id}/nodes/{node_id}/latest-context')
async def get_task_node_latest_context(task_id: str, node_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(service.get_node_latest_context_payload, task_id, node_id)
    if payload is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    return payload


@router.get('/tasks/{task_id}/nodes/{node_id}/tree-subtree')
async def get_task_node_tree_subtree(
    task_id: str,
    node_id: str,
    round_id: str | None = Query(None),
):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    payload = await asyncio.to_thread(
        service.get_task_tree_subtree_payload,
        task_id,
        node_id,
        round_id=round_id,
    )
    if payload is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    return payload


@router.post('/tasks/{task_id}/nodes/{node_id}/notice')
async def post_task_node_notice(task_id: str, node_id: str, payload: dict | None = Body(default=None)):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    message = str((payload or {}).get('message') or '').strip()
    if not message:
        raise HTTPException(status_code=400, detail='message_required')
    # 节点详情页输入框固定是 chatbox 来源：账本里 kind=chatbox_direct，收件节点被
    # 回投提示引导到 `send_message(to="chatbox", ...)`，回复只回操作员线程。
    result = await service.deliver_control_node_message(
        task_id=service.normalize_task_id(task_id),
        target_node_id=node_id,
        message=message,
        origin='chatbox',
        reply_via='chatbox',
    )
    if str(result.get('status') or '') == 'rejected':
        raise HTTPException(status_code=400, detail=str(result.get('reason') or 'notice_rejected'))
    return result


@router.get('/tasks/{task_id}/nodes/{node_id}/chatbox')
async def get_task_node_chatbox(task_id: str, node_id: str, reply_to: str = Query('')):
    """chatbox 回投读数：该节点的回投列表（可选按来信 notification_id 过滤）+ 未读数。

    操作员来信不在响应里——它们本来就在接收列表；前端按行上 `reply_to`
    把「新回复」图标挂到对应消息行。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    return await asyncio.to_thread(
        service.node_chatbox_replies,
        task_id,
        node_id,
        str(reply_to or '').strip(),
    )


@router.get('/tasks/{task_id}/nodes/{node_id}/chatbox/replies.md')
async def get_task_node_chatbox_replies_markdown(task_id: str, node_id: str, reply_to: str = Query('')):
    """回投的 Markdown 文档读口：应用内媒体查看器渲染档的同源取数 URL。

    与会话 .md 附件同一车道——查看器 fetch 这份正文后用聊天同款 renderMarkdown
    排版，不出浏览器弹窗。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    body = await asyncio.to_thread(
        service.node_chatbox_replies_markdown,
        task_id,
        node_id,
        str(reply_to or '').strip(),
    )
    return PlainTextResponse(body, media_type='text/markdown; charset=utf-8')


@router.post('/tasks/{task_id}/nodes/{node_id}/chatbox/read')
async def post_task_node_chatbox_read(task_id: str, node_id: str, payload: dict | None = Body(default=None)):
    """销账未读回投：`reply_to` 非空只销那条来信名下的，为空销全部；返回剩余未读。"""
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    reply_to = str((payload or {}).get('reply_to') or '').strip()
    marked = await asyncio.to_thread(service.mark_node_chatbox_read, task_id, node_id, reply_to)
    remaining = await asyncio.to_thread(
        service.node_chatbox_replies, task_id, node_id, reply_to
    )
    return {'marked': marked, 'unread_count': int(remaining.get('unread_count') or 0)}


@router.post('/tasks/{task_id}/nodes/{node_id}/pause')
async def pause_task_node(task_id: str, node_id: str, payload: dict | None = Body(default=None)):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    # cascade 三态：没给 = 暂停整棵子树（与 manage_task_nodes 的 pause 同默认），
    # 显式 false 才是"只停这一颗节点"，UI 的未勾选复选框属后者。
    raw_cascade = (payload or {}).get('cascade')
    try:
        node = await service.pause_node(
            service.normalize_task_id(task_id),
            node_id,
            cascade=raw_cascade if isinstance(raw_cascade, bool) else None,
            reason='manual',
            remark=str((payload or {}).get('remark') or ''),
        )
    except ValueError as exc:
        detail = str(exc)
        raise HTTPException(status_code=_task_control_error_status(detail), detail=detail) from exc
    if node is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    return {'ok': True, 'node': node.model_dump(mode='json')}


@router.post('/tasks/{task_id}/nodes/{node_id}/resume')
async def resume_task_node(task_id: str, node_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    try:
        node = await service.resume_node(service.normalize_task_id(task_id), node_id)
    except ValueError as exc:
        detail = str(exc)
        raise HTTPException(status_code=_task_control_error_status(detail), detail=detail) from exc
    if node is None:
        raise HTTPException(status_code=404, detail='node_not_found')
    return {'ok': True, 'node': node.model_dump(mode='json')}


@router.get('/tasks/{task_id}/error-log')
async def get_task_error_log(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    payload = await asyncio.to_thread(service.get_task_error_log_payload, service.normalize_task_id(task_id))
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return payload


@router.get('/tasks/{task_id}/nodes/{node_id}/error-log')
async def get_task_node_error_log(task_id: str, node_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    payload = await asyncio.to_thread(service.get_task_node_error_log_payload, service.normalize_task_id(task_id), node_id)
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return payload


@router.get('/tasks/{task_id}/processes')
async def get_task_processes(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    task = await asyncio.to_thread(service.store.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    items = await asyncio.to_thread(service.list_task_owned_processes, task_id)
    return {
        'ok': True,
        'task_id': task_id,
        'count': len(items),
        'items': items,
    }


@router.get('/tasks/{task_id}/tool-jobs')
async def get_task_tool_jobs(task_id: str):
    """任务后台工具作业列表（node tool jobs）；与 `/processes` 按 kind 合并展示。

    工具作业没有 PID：行带稳定的 `job_id`/`kind`，不编造 PID；
    `/processes` 的"每行都有 PID"合同不变。
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    task = await asyncio.to_thread(service.store.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    payload = await service.list_task_background_items(task_id)
    job_items = list(payload.get('tool_jobs') or [])
    return {
        'ok': True,
        'task_id': task_id,
        'count': len(job_items),
        'items': job_items,
    }


@router.post('/tasks/{task_id}/tool-jobs/{job_id}/stop')
async def stop_task_tool_job(task_id: str, job_id: str):
    """停止单个节点后台工具作业；web 角色经 worker 命令车道派发并返回排队回执。"""
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    task = await asyncio.to_thread(service.store.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    try:
        result = await service.stop_task_tool_job(task_id, job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc or 'invalid_tool_job_id'))
    except Exception as exc:
        name = type(exc).__name__
        text = str(exc or '')
        if 'ToolJobNotFound' in name or 'not_found' in text:
            raise HTTPException(status_code=404, detail='tool_job_not_found')
        if 'ToolJobFinished' in name or 'finished' in text:
            raise HTTPException(status_code=409, detail='tool_job_finished')
        raise
    return {'ok': True, **result}


@router.post('/tasks/{task_id}/processes/{pid}/stop')
async def stop_task_process(task_id: str, pid: int):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    task = await asyncio.to_thread(service.store.get_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    result = await service.stop_task_owned_process(task_id, pid)
    status = str(result.get('status') or '').strip()
    if status == 'invalid_pid':
        raise HTTPException(status_code=400, detail='invalid_pid')
    if status == 'not_owned':
        raise HTTPException(status_code=404, detail='process_not_found')
    if status == 'already_exited':
        return {**result, 'ok': True}
    if not result.get('ok'):
        raise HTTPException(
            status_code=409,
            detail={'code': 'process_stop_failed', 'status': status},
        )
    return {'ok': True, **result}


@router.post('/tasks/{task_id}/pause')
async def pause_task(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    task_id = service.normalize_task_id(task_id)
    try:
        record = await service.pause_task(task_id)
    except ValueError as exc:
        detail = str(exc)
        raise HTTPException(status_code=_task_control_error_status(detail), detail=detail) from exc
    if record is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, 'task': record.model_dump(mode='json')}


@router.post('/tasks/{task_id}/resume')
async def resume_task(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    task_id = service.normalize_task_id(task_id)
    try:
        record = await service.resume_task(task_id)
    except ValueError as exc:
        detail = str(exc)
        raise HTTPException(status_code=_task_control_error_status(detail), detail=detail) from exc
    if record is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, 'task': record.model_dump(mode='json')}


@router.get('/tasks/{task_id}/pause-state')
async def get_task_pause_state(task_id: str):
    """Pause-drain state for the synchronous task-card pause hint.

    `draining=true` means the worker has not finished stopping this task's
    actors yet even though the durable paused flags are set; the card keeps
    showing 暂停中 until draining flips to false.
    """
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    payload = await asyncio.to_thread(service.get_task_pause_state_payload, service.normalize_task_id(task_id))
    if payload is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, 'item': payload}


@router.post('/tasks/{task_id}/cancel')
async def cancel_task(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    task_id = service.normalize_task_id(task_id)
    try:
        record = await service.cancel_task(task_id)
    except ValueError as exc:
        detail = str(exc)
        raise HTTPException(status_code=_task_control_error_status(detail), detail=detail) from exc
    if record is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, 'task': record.model_dump(mode='json')}


@router.delete('/tasks/{task_id}')
async def delete_task(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    try:
        record = await service.delete_task(task_id)
    except ValueError as exc:
        detail = str(exc)
        if detail in {'task_not_paused', 'task_still_stopping'}:
            raise HTTPException(status_code=409, detail=detail) from exc
        raise HTTPException(status_code=400, detail=detail) from exc
    if record is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, 'deleted': True, 'task': record.model_dump(mode='json')}


@router.post('/tasks/{task_id}/clear-temp')
async def clear_task_temp_files(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    try:
        result = await service.clear_task_temp_files(task_id)
    except ValueError as exc:
        detail = str(exc)
        if detail == 'task_not_terminal':
            raise HTTPException(status_code=409, detail=detail) from exc
        raise HTTPException(status_code=400, detail=detail) from exc
    if result is None:
        raise HTTPException(status_code=404, detail='task_not_found')
    return {'ok': True, **result}


@router.post('/tasks/bulk-delete')
async def bulk_delete_tasks(payload: dict | None = Body(default=None)):
    service = _service()
    await service.startup()
    try:
        raw_task_ids = (payload or {}).get('task_ids')
        if not isinstance(raw_task_ids, list):
            raise ValueError('task_ids must be an array')
        normalized_task_ids = [service.normalize_task_id(str(task_id or '').strip()) for task_id in list(raw_task_ids or [])]
        result = await service.bulk_delete_tasks(normalized_task_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'ok': True, **result}


@router.get('/tasks/{task_id}/artifacts')
async def list_artifacts(task_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    items = service.list_artifacts(task_id)
    return {'ok': True, 'items': [item.model_dump(mode='json') for item in items]}


@router.get('/tasks/{task_id}/artifacts/{artifact_id}')
async def get_artifact(
    task_id: str,
    artifact_id: str,
    full: bool = Query(False),
    start_line: int | None = Query(None),
    end_line: int | None = Query(None),
    around_line: int | None = Query(None),
    window: int | None = Query(None),
):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    await service.startup()
    task_id = service.normalize_task_id(task_id)
    artifact = service.get_artifact(artifact_id)
    if artifact is None or artifact.task_id != task_id:
        raise HTTPException(status_code=404, detail='artifact_not_found')
    ref = artifact_ref_from_id(artifact.artifact_id)
    content = ''
    excerpt = None
    if full:
        # 磁盘治理（P0）：统一读端，兼容 gzip artifact；延迟导入保持 rest 模块轻量。
        from main.storage.artifact_store import read_artifact_text

        content = _content_action(read_artifact_text, artifact)
    else:
        excerpt = _content_action(
            service.open_content,
            ref=ref,
            view='raw',
            start_line=start_line,
            end_line=end_line,
            around_line=around_line,
            window=window,
        )
        content = str(excerpt.get('excerpt') or '')
    return {'ok': True, 'artifact': artifact.model_dump(mode='json'), 'content': content, 'excerpt': excerpt}


@router.get('/content/describe')
async def describe_content(ref: str | None = Query(None), path: str | None = Query(None), view: str = Query('canonical')):
    service = _service()
    await service.startup()
    return {
        'ok': True,
        **_content_action(service.describe_content, ref=ref, path=path, view=view),
    }


@router.get('/content/search')
async def search_content(
    query: str = Query(...),
    ref: str | None = Query(None),
    path: str | None = Query(None),
    view: str = Query('canonical'),
    limit: int = Query(10),
    before: int = Query(2),
    after: int = Query(2),
):
    service = _service()
    await service.startup()
    return {
        'ok': True,
        **_content_action(
            service.search_content,
            query=query,
            ref=ref,
            path=path,
            view=view,
            limit=limit,
            before=before,
            after=after,
        ),
    }


@router.get('/content/open')
async def open_content(
    ref: str | None = Query(None),
    path: str | None = Query(None),
    view: str = Query('canonical'),
    start_line: int | None = Query(None),
    end_line: int | None = Query(None),
    around_line: int | None = Query(None),
    window: int | None = Query(None),
):
    service = _service()
    await service.startup()
    return {
        'ok': True,
        **_content_action(
            service.open_content,
            ref=ref,
            path=path,
            view=view,
            start_line=start_line,
            end_line=end_line,
            around_line=around_line,
            window=window,
        ),
    }


@router.get('/content/read')
async def read_content(
    ref: str | None = Query(None),
    path: str | None = Query(None),
    view: str = Query('canonical'),
):
    service = _service()
    await service.startup()
    return {
        'ok': True,
        **_content_action(
            service.read_content,
            ref=ref,
            path=path,
            view=view,
        ),
    }


@router.get('/content/file')
async def read_content_file(
    ref: str | None = Query(None),
    path: str | None = Query(None),
    info: int = 0,
    reveal: int = 0,
):
    """Raw bytes for a node artifact / trace target, served to the in-app media viewer.

    Resolution and the read-root boundary are the content store's own
    (``open_target_descriptor``), identical to ``/content/open`` — this route only
    swaps the JSON excerpt for a ``FileResponse`` so images preview, markdown renders
    and pdf/text embed instead of the operator reading a bare filesystem path.
    ``info`` / ``reveal`` are the viewer's header reading and open-containing-folder
    actions; they ride this same resolution instead of a second path surface.
    """
    service = _service()
    await service.startup()
    from g3ku.runtime.api.ceo_media import (
        media_file_info_payload,
        media_file_response,
        reveal_media_file,
    )

    try:
        descriptor = service.content_store.open_target_descriptor(ref=ref, path=path, view='raw')
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={'code': 'path_outside_allowed_roots', 'message': str(exc)}) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail={'code': 'content_not_found', 'message': str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={'code': 'content_ref_invalid', 'message': str(exc)}) from exc
    file_path = Path(str(descriptor.get('path') or ''))
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail={'code': 'content_not_found', 'message': 'file not found'})
    if info or reveal:
        return media_file_info_payload(file_path) if info else reveal_media_file(file_path)
    return media_file_response(file_path)


@router.post('/tasks/{task_id}/artifacts/{artifact_id}/apply')
async def apply_patch_artifact(task_id: str, artifact_id: str):
    task_id = _ensure_task_route_id(task_id)
    service = _service()
    task_id = service.normalize_task_id(task_id)
    try:
        result = await service.apply_patch_artifact(task_id, artifact_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail='artifact_not_found')
    return {'ok': True, **result}
