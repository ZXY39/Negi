from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import yaml

from g3ku.resources.registry import ResourceRegistry
from main.governance.action_mapper import DEFAULT_TOOL_GOVERNANCE

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_ROOT = REPO_ROOT / 'tools'

# 工具级 governance 单条允许出现的键；族名和动作列表都不再是合同的一部分。
GOVERNANCE_KEYS = {
    'display_name',
    'description',
    'risk_level',
    'destructive',
    'allowed_roles',
    'agent_visible',
    'admin_mode',
}
GOVERNANCE_ACTOR_ROLES = {'ceo', 'execution', 'inspection'}
GOVERNANCE_RISK_LEVELS = {'low', 'medium', 'high'}


class _DummyService:
    def __init__(self):
        self.content_store = None
        self.artifact_store = None
        self.store = None

    async def startup(self) -> None:
        return None


class _DummyCronService:
    def add_job(self, **kwargs):
        return SimpleNamespace(name='job', id='job:1')

    def list_jobs(self):
        return []

    def remove_job(self, job_id: str):
        return False


class _DummyMemoryManager:
    async def search_tool_view(self, **kwargs):
        return {}

    async def write_explicit_memory_items(self, **kwargs):
        return {"ok": True, "written": [], "deleted": [], "searchable": True}


class _DummyBus:
    async def publish_outbound(self, message) -> None:
        return None


class _DummyLoop:
    _store_enabled = True
    bus = _DummyBus()


def _runtime_stub() -> SimpleNamespace:
    return SimpleNamespace(
        workspace=REPO_ROOT,
        loop=_DummyLoop(),
        services=SimpleNamespace(
            main_task_service=_DummyService(),
            cron_service=_DummyCronService(),
            memory_manager=_DummyMemoryManager(),
        ),
    )


def _load_built_tool(tool_dir: Path):
    module_path = tool_dir / 'main' / 'tool.py'
    spec = importlib.util.spec_from_file_location(f'test_{tool_dir.name}', module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module.build(_runtime_stub())


def test_tool_manifests_match_explicit_parameter_contracts():
    for tool_name in [
        'create_async_task_cn',
        'cron',
        'filesystem_copy',
        'filesystem_delete',
        'filesystem_edit',
        'filesystem_move',
        'filesystem_propose_patch',
        'filesystem_write',
        'load_skill_context',
        'load_tool_context',
        'memory_note',
        'memory_update',
        'model_config',
        'perf_inspect_cn',
        'task_delete_cn',
        'task_fetch_cn',
        'task_failed_nodes_cn',
        'task_node_detail_cn',
        'task_progress_cn',
        'task_stats_cn',
        'task_summary_cn',
    ]:
        tool_dir = TOOLS_ROOT / tool_name
        manifest = yaml.safe_load((tool_dir / 'resource.yaml').read_text(encoding='utf-8'))
        built = _load_built_tool(tool_dir)
        schema = built.parameters

        assert manifest['name'] == built.name
        assert set((manifest.get('parameters') or {}).get('properties', {}).keys()) == set((schema.get('properties') or {}).keys())
        assert set((manifest.get('parameters') or {}).get('required', []) or []) == set(schema.get('required') or [])


def test_filesystem_split_mutation_manifests_replace_legacy_monolith():
    assert not (TOOLS_ROOT / 'filesystem').exists()

    for tool_name in [
        'filesystem_write',
        'filesystem_edit',
        'filesystem_copy',
        'filesystem_move',
        'filesystem_delete',
        'filesystem_propose_patch',
    ]:
        manifest_path = TOOLS_ROOT / tool_name / 'resource.yaml'
        assert manifest_path.exists(), f'missing manifest for {tool_name}'

    delete_manifest = yaml.safe_load((TOOLS_ROOT / 'filesystem_delete' / 'resource.yaml').read_text(encoding='utf-8'))
    delete_properties = dict((delete_manifest.get('parameters') or {}).get('properties') or {})
    assert 'paths' in delete_properties
    assert 'path' not in delete_properties

    copy_manifest = yaml.safe_load((TOOLS_ROOT / 'filesystem_copy' / 'resource.yaml').read_text(encoding='utf-8'))
    copy_properties = dict((copy_manifest.get('parameters') or {}).get('properties') or {})
    assert 'operations' in copy_properties

    move_manifest = yaml.safe_load((TOOLS_ROOT / 'filesystem_move' / 'resource.yaml').read_text(encoding='utf-8'))
    move_properties = dict((move_manifest.get('parameters') or {}).get('properties') or {})
    assert 'operations' in move_properties


def test_filesystem_edit_manifest_exposes_flat_text_pair_model_schema():
    manifest = yaml.safe_load((TOOLS_ROOT / 'filesystem_edit' / 'resource.yaml').read_text(encoding='utf-8'))
    model_parameters = dict((manifest.get('model_parameters') or {}))
    properties = dict(model_parameters.get('properties') or {})

    assert list(model_parameters.get('required') or []) == ['path', 'old_text', 'new_text']
    assert set(properties) == {'path', 'old_text', 'new_text'}
    # The model surface must carry no object to nest a replacement inside; the wide
    # target/legacy lanes stay validator-only so earlier calls keep working.
    assert 'target' not in properties
    assert 'mode' not in properties


def test_filesystem_mutation_model_surfaces_hold_no_nested_objects():
    """Concrete file-mutation executors expose flat required fields only.

    A nested locator object beside a required sibling is where callers put the
    replacement text into the locator; the schema cannot express that ban, so the
    manifests are asserted instead.
    """
    for tool_name in ('filesystem_edit', 'filesystem_propose_patch'):
        manifest = yaml.safe_load((TOOLS_ROOT / tool_name / 'resource.yaml').read_text(encoding='utf-8'))
        properties = dict((manifest.get('model_parameters') or manifest.get('parameters') or {}).get('properties') or {})
        for param_name, payload in properties.items():
            assert (payload or {}).get('type') != 'object', f'{tool_name}.{param_name} is a nested object'



def test_all_manifest_parameters_have_descriptions():
    for manifest_path in TOOLS_ROOT.glob('*/resource.yaml'):
        manifest = yaml.safe_load(manifest_path.read_text(encoding='utf-8')) or {}
        properties = ((manifest.get('parameters') or {}).get('properties') or {})
        for param_name, payload in properties.items():
            assert isinstance(payload, dict)
            assert str(payload.get('description') or '').strip(), f'{manifest_path.parent.name}.{param_name} is missing description'


def _locally_ignored_tool_names() -> set[str]:
    """Tool dirs .gitignore keeps out of the repo (operator-local installs).

    The governance contract covers repo-managed tools; a directory the repo ignores can
    never ship a manifest, so it is not part of the completeness check.
    """

    ignore_file = REPO_ROOT / '.gitignore'
    ignored: set[str] = set()
    if not ignore_file.exists():
        return ignored
    for raw in ignore_file.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or line.startswith('!'):
            continue
        entry = line.lstrip('/')
        if entry.startswith('tools/') and entry.endswith('/'):
            name = entry[len('tools/'):-1]
            if name and '/' not in name:
                ignored.add(name)
    return ignored


def test_every_tool_manifest_satisfies_the_tool_level_governance_contract():
    """治理面改成一层后，每个 tools/ 目录都要么带合法的工具级 governance 单条，
    要么能在默认治理表里按工具名找到；两种都不满足就是漏进管理面的工具。"""
    manifest_paths = sorted(TOOLS_ROOT.glob('*/resource.yaml'))
    ignored = _locally_ignored_tool_names()
    tool_dirs = sorted(
        path.name for path in TOOLS_ROOT.iterdir()
        if path.is_dir() and not path.name.startswith(('__', '.')) and path.name not in ignored
    )
    # 完整性：不允许某个工具目录没有 resource.yaml 而悄悄绕开这条合同。
    assert sorted(path.parent.name for path in manifest_paths) == tool_dirs

    tool_ids: list[str] = []
    implicit_governance: list[str] = []
    for manifest_path in manifest_paths:
        manifest = yaml.safe_load(manifest_path.read_text(encoding='utf-8-sig')) or {}
        tool_id = str(manifest.get('name') or '').strip()
        assert tool_id, f'{manifest_path} declares no tool name'
        tool_ids.append(tool_id)

        governance = manifest.get('governance')
        if governance is None or governance == {}:
            implicit_governance.append(tool_id)
            continue

        assert isinstance(governance, dict), f'{manifest_path}.governance must be one tool-level mapping'
        # 族 + 动作两层已取消：任何回指族名或动作列表的字段都算回归。
        for banned in ('family', 'actions', 'id', 'label', 'executor_names'):
            assert banned not in governance, f'{manifest_path}.governance still carries {banned}'
        unknown = set(governance) - GOVERNANCE_KEYS
        assert not unknown, f'{manifest_path}.governance has unknown keys: {sorted(unknown)}'
        assert str(governance.get('display_name') or '').strip(), f'{manifest_path}.governance.display_name is empty'
        assert str(governance.get('description') or '').strip(), f'{manifest_path}.governance.description is empty'
        assert governance.get('risk_level') in GOVERNANCE_RISK_LEVELS, f'{manifest_path}.governance.risk_level'
        assert isinstance(governance.get('destructive'), bool), f'{manifest_path}.governance.destructive'
        roles = governance.get('allowed_roles')
        assert isinstance(roles, list) and roles, f'{manifest_path}.governance.allowed_roles must be a role list'
        assert set(roles) <= GOVERNANCE_ACTOR_ROLES, f'{manifest_path}.governance.allowed_roles: {sorted(roles)}'
        if 'agent_visible' in governance:
            assert isinstance(governance['agent_visible'], bool), f'{manifest_path}.governance.agent_visible'
        if 'admin_mode' in governance:
            assert governance['admin_mode'] in {'editable', 'readonly_system'}, f'{manifest_path}.governance.admin_mode'

    assert len(tool_ids) == len(set(tool_ids)), 'two tool manifests claim the same tool_id'
    # 隐式治理的那批必须逐个落在默认表里，反过来默认表也不许留没有资源实现的条目。
    for tool_id in implicit_governance:
        assert tool_id in DEFAULT_TOOL_GOVERNANCE, f'{tool_id} has no explicit governance and no default entry'
    assert set(implicit_governance) == set(DEFAULT_TOOL_GOVERNANCE)
    # exec 的默认角色面是三个 actor 全开：验收节点拿到的共享提示块
    # main/prompts/shared_tool_discipline.md 点名用 exec 做目录与环境探查，默认表少
    # inspection 时那句话在验收车道上兑现不了（RBAC 才是可见性的最高判据）。
    assert set(DEFAULT_TOOL_GOVERNANCE['exec']['allowed_roles']) == GOVERNANCE_ACTOR_ROLES


def test_recovery_policy_blocks_only_declare_a_boolean_rerun_safe():
    for manifest_path in TOOLS_ROOT.glob('*/resource.yaml'):
        manifest = yaml.safe_load(manifest_path.read_text(encoding='utf-8')) or {}
        block = manifest.get('recovery_policy')
        if block is None:
            continue
        assert set(block) == {'rerun_safe'}, f'{manifest_path.parent.name}.recovery_policy has unknown keys'
        assert isinstance(block.get('rerun_safe'), bool), f'{manifest_path.parent.name}.rerun_safe must be a bool'


def test_rerunnable_tools_are_exactly_the_declared_list():
    # 这份名单就是"重放这一次调用可证明无危害"的全部范围：加一条要写清理由，
    # 少一条说明某个工具的可重放性被撤掉了。名单外的工具一律交给模型裁定。
    declared = set()
    for manifest_path in TOOLS_ROOT.glob('*/resource.yaml'):
        block = (yaml.safe_load(manifest_path.read_text(encoding='utf-8')) or {}).get('recovery_policy') or {}
        if block.get('rerun_safe') is True:
            declared.add(manifest_path.parent.name)
    assert declared == {
        'content_describe',
        'content_open',
        'content_search',
        'filesystem_stat',
        'load_skill_context',
        'load_tool_context',
        'memory_note',
        'memory_search',  # read-only keyword search over the caller's own memory
        'perf_inspect_cn',
        'search_session_history',  # reads the current session transcript only
        'show_sticker_category',
        'task_failed_nodes_cn',
        'task_fetch_cn',
        'task_node_detail_cn',
        'task_progress_cn',
        'task_stats_cn',
        'task_summary_cn',
        'web_fetch',
    }


def test_recovery_policy_declaration_reaches_the_callable_tool_object(tmp_path):
    from g3ku.resources.embedded_mcp import EmbeddedMCPTool
    from g3ku.resources.loader import ManifestBackedTool

    registry = ResourceRegistry(workspace=tmp_path, skills_dir=tmp_path / 'skills', tools_dir=tmp_path / 'tools')
    tool_root = tmp_path / 'tools' / 'demo_tool'
    main_root = tool_root / 'main'
    main_root.mkdir(parents=True)
    (main_root / 'tool.py').write_text('def build(runtime):\n    return None\n', encoding='utf-8')

    class _PlainHandler:
        async def execute(self, **kwargs):
            return 'ok'

    class _RerunnableHandler(_PlainHandler):
        rerun_safe = True

    manifest = {
        'schema_version': 1,
        'kind': 'tool',
        'name': 'demo_tool',
        'description': 'Demo tool',
    }
    (tool_root / 'resource.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')
    descriptor = registry.build_tool_descriptor(tool_root)
    assert descriptor is not None

    assert ManifestBackedTool(descriptor, _PlainHandler()).rerun_safe is False
    assert EmbeddedMCPTool(descriptor, _PlainHandler()).rerun_safe is False

    manifest['recovery_policy'] = {'rerun_safe': True}
    (tool_root / 'resource.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')
    declared = registry.build_tool_descriptor(tool_root)
    assert declared is not None
    assert ManifestBackedTool(declared, _PlainHandler()).rerun_safe is True
    assert EmbeddedMCPTool(declared, _PlainHandler()).rerun_safe is True

    # handler 代码级声明同样生效，无需清单参与
    assert ManifestBackedTool(descriptor, _RerunnableHandler()).rerun_safe is True


def test_task_runtime_resource_tools_are_self_describing_and_not_host_wrapped():
    # 一层形状下工具 id 就是执行器名，族名与动作 id 都不再是合同的一部分；
    # 目录名（*_cn）与工具 id 的对应关系由这张表钉住。
    expected = {
        'create_async_task_cn': 'create_async_task',
        'perf_inspect_cn': 'perf_inspect',
        'task_delete_cn': 'task_delete',
        'task_failed_nodes_cn': 'task_failed_nodes',
        'task_fetch_cn': 'task_list',
        'task_node_detail_cn': 'task_node_detail',
        'task_progress_cn': 'task_progress',
        'task_stats_cn': 'task_stats',
        'task_summary_cn': 'task_summary',
    }
    tool_ids: list[str] = []
    for tool_dir_name, tool_id in expected.items():
        manifest = yaml.safe_load((TOOLS_ROOT / tool_dir_name / 'resource.yaml').read_text(encoding='utf-8'))
        governance = manifest.get('governance') or {}

        assert manifest['name'] == tool_id
        # 原来靠 family=task_runtime + 不同 action id 区分这批工具；现在每条记录
        # 自己就是一个工具，区分靠的是互不相同的 tool_id。
        assert 'family' not in governance, f'{tool_dir_name}.governance still declares a family'
        assert 'actions' not in governance, f'{tool_dir_name}.governance still declares actions'
        assert str(governance.get('display_name') or '').strip(), f'{tool_dir_name} has no governance display name'
        assert set(governance.get('allowed_roles') or []) <= GOVERNANCE_ACTOR_ROLES
        tool_ids.append(tool_id)

    assert len(set(tool_ids)) == len(tool_ids), 'task runtime tools collapsed onto the same tool_id'

    for tool_dir_name in expected:
        tool_source = (TOOLS_ROOT / tool_dir_name / 'main' / 'tool.py').read_text(encoding='utf-8')
        assert 'main.service.runtime_service' not in tool_source


def test_task_runtime_resource_tools_do_not_depend_on_host_governance_entries():
    hosted = {
        'create_async_task',
        'perf_inspect',
        'task_delete',
        'task_failed_nodes',
        'task_list',
        'task_node_detail',
        'task_progress',
        'task_stats',
        'task_summary',
    }
    assert hosted.isdisjoint(DEFAULT_TOOL_GOVERNANCE)


def test_skill_installer_method_description_matches_runtime_strategy():
    manifest = yaml.safe_load((TOOLS_ROOT / 'skill-installer' / 'resource.yaml').read_text(encoding='utf-8'))
    method_description = manifest['parameters']['properties']['method']['description']
    assert '涓' not in method_description
    assert '鍙' not in method_description
    assert 'auto_prefer' in method_description
    assert 'git sparse checkout' in method_description


def test_selected_tool_manifests_do_not_contain_known_mojibake_tokens() -> None:
    manifest_paths = [
        TOOLS_ROOT / 'cron' / 'resource.yaml',
        TOOLS_ROOT / 'model_config' / 'resource.yaml',
        TOOLS_ROOT / 'skill-installer' / 'resource.yaml',
        TOOLS_ROOT / 'web_fetch' / 'resource.yaml',
        TOOLS_ROOT / 'create_async_task_cn' / 'resource.yaml',
        TOOLS_ROOT / 'task_stats_cn' / 'resource.yaml',
    ]
    bad_tokens = ('銆', '锛', '€', '缁窇', '鍒涘缓寮傛', '浠诲姟缁熻')

    for manifest_path in manifest_paths:
        text = manifest_path.read_text(encoding='utf-8')
        for token in bad_tokens:
            assert token not in text, f'{manifest_path} still contains mojibake token: {token}'


def test_tool_result_inline_full_flag_defaults_false_and_mirrors_manifest_metadata(tmp_path):
    registry = ResourceRegistry(workspace=tmp_path, skills_dir=tmp_path / 'skills', tools_dir=tmp_path / 'tools')
    tool_root = tmp_path / 'tools' / 'demo_tool'
    main_root = tool_root / 'main'
    main_root.mkdir(parents=True)
    (main_root / 'tool.py').write_text('def build(runtime):\n    return None\n', encoding='utf-8')

    manifest = {
        'schema_version': 1,
        'kind': 'tool',
        'name': 'demo_tool',
        'description': 'Demo tool',
    }
    (tool_root / 'resource.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')

    descriptor = registry.build_tool_descriptor(tool_root)

    assert descriptor is not None
    assert descriptor.tool_result_inline_full is False
    assert descriptor.metadata['tool_result_inline_full'] is False

    manifest['tool_result_inline_full'] = True
    (tool_root / 'resource.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')

    descriptor = registry.build_tool_descriptor(tool_root)

    assert descriptor is not None
    assert descriptor.tool_result_inline_full is True
    assert descriptor.metadata['tool_result_inline_full'] is True


def test_callable_tool_requires_explicit_result_delivery_contract_when_not_inline_full(tmp_path):
    registry = ResourceRegistry(workspace=tmp_path, skills_dir=tmp_path / 'skills', tools_dir=tmp_path / 'tools')
    tool_root = tmp_path / 'tools' / 'demo_tool'
    main_root = tool_root / 'main'
    main_root.mkdir(parents=True)
    (main_root / 'tool.py').write_text('def build(runtime):\n    return None\n', encoding='utf-8')

    manifest = {
        'schema_version': 1,
        'kind': 'tool',
        'name': 'demo_tool',
        'description': 'Demo tool',
    }
    (tool_root / 'resource.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')

    descriptor = registry.build_tool_descriptor(tool_root)

    assert descriptor is not None
    assert descriptor.available is False
    assert any('tool_result_delivery_contract' in str(item or '') for item in descriptor.errors)

    manifest['tool_result_delivery_contract'] = 'runtime_managed'
    (tool_root / 'resource.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')

    descriptor = registry.build_tool_descriptor(tool_root)

    assert descriptor is not None
    assert descriptor.available is True
    assert descriptor.metadata['tool_result_delivery_contract'] == 'runtime_managed'


def test_preview_with_ref_contract_requires_output_ref_paths(tmp_path):
    registry = ResourceRegistry(workspace=tmp_path, skills_dir=tmp_path / 'skills', tools_dir=tmp_path / 'tools')
    tool_root = tmp_path / 'tools' / 'demo_tool'
    main_root = tool_root / 'main'
    main_root.mkdir(parents=True)
    (main_root / 'tool.py').write_text('def build(runtime):\n    return None\n', encoding='utf-8')

    manifest = {
        'schema_version': 1,
        'kind': 'tool',
        'name': 'demo_tool',
        'description': 'Demo tool',
        'tool_result_delivery_contract': 'preview_with_ref',
    }
    (tool_root / 'resource.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')

    descriptor = registry.build_tool_descriptor(tool_root)

    assert descriptor is not None
    assert descriptor.available is False
    assert any('tool_result_output_ref_paths' in str(item or '') for item in descriptor.errors)

    manifest['tool_result_output_ref_paths'] = ['output_ref']
    (tool_root / 'resource.yaml').write_text(yaml.safe_dump(manifest, sort_keys=False), encoding='utf-8')

    descriptor = registry.build_tool_descriptor(tool_root)

    assert descriptor is not None
    assert descriptor.available is True
    assert descriptor.metadata['tool_result_output_ref_paths'] == ['output_ref']
