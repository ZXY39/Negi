"""任务大厅搜索车道单测。

覆盖：存储层窄读（任务 ID / 标题 / 初始提示词大小写不敏感子串匹配）、
查询服务的上限截断与整包回退、以及 `GET /api/tasks/search` 的路由契约
（必须排在 `/tasks/{task_id}` 之前，不被当成 task_id 吞掉）。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from main.models import TaskRecord, TokenUsageSummary
from main.service.runtime_service import MainRuntimeService

REPO_ROOT = Path(__file__).resolve().parents[2]


class _DummyChatBackend:
    async def chat(self, **kwargs):
        return SimpleNamespace(content='', tool_calls=[], finish_reason='stop', usage={})


def _make_web_service(tmp_path) -> MainRuntimeService:
    return MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="web",
    )


def _task(task_id: str, session_id: str, *, title: str, prompt: str) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        session_id=session_id,
        title=title,
        brief_text='',
        user_request=prompt,
        status='success',
        root_node_id='node-root',
        max_depth=3,
        created_at='2026-12-01T10:00:00+08:00',
        updated_at='2026-12-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True),
    )


def _seed(service: MainRuntimeService) -> None:
    service.store.upsert_task(_task(
        'task:aaaa1111', 'web:one',
        title='抓取职位数据',
        prompt='请抓取全量职位数据并整理成 CSV，关键词：招聘。',
    ))
    service.store.upsert_task(_task(
        'task:bbbb2222', 'web:one',
        title='Deploy pipeline',
        prompt='Set up the deploy pipeline for the demo project.',
    ))
    service.store.upsert_task(_task(
        'task:cccc3333', 'web:two',
        title='写周报',
        prompt='按仓库提交记录写一份周报，注意招聘模块的进展。',
    ))


def test_store_search_matches_prompt_title_and_id(tmp_path) -> None:
    service = _make_web_service(tmp_path)
    _seed(service)

    # 初始提示词匹配（标题里没有该关键词的任务也能被找到）。
    assert set(service.store.search_task_ids('招聘', None)) == {'task:cccc3333', 'task:aaaa1111'}
    # 标题匹配。
    assert service.store.search_task_ids('Deploy', None) == ['task:bbbb2222']
    # 任务 ID 匹配（含大小写折叠）。
    assert service.store.search_task_ids('AAAA1111', None) == ['task:aaaa1111']
    # 会话过滤。
    assert service.store.search_task_ids('招聘', 'web:one') == ['task:aaaa1111']
    assert service.store.search_task_ids('招聘', 'web:two') == ['task:cccc3333']
    # 空查询不回全表。
    assert service.store.search_task_ids('   ', None) == []


def test_query_service_search_tasks_truncates_and_reports_flag(tmp_path) -> None:
    service = _make_web_service(tmp_path)
    _seed(service)

    payload = service.query_service.search_tasks('招聘', None)
    assert payload['truncated'] is False
    assert set(payload['task_ids']) == {'task:aaaa1111', 'task:cccc3333'}

    capped = service.query_service.search_tasks('招聘', None, limit=1)
    assert capped['truncated'] is True
    assert len(capped['task_ids']) == 1

    assert service.query_service.search_tasks('', None) == {'task_ids': [], 'truncated': False}


def test_query_service_falls_back_to_full_records(tmp_path) -> None:
    service = _make_web_service(tmp_path)
    _seed(service)

    def _broken(*args, **kwargs):
        raise RuntimeError('json1 unavailable')

    service.store.search_task_ids = _broken  # type: ignore[method-assign]
    payload = service.query_service.search_tasks('deploy pipeline', None)
    assert payload['task_ids'] == ['task:bbbb2222']
    # 回退路径同样覆盖初始提示词。
    assert set(service.query_service.search_tasks('招聘', None)['task_ids']) == {
        'task:aaaa1111',
        'task:cccc3333',
    }


def test_rest_search_route_is_not_swallowed_by_task_id_route(tmp_path, monkeypatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from main.api.rest import router as rest_router

    service = _make_web_service(tmp_path)
    _seed(service)

    app = FastAPI()
    app.include_router(rest_router, prefix="/api")
    monkeypatch.setattr("main.api.rest.get_agent", lambda: SimpleNamespace(main_task_service=service))
    client = TestClient(app)

    resp = client.get("/api/tasks/search", params={"q": "招聘", "session_id": "all"})
    assert resp.status_code == 200
    body = resp.json()
    assert body['ok'] is True
    assert body['query'] == '招聘'
    assert set(body['task_ids']) == {'task:aaaa1111', 'task:cccc3333'}
    assert body['truncated'] is False

    empty = client.get("/api/tasks/search", params={"q": "   ", "session_id": "all"})
    assert empty.status_code == 200
    assert empty.json()['task_ids'] == []

    session_scoped = client.get("/api/tasks/search", params={"q": "招聘", "session_id": "web:two"})
    assert session_scoped.status_code == 200
    assert session_scoped.json()['task_ids'] == ['task:cccc3333']
