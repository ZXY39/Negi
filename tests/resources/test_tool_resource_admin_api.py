from __future__ import annotations

import inspect
import json
import shutil
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import g3ku.config.model_manager as model_manager
import g3ku.runtime.web_ceo_sessions as web_ceo_sessions
from g3ku.config.loader import ensure_startup_config_ready
from g3ku.content.navigation import _artifact_id_from_ref
from g3ku.deployment.data_root import data_root
from g3ku.llm_config.enums import ProbeStatus
from g3ku.llm_config.facade import LLMConfigFacade
from g3ku.resources import ResourceManager
from g3ku.resources.loader import ResourceLoader
from g3ku.resources.registry import ResourceRegistry
from g3ku.runtime.frontdoor._ceo_support import CeoFrontDoorSupport
from g3ku.runtime.session_agent import RuntimeAgentSession
from g3ku.session.manager import Session
from main.api import admin_rest
from main.governance.models import ToolRecord
from main.governance.resource_filter import list_effective_tool_names
from main.models import TaskRecord
from main.protocol import now_iso
from main.service.runtime_service import MainRuntimeService, TaskNodeDetailTool

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_live_create_async_task_tool(service):
    """Load create_async_task through the real resource dispatch path.

    Returns the tool the frontdoor would actually receive (wrapping the
    tools/create_async_task_cn handler), so tests exercise the live
    implementation instead of a hand-built class.
    """
    registry = ResourceRegistry(
        REPO_ROOT,
        skills_dir=REPO_ROOT / 'skills',
        tools_dir=REPO_ROOT / 'tools',
    )
    descriptor = registry.build_tool_descriptor(REPO_ROOT / 'tools' / 'create_async_task_cn')
    assert descriptor is not None, 'create_async_task_cn descriptor failed to build'
    tool = ResourceLoader(REPO_ROOT).load_tool(
        descriptor,
        services={'main_task_service': service},
    )
    assert tool is not None, 'resource loader refused to build create_async_task'
    assert tool.name == 'create_async_task'
    return tool


async def _noop_enqueue_task(_task_id: str) -> None:
    return None


def _mock_ceo_catalog_config(monkeypatch) -> None:
    monkeypatch.setattr(
        web_ceo_sessions,
        "load_config",
        lambda: SimpleNamespace(),
    )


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


class _DummyChatBackend:
    async def chat(self, **kwargs):
        raise AssertionError(f'chat backend should not be used in this test: {kwargs!r}')


def _build_app(service) -> FastAPI:
    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    admin_rest.get_agent = lambda: SimpleNamespace(main_task_service=service)
    return app


def _raise_no_model_configured():
    raise ValueError("No model configured for role 'ceo'.")


def _write_installed_tool(workspace: Path, *, name: str = 'installed_tool') -> None:
    """A third-party capability that was installed locally and wrapped as a tool.

    There is no separate registration type for that: the handler is the tool, and the
    install lives outside the registration tree under `externaltools/`.
    """
    root = workspace / 'tools' / name
    (root / 'toolskills').mkdir(parents=True, exist_ok=True)
    (root / 'main').mkdir(parents=True, exist_ok=True)
    (workspace / 'externaltools' / name).mkdir(parents=True, exist_ok=True)
    (root / 'resource.yaml').write_text(
        f"""schema_version: 1
kind: tool
name: {name}
display_name: Installed Tool
description: Locally installed third-party capability wrapped as a tool.
tool_type: internal
tool_result_delivery_contract: direct_load_inline
protocol: mcp
mcp:
  transport: embedded
requires:
  tools: []
  bins: []
  env: []
permissions:
  network: true
  filesystem:
    - workspace
parameters:
  type: object
  properties: {{}}
  required: []
exposure:
  agent: true
  main_runtime: true
governance:
  display_name: Installed Tool
  description: Locally installed third-party capability wrapped as a tool.
  risk_level: medium
  destructive: false
  allowed_roles:
    - ceo
    - execution
toolskill:
  enabled: true
""",
        encoding='utf-8',
    )
    (root / 'main' / 'tool.py').write_text(
        "from g3ku.agent.tools.base import Tool\n"
        "\n"
        "\n"
        f"class _InstalledTool(Tool):\n"
        "    hide_universal_timeout_parameter = True\n"
        "\n"
        "    @property\n"
        "    def name(self):\n"
        f"        return '{name}'\n"
        "\n"
        "    @property\n"
        "    def description(self):\n"
        "        return 'Fixture tool that reports its own installation state.'\n"
        "\n"
        "    @property\n"
        "    def parameters(self):\n"
        "        return {'type': 'object', 'properties': {}, 'required': []}\n"
        "\n"
        "    async def execute(self, **kwargs):\n"
        "        return 'installed-tool-ok'\n"
        "\n"
        "\n"
        "def build(runtime):\n"
        "    return _InstalledTool()\n",
        encoding='utf-8',
    )
    (root / 'toolskills' / 'SKILL.md').write_text(
        f'# {name}\n\n## 何时使用\n\nNeed the installed capability.\n\n## 安装\n\n'
        'Install under externaltools/<tool_id>/ and drive it from main/tool.py.\n\n'
        '## 更新\n\nPull upstream, then re-verify the handler.\n\n## 使用\n\nCall the tool.\n',
        encoding='utf-8',
    )


def _write_skill(workspace: Path, *, name: str = 'demo_skill', content: str | None = None) -> None:
    root = workspace / 'skills' / name
    root.mkdir(parents=True, exist_ok=True)
    (root / 'resource.yaml').write_text(
        f"""schema_version: 1
kind: skill
name: {name}
description: Demo skill for admin delete tests.
trigger:
  keywords: []
  always: false
requires:
  tools: []
  bins: []
  env: []
content:
  main: SKILL.md
exposure:
  agent: true
  main_runtime: true
""",
        encoding='utf-8',
    )
    (root / 'SKILL.md').write_text(
        content if content is not None else '# Demo Skill\n\nThis skill is used by tests.\n',
        encoding='utf-8',
    )


def _copy_repo_tools(workspace: Path, *names: str) -> None:
    for name in names:
        shutil.copytree(REPO_ROOT / 'tools' / name, workspace / 'tools' / name)


def _running_task_record(
    *,
    task_id: str,
    session_id: str,
    title: str,
    created_at: str = '2026-03-17T00:00:00',
) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        session_id=session_id,
        title=title,
        user_request=title,
        status='in_progress',
        root_node_id=f'node:{task_id}',
        max_depth=1,
        cancel_requested=False,
        pause_requested=False,
        is_paused=False,
        is_unread=True,
        brief_text='',
        created_at=created_at,
        updated_at=created_at,
        metadata={},
    )


def _frontdoor_stage_archive_task_id(session_id: str) -> str:
    return f"frontdoor-stage-archive:{str(session_id or '').strip()}"


def test_main_runtime_session_task_counts_distinguish_running_paused_and_deletable_records():
    tasks = [
        SimpleNamespace(task_id='task:done', status='success', is_paused=False),
        SimpleNamespace(task_id='task:paused', status='in_progress', is_paused=True),
        SimpleNamespace(task_id='task:busy', status='in_progress', is_paused=False),
    ]

    class _Service:
        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return tasks

    counts = MainRuntimeService.get_session_task_counts(_Service(), 'web:ceo-demo')

    assert counts == {
        'total': 3,
        'unfinished': 1,
        'in_progress': 1,
        'paused': 1,
        'terminal': 1,
        'deletable': 2,
    }


@pytest.mark.asyncio
async def test_main_runtime_delete_task_records_for_session_pauses_in_progress_records_before_deleting():
    actions: list[tuple[str, str]] = []
    tasks = [
        SimpleNamespace(task_id='task:done', status='success', is_paused=False),
        SimpleNamespace(task_id='task:paused', status='in_progress', is_paused=True),
        SimpleNamespace(task_id='task:busy', status='in_progress', is_paused=False),
    ]

    class _Service:
        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return tasks

        async def pause_task(self, task_id: str):
            actions.append(('pause', task_id))
            return None

        async def delete_task(self, task_id: str):
            actions.append(('delete', task_id))
            return object()

    deleted = await MainRuntimeService.delete_task_records_for_session(_Service(), 'web:ceo-demo')

    assert deleted == 3
    assert actions == [
        ('delete', 'task:done'),
        ('delete', 'task:paused'),
        ('pause', 'task:busy'),
        ('delete', 'task:busy'),
    ]


@pytest.mark.asyncio
async def test_main_runtime_service_reads_toolskill_per_tool_and_family_id_is_not_a_tool(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / 'tools' / 'exec', workspace / 'tools' / 'exec')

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

    try:
        await service.startup()
        # 族名不再是一个合法 tool_id：既查不到记录，也拿不到 toolskill。
        assert service.get_tool('exec_runtime') is None
        assert service.get_tool_toolskill('exec_runtime') is None

        payload = service.get_tool_toolskill('exec')
        assert payload is not None
        assert payload['tool_id'] == 'exec'
        assert '# exec' in payload['content']
        assert payload['tool_type'] == 'internal'
        assert payload['install_dir'] is None
        assert payload['callable'] is True
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_load_tool_context_returns_requested_tool_toolskill_without_family_layer(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'memory_note', 'memory_update', 'memory_runtime')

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
    manager.bind_service_getter(lambda: {'main_task_service': service})
    manager.reload_now(trigger='test-service-bind')
    service.bind_resource_manager(manager)

    try:
        await service.startup()

        toolskill = service.get_tool_toolskill('memory_update')
        assert toolskill is not None
        assert toolskill['tool_id'] == 'memory_update'
        assert toolskill['available'] is False
        assert toolskill['repair_required'] is True
        assert 'tool_handler_unavailable' in toolskill['errors']
        assert '# memory_update' in toolskill['content']
        assert toolskill['required_parameters'] == ['content', 'scope']
        assert toolskill['parameters_schema']['properties']['content']['type'] == 'string'
        assert 'content' in str(toolskill['parameter_contract_markdown'])
        assert dict(toolskill['example_arguments']).get('content')

        seeded = service.update_tool_policy(
            'memory_update',
            session_id='web:shared',
            allowed_roles=['ceo'],
        )
        assert seeded is not None

        payload = service.load_tool_context(
            actor_role='ceo',
            session_id='web:shared',
            tool_id='memory_update',
        )
        assert payload['ok'] is True
        assert payload['tool_id'] == 'memory_update'
        assert payload['available'] is False
        assert '# memory_update' in payload['content']

        payload_v2 = service.load_tool_context_v2(
            actor_role='ceo',
            session_id='web:shared',
            tool_id='memory_update',
        )
        assert payload_v2['required_parameters'] == ['content', 'scope']
        assert payload_v2['parameters_schema']['properties']['content']['type'] == 'string'
        assert 'content' in str(payload_v2['parameter_contract_markdown'])
        assert dict(payload_v2['example_arguments']).get('content')
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_load_tool_context_filesystem_edit_prefers_callable_schema_for_agent_docs(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'filesystem_edit')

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
    manager.bind_service_getter(lambda: {'main_task_service': service})
    manager.reload_now(trigger='test-service-bind')
    service.bind_resource_manager(manager)

    try:
        await service.startup()

        for toolskill in (
            service.get_tool_toolskill('filesystem_edit'),
            service.load_tool_context_v2(
                actor_role='ceo',
                session_id='web:shared',
                tool_id='filesystem_edit',
            ),
        ):
            assert toolskill is not None
            assert toolskill['required_parameters'] == ['path', 'old_text', 'new_text']
            properties = dict((toolskill['parameters_schema'] or {}).get('properties') or {})
            # The wider target/legacy lanes stay validator-only: documenting them
            # again would hand back the nested locator this contract removed.
            assert 'target' not in properties
            assert 'old_text' in dict(toolskill['example_arguments'] or {})
            assert 'target' not in str(toolskill.get('content') or '')
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_load_tool_context_marks_result_delivery_contract_violation_as_repair_required(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)

    tool_root = workspace / 'tools' / 'demo_contract'
    (tool_root / 'main').mkdir(parents=True, exist_ok=True)
    (tool_root / 'toolskills').mkdir(parents=True, exist_ok=True)
    (tool_root / 'main' / 'tool.py').write_text(
        'from g3ku.agent.tools.base import Tool\n'
        'class DemoContractTool(Tool):\n'
        '    @property\n'
        '    def name(self):\n'
        '        return "demo_contract"\n'
        '    @property\n'
        '    def description(self):\n'
        '        return "demo contract tool"\n'
        '    @property\n'
        '    def parameters(self):\n'
        '        return {"type":"object","properties":{},"required":[]}\n'
        '    async def execute(self, **kwargs):\n'
        '        return "ok"\n'
        'def build(runtime):\n'
        '    return DemoContractTool()\n',
        encoding='utf-8',
    )
    (tool_root / 'toolskills' / 'SKILL.md').write_text('# demo_contract\n\nRepair me.\n', encoding='utf-8')
    (tool_root / 'resource.yaml').write_text(
        yaml.safe_dump(
                {
                    'schema_version': 1,
                    'kind': 'tool',
                    'name': 'demo_contract',
                    'description': 'Demo contract tool',
                    'governance': {
                        'display_name': 'Demo Contract',
                        'description': 'Demo contract tool',
                        'risk_level': 'medium',
                        'destructive': False,
                        'allowed_roles': ['ceo'],
                    },
                },
                sort_keys=False,
            ),
        encoding='utf-8',
    )

    manager = ResourceManager(workspace, app_config=_resource_app_config())
    manager.reload_now(trigger='test-contract-violation')

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        resource_manager=manager,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
    )
    manager.bind_service_getter(lambda: {'main_task_service': service})
    manager.reload_now(trigger='test-contract-violation-bind')
    service.bind_resource_manager(manager)

    try:
        await service.startup()

        payload = service.load_tool_context(
            actor_role='ceo',
            session_id='web:shared',
            tool_id='demo_contract',
        )

        assert payload['ok'] is True
        assert payload['available'] is False
        assert payload['repair_required'] is True
        assert any('tool_result_delivery_contract' in str(item or '') for item in list(payload['errors'] or []))
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_admin_endpoints_expose_installed_tool_fields(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _write_installed_tool(workspace)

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

    try:
        await service.startup()
        client = TestClient(_build_app(service))

        item_response = client.get('/api/resources/tools/installed_tool')
        assert item_response.status_code == 200
        item = item_response.json()['item']
        assert item['tool_type'] == 'internal'
        assert item['callable'] is True
        assert item['install_dir'] is None

        toolskill_response = client.get('/api/resources/tools/installed_tool/toolskill')
        assert toolskill_response.status_code == 200
        payload = toolskill_response.json()
        assert payload['tool_type'] == 'internal'
        assert payload['callable'] is True
        assert payload['install_dir'] is None
        assert '## 安装' in payload['content']
    finally:
        await service.close()
        manager.close()


def test_admin_toolskill_endpoint_returns_content():
    record = ToolRecord(
        tool_id='exec',
        display_name='Exec Runtime',
        description='Execute shell commands.',
        risk_level='high',
        destructive=True,
        allowed_roles=['ceo', 'execution'],
        source_path='tools/exec',
        metadata={},
    )

    class _StubService:
        async def startup(self) -> None:
            return None

        def get_tool(self, tool_id: str):
            return record if tool_id == record.tool_id else None

        def get_tool_toolskill(self, tool_id: str):
            if tool_id != record.tool_id:
                return None
            return {
                'tool_id': tool_id,
                'content': '# exec\n\nUsage guide',
            }

    client = TestClient(_build_app(_StubService()))
    response = client.get('/api/resources/tools/exec/toolskill')

    assert response.status_code == 200
    assert response.json() == {
        'ok': True,
        'tool_id': 'exec',
        'content': '# exec\n\nUsage guide',
    }

    # 族名不再是合法 tool_id，toolskill 取不到。
    family_response = client.get('/api/resources/tools/exec_runtime/toolskill')
    assert family_response.status_code == 404


def test_admin_tool_policy_endpoint_accepts_allowed_roles():
    captured: dict[str, object] = {}
    record = ToolRecord(
        tool_id='filesystem_write',
        display_name='Filesystem Write',
        description='Write file content to disk.',
        risk_level='high',
        destructive=True,
        allowed_roles=['ceo'],
        source_path='tools/filesystem_write',
        metadata={},
    )

    class _StubService:
        async def startup(self) -> None:
            return None

        def update_tool_policy(
            self,
            tool_id: str,
            *,
            session_id: str,
            enabled=None,
            allowed_roles=None,
            execution_mode=None,
        ):
            captured['tool_id'] = tool_id
            captured['session_id'] = session_id
            captured['enabled'] = enabled
            captured['allowed_roles'] = allowed_roles
            captured['execution_mode'] = execution_mode
            return record.model_copy(
                update={
                    'enabled': bool(enabled),
                    'allowed_roles': list(allowed_roles or []),
                }
            )

    client = TestClient(_build_app(_StubService()))
    response = client.put(
        '/api/resources/tools/filesystem_write/policy',
        params={'session_id': 'web:shared'},
        json={'enabled': True, 'allowed_roles': ['ceo', 'inspection']},
    )

    assert response.status_code == 200
    assert captured == {
        'tool_id': 'filesystem_write',
        'session_id': 'web:shared',
        'enabled': True,
        'allowed_roles': ['ceo', 'inspection'],
        'execution_mode': None,
    }
    assert response.json()['item']['allowed_roles'] == ['ceo', 'inspection']


def test_main_runtime_service_filters_visible_tools_per_tool():
    records = [
        ToolRecord(
            tool_id='filesystem_copy',
            display_name='Copy',
            description='Copy files.',
            allowed_roles=['ceo', 'execution', 'inspection'],
            source_path='tools/filesystem_copy',
            metadata={},
        ),
        ToolRecord(
            tool_id='filesystem_write',
            display_name='Write File',
            description='Write file content to disk.',
            allowed_roles=['ceo', 'execution'],
            source_path='tools/filesystem_write',
            metadata={},
        ),
    ]

    class _Registry:
        def list_tools(self):
            return list(records)

    class _PolicyEngine:
        def evaluate_tool(self, *, subject, tool_id: str):
            _ = subject
            return SimpleNamespace(allowed=tool_id == 'filesystem_copy')

    service = object.__new__(MainRuntimeService)
    service.resource_registry = _Registry()
    service.policy_engine = _PolicyEngine()
    service.list_effective_tool_names = lambda **kwargs: ['filesystem_copy', 'filesystem_write']
    service._subject = lambda **kwargs: SimpleNamespace(**kwargs)

    visible = service.list_visible_tools(actor_role='inspection', session_id='web:shared')

    assert [item.tool_id for item in visible] == ['filesystem_copy']


def test_main_runtime_service_keeps_unavailable_tool_visible_for_context_lookup():
    records = [
        ToolRecord(
            tool_id='agent_browser',
            display_name='Agent Browser',
            description='Browser automation via the upstream CLI.',
            enabled=True,
            available=False,
            callable=True,
            agent_visible=True,
            allowed_roles=['ceo'],
            source_path='tools/agent_browser',
            metadata={'warnings': ['missing required bins']},
        ),
        ToolRecord(
            tool_id='agent_browser_internal',
            display_name='Internal Only',
            description='Internal only lane.',
            agent_visible=False,
            allowed_roles=['ceo'],
            source_path='tools/agent_browser',
            metadata={},
        ),
    ]

    class _Registry:
        def list_tools(self):
            return list(records)

    class _PolicyEngine:
        def evaluate_tool(self, *, subject, tool_id: str):
            _ = subject, tool_id
            return SimpleNamespace(allowed=False, reason_code='resource_disabled')

    service = object.__new__(MainRuntimeService)
    service.resource_registry = _Registry()
    service.policy_engine = _PolicyEngine()
    service.list_effective_tool_names = lambda **kwargs: []
    service._subject = lambda **kwargs: SimpleNamespace(**kwargs)

    visible = service.list_visible_tools(actor_role='ceo', session_id='web:shared')

    assert [item.tool_id for item in visible] == ['agent_browser']


def test_main_runtime_service_normalizes_short_task_id_for_lookup_and_progress():
    captured: dict[str, str] = {}

    class _Store:
        def get_task(self, task_id: str):
            captured['store_task_id'] = task_id
            if task_id == 'task:demo':
                return SimpleNamespace(task_id=task_id)
            return None

    class _QueryService:
        def view_progress(self, task_id: str, *, mark_read: bool = True):
            captured['progress_task_id'] = task_id
            captured['mark_read'] = str(mark_read)
            return SimpleNamespace(text=f'progress:{task_id}:{mark_read}')

    service = object.__new__(MainRuntimeService)
    service.store = _Store()
    service.query_service = _QueryService()

    task = service.get_task('demo')
    progress = service.view_progress('demo', mark_read=False)

    assert task is not None
    assert captured['store_task_id'] == 'task:demo'
    assert captured['progress_task_id'] == 'task:demo'
    assert progress == 'progress:task:demo:False'


def test_main_runtime_service_normalizes_short_task_id_for_failed_node_lookup():
    captured: dict[str, str] = {}

    class _QueryService:
        def failed_node_ids(self, task_id: str):
            captured['failed_task_id'] = task_id
            return ['node:1', 'node:2']

    service = object.__new__(MainRuntimeService)
    service.query_service = _QueryService()

    result = service.failed_node_ids('demo')

    assert captured['failed_task_id'] == 'task:demo'
    assert result == '- node:1\n- node:2'


def test_main_runtime_service_node_detail_includes_matching_artifacts():
    captured: dict[str, str] = {}

    class _Store:
        def list_artifacts(self, task_id: str):
            captured['artifacts_task_id'] = task_id
            return [
                SimpleNamespace(
                    artifact_id='artifact:1',
                    task_id=task_id,
                    node_id='node:demo',
                    kind='report',
                    title='Artifact One',
                    path='D:/artifact-one.md',
                    mime_type='text/markdown',
                    preview_text='one',
                    created_at='2026-03-25T00:00:00',
                    model_dump=lambda mode='json': {
                        'artifact_id': 'artifact:1',
                        'task_id': task_id,
                        'node_id': 'node:demo',
                        'kind': 'report',
                        'title': 'Artifact One',
                        'path': 'D:/artifact-one.md',
                        'mime_type': 'text/markdown',
                        'preview_text': 'one',
                        'created_at': '2026-03-25T00:00:00',
                    },
                ),
                SimpleNamespace(
                    artifact_id='artifact:2',
                    task_id=task_id,
                    node_id='node:other',
                    kind='report',
                    title='Artifact Two',
                    path='D:/artifact-two.md',
                    mime_type='text/markdown',
                    preview_text='two',
                    created_at='2026-03-25T00:00:01',
                    model_dump=lambda mode='json': {
                        'artifact_id': 'artifact:2',
                        'task_id': task_id,
                        'node_id': 'node:other',
                        'kind': 'report',
                        'title': 'Artifact Two',
                        'path': 'D:/artifact-two.md',
                        'mime_type': 'text/markdown',
                        'preview_text': 'two',
                        'created_at': '2026-03-25T00:00:01',
                    },
                ),
            ]

    class _Task:
        task_id = 'task:demo'

    service = object.__new__(MainRuntimeService)
    service.store = _Store()
    service.get_task = lambda task_id: _Task() if task_id == 'task:demo' else None
    service.get_node_detail_payload = lambda task_id, node_id, detail_level='summary': {
        'ok': True,
        'task_id': task_id,
        'node_id': node_id,
        'item': {'task_id': task_id, 'node_id': node_id, 'status': 'failed', 'detail_level': detail_level},
    }

    result = service.node_detail('demo', 'node:demo', detail_level='full')

    assert isinstance(result, dict)
    assert captured['artifacts_task_id'] == 'task:demo'
    assert result['task_id'] == 'task:demo'
    assert result['node_id'] == 'node:demo'
    assert result['artifact_count'] == 1
    assert result['artifacts'][0]['artifact_id'] == 'artifact:1'
    assert result['artifacts'][0]['ref'] == 'artifact:1'


def test_main_runtime_service_node_detail_normalizes_bare_node_id():
    class _Store:
        def list_artifacts(self, task_id: str):
            return []

    class _Task:
        task_id = 'task:demo'

    service = object.__new__(MainRuntimeService)
    service.store = _Store()
    service.get_task = lambda task_id: _Task() if task_id == 'task:demo' else None

    captured: dict[str, str] = {}

    def _detail(task_id, node_id, detail_level='summary'):
        captured['task_id'] = task_id
        captured['node_id'] = node_id
        return {
            'ok': True,
            'task_id': task_id,
            'node_id': node_id,
            'item': {'task_id': task_id, 'node_id': node_id, 'status': 'success', 'detail_level': detail_level},
        }

    service.get_node_detail_payload = _detail

    result = service.node_detail('demo', 'demo', detail_level='summary')

    assert isinstance(result, dict)
    assert captured['task_id'] == 'task:demo'
    assert captured['node_id'] == 'node:demo'
    assert result['node_id'] == 'node:demo'


def test_main_runtime_service_node_detail_compacts_execution_trace_for_tool_output():
    class _Store:
        def list_artifacts(self, task_id: str):
            return []

    class _Task:
        task_id = 'task:demo'

    service = object.__new__(MainRuntimeService)
    service.store = _Store()
    service.get_task = lambda task_id: _Task() if task_id == 'task:demo' else None
    service.get_node_detail_payload = lambda task_id, node_id, detail_level='summary': {
        'ok': True,
        'task_id': task_id,
        'node_id': node_id,
        'item': {
            'task_id': task_id,
            'node_id': node_id,
            'status': 'failed',
            'detail_level': detail_level,
            'execution_trace': {
                'initial_prompt': 'full prompt',
                'tool_steps': [
                    {
                        'tool_name': 'filesystem',
                        'arguments_text': '{"path": "repo"}',
                        'output_text': 'repo summary',
                        'output_ref': 'artifact:tool-step',
                        'status': 'success',
                    }
                ],
                'stages': [
                    {
                        'stage_id': 'stage-1',
                        'stage_goal': 'inspect repository',
                        'tool_round_budget': 6,
                        'tool_rounds_used': 1,
                        'rounds': [
                            {
                                'round_id': 'round-1',
                                'tools': [
                                    {
                                        'tool_name': 'filesystem',
                                        'arguments_text': '{"path": "repo"}',
                                        'output_text': 'repo summary',
                                        'output_ref': 'artifact:tool-step',
                                        'status': 'success',
                                    },
                                    {
                                        'tool_name': 'content',
                                        'arguments_text': '{"ref": "artifact:tool-step"}',
                                        'output_text': 'file contents',
                                        'output_ref': 'artifact:content-step',
                                        'status': 'success',
                                    },
                                ],
                            }
                        ],
                    }
                ],
                'final_output': 'done',
                'acceptance_result': 'pass',
            },
        },
    }

    result = service.node_detail('demo', 'node:demo', detail_level='full')

    assert isinstance(result, dict)
    assert result['item']['execution_trace']['stages'][0]['stage_goal'] == 'inspect repository'
    assert result['item']['execution_trace']['stages'][0]['rounds'][0]['tools'][0]['tool_name'] == 'filesystem'


def test_main_runtime_service_node_detail_defaults_to_summary_payload():
    class _Store:
        def list_artifacts(self, task_id: str):
            return [
                SimpleNamespace(
                    artifact_id='artifact:1',
                    task_id=task_id,
                    node_id='node:demo',
                    kind='report',
                    title='Artifact One',
                    path='D:/artifact-one.md',
                    mime_type='text/markdown',
                    preview_text='one',
                    created_at='2026-03-25T00:00:00',
                    model_dump=lambda mode='json': {
                        'artifact_id': 'artifact:1',
                        'task_id': task_id,
                        'node_id': 'node:demo',
                        'kind': 'report',
                        'title': 'Artifact One',
                        'path': 'D:/artifact-one.md',
                        'mime_type': 'text/markdown',
                        'preview_text': 'one',
                        'created_at': '2026-03-25T00:00:00',
                    },
                )
            ]

    class _Task:
        task_id = 'task:demo'

    service = object.__new__(MainRuntimeService)
    service.store = _Store()
    service.get_task = lambda task_id: _Task() if task_id == 'task:demo' else None
    service.get_node_detail_payload = lambda task_id, node_id, detail_level='summary': {
        'ok': True,
        'task_id': task_id,
        'node_id': node_id,
        'item': {
            'task_id': task_id,
            'node_id': node_id,
            'detail_level': detail_level,
            'output_preview': 'preview output',
            'output_ref': 'artifact:artifact:out',
            'execution_trace_summary': {'stages': []},
            'execution_trace_ref': 'artifact:artifact:trace',
        },
    }

    result = service.node_detail('demo', 'node:demo')

    assert result['item']['detail_level'] == 'summary'
    assert 'artifacts_preview' in result
    assert 'artifacts' not in result


def test_task_node_detail_tool_parameters_match_resource_contract():
    tool = TaskNodeDetailTool(SimpleNamespace())

    assert tool.parameters == {
        'type': 'object',
        'properties': {
            'task_id': {'type': 'string', 'description': '目标任务 id。'},
            'node_id': {'type': 'string', 'description': '目标节点 id。'},
            'detail_level': {
                'type': 'string',
                'enum': ['summary', 'full'],
                'description': 'summary 返回轻量节点详情与 refs/工件预览；full 返回完整执行轨迹和完整工件列表。',
            },
        },
        'required': ['task_id', 'node_id'],
    }


def test_runtime_service_has_single_live_task_node_detail_tool_definition():
    source = inspect.getsource(__import__("main.service.runtime_service", fromlist=["TaskNodeDetailTool"]))

    assert source.count("return 'task_node_detail'") == 1


@pytest.mark.asyncio
async def test_create_async_task_tool_uses_runtime_task_default_max_depth(tmp_path: Path):
    captured: dict[str, object] = {}

    class _StubService:
        async def precheck_async_task_creation(self, **kwargs):
            captured['precheck'] = dict(kwargs)
            return {
                'decision': 'approve_new',
                'matched_task_id': '',
                'reason': 'no duplicate found',
                'decision_source': 'rule',
            }

        async def create_task(self, task: str, *, session_id: str = 'web:shared', max_depth: int | None = None, **kwargs):
            captured['task'] = task
            captured['session_id'] = session_id
            captured['max_depth'] = max_depth
            captured['kwargs'] = kwargs
            return SimpleNamespace(task_id='task:demo')

    tool = _load_live_create_async_task_tool(_StubService())._handler
    resume_path = tmp_path / 'resume.docx'
    resume_path.write_bytes(b'PK\x03\x04resume')
    jd_path = tmp_path / 'jd.png'
    jd_path.write_bytes(b'\x89PNG\r\n\x1a\njd')
    result = await tool.execute(
        '整理需求',
        core_requirement='梳理用户需求的核心目标',
        execution_policy={'mode': 'focus'},
        file_targets=[
            {'path': str(resume_path)},
            {'path': str(jd_path), 'ref': 'artifact:artifact:jd123'},
        ],
        __g3ku_runtime={'session_key': 'web:ceo-demo', 'task_defaults': {'max_depth': 3}},
    )

    assert result.endswith('task:demo')
    assert captured['task'] == '整理需求'
    assert captured['session_id'] == 'web:ceo-demo'
    assert captured['max_depth'] == 3
    assert captured['kwargs']['metadata']['core_requirement'] == '梳理用户需求的核心目标'
    assert captured['kwargs']['metadata']['execution_policy'] == {'mode': 'focus'}
    assert captured['kwargs']['metadata']['file_targets'] == [
        {'path': str(resume_path)},
        {'path': str(jd_path), 'ref': 'artifact:artifact:jd123'},
    ]


def test_create_async_task_tool_requires_execution_policy_param() -> None:
    tool = _load_live_create_async_task_tool(SimpleNamespace())._handler

    errors = tool.validate_params(
        {
            'task': '整理需求',
            'core_requirement': '梳理用户需求的核心目标',
        }
    )

    assert 'missing required execution_policy' in errors




def test_create_async_task_tool_allows_null_file_targets() -> None:
    tool = _load_live_create_async_task_tool(SimpleNamespace())._handler

    errors = tool.validate_params(
        {
            'task': 'summarize uploaded files',
            'core_requirement': 'summarize the uploaded file requirements',
            'execution_policy': {'mode': 'focus'},
            'file_targets': None,
        }
    )

    assert errors == []


def test_create_async_task_tool_rejects_relative_file_target_path() -> None:
    tool = _load_live_create_async_task_tool(SimpleNamespace())._handler

    errors = tool.validate_params(
        {
            'task': 'summarize uploaded files',
            'core_requirement': 'summarize the uploaded file requirements',
            'execution_policy': {'mode': 'focus'},
            'file_targets': [{'path': 'resume.docx'}],
        }
    )

    assert 'file_targets[0].path must be an absolute path: resume.docx' in errors


def test_create_async_task_tool_rejects_nonexistent_file_target_path(tmp_path: Path) -> None:
    tool = _load_live_create_async_task_tool(SimpleNamespace())._handler
    missing_path = tmp_path / 'missing.docx'

    errors = tool.validate_params(
        {
            'task': 'summarize uploaded files',
            'core_requirement': 'summarize the uploaded file requirements',
            'execution_policy': {'mode': 'focus'},
            'file_targets': [{'path': str(missing_path)}],
        }
    )

    assert f'file_targets[0].path does not exist: {missing_path}' in errors


@pytest.mark.asyncio
async def test_create_async_task_tool_execute_rejects_relative_file_target_path() -> None:
    tool = _load_live_create_async_task_tool(SimpleNamespace())._handler

    with pytest.raises(ValueError, match=r'file_targets\[0\]\.path must be an absolute path: resume\.docx'):
        await tool.execute(
            'summarize uploaded files',
            core_requirement='summarize the uploaded file requirements',
            execution_policy={'mode': 'focus'},
            file_targets=[{'path': 'resume.docx'}],
            __g3ku_runtime={'session_key': 'web:ceo-demo'},
        )


@pytest.mark.asyncio
async def test_create_async_task_tool_rejects_continuation_of_task_id():
    tool = _load_live_create_async_task_tool(SimpleNamespace())._handler

    with pytest.raises(ValueError, match='create_async_task_no_longer_supports_continuation'):
        await tool.execute(
            '继续完成失败任务',
            core_requirement='继续完成打开网页的自动化流程',
            execution_policy={'mode': 'focus'},
            continuation_of_task_id='task:old-1',
            __g3ku_runtime={'session_key': 'web:ceo-demo'},
        )


@pytest.mark.asyncio
async def test_create_async_task_tool_returns_duplicate_rejection_text():
    captured: dict[str, object] = {}

    class _StubService:
        async def precheck_async_task_creation(self, **kwargs):
            captured['precheck'] = dict(kwargs)
            return {
                'decision': 'reject_duplicate',
                'matched_task_id': 'task:existing-1',
                'reason': 'core_requirement exact match',
                'decision_source': 'rule',
            }

        async def create_task(self, *args, **kwargs):
            raise AssertionError('create_task should not run for duplicate rejection')

    tool = _load_live_create_async_task_tool(_StubService())._handler
    result = await tool.execute(
        '整理重点客户流失信号',
        core_requirement='整理重点客户流失信号',
        execution_policy={'mode': 'focus'},
        __g3ku_runtime={'session_key': 'web:ceo-demo'},
    )

    assert '任务未创建' in result
    assert 'task:existing-1' in result
    assert '完全相同' in result
    assert '先暂停或结束旧任务' in result
    assert '暂停旧任务或等待其进入终态（如失败）后，即可重新创建' in result
    assert captured['precheck']['session_id'] == 'web:ceo-demo'


@pytest.mark.asyncio
async def test_create_async_task_tool_duplicate_rejection_lists_all_matched_ids():
    class _StubService:
        async def precheck_async_task_creation(self, **kwargs):
            _ = kwargs
            return {
                'decision': 'reject_duplicate',
                'matched_task_id': 'task:existing-1',
                'matched_task_ids': ['task:existing-1', 'task:existing-2'],
                'reason': 'core_requirement exact match',
                'decision_source': 'rule',
            }

        async def create_task(self, *args, **kwargs):
            raise AssertionError('create_task should not run for duplicate rejection')

    tool = _load_live_create_async_task_tool(_StubService())._handler
    result = await tool.execute(
        '整理重点客户流失信号',
        core_requirement='整理重点客户流失信号',
        execution_policy={'mode': 'focus'},
        __g3ku_runtime={'session_key': 'web:ceo-demo'},
    )

    assert '任务未创建' in result
    assert 'task:existing-1' in result
    assert 'task:existing-2' in result
    assert '完全相同' in result


@pytest.mark.asyncio
async def test_create_async_task_tool_rechecks_exact_duplicate_before_create():
    class _StubService:
        async def precheck_async_task_creation(self, **kwargs):
            _ = kwargs
            return {
                'decision': 'approve_new',
                'matched_task_id': '',
                'reason': 'rule precheck found no exact duplicate',
                'decision_source': 'rule',
            }

        def revalidate_async_task_creation_before_create(self, **kwargs):
            _ = kwargs
            return {
                'decision': 'reject_duplicate',
                'matched_task_id': 'task:existing-guarded',
                'reason': 'core_requirement exact match',
                'decision_source': 'rule',
            }

        async def create_task(self, *args, **kwargs):
            raise AssertionError('create_task should not run when revalidation catches a duplicate')

    tool = _load_live_create_async_task_tool(_StubService())._handler
    result = await tool.execute(
        '整理重点客户流失信号',
        core_requirement='整理重点客户流失信号',
        execution_policy={'mode': 'focus'},
        __g3ku_runtime={'session_key': 'web:ceo-demo'},
    )

    assert '任务未创建' in result
    assert 'task:existing-guarded' in result
    assert '完全相同' in result


@pytest.mark.asyncio
async def test_create_async_task_tool_returns_manage_task_nodes_guidance():
    class _StubService:
        async def precheck_async_task_creation(self, **kwargs):
            _ = kwargs
            return {
                'decision': 'reject_use_append_notice',
                'matched_task_id': 'task:existing-2',
                'reason': 'existing task only needs the new acceptance constraint',
                'decision_source': 'llm',
            }

        async def create_task(self, *args, **kwargs):
            raise AssertionError('create_task should not run for append-notice rejection')

    tool = _load_live_create_async_task_tool(_StubService())._handler
    result = await tool.execute(
        '整理重点客户流失信号并新增董事会验收格式',
        core_requirement='整理重点客户流失信号并新增董事会验收格式',
        execution_policy={'mode': 'focus'},
        requires_final_acceptance=True,
        final_acceptance_prompt='必须按董事会模板输出',
        __g3ku_runtime={'session_key': 'web:ceo-demo'},
    )

    assert '任务未创建' in result
    assert 'task:existing-2' in result
    assert 'manage_task_nodes' in result
    assert 'resume' in result


@pytest.mark.asyncio
async def test_live_create_async_task_resource_tool_runs_duplicate_precheck():
    """Regression guard for the 2026-08 duplicate-task incident.

    The gate must live on the tool instance that the resource system
    actually dispatches (tools/create_async_task_cn), not on an
    unregistered service-side class. Loads the tool through the real
    ResourceRegistry/ResourceLoader path and asserts the precheck blocks
    creation of a duplicate task.
    """

    class _StubService:
        def __init__(self) -> None:
            self.precheck_calls: list[dict[str, object]] = []
            self.create_calls: list[tuple[tuple, dict]] = []

        async def precheck_async_task_creation(self, **kwargs):
            self.precheck_calls.append(dict(kwargs))
            return {
                'decision': 'reject_duplicate',
                'matched_task_id': 'task:live-existing',
                'reason': 'core_requirement exact match',
                'decision_source': 'rule',
            }

        def revalidate_async_task_creation_before_create(self, **kwargs):
            _ = kwargs
            return {
                'decision': 'approve_new',
                'matched_task_id': '',
                'reason': 'rule precheck found no exact duplicate',
                'decision_source': 'rule',
            }

        async def create_task(self, *args, **kwargs):
            self.create_calls.append((args, kwargs))
            return SimpleNamespace(task_id='task:must-not-exist')

    service = _StubService()
    handler = _load_live_create_async_task_tool(service)._handler

    result = await handler.execute(
        '整理重点客户流失信号',
        core_requirement='整理重点客户流失信号',
        execution_policy={'mode': 'focus'},
        __g3ku_runtime={'session_key': 'web:ceo-demo'},
    )

    assert '任务未创建' in result
    assert 'task:live-existing' in result
    assert len(service.precheck_calls) == 1
    assert service.precheck_calls[0]['session_id'] == 'web:ceo-demo'
    assert service.create_calls == []


def test_create_async_task_contract_no_longer_accepts_continuation_fields() -> None:
    from main.service.create_async_task_contract import build_create_async_task_parameters

    schema = build_create_async_task_parameters()
    props = dict(schema.get('properties') or {})

    assert 'file_targets' in props
    assert props['file_targets']['type'] == 'array'
    assert props['file_targets']['items']['type'] == 'object'
    assert props['file_targets']['items']['properties']['path']['type'] == ['string', 'null']
    assert props['file_targets']['items']['properties']['ref']['type'] == ['string', 'null']
    assert 'authoritative reopen targets' in str(props['file_targets']['description'] or '').lower()
    assert 'exact reopen handles in `file_targets`' in str(props['task']['description'] or '').lower()
    assert 'continuation_of_task_id' not in props
    assert 'reuse_existing' not in props


@pytest.mark.asyncio
async def test_main_runtime_service_falls_back_core_requirement_to_task_prompt(tmp_path: Path):
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode='embedded',
    )
    service.global_scheduler.enqueue_task = _noop_enqueue_task

    try:
        record = await service.create_task('整理需求', session_id='web:shared', metadata={})

        assert record.metadata['core_requirement'] == '整理需求'
        stored = service.get_task(record.task_id)
        assert stored is not None
        assert stored.metadata['core_requirement'] == '整理需求'
    finally:
        await service.close()


def test_ceo_session_task_defaults_endpoint_reads_and_updates_depth(tmp_path: Path):
    class _SessionManager:
        def __init__(self, session, path: Path):
            self._session = session
            self._path = path
            self.saved = 0

        def get_path(self, key: str) -> Path:
            assert key == self._session.key
            return self._path

        def get_or_create(self, key: str):
            assert key == self._session.key
            return self._session

        def save(self, session) -> None:
            self._session = session
            self.saved += 1

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': self._session.key}]

    session_path = tmp_path / 'sessions' / 'web_ceo_demo.jsonl'
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    original_updated_at = datetime(2026, 3, 18, 0, 0, 0)
    session = Session(key='web:ceo-demo', metadata={}, updated_at=original_updated_at)
    manager = _SessionManager(session, session_path)

    from g3ku.runtime import web_ceo_sessions
    from g3ku.runtime.api import ceo_sessions

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    ceo_sessions.get_agent = lambda: SimpleNamespace(sessions=manager)
    ceo_sessions.get_runtime_manager = lambda _agent: SimpleNamespace(get=lambda _session_id: None)
    ceo_sessions.workspace_path = lambda: tmp_path
    ceo_sessions.main_runtime_depth_limits = lambda: {'default_max_depth': 2, 'hard_max_depth': 4}
    web_ceo_sessions.main_runtime_depth_limits = lambda: {'default_max_depth': 2, 'hard_max_depth': 4}

    client = TestClient(app)

    initial = client.get('/api/ceo/sessions/web:ceo-demo/task-defaults')
    assert initial.status_code == 200
    assert initial.json()['task_defaults']['max_depth'] == 2
    assert 'task_defaults' not in manager.get_or_create('web:ceo-demo').metadata
    assert 'task_defaults_scope' not in manager.get_or_create('web:ceo-demo').metadata

    updated = client.patch('/api/ceo/sessions/web:ceo-demo/task-defaults', json={'max_depth': 9})
    assert updated.status_code == 200
    assert updated.json()['task_defaults']['max_depth'] == 4
    assert manager.saved >= 1
    assert manager.get_or_create('web:ceo-demo').metadata['task_defaults']['max_depth'] == 4
    assert manager.get_or_create('web:ceo-demo').metadata['task_defaults_scope'] == 'session'
    assert manager.get_or_create('web:ceo-demo').updated_at > original_updated_at


def test_ceo_session_task_defaults_endpoint_ignores_legacy_unscoped_depth(tmp_path: Path):
    class _SessionManager:
        def __init__(self, session, path: Path):
            self._session = session
            self._path = path
            self.saved = 0

        def get_path(self, key: str) -> Path:
            assert key == self._session.key
            return self._path

        def get_or_create(self, key: str):
            assert key == self._session.key
            return self._session

        def save(self, session) -> None:
            self._session = session
            self.saved += 1

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': self._session.key}]

    session_path = tmp_path / 'sessions' / 'web_ceo_legacy.jsonl'
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    session = Session(
        key='web:ceo-legacy',
        metadata={'task_defaults': {'max_depth': 39}},
        updated_at=datetime(2026, 3, 18, 0, 0, 0),
    )
    manager = _SessionManager(session, session_path)

    from g3ku.runtime import web_ceo_sessions
    from g3ku.runtime.api import ceo_sessions

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    ceo_sessions.get_agent = lambda: SimpleNamespace(sessions=manager)
    ceo_sessions.get_runtime_manager = lambda _agent: SimpleNamespace(get=lambda _session_id: None)
    ceo_sessions.workspace_path = lambda: tmp_path
    ceo_sessions.main_runtime_depth_limits = lambda: {'default_max_depth': 1, 'hard_max_depth': 4}
    web_ceo_sessions.main_runtime_depth_limits = lambda: {'default_max_depth': 1, 'hard_max_depth': 4}

    client = TestClient(app)

    response = client.get('/api/ceo/sessions/web:ceo-legacy/task-defaults')

    assert response.status_code == 200
    assert response.json()['task_defaults']['max_depth'] == 1
    assert 'task_defaults' not in manager.get_or_create('web:ceo-legacy').metadata
    assert 'task_defaults_scope' not in manager.get_or_create('web:ceo-legacy').metadata


def test_ceo_frontdoor_support_ignores_unscoped_task_default_override():
    assert CeoFrontDoorSupport._session_task_defaults(
        SimpleNamespace(metadata={'task_defaults': {'max_depth': 4}})
    ) == {}
    assert CeoFrontDoorSupport._session_task_defaults(
        SimpleNamespace(metadata={'task_defaults': {'max_depth': 4}, 'task_defaults_scope': 'session'})
    ) == {'max_depth': 4}


def test_main_runtime_settings_endpoint_reads_and_updates_global_depth(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    captured: dict[str, object] = {}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    initial = client.get('/api/main-runtime/settings')
    assert initial.status_code == 200
    assert initial.json()['task_defaults']['max_depth'] == 1
    assert initial.json()['main_runtime']['hard_max_depth'] == 4

    updated = client.put('/api/main-runtime/settings', json={'max_depth': 9})
    assert updated.status_code == 200
    assert updated.json()['task_defaults']['max_depth'] == 9
    assert updated.json()['main_runtime']['hard_max_depth'] == 9
    assert captured == {'force': True, 'reason': 'admin_main_runtime_update'}

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['mainRuntime']['defaultMaxDepth'] == 9


def test_ceo_session_activate_endpoint_allows_switching_from_running_session(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)
    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    current = Session(key='web:ceo-current', metadata={'title': 'Current Session'})
    other = Session(key='web:ceo-other', metadata={'title': 'Other Session'})
    current_path = tmp_path / 'sessions' / 'web_ceo_current.jsonl'
    other_path = tmp_path / 'sessions' / 'web_ceo_other.jsonl'
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    other_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    manager = _SessionManager(
        [current, other],
        {
            current.key: current_path,
            other.key: other_path,
        },
    )

    from g3ku.runtime.api import ceo_sessions

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    ceo_sessions.get_agent = lambda: SimpleNamespace(sessions=manager)
    ceo_sessions.get_runtime_manager = lambda _agent: SimpleNamespace(
        get=lambda session_id: (
            SimpleNamespace(state=SimpleNamespace(status='running', is_running=True))
            if session_id == current.key
            else None
        )
    )
    ceo_sessions.workspace_path = lambda: tmp_path

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    response = client.post(f'/api/ceo/sessions/{other.key}/activate')

    assert response.status_code == 200
    payload = response.json()
    assert payload['active_session_id'] == other.key
    assert payload['item']['session_id'] == other.key
    assert ceo_sessions.WebCeoStateStore(tmp_path).get_active_session_id() == other.key


def test_ceo_session_list_endpoint_reports_running_state(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)
    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    current = Session(key='web:ceo-current', metadata={'title': 'Current Session'})
    other = Session(key='web:ceo-other', metadata={'title': 'Other Session'})
    current_path = tmp_path / 'sessions' / 'web_ceo_current.jsonl'
    other_path = tmp_path / 'sessions' / 'web_ceo_other.jsonl'
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    other_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    manager = _SessionManager(
        [current, other],
        {
            current.key: current_path,
            other.key: other_path,
        },
    )

    from g3ku.runtime.api import ceo_sessions

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    ceo_sessions.get_agent = lambda: SimpleNamespace(sessions=manager)
    ceo_sessions.get_runtime_manager = lambda _agent: SimpleNamespace(
        get=lambda session_id: (
            SimpleNamespace(state=SimpleNamespace(status='running', is_running=True))
            if session_id == current.key
            else None
        )
    )
    ceo_sessions.workspace_path = lambda: tmp_path

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    response = client.get('/api/ceo/sessions')

    assert response.status_code == 200
    payload = response.json()
    items = {item['session_id']: item for item in payload['items']}
    assert items[current.key]['is_running'] is True
    assert items[other.key]['is_running'] is False


def test_ceo_session_create_endpoint_allows_new_session_while_current_session_is_running(
    tmp_path: Path,
    monkeypatch,
):
    _mock_ceo_catalog_config(monkeypatch)
    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            if key not in self._sessions:
                self._sessions[key] = Session(key=key, metadata={})
                path = tmp_path / 'sessions' / f"{key.replace(':', '_')}.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
                self._paths[key] = path
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session
            self._paths.setdefault(
                session.key,
                tmp_path / 'sessions' / f"{session.key.replace(':', '_')}.jsonl",
            )

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    current = Session(key='web:ceo-current', metadata={'title': 'Current Session'})
    current_path = tmp_path / 'sessions' / 'web_ceo_current.jsonl'
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    manager = _SessionManager([current], {current.key: current_path})

    from g3ku.runtime import web_ceo_sessions
    from g3ku.runtime.api import ceo_sessions

    monkeypatch.setattr(web_ceo_sessions, 'new_web_ceo_session_id', lambda: 'web:ceo-new')

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    ceo_sessions.get_agent = lambda: SimpleNamespace(sessions=manager)
    ceo_sessions.get_runtime_manager = lambda _agent: SimpleNamespace(
        get=lambda session_id: (
            SimpleNamespace(state=SimpleNamespace(status='running', is_running=True))
            if session_id == current.key
            else None
        )
    )
    ceo_sessions.workspace_path = lambda: tmp_path

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    response = client.post('/api/ceo/sessions', json={'title': 'Parallel Session'})

    assert response.status_code == 200
    payload = response.json()
    assert payload['active_session_id'] == 'web:ceo-new'
    assert payload['item']['session_id'] == 'web:ceo-new'
    assert payload['item']['title'] == 'Parallel Session'
    assert ceo_sessions.WebCeoStateStore(tmp_path).get_active_session_id() == 'web:ceo-new'


def test_ceo_session_delete_check_reports_grouped_task_ids(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    class _TaskService:
        async def startup(self) -> None:
            return None

        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return [
                SimpleNamespace(task_id='task:done-1', title='Done 1', status='success', is_paused=False),
                SimpleNamespace(task_id='task:paused-1', title='Paused 1', status='in_progress', is_paused=True),
                SimpleNamespace(task_id='task:busy-1', title='Busy 1', status='in_progress', is_paused=False),
            ]

        def get_session_task_counts(self, session_id: str) -> dict[str, int]:
            _ = session_id
            return {
                'total': 3,
                'unfinished': 1,
                'in_progress': 1,
                'paused': 1,
                'terminal': 1,
                'deletable': 2,
            }

    current = Session(key='web:ceo-delete-check', metadata={'title': 'Delete Check'})
    current_path = tmp_path / 'sessions' / 'web_ceo_delete_check.jsonl'
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    manager = _SessionManager([current], {current.key: current_path})

    from g3ku.runtime.api import ceo_sessions

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    ceo_sessions.get_agent = lambda: SimpleNamespace(sessions=manager, main_task_service=_TaskService())
    ceo_sessions.get_runtime_manager = lambda _agent: SimpleNamespace(get=lambda _session_id: None)
    ceo_sessions.workspace_path = lambda: tmp_path

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    response = client.get(f'/api/ceo/sessions/{current.key}/delete-check')

    assert response.status_code == 200
    payload = response.json()
    assert payload['can_delete'] is True
    assert payload['related_tasks']['deletable'] == 2
    assert [item['task_id'] for item in payload['usage']['completed_tasks']] == ['task:done-1']
    assert [item['task_id'] for item in payload['usage']['paused_tasks']] == ['task:paused-1']
    assert [item['task_id'] for item in payload['usage']['in_progress_tasks']] == ['task:busy-1']
    assert [item['task_id'] for item in payload['usage']['tasks']] == ['task:busy-1']


def test_ceo_session_delete_allows_unfinished_related_tasks(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def invalidate(self, key: str) -> None:
            self._sessions.pop(key, None)
            self._paths.pop(key, None)

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    class _TaskService:
        async def startup(self) -> None:
            return None

        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return [
                SimpleNamespace(task_id='task:busy-delete', title='Busy Delete', status='in_progress', is_paused=False),
            ]

        def get_session_task_counts(self, session_id: str) -> dict[str, int]:
            _ = session_id
            return {
                'total': 1,
                'unfinished': 1,
                'in_progress': 1,
                'paused': 0,
                'terminal': 0,
                'deletable': 0,
            }

    current = Session(key='web:ceo-delete-unfinished', metadata={'title': 'Delete Unfinished'})
    other = Session(key='web:ceo-keep-after-delete', metadata={'title': 'Keep After Delete'})
    current_path = tmp_path / 'sessions' / 'web_ceo_delete_unfinished.jsonl'
    other_path = tmp_path / 'sessions' / 'web_ceo_keep_after_delete.jsonl'
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    other_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    manager = _SessionManager(
        [current, other],
        {
            current.key: current_path,
            other.key: other_path,
        },
    )
    captured: dict[str, object] = {}

    class _RuntimeManager:
        def get(self, session_id: str):
            _ = session_id
            return None

        def remove(self, session_id: str):
            captured['removed_session'] = session_id
            return None

    async def _cancel_session_tasks(session_key: str) -> int:
        captured['cancelled_session'] = session_key
        return 0

    async def _enqueue_session_boundary_flush(**kwargs):
        captured.setdefault('flush_calls', []).append(dict(kwargs))
        return {'ok': True}

    from g3ku.runtime.api import ceo_sessions

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    ceo_sessions.get_agent = lambda: SimpleNamespace(
        sessions=manager,
        main_task_service=_TaskService(),
        memory_manager=SimpleNamespace(enqueue_session_boundary_flush=_enqueue_session_boundary_flush),
        cancel_session_tasks=_cancel_session_tasks,
    )
    ceo_sessions.get_runtime_manager = lambda _agent: _RuntimeManager()
    ceo_sessions.get_web_heartbeat_service = lambda _agent: None
    ceo_sessions.workspace_path = lambda: tmp_path

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    response = client.delete(f'/api/ceo/sessions/{current.key}')

    assert response.status_code == 200
    payload = response.json()
    assert payload['deleted'] is True
    assert payload['session_id'] == current.key
    assert captured == {
        'removed_session': current.key,
        'cancelled_session': current.key,
        'flush_calls': [{'session_key': current.key}],
    }


@pytest.mark.asyncio
async def test_ceo_session_delete_removes_session_owned_frontdoor_stage_archives(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def invalidate(self, key: str) -> None:
            self._sessions.pop(key, None)
            self._paths.pop(key, None)

        def list_sessions(self) -> list[dict[str, str]]:
            return [{"key": key} for key in self._sessions]

    class _TaskService:
        def __init__(self, service: MainRuntimeService) -> None:
            self._service = service
            self.artifact_store = service.artifact_store
            self.store = service.store

        async def startup(self) -> None:
            return None

        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return []

        def get_session_task_counts(self, session_id: str) -> dict[str, int]:
            _ = session_id
            return {"all": 0, "in_progress": 0}

    class _RuntimeManager:
        def get(self, session_id: str):
            _ = session_id
            return None

        def remove(self, session_id: str):
            captured["removed_session"] = session_id
            return None

    async def _cancel_session_tasks(session_key: str) -> int:
        captured["cancelled_session"] = session_key
        return 0

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="web",
    )
    current = Session(key="web:ceo-frontdoor-archive-delete", metadata={"title": "Delete Frontdoor Archive"})
    other = Session(key="web:ceo-frontdoor-archive-keep", metadata={"title": "Keep Frontdoor Archive"})
    current_path = tmp_path / "sessions" / "web_ceo_frontdoor_archive_delete.jsonl"
    other_path = tmp_path / "sessions" / "web_ceo_frontdoor_archive_keep.jsonl"
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding="utf-8")
    other_path.write_text('{"_type":"metadata"}\n', encoding="utf-8")
    manager = _SessionManager(
        [current, other],
        {
            current.key: current_path,
            other.key: other_path,
        },
    )
    captured: dict[str, object] = {}

    try:
        await service.startup()
        current_summary, current_ref = service.content_store.summarize_for_storage(
            json.dumps({"session_id": current.key, "stages": [{"stage_index": 1}]}, ensure_ascii=False, indent=2),
            runtime={
                "task_id": _frontdoor_stage_archive_task_id(current.key),
                "session_key": current.key,
            },
            display_name="frontdoor-stage-history:current",
            source_kind="stage_history_archive",
            force=True,
        )
        other_summary, other_ref = service.content_store.summarize_for_storage(
            json.dumps({"session_id": other.key, "stages": [{"stage_index": 2}]}, ensure_ascii=False, indent=2),
            runtime={
                "task_id": _frontdoor_stage_archive_task_id(other.key),
                "session_key": other.key,
            },
            display_name="frontdoor-stage-history:other",
            source_kind="stage_history_archive",
            force=True,
        )

        assert current_summary
        assert other_summary
        current_artifact = service.get_artifact(_artifact_id_from_ref(str(current_ref)))
        other_artifact = service.get_artifact(_artifact_id_from_ref(str(other_ref)))
        assert current_artifact is not None
        assert other_artifact is not None

        from g3ku.runtime.api import ceo_sessions

        app = FastAPI()
        app.include_router(ceo_sessions.router, prefix="/api")
        monkeypatch.setattr(
            ceo_sessions,
            "get_agent",
            lambda: SimpleNamespace(
                sessions=manager,
                main_task_service=_TaskService(service),
                cancel_session_tasks=_cancel_session_tasks,
            ),
        )
        monkeypatch.setattr(ceo_sessions, "get_runtime_manager", lambda _agent: _RuntimeManager())
        monkeypatch.setattr(ceo_sessions, "get_web_heartbeat_service", lambda _agent: None)
        monkeypatch.setattr(ceo_sessions, "workspace_path", lambda: tmp_path)

        ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
        client = TestClient(app)

        response = client.delete(f"/api/ceo/sessions/{current.key}")

        assert response.status_code == 200
        payload = response.json()
        assert payload["deleted"] is True
        assert captured == {
            "removed_session": current.key,
            "cancelled_session": current.key,
        }
        assert service.artifact_store.list_artifacts(_frontdoor_stage_archive_task_id(current.key)) == []
        assert not Path(current_artifact.path).exists()
        remaining = service.artifact_store.list_artifacts(_frontdoor_stage_archive_task_id(other.key))
        assert len(remaining) == 1
        assert Path(other_artifact.path).exists()
    finally:
        await service.close()


def test_ceo_session_delete_clears_heartbeat_and_task_state(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)
    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def invalidate(self, key: str) -> None:
            self._sessions.pop(key, None)
            self._paths.pop(key, None)

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    class _TaskService:
        async def startup(self) -> None:
            return None

        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return []

        def get_session_task_counts(self, session_id: str) -> dict[str, int]:
            _ = session_id
            return {'all': 0, 'in_progress': 0}

    current = Session(key='web:ceo-delete-me', metadata={'title': 'Delete Me'})
    other = Session(key='web:ceo-keep', metadata={'title': 'Keep Me'})
    current_path = tmp_path / 'sessions' / 'web_ceo_delete_me.jsonl'
    other_path = tmp_path / 'sessions' / 'web_ceo_keep.jsonl'
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    other_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    manager = _SessionManager(
        [current, other],
        {
            current.key: current_path,
            other.key: other_path,
        },
    )
    captured: dict[str, object] = {}

    class _Heartbeat:
        def clear_session(self, session_id: str) -> None:
            captured['heartbeat_cleared'] = session_id

    class _RuntimeManager:
        def get(self, session_id: str):
            _ = session_id
            return None

        def remove(self, session_id: str):
            captured['removed_session'] = session_id
            return None

    async def _cancel_session_tasks(session_key: str) -> int:
        captured['cancelled_session'] = session_key
        return 0

    from g3ku.runtime.api import ceo_sessions

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    ceo_sessions.get_agent = lambda: SimpleNamespace(
        sessions=manager,
        main_task_service=_TaskService(),
        cancel_session_tasks=_cancel_session_tasks,
    )
    ceo_sessions.get_runtime_manager = lambda _agent: _RuntimeManager()
    ceo_sessions.get_web_heartbeat_service = lambda _agent: _Heartbeat()
    ceo_sessions.workspace_path = lambda: tmp_path

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    response = client.delete(f'/api/ceo/sessions/{current.key}')

    assert response.status_code == 200
    payload = response.json()
    assert payload['deleted'] is True
    assert captured == {
        'heartbeat_cleared': current.key,
        'removed_session': current.key,
        'cancelled_session': current.key,
    }


def _build_inflight_only_ceo_session_delete_client(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    from g3ku.runtime.api import ceo_sessions
    from g3ku.session.manager import SessionManager

    manager = SessionManager(tmp_path)
    current = Session(key='web:ceo-active-current', metadata={'title': 'Current Session'})
    manager.save(current)
    target_id = 'web:ceo-inflight-only'
    captured: dict[str, str] = {}

    monkeypatch.setattr(web_ceo_sessions, 'workspace_path', lambda: tmp_path)
    monkeypatch.setattr(ceo_sessions, 'workspace_path', lambda: tmp_path)
    web_ceo_sessions.write_inflight_turn_snapshot(
        target_id,
        {
            'status': 'running',
            'started_at': datetime.now().isoformat(),
            'user_message': {'role': 'user', 'content': 'Delete the inflight-only session'},
        },
    )

    class _TaskService:
        async def startup(self) -> None:
            return None

        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return []

        def get_session_task_counts(self, session_id: str) -> dict[str, int]:
            _ = session_id
            return {'total': 0, 'unfinished': 0, 'in_progress': 0, 'paused': 0, 'terminal': 0, 'deletable': 0}

    class _RuntimeManager:
        def get(self, session_id: str):
            _ = session_id
            return None

        def remove(self, session_id: str):
            captured['removed_session'] = session_id
            return None

    async def _cancel_session_tasks(session_key: str) -> int:
        captured['cancelled_session'] = session_key
        return 0

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    monkeypatch.setattr(
        ceo_sessions,
        'get_agent',
        lambda: SimpleNamespace(
            sessions=manager,
            main_task_service=_TaskService(),
            cancel_session_tasks=_cancel_session_tasks,
        ),
    )
    monkeypatch.setattr(ceo_sessions, 'get_runtime_manager', lambda _agent: _RuntimeManager())
    monkeypatch.setattr(ceo_sessions, 'get_web_heartbeat_service', lambda _agent: None)

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)
    inflight_path = web_ceo_sessions.inflight_snapshot_path_for_session(target_id, create=False)
    return client, current, target_id, captured, inflight_path


def test_ceo_session_delete_check_accepts_inflight_only_session(tmp_path: Path, monkeypatch):
    client, _current, target_id, _captured, inflight_path = _build_inflight_only_ceo_session_delete_client(tmp_path, monkeypatch)

    response = client.get(f'/api/ceo/sessions/{target_id}/delete-check')

    assert response.status_code == 200
    payload = response.json()
    assert payload['session_id'] == target_id
    assert payload['can_delete'] is True
    assert payload['related_tasks']['total'] == 0
    assert inflight_path.exists()


def test_ceo_session_delete_accepts_inflight_only_session(tmp_path: Path, monkeypatch):
    client, current, target_id, captured, inflight_path = _build_inflight_only_ceo_session_delete_client(tmp_path, monkeypatch)

    response = client.delete(f'/api/ceo/sessions/{target_id}')

    assert response.status_code == 200
    payload = response.json()
    assert payload['deleted'] is True
    assert payload['session_id'] == target_id
    assert payload['active_session_id'] == current.key
    assert captured == {
        'removed_session': target_id,
        'cancelled_session': target_id,
    }
    assert not inflight_path.exists()


def test_ensure_runtime_session_restores_frontdoor_baseline_from_inflight_snapshot(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    from g3ku.runtime.api import ceo_sessions

    monkeypatch.setattr(web_ceo_sessions, 'workspace_path', lambda: tmp_path)
    monkeypatch.setattr(ceo_sessions, 'workspace_path', lambda: tmp_path)
    session = Session(key='web:ceo-inflight-restore', metadata={'title': 'Inflight Restore'})
    session_path = tmp_path / 'sessions' / 'web_ceo_inflight_restore.jsonl'
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')

    inflight_baseline = [
        {'role': 'system', 'content': 'SYSTEM'},
        {'role': 'user', 'content': 'restore from inflight'},
    ]
    web_ceo_sessions.write_inflight_turn_snapshot(
        session.key,
        {
            'status': 'running',
            'frontdoor_request_body_messages': list(inflight_baseline),
            'frontdoor_history_shrink_reason': 'stage_compaction',
        },
    )

    class _RuntimeManager:
        def get(self, _session_id: str):
            return None

        def get_or_create(self, **kwargs):
            return RuntimeAgentSession(
                SimpleNamespace(model='demo', reasoning_effort=None, multi_agent_runner=None, sessions=SimpleNamespace()),
                session_key=kwargs['session_key'],
                channel=kwargs['channel'],
                chat_id=kwargs['chat_id'],
                memory_channel=kwargs.get('memory_channel'),
                memory_chat_id=kwargs.get('memory_chat_id'),
            )

    runtime_session = ceo_sessions._ensure_runtime_session(_RuntimeManager(), session)

    assert runtime_session._frontdoor_request_body_messages == inflight_baseline
    assert runtime_session._frontdoor_history_shrink_reason == 'stage_compaction'


def test_recreate_runtime_session_accepts_completed_continuity_only_session(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    from g3ku.runtime.api import ceo_sessions

    monkeypatch.setattr(web_ceo_sessions, 'workspace_path', lambda: tmp_path)
    monkeypatch.setattr(ceo_sessions, 'workspace_path', lambda: tmp_path)
    session = Session(key='web:ceo-continuity-only', metadata={'title': 'Continuity Restore'})
    continuity_baseline = [
        {'role': 'system', 'content': 'SYSTEM'},
        {'role': 'user', 'content': 'restore from continuity'},
    ]
    web_ceo_sessions.write_completed_continuity_snapshot(
        session.key,
        {
            'frontdoor_request_body_messages': list(continuity_baseline),
            'frontdoor_history_shrink_reason': 'stage_compaction',
            'source_reason': 'actual_request_sync',
        },
    )

    class _RuntimeManager:
        def get(self, _session_id: str):
            return None

        def get_or_create(self, **kwargs):
            return RuntimeAgentSession(
                SimpleNamespace(model='demo', reasoning_effort=None, multi_agent_runner=None, sessions=SimpleNamespace()),
                session_key=kwargs['session_key'],
                channel=kwargs['channel'],
                chat_id=kwargs['chat_id'],
                memory_channel=kwargs.get('memory_channel'),
                memory_chat_id=kwargs.get('memory_chat_id'),
            )

    runtime_session = ceo_sessions._recreate_runtime_session(_RuntimeManager(), session)

    assert runtime_session is not None
    assert runtime_session._frontdoor_request_body_messages == continuity_baseline
    assert runtime_session._frontdoor_history_shrink_reason == 'stage_compaction'


def test_recreate_runtime_session_enriches_completed_continuity_only_restore_with_matching_actual_request_trace(
    tmp_path: Path,
    monkeypatch,
):
    _mock_ceo_catalog_config(monkeypatch)

    from g3ku.runtime.api import ceo_sessions

    monkeypatch.setattr(web_ceo_sessions, 'workspace_path', lambda: tmp_path)
    monkeypatch.setattr(ceo_sessions, 'workspace_path', lambda: tmp_path)
    session = Session(key='web:ceo-continuity-trace-enrichment', metadata={'title': 'Continuity Trace Enrichment'})
    continuity_baseline = [
        {'role': 'system', 'content': 'SYSTEM'},
        {'role': 'user', 'content': 'restore from continuity'},
    ]
    record = web_ceo_sessions.persist_frontdoor_actual_request(
        session.key,
        payload={
            'turn_id': 'turn-artifact',
            'request_messages': [
                {'role': 'system', 'content': 'SYSTEM'},
                {'role': 'user', 'content': 'restore from continuity'},
                {
                    'role': 'assistant',
                    'content': '## Runtime Tool Contract\nkind: frontdoor_runtime_tool_contract',
                },
            ],
            'prompt_cache_key_hash': 'family-artifact',
            'actual_request_hash': 'artifact-hash',
            'actual_request_message_count': 3,
            'actual_tool_schema_hash': 'tool-artifact',
            'provider_model': 'responses:gpt-test',
        },
    )
    web_ceo_sessions.write_completed_continuity_snapshot(
        session.key,
        {
            'frontdoor_request_body_messages': list(continuity_baseline),
            'frontdoor_history_shrink_reason': '',
            'frontdoor_actual_request_path': '',
            'frontdoor_actual_request_history': [],
            'visible_tool_ids': ['exec'],
            'visible_skill_ids': ['writing-plans'],
            'provider_tool_schema_names': ['exec'],
            'capability_snapshot_exposure_revision': 'exp:continuity',
            'source_reason': 'actual_request_sync',
        },
    )

    class _RuntimeManager:
        def get(self, _session_id: str):
            return None

        def get_or_create(self, **kwargs):
            return RuntimeAgentSession(
                SimpleNamespace(model='demo', reasoning_effort=None, multi_agent_runner=None, sessions=SimpleNamespace()),
                session_key=kwargs['session_key'],
                channel=kwargs['channel'],
                chat_id=kwargs['chat_id'],
                memory_channel=kwargs.get('memory_channel'),
                memory_chat_id=kwargs.get('memory_chat_id'),
            )

    runtime_session = ceo_sessions._recreate_runtime_session(_RuntimeManager(), session)

    assert runtime_session is not None
    assert runtime_session._frontdoor_request_body_messages == continuity_baseline
    assert runtime_session._frontdoor_restore_source == 'completed_continuity'
    assert runtime_session._frontdoor_actual_request_path == record['path']
    assert runtime_session._frontdoor_actual_request_history == [record]
    assert runtime_session._frontdoor_prompt_cache_key_hash == 'family-artifact'
    assert runtime_session._frontdoor_actual_request_hash == 'artifact-hash'
    assert runtime_session._frontdoor_actual_request_message_count == 3
    assert runtime_session._frontdoor_actual_tool_schema_hash == 'tool-artifact'


def _build_channel_ceo_session_delete_client(
    tmp_path: Path, monkeypatch, *, persist_channel_session: bool = False, running: bool = False
):
    _mock_ceo_catalog_config(monkeypatch)

    from g3ku.runtime.api import ceo_sessions

    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path], extra_keys: list[str]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)
            self._extra_keys = list(extra_keys)
            self.workspace = tmp_path

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def invalidate(self, key: str) -> None:
            self._sessions.pop(key, None)
            self._paths.pop(key, None)

        def list_sessions(self) -> list[dict[str, str]]:
            keys = list(self._sessions) + [key for key in self._extra_keys if key not in self._sessions]
            return [{'key': key} for key in keys]

    class _TaskService:
        async def startup(self) -> None:
            return None

        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return [
                SimpleNamespace(task_id='task:channel-done', title='Channel Done', status='success', is_paused=False),
                SimpleNamespace(task_id='task:channel-running', title='Channel Running', status='in_progress', is_paused=False),
            ]

        def get_session_task_counts(self, session_id: str) -> dict[str, int]:
            _ = session_id
            return {
                'total': 2,
                'unfinished': 1,
                'in_progress': 1,
                'paused': 0,
                'terminal': 1,
                'deletable': 1,
            }

        async def delete_task_records_for_session(self, session_id: str) -> int:
            captured['deleted_task_session'] = session_id
            return 2

    class _RuntimeManager:
        def get(self, session_id: str):
            _ = session_id
            if not running:
                return None
            return SimpleNamespace(state=SimpleNamespace(is_running=True, status='running'))

        def remove(self, session_id: str):
            captured['removed_session'] = session_id
            return None

    class _Heartbeat:
        def clear_session(self, session_id: str) -> None:
            captured['heartbeat_cleared'] = session_id

    async def _cancel_session_tasks(session_key: str) -> int:
        captured['cancelled_session'] = session_key
        return 0

    current = Session(key='web:ceo-channel-clear-fallback', metadata={'title': 'Fallback Local'})
    current_path = tmp_path / 'sessions' / 'web_ceo_channel_clear_fallback.jsonl'
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    channel_id = 'china:qqbot:default:dm:user-42'
    channel_session = Session(
        key=channel_id,
        metadata={'title': 'QQ Channel'},
        messages=[
            {'role': 'user', 'content': 'old channel question'},
            {'role': 'assistant', 'content': 'old channel answer'},
        ],
    )
    channel_path = tmp_path / 'sessions' / 'china_qqbot_default_dm_user-42.jsonl'
    if persist_channel_session:
        channel_path.write_text(
            '\n'.join(
                [
                    json.dumps(
                        {
                            '_type': 'metadata',
                            'key': channel_id,
                            'created_at': datetime.now().isoformat(),
                            'updated_at': datetime.now().isoformat(),
                            'metadata': channel_session.metadata,
                            'last_user_turn_at': None,
                            'commit_turn_counter': 0,
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(channel_session.messages[0], ensure_ascii=False),
                    json.dumps(channel_session.messages[1], ensure_ascii=False),
                ]
            )
            + '\n',
            encoding='utf-8',
        )
        sessions = [current, channel_session]
        paths = {current.key: current_path, channel_id: channel_path}
    else:
        sessions = [current]
        paths = {current.key: current_path, channel_id: channel_path}
    manager = _SessionManager(sessions, paths, [channel_id])
    captured: dict[str, str] = {}

    monkeypatch.setattr(web_ceo_sessions, 'workspace_path', lambda: tmp_path)
    monkeypatch.setattr(ceo_sessions, 'workspace_path', lambda: tmp_path)
    monkeypatch.setattr(
        ceo_sessions,
        '_build_catalog',
        lambda _session_manager, _runtime_manager, *, active_session_id: {
            'items': [{'session_id': current.key, 'title': 'Fallback Local', 'session_family': 'local'}],
            'channel_groups': [{
                'channel_id': 'qqbot',
                'label': 'QQ Bot',
                'items': [{
                    'session_id': channel_id,
                    'title': 'QQ Channel',
                    'session_family': 'channel',
                    'session_origin': 'china',
                    'channel_id': 'qqbot',
                    'is_readonly': True,
                }],
            }],
            'active_session_family': 'channel' if active_session_id == channel_id else 'local',
        },
    )

    web_ceo_sessions.write_inflight_turn_snapshot(
        channel_id,
        {
            'status': 'running',
            'started_at': datetime.now().isoformat(),
            'user_message': {'role': 'user', 'content': 'clear this channel session'},
        },
    )
    web_ceo_sessions.write_paused_execution_context(
        channel_id,
        {
            'status': 'paused',
            'started_at': datetime.now().isoformat(),
            'interrupts': [],
        },
    )
    upload_dir = web_ceo_sessions.upload_dir_for_session(channel_id)
    (upload_dir / 'artifact.txt').write_text('channel artifact', encoding='utf-8')

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    monkeypatch.setattr(
        ceo_sessions,
        'get_agent',
        lambda: SimpleNamespace(
            sessions=manager,
            main_task_service=_TaskService(),
            cancel_session_tasks=_cancel_session_tasks,
        ),
    )
    monkeypatch.setattr(ceo_sessions, 'get_runtime_manager', lambda _agent: _RuntimeManager())
    monkeypatch.setattr(ceo_sessions, 'get_web_heartbeat_service', lambda _agent: _Heartbeat())

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(channel_id)
    client = TestClient(app)
    inflight_path = web_ceo_sessions.inflight_snapshot_path_for_session(channel_id, create=False)
    paused_path = web_ceo_sessions.paused_execution_context_path_for_session(channel_id, create=False)
    return SimpleNamespace(
        client=client,
        current=current,
        channel_id=channel_id,
        captured=captured,
        inflight_path=inflight_path,
        paused_path=paused_path,
        upload_dir=upload_dir,
        session_manager=manager,
        channel_path=channel_path,
    )


def test_channel_ceo_session_delete_check_returns_clear_payload(tmp_path: Path, monkeypatch):
    state = _build_channel_ceo_session_delete_client(tmp_path, monkeypatch)

    response = state.client.get(f'/api/ceo/sessions/{state.channel_id}/delete-check')

    assert response.status_code == 200
    payload = response.json()
    assert payload['session_id'] == state.channel_id
    assert payload['can_delete'] is True
    assert payload['related_tasks']['deletable'] == 1
    assert [item['task_id'] for item in payload['usage']['completed_tasks']] == ['task:channel-done']
    assert [item['task_id'] for item in payload['usage']['in_progress_tasks']] == ['task:channel-running']
    assert state.inflight_path.exists()
    assert state.paused_path.exists()
    assert state.upload_dir.exists()


def test_channel_ceo_session_delete_clears_context_without_deleting_channel_entry(tmp_path: Path, monkeypatch):
    state = _build_channel_ceo_session_delete_client(tmp_path, monkeypatch)

    response = state.client.request(
        'DELETE',
        f'/api/ceo/sessions/{state.channel_id}',
        json={'delete_task_records': True},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['deleted'] is False
    assert payload['cleared'] is True
    assert payload['session_id'] == state.channel_id
    assert payload['deleted_task_count'] == 2
    assert payload['active_session_id'] == state.channel_id
    channel_items = payload['channel_groups'][0]['items']
    assert [item['session_id'] for item in channel_items] == [state.channel_id]
    assert state.captured == {
        'heartbeat_cleared': state.channel_id,
        'deleted_task_session': state.channel_id,
        'removed_session': state.channel_id,
        'cancelled_session': state.channel_id,
    }
    assert not state.inflight_path.exists()
    assert not state.paused_path.exists()
    assert not state.upload_dir.exists()


def test_channel_ceo_session_delete_removes_persisted_transcript_and_cached_session(tmp_path: Path, monkeypatch):
    state = _build_channel_ceo_session_delete_client(tmp_path, monkeypatch, persist_channel_session=True)

    assert state.channel_path.exists()
    assert state.channel_id in state.session_manager._sessions

    response = state.client.request(
        'DELETE',
        f'/api/ceo/sessions/{state.channel_id}',
        json={'delete_task_records': False},
    )

    assert response.status_code == 200
    assert not state.channel_path.exists()
    assert state.channel_id not in state.session_manager._sessions


def test_ceo_session_bulk_delete_check_aggregates_related_task_ids(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    from g3ku.runtime.api import ceo_sessions

    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    class _TaskService:
        async def startup(self) -> None:
            return None

        def list_tasks_for_session(self, session_id: str):
            if session_id == 'web:ceo-bulk-a':
                return [
                    SimpleNamespace(task_id='task:done-1', title='Done 1', status='success', is_paused=False),
                    SimpleNamespace(task_id='task:busy-1', title='Busy 1', status='in_progress', is_paused=False),
                ]
            if session_id == 'web:ceo-bulk-b':
                return [
                    SimpleNamespace(task_id='task:done-1', title='Done 1', status='success', is_paused=False),
                    SimpleNamespace(task_id='task:paused-2', title='Paused 2', status='in_progress', is_paused=True),
                ]
            return []

        def get_session_task_counts(self, session_id: str) -> dict[str, int]:
            if session_id == 'web:ceo-bulk-a':
                return {'total': 2, 'unfinished': 1, 'in_progress': 1, 'paused': 0, 'terminal': 1, 'deletable': 1}
            if session_id == 'web:ceo-bulk-b':
                return {'total': 2, 'unfinished': 0, 'in_progress': 0, 'paused': 1, 'terminal': 1, 'deletable': 2}
            return {'total': 0, 'unfinished': 0, 'in_progress': 0, 'paused': 0, 'terminal': 0, 'deletable': 0}

    current = Session(key='web:ceo-bulk-current', metadata={'title': 'Current'})
    first = Session(key='web:ceo-bulk-a', metadata={'title': 'Bulk A'})
    second = Session(key='web:ceo-bulk-b', metadata={'title': 'Bulk B'})
    base_dir = tmp_path / 'sessions'
    base_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    for session in (current, first, second):
        path = base_dir / f"{session.key.replace(':', '_')}.jsonl"
        path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
        paths[session.key] = path
    manager = _SessionManager([current, first, second], paths)

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    monkeypatch.setattr(ceo_sessions, 'get_agent', lambda: SimpleNamespace(sessions=manager, main_task_service=_TaskService()))
    monkeypatch.setattr(ceo_sessions, 'get_runtime_manager', lambda _agent: SimpleNamespace(get=lambda _session_id: None))
    monkeypatch.setattr(ceo_sessions, 'workspace_path', lambda: tmp_path)

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    response = client.post(
        '/api/ceo/sessions/delete-check',
        json={'session_ids': [first.key, second.key]},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['session_ids'] == [first.key, second.key]
    assert payload['related_tasks']['total'] == 3
    assert payload['related_tasks']['deletable'] == 2
    assert [item['task_id'] for item in payload['usage']['completed_tasks']] == ['task:done-1']
    assert [item['task_id'] for item in payload['usage']['paused_tasks']] == ['task:paused-2']
    assert [item['task_id'] for item in payload['usage']['in_progress_tasks']] == ['task:busy-1']


def test_ceo_session_bulk_delete_executes_selected_sessions_in_one_request(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    from g3ku.runtime.api import ceo_sessions

    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def invalidate(self, key: str) -> None:
            self._sessions.pop(key, None)
            self._paths.pop(key, None)

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    class _TaskService:
        async def startup(self) -> None:
            return None

        async def delete_task_records_for_session(self, session_id: str) -> int:
            return {'web:ceo-bulk-a': 1, 'web:ceo-bulk-b': 2}.get(session_id, 0)

        def list_tasks_for_session(self, session_id: str):
            _ = session_id
            return []

        def get_session_task_counts(self, session_id: str) -> dict[str, int]:
            _ = session_id
            return {'total': 0, 'unfinished': 0, 'in_progress': 0, 'paused': 0, 'terminal': 0, 'deletable': 0}

    current = Session(key='web:ceo-bulk-current', metadata={'title': 'Current'})
    first = Session(key='web:ceo-bulk-a', metadata={'title': 'Bulk A'})
    second = Session(key='web:ceo-bulk-b', metadata={'title': 'Bulk B'})
    base_dir = tmp_path / 'sessions'
    base_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    for session in (current, first, second):
        path = base_dir / f"{session.key.replace(':', '_')}.jsonl"
        path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
        paths[session.key] = path
    manager = _SessionManager([current, first, second], paths)
    captured: dict[str, object] = {'removed': [], 'cancelled': []}

    class _RuntimeManager:
        def get(self, session_id: str):
            _ = session_id
            return None

        def remove(self, session_id: str):
            captured['removed'].append(session_id)
            return None

    async def _cancel_session_tasks(session_key: str) -> int:
        captured['cancelled'].append(session_key)
        return 0

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    monkeypatch.setattr(
        ceo_sessions,
        'get_agent',
        lambda: SimpleNamespace(
            sessions=manager,
            main_task_service=_TaskService(),
            cancel_session_tasks=_cancel_session_tasks,
        ),
    )
    monkeypatch.setattr(ceo_sessions, 'get_runtime_manager', lambda _agent: _RuntimeManager())
    monkeypatch.setattr(ceo_sessions, 'get_web_heartbeat_service', lambda _agent: None)
    monkeypatch.setattr(ceo_sessions, 'workspace_path', lambda: tmp_path)

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    response = client.post(
        '/api/ceo/sessions/bulk-delete',
        json={'session_ids': [first.key, second.key], 'delete_task_records': True},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['deleted_count'] == 2
    assert payload['failed_count'] == 0
    assert [item['session_id'] for item in payload['results']] == [first.key, second.key]
    assert [item['deleted_task_count'] for item in payload['results']] == [1, 2]
    assert captured == {
        'removed': [first.key, second.key],
        'cancelled': [first.key, second.key],
    }


@pytest.mark.asyncio
async def test_ceo_session_delete_with_task_record_cleanup_deletes_task_disk_footprint(tmp_path: Path, monkeypatch):
    _mock_ceo_catalog_config(monkeypatch)

    from g3ku.runtime.api import ceo_sessions

    class _SessionManager:
        def __init__(self, sessions: list[Session], paths: dict[str, Path]):
            self._sessions = {session.key: session for session in sessions}
            self._paths = dict(paths)

        def get_path(self, key: str) -> Path:
            return self._paths[key]

        def get_or_create(self, key: str):
            return self._sessions[key]

        def save(self, session) -> None:
            self._sessions[session.key] = session

        def invalidate(self, key: str) -> None:
            self._sessions.pop(key, None)
            self._paths.pop(key, None)

        def list_sessions(self) -> list[dict[str, str]]:
            return [{'key': key} for key in self._sessions]

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode='web',
    )
    current = Session(key='web:ceo-delete-cascade', metadata={'title': 'Delete Cascade'})
    other = Session(key='web:ceo-keep-after-cascade', metadata={'title': 'Keep After Cascade'})
    current_path = tmp_path / 'sessions' / 'web_ceo_delete_cascade.jsonl'
    other_path = tmp_path / 'sessions' / 'web_ceo_keep_after_cascade.jsonl'
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    other_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')
    manager = _SessionManager(
        [current, other],
        {
            current.key: current_path,
            other.key: other_path,
        },
    )
    captured: dict[str, object] = {}

    service.store.upsert_worker_status(
        worker_id='worker:test',
        role='task_worker',
        status='running',
        updated_at=now_iso(),
        payload={'execution_mode': 'worker', 'active_task_count': 0},
    )
    record = await service.create_task('delete cascade task', session_id=current.key)
    task_file_dir = service.file_store.task_dir(record.task_id)
    artifact_dir = Path(service.artifact_store._task_dir(record.task_id))
    task_temp_dir = service._task_temp_dir(record.task_id)
    event_dir = Path(service.store._event_history_dir) / service._safe_task_dir_name(record.task_id)
    task_file_dir.joinpath('node.json').write_text('A', encoding='utf-8')
    artifact_dir.mkdir(parents=True, exist_ok=True)
    artifact_dir.joinpath('artifact.txt').write_text('B', encoding='utf-8')
    task_temp_dir.joinpath('temp.txt').write_text('C', encoding='utf-8')
    event_dir.mkdir(parents=True, exist_ok=True)
    event_dir.joinpath('1.json').write_text('D', encoding='utf-8')

    class _RuntimeManager:
        def get(self, session_id: str):
            _ = session_id
            return None

        def remove(self, session_id: str):
            captured['removed_session'] = session_id
            return None

    async def _cancel_session_tasks(session_key: str) -> int:
        captured['cancelled_session'] = session_key
        return 0

    app = FastAPI()
    app.include_router(ceo_sessions.router, prefix='/api')
    monkeypatch.setattr(
        ceo_sessions,
        'get_agent',
        lambda: SimpleNamespace(
            sessions=manager,
            main_task_service=service,
            cancel_session_tasks=_cancel_session_tasks,
        ),
    )
    monkeypatch.setattr(ceo_sessions, 'get_runtime_manager', lambda _agent: _RuntimeManager())
    monkeypatch.setattr(ceo_sessions, 'get_web_heartbeat_service', lambda _agent: None)
    monkeypatch.setattr(ceo_sessions, 'workspace_path', lambda: tmp_path)

    ceo_sessions.WebCeoStateStore(tmp_path).set_active_session_id(current.key)
    client = TestClient(app)

    async def _ack_pause_drain(task_id, **kwargs):
        # 测试环境无真实 worker：模拟 worker 立即消费完暂停命令，
        # 满足删除前排空等待的生产语义（守卫本身由 drain 专项用例覆盖）。
        for item in service.store.list_unfinished_task_commands(command_type='pause_task'):
            service.store.finish_task_command(
                str(item.get('command_id') or ''), finished_at=now_iso(), success=True
            )
        return True

    service._await_task_pause_drain = _ack_pause_drain

    try:
        response = client.request(
            'DELETE',
            f'/api/ceo/sessions/{current.key}',
            json={'delete_task_records': True},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload['deleted'] is True
        assert payload['deleted_task_count'] == 1
        assert captured == {
            'removed_session': current.key,
            'cancelled_session': current.key,
        }
        assert service.get_task(record.task_id) is None
        assert not task_file_dir.exists()
        assert not artifact_dir.exists()
        assert not task_temp_dir.exists()
        assert not event_dir.exists()
    finally:
        await service.close()


def test_task_rest_endpoint_normalizes_short_task_id():
    captured: dict[str, str] = {}

    class _StubService:
        async def startup(self) -> None:
            return None

        def normalize_task_id(self, task_id: str) -> str:
            captured['normalized_from'] = task_id
            return f'task:{task_id}'

        def get_task_detail_payload(self, task_id: str, *, mark_read: bool = False):
            captured['detail_task_id'] = task_id
            return {'task': {'task_id': task_id}, 'summary': {'task_id': task_id}}

    from main.api import rest as task_rest

    app = FastAPI()
    app.include_router(task_rest.router, prefix='/api')
    task_rest.get_agent = lambda: SimpleNamespace(main_task_service=_StubService())

    client = TestClient(app)
    response = client.get('/api/tasks/demo')

    assert response.status_code == 200
    assert captured == {'normalized_from': 'demo', 'detail_task_id': 'task:demo'}
    assert response.json()['task']['task_id'] == 'task:demo'


def test_task_bulk_delete_rest_endpoint_normalizes_each_task_id():
    captured: dict[str, object] = {}

    class _StubService:
        async def startup(self) -> None:
            return None

        def normalize_task_id(self, task_id: str) -> str:
            return f'task:{task_id}' if ':' not in str(task_id or '') else str(task_id or '')

        async def bulk_delete_tasks(self, task_ids: list[str]):
            captured['task_ids'] = list(task_ids)
            return {
                'items': [
                    {'task_id': task_id, 'result': 'deleted'}
                    for task_id in list(task_ids)
                ],
            }

    from main.api import rest as task_rest

    app = FastAPI()
    app.include_router(task_rest.router, prefix='/api')
    task_rest.get_agent = lambda: SimpleNamespace(main_task_service=_StubService())

    client = TestClient(app)
    response = client.post('/api/tasks/bulk-delete', json={'task_ids': ['demo', 'task:done']})

    assert response.status_code == 200
    payload = response.json()
    assert captured['task_ids'] == ['task:demo', 'task:done']
    assert [item['task_id'] for item in payload['items']] == ['task:demo', 'task:done']
    assert [item['result'] for item in payload['items']] == ['deleted', 'deleted']


def test_task_retry_rest_endpoint_is_removed():
    from main.api import rest as task_rest

    app = FastAPI()
    app.include_router(task_rest.router, prefix='/api')

    client = TestClient(app)
    response = client.post('/api/tasks/demo/retry')

    assert response.status_code == 404


def test_task_retry_rest_endpoint_returns_conflict_for_non_failed_task():
    class _StubService:
        def normalize_task_id(self, task_id: str) -> str:
            return f'task:{task_id}'

        async def retry_task(self, task_id: str):
            _ = task_id
            raise ValueError('task_not_failed')

    from main.api import rest as task_rest

    app = FastAPI()
    app.include_router(task_rest.router, prefix='/api')
    task_rest.get_agent = lambda: SimpleNamespace(main_task_service=_StubService())

    client = TestClient(app)
    response = client.post('/api/tasks/demo/retry')

    assert response.status_code == 404


def test_task_retry_rest_endpoint_returns_conflict_for_non_retryable_task():
    class _StubService:
        def normalize_task_id(self, task_id: str) -> str:
            return f'task:{task_id}'

        async def retry_task(self, task_id: str):
            _ = task_id
            raise ValueError('task_not_retryable')

    from main.api import rest as task_rest

    app = FastAPI()
    app.include_router(task_rest.router, prefix='/api')
    task_rest.get_agent = lambda: SimpleNamespace(main_task_service=_StubService())

    client = TestClient(app)
    response = client.post('/api/tasks/demo/retry')

    assert response.status_code == 404


def test_task_continue_evaluate_rest_endpoint_is_removed():
    from main.api import rest as task_rest

    app = FastAPI()
    app.include_router(task_rest.router, prefix='/api')

    client = TestClient(app)
    response = client.post('/api/tasks/demo/continue-evaluate')

    assert response.status_code == 404


def test_task_continue_rest_endpoint_is_removed():
    from main.api import rest as task_rest

    app = FastAPI()
    app.include_router(task_rest.router, prefix='/api')

    client = TestClient(app)
    response = client.post(
        '/api/tasks/demo/continue',
        json={
            'mode': 'retry_in_place',
            'continuation_instruction': 'retry safely in place',
            'reason': 'manual_retry',
        },
    )

    assert response.status_code == 404


def test_load_config_rejects_legacy_tools_config(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / '.g3ku').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools' / 'memory_runtime').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools' / 'memory_runtime' / 'resource.yaml').write_text(
        'schema_version: 1\nkind: tool\nname: memory_runtime\nsettings:\n  enabled: false\n',
        encoding='utf-8',
    )
    (workspace / '.g3ku' / 'config.json').write_text(
        json.dumps({
            'agents': {'defaults': {'workspace': '.', 'runtime': 'langgraph', 'maxTokens': 1, 'temperature': 0.1, 'maxToolIterations': 1, 'memoryWindow': 1, 'reasoningEffort': 'low'}, 'roleIterations': {'ceo': 40, 'execution': 16, 'inspection': 16}, 'roleConcurrency': {'ceo': None, 'execution': None, 'inspection': None}, 'multiAgent': {'orchestratorModelKey': None}},
            'models': {'catalog': [{'key': 'm', 'providerModel': 'openai:gpt-4.1', 'apiKey': '', 'apiBase': None, 'extraHeaders': None, 'enabled': True, 'maxTokens': 1, 'temperature': 0.1, 'reasoningEffort': 'low', 'retryOn': [], 'description': ''}], 'roles': {'ceo': ['m'], 'execution': ['m'], 'inspection': ['m']}},
            'providers': {},
            'web': {'host': '127.0.0.1', 'port': 1},
            'tools': {'exec': {'timeout': 10}},
            'resources': {'enabled': True, 'skillsDir': 'skills', 'toolsDir': 'tools', 'manifestName': 'resource.yaml', 'reload': {'enabled': True, 'pollIntervalMs': 1000, 'debounceMs': 400, 'lazyReloadOnAccess': True, 'keepLastGoodVersion': True}, 'locks': {'lockDir': '.g3ku/resource-locks', 'logicalDeleteGuard': True, 'windowsFsLock': True}, 'statePath': '.g3ku/resources.state.json'},
            'mainRuntime': {'enabled': True, 'storePath': '.g3ku/main-runtime/runtime.sqlite3', 'filesBaseDir': '.g3ku/main-runtime/tasks', 'artifactDir': '.g3ku/main-runtime/artifacts', 'governanceStorePath': '.g3ku/main-runtime/governance.sqlite3', 'defaultMaxDepth': 1, 'hardMaxDepth': 4, 'nodeDispatchConcurrency': {'execution': 8, 'inspection': 4}},
        }),
        encoding='utf-8',
    )

    monkeypatch.chdir(workspace)

    from g3ku.config.loader import load_config

    with pytest.raises(ValueError, match='config.tools has been removed'):
        load_config()


def test_admin_memory_routes_resolve_the_global_domain_key(monkeypatch):
    """`domain=global` 是「查看记忆」的默认域：它必须解析到全局 manager，而不是当成作用域键 404。"""

    class _StubMemoryManager:
        def list_current_memories(self):
            return [{'memory_id': 'm1'}]

        def list_consolidation_categories(self):
            return []

        def load_note(self, ref):
            return 'note body'

    monkeypatch.setattr(admin_rest, '_runtime_memory_manager', lambda scope='': _StubMemoryManager())
    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    assert client.get('/api/memory/current?domain=global').status_code == 200
    assert client.get('/api/memory/index-notes?domain=global').status_code == 200
    assert client.get('/api/memory/notes/note_a?domain=global').status_code == 200

    # 未知域键仍然 404，不静默回落到全局。
    router = SimpleNamespace(manager_for_domain=lambda key, read_only=False: None)
    monkeypatch.setattr(
        admin_rest,
        'get_agent',
        lambda: SimpleNamespace(memory_scope_router=router),
    )
    with pytest.raises(HTTPException) as raised:
        admin_rest._runtime_memory_manager_for_domain('task:missing')
    assert raised.value.status_code == 404


def test_admin_memory_queue_and_processed_endpoints_return_paged_payloads(monkeypatch):
    class _StubMemoryManager:
        async def list_queue_page(self, *, limit: int, offset: int):
            assert limit == 2
            assert offset == 1
            return {
                'items': [
                    {
                        'request_id': 'write_2',
                        'op': 'write',
                        'status': 'processing',
                        'created_at': '2026-04-17T10:00:00+08:00',
                        'processing_started_at': '2026-04-17T10:00:02+08:00',
                        'last_error_text': '',
                    }
                ],
                'total': 3,
                'has_more': False,
            }

        async def list_processed_page(self, *, limit: int, offset: int):
            assert limit == 2
            assert offset == 1
            return {
                'items': [
                    {
                        'batch_id': 'batch_1',
                        'op': 'write',
                        'processed_at': '2026-04-17T10:00:10+08:00',
                        'usage': {
                            'input_tokens': 8,
                            'output_tokens': 3,
                            'cache_read_tokens': 2,
                        },
                    }
                ],
                'total': 4,
                'has_more': True,
            }

    monkeypatch.setattr(admin_rest, '_runtime_memory_manager', lambda scope='': _StubMemoryManager())
    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    queue_response = client.get('/api/memory/queue?limit=2&offset=1')
    processed_response = client.get('/api/memory/processed?limit=2&offset=1')

    assert queue_response.status_code == 200
    assert queue_response.json() == {
        'ok': True,
        'items': [
            {
                'request_id': 'write_2',
                'op': 'write',
                'status': 'processing',
                'created_at': '2026-04-17T10:00:00+08:00',
                'processing_started_at': '2026-04-17T10:00:02+08:00',
                'last_error_text': '',
            }
        ],
        'total': 3,
        'has_more': False,
    }

    assert processed_response.status_code == 200
    assert processed_response.json() == {
        'ok': True,
        'items': [
            {
                'batch_id': 'batch_1',
                'op': 'write',
                'processed_at': '2026-04-17T10:00:10+08:00',
                'usage': {
                    'input_tokens': 8,
                    'output_tokens': 3,
                    'cache_read_tokens': 2,
                },
            }
        ],
        'total': 4,
        'has_more': True,
    }


def test_memory_admin_mutations_are_disabled_without_feature_flag(monkeypatch):
    class _StubMemoryManager:
        pass

    monkeypatch.delenv('G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS', raising=False)
    monkeypatch.setattr(admin_rest, '_runtime_memory_manager', lambda scope='': _StubMemoryManager())

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.post('/api/memory/admin/retry-head', json={'reason': 'manual'})

    assert response.status_code == 403
    assert response.json() == {
        'detail': {
            'code': 'memory_admin_mutation_disabled',
            'message': 'memory admin mutations are disabled',
        }
    }


def test_memory_admin_mutation_retry_head_writes_audit_record(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    (workspace / 'memory').mkdir(parents=True, exist_ok=True)

    class _StubMemoryManager:
        def __init__(self):
            self.workspace = workspace
            self._rows = [
                {
                    'request_id': 'write_1',
                    'op': 'write',
                    'status': 'processing',
                    'retry_after': '2026-04-17T22:00:00+08:00',
                    'last_error_text': 'temporary error',
                }
            ]

        def _read_queue_requests(self):
            return [dict(item) for item in self._rows]

        def _write_queue_requests(self, rows):
            self._rows = [dict(item) for item in rows]

    manager = _StubMemoryManager()
    monkeypatch.setenv('G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS', '1')
    monkeypatch.setattr(admin_rest, '_runtime_memory_manager', lambda scope='': manager)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.post(
        '/api/memory/admin/retry-head',
        json={'reason': 'manual_retry'},
        headers={'x-request-id': 'req-memory-admin-1'},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['request_id'] == 'write_1'
    assert payload['item']['retry_after_cleared'] is True
    assert manager._rows[0]['retry_after'] == ''

    audit_file = workspace / 'memory' / 'admin_audit.jsonl'
    assert audit_file.exists() is True
    lines = [line for line in audit_file.read_text(encoding='utf-8').splitlines() if line.strip()]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record['action'] == 'retry_head'
    assert record['reason'] == 'manual_retry'
    assert record['request_id'] == 'req-memory-admin-1'
    assert record['queue_head_request_id'] == 'write_1'
    assert record['result'] == 'ok'


def test_memory_admin_mutation_retry_head_rolls_back_when_audit_write_fails(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    (workspace / 'memory').mkdir(parents=True, exist_ok=True)

    class _StubMemoryManager:
        def __init__(self):
            import threading

            self.workspace = workspace
            self._io_lock = threading.RLock()
            self._rows = [
                {
                    'request_id': 'write_1',
                    'op': 'write',
                    'status': 'processing',
                    'retry_after': '2026-04-17T22:00:00+08:00',
                    'last_error_text': 'temporary error',
                }
            ]

        def _read_queue_requests(self):
            return [dict(item) for item in self._rows]

        def _write_queue_requests(self, rows):
            self._rows = [dict(item) for item in rows]

    manager = _StubMemoryManager()
    monkeypatch.setenv('G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS', '1')
    monkeypatch.setattr(admin_rest, '_runtime_memory_manager', lambda scope='': manager)

    def _raise_audit_error(*args, **kwargs):
        raise OSError('disk full')

    monkeypatch.setattr(admin_rest, '_append_memory_admin_audit_event', _raise_audit_error)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.post(
        '/api/memory/admin/retry-head',
        json={'reason': 'manual_retry'},
        headers={'x-request-id': 'req-memory-admin-rollback'},
    )

    assert response.status_code == 503
    assert response.json() == {
        'detail': {
            'code': 'memory_admin_audit_failed',
            'message': 'memory admin audit write failed',
        }
    }
    assert manager._rows[0]['retry_after'] == '2026-04-17T22:00:00+08:00'


def _write_runtime_config(workspace: Path) -> None:
    (workspace / '.g3ku').mkdir(parents=True, exist_ok=True)
    (workspace / '.g3ku' / 'config.json').write_text(
        json.dumps({
            'agents': {'defaults': {'workspace': '.', 'runtime': 'langgraph', 'maxTokens': 1, 'temperature': 0.1, 'maxToolIterations': 1, 'memoryWindow': 1, 'reasoningEffort': 'low'}, 'roleIterations': {'ceo': 40, 'execution': 16, 'inspection': 16}, 'multiAgent': {'orchestratorModelKey': None}},
            'models': {'catalog': [{'key': 'm', 'providerModel': 'openai:gpt-4.1', 'apiKey': 'demo-key', 'apiBase': None, 'extraHeaders': None, 'enabled': True, 'maxTokens': 1, 'temperature': 0.1, 'reasoningEffort': 'low', 'retryOn': [], 'description': '', 'contextWindowTokens': 128000}], 'roles': {'ceo': ['m'], 'execution': ['m'], 'inspection': ['m']}},
            'providers': {'openai': {'apiKey': '', 'apiBase': None, 'extraHeaders': None}},
            'web': {'host': '127.0.0.1', 'port': 1},
            'toolSecrets': {},
            'resources': {'enabled': True, 'skillsDir': 'skills', 'toolsDir': 'tools', 'manifestName': 'resource.yaml', 'reload': {'enabled': True, 'pollIntervalMs': 1000, 'debounceMs': 400, 'lazyReloadOnAccess': True, 'keepLastGoodVersion': True}, 'locks': {'lockDir': '.g3ku/resource-locks', 'logicalDeleteGuard': True, 'windowsFsLock': True}, 'statePath': '.g3ku/resources.state.json'},
            'mainRuntime': {'enabled': True, 'storePath': '.g3ku/main-runtime/runtime.sqlite3', 'filesBaseDir': '.g3ku/main-runtime/tasks', 'artifactDir': '.g3ku/main-runtime/artifacts', 'governanceStorePath': '.g3ku/main-runtime/governance.sqlite3', 'defaultMaxDepth': 1, 'hardMaxDepth': 4, 'nodeDispatchConcurrency': {'execution': 8, 'inspection': 4}},
        }),
        encoding='utf-8',
    )


def test_models_endpoint_returns_role_iterations(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.get('/api/models')

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['role_iterations'] == {'ceo': 40, 'execution': 16, 'inspection': 16, 'memory': None}
    assert payload['role_concurrency'] == {'ceo': None, 'execution': None, 'inspection': None, 'memory': 1}
    assert payload['items'][0]['context_window_tokens'] == 128000
    assert payload['items'][0]['image_multimodal_enabled'] is False


def test_model_role_endpoint_is_not_captured_by_generic_model_update(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        return True

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/models/roles/ceo', json={'modelKeys': ['m']})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['scope'] == 'ceo'
    assert payload['roles']['model_keys'] == ['m']
    assert payload['all_roles']['ceo'] == ['m']

def test_model_retry_count_update_persists_and_refreshes_runtime(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    captured: dict[str, object] = {}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/models/m', json={'retryCount': 3})

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['retry_count'] == 3
    assert captured == {'force': True, 'reason': 'admin_model_update'}

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['models']['catalog'][0]['retryCount'] == 3


def test_model_context_window_update_persists_and_reads_back(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    captured: dict[str, object] = {}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)
    monkeypatch.setattr(
        model_manager.ModelManager.load().facade.config_service,
        'probe_draft',
        lambda draft: SimpleNamespace(success=True, status=ProbeStatus.SUCCESS, message='ok'),
    )

    original_load = model_manager.ModelManager.load

    def _patched_load():
        manager = original_load()
        monkeypatch.setattr(
            manager.facade.config_service,
            'probe_draft',
            lambda draft: SimpleNamespace(success=True, status=ProbeStatus.SUCCESS, message='ok'),
        )
        return manager

    monkeypatch.setattr(model_manager.ModelManager, 'load', staticmethod(_patched_load))

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/models/m', json={'contextWindowTokens': 196000})

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['context_window_tokens'] == 196000
    assert captured == {'force': True, 'reason': 'admin_model_update'}

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['models']['catalog'][0]['contextWindowTokens'] == 196000


def test_model_image_multimodal_update_persists_and_reads_back(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    captured: dict[str, object] = {}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)
    monkeypatch.setattr(
        model_manager.ModelManager.load().facade.config_service,
        'probe_draft',
        lambda draft: SimpleNamespace(success=True, status=ProbeStatus.SUCCESS, message='ok'),
    )

    original_load = model_manager.ModelManager.load

    def _patched_load():
        manager = original_load()
        monkeypatch.setattr(
            manager.facade.config_service,
            'probe_draft',
            lambda draft: SimpleNamespace(success=True, status=ProbeStatus.SUCCESS, message='ok'),
        )
        return manager

    monkeypatch.setattr(model_manager.ModelManager, 'load', staticmethod(_patched_load))

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/models/m', json={'imageMultimodalEnabled': True})

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['image_multimodal_enabled'] is True
    assert captured == {'force': True, 'reason': 'admin_model_update'}

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['models']['catalog'][0]['imageMultimodalEnabled'] is True


def test_model_update_returns_503_when_worker_runtime_refresh_ack_fails(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        _ = force, reason
        return True

    class _StubService:
        execution_mode = 'web'

        def is_worker_online(self, **kwargs) -> bool:
            _ = kwargs
            return True

        async def request_worker_runtime_refresh(self, *, reason: str):
            raise TimeoutError(f'{reason}:worker_runtime_refresh_timeout')

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)
    monkeypatch.setattr(admin_rest, '_service', lambda: _StubService())

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/models/m', json={'retryCount': 4})

    assert response.status_code == 503
    detail = response.json()['detail']
    assert detail['code'] == 'worker_runtime_refresh_failed'
    assert detail['saved'] is True
    assert detail['web_refreshed'] is True
    assert detail['worker_refresh_acked'] is False

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['models']['catalog'][0]['retryCount'] == 4


def test_llm_config_update_refreshes_runtime(monkeypatch):
    captured: dict[str, object] = {}

    class _StubFacade:
        def update_config_record(self, config_id: str, payload: dict):
            captured['config_id'] = config_id
            captured['payload'] = dict(payload)
            return {'config_id': config_id, 'provider_id': 'responses'}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest.ModelManager, 'load_facade', classmethod(lambda cls: _StubFacade()))
    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/llm/configs/cfg-1', json={'default_model': 'gpt-5.2'})

    assert response.status_code == 200
    assert response.json()['item']['config_id'] == 'cfg-1'
    assert captured['config_id'] == 'cfg-1'
    assert captured['payload'] == {'default_model': 'gpt-5.2'}
    assert captured['force'] is True
    assert captured['reason'] == 'admin_llm_config_update'


def test_llm_config_update_returns_async_runtime_refresh_status_after_save(monkeypatch):
    captured: dict[str, object] = {}

    class _StubFacade:
        def update_config_record(self, config_id: str, payload: dict):
            captured['config_id'] = config_id
            captured['payload'] = dict(payload)
            return {'config_id': config_id, 'provider_id': 'responses'}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    class _StubService:
        execution_mode = 'web'

        def is_worker_online(self, **kwargs):
            _ = kwargs
            return True

        def enqueue_worker_runtime_refresh(self, *, reason: str):
            return {
                'worker_refresh_requested': True,
                'worker_refresh_acked': False,
                'worker_refresh_command_id': 'command:refresh-config-1',
                'worker_refresh_status': 'pending',
                'reason': reason,
            }

    monkeypatch.setattr(admin_rest.ModelManager, 'load_facade', classmethod(lambda cls: _StubFacade()))
    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)
    monkeypatch.setattr(admin_rest, '_service', lambda: _StubService())

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/llm/configs/cfg-1', json={'default_model': 'gpt-5.2'})

    assert response.status_code == 200
    payload = response.json()
    assert payload['item']['config_id'] == 'cfg-1'
    assert payload['runtime_refresh'] == {
        'saved': True,
        'web_refreshed': True,
        'worker_refresh_requested': True,
        'worker_refresh_acked': False,
        'worker_refresh_command_id': 'command:refresh-config-1',
        'worker_refresh_status': 'pending',
        'reason': 'admin_llm_config_update',
    }


def test_llm_draft_validate_does_not_require_loading_runtime_config(monkeypatch):
    captured: dict[str, object] = {}

    class _StubFacade:
        def validate_draft(self, payload: dict):
            captured['payload'] = dict(payload)
            return {'valid': True, 'errors': [], 'normalized_preview': {'provider_id': 'custom'}}

    def _unexpected_load(_cls):
        raise AssertionError('validate draft should not load full runtime config')

    monkeypatch.setattr(admin_rest.ModelManager, 'load', classmethod(_unexpected_load))
    monkeypatch.setattr(admin_rest.ModelManager, 'load_facade', classmethod(lambda cls: _StubFacade()))

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.post('/api/llm/drafts/validate', json={'provider_id': 'custom'})

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['result']['valid'] is True
    assert captured['payload'] == {'provider_id': 'custom'}


def test_llm_binding_retry_count_update_persists_without_provider_probe(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    captured: dict[str, object] = {}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/llm/bindings/m', json={'retry_count': 4})

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['retry_count'] == 4
    assert captured == {'force': True, 'reason': 'admin_llm_binding_update'}

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['models']['catalog'][0]['retryCount'] == 4


def test_llm_binding_image_multimodal_update_persists_without_provider_probe(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    captured: dict[str, object] = {}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/llm/bindings/m', json={'image_multimodal_enabled': True})

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['image_multimodal_enabled'] is True
    assert captured == {'force': True, 'reason': 'admin_llm_binding_update'}

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['models']['catalog'][0]['imageMultimodalEnabled'] is True


def test_llm_binding_update_returns_async_runtime_refresh_status_after_save(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    captured: dict[str, object] = {}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    class _StubService:
        execution_mode = 'web'

        def is_worker_online(self, **kwargs):
            _ = kwargs
            return True

        def enqueue_worker_runtime_refresh(self, *, reason: str):
            return {
                'worker_refresh_requested': True,
                'worker_refresh_acked': False,
                'worker_refresh_command_id': 'command:refresh-1',
                'worker_refresh_status': 'pending',
                'reason': reason,
            }

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)
    monkeypatch.setattr(admin_rest, '_service', lambda: _StubService())

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/llm/bindings/m', json={'retry_count': 4})

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['retry_count'] == 4
    assert payload['runtime_refresh'] == {
        'saved': True,
        'web_refreshed': True,
        'worker_refresh_requested': True,
        'worker_refresh_acked': False,
        'worker_refresh_command_id': 'command:refresh-1',
        'worker_refresh_status': 'pending',
        'reason': 'admin_llm_binding_update',
    }
    assert captured == {'force': True, 'reason': 'admin_llm_binding_update'}


def test_llm_binding_enable_returns_async_runtime_refresh_status_after_save(monkeypatch):
    captured: dict[str, object] = {}

    class _StubManager:
        def set_model_enabled(self, model_key: str, enabled: bool):
            captured['model_key'] = model_key
            captured['enabled'] = enabled
            return {'key': model_key, 'enabled': enabled}

    class _StubService:
        execution_mode = 'web'

        def is_worker_online(self, **kwargs):
            _ = kwargs
            return True

        def enqueue_worker_runtime_refresh(self, *, reason: str):
            return {
                'worker_refresh_requested': True,
                'worker_refresh_acked': False,
                'worker_refresh_command_id': 'command:enable-1',
                'worker_refresh_status': 'pending',
                'reason': reason,
            }

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest.ModelManager, 'load', classmethod(lambda cls: _StubManager()))
    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)
    monkeypatch.setattr(admin_rest, '_service', lambda: _StubService())

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.post('/api/llm/bindings/m/enable')

    assert response.status_code == 200
    payload = response.json()
    assert payload['item'] == {'key': 'm', 'enabled': True}
    assert payload['runtime_refresh']['worker_refresh_command_id'] == 'command:enable-1'
    assert payload['runtime_refresh']['reason'] == 'admin_llm_binding_enable'
    assert captured['model_key'] == 'm'
    assert captured['enabled'] is True


def test_llm_binding_disable_returns_async_runtime_refresh_status_after_save(monkeypatch):
    captured: dict[str, object] = {}

    class _StubManager:
        def set_model_enabled(self, model_key: str, enabled: bool):
            captured['model_key'] = model_key
            captured['enabled'] = enabled
            return {'key': model_key, 'enabled': enabled}

    class _StubService:
        execution_mode = 'web'

        def is_worker_online(self, **kwargs):
            _ = kwargs
            return True

        def enqueue_worker_runtime_refresh(self, *, reason: str):
            return {
                'worker_refresh_requested': True,
                'worker_refresh_acked': False,
                'worker_refresh_command_id': 'command:disable-1',
                'worker_refresh_status': 'pending',
                'reason': reason,
            }

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest.ModelManager, 'load', classmethod(lambda cls: _StubManager()))
    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)
    monkeypatch.setattr(admin_rest, '_service', lambda: _StubService())

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.post('/api/llm/bindings/m/disable')

    assert response.status_code == 200
    payload = response.json()
    assert payload['item'] == {'key': 'm', 'enabled': False}
    assert payload['runtime_refresh']['worker_refresh_command_id'] == 'command:disable-1'
    assert payload['runtime_refresh']['reason'] == 'admin_llm_binding_disable'
    assert captured['model_key'] == 'm'
    assert captured['enabled'] is False


def test_llm_binding_delete_returns_async_runtime_refresh_status_after_save(monkeypatch):
    captured: dict[str, object] = {}

    class _StubManager:
        def delete_model(self, model_key: str):
            captured['model_key'] = model_key

    class _StubService:
        execution_mode = 'web'

        def is_worker_online(self, **kwargs):
            _ = kwargs
            return True

        def enqueue_worker_runtime_refresh(self, *, reason: str):
            return {
                'worker_refresh_requested': True,
                'worker_refresh_acked': False,
                'worker_refresh_command_id': 'command:delete-1',
                'worker_refresh_status': 'pending',
                'reason': reason,
            }

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest.ModelManager, 'load', classmethod(lambda cls: _StubManager()))
    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)
    monkeypatch.setattr(admin_rest, '_service', lambda: _StubService())

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.delete('/api/llm/bindings/m')

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['runtime_refresh']['worker_refresh_command_id'] == 'command:delete-1'
    assert payload['runtime_refresh']['reason'] == 'admin_llm_binding_delete'
    assert captured['model_key'] == 'm'


def test_llm_binding_create_returns_structured_duplicate_name_error(monkeypatch):
    class _StubFacade:
        def create_binding(self, config, *, draft_payload: dict, binding_payload: dict):
            _ = config, draft_payload, binding_payload
            raise ValueError('Model key already exists: primary')

    class _StubManager:
        def __init__(self):
            self.config = object()
            self.facade = _StubFacade()

    monkeypatch.setattr(admin_rest.ModelManager, 'load', classmethod(lambda cls: _StubManager()))

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.post(
        '/api/llm/bindings',
        json={
            'binding': {'key': 'primary', 'config_id': '', 'enabled': True},
            'draft': {'provider_id': 'custom'},
        },
    )

    assert response.status_code == 400
    detail = response.json()['detail']
    assert detail['code'] == 'llm_binding_key_exists'
    assert detail['message'] == '模型ID已存在，请使用其他模型ID。'
    assert detail['data']['key'] == 'primary'


def test_llm_binding_per_key_concurrency_update_persists_without_provider_probe(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    config_path = workspace / '.g3ku' / 'config.json'
    runtime_config = json.loads(config_path.read_text(encoding='utf-8'))
    runtime_config['models']['catalog'][0]['apiKey'] = 'demo-key-1,demo-key-2'
    config_path.write_text(json.dumps(runtime_config), encoding='utf-8')
    monkeypatch.chdir(workspace)

    captured: dict[str, object] = {}

    async def _fake_refresh(*, force: bool = False, reason: str = 'runtime', force_memory_sync: bool = False) -> bool:
        captured['force'] = force
        captured['reason'] = reason
        return True

    monkeypatch.setattr(admin_rest, 'refresh_web_agent_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/llm/bindings/m', json={'single_api_key_max_concurrency': [3, 5]})

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['single_api_key_max_concurrency'] == [3, 5]
    assert captured == {'force': True, 'reason': 'admin_llm_binding_update'}

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['models']['catalog'][0]['singleApiKeyMaxConcurrency'] == [3, 5]


def test_load_config_backfills_missing_role_iterations(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    config_path = workspace / '.g3ku' / 'config.json'
    payload = json.loads(config_path.read_text(encoding='utf-8'))
    payload['agents'].pop('roleIterations', None)
    config_path.write_text(json.dumps(payload), encoding='utf-8')
    monkeypatch.chdir(workspace)

    from g3ku.config.loader import load_config

    cfg = load_config()

    assert cfg.get_role_max_iterations('ceo') is None
    assert cfg.get_role_max_iterations('execution') is None
    assert cfg.get_role_max_iterations('inspection') is None
    assert cfg.get_role_max_iterations('memory') is None
    assert cfg.get_role_max_concurrency('ceo') is None
    assert cfg.get_role_max_concurrency('execution') is None
    assert cfg.get_role_max_concurrency('inspection') is None
    assert cfg.get_role_max_concurrency('memory') == 1

    saved = json.loads(config_path.read_text(encoding='utf-8'))
    assert saved['agents']['roleIterations'] == {'ceo': None, 'execution': None, 'inspection': None, 'memory': None}
    assert saved['agents']['roleConcurrency'] == {'ceo': None, 'execution': None, 'inspection': None, 'memory': 1}


def test_llm_routes_endpoint_updates_role_iterations(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put(
        '/api/llm/routes/execution',
        json={'model_keys': ['m'], 'max_iterations': 22},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['routes']['execution'] == ['m']
    assert payload['role_iterations']['execution'] == 22

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['agents']['roleIterations']['execution'] == 22


def test_llm_routes_endpoint_updates_role_concurrency(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put(
        '/api/llm/routes/execution',
        json={'model_keys': ['m'], 'max_concurrency': 3},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['routes']['execution'] == ['m']
    assert payload['role_concurrency']['execution'] == 3

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['agents']['roleConcurrency']['execution'] == 3


def test_llm_routes_endpoint_supports_memory_scope_and_keeps_memory_concurrency_fixed(
    tmp_path: Path,
    monkeypatch,
):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put(
        '/api/llm/routes/memory',
        json={'model_keys': ['m'], 'max_iterations': 7, 'max_concurrency': 1},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['route']['scope'] == 'memory'
    assert payload['routes']['memory'] == ['m']
    assert payload['role_iterations']['memory'] == 7
    assert payload['role_concurrency']['memory'] == 1

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['models']['roles']['memory'] == ['m']
    assert saved['agents']['roleIterations']['memory'] == 7
    assert saved['agents']['roleConcurrency']['memory'] == 1


def test_llm_routes_memory_scope_rejects_non_chat_binding(
    tmp_path: Path,
    monkeypatch,
):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(
        LLMConfigFacade,
        'get_binding_capability',
        lambda self, config, model_key: 'embedding' if model_key == 'm' else 'chat',
    )

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put('/api/llm/routes/memory', json={'model_keys': ['m']})

    assert response.status_code == 400
    assert 'chat-capable' in str(response.json().get('detail') or '')


def test_llm_routes_memory_scope_rejects_empty_chain(
    tmp_path: Path,
    monkeypatch,
):
    """单 scope 车道（`/api/llm/routes/{scope}`）也不许把空链写下去。

    2026-04-18（`f47589cac`）这条用例写的是"空链可以保存"，2026-11-01（`a0ab8b74a`）
    改成每次保存都要求记忆 Agent 有链：空链的 memory scope 会让每一次记忆调用
    当场失败，界面上却显示"已保存"。批量车道早已有同名用例，这条补的是单 scope 那道门。
    """
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)
    config_file = workspace / '.g3ku' / 'config.json'

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    # 读一次再取基线：`ModelManager.load()` 会把缺失的 scope 键补齐并落盘（实测一次 GET
    # 就重写文件），拿写入前的字节比会把这条正常归一化误判成"被拒的保存写了盘"。
    client.get('/api/llm/routes')
    before = json.loads(config_file.read_text(encoding='utf-8'))

    response = client.put(
        '/api/llm/routes/memory',
        json={'model_keys': [], 'max_iterations': 5, 'max_concurrency': 1},
    )

    assert response.status_code == 400, response.text
    assert 'model_keys must not be empty' in response.text
    # 校验发生在写盘之前：被拒的这一次连合法的迭代数/并发数也不许半提交。
    assert json.loads(config_file.read_text(encoding='utf-8')) == before
    assert before['agents']['roleIterations'].get('memory') != 5


def test_llm_routes_bulk_endpoint_updates_multiple_scopes_with_single_refresh(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    refresh_calls: list[str] = []

    async def _fake_refresh(reason: str):
        refresh_calls.append(reason)

    monkeypatch.setattr(admin_rest, '_refresh_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put(
        '/api/llm/routes',
        json={
            'updates': {
                'execution': {'model_keys': ['m'], 'max_iterations': 22},
                'inspection': {'model_keys': ['m'], 'max_concurrency': 3},
            },
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['routes']['execution'] == ['m']
    assert payload['routes']['inspection'] == ['m']
    assert payload['role_iterations']['execution'] == 22
    assert payload['role_concurrency']['inspection'] == 3
    assert refresh_calls == ['admin_llm_route_update']

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['agents']['roleIterations']['execution'] == 22
    assert saved['agents']['roleConcurrency']['inspection'] == 3


def test_model_roles_bulk_endpoint_updates_multiple_scopes_with_single_refresh(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    refresh_calls: list[str] = []

    async def _fake_refresh(reason: str):
        refresh_calls.append(reason)

    monkeypatch.setattr(admin_rest, '_refresh_runtime', _fake_refresh)

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put(
        '/api/models/routes/batch',
        json={
            'updates': {
                'execution': {'model_keys': ['m'], 'max_iterations': 11},
                'inspection': {'model_keys': ['m'], 'max_concurrency': 2},
            },
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload['roles']['execution'] == ['m']
    assert payload['roles']['inspection'] == ['m']
    assert payload['role_iterations']['execution'] == 11
    assert payload['role_concurrency']['inspection'] == 2
    assert refresh_calls == ['admin_model_roles']

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    assert saved['agents']['roleIterations']['execution'] == 11
    assert saved['agents']['roleConcurrency']['inspection'] == 2


def test_runtime_refresh_status_endpoint_returns_current_command_snapshot(monkeypatch):
    class _StubService:
        def get_task_command_status(self, command_id: str):
            assert command_id == 'command:refresh-1'
            return {
                'command_id': command_id,
                'command_type': 'refresh_runtime_config',
                'status': 'completed',
                'created_at': '2026-04-12T22:35:41+08:00',
                'claimed_at': '2026-04-12T22:36:08+08:00',
                'finished_at': '2026-04-12T22:36:08+08:00',
                'worker_id': 'worker:1',
                'error_text': '',
                'payload': {'reason': 'admin_llm_binding_update'},
                'result': {'changed': True},
            }

    monkeypatch.setattr(admin_rest, '_service', lambda: _StubService())

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.get('/api/runtime-refresh/command:refresh-1')

    assert response.status_code == 200
    payload = response.json()
    assert payload['ok'] is True
    assert payload['item']['command_id'] == 'command:refresh-1'
    assert payload['item']['status'] == 'completed'
    assert payload['item']['result'] == {'changed': True}


def test_model_role_batch_save_rejects_models_missing_context_window_tokens(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    _write_runtime_config(workspace)
    monkeypatch.chdir(workspace)

    saved = json.loads((workspace / '.g3ku' / 'config.json').read_text(encoding='utf-8'))
    saved['models']['catalog'][0].pop('contextWindowTokens', None)
    (workspace / '.g3ku' / 'config.json').write_text(json.dumps(saved), encoding='utf-8')

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    client = TestClient(app)

    response = client.put(
        '/api/models/routes/batch',
        json={'updates': {'ceo': {'model_keys': ['m']}}},
    )

    assert response.status_code == 400
    assert 'context_window_tokens' in str(response.json()['detail'])


@pytest.mark.asyncio
async def test_write_skill_file_async_reports_catalog_sync_disabled(tmp_path: Path):
    skill_file = tmp_path / 'demo' / 'SKILL.md'
    skill_file.parent.mkdir(parents=True, exist_ok=True)
    skill_file.write_text('before', encoding='utf-8')

    class _Registry:
        def skill_file_map(self, skill_id: str):
            assert skill_id == 'demo_skill'
            return {'skill_doc': skill_file}

    service = object.__new__(MainRuntimeService)
    service.resource_registry = _Registry()
    service.memory_manager = None
    service.reload_resources = lambda **kwargs: {'ok': True}

    item = await service.write_skill_file_async('demo_skill', 'skill_doc', 'after', session_id='web:shared')

    assert skill_file.read_text(encoding='utf-8') == 'after'
    assert item['catalog_synced'] is False
    assert item['skill_ids'] == ['demo_skill']


def test_tool_result_inline_full_flag_is_documented_in_tool_authoring_skills():
    docs = {
        'add-tool': REPO_ROOT / 'skills' / 'add-tool' / 'SKILL.md',
        'repair-tool': REPO_ROOT / 'skills' / 'repair-tool' / 'SKILL.md',
        'update-tool': REPO_ROOT / 'skills' / 'update-tool' / 'SKILL.md',
    }
    content = {
        name: ' '.join(path.read_text(encoding='utf-8').lower().split())
        for name, path in docs.items()
    }

    missing_details: list[str] = []

    def require_groups(doc_name: str, facet: str, *groups: tuple[str, ...]) -> None:
        text = content[doc_name]
        missing = []
        for group in groups:
            missing_tokens = [token for token in group if token.lower() not in text]
            if missing_tokens:
                missing.append(' + '.join(missing_tokens))
        if missing:
            missing_details.append(f"{doc_name} {facet}: missing {', '.join(missing)}")

    require_groups('add-tool', 'default false behavior', ('tool_result_inline_full', 'default', 'false'))
    require_groups('add-tool', 'preview plus output_ref path', ('preview', 'output_ref'))
    require_groups('add-tool', 'true inline-full path', ('tool_result_inline_full', 'true'), ('full', 'inline'))

    require_groups('repair-tool', 'contract troubleshooting anchor', ('tool_result_inline_full',))
    require_groups('repair-tool', 'default false behavior', ('tool_result_inline_full', 'false'), ('preview', 'output_ref'))
    require_groups('repair-tool', 'preview expectation mismatch guidance', ('preview', 'expected'))
    require_groups('repair-tool', 'output_ref repair guidance', ('output_ref', 'missing', 'stale'))
    require_groups('repair-tool', 'true inline-full path', ('tool_result_inline_full', 'true'), ('full', 'inline'))

    require_groups('update-tool', 'contract re-check trigger', ('tool_result_inline_full', 'result-delivery', 'changes'))
    require_groups('update-tool', 'default false behavior', ('preview', 'output_ref'))
    require_groups('update-tool', 'true inline-full path', ('tool_result_inline_full', 'true'), ('full', 'inline'))
    require_groups('update-tool', 'repair guidance remains aligned with same split', ('adding', 'removing', 'output_ref'), ('avoid', 'gray', 'states'))

    assert missing_details == [], (
        'Expected tool authoring skills to cover the tool result delivery contract facets across add/repair/update guidance: '
        + '; '.join(missing_details)
    )


@pytest.mark.asyncio
async def test_admin_skill_delete_endpoint_removes_files_and_syncs_catalog(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _write_skill(workspace, name='demo_skill')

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

    try:
        await service.startup()
        client = TestClient(_build_app(service))

        response = client.delete('/api/resources/skills/demo_skill', params={'session_id': 'web:shared'})

        assert response.status_code == 200
        payload = response.json()['item']
        assert payload['skill_id'] == 'demo_skill'
        assert payload['catalog_synced'] is False
        assert payload['skill_ids'] == ['demo_skill']
        assert not (workspace / 'skills' / 'demo_skill').exists()
        assert service.get_skill_resource('demo_skill') is None
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_admin_skill_delete_endpoint_rejects_running_task_usage(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _write_skill(workspace, name='demo_skill')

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

    try:
        await service.startup()
        visible = {
            item.skill_id
            for item in service.list_visible_skill_resources(actor_role='execution', session_id='web:shared')
        }
        assert 'demo_skill' in visible
        service.store.upsert_task(
            _running_task_record(
                task_id='task:busy-skill',
                session_id='web:shared',
                title='Busy skill task',
            )
        )
        client = TestClient(_build_app(service))

        response = client.delete('/api/resources/skills/demo_skill', params={'session_id': 'web:shared'})

        assert response.status_code == 409
        payload = response.json()['detail']
        assert payload['code'] == 'skill_in_use'
        assert payload['resource_id'] == 'demo_skill'
        assert payload['usage']['tasks'][0]['task_id'] == 'task:busy-skill'
        assert not payload['usage']['ceo_sessions']
        assert (workspace / 'skills' / 'demo_skill').exists()
        assert service.get_skill_resource('demo_skill') is not None
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_admin_tool_delete_endpoint_removes_registration_and_syncs_catalog(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _write_installed_tool(workspace, name='installed_tool')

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

    try:
        await service.startup()
        client = TestClient(_build_app(service))

        response = client.delete('/api/resources/tools/installed_tool', params={'session_id': 'web:shared'})

        assert response.status_code == 200
        payload = response.json()['item']
        assert payload['tool_id'] == 'installed_tool'
        assert payload['catalog_synced'] is False
        assert payload['tool_ids'] == ['installed_tool']
        assert not (workspace / 'tools' / 'installed_tool').exists()
        # Deleting the registration does not reach into the third-party payload.
        assert (workspace / 'externaltools' / 'installed_tool').exists()
        assert service.get_tool('installed_tool') is None
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_admin_tool_delete_endpoint_rejects_running_ceo_usage(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _write_installed_tool(workspace, name='installed_tool')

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

    session_id = 'web:ceo-delete-demo'
    session_path = workspace / 'sessions' / 'web_ceo_delete_demo.jsonl'
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_text('{"_type":"metadata"}\n', encoding='utf-8')

    class _StubSessionManager:
        def __init__(self):
            self._session = Session(key=session_id, metadata={'title': '删除测试会话'})

        def get_path(self, key: str) -> Path:
            assert key == session_id
            return session_path

        def get_or_create(self, key: str):
            assert key == session_id
            return self._session

    service.bind_runtime_loop(
        SimpleNamespace(
            _active_tasks={session_id: {object()}},
            sessions=_StubSessionManager(),
        )
    )

    try:
        await service.startup()
        visible = {
            item.tool_id
            for item in service.list_visible_tools(actor_role='ceo', session_id=session_id)
        }
        assert 'installed_tool' in visible
        client = TestClient(_build_app(service))

        response = client.delete('/api/resources/tools/installed_tool', params={'session_id': 'web:shared'})

        assert response.status_code == 409
        payload = response.json()['detail']
        assert payload['code'] == 'tool_in_use'
        assert payload['resource_id'] == 'installed_tool'
        assert not payload['usage']['tasks']
        assert payload['usage']['ceo_sessions'][0]['session_id'] == session_id
        assert payload['usage']['ceo_sessions'][0]['title'] == '删除测试会话'
        assert (workspace / 'tools' / 'installed_tool').exists()
        assert service.get_tool('installed_tool') is not None
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_admin_endpoints_expose_builtin_tool_fields(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'web_fetch')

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

    try:
        await service.startup()
        client = TestClient(_build_app(service))

        item_response = client.get('/api/resources/tools/web_fetch')
        assert item_response.status_code == 200
        item = item_response.json()['item']
        assert item['tool_type'] == 'internal'
        assert item['callable'] is True
        assert item['install_dir'] is None
        assert item['allowed_roles'] == ['ceo', 'execution', 'inspection']

        # 样本换成自维护工具后没有安装段；安装段透出由 installed_tool 用例覆盖。
        toolskill_response = client.get('/api/resources/tools/web_fetch/toolskill')
        assert toolskill_response.status_code == 200
        payload = toolskill_response.json()
        assert payload['tool_type'] == 'internal'
        assert payload['callable'] is True
        assert '# web_fetch' in payload['content']
        assert '## 何时调用' in payload['content']
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_unavailable_builtin_tool_context_remains_visible_to_ceo(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'web_fetch', 'load_tool_context')
    # 本仓库现存工具的 requires 全是空的（带 requires.paths 的那颗已下线），所以给副本
    # 注入一条不可能满足的路径，来复现「内置工具在册但不可用」这一被判定状态。
    manifest = workspace / 'tools' / 'web_fetch' / 'resource.yaml'
    manifest.write_text(
        manifest.read_text(encoding='utf-8').replace(
            'requires: []',
            'requires:\n  paths:\n    - externaltools/web_fetch/absent.bin\n',
            1,
        ),
        encoding='utf-8',
    )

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

    try:
        await service.startup()
        visible_names = set(service.list_effective_tool_names(actor_role='ceo', session_id='web:shared'))
        visible_tools = {
            item.tool_id
            for item in service.list_visible_tools(actor_role='ceo', session_id='web:shared')
        }

        assert 'web_fetch' not in visible_names
        assert 'web_fetch' in visible_tools

        payload = service.load_tool_context(actor_role='ceo', session_id='web:shared', tool_id='web_fetch')
        assert payload['ok'] is True
        assert payload['tool_id'] == 'web_fetch'
        assert payload['callable'] is True
        assert payload['available'] is False
        assert len(payload['warnings']) == 1
        assert payload['warnings'][0].startswith('missing required paths: externaltools/web_fetch/')
        assert '# web_fetch' in payload['content']
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_runtime_service_can_search_visible_tool_and_skill_candidates(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _write_skill(workspace, name='rollback_helper')
    _copy_repo_tools(workspace, 'content_search', 'content_open', 'content_describe', 'load_skill_context', 'load_tool_context')

    manager = ResourceManager(workspace, app_config=_resource_app_config())
    manager.reload_now(trigger='test-search')

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        resource_manager=manager,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
    )

    try:
        await service.startup()

        tool_payload = service.load_tool_context_v2(
            actor_role='ceo',
            session_id='web:shared',
            search_query='search text inside a content ref',
        )
        assert tool_payload['ok'] is True
        assert tool_payload['mode'] == 'search'
        assert tool_payload['candidates'][0]['tool_id'] in {'content_search', 'content_open', 'content_describe'}
        assert 'description' in tool_payload['candidates'][0]['matched_fields']
        assert 'load_tool_context(tool_id="' in tool_payload['next_action_hint']

        skill_payload = service.load_skill_context_v2(
            actor_role='ceo',
            session_id='web:shared',
            search_query='rollback planning',
        )
        assert skill_payload['ok'] is True
        assert skill_payload['mode'] == 'search'
        assert skill_payload['candidates'][0]['skill_id'] == 'rollback_helper'
        assert skill_payload['candidates'][0]['matched_fields']
        assert 'load_skill_context(skill_id="' in skill_payload['next_action_hint']
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_load_skill_context_v2_returns_full_skill_body_by_default(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    skill_body = (
        '# Full Body Skill\n\n'
        'This is a long skill body used to verify that full-content mode bypasses excerpt truncation.\n\n'
        '## Steps\n'
        '1. Gather context from the workspace.\n'
        '2. Compare the existing implementation with the requested behavior.\n'
        '3. Return the entire document so nothing is silently truncated.\n\n'
        '## Notes\n'
        'The caller should still receive l0 and l1 summaries alongside the full body.\n'
    )
    _write_skill(workspace, name='full_body_skill', content=skill_body)
    _copy_repo_tools(workspace, 'load_skill_context')

    manager = ResourceManager(workspace, app_config=_resource_app_config())
    manager.reload_now(trigger='test-full-skill-context')

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        resource_manager=manager,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
    )

    try:
        await service.startup()

        payload = service.load_skill_context_v2(
            actor_role='ceo',
            session_id='web:shared',
            skill_id='full_body_skill',
        )
        assert payload['ok'] is True
        assert payload['level'] == 'l2'
        assert payload['content'] == skill_body
        assert payload['l0']
        assert payload['l1']
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_load_skill_context_v2_rejects_repair_required_skill(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    root = workspace / 'skills' / 'broken_skill'
    root.mkdir(parents=True, exist_ok=True)
    (root / 'resource.yaml').write_text(
        """schema_version: 1
kind: skill
name: broken_skill
description: Broken skill for repair-required gate tests.
trigger:
  keywords: []
  always: false
requires:
  tools: []
  bins:
    - definitely_missing_bin_for_repair_gate
  env: []
content:
  main: SKILL.md
exposure:
  agent: true
  main_runtime: true
""",
        encoding='utf-8',
    )
    (root / 'SKILL.md').write_text('# Broken Skill\n\nThis body should stay hidden until repaired.\n', encoding='utf-8')
    _copy_repo_tools(workspace, 'load_skill_context')

    manager = ResourceManager(workspace, app_config=_resource_app_config())
    manager.reload_now(trigger='test-repair-required-skill-gate')

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        resource_manager=manager,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
    )

    try:
        await service.startup()

        payload = service.load_skill_context_v2(
            actor_role='ceo',
            session_id='web:shared',
            skill_id='broken_skill',
        )
        assert payload['ok'] is False
        assert payload['error'] == 'skill_repair_required'
        assert payload['skill_id'] == 'broken_skill'
        assert payload['reference_skill'] == 'skill-creator'
        assert 'repair' in str(payload['message'] or '').lower()
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_load_tool_context_v2_returns_full_tool_body_by_default(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'content_search', 'load_tool_context')

    manager = ResourceManager(workspace, app_config=_resource_app_config())
    manager.reload_now(trigger='test-full-tool-context')

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        resource_manager=manager,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
    )

    try:
        await service.startup()
        expected = str((service.get_tool_toolskill('content_search') or {}).get('content') or '')

        payload = service.load_tool_context_v2(
            actor_role='ceo',
            session_id='web:shared',
            tool_id='content_search',
        )

        assert payload['ok'] is True
        assert payload['level'] == 'l2'
        assert payload['content'] == expected
        assert payload['l0']
        assert payload['l1']
        assert payload['parameters_schema']['properties']['path']['type'] == 'string'
        assert payload['required_parameters'] == ['query']
        assert 'path' in payload['parameters_schema']['properties']
        assert dict(payload['example_arguments']).get('query')
        assert '## Parameter Contract' in str(payload['parameter_contract_markdown'])
        assert payload['callable_now'] is True
        # content_search 自 `1ac6227a1` 起是常驻内置：当跳即可调用，不需要下一跳水合。
        assert payload['will_be_hydrated_next_hop'] is False
        assert payload['hydration_targets'] == []
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_message_tool_is_not_discovered_after_hard_delete(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'memory_runtime', 'load_skill_context', 'load_tool_context')

    manager = ResourceManager(workspace, app_config=_resource_app_config())
    manager.reload_now(trigger='test-message-hard-delete')

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        resource_manager=manager,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
    )

    try:
        await service.startup()
        items = {item.tool_id: item for item in service.list_tool_resources()}

        assert not (REPO_ROOT / 'tools' / 'message' / 'resource.yaml').exists()
        assert 'messaging' not in items
        assert 'message' not in service.list_effective_tool_names(
            actor_role='ceo',
            session_id='web:shared',
        )
    finally:
        await service.close()
        manager.close()


def test_resource_read_endpoints_work_without_configured_models(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(workspace)
    ensure_startup_config_ready()
    # 活资源挂在数据根（G3KU_DATA_DIR，用例里是 tmp_path），代码树的同名资源只是种子。
    resource_root = data_root()
    _write_skill(resource_root, name='demo_skill')
    _write_installed_tool(resource_root, name='installed_tool')
    _copy_repo_tools(resource_root, 'memory_note', 'memory_update', 'memory_runtime')

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    monkeypatch.setattr(admin_rest, 'get_agent', _raise_no_model_configured)

    client = TestClient(app)

    skills_response = client.get('/api/resources/skills')
    assert skills_response.status_code == 200
    assert any(item['skill_id'] == 'demo_skill' for item in skills_response.json()['items'])

    skill_response = client.get('/api/resources/skills/demo_skill')
    assert skill_response.status_code == 200
    assert skill_response.json()['item']['skill_id'] == 'demo_skill'
    assert any(item['file_key'] == 'skill_doc' for item in skill_response.json()['files'])

    tools_response = client.get('/api/resources/tools')
    assert tools_response.status_code == 200
    assert any(item['tool_id'] == 'installed_tool' for item in tools_response.json()['items'])

    tool_response = client.get('/api/resources/tools/installed_tool')
    assert tool_response.status_code == 200
    assert tool_response.json()['item']['tool_id'] == 'installed_tool'

    toolskill_response = client.get('/api/resources/tools/installed_tool/toolskill')
    assert toolskill_response.status_code == 200
    assert '# installed_tool' in str(toolskill_response.json().get('content') or '')

    memory_toolskill_response = client.get('/api/resources/tools/memory_update/toolskill')
    assert memory_toolskill_response.status_code == 200
    memory_payload = memory_toolskill_response.json()
    assert memory_payload['tool_id'] == 'memory_update'
    assert memory_payload['available'] is False
    assert '# memory_update' in str(memory_payload.get('content') or '')


def test_resource_write_endpoints_work_without_configured_models(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(workspace)
    ensure_startup_config_ready()
    resource_root = data_root()
    _write_skill(resource_root, name='demo_skill')
    _write_installed_tool(resource_root, name='installed_tool')

    app = FastAPI()
    app.include_router(admin_rest.router, prefix='/api')
    monkeypatch.setattr(admin_rest, 'get_agent', _raise_no_model_configured)

    client = TestClient(app)

    skill_policy = client.put(
        '/api/resources/skills/demo_skill/policy',
        params={'session_id': 'web:shared'},
        json={'enabled': False, 'allowed_roles': ['ceo']},
    )
    assert skill_policy.status_code == 200
    assert skill_policy.json()['item']['enabled'] is False
    assert skill_policy.json()['item']['allowed_roles'] == ['ceo']

    skill_enable = client.post('/api/resources/skills/demo_skill/enable', params={'session_id': 'web:shared'})
    assert skill_enable.status_code == 200
    assert skill_enable.json()['item']['enabled'] is True

    skill_file = client.put(
        '/api/resources/skills/demo_skill/files/skill_doc',
        params={'session_id': 'web:shared'},
        json={'content': '# Demo Skill\n\nUpdated content.\n'},
    )
    assert skill_file.status_code == 200
    assert skill_file.json()['item']['catalog_synced'] is False

    tool_policy = client.put(
        '/api/resources/tools/installed_tool/policy',
        params={'session_id': 'web:shared'},
        json={'allowed_roles': ['execution']},
    )
    assert tool_policy.status_code == 200
    assert tool_policy.json()['item']['allowed_roles'] == ['execution']

    tool_disable = client.post('/api/resources/tools/installed_tool/disable', params={'session_id': 'web:shared'})
    assert tool_disable.status_code == 200
    assert tool_disable.json()['item']['enabled'] is False

    tool_enable = client.post('/api/resources/tools/installed_tool/enable', params={'session_id': 'web:shared'})
    assert tool_enable.status_code == 200
    assert tool_enable.json()['item']['enabled'] is True

    reload_response = client.post('/api/resources/reload', params={'session_id': 'web:shared'}, json={})
    assert reload_response.status_code == 200
    assert reload_response.json()['ok'] is True


def test_update_tool_policy_endpoint_preserves_empty_role_list():
    captured: dict[str, object] = {}
    record = ToolRecord(
        tool_id='exec',
        display_name='Exec Runtime',
        description='Execute shell commands.',
        risk_level='high',
        destructive=True,
        allowed_roles=['ceo', 'execution'],
        source_path='tools/exec',
        metadata={},
    )

    class _StubService:
        async def startup(self) -> None:
            return None

        def update_tool_policy(self, tool_id: str, *, session_id: str, enabled=None, allowed_roles=None, execution_mode=None):
            captured['tool_id'] = tool_id
            captured['session_id'] = session_id
            captured['enabled'] = enabled
            captured['allowed_roles'] = allowed_roles
            captured['execution_mode'] = execution_mode
            return record.model_copy(
                update={
                    'enabled': record.enabled if enabled is None else bool(enabled),
                    'allowed_roles': list(
                        record.allowed_roles if allowed_roles is None else allowed_roles
                    ),
                }
            )

    client = TestClient(_build_app(_StubService()))
    response = client.put(
        '/api/resources/tools/exec/policy',
        params={'session_id': 'web:shared'},
        json={'allowed_roles': []},
    )

    assert response.status_code == 200
    assert captured == {
        'tool_id': 'exec',
        'session_id': 'web:shared',
        'enabled': None,
        'allowed_roles': [],
        'execution_mode': None,
    }
    assert response.json()['item']['allowed_roles'] == []


def test_update_tool_policy_endpoint_forwards_exec_execution_mode():
    captured: dict[str, object] = {}
    record = ToolRecord(
        tool_id='exec',
        display_name='Exec Runtime',
        description='Execute shell commands.',
        risk_level='high',
        destructive=True,
        allowed_roles=['ceo', 'execution'],
        source_path='tools/exec',
        metadata={},
    )

    class _StubService:
        async def startup(self) -> None:
            return None

        def update_tool_policy(
            self,
            tool_id: str,
            *,
            session_id: str,
            enabled=None,
            allowed_roles=None,
            execution_mode=None,
        ):
            captured['tool_id'] = tool_id
            captured['session_id'] = session_id
            captured['enabled'] = enabled
            captured['allowed_roles'] = allowed_roles
            captured['execution_mode'] = execution_mode
            return record.model_copy(
                update={
                    'metadata': {
                        **dict(record.metadata or {}),
                        'execution_mode': execution_mode,
                    }
                }
            )

    client = TestClient(_build_app(_StubService()))
    response = client.put(
        '/api/resources/tools/exec/policy',
        params={'session_id': 'web:shared'},
        json={'execution_mode': 'full_access'},
    )

    assert response.status_code == 200
    assert captured == {
        'tool_id': 'exec',
        'session_id': 'web:shared',
        'enabled': None,
        'allowed_roles': None,
        'execution_mode': 'full_access',
    }
    assert response.json()['item']['metadata']['execution_mode'] == 'full_access'


def test_governance_store_bool_meta_round_trip(tmp_path: Path):
    from main.governance.store import GovernanceStore

    store = GovernanceStore(tmp_path / 'governance.db')
    try:
        assert store.get_bool_meta('ceo_frontdoor_regulatory_mode_enabled', default=False) is False
        store.set_bool_meta('ceo_frontdoor_regulatory_mode_enabled', True)
        assert store.get_bool_meta('ceo_frontdoor_regulatory_mode_enabled', default=False) is True
        store.set_bool_meta('ceo_frontdoor_regulatory_mode_enabled', False)
        assert store.get_bool_meta('ceo_frontdoor_regulatory_mode_enabled', default=True) is False
    finally:
        store.close()


@pytest.mark.asyncio
async def test_main_runtime_service_governance_mode_round_trip(tmp_path: Path):
    runtime_store = tmp_path / 'runtime.sqlite3'
    governance_store = tmp_path / 'governance.sqlite3'
    files_base_dir = tmp_path / 'tasks'
    artifact_dir = tmp_path / 'artifacts'

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=runtime_store,
        files_base_dir=files_base_dir,
        artifact_dir=artifact_dir,
        governance_store_path=governance_store,
    )
    try:
        assert service.get_governance_mode() == {
            'enabled': False,
            'mode': 'all_pass',
            'whitelist_tools': [],
            'whitelist_customized': False,
            'updated_at': '',
        }
        updated = service.update_governance_mode(enabled=True)
        assert updated['enabled'] is True
        assert updated['mode'] == 'conditional'
        assert str(updated['updated_at']).strip()
        assert service.get_governance_mode() == updated

        whitelisted = service.update_governance_mode(whitelist_tools=['exec', 'exec', ' ', 'memory_update'])
        assert whitelisted['enabled'] is True
        assert whitelisted['whitelist_tools'] == ['exec', 'memory_update']
        assert whitelisted['whitelist_customized'] is True
    finally:
        await service.close()

    restarted = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=runtime_store,
        files_base_dir=files_base_dir,
        artifact_dir=artifact_dir,
        governance_store_path=governance_store,
    )
    try:
        reloaded = restarted.get_governance_mode()
        assert reloaded['enabled'] is True
        assert reloaded['whitelist_tools'] == ['exec', 'memory_update']
        assert reloaded['whitelist_customized'] is True
        assert reloaded['updated_at'] == whitelisted['updated_at']
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_main_runtime_service_frontdoor_reviewable_tool_risk_map_uses_governance_mode_and_tool_risk(
    tmp_path: Path,
):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'content_search', 'exec', 'memory_runtime', 'memory_update')

    manager = ResourceManager(workspace, app_config=_resource_app_config())
    manager.reload_now(trigger='test-frontdoor-governance-risk-map')

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        resource_manager=manager,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
    )

    try:
        await service.startup()
        assert service.frontdoor_reviewable_tool_risk_map(
            actor_role='ceo',
            session_id='web:shared',
        ) == {}

        service.update_tool_policy(
            'exec',
            session_id='web:shared',
            allowed_roles=['ceo', 'execution'],
        )
        service.update_tool_policy(
            'memory_update',
            session_id='web:shared',
            allowed_roles=['ceo'],
        )
        service.update_governance_mode(enabled=True)
        reviewable = service.frontdoor_reviewable_tool_risk_map(
            actor_role='ceo',
            session_id='web:shared',
        )

        assert reviewable['exec'] == 'high'
        assert reviewable['memory_update'] == 'medium'
        assert 'content_search' not in reviewable

        # 档位与名单各只有一份全局设置，不按会话存：换一个会话键（含渠道会话）读到
        # 同一份判据，所以改一次所有在跑与新建的会话都跟着走。
        assert service.frontdoor_reviewable_tool_risk_map(
            actor_role='ceo',
            session_id='ext:qq-official:abc',
        ) == reviewable

        # 从没存过名单时按风险度派生默认档；存了名单之后名单就是唯一判据，
        # 被摘出名单的低风险工具一样要审。
        service.update_tool_policy(
            'content_search',
            session_id='web:shared',
            allowed_roles=['ceo'],
        )
        service.update_governance_mode(whitelist_tools=['memory_update'])
        reviewable = service.frontdoor_reviewable_tool_risk_map(
            actor_role='ceo',
            session_id='web:shared',
        )
        assert reviewable['exec'] == 'high'
        assert 'memory_update' not in reviewable
        assert reviewable['content_search'] == 'low'

        service.update_governance_mode(whitelist_tools=[])
        reviewable = service.frontdoor_reviewable_tool_risk_map(
            actor_role='ceo',
            session_id='web:shared',
        )
        assert reviewable['exec'] == 'high'
        assert reviewable['memory_update'] == 'medium'

        service.update_governance_mode(enabled=False)
        assert service.frontdoor_reviewable_tool_risk_map(
            actor_role='ceo',
            session_id='web:shared',
        ) == {}
    finally:
        await service.close()
        manager.close()


def test_governance_mode_endpoints_round_trip():
    captured: dict[str, object] = {}

    class _StubService:
        async def startup(self) -> None:
            return None

        def get_governance_mode(self):
            return {
                'enabled': False,
                'mode': 'all_pass',
                'whitelist_tools': [],
                'whitelist_customized': False,
                'updated_at': '',
            }

        def update_governance_mode(self, *, enabled=None, whitelist_tools=None):
            captured.clear()
            captured['enabled'] = enabled
            captured['whitelist_tools'] = whitelist_tools
            return {
                'enabled': bool(enabled),
                'mode': 'conditional' if enabled else 'all_pass',
                'whitelist_tools': list(whitelist_tools or []),
                'whitelist_customized': whitelist_tools is not None,
                'updated_at': '2026-04-21T12:34:56Z',
            }

    client = TestClient(_build_app(_StubService()))

    get_response = client.get('/api/resources/tools/governance-mode')
    assert get_response.status_code == 200
    assert get_response.json() == {
        'ok': True,
        'item': {
            'enabled': False,
            'mode': 'all_pass',
            'whitelist_tools': [],
            'whitelist_customized': False,
            'updated_at': '',
        },
    }

    put_response = client.put(
        '/api/resources/tools/governance-mode',
        json={'enabled': True},
    )
    assert put_response.status_code == 200
    assert captured == {'enabled': True, 'whitelist_tools': None}
    assert put_response.json() == {
        'ok': True,
        'item': {
            'enabled': True,
            'mode': 'conditional',
            'whitelist_tools': [],
            'whitelist_customized': False,
            'updated_at': '2026-04-21T12:34:56Z',
        },
    }

    # 白名单弹窗只存名单，不顺手改档位。
    whitelist_response = client.put(
        '/api/resources/tools/governance-mode',
        json={'whitelist_tools': ['exec', 'content_search']},
    )
    assert whitelist_response.status_code == 200
    assert captured == {'enabled': None, 'whitelist_tools': ['exec', 'content_search']}
    assert whitelist_response.json()['item']['whitelist_customized'] is True

    bad_response = client.put(
        '/api/resources/tools/governance-mode',
        json={'whitelist_tools': 'exec'},
    )
    assert bad_response.status_code == 400
    assert bad_response.json()['detail'] == 'whitelist_tools_must_be_a_list'


@pytest.mark.asyncio
async def test_tool_resources_mark_core_tools_and_keep_skill_context_tools_independent(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(
        workspace,
        'content_search',
        'content_open',
        'content_describe',
        'memory_update',
        'memory_note',
        'memory_runtime',
        'load_skill_context',
        'load_tool_context',
        'create_async_task_cn',
        'task_fetch_cn',
        'task_delete_cn',
        'task_failed_nodes_cn',
        'task_node_detail_cn',
        'task_progress_cn',
        'task_stats_cn',
        'task_summary_cn',
    )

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

    try:
        await service.startup()
        items = {item.tool_id: item for item in service.list_tool_resources()}

        assert items['content_search'].is_core is True
        assert items['content_open'].is_core is True
        assert items['content_describe'].is_core is True
        assert items['memory_update'].is_core is True
        assert 'messaging' not in items
        assert items['load_skill_context'].is_core is True
        assert items['create_async_task'].is_core is True
        assert items['task_summary'].is_core is True

        # 旧模型里 skill_access 是一个 action 共享两条执行器；新模型是两条独立记录，
        # 默认角色相同但各自持有 allowed_roles。
        assert items['load_skill_context'].allowed_roles == ['ceo', 'execution', 'inspection']
        assert items['load_tool_context'].allowed_roles == ['ceo', 'execution', 'inspection']

        assert 'ceo' in set(items['task_summary'].allowed_roles)

        assert {key for key in items if key.startswith('memory_')} == {
            'memory_update',
            'memory_note',
            'memory_runtime',
        }
        # 角色粒度到 execution：记忆工具的可见与执行只按治理 RBAC，不按节点种类设门；
        # continuous 根节点限制只作用于记忆同步（MainRuntimeService._node_memory_sync_allowed）。
        assert items['memory_update'].allowed_roles == ['ceo', 'execution']
        assert items['memory_note'].allowed_roles == ['ceo', 'execution']
        assert items['memory_update'].agent_visible is True
        assert items['memory_update'].admin_mode == 'editable'
        assert items['memory_note'].agent_visible is True
        assert items['memory_note'].admin_mode == 'editable'
        assert items['memory_runtime'].agent_visible is False
        assert items['memory_runtime'].admin_mode == 'readonly_system'

        class _Registry:
            def list_tools(self):
                return list(items.values())

            def get_tool(self, tool_id: str):
                return items.get(str(tool_id or '').strip())

        class _PolicyEngine:
            @staticmethod
            def evaluate_tool(**kwargs):
                subject = kwargs.get('subject')
                tool_id = str(kwargs.get('tool_id') or '')
                record = items.get(tool_id)
                allowed_roles = set(getattr(record, 'allowed_roles', []) or [])
                return SimpleNamespace(allowed=str(getattr(subject, 'actor_role', '') or '') in allowed_roles)

        supported_names = [
            'load_skill_context',
            'load_tool_context',
            'memory_update',
            'memory_note',
            'memory_runtime',
        ]
        visible = set(
            list_effective_tool_names(
                subject=SimpleNamespace(actor_role='ceo'),
                supported_tool_names=list(supported_names),
                resource_registry=_Registry(),
                policy_engine=_PolicyEngine(),
            )
        )
        execution_visible = set(
            list_effective_tool_names(
                subject=SimpleNamespace(actor_role='execution'),
                supported_tool_names=list(supported_names),
                resource_registry=_Registry(),
                policy_engine=_PolicyEngine(),
            )
        )
        inspection_visible = set(
            list_effective_tool_names(
                subject=SimpleNamespace(actor_role='inspection'),
                supported_tool_names=list(supported_names),
                resource_registry=_Registry(),
                policy_engine=_PolicyEngine(),
            )
        )
        assert visible == {
            'load_skill_context',
            'load_tool_context',
            'memory_note',
            'memory_update',
        }
        assert execution_visible == {
            'load_skill_context',
            'load_tool_context',
            'memory_note',
            'memory_update',
        }
        assert inspection_visible == {'load_skill_context', 'load_tool_context'}

        # 两条记录各自独立的 allowed_roles：改一条不影响另一条。
        updated = service.update_tool_policy(
            'load_skill_context',
            session_id='web:shared',
            allowed_roles=['ceo'],
        )
        assert updated is not None
        assert updated.allowed_roles == ['ceo']
        assert service.get_tool('load_tool_context').allowed_roles == [
            'ceo',
            'execution',
            'inspection',
        ]
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_startup_keeps_disabled_core_tool_disabled(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'load_skill_context', 'load_tool_context', 'memory_runtime', 'memory_update')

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

    try:
        tools = {item.tool_id: item for item in service.resource_registry.refresh_from_current_resources()[1]}
        broken = tools['load_tool_context'].model_copy(
            update={
                'enabled': False,
                'allowed_roles': ['execution', 'inspection'],
            }
        )
        service.governance_store.upsert_tool(broken, updated_at=datetime.now().isoformat())

        await service.startup()

        # 新合同：核心工具允许被停用；启动不再把它强制拉回 enabled，
        # 编辑过的角色也保持不变，仅 is_core 标记仍由 core_tools 名单算出。
        reconciled = service.get_tool('load_tool_context')
        assert reconciled is not None
        assert reconciled.is_core is True
        assert reconciled.enabled is False
        assert reconciled.allowed_roles == ['execution', 'inspection']
        assert 'load_tool_context' not in service.list_effective_tool_names(
            actor_role='ceo',
            session_id='web:shared',
        )
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_startup_backfills_legacy_empty_roles_for_implicit_tool_governance_once(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'load_skill_context', 'load_tool_context', 'memory_update')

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

    try:
        tools = {item.tool_id: item for item in service.resource_registry.refresh_from_current_resources()[1]}
        legacy_empty = tools['load_tool_context'].model_copy(
            update={'allowed_roles': []}
        )
        service.governance_store.upsert_tool(legacy_empty, updated_at=datetime.now().isoformat())
        service.governance_store.set_bool_meta('implicit_tool_role_backfill_v1_applied', False)

        await service.startup()

        healed = service.get_tool('load_tool_context')
        assert healed is not None
        assert healed.allowed_roles == ['ceo', 'execution', 'inspection']
        assert 'load_tool_context' in service.list_effective_tool_names(actor_role='ceo', session_id='web:shared')

        cleared = service.update_tool_policy(
            'load_tool_context',
            session_id='web:shared',
            allowed_roles=[],
        )
        assert cleared is not None
        assert cleared.allowed_roles == []

        service.reload_resources(session_id='web:shared')
        after_reload = service.get_tool('load_tool_context')
        assert after_reload is not None
        assert after_reload.allowed_roles == []
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_ensure_runtime_config_current_keeps_dynamic_task_tools_visible(tmp_path: Path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(workspace)
    _write_runtime_config(workspace)
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(
        workspace,
        'content_search',
        'content_open',
        'content_describe',
        'memory_note',
        'memory_update',
        'memory_runtime',
        'load_skill_context',
        'load_tool_context',
        'create_async_task_cn',
        'task_fetch_cn',
        'task_delete_cn',
        'task_failed_nodes_cn',
        'task_node_detail_cn',
        'task_progress_cn',
        'task_stats_cn',
        'task_summary_cn',
    )

    import main.service.runtime_service as runtime_service_module
    from g3ku.config.loader import load_config

    config = load_config()
    monkeypatch.setattr(runtime_service_module, 'get_runtime_config', lambda force=False: (config, 7, True))

    manager = ResourceManager(workspace, app_config=config)
    manager.reload_now(trigger='test-bind')

    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=workspace,
        app_config=config,
        resource_manager=manager,
        store_path=workspace / '.g3ku' / 'main-runtime' / 'runtime.sqlite3',
        files_base_dir=workspace / '.g3ku' / 'main-runtime' / 'tasks',
        artifact_dir=workspace / '.g3ku' / 'main-runtime' / 'artifacts',
        governance_store_path=workspace / '.g3ku' / 'main-runtime' / 'governance.sqlite3',
    )
    manager.bind_service_getter(lambda: {'main_task_service': service, 'app_config': config})
    manager.reload_now(trigger='test-service-bind')
    service.bind_resource_manager(manager)

    try:
        await service.startup()
        before = service.list_effective_tool_names(actor_role='ceo', session_id='web:shared')
        assert 'create_async_task' in before
        assert 'memory_update' in before

        changed = service.ensure_runtime_config_current(force=True, reason='test')

        assert changed is True
        assert 'create_async_task' in manager.tool_instances()
        after = service.list_effective_tool_names(actor_role='ceo', session_id='web:shared')
        assert 'create_async_task' in after
        assert 'task_summary' in after
        assert 'memory_update' in after
        assert {
            'task_list',
            'task_delete',
            'task_failed_nodes',
            'task_node_detail',
            'task_progress',
            'task_stats',
            'task_summary',
        }.issubset(set(after))
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_core_tool_admin_endpoints_allow_disable_block_delete_and_allow_role_removal(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(
        workspace,
        'content_search',
        'content_open',
        'content_describe',
        'memory_runtime',
        'load_skill_context',
        'load_tool_context',
        'create_async_task_cn',
        'task_fetch_cn',
        'task_delete_cn',
        'task_failed_nodes_cn',
        'task_node_detail_cn',
        'task_progress_cn',
        'task_stats_cn',
        'task_summary_cn',
    )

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

    try:
        await service.startup()
        client = TestClient(_build_app(service))

        # 新合同：核心工具可以停用（关掉一条只影响这一条），但仍然不能删除。
        disable_response = client.post(
            '/api/resources/tools/task_summary/disable',
            params={'session_id': 'web:shared'},
        )
        assert disable_response.status_code == 200
        assert disable_response.json()['item']['enabled'] is False
        assert service.get_tool('task_summary').enabled is False
        assert service.get_tool('task_list').enabled is True

        delete_response = client.delete('/api/resources/tools/load_tool_context', params={'session_id': 'web:shared'})
        assert delete_response.status_code == 409
        assert delete_response.json()['detail']['code'] == 'core_tool_delete_forbidden'

        policy_response = client.put(
            '/api/resources/tools/content_search/policy',
            params={'session_id': 'web:shared'},
            json={'allowed_roles': ['execution', 'inspection']},
        )
        assert policy_response.status_code == 200
        assert policy_response.json()['item']['allowed_roles'] == ['execution', 'inspection']
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_tool_policy_empty_roles_persist_across_reload_for_exec_runtime(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'exec', 'memory_runtime')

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

    try:
        await service.startup()
        client = TestClient(_build_app(service))

        seeded = service.update_tool_policy(
            'exec',
            session_id='web:shared',
            allowed_roles=['ceo', 'execution'],
        )
        assert seeded is not None

        before = service.get_tool('exec')
        assert before is not None
        assert before.allowed_roles == ['ceo', 'execution']
        assert 'exec' in service.list_effective_tool_names(actor_role='ceo', session_id='web:shared')

        policy_response = client.put(
            '/api/resources/tools/exec/policy',
            params={'session_id': 'web:shared'},
            json={'allowed_roles': []},
        )
        assert policy_response.status_code == 200
        assert policy_response.json()['item']['allowed_roles'] == []

        reloaded = client.post('/api/resources/reload', params={'session_id': 'web:shared'}, json={})
        assert reloaded.status_code == 200
        assert reloaded.json()['ok'] is True

        detail = client.get('/api/resources/tools/exec')
        assert detail.status_code == 200
        assert detail.json()['item']['allowed_roles'] == []

        assert 'exec' not in service.list_effective_tool_names(actor_role='ceo', session_id='web:shared')
        visible = service.list_visible_tools(actor_role='ceo', session_id='web:shared')
        assert all(item.tool_id != 'exec' for item in visible)
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_exec_execution_mode_persists_across_reload_and_is_exposed_in_tool_detail(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'exec', 'memory_runtime')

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

    try:
        await service.startup()
        client = TestClient(_build_app(service))

        policy_response = client.put(
            '/api/resources/tools/exec/policy',
            params={'session_id': 'web:shared'},
            json={'execution_mode': 'full_access'},
        )
        assert policy_response.status_code == 200
        assert policy_response.json()['item']['metadata']['execution_mode'] == 'full_access'

        reloaded = client.post('/api/resources/reload', params={'session_id': 'web:shared'}, json={})
        assert reloaded.status_code == 200
        assert reloaded.json()['ok'] is True

        detail = client.get('/api/resources/tools/exec')
        assert detail.status_code == 200
        assert detail.json()['item']['metadata']['execution_mode'] == 'full_access'
    finally:
        await service.close()
        manager.close()


@pytest.mark.asyncio
async def test_load_tool_context_includes_exec_runtime_policy(tmp_path: Path):
    workspace = tmp_path / 'workspace'
    (workspace / 'skills').mkdir(parents=True, exist_ok=True)
    (workspace / 'tools').mkdir(parents=True, exist_ok=True)
    _copy_repo_tools(workspace, 'exec', 'load_tool_context')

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
    manager.bind_service_getter(lambda: {'main_task_service': service})
    manager.reload_now(trigger='test-service-bind')
    service.bind_resource_manager(manager)

    try:
        await service.startup()
        updated = service.update_tool_policy(
            'exec',
            session_id='web:shared',
            execution_mode='full_access',
        )
        assert updated is not None

        payload = service.load_tool_context(
            actor_role='ceo',
            session_id='web:shared',
            tool_id='exec',
        )

        assert payload['ok'] is True
        assert payload['tool_id'] == 'exec'
        assert payload['exec_runtime_policy'] == {
            'mode': 'full_access',
            'guardrails_enabled': False,
            'summary': 'exec will execute shell commands without exec-side guardrails.',
        }
        assert str(payload.get('tool_context_fingerprint') or '').startswith('tcf:')
    finally:
        await service.close()
        manager.close()


def test_deleting_a_session_with_a_running_turn_is_refused_and_changes_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    """在飞的回合还没收尾时不许删：删除的破坏动作排在 cancel 之前。

    转录、侧车与产物先被删，`cancel_session_tasks` 才在后面一步——那一轮收尾时会把刚
    删掉的东西按原会话键写回来，界面表现为"删了又自己冒出来"。
    """
    state = _build_channel_ceo_session_delete_client(tmp_path, monkeypatch, running=True)
    assert state.inflight_path.exists()

    response = state.client.request(
        'DELETE',
        f'/api/ceo/sessions/{state.channel_id}',
        json={'delete_task_records': True},
    )

    assert response.status_code == 409, response.text
    assert response.json()['detail'] == 'ceo_turn_in_progress'
    # 闸门在任何破坏动作之前：心跳清理、任务删除、会话移除与取消都没被调用。
    assert state.captured == {}
    assert state.inflight_path.exists()
    assert state.paused_path.exists()
    assert state.upload_dir.exists()


def test_bulk_delete_reports_a_running_session_as_failed_without_sinking_the_batch(
    tmp_path: Path, monkeypatch
) -> None:
    """批量车道里这一条只算自己失败，其余照删。"""
    state = _build_channel_ceo_session_delete_client(tmp_path, monkeypatch, running=True)

    response = state.client.request(
        'POST',
        '/api/ceo/sessions/bulk-delete',
        json={'session_ids': [state.channel_id], 'delete_task_records': True},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['deleted_count'] == 0
    assert payload['failed_count'] == 1
    assert payload['results'][0]['error'] == 'ceo_turn_in_progress'
    assert state.captured == {}
    assert state.inflight_path.exists()
