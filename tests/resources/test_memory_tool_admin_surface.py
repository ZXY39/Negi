"""memory_update 的管理面：页面隐藏、角色不可改、启停仍可用。"""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from g3ku.resources import ResourceManager
from main.api import admin_rest
from main.service.runtime_service import MainRuntimeService, ResourceMutationBlockedError

REPO_ROOT = Path(__file__).resolve().parents[2]


class _DummyChatBackend:
    async def chat(self, **kwargs):
        raise AssertionError(f'chat backend should not be used in this test: {kwargs!r}')


def _resource_app_config() -> SimpleNamespace:
    return SimpleNamespace(
        resources=SimpleNamespace(
            enabled=True,
            skills_dir='skills',
            tools_dir='tools',
            manifest_name='resource.yaml',
            state_path='.g3ku/resources.state.json',
            reload=SimpleNamespace(
                enabled=True,
                poll_interval_ms=200,
                debounce_ms=100,
                lazy_reload_on_access=True,
                keep_last_good_version=True,
            ),
            locks=SimpleNamespace(
                lock_dir='.g3ku/resource-locks',
                logical_delete_guard=True,
                windows_fs_lock=True,
            ),
        )
    )


def _build_app(service) -> FastAPI:
    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    admin_rest.get_agent = lambda: SimpleNamespace(main_task_service=service)
    return app


@pytest.fixture
def wired(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    for tool_id in ('memory_update', 'exec'):
        shutil.copytree(REPO_ROOT / 'tools' / tool_id, workspace / 'tools' / tool_id)

    manager = ResourceManager(workspace, app_config=_resource_app_config())
    manager.reload_now(trigger='test-bind')
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        resource_manager=manager,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
    )
    service.resource_registry.refresh_from_current_resources()
    yield service, manager
    manager.close()


def test_memory_update_is_hidden_from_the_tool_admin_list(wired) -> None:
    service, _manager = wired
    records = {item.tool_id: item for item in service.list_tool_resources()}
    assert 'memory_update' not in records
    # 其它工具照旧在列表里；hidden 只作用于管理页，不影响直查与启停。
    assert 'exec' in records
    assert service.get_tool('memory_update') is not None


def test_memory_update_roles_are_not_editable(wired) -> None:
    service, _manager = wired
    with pytest.raises(ResourceMutationBlockedError) as excinfo:
        service.update_tool_policy('memory_update', allowed_roles=['ceo'])
    assert excinfo.value.payload['code'] == 'tool_permission_derived'
    assert excinfo.value.payload['resource_id'] == 'memory_update'


def test_memory_update_can_still_be_disabled(wired) -> None:
    service, _manager = wired
    item = service.update_tool_policy('memory_update', enabled=False)
    assert item is not None and item.enabled is False
    assert service.update_tool_policy('memory_update', enabled=True).enabled is True


@pytest.mark.asyncio
async def test_memory_update_admin_api_contract(wired) -> None:
    service, manager = wired
    await service.startup()
    try:
        client = TestClient(_build_app(service))

        listed = client.get('/api/resources/tools').json()['items']
        assert all(item['tool_id'] != 'memory_update' for item in listed)

        rejected = client.put(
            '/api/resources/tools/memory_update/policy',
            json={'allowed_roles': ['ceo']},
        )
        assert rejected.status_code == 400
        assert rejected.json()['detail']['code'] == 'tool_permission_derived'

        enabled = client.post('/api/resources/tools/memory_update/disable')
        assert enabled.status_code == 200
        assert enabled.json()['item']['enabled'] is False
    finally:
        await service.close()
        manager.close()
