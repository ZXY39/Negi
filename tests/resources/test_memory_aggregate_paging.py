"""跨域记忆聚合分页的总数口径。

「共 N 项」必须来自各域自己的总数之和。聚合读面每域只取本页窗口内的行，
所以本页取回的行数只能说明这一页拼了多少条，不能当成总数——否则只有一个域
有数据时，总数恒等于页大小，加载更多也永远不会出现。
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from main.api import admin_rest


def _domain(domain_key: str) -> dict:
    return {
        'domain': 'global' if domain_key == 'global' else 'private',
        'domain_key': domain_key,
        'kind': 'global' if domain_key == 'global' else 'session',
        'title': domain_key,
        'session_key': domain_key,
        'task_id': '',
        'preview_text': '',
        'updated_at': '',
        'exists': True,
    }


class _StubDomainManager:
    def __init__(self, rows: list[dict], total: int) -> None:
        self._rows = rows
        self._total = total
        self.calls: list[dict] = []

    async def list_processed_page(self, *, limit: int, offset: int) -> dict:
        self.calls.append({'limit': limit, 'offset': offset})
        return {
            'items': list(self._rows[:limit]),
            'total': self._total,
            'has_more': offset + limit < self._total,
        }


def test_memory_processed_total_sums_each_domain_instead_of_the_returned_window(monkeypatch):
    global_manager = _StubDomainManager(
        [
            {
                'batch_id': 'batch_old',
                'op': 'write',
                'processed_at': '2026-12-10T09:00:00+08:00',
            },
            {
                'batch_id': 'batch_new',
                'op': 'write',
                'processed_at': '2026-12-10T11:00:00+08:00',
            },
        ],
        total=150,
    )
    private_manager = _StubDomainManager(
        [
            {
                'batch_id': 'batch_private',
                'op': 'write',
                'processed_at': '2026-12-10T10:00:00+08:00',
            }
        ],
        total=3,
    )
    managers = {'global': global_manager, 'session:web:s1': private_manager}

    async def fake_catalog(*, with_previews: bool = True) -> list[dict]:
        return [_domain('global'), _domain('session:web:s1')]

    def fake_router():
        return SimpleNamespace(
            manager_for_domain=lambda key, read_only=False: managers.get(key)
        )

    monkeypatch.setattr(
        admin_rest,
        'get_agent',
        lambda: SimpleNamespace(memory_scope_router=object()),
    )
    monkeypatch.setattr(admin_rest, '_memory_domain_catalog', fake_catalog)
    monkeypatch.setattr(admin_rest, '_memory_router', fake_router)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.get('/api/memory/processed?limit=20&offset=0')

    assert response.status_code == 200
    payload = response.json()
    assert [item['batch_id'] for item in payload['items']] == [
        'batch_new',
        'batch_private',
        'batch_old',
    ]
    assert payload['total'] == 153
    assert payload['has_more'] is True
    # 每域只取本页窗口（limit + offset），不把整份台账拉进来。
    assert global_manager.calls == [{'limit': 20, 'offset': 0}]
    assert private_manager.calls == [{'limit': 20, 'offset': 0}]
