from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import shutil
import threading
import time
from contextlib import contextmanager
from inspect import isawaitable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from loguru import logger

from g3ku import audit_events
from g3ku.config.loader import load_config, save_config
from g3ku.config.model_manager import _UNSET, VALID_SCOPES, ModelManager
from g3ku.config.schema import (
    Config,
    ExternalApiTokenConfig,
    _normalize_external_token_id,
    normalize_external_token_id_for_create,
)
from g3ku.deployment.data_root import data_root, resource_workspace
from g3ku.resources import get_shared_resource_manager
from g3ku.resources.models import ResourceKind
from g3ku.resources.retired_schemas import record_tool_schema
from g3ku.runtime.core_tools import configured_core_tools, resolve_core_tool_targets
from g3ku.runtime.session_trust import GATEWAY_SENDER_ID
from g3ku.security import content_policy as content_policy_store
from g3ku.shells.web import get_agent, is_no_ceo_model_configured_error, refresh_web_agent_runtime
from g3ku.stickers import admin as sticker_admin
from g3ku.stickers import catalog as sticker_catalog
from g3ku.stickers import registry as sticker_registry
from g3ku.utils.retry_keywords import split_retry_keywords
from main.governance import (
    GovernanceStore,
    MainRuntimePolicyEngine,
    MainRuntimeResourceRegistry,
    PermissionSubject,
    list_effective_skill_ids,
    list_effective_tool_names,
)
from main.governance.exec_tool_policy import (
    exec_tool_supports_execution_mode,
    merge_exec_execution_mode_metadata,
)
from main.governance.operator_actions import (
    AUDIENCE_ALL,
    AUDIENCE_FRONTDOOR,
    memory_scope,
    session_scope,
)
from main.governance.review_policy import (
    GOVERNANCE_MODE_META_KEY,
    GOVERNANCE_MODE_UPDATED_AT_META_KEY,
    resolve_review_free_tool_ids,
    review_mode_from_enabled,
    write_review_free_tool_ids,
)
from main.governance.roles import normalize_public_allowed_roles
from main.governance.tool_context import build_tool_toolskill_payload
from main.protocol import now_iso
from main.storage.sqlite_store import SQLiteTaskStore

router = APIRouter()

MEMORY_NOTE_REF_RE = re.compile(r"^note_[a-z0-9_]+$")
# The memory block shows a derived handle instead of the file name, so the read surface
# accepts both. Writing a note still requires the real name: a handle is not a target an
# operator chose, it is a token a reader was handed.
MEMORY_NOTE_HANDLE_RE = re.compile(r"^[nc][0-9a-f]{5}$")



def _service():
    agent = get_agent()
    service = getattr(agent, 'main_task_service', None)
    if service is None:
        raise HTTPException(status_code=503, detail='main_task_service_unavailable')
    return service


def _record_console_action(
    *,
    category: str,
    audience: str,
    scope: str = '',
    action: str,
) -> None:
    """记一条控制台动作供模型侧通知使用；失败只告警，不影响原写入。"""
    try:
        service = _service()
    except Exception:
        return
    recorder = getattr(service, 'record_operator_action', None)
    if not callable(recorder):
        return
    try:
        recorder(category=category, audience=audience, scope=scope, action=action)
    except Exception as exc:  # noqa: BLE001 - 通知不是写操作的前置条件
        logger.warning('operator action record failed: {}', exc)


def _llm_facade():
    return ModelManager.load_facade()


def _llm_binding_create_error_detail(exc: Exception) -> dict[str, Any] | str:
    message = str(exc or '').strip()
    prefix = 'Model key already exists:'
    if message.startswith(prefix):
        duplicate_key = message[len(prefix):].strip()
        return {
            'code': 'llm_binding_key_exists',
            'message': '模型ID已存在，请使用其他模型ID。',
            'data': {'key': duplicate_key},
        }
    return message




def _resolve_workspace_relative_path(workspace: Path, raw_path: str | Path | None, *, fallback: str) -> Path:
    candidate = Path(str(raw_path or fallback))
    if not candidate.is_absolute():
        candidate = Path(workspace) / candidate
    return candidate.resolve(strict=False)


class _ResourceDeleteBlockedError(ValueError):
    def __init__(
        self,
        *,
        code: str,
        message: str,
        resource_kind: str,
        resource_id: str,
        usage: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.payload = {
            'code': str(code or '').strip(),
            'message': str(message or '').strip(),
            'resource_kind': str(resource_kind or '').strip(),
            'resource_id': str(resource_id or '').strip(),
            'usage': dict(usage or {}),
        }


class _ResourceMutationBlockedError(ValueError):
    def __init__(
        self,
        *,
        code: str,
        message: str,
        resource_kind: str,
        resource_id: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.payload = {
            'code': str(code or '').strip(),
            'message': str(message or '').strip(),
            'resource_kind': str(resource_kind or '').strip(),
            'resource_id': str(resource_id or '').strip(),
            'details': dict(details or {}),
        }


class _StandaloneResourceService:
    def __init__(self, cfg: Config):
        self._cfg = cfg
        self._workspace = resource_workspace()
        self._resource_manager = get_shared_resource_manager(self._workspace, app_config=cfg)
        self._resource_manager.start()
        self._resource_manager.reload_now(trigger='admin_resource_read')
        runtime_store_path = _resolve_workspace_relative_path(
            data_root(),
            getattr(cfg.main_runtime, 'store_path', None),
            fallback='.g3ku/main-runtime/runtime.sqlite3',
        )
        governance_path = _resolve_workspace_relative_path(
            data_root(),
            getattr(cfg.main_runtime, 'governance_store_path', None),
            fallback='.g3ku/main-runtime/governance.sqlite3',
        )
        self._task_store = SQLiteTaskStore(runtime_store_path)
        self._governance_store = GovernanceStore(governance_path)
        self.resource_registry = MainRuntimeResourceRegistry(
            workspace_root=self._workspace,
            store=self._governance_store,
            resource_manager=self._resource_manager,
        )
        self.resource_registry.refresh_from_current_resources()
        self.policy_engine = MainRuntimePolicyEngine(
            store=self._governance_store,
            resource_registry=self.resource_registry,
        )
        self.policy_engine.sync_default_role_policies()

    def close(self) -> None:
        self._task_store.close()
        self._governance_store.close()

    def list_skill_resources(self) -> list[Any]:
        return list(self.resource_registry.list_skill_resources())

    def get_skill_resource(self, skill_id: str):
        return self.resource_registry.get_skill_resource(str(skill_id or '').strip())

    def list_skill_files(self, skill_id: str) -> dict[str, str]:
        return {
            file_key: str(path)
            for file_key, path in self.resource_registry.skill_file_map(str(skill_id or '').strip()).items()
        }

    def read_skill_file(self, skill_id: str, file_key: str) -> str:
        path = self.resource_registry.skill_file_map(str(skill_id or '').strip()).get(str(file_key or '').strip())
        if path is None:
            raise ValueError('editable_file_not_allowed')
        return path.read_text(encoding='utf-8')

    def _configured_core_tool_entries(self) -> list[str]:
        return configured_core_tools(resource_manager=self._resource_manager)

    @staticmethod
    def _bool_env(name: str, *, default: bool) -> bool:
        raw = str(os.getenv(name, '') or '').strip().lower()
        if not raw:
            return bool(default)
        return raw not in {'0', 'false', 'no', 'off'}

    def _core_tool_resolution(self):
        return resolve_core_tool_targets(
            self._configured_core_tool_entries(),
            list(self.resource_registry.list_tools()),
        )

    def _raw_tool(self, tool_id: str):
        return self.resource_registry.get_tool(str(tool_id or '').strip())

    def _decorate_tool(self, record):
        if record is None:
            return None
        resolution = self._core_tool_resolution()
        metadata = dict(getattr(record, 'metadata', {}) or {})
        metadata['repair_required'] = bool(getattr(record, 'callable', True)) and not bool(getattr(record, 'available', True))
        return record.model_copy(
            update={
                'is_core': str(getattr(record, 'tool_id', '') or '').strip() in resolution.tool_ids,
                'metadata': metadata,
            }
        )

    def list_tool_resources(self) -> list[Any]:
        return [self._decorate_tool(item) for item in self.resource_registry.list_tools()]

    def get_tool(self, tool_id: str):
        return self._decorate_tool(self._raw_tool(tool_id))

    def get_governance_mode(self) -> dict[str, Any]:
        enabled = self._governance_store.get_bool_meta(GOVERNANCE_MODE_META_KEY, default=False)
        review_free, customized = resolve_review_free_tool_ids(
            self._governance_store,
            list(self.list_visible_tools(actor_role='ceo', session_id='web:shared') or []),
        )
        return {
            'enabled': bool(enabled),
            'mode': review_mode_from_enabled(enabled),
            'whitelist_tools': review_free,
            'whitelist_customized': bool(customized),
            'updated_at': str(self._governance_store.get_meta(GOVERNANCE_MODE_UPDATED_AT_META_KEY) or ''),
        }

    def update_governance_mode(
        self,
        *,
        enabled: bool | None = None,
        whitelist_tools: list[Any] | None = None,
    ) -> dict[str, Any]:
        if enabled is not None:
            self._governance_store.set_bool_meta(GOVERNANCE_MODE_META_KEY, bool(enabled))
        if whitelist_tools is not None:
            write_review_free_tool_ids(self._governance_store, whitelist_tools)
        self._governance_store.set_meta(GOVERNANCE_MODE_UPDATED_AT_META_KEY, now_iso())
        return self.get_governance_mode()

    def get_tool_toolskill(self, tool_id: str) -> dict[str, Any] | None:
        return build_tool_toolskill_payload(
            tool_id,
            raw_tool_getter=self._raw_tool,
            resource_registry=self.resource_registry,
            resource_manager=self._resource_manager,
        )

    def _subject(self, *, actor_role: str, session_id: str, task_id: str | None = None, node_id: str | None = None) -> PermissionSubject:
        return PermissionSubject(
            user_key=session_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            actor_role=actor_role,
        )

    def list_effective_tool_names(self, *, actor_role: str, session_id: str) -> list[str]:
        supported = sorted(self._resource_manager.tool_instances().keys())
        return list_effective_tool_names(
            subject=self._subject(actor_role=actor_role, session_id=session_id),
            supported_tool_names=supported,
            resource_registry=self.resource_registry,
            policy_engine=self.policy_engine,
        )

    def list_visible_skill_resources(self, *, actor_role: str, session_id: str):
        visible_ids = set(
            list_effective_skill_ids(
                subject=self._subject(actor_role=actor_role, session_id=session_id),
                available_skill_ids=[item.skill_id for item in self.resource_registry.list_skill_resources()],
                policy_engine=self.policy_engine,
            )
        )
        return [item for item in self.resource_registry.list_skill_resources() if item.skill_id in visible_ids]

    def list_visible_tools(self, *, actor_role: str, session_id: str):
        visible_names = set(self.list_effective_tool_names(actor_role=actor_role, session_id=session_id))
        subject = self._subject(actor_role=actor_role, session_id=session_id)
        tools = []
        for record in self.resource_registry.list_tools():
            if not bool(getattr(record, 'agent_visible', True)):
                continue
            decision = self.policy_engine.evaluate_tool(subject=subject, tool_id=record.tool_id)
            if decision.allowed and (not bool(getattr(record, 'callable', True)) or record.tool_id in visible_names):
                tools.append(record)
        return tools

    def capture_resource_tree_state(self) -> dict[str, dict[str, str]]:
        return self._resource_manager.capture_resource_tree_state()

    def refresh_resource_paths(
        self,
        paths: list[str | Path],
        *,
        trigger: str = 'path-change',
        session_id: str = 'web:shared',
    ) -> dict[str, Any]:
        self._resource_manager.refresh_paths(list(paths or []), trigger=trigger)
        skills, tools = self.resource_registry.refresh_from_current_resources()
        self.policy_engine.sync_default_role_policies()
        return {'ok': True, 'session_id': session_id, 'skills': len(skills), 'tools': len(tools)}

    def refresh_changed_resources(
        self,
        before_state: dict[str, dict[str, str]] | None,
        *,
        trigger: str = 'path-change',
        session_id: str = 'web:shared',
    ) -> dict[str, Any]:
        self._resource_manager.refresh_changed_tree_state(before_state, trigger=trigger)
        skills, tools = self.resource_registry.refresh_from_current_resources()
        self.policy_engine.sync_default_role_policies()
        return {'ok': True, 'session_id': session_id, 'skills': len(skills), 'tools': len(tools)}

    def write_skill_file(self, skill_id: str, file_key: str, content: str, *, session_id: str = 'web:shared') -> dict[str, Any]:
        path = self.resource_registry.skill_file_map(str(skill_id or '').strip()).get(str(file_key or '').strip())
        if path is None:
            raise ValueError('editable_file_not_allowed')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(content or ''), encoding='utf-8')
        self.refresh_resource_paths([path], trigger='skill-file-write', session_id=session_id)
        return {'skill_id': str(skill_id or '').strip(), 'file_key': str(file_key or '').strip(), 'path': str(path)}

    async def write_skill_file_async(
        self,
        skill_id: str,
        file_key: str,
        content: str,
        *,
        session_id: str = 'web:shared',
    ) -> dict[str, Any]:
        item = self.write_skill_file(skill_id, file_key, content, session_id=session_id)
        item['catalog_synced'] = False
        return item

    def _workspace_root(self) -> Path:
        return self._workspace

    def _resource_base_dir(self, kind: ResourceKind) -> Path:
        registry = getattr(self._resource_manager, '_registry', None)
        if kind is ResourceKind.SKILL:
            candidate = getattr(registry, 'skills_dir', None)
            fallback = self._workspace_root() / 'skills'
        else:
            candidate = getattr(registry, 'tools_dir', None)
            fallback = self._workspace_root() / 'tools'
        return Path(candidate or fallback).resolve(strict=False)

    @staticmethod
    def _is_relative_to(path: Path, base: Path) -> bool:
        try:
            path.relative_to(base)
        except ValueError:
            return False
        return True

    def _resolve_workspace_path(self, raw_path: str | Path | None) -> Path:
        path = Path(raw_path or '').expanduser()
        if not path.is_absolute():
            path = self._workspace_root() / path
        return path.resolve(strict=False)

    def _resolve_resource_root(self, raw_path: str | Path | None, *, kind: ResourceKind) -> Path:
        resolved = self._resolve_workspace_path(raw_path)
        base_dir = self._resource_base_dir(kind)
        if not self._is_relative_to(resolved, base_dir):
            raise ValueError(f'{kind.value}_path_outside_workspace')
        if resolved == base_dir:
            raise ValueError(f'{kind.value}_path_invalid')
        return resolved

    def _resource_is_busy(self, kind: ResourceKind, *names: str) -> bool:
        for raw_name in names:
            name = str(raw_name or '').strip()
            if not name:
                continue
            try:
                state = self._resource_manager.busy_state(kind, name)
            except Exception:
                continue
            if bool(getattr(state, 'busy', False)):
                return True
        return False

    @staticmethod
    def _display_role_label(role: str) -> str:
        return {
            'ceo': '主Agent',
            'execution': '执行',
            'inspection': '检验',
        }.get(str(role or '').strip().lower(), str(role or '').strip())

    def _running_task_records(self) -> list[Any]:
        try:
            tasks = self._task_store.list_tasks()
        except Exception:
            return []
        return [
            task
            for task in tasks
            if str(getattr(task, 'status', '') or '').strip().lower() == 'in_progress' and not bool(getattr(task, 'is_paused', False))
        ]

    def _running_ceo_session_ids(self) -> list[str]:
        return []

    def _skill_visible_roles_for_task(self, task: Any, skill_id: str) -> list[str]:
        roles: list[str] = []
        session_id = str(getattr(task, 'session_id', '') or 'web:shared').strip() or 'web:shared'
        for actor_role in ('execution', 'inspection'):
            visible_ids = {
                str(getattr(item, 'skill_id', '') or '').strip()
                for item in self.list_visible_skill_resources(actor_role=actor_role, session_id=session_id)
            }
            if skill_id in visible_ids:
                roles.append(actor_role)
        return roles

    def _tool_visible_roles_for_task(self, task: Any, tool_id: str) -> list[str]:
        roles: list[str] = []
        session_id = str(getattr(task, 'session_id', '') or 'web:shared').strip() or 'web:shared'
        for actor_role in ('execution', 'inspection'):
            visible_ids = {
                str(getattr(item, 'tool_id', '') or '').strip()
                for item in self.list_visible_tools(actor_role=actor_role, session_id=session_id)
            }
            if tool_id in visible_ids:
                roles.append(actor_role)
        return roles

    @classmethod
    def _format_usage_message(
        cls,
        *,
        resource_label: str,
        display_name: str,
        usage: dict[str, list[dict[str, Any]]],
    ) -> str:
        tasks = list(usage.get('tasks') or [])
        blockers: list[str] = []
        if tasks:
            blockers.append(f'{len(tasks)} 个进行中的任务')
        message = f'无法删除{resource_label}“{display_name}”，当前有{"、".join(blockers)}正在使用。'
        previews: list[str] = []
        if tasks:
            task_text = '；'.join(
                (
                    f"{str(item.get('title') or item.get('task_id') or '未命名任务').strip()} ({str(item.get('task_id') or '').strip()})"
                    + (
                        f" / {'、'.join(cls._display_role_label(role) for role in list(item.get('actor_roles') or []))}"
                        if list(item.get('actor_roles') or [])
                        else ''
                    )
                )
                for item in tasks[:3]
            )
            if len(tasks) > 3:
                task_text += f'；等 {len(tasks)} 个'
            previews.append(f'任务：{task_text}')
        return f"{message} {' '.join(previews)}".strip()

    def _skill_usage_summary(self, skill_id: str) -> dict[str, list[dict[str, Any]]]:
        usage: dict[str, list[dict[str, Any]]] = {'tasks': [], 'ceo_sessions': []}
        for task in self._running_task_records():
            actor_roles = self._skill_visible_roles_for_task(task, skill_id)
            if not actor_roles:
                continue
            usage['tasks'].append(
                {
                    'task_id': str(getattr(task, 'task_id', '') or '').strip(),
                    'title': str(getattr(task, 'title', '') or '').strip(),
                    'session_id': str(getattr(task, 'session_id', '') or '').strip(),
                    'actor_roles': actor_roles,
                }
            )
        return usage

    def _tool_usage_summary(self, tool_id: str) -> dict[str, list[dict[str, Any]]]:
        usage: dict[str, list[dict[str, Any]]] = {'tasks': [], 'ceo_sessions': []}
        for task in self._running_task_records():
            actor_roles = self._tool_visible_roles_for_task(task, tool_id)
            if not actor_roles:
                continue
            usage['tasks'].append(
                {
                    'task_id': str(getattr(task, 'task_id', '') or '').strip(),
                    'title': str(getattr(task, 'title', '') or '').strip(),
                    'session_id': str(getattr(task, 'session_id', '') or '').strip(),
                    'actor_roles': actor_roles,
                }
            )
        return usage

    def _raise_if_skill_in_use(self, skill) -> None:
        target_skill_id = str(getattr(skill, 'skill_id', '') or '').strip()
        display_name = str(getattr(skill, 'display_name', '') or target_skill_id).strip() or target_skill_id
        usage = self._skill_usage_summary(target_skill_id)
        if not usage['tasks']:
            return
        raise _ResourceDeleteBlockedError(
            code='skill_in_use',
            message=self._format_usage_message(resource_label='Skill', display_name=display_name, usage=usage),
            resource_kind='skill',
            resource_id=target_skill_id,
            usage=usage,
        )

    def _raise_if_tool_in_use(self, record) -> None:
        target_tool_id = str(getattr(record, 'tool_id', '') or '').strip()
        display_name = str(getattr(record, 'display_name', '') or target_tool_id).strip() or target_tool_id
        usage = self._tool_usage_summary(target_tool_id)
        if not usage['tasks']:
            return
        raise _ResourceDeleteBlockedError(
            code='tool_in_use',
            message=self._format_usage_message(resource_label='工具', display_name=display_name, usage=usage),
            resource_kind='tool',
            resource_id=target_tool_id,
            usage=usage,
        )

    def _delete_path(self, path: Path, *, deleted_paths: list[str]) -> None:
        if not path.exists():
            return
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            return
        except Exception as exc:
            raise ValueError(f'resource_delete_failed:{path}:{exc}') from exc
        deleted_paths.append(str(path))

    def _collect_workspace_delete_path(
        self,
        raw_path: str | Path | None,
        *,
        delete_paths: set[Path],
        skipped_paths: list[str],
    ) -> None:
        text = str(raw_path or '').strip()
        if not text:
            return
        resolved = self._resolve_workspace_path(text)
        workspace_root = self._workspace_root()
        if not self._is_relative_to(resolved, workspace_root):
            skipped_paths.append(str(resolved))
            return
        if resolved == workspace_root:
            skipped_paths.append(str(resolved))
            return
        delete_paths.add(resolved)

    def delete_skill_resource(self, skill_id: str, *, session_id: str = 'web:shared') -> dict[str, Any]:
        skill = self.get_skill_resource(skill_id)
        if skill is None:
            raise ValueError('skill_not_found')
        target_skill_id = str(skill.skill_id or '').strip()
        self._raise_if_skill_in_use(skill)
        if self._resource_is_busy(ResourceKind.SKILL, target_skill_id):
            raise ValueError('skill_busy')
        before_state = self.capture_resource_tree_state()
        skill_root = self._resolve_resource_root(skill.source_path, kind=ResourceKind.SKILL)
        deleted_paths: list[str] = []
        self._delete_path(skill_root, deleted_paths=deleted_paths)
        refresh_result = self.refresh_changed_resources(
            before_state,
            trigger='skill-delete',
            session_id=session_id,
        )
        self._governance_store.delete_role_policies_for_resource(
            resource_kind='skill',
            resource_id=target_skill_id,
        )
        return {
            'skill_id': target_skill_id,
            'path': str(skill_root),
            'deleted_paths': deleted_paths,
            'resources': refresh_result,
        }

    async def delete_skill_resource_async(self, skill_id: str, *, session_id: str = 'web:shared') -> dict[str, Any]:
        item = self.delete_skill_resource(skill_id, session_id=session_id)
        item['catalog_synced'] = False
        return item

    def update_skill_policy(self, skill_id: str, *, session_id: str = 'web:shared', enabled: bool | None = None, allowed_roles: list[str] | None = None):
        _ = session_id
        skill = self.get_skill_resource(skill_id)
        if skill is None:
            return None
        updated = skill.model_copy(
            update={
                'enabled': skill.enabled if enabled is None else bool(enabled),
                'allowed_roles': list(skill.allowed_roles if allowed_roles is None else allowed_roles),
            }
        )
        self._governance_store.upsert_skill_resource(updated, updated_at=now_iso())
        self.policy_engine.sync_default_role_policies()
        return updated

    def enable_skill(self, skill_id: str, *, session_id: str = 'web:shared'):
        return self.update_skill_policy(skill_id, session_id=session_id, enabled=True)

    def disable_skill(self, skill_id: str, *, session_id: str = 'web:shared'):
        return self.update_skill_policy(skill_id, session_id=session_id, enabled=False)

    def delete_tool_resource(self, tool_id: str, *, session_id: str = 'web:shared') -> dict[str, Any]:
        record = self._raw_tool(tool_id)
        if record is None:
            raise ValueError('tool_not_found')
        target_tool_id = str(record.tool_id or '').strip()
        if target_tool_id in self._core_tool_resolution().tool_ids:
            raise _ResourceMutationBlockedError(
                code='core_tool_delete_forbidden',
                message='Core tools cannot be deleted.',
                resource_kind='tool',
                resource_id=target_tool_id,
            )
        self._raise_if_tool_in_use(record)
        if self._resource_is_busy(ResourceKind.TOOL, target_tool_id):
            raise ValueError('tool_busy')
        # 删除前抄一份 provider 参数表：实例消失后 `tools[]` 仍按原字节发出，缓存待遇与
        # 权限收回对齐。抄不到就放弃（宁可这一跳断一次，也不发假 schema）。
        try:
            instance = dict(self._resource_manager.tool_instances() or {}).get(target_tool_id)
            to_schema = getattr(instance, 'to_model_schema', None)
            if callable(to_schema):
                schema = to_schema()
                if isinstance(schema, dict):
                    record_tool_schema(target_tool_id, schema)
        except Exception:
            pass
        before_state = self.capture_resource_tree_state()
        delete_paths: set[Path] = set()
        skipped_paths: list[str] = []
        delete_paths.add(self._resolve_resource_root(record.source_path, kind=ResourceKind.TOOL))
        descriptor = self._resource_manager.get_tool_descriptor(target_tool_id)
        if descriptor is not None:
            delete_paths.add(self._resolve_resource_root(descriptor.root, kind=ResourceKind.TOOL))
            self._collect_workspace_delete_path(
                getattr(descriptor, 'install_dir', None),
                delete_paths=delete_paths,
                skipped_paths=skipped_paths,
            )
        self._collect_workspace_delete_path(
            getattr(record, 'install_dir', None),
            delete_paths=delete_paths,
            skipped_paths=skipped_paths,
        )
        deleted_paths: list[str] = []
        for path in sorted(delete_paths, key=lambda item: (len(str(item)), str(item)), reverse=True):
            self._delete_path(path, deleted_paths=deleted_paths)
        refresh_result = self.refresh_changed_resources(
            before_state,
            trigger='tool-delete',
            session_id=session_id,
        )
        self._governance_store.delete_role_policies_for_resource(
            resource_kind='tool',
            resource_id=target_tool_id,
        )
        return {
            'tool_id': target_tool_id,
            'path': str(self._resolve_resource_root(record.source_path, kind=ResourceKind.TOOL)),
            'deleted_paths': deleted_paths,
            'skipped_paths': skipped_paths,
            'resources': refresh_result,
        }

    async def delete_tool_resource_async(self, tool_id: str, *, session_id: str = 'web:shared') -> dict[str, Any]:
        item = self.delete_tool_resource(tool_id, session_id=session_id)
        item['catalog_synced'] = False
        return item

    def update_tool_policy(
        self,
        tool_id: str,
        *,
        session_id: str = 'web:shared',
        enabled: bool | None = None,
        allowed_roles: list[str] | None = None,
        execution_mode: str | None = None,
    ):
        _ = session_id
        record = self._raw_tool(tool_id)
        if record is None:
            return None
        target_tool_id = str(getattr(record, 'tool_id', '') or '').strip()
        if allowed_roles is not None and str(getattr(record, 'admin_mode', 'editable') or 'editable') == 'readonly_system':
            normalized_roles = normalize_public_allowed_roles([str(role) for role in list(allowed_roles or [])])
            current_roles = normalize_public_allowed_roles(list(getattr(record, 'allowed_roles', []) or []))
            if normalized_roles != current_roles:
                raise _ResourceMutationBlockedError(
                    code='tool_readonly',
                    message='Readonly system tools cannot be edited.',
                    resource_kind='tool',
                    resource_id=target_tool_id,
                )
        if execution_mode is not None and not exec_tool_supports_execution_mode(target_tool_id):
            raise _ResourceMutationBlockedError(
                code='tool_execution_mode_unsupported',
                message='execution_mode is only supported for exec.',
                resource_kind='tool',
                resource_id=target_tool_id,
            )
        next_roles = (
            list(getattr(record, 'allowed_roles', []) or [])
            if allowed_roles is None
            else normalize_public_allowed_roles([str(role) for role in list(allowed_roles or [])])
        )
        updated = record.model_copy(
            update={
                'enabled': record.enabled if enabled is None else bool(enabled),
                'allowed_roles': next_roles,
                'metadata': merge_exec_execution_mode_metadata(
                    getattr(record, 'metadata', {}) or {},
                    execution_mode=execution_mode,
                ),
            }
        )
        self._governance_store.upsert_tool(updated, updated_at=now_iso())
        self.policy_engine.sync_default_role_policies()
        return self.get_tool(target_tool_id)

    def enable_tool(self, tool_id: str, *, session_id: str = 'web:shared'):
        return self.update_tool_policy(tool_id, session_id=session_id, enabled=True)

    def disable_tool(self, tool_id: str, *, session_id: str = 'web:shared'):
        return self.update_tool_policy(tool_id, session_id=session_id, enabled=False)

    def reload_resources(self, *, session_id: str = 'web:shared') -> dict[str, Any]:
        self._resource_manager.reload_now(trigger='manual')
        skills, tools = self.resource_registry.refresh_from_current_resources()
        self.policy_engine.sync_default_role_policies()
        return {'ok': True, 'session_id': session_id, 'skills': len(skills), 'tools': len(tools)}

    async def reload_resources_async(self, *, session_id: str = 'web:shared') -> dict[str, Any]:
        result = self.reload_resources(session_id=session_id)
        result['catalog'] = {'created': 0, 'updated': 0, 'removed': 0}
        return result


@contextmanager
def _resource_service():
    try:
        yield _service()
        return
    except Exception as exc:
        if not is_no_ceo_model_configured_error(exc):
            raise
    service = _StandaloneResourceService(load_config())
    try:
        yield service
    finally:
        service.close()


def _resource_delete_http_error(exc: ValueError) -> HTTPException:
    payload = getattr(exc, 'payload', None)
    if isinstance(payload, dict):
        code = str(payload.get('code') or '').strip()
        if code in {'skill_not_found', 'tool_not_found'}:
            status_code = 404
        elif code in {
            'skill_busy',
            'tool_busy',
            'skill_in_use',
            'tool_in_use',
            'core_tool_disable_forbidden',
            'core_tool_delete_forbidden',
            'core_tool_ceo_visibility_required',
            'tool_action_readonly',
        }:
            status_code = 409
        else:
            status_code = 400
        return HTTPException(status_code=status_code, detail=payload)
    detail = str(exc)
    status_code = 404 if detail in {'skill_not_found', 'tool_not_found'} else 409 if detail in {'skill_busy', 'tool_busy'} else 400
    return HTTPException(status_code=status_code, detail=detail)


async def _refresh_runtime(reason: str, *, force_memory_sync: bool = False) -> None:
    web_refreshed = False
    try:
        await refresh_web_agent_runtime(force=True, reason=reason, force_memory_sync=force_memory_sync)
        web_refreshed = True
    except Exception as exc:
        if is_no_ceo_model_configured_error(exc) or str(exc or '').strip() == 'project is locked':
            return
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'web_runtime_refresh_failed',
                'saved': True,
                'web_refreshed': False,
                'worker_refresh_acked': False,
                'reason': reason,
                'error': str(exc or 'web_runtime_refresh_failed').strip() or 'web_runtime_refresh_failed',
            },
        ) from exc
    try:
        service = _service()
    except HTTPException as exc:
        _ = exc
        return
    except Exception:
        return
    if str(getattr(service, 'execution_mode', '') or '').strip().lower() != 'web':
        return
    if not bool(getattr(service, 'is_worker_online', lambda **kwargs: False)()):
        return
    try:
        await service.request_worker_runtime_refresh(reason=reason)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'worker_runtime_refresh_failed',
                'saved': True,
                'web_refreshed': web_refreshed,
                'worker_refresh_acked': False,
                'reason': reason,
                'error': str(exc or 'worker_runtime_refresh_failed').strip() or 'worker_runtime_refresh_failed',
            },
        ) from exc


async def _refresh_runtime_after_save(reason: str, *, force_memory_sync: bool = False) -> dict[str, Any]:
    status: dict[str, Any] = {
        'saved': True,
        'web_refreshed': False,
        'worker_refresh_requested': False,
        'worker_refresh_acked': False,
        'worker_refresh_command_id': '',
        'worker_refresh_status': 'skipped',
        'reason': str(reason or '').strip() or 'runtime_refresh',
    }
    try:
        await refresh_web_agent_runtime(force=True, reason=status['reason'], force_memory_sync=force_memory_sync)
        status['web_refreshed'] = True
    except Exception as exc:
        if is_no_ceo_model_configured_error(exc) or str(exc or '').strip() == 'project is locked':
            return status
        status['error'] = str(exc or 'web_runtime_refresh_failed').strip() or 'web_runtime_refresh_failed'
        status['code'] = 'web_runtime_refresh_failed'
        return status
    try:
        service = _service()
    except HTTPException as exc:
        _ = exc
        return status
    except Exception:
        return status
    if str(getattr(service, 'execution_mode', '') or '').strip().lower() != 'web':
        status['worker_refresh_requested'] = True
        status['worker_refresh_acked'] = True
        status['worker_refresh_status'] = 'completed'
        return status
    if not bool(getattr(service, 'is_worker_online', lambda **kwargs: False)()):
        status['worker_refresh_status'] = 'offline'
        return status
    try:
        refresh_status = dict(getattr(service, 'enqueue_worker_runtime_refresh')(reason=status['reason']) or {})
    except Exception as exc:
        status['worker_refresh_status'] = 'failed'
        status['code'] = 'worker_runtime_refresh_enqueue_failed'
        status['error'] = str(exc or 'worker_runtime_refresh_enqueue_failed').strip() or 'worker_runtime_refresh_enqueue_failed'
        return status
    status.update({
        'worker_refresh_requested': bool(refresh_status.get('worker_refresh_requested', True)),
        'worker_refresh_acked': bool(refresh_status.get('worker_refresh_acked', False)),
        'worker_refresh_command_id': str(refresh_status.get('worker_refresh_command_id') or '').strip(),
        'worker_refresh_status': str(refresh_status.get('worker_refresh_status') or ('completed' if refresh_status.get('worker_refresh_acked') else 'pending')).strip() or 'pending',
    })
    if refresh_status.get('error'):
        status['error'] = str(refresh_status.get('error') or '').strip()
    if refresh_status.get('code'):
        status['code'] = str(refresh_status.get('code') or '').strip()
    return status


def _config_summary_probe_status(facade, config_id: str) -> str | None:
    for summary in list(getattr(facade.repository, 'list_summaries', lambda: [])() or []):
        if str(getattr(summary, 'config_id', '') or '').strip() == str(config_id or '').strip():
            return getattr(summary, 'last_probe_status', None)
    return None


def _model_roles(manager: ModelManager) -> dict[str, list[str]]:
    # 候选展开视图，不再代表 fallback 顺序；顺序语义由 `route_entries` 承载。
    return {scope: manager.config.get_role_model_keys(scope) for scope in VALID_SCOPES}


def _model_routes(manager: ModelManager) -> dict[str, list[dict[str, Any]]]:
    return {scope: manager.route_entries_payload(scope) for scope in VALID_SCOPES}


def _load_balance_groups(manager: ModelManager) -> dict[str, Any]:
    return manager.load_balance_groups_payload_view()


def _model_role_iterations(manager: ModelManager) -> dict[str, int]:
    return {scope: manager.config.get_role_max_iterations(scope) for scope in VALID_SCOPES}


def _model_role_concurrency(manager: ModelManager) -> dict[str, int | None]:
    return {scope: manager.config.get_role_max_concurrency(scope) for scope in VALID_SCOPES}


def _model_roles_payload(manager: ModelManager) -> dict[str, Any]:
    return {
        'roles': _model_roles(manager),
        'route_entries': _model_routes(manager),
        'load_balance_groups': _load_balance_groups(manager),
        'role_iterations': _model_role_iterations(manager),
        'role_concurrency': _model_role_concurrency(manager),
    }


def _llm_routes_payload(manager: ModelManager) -> dict[str, Any]:
    return {
        # `routes` 保留为候选展开视图（旧客户端在读）；fallback 顺序看 route_entries。
        'routes': manager.facade.get_routes(manager.config),
        'route_entries': _model_routes(manager),
        'load_balance_groups': _load_balance_groups(manager),
        'role_iterations': _model_role_iterations(manager),
        'role_concurrency': _model_role_concurrency(manager),
    }


def _scope_route_update_kwargs(payload: dict[str, Any] | None) -> dict[str, Any]:
    body = payload if isinstance(payload, dict) else {}
    raw_model_keys = body.get('model_keys')
    if raw_model_keys is None and 'modelKeys' in body:
        raw_model_keys = body.get('modelKeys')
    raw_max_iterations = body.get('max_iterations')
    if raw_max_iterations is None and 'maxIterations' in body:
        raw_max_iterations = body.get('maxIterations')
    raw_max_concurrency = body.get('max_concurrency')
    if raw_max_concurrency is None and 'maxConcurrency' in body and 'max_concurrency' not in body:
        raw_max_concurrency = body.get('maxConcurrency')

    update_kwargs: dict[str, Any] = {}
    if raw_model_keys is not None or 'model_keys' in body or 'modelKeys' in body:
        update_kwargs['model_keys'] = [str(item) for item in raw_model_keys] if raw_model_keys is not None else None
    raw_route_entries = body.get('route_entries')
    if raw_route_entries is None:
        raw_route_entries = body.get('routeEntries')
    if raw_route_entries is not None or 'route_entries' in body or 'routeEntries' in body:
        update_kwargs['route_entries'] = raw_route_entries
    raw_groups = body.get('load_balance_groups')
    if raw_groups is None:
        raw_groups = body.get('loadBalanceGroups')
    if raw_groups is not None or 'load_balance_groups' in body or 'loadBalanceGroups' in body:
        update_kwargs['load_balance_groups'] = raw_groups
    if 'max_iterations' in body or 'maxIterations' in body:
        update_kwargs['max_iterations'] = raw_max_iterations
    if 'max_concurrency' in body or 'maxConcurrency' in body:
        update_kwargs['max_concurrency'] = raw_max_concurrency
    return update_kwargs


def _bulk_scope_route_updates(payload: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    body = payload if isinstance(payload, dict) else {}
    raw_updates = body.get('updates')
    if not isinstance(raw_updates, dict) or not raw_updates:
        raise ValueError('updates must be a non-empty object')
    updates: dict[str, dict[str, Any]] = {}
    for raw_scope, raw_item in raw_updates.items():
        scope = str(raw_scope or '').strip()
        if not scope:
            raise ValueError('scope key must not be empty')
        if not isinstance(raw_item, dict):
            raise ValueError(f'updates.{scope} must be an object')
        updates[scope] = _scope_route_update_kwargs(raw_item)
    return updates


def _main_runtime_settings_payload(cfg: Config) -> dict[str, Any]:
    default_max_depth = max(0, int(getattr(cfg.main_runtime, 'default_max_depth', 1) or 0))
    hard_max_depth = max(default_max_depth, int(getattr(cfg.main_runtime, 'hard_max_depth', default_max_depth) or default_max_depth))
    return {
        'task_defaults': {'max_depth': default_max_depth},
        'main_runtime': {
            'default_max_depth': default_max_depth,
            'hard_max_depth': hard_max_depth,
        },
    }


def _normalized_main_runtime_default_depth(cfg: Config, payload: dict[str, Any] | None) -> int:
    source = payload if isinstance(payload, dict) else {}
    raw_depth = source.get('max_depth', source.get('maxDepth', getattr(cfg.main_runtime, 'default_max_depth', 1)))
    try:
        requested = int(raw_depth)
    except (TypeError, ValueError):
        requested = int(getattr(cfg.main_runtime, 'default_max_depth', 1) or 1)
    return max(0, requested)


@router.get('/main-runtime/settings')
async def get_main_runtime_settings():
    cfg = load_config()
    return {'ok': True, **_main_runtime_settings_payload(cfg)}


@router.put('/main-runtime/settings')
async def update_main_runtime_settings(payload: dict | None = Body(default=None)):
    cfg = load_config()
    next_depth = _normalized_main_runtime_default_depth(cfg, payload)
    if int(getattr(cfg.main_runtime, 'default_max_depth', 1) or 0) != next_depth:
        cfg.main_runtime.default_max_depth = next_depth
        save_config(cfg)
        await _refresh_runtime('admin_main_runtime_update')
    return {'ok': True, **_main_runtime_settings_payload(cfg)}


def _mask_external_api_token(token: str) -> str:
    raw = str(token or '')
    if not raw:
        return ''
    if len(raw) < 12:
        return '•' * len(raw)
    return f'{raw[:4]}…{raw[-4:]}'


def _entry_trusted_senders(entry: Any) -> list[str]:
    return [
        str(item).strip()
        for item in list(getattr(entry, 'trusted_senders', None) or [])
        if str(item).strip()
    ]


def _is_builtin_qq_token_id(bridge_id: Any) -> bool:
    """这条 `externalApi.tokens` 键属不属于内置官方 QQ 桥（裸名与按号的 `qq-official-<AppID>`）。

    QQ 那条凭证不是操作员签发的外部桥：`QqOfficialService._ensure_bridge_token` 建号时按
    AppID 自动签发，账号的增删/启停/Master 全在「QQ 机器人」那一页，孤儿号的凭证由
    `_disable_orphan_qq_bridge_tokens` 自动停用。所以它不进「外部接入」的 token 列表，
    也不能被手工签发占用（列表把它藏起来之后，一条看不见的有效凭证没人能关）。
    """
    name = str(bridge_id or '').strip().lower()
    return name == _QQ_BRIDGE_TOKEN_PREFIX or name.startswith(f'{_QQ_BRIDGE_TOKEN_PREFIX}-')


def _external_api_payload(cfg: Config) -> dict[str, Any]:
    external_api = cfg.external_api
    items: list[dict[str, Any]] = []
    for bridge_id, entry in dict(getattr(external_api, 'tokens', None) or {}).items():
        if _is_builtin_qq_token_id(bridge_id):
            continue
        token = str(getattr(entry, 'token', '') or '')
        items.append(
            {
                'bridge_id': str(bridge_id),
                'label': str(getattr(entry, 'label', '') or ''),
                'enabled': bool(getattr(entry, 'enabled', True)),
                'has_token': bool(token),
                'token_masked': _mask_external_api_token(token),
                # 作用域只按号裁决，没有继承态。
                'cross_session': bool(getattr(entry, 'cross_session', True)),
                # 「当操作员」= 该桥的会话被认成操作员（档位/记忆/人设/任务同源）。
                'operator': GATEWAY_SENDER_ID in _entry_trusted_senders(entry),
            }
        )
    items.sort(key=lambda item: item['bridge_id'])
    return {
        'enabled': bool(getattr(external_api, 'enabled', False)),
        'event_buffer_size': int(getattr(external_api, 'event_buffer_size', 0) or 0),
        'items': items,
    }


@router.get('/external-api/settings')
async def get_external_api_settings():
    cfg = load_config()
    return {'ok': True, **_external_api_payload(cfg)}


@router.put('/external-api/settings')
async def update_external_api_settings(payload: dict | None = Body(default=None)):
    body = payload if isinstance(payload, dict) else {}
    cfg = load_config()
    if 'enabled' in body:
        cfg.external_api.enabled = bool(body.get('enabled'))
    if 'eventBufferSize' in body or 'event_buffer_size' in body:
        raw = body.get('eventBufferSize', body.get('event_buffer_size'))
        try:
            cfg.external_api.event_buffer_size = max(1, int(raw))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={'code': 'invalid_event_buffer_size'})
    save_config(cfg)
    await _refresh_runtime_after_save('admin_external_api_settings_update')
    return {'ok': True, **_external_api_payload(cfg)}


@router.post('/external-api/tokens')
async def create_external_api_token(payload: dict | None = Body(default=None)):
    body = payload if isinstance(payload, dict) else {}
    raw_bridge_id = str(body.get('bridge_id') or body.get('bridgeId') or '').strip()
    if not raw_bridge_id:
        raise HTTPException(status_code=400, detail={'code': 'bridge_id_required', 'message': '需要桥接标识（bridge_id）'})
    # 不能直接走 normalize：那会把非法输入改写成 "bridge" 并静默建号。
    try:
        bridge_id = normalize_external_token_id_for_create(raw_bridge_id)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'bridge_id_invalid',
                'message': '桥接标识只能用小写字母、数字、- 和 _，且首尾必须是字母或数字',
            },
        ) from None
    if _is_builtin_qq_token_id(bridge_id):
        # 该前缀是内置 QQ 桥的命名空间，且它的凭证不在 token 列表里显示：放行就等于
        # 造一条操作员看不见也没法停用的有效凭证。
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'bridge_id_reserved',
                'message': f'{_QQ_BRIDGE_TOKEN_PREFIX} 前缀归内置 QQ 机器人占用，请换一个桥接标识',
            },
        )
    cfg = load_config()
    tokens = cfg.external_api.tokens or {}
    if bridge_id in tokens:
        raise HTTPException(status_code=409, detail={'code': 'bridge_id_exists', 'message': f'桥接标识 {bridge_id} 已存在'})
    custom_token = str(body.get('token') or '').strip()
    if custom_token:
        if any(str(entry.token or '') == custom_token for entry in tokens.values()):
            raise HTTPException(status_code=409, detail={'code': 'token_exists', 'message': '该 token 已被其他桥接使用，请更换'})
        token = custom_token
    else:
        existing_tokens = {str(entry.token or '') for entry in tokens.values()}
        token = secrets.token_urlsafe(32)
        while token in existing_tokens:
            token = secrets.token_urlsafe(32)
    cfg.external_api.tokens[bridge_id] = ExternalApiTokenConfig(
        token=token,
        label=str(body.get('label') or '').strip(),
        enabled=True,
    )
    save_config(cfg)
    await _refresh_runtime_after_save('admin_external_api_token_create')
    # The plaintext token is returned exactly once; later reads only expose a mask.
    return {'ok': True, 'bridge_id': bridge_id, 'token': token, **_external_api_payload(cfg)}


@router.patch('/external-api/tokens/{bridge_id}')
async def update_external_api_token(bridge_id: str, payload: dict | None = Body(default=None)):
    body = payload if isinstance(payload, dict) else {}
    cfg = load_config()
    key = _normalize_external_token_id(bridge_id)
    entry = (cfg.external_api.tokens or {}).get(key)
    if entry is None:
        raise HTTPException(status_code=404, detail={'code': 'external_token_not_found'})
    if 'label' in body:
        entry.label = str(body.get('label') or '').strip()
    if 'enabled' in body:
        entry.enabled = bool(body.get('enabled'))
    if 'crossSession' in body or 'cross_session' in body:
        raw_cross = body.get('crossSession', body.get('cross_session'))
        if raw_cross is None:
            # 旧的"交回全局裁决"写法：全局档已删，静默折成 False 会悄悄把这一号关掉。
            raise HTTPException(status_code=400, detail={'code': 'invalid_cross_session'})
        entry.cross_session = bool(raw_cross)
    operator_changed = False
    operator_state = GATEWAY_SENDER_ID in _entry_trusted_senders(entry)
    if 'operator' in body:
        want = bool(body.get('operator'))
        if want != operator_state:
            senders = _entry_trusted_senders(entry)
            if want:
                password = str(body.get('unlock_password') or body.get('unlockPassword') or '')
                if not password:
                    raise HTTPException(
                        status_code=403,
                        detail={'code': 'unlock_password_required', 'message': '开启「当操作员」需要项目解锁口令'},
                    )
                from g3ku.security.bootstrap import verify_unlock_password

                if not verify_unlock_password(password):
                    raise HTTPException(
                        status_code=403,
                        detail={'code': 'unlock_password_invalid', 'message': '口令不正确'},
                    )
                senders.append(GATEWAY_SENDER_ID)
            else:
                # 收回权限不要口令：能关的人不该被关在门外。
                senders = [item for item in senders if item != GATEWAY_SENDER_ID]
            entry.trusted_senders = senders
            operator_changed = True
        operator_state = want
    revealed = None
    if bool(body.get('regenerate')):
        revealed = secrets.token_urlsafe(32)
        entry.token = revealed
    save_config(cfg)
    operator_sessions_updated = 0
    operator_sessions_error = ''
    if operator_changed:
        try:
            from g3ku.runtime.external_sessions import get_external_session_registry

            operator_sessions_updated = get_external_session_registry().set_mcp_operator_trust(
                key, operator_state
            )
        except Exception as exc:  # noqa: BLE001 - 配置已保存，响应必须说清会话未切换
            operator_sessions_error = str(exc or 'operator_sessions_update_failed').strip()
    await _refresh_runtime_after_save('admin_external_api_token_update')
    if operator_changed:
        audit_events.emit_audit_event(
            'external_api',
            'warning',
            'operator_grant_changed',
            'external bridge operator grant changed',
            detail={
                'bridge_id': key,
                'operator': operator_state,
                'sessions_updated': operator_sessions_updated,
                'sessions_error': operator_sessions_error,
                'actor': 'operator',
            },
        )
    response = {
        'ok': True,
        'bridge_id': key,
        'operator_sessions_updated': operator_sessions_updated,
        'operator_sessions_error': operator_sessions_error,
        **_external_api_payload(cfg),
    }
    if revealed is not None:
        response['token'] = revealed
    return response


@router.delete('/external-api/tokens/{bridge_id}')
async def delete_external_api_token(bridge_id: str):
    cfg = load_config()
    key = _normalize_external_token_id(bridge_id)
    if key not in (cfg.external_api.tokens or {}):
        raise HTTPException(status_code=404, detail={'code': 'external_token_not_found'})
    del cfg.external_api.tokens[key]
    save_config(cfg)
    await _refresh_runtime_after_save('admin_external_api_token_delete')
    return {'ok': True, **_external_api_payload(cfg)}


_QQ_BRIDGE_TOKEN_PREFIX = 'qq-official'
# QQ 的 openid 是十六进制串；形状校验挡的是把 QQ 号、昵称或整段说明贴进来。
_QQ_OWNER_OPENID_RE = re.compile(r'^[0-9a-fA-F]{16,128}$')


def _normalize_qq_owner_openids(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_items = re.split(r'[,，;；\s]+', value)
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raise HTTPException(status_code=400, detail='owner_openid_invalid')
    owners: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = str(item or '').strip()
        if not text:
            continue
        if not _QQ_OWNER_OPENID_RE.fullmatch(text):
            raise HTTPException(status_code=400, detail='owner_openid_invalid')
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        owners.append(text)
    return owners


def _qq_bridge_id(app_id: str) -> str:
    from g3ku.qq_official.messages import bridge_id_for_app_id

    return bridge_id_for_app_id(app_id)


def _qq_app_id_for_bridge(bridge_id: Any) -> str:
    raw = str(bridge_id or '').strip()
    prefix = f'{_QQ_BRIDGE_TOKEN_PREFIX}-'
    return raw[len(prefix):] if raw.startswith(prefix) else ''


def _mask_qq_openid(value: Any) -> str:
    raw = str(value or '').strip()
    return f'{raw[:6]}…{raw[-4:]}' if len(raw) > 10 else raw


def _qq_dm_peer_id(external_key: Any) -> str:
    """DM 的 external_key 末尾就是对方 openid；不是 QQ 私聊形状时返回空串。"""
    parts = str(external_key or '').strip().split(':')
    peer = ''
    if len(parts) == 3 and parts[0] == 'qq' and parts[1] == 'c2c':
        peer = parts[2]
    elif len(parts) == 4 and parts[0] == 'qq' and parts[1] == 'guilddm':
        peer = parts[3]
    return peer if _QQ_OWNER_OPENID_RE.fullmatch(peer) else ''


def _qq_dm_peer_matches(external_key: Any, sender_id: Any) -> bool:
    peer = _qq_dm_peer_id(external_key)
    return bool(peer) and peer.lower() == str(sender_id or '').strip().lower()


def _parse_qq_sender_number(value: Any) -> int:
    raw = str(value if value is not None else '').strip()
    if not raw.isdigit():
        raise HTTPException(
            status_code=400,
            detail={'code': 'sender_number_invalid', 'message': '编号形如 0002'},
        )
    number = int(raw)
    if number < 2:
        raise HTTPException(
            status_code=400,
            detail={'code': 'sender_number_reserved', 'message': '0001 留给 Master；请填气泡上从 0002 起的编号'},
        )
    return number


def _qq_owner_master_ids() -> frozenset[str]:
    from g3ku.runtime.session_trust import qq_owner_openids

    return qq_owner_openids()


def _qq_owner_session_messages(session_id: str) -> tuple[Any, list[Any]]:
    """渠道会话的注册表条目 + 当前转录，编号必须按同一份转录解析。"""
    from g3ku.runtime.external_sessions import get_external_session_registry

    entry = get_external_session_registry().get_by_session_key(session_id)
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail={
                'code': 'qq_session_not_found',
                'message': '当前打开的会话不是 QQ 渠道会话；先打开要注册的群聊或私聊，再点「注册Master」',
            },
        )
    store = getattr(get_agent(), 'sessions', None)
    if store is None:
        raise HTTPException(
            status_code=503,
            detail={'code': 'session_store_unavailable', 'message': '会话存储还没就绪'},
        )
    session = store.get_or_create(session_id)
    return entry, list(getattr(session, 'messages', None) or [])


def _resolve_qq_sender_number(
    messages: list[Any],
    number: int,
    *,
    master_ids: frozenset[str] = frozenset(),
) -> str:
    """``0002`` 这类会话内编号 → sender id；编号与气泡标签同源（整份转录、首次出现顺序）。"""
    from g3ku.runtime.sender_stamp import sender_number_map

    for sender_id, assigned in sender_number_map(messages, master_ids=master_ids).items():
        if int(assigned) != int(number):
            continue
        candidate = str(sender_id or '').strip()
        if not _QQ_OWNER_OPENID_RE.fullmatch(candidate):
            raise HTTPException(
                status_code=400,
                detail={'code': 'sender_id_not_registerable', 'message': '这个发送者的 id 不是可登记的形状'},
            )
        return candidate
    return ''


def _qq_owner_registration_target(body: dict[str, Any]) -> tuple[Config, Any, str, int, str, bool]:
    session_id = str(body.get('session_id') or body.get('sessionId') or '').strip()
    if not session_id:
        raise HTTPException(
            status_code=400,
            detail={'code': 'session_id_required', 'message': '缺少会话'},
        )
    entry, messages = _qq_owner_session_messages(session_id)
    cfg = load_config()
    app_id = _qq_app_id_for_bridge(getattr(entry, 'bridge_id', ''))
    if not app_id or app_id not in dict(getattr(cfg.qq_bot, 'accounts', None) or {}):
        raise HTTPException(
            status_code=400,
            detail={'code': 'qq_account_not_found', 'message': '这个会话对应的 QQ 号不在配置里'},
        )
    requested_app_id = str(body.get('app_id') or body.get('appId') or '').strip()
    if requested_app_id and requested_app_id != app_id:
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'session_account_mismatch',
                'message': f'当前打开的会话属于 QQ 号 {app_id}，不是 {requested_app_id}',
            },
        )
    from g3ku.runtime.session_trust import is_multi_party_chat

    multi_party = is_multi_party_chat(
        chat_type=getattr(entry, 'chat_type', ''),
        external_key=getattr(entry, 'external_key', ''),
    )
    raw_number = str(body.get('number') if body.get('number') is not None else '').strip()
    auto_number = False
    if raw_number:
        number = _parse_qq_sender_number(raw_number)
        sender_id = _resolve_qq_sender_number(
            messages, number, master_ids=_qq_owner_master_ids()
        )
        if not sender_id:
            raise HTTPException(
                status_code=404,
                detail={
                    'code': 'sender_number_not_found',
                    'message': f'当前会话里没有编号 {number:04d} 的第三方发送者',
                },
            )
    elif multi_party:
        raise HTTPException(
            status_code=400,
            detail={'code': 'sender_number_required', 'message': '群聊注册需要气泡上的发送者编号'},
        )
    else:
        # 私聊的对方就在 external_key 里：直接定位，不让操作员再抄一遍编号。
        # 同一会话里可能还有其它桥自报的发送者（如 MCP 网关），不能按"唯一编号"猜。
        peer = _qq_dm_peer_id(getattr(entry, 'external_key', ''))
        if not peer:
            raise HTTPException(
                status_code=400,
                detail={
                    'code': 'sender_number_required',
                    'message': '无法从会话键定位私聊对方，请填气泡上的编号',
                },
            )
        from g3ku.runtime.sender_stamp import sender_number_map

        numbers = sender_number_map(messages, master_ids=_qq_owner_master_ids())
        number = int(numbers.get(peer, 0))
        sender_id = peer
        auto_number = True
    return cfg, entry, app_id, number, sender_id, auto_number


def _disable_orphan_qq_bridge_tokens(cfg: Config, keep_bridge_ids: set[str]) -> bool:
    """把不再对应任何已配账号的 QQ 桥凭证置为停用（不删除，重新加回同号可复用）。

    留着不停用就等于留一条仍然有效的回环 API 凭证，而它已经没有消费者了。
    """
    changed = False
    for token_id, entry in dict(cfg.external_api.tokens or {}).items():
        if not _is_builtin_qq_token_id(token_id):
            continue
        if str(token_id) in keep_bridge_ids or entry.enabled is False:
            continue
        entry.enabled = False
        changed = True
    return changed


def _qq_bot_payload(cfg: Config) -> dict[str, Any]:
    q = cfg.qq_bot
    states = {str(row.get('bridge_id') or ''): row for row in _qq_bridge_service_states()}
    accounts: list[dict[str, Any]] = []
    for app_id, entry in sorted(dict(q.accounts or {}).items(), key=lambda item: str(item[0])):
        secret = str(getattr(entry, 'app_secret', '') or '')
        bridge_id = _qq_bridge_id(app_id)
        state = states.get(bridge_id) or {}
        try:
            from g3ku.qq_official.group_history import account_history_usage

            history_bytes = int(account_history_usage(app_id))
        except Exception:
            history_bytes = 0
        active_message_state = ''
        try:
            from g3ku.runtime.external_sessions import get_external_session_registry

            active_states = [
                str(getattr(item, 'active_message_state', '') or '')
                for item in get_external_session_registry().list_bridge_sessions(bridge_id)
                if str(getattr(item, 'chat_type', '') or '') in {'group', 'guild'}
            ]
            if 'denied' in active_states:
                active_message_state = 'denied'
            elif 'quota' in active_states:
                active_message_state = 'quota'
        except Exception:
            active_message_state = ''
        accounts.append({
            'app_id': str(app_id),
            'bridge_id': bridge_id,
            'app_secret_masked': _mask_external_api_token(secret),
            'has_secret': bool(secret),
            'sandbox': bool(getattr(entry, 'sandbox', False)),
            'enabled': bool(getattr(entry, 'enabled', True)),
            'label': str(getattr(entry, 'label', '') or ''),
            'owner_openids': list(getattr(entry, 'owner_openids', None) or []),
            'history_bytes': history_bytes,
            'active_message_state': active_message_state,
            'service': {
                'state': str(state.get('state') or 'stopped'),
                'detail': str(state.get('detail') or ''),
            },
        })
    return {'enabled': bool(getattr(q, 'enabled', False)), 'accounts': accounts}


def _qq_bridge_service_states() -> list[dict]:
    from g3ku.shells.web import qq_official_service_statuses

    try:
        return list(qq_official_service_statuses())
    except Exception:
        return []


@router.get('/qq-bot/settings')
async def get_qq_bot_settings():
    cfg = load_config()
    return {'ok': True, **_qq_bot_payload(cfg)}


@router.put('/qq-bot/settings')
async def update_qq_bot_settings(payload: dict | None = Body(default=None)):
    """整表替换 QQ 账号列表；某行 appSecret 传空串表示保留该 AppID 的原密钥。"""
    body = payload if isinstance(payload, dict) else {}
    cfg = load_config()
    q = cfg.qq_bot
    if 'enabled' in body:
        q.enabled = bool(body.get('enabled'))
    raw_accounts = body.get('accounts')
    if isinstance(raw_accounts, list):
        from g3ku.config.schema import QqBotAccountConfig, _normalize_qq_app_id

        next_accounts: dict[str, QqBotAccountConfig] = {}
        for raw in raw_accounts:
            if not isinstance(raw, dict):
                continue
            app_id = _normalize_qq_app_id(raw.get('appId', raw.get('app_id')))
            if not app_id:
                continue
            previous = q.accounts.get(app_id) if isinstance(q.accounts, dict) else None
            owners = (
                _normalize_qq_owner_openids(raw.get('ownerOpenids'))
                if 'ownerOpenids' in raw
                else _normalize_qq_owner_openids(raw.get('owner_openids'))
                if 'owner_openids' in raw
                else list(getattr(previous, 'owner_openids', None) or [])
                if previous is not None
                else []
            )
            if len(owners) > 1:
                raise HTTPException(status_code=400, detail='qq_owner_openids_single_master')
            entry = QqBotAccountConfig(
                app_secret=str(raw.get('appSecret', raw.get('app_secret')) or '').strip(),
                sandbox=bool(raw.get('sandbox', False)),
                enabled=bool(raw.get('enabled', True)),
                label=str(raw.get('label') or '').strip(),
                owner_openids=owners,
            )
            if not entry.app_secret and previous is not None:
                entry.app_secret = str(previous.app_secret or '')
            next_accounts[app_id] = entry
        q.accounts = next_accounts
    keep = {_qq_bridge_id(app_id) for app_id in dict(q.accounts or {})}
    _disable_orphan_qq_bridge_tokens(cfg, keep)
    save_config(cfg)
    await _refresh_runtime_after_save('admin_qq_bot_settings_update')
    return {'ok': True, **_qq_bot_payload(cfg)}


def _qq_group_settings_payload(cfg: Config) -> dict[str, Any]:
    q = cfg.qq_bot
    return {
        'scan_min_minutes': float(getattr(q, 'group_scan_min_minutes', 2.0) or 0.0),
        'scan_max_minutes': float(getattr(q, 'group_scan_max_minutes', 5.0) or 0.0),
        'history_retention_days': int(getattr(q, 'group_history_retention_days', 30) or 30),
        'consumed_retention_days': int(getattr(q, 'group_consumed_retention_days', 7) or 7),
        'history_max_gb': float(getattr(q, 'group_history_max_gb', 2.0) or 2.0),
    }


@router.get('/qq-bot/group-settings')
async def get_qq_group_settings():
    cfg = load_config()
    return {'ok': True, **_qq_group_settings_payload(cfg)}


@router.put('/qq-bot/group-settings')
async def update_qq_group_settings(payload: dict | None = Body(default=None)):
    body = payload if isinstance(payload, dict) else {}
    cfg = load_config()
    q = cfg.qq_bot
    try:
        scan_min = float(body.get('scan_min_minutes', q.group_scan_min_minutes))
        scan_max = float(body.get('scan_max_minutes', q.group_scan_max_minutes))
        history_days = int(body.get('history_retention_days', q.group_history_retention_days))
        consumed_days = int(body.get('consumed_retention_days', q.group_consumed_retention_days))
        max_gb = float(body.get('history_max_gb', q.group_history_max_gb))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail='qq_group_settings_invalid')
    if scan_min < 0 or scan_max < 0 or scan_min > scan_max or scan_max > 1440:
        raise HTTPException(status_code=400, detail='qq_group_scan_range_invalid')
    if not (1 <= history_days <= 365) or not (1 <= consumed_days <= 365):
        raise HTTPException(status_code=400, detail='qq_group_retention_invalid')
    if not (0.1 <= max_gb <= 50.0):
        raise HTTPException(status_code=400, detail='qq_group_history_max_invalid')
    q.group_scan_min_minutes = scan_min
    q.group_scan_max_minutes = scan_max
    q.group_history_retention_days = history_days
    q.group_consumed_retention_days = consumed_days
    q.group_history_max_gb = max_gb
    save_config(cfg)
    await _refresh_runtime_after_save('admin_qq_group_settings_update')
    return {'ok': True, **_qq_group_settings_payload(cfg)}


@router.get('/qq-bot/history/usage')
async def get_qq_group_history_usage(session_id: str = Query(...)):
    sid = str(session_id or '').strip()
    if not sid.startswith('ext:qq-official-'):
        raise HTTPException(status_code=400, detail='qq_group_session_required')
    from g3ku.qq_official.group_history import GroupHistoryStore, group_history_root

    store = GroupHistoryStore(root=group_history_root(sid), session_key=sid)
    return {
        'ok': True,
        'session_id': sid,
        'bytes': int(store.usage_bytes()),
        'messages': len(store.read_messages()),
    }


@router.post('/qq-bot/history/clear')
async def clear_qq_group_history(payload: dict | None = Body(default=None)):
    body = payload if isinstance(payload, dict) else {}
    sid = str(body.get('session_id') or body.get('sessionId') or '').strip()
    if not sid.startswith('ext:qq-official-'):
        raise HTTPException(status_code=400, detail='qq_group_session_required')
    if body.get('confirm') is not True:
        raise HTTPException(status_code=400, detail='confirm_required')
    try:
        from g3ku.runtime.api.external_turns import get_external_turn_service

        service = get_external_turn_service()
        if service.inflight_turn_id_for(sid):
            raise HTTPException(status_code=409, detail='session_busy')
        from g3ku.shells.web import get_web_heartbeat_service

        heartbeat = get_web_heartbeat_service()
        events = getattr(heartbeat, "_events", None) if heartbeat is not None else None
        if events is not None and events.has_events(sid):
            raise HTTPException(status_code=409, detail='session_busy')
    except HTTPException:
        raise
    except Exception:
        pass
    from g3ku.qq_official.group_history import (
        GroupHistoryStore,
        digest_artifact_task_id,
        group_history_root,
    )

    store = GroupHistoryStore(root=group_history_root(sid), session_key=sid)
    removed = int(store.clear())
    artifact_error = ''
    try:
        from g3ku.shells.web import peek_global_agent

        agent = peek_global_agent()
        artifact_store = getattr(getattr(agent, 'main_task_service', None), 'artifact_store', None)
        if artifact_store is not None:
            artifact_store.delete_artifacts_for_task(digest_artifact_task_id(sid))
    except Exception as exc:  # noqa: BLE001 - history clear must not fail on artifact cleanup
        artifact_error = str(exc)[:200]
    return {
        'ok': True,
        'session_id': sid,
        'bytes_removed': removed,
        'artifact_error': artifact_error,
    }


@router.post('/qq-bot/register-owner/preview')
async def preview_qq_bot_owner_registration(payload: dict | None = Body(default=None)):
    """把「气泡上的编号」解析成发送者，供二次确认；不写配置、不要口令。"""
    body = payload if isinstance(payload, dict) else {}
    _cfg, entry, app_id, number, sender_id, auto_number = _qq_owner_registration_target(body)
    from g3ku.runtime.session_trust import chat_type_from_external_key

    chat_type = str(getattr(entry, 'chat_type', '') or '') or chat_type_from_external_key(
        getattr(entry, 'external_key', '')
    )
    return {
        'ok': True,
        'auto_number': auto_number,
        'session': {
            'session_id': str(getattr(entry, 'session_key', '') or ''),
            'bridge_id': str(getattr(entry, 'bridge_id', '') or ''),
            'app_id': app_id,
            'chat_type': chat_type,
            'title': str(getattr(entry, 'title', '') or ''),
        },
        'sender': {
            'number': number,
            'number_label': f'{number:04d}' if number else '',
            'id_masked': _mask_qq_openid(sender_id),
        },
    }


@router.post('/qq-bot/register-owner')
async def register_qq_bot_owner(payload: dict | None = Body(default=None)):
    """按当前会话的发送者编号注册操作员；落盘仍只写 ``ownerOpenids``。"""
    body = payload if isinstance(payload, dict) else {}
    password = str(body.get('unlock_password') or body.get('unlockPassword') or '')
    if not password:
        raise HTTPException(
            status_code=403,
            detail={'code': 'unlock_password_required', 'message': '注册操作员需要项目解锁口令'},
        )
    from g3ku.security.bootstrap import verify_unlock_password

    if not verify_unlock_password(password):
        raise HTTPException(
            status_code=403,
            detail={'code': 'unlock_password_invalid', 'message': '口令不正确'},
        )
    cfg, entry, app_id, number, sender_id, auto_number = _qq_owner_registration_target(body)
    account = cfg.qq_bot.accounts[app_id]
    owners = list(getattr(account, 'owner_openids', None) or [])
    registered = sender_id.lower() not in {str(item).lower() for item in owners}
    if registered and owners:
        raise HTTPException(status_code=409, detail='qq_master_already_registered')
    if registered:
        owners = [sender_id]
        account.owner_openids = owners
        save_config(cfg)
        await _refresh_runtime_after_save('admin_qq_bot_owner_register')
    # 旧 DM 会话的注册表信任是粘性的，只加白名单不会让它变可写；注册本身就是
    # 口令门控的操作员断言，因此同一请求把这条 DM 会话抬到 owner（群聊拒绝）。
    session_trust_upgraded = False
    try:
        from g3ku.runtime.external_sessions import get_external_session_registry
        from g3ku.runtime.session_trust import is_multi_party_chat

        if _qq_dm_peer_matches(
            getattr(entry, 'external_key', ''), sender_id
        ) and not is_multi_party_chat(
            chat_type=getattr(entry, 'chat_type', ''),
            external_key=getattr(entry, 'external_key', ''),
        ):
            session_trust_upgraded = (
                get_external_session_registry().trust_owner(
                    str(getattr(entry, 'session_key', '') or '')
                )
                is not None
            )
    except Exception:
        session_trust_upgraded = False
    if registered or session_trust_upgraded:
        audit_events.emit_audit_event(
            'external_api',
            'warning',
            'qq_owner_registered',
            'QQ operator openid registered from session sender number',
            detail={
                'app_id': app_id,
                'session_id': str(getattr(entry, 'session_key', '') or ''),
                'number': f'{number:04d}' if number else 'auto',
                'sender_id': _mask_qq_openid(sender_id),
                'registered': registered,
                'session_trust_upgraded': session_trust_upgraded,
                'actor': 'operator',
            },
        )
    return {
        'ok': True,
        'registered': registered,
        'session_trust_upgraded': session_trust_upgraded,
        'auto_number': auto_number,
        'app_id': app_id,
        'sender': {
            'number': number,
            'number_label': f'{number:04d}' if number else '',
            'id_masked': _mask_qq_openid(sender_id),
        },
        **_qq_bot_payload(cfg),
    }


@router.post('/qq-bot/master-binding')
async def create_qq_master_binding(payload: dict | None = Body(default=None)):
    """生成一次性 Master 绑定码；明文只在这次响应里出现。"""
    body = payload if isinstance(payload, dict) else {}
    password = str(body.get('unlock_password') or body.get('unlockPassword') or '')
    if not password:
        raise HTTPException(
            status_code=403,
            detail={'code': 'unlock_password_required', 'message': '生成绑定码需要项目解锁口令'},
        )
    from g3ku.security.bootstrap import verify_unlock_password

    if not verify_unlock_password(password):
        raise HTTPException(
            status_code=403,
            detail={'code': 'unlock_password_invalid', 'message': '口令不正确'},
        )
    app_id = str(body.get('app_id') or body.get('appId') or '').strip()
    if not app_id:
        raise HTTPException(status_code=400, detail={'code': 'qq_app_id_required', 'message': '缺少 QQ 号'})
    from g3ku.runtime import qq_master_binding as binding

    try:
        issued = binding.generate_binding(app_id)
    except binding.QqMasterBindingError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={'code': exc.code, 'message': exc.message},
        ) from exc
    audit_events.emit_audit_event(
        'external_api',
        'warning',
        'qq_master_binding_issued',
        'QQ Master one-time binding code issued',
        detail={
            'app_id': app_id,
            'expires_in_seconds': int(issued.get('expires_in_seconds') or 0),
            'actor': 'operator',
        },
    )
    return {'ok': True, **issued}


@router.get('/qq-bot/master-binding/status')
async def get_qq_master_binding_status(app_id: str = Query('')):
    from g3ku.runtime import qq_master_binding as binding

    try:
        state = binding.binding_status(app_id)
    except binding.QqMasterBindingError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={'code': exc.code, 'message': exc.message},
        ) from exc
    return {'ok': True, **state}


@router.post('/qq-bot/unregister-master')
async def unregister_qq_master(payload: dict | None = Body(default=None)):
    """注销 Master：清空该账号全部 owner，DM 会话退回第三方；群聊不变。"""
    body = payload if isinstance(payload, dict) else {}
    app_id = str(body.get('app_id') or body.get('appId') or '').strip()
    if not app_id:
        raise HTTPException(status_code=400, detail={'code': 'qq_app_id_required', 'message': '缺少 QQ 号'})
    from g3ku.runtime import qq_master_binding as binding

    try:
        result = await binding.unregister_master(app_id)
    except binding.QqMasterBindingError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={'code': exc.code, 'message': exc.message},
        ) from exc
    try:
        from g3ku.runtime.api.external_v1 import _publish_ceo_catalog_best_effort

        _publish_ceo_catalog_best_effort()
    except Exception:
        pass
    cfg = load_config()
    return {'ok': True, **result, **_qq_bot_payload(cfg)}


@router.get('/qq-bot/status')
async def get_qq_bot_status():
    return {'ok': True, 'accounts': _qq_bridge_service_states()}


def _qq_runtime_unlocked() -> bool:
    from pathlib import Path

    from g3ku.security.bootstrap import get_bootstrap_security_service

    return bool(get_bootstrap_security_service(Path.cwd()).is_unlocked())


def _ensure_qq_qr_bind_unlocked() -> None:
    """扫码注册要把 AppSecret 写进覆盖层；锁定态下 save_config 会把密钥剥掉且无处
    回填，这扇门必须在任务创建时拦，而不是让操作员扫完码才发现凭据丢了。"""
    if not _qq_runtime_unlocked():
        raise HTTPException(
            status_code=409,
            detail={'code': 'runtime_locked', 'message': '项目已锁定，解锁后再扫码注册'},
        )


@router.post('/qq-bot/qr-bind')
async def create_qq_bot_qr_bind():
    """发起一次 QQ 扫码注册任务；返回端内渲染的二维码与轮询用 task_id。

    凭据由腾讯在扫码授权后加密下发（见 ``g3ku/qq_official/qr_bind.py``），落库
    发生在轮询端点；本端点只创建任务并渲染二维码。"""
    _ensure_qq_qr_bind_unlocked()
    from g3ku.qq_official import qr_bind

    try:
        task = await qr_bind.create_bind_task()
    except qr_bind.QrBindUpstreamError as exc:
        raise HTTPException(
            status_code=502,
            detail={'code': 'qr_bind_upstream_error', 'message': f'QQ 开放平台未接受绑定任务：{exc}'},
        ) from exc
    connect_url = qr_bind.build_connect_url(task.task_id)
    try:
        qr_svg = qr_bind.render_qr_svg_data_url(connect_url)
    except Exception as exc:  # noqa: BLE001 - 渲染失败则本次任务作废，不留孤儿槽位
        qr_bind.get_qq_qr_bind_registry().consume(task.task_id)
        raise HTTPException(
            status_code=502,
            detail={'code': 'qr_bind_upstream_error', 'message': '二维码生成失败'},
        ) from exc
    qr_bind.get_qq_qr_bind_registry().store(task)
    audit_events.emit_audit_event(
        'external_api',
        'warning',
        'qq_bot_qr_bind_issued',
        'QQ scan-to-bind task issued',
        detail={
            'expires_in_seconds': int(qr_bind.QR_BIND_TASK_TTL_SECONDS),
            'actor': 'operator',
        },
    )
    return {
        'ok': True,
        'task_id': task.task_id,
        'connect_url': connect_url,
        'qr_svg_data_url': qr_svg,
        'expires_in_seconds': int(qr_bind.QR_BIND_TASK_TTL_SECONDS),
    }


@router.get('/qq-bot/qr-bind/status')
async def get_qq_bot_qr_bind_status(task_id: str = Query('')):
    """轮询扫码结果；COMPLETED 时就地落库（AppSecret 进覆盖层 + 扫码人登记 owner）。"""
    from g3ku.qq_official import qr_bind

    registry = qr_bind.get_qq_qr_bind_registry()
    task = registry.get(task_id)
    if task is None:
        raise HTTPException(
            status_code=404,
            detail={'code': 'qr_bind_task_not_found', 'message': '绑定任务不存在或已过期，请重新生成二维码'},
        )
    try:
        result = await qr_bind.poll_bind_result(task.task_id)
    except qr_bind.QrBindUpstreamError as exc:
        raise HTTPException(
            status_code=502,
            detail={'code': 'qr_bind_upstream_error', 'message': f'QQ 开放平台查询失败：{exc}'},
        ) from exc
    if result.status == 'expired':
        registry.consume(task.task_id)
        return {'ok': True, 'status': 'expired'}
    if result.status != 'completed':
        return {'ok': True, 'status': 'waiting'}
    return await _complete_qq_bot_qr_bind(task, result)


async def _complete_qq_bot_qr_bind(task: Any, result: Any) -> dict[str, Any]:
    from g3ku.config.schema import QqBotAccountConfig, _normalize_qq_app_id
    from g3ku.qq_official import qr_bind

    registry = qr_bind.get_qq_qr_bind_registry()
    if not _qq_runtime_unlocked():
        registry.consume(task.task_id)
        raise HTTPException(
            status_code=409,
            detail={'code': 'runtime_locked', 'message': '项目已锁定，请解锁后重新扫码'},
        )
    app_id = _normalize_qq_app_id(result.bot_app_id)
    if not app_id:
        registry.consume(task.task_id)
        raise HTTPException(
            status_code=502,
            detail={'code': 'qr_bind_upstream_error', 'message': '扫码结果缺少 AppID'},
        )
    try:
        secret = qr_bind.decrypt_secret(result.bot_encrypted_secret, task.key)
    except qr_bind.QrBindError as exc:
        registry.consume(task.task_id)
        raise HTTPException(status_code=exc.status_code, detail={'code': exc.code, 'message': exc.message}) from exc
    if not secret:
        registry.consume(task.task_id)
        raise HTTPException(
            status_code=502,
            detail={'code': 'qr_bind_upstream_error', 'message': '扫码结果缺少 AppSecret'},
        )

    cfg = load_config()
    q = cfg.qq_bot
    previous = q.accounts.get(app_id) if isinstance(q.accounts, dict) else None
    creating = previous is None
    # 已存在的号只换密钥，label/启停/沙箱都保留操作员的现场；新号给一个可读备注。
    entry = QqBotAccountConfig(
        app_secret=secret,
        sandbox=bool(getattr(previous, 'sandbox', False)),
        enabled=bool(getattr(previous, 'enabled', True)),
        label=str(getattr(previous, 'label', '') or ''),
        owner_openids=list(getattr(previous, 'owner_openids', None) or []),
    )
    if creating and not str(entry.label or '').strip():
        entry.label = '扫码注册'
    # 扫码即 Master：结果里的 user_openid 是扫码人在该 AppID 下的 c2c 身份。
    # 已有 owner 的号不换人（换人走注销→绑定码），拿不到/形状不对就跳过，账号照常落库。
    master = 'kept'
    sender_masked = ''
    openid = str(result.user_openid or '').strip()
    if not entry.owner_openids and openid:
        if _QQ_OWNER_OPENID_RE.fullmatch(openid):
            entry.owner_openids = [openid]
            master = 'registered'
            sender_masked = _mask_qq_openid(openid)
        else:
            master = 'skipped'
    elif not openid and not entry.owner_openids:
        master = 'skipped'
    q.accounts[app_id] = entry
    if creating and not q.enabled:
        # 扫码注册的语义是"注册即用"：总开关关着会让新号停在 enabled_off 空转。
        q.enabled = True
    # 成功即消费任务槽：同 task_id 的第二次轮询是 404，不会二次落库。
    registry.consume(task.task_id)
    save_config(cfg)
    await _refresh_runtime_after_save('admin_qq_bot_qr_bind_complete')
    audit_events.emit_audit_event(
        'external_api',
        'warning',
        'qq_bot_qr_registered',
        'QQ bot account registered via QR scan',
        detail={
            'app_id': app_id,
            'master': master,
            'sender_id': sender_masked,
            'actor': 'operator',
        },
    )
    return {
        'ok': True,
        'status': 'completed',
        'app_id': app_id,
        'bridge_id': _qq_bridge_id(app_id),
        'master': master,
        'sender_id_masked': sender_masked,
        **_qq_bot_payload(cfg),
    }


@router.get('/models')
async def list_models():
    manager = ModelManager.load()
    return {
        'ok': True,
        'items': manager.list_models(),
        **_model_roles_payload(manager),
    }


@router.get('/models/load-balance/status')
async def get_model_load_balance_status():
    """负载均衡运行态：worker 心跳快照（节点车道）+ web 本地 balancer 快照（CEO/记忆车道）。

    只输出计数与桶序号；endpoint/密钥指纹不外泄，`unresolved_bucket_count` 非 0 表示
    该进程解析不到密钥材料（未解锁），配额分布未知。CEO/记忆接入组后 web 进程也有本地
    balancer，其绑定/观测单独列在 `web_local`，与 worker 侧并列而非互相覆盖。
    """
    service = _service()
    payload = service.worker_status_payload()
    web_local = None
    balancer = getattr(service, 'model_load_balancer', None)
    if balancer is not None and getattr(service, 'execution_mode', '') == 'web':
        try:
            snap = dict(balancer.snapshot() or {})
            web_groups = [
                {'group_key': str(key), **dict(value)}
                for key, value in dict(snap.get('groups') or {}).items()
            ]
            web_local = {
                'config_revision': int(snap.get('config_revision') or 0),
                'binding_count': len(list(snap.get('node_bindings') or [])),
                'group_drift_count': int(snap.get('group_drift_count') or 0),
                'groups': web_groups,
                'bindings': list(snap.get('node_bindings') or []),
            }
        except Exception:
            web_local = None
    return {
        'ok': True,
        'worker_online': bool(payload.get('worker_online')),
        'config_revision': int(payload.get('model_route_config_revision') or 0),
        'node_binding_count': int(payload.get('model_route_binding_count') or 0),
        # 非 0 = 这个 worker 内存里的组表与它自己声明的不一致（键错位或成员被两组认领）。
        # 出现时日志里的 group= 与台账的档位归因都不可信，先查这个再查别的。
        'group_drift_count': int(payload.get('model_route_group_drift_count') or 0),
        'group_drift_findings': list(payload.get('model_route_group_drift_findings') or []),
        'groups': list(payload.get('model_route_groups') or []),
        'web_local': web_local,
    }


def _content_policy_payload(policy: dict[str, Any]) -> dict[str, Any]:
    words = [str(item) for item in list(policy.get('words') or [])]
    return {
        'ok': True,
        'enabled': bool(policy.get('enabled')),
        'words': words,
        'count': len(words),
        'updated_at': str(policy.get('updated_at') or ''),
    }


@router.get('/content-policy')
async def get_content_policy():
    return _content_policy_payload(content_policy_store.load_policy(force=True))


@router.put('/content-policy')
async def update_content_policy(payload: dict = Body(...)):
    enabled = payload.get('enabled')
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail='enabled must be a boolean')
    words = payload.get('words')
    if not isinstance(words, list) or any(not isinstance(item, str) for item in words):
        raise HTTPException(status_code=400, detail='words must be a list of strings')
    try:
        policy = content_policy_store.save_policy(enabled, words)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _content_policy_payload(policy)


@router.post('/models')
async def create_model(payload: dict = Body(...)):
    manager = ModelManager.load()
    raw_retry_count = payload.get('retry_count')
    if raw_retry_count is None and 'retryCount' in payload:
        raw_retry_count = payload.get('retryCount')
    try:
        item = manager.add_model(
            key=str(payload.get('key') or '').strip(),
            provider_model=str(payload.get('provider_model') or '').strip(),
            api_key=str(payload.get('api_key') or '').strip(),
            api_base=str(payload.get('api_base') or '').strip(),
            scopes=[str(item) for item in (payload.get('scopes') or [])],
            extra_headers=payload.get('extra_headers') if isinstance(payload.get('extra_headers'), dict) else None,
            enabled=bool(payload.get('enabled', True)),
            max_tokens=payload.get('max_tokens'),
            temperature=payload.get('temperature'),
            reasoning_effort=payload.get('reasoning_effort'),
            retry_on=split_retry_keywords(payload.get('retry_on')) or None,
            retry_count=raw_retry_count,
            description=str(payload.get('description') or ''),
            name=str(payload.get('name') or '').strip(),
            context_window_tokens=(
                payload.get('context_window_tokens')
                if 'context_window_tokens' in payload
                else payload.get('contextWindowTokens')
            ),
            image_multimodal_enabled=(
                payload.get('image_multimodal_enabled')
                if 'image_multimodal_enabled' in payload
                else payload.get('imageMultimodalEnabled', False)
            ),
            request_timeout_seconds=(
                payload.get('request_timeout_seconds')
                if 'request_timeout_seconds' in payload
                else payload.get('requestTimeoutSeconds')
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_model_create')
    return {'ok': True, 'item': item}


@router.put('/models/routes/batch')
async def update_model_roles_bulk(payload: dict = Body(...)):
    manager = ModelManager.load()
    try:
        result = manager.update_scope_routes_bulk(_bulk_scope_route_updates(payload))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_model_roles')
    return {
        'ok': True,
        **result,
    }


@router.put('/models/roles/{scope}')
async def update_model_roles(scope: str, payload: dict = Body(...)):
    manager = ModelManager.load()
    try:
        update_kwargs = _scope_route_update_kwargs(payload)
        roles = manager.update_scope_route(
            scope,
            **update_kwargs,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_model_roles')
    return {
        'ok': True,
        'scope': scope,
        'roles': roles,
        'all_roles': _model_roles(manager),
        'role_iterations': _model_role_iterations(manager),
        'role_concurrency': _model_role_concurrency(manager),
    }

@router.put('/models/{model_key:path}')
async def update_model(model_key: str, payload: dict = Body(...)):
    manager = ModelManager.load()
    body = payload if isinstance(payload, dict) else {}
    raw_retry_count = payload.get('retry_count')
    if raw_retry_count is None and 'retryCount' in payload:
        raw_retry_count = payload.get('retryCount')

    def _pick(snake_key: str, camel_key: str | None = None):
        if snake_key in body:
            return body.get(snake_key)
        if camel_key and camel_key in body:
            return body.get(camel_key)
        return _UNSET

    try:
        item = manager.update_model(
            key=model_key,
            provider_model=_pick('provider_model', 'providerModel'),
            api_key=_pick('api_key', 'apiKey'),
            api_base=_pick('api_base', 'apiBase'),
            extra_headers=(
                body.get('extra_headers')
                if 'extra_headers' in body and isinstance(body.get('extra_headers'), dict)
                else body.get('extraHeaders')
                if 'extraHeaders' in body and isinstance(body.get('extraHeaders'), dict)
                else _UNSET
            ),
            max_tokens=_pick('max_tokens', 'maxTokens'),
            temperature=_pick('temperature'),
            reasoning_effort=_pick('reasoning_effort', 'reasoningEffort'),
            retry_on=(
                split_retry_keywords(body.get('retry_on'))
                if 'retry_on' in body
                else split_retry_keywords(body.get('retryOn'))
                if 'retryOn' in body
                else _UNSET
            ),
            retry_count=raw_retry_count if ('retry_count' in body or 'retryCount' in body) else _UNSET,
            description=_pick('description'),
            name=_pick('name'),
            context_window_tokens=_pick('context_window_tokens', 'contextWindowTokens'),
            image_multimodal_enabled=_pick('image_multimodal_enabled', 'imageMultimodalEnabled'),
            quota_pool_key=_pick('quota_pool_key', 'quotaPoolKey'),
            request_timeout_seconds=_pick('request_timeout_seconds', 'requestTimeoutSeconds'),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_model_update')
    return {'ok': True, 'item': item}


@router.post('/models/{model_key:path}/enable')
async def enable_model(model_key: str):
    manager = ModelManager.load()
    try:
        item = manager.set_model_enabled(model_key, True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_model_enable')
    return {'ok': True, 'item': item}


@router.post('/models/{model_key:path}/disable')
async def disable_model(model_key: str):
    manager = ModelManager.load()
    try:
        item = manager.set_model_enabled(model_key, False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_model_disable')
    return {'ok': True, 'item': item}


@router.delete('/models/{model_key:path}')
async def delete_model(model_key: str):
    manager = ModelManager.load()
    try:
        item = manager.delete_model(model_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_model_delete')
    return {'ok': True, 'item': item}


@router.get('/llm/templates')
async def list_llm_templates():
    return {'ok': True, 'items': _llm_facade().list_templates()}


@router.get('/llm/templates/{provider_id}')
async def get_llm_template(provider_id: str):
    try:
        item = _llm_facade().get_template(provider_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {'ok': True, 'item': item}


@router.post('/llm/drafts/validate')
async def validate_llm_draft(payload: dict = Body(...)):
    try:
        result = _llm_facade().validate_draft(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'ok': True, 'result': result}


@router.post('/llm/drafts/probe')
async def probe_llm_draft(payload: dict = Body(...)):
    try:
        result = _llm_facade().probe_draft(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'ok': True, 'result': result}


@router.post('/llm/drafts/probe-max-concurrency')
async def probe_llm_draft_max_concurrency(payload: dict = Body(...)):
    try:
        result = await _llm_facade().probe_max_concurrency_draft(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'ok': True, 'result': result}


@router.post('/llm/drafts/models')
async def list_llm_draft_models(payload: dict = Body(...)):
    try:
        result = await _llm_facade().list_draft_models(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'ok': True, 'result': result}


_LLM_SECRET_REVEAL_TTL_SECONDS = 300.0
_LLM_API_KEY_PASSWORD_REQUIRED = {
    'code': 'api_key_password_required',
    'message': '查看 Apikey 需要项目解锁口令',
}
_LLM_API_KEY_PASSWORD_INVALID = {
    'code': 'api_key_password_invalid',
    'message': '项目解锁口令不正确',
}


class _SecretRevealGrant:
    """Apikey 查看授权：一次口令校验换来固定长度的免密读窗口。

    授权只活在 web 进程内存里，不落盘、不过期前不跨进程；它省下的是重复输入口令，
    不是新的访问边界——管理面本身仍只绑回环（见 config-and-models.md 的 web.host 约定）。
    """

    def __init__(self, ttl_seconds: float = _LLM_SECRET_REVEAL_TTL_SECONDS) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def active(self) -> bool:
        with self._lock:
            return time.monotonic() < self._expires_at

    def grant(self) -> None:
        with self._lock:
            self._expires_at = time.monotonic() + self.ttl_seconds

    def remaining_seconds(self) -> int:
        # 读 `_expires_at` 必须在锁内，且报出去的剩余时间不能超过刚授予的窗口：
        # 同一个进程内如果有一次更长的授权残留（这块是进程级单例），一个比 TTL 还大的
        # 倒计时会把"5 分钟免密"这条对外合同说成别的东西。
        with self._lock:
            remaining = self._expires_at - time.monotonic()
            ceiling = math.ceil(float(self.ttl_seconds))
        return max(0, min(ceiling, math.ceil(remaining)))

    def reset(self) -> None:
        with self._lock:
            self._expires_at = 0.0


_LLM_SECRET_REVEAL_GRANT = _SecretRevealGrant()


@router.get('/llm/configs')
async def list_llm_configs():
    return {'ok': True, 'items': _llm_facade().list_config_records()}


@router.get('/llm/configs/{config_id}')
async def get_llm_config(config_id: str, include_secrets: bool = Query(False)):
    if include_secrets and not _LLM_SECRET_REVEAL_GRANT.active():
        raise HTTPException(status_code=403, detail=dict(_LLM_API_KEY_PASSWORD_REQUIRED))
    try:
        item = _llm_facade().get_config_record(config_id, include_secrets=include_secrets)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {'ok': True, 'item': item}


@router.post('/llm/configs/{config_id}/reveal')
async def reveal_llm_config_api_key(config_id: str, payload: dict | None = Body(default=None)):
    body = payload if isinstance(payload, dict) else {}
    password = str(body.get('password') or body.get('unlock_password') or '')
    facade = _llm_facade()
    grant = _LLM_SECRET_REVEAL_GRANT
    grant_active = grant.active()
    # 带口令的调用一律核对：免密窗口省的是重复输入，不让错口令也拿到明文。
    if password:
        if not facade.verify_reveal_password(password):
            raise HTTPException(status_code=403, detail=dict(_LLM_API_KEY_PASSWORD_INVALID))
    elif not grant_active and not facade.passwordless_secret_reveal_allowed():
        raise HTTPException(status_code=403, detail=dict(_LLM_API_KEY_PASSWORD_REQUIRED))
    try:
        item = facade.get_config_record(config_id, include_secrets=True)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    # 免密窗口是固定的：窗口内的再次查看只复用剩余时间，不滑动续期。
    if not grant_active:
        grant.grant()
    return {
        'ok': True,
        'item': item,
        'reveal_ttl_seconds': int(grant.ttl_seconds),
        'reveal_expires_in_seconds': grant.remaining_seconds(),
    }


@router.post('/llm/configs')
async def create_llm_config(payload: dict = Body(...)):
    try:
        item = _llm_facade().create_config_record(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'ok': True, 'item': item}


@router.put('/llm/configs/{config_id}')
async def update_llm_config(config_id: str, payload: dict = Body(...)):
    try:
        item = _llm_facade().update_config_record(config_id, payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    runtime_refresh = await _refresh_runtime_after_save('admin_llm_config_update')
    return {'ok': True, 'item': item, 'runtime_refresh': runtime_refresh}


@router.delete('/llm/configs/{config_id}')
async def delete_llm_config(config_id: str):
    try:
        _llm_facade().delete_config_record(config_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {'ok': True}


@router.get('/llm/bindings')
async def list_llm_bindings():
    manager = ModelManager.load()
    return {
        'ok': True,
        'items': manager.list_models(),
        **_llm_routes_payload(manager),
    }


@router.post('/llm/bindings')
async def create_llm_binding(payload: dict = Body(...)):
    manager = ModelManager.load()
    draft = payload.get('draft') if isinstance(payload.get('draft'), dict) else {}
    binding = payload.get('binding') if isinstance(payload.get('binding'), dict) else {}
    try:
        item = manager.facade.create_binding(manager.config, draft_payload=draft, binding_payload=binding)
        manager._revalidate()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=_llm_binding_create_error_detail(exc)) from exc
    manager.save()
    runtime_refresh = await _refresh_runtime_after_save('admin_llm_binding_create')
    return {'ok': True, 'item': item, 'runtime_refresh': runtime_refresh}


@router.put('/llm/bindings/{model_key:path}')
async def update_llm_binding(model_key: str, payload: dict = Body(...)):
    manager = ModelManager.load()
    try:
        item = manager.facade.update_binding(manager.config, model_key=model_key, draft_payload=payload)
        manager._revalidate()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    manager.save()
    runtime_refresh = await _refresh_runtime_after_save('admin_llm_binding_update')
    return {'ok': True, 'item': item, 'runtime_refresh': runtime_refresh}


@router.post('/llm/bindings/{model_key:path}/rename')
async def rename_llm_binding(model_key: str, payload: dict = Body(...)):
    manager = ModelManager.load()
    try:
        new_key = str((payload or {}).get('key') or '').strip()
        item = manager.rename_model(model_key, new_key)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    runtime_refresh = await _refresh_runtime_after_save('admin_llm_binding_rename')
    return {'ok': True, 'item': item, 'runtime_refresh': runtime_refresh}


@router.get('/runtime-refresh/{command_id:path}')
async def get_runtime_refresh_status(command_id: str):
    try:
        service = _service()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    item = getattr(service, 'get_task_command_status', lambda _command_id: None)(command_id)
    if item is None:
        raise HTTPException(status_code=404, detail='runtime_refresh_command_not_found')
    return {'ok': True, 'item': item}


@router.post('/llm/bindings/{model_key:path}/enable')
async def enable_llm_binding(model_key: str):
    manager = ModelManager.load()
    try:
        item = manager.set_model_enabled(model_key, True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    runtime_refresh = await _refresh_runtime_after_save('admin_llm_binding_enable')
    return {'ok': True, 'item': item, 'runtime_refresh': runtime_refresh}


@router.post('/llm/bindings/{model_key:path}/disable')
async def disable_llm_binding(model_key: str):
    manager = ModelManager.load()
    try:
        item = manager.set_model_enabled(model_key, False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    runtime_refresh = await _refresh_runtime_after_save('admin_llm_binding_disable')
    return {'ok': True, 'item': item, 'runtime_refresh': runtime_refresh}


@router.delete('/llm/bindings/{model_key:path}')
async def delete_llm_binding(model_key: str):
    manager = ModelManager.load()
    try:
        manager.delete_model(model_key)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    runtime_refresh = await _refresh_runtime_after_save('admin_llm_binding_delete')
    return {'ok': True, 'runtime_refresh': runtime_refresh}


@router.get('/llm/routes')
async def get_llm_routes():
    manager = ModelManager.load()
    return {
        'ok': True,
        **_llm_routes_payload(manager),
    }


@router.put('/llm/routes/{scope}')
async def update_llm_route(scope: str, payload: dict = Body(...)):
    manager = ModelManager.load()
    try:
        update_kwargs = _scope_route_update_kwargs(payload)
        route = manager.update_scope_route(
            scope,
            **update_kwargs,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_llm_route_update')
    return {
        'ok': True,
        'route': route,
        **_llm_routes_payload(manager),
    }


@router.put('/llm/routes')
async def update_llm_routes_bulk(payload: dict = Body(...)):
    manager = ModelManager.load()
    try:
        result = manager.update_scope_routes_bulk(_bulk_scope_route_updates(payload))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_llm_route_update')
    return {
        'ok': True,
        'updated_scopes': result.get('updated_scopes', []),
        # 保存后必须带回 route_entries 与组定义：只回 `routes`（候选展开视图）的话，
        # 前端下一次渲染就把刚保存的组当成逐个成员，界面上看起来"保存完就消失"。
        **_llm_routes_payload(manager),
    }


@router.post('/llm/migrate')
async def run_llm_migration():
    from g3ku.config.loader import load_config

    try:
        load_config()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _refresh_runtime('admin_llm_migrate')
    return {'ok': True}


@router.get('/resources/skills')
async def list_skills():
    with _resource_service() as service:
        return {'ok': True, 'items': [item.model_dump(mode='json') for item in service.list_skill_resources()]}


@router.get('/resources/skills/{skill_id}')
async def get_skill(skill_id: str):
    with _resource_service() as service:
        item = service.get_skill_resource(skill_id)
        if item is None:
            raise HTTPException(status_code=404, detail='skill_not_found')
        return {
            'ok': True,
            'item': item.model_dump(mode='json'),
            'files': [{'file_key': file_key, 'path': path} for file_key, path in service.list_skill_files(skill_id).items()],
        }


@router.get('/resources/skills/{skill_id}/files')
async def list_skill_files(skill_id: str):
    with _resource_service() as service:
        item = service.get_skill_resource(skill_id)
        if item is None:
            raise HTTPException(status_code=404, detail='skill_not_found')
        return {'ok': True, 'items': [{'file_key': file_key, 'path': path} for file_key, path in service.list_skill_files(skill_id).items()]}


@router.get('/resources/skills/{skill_id}/files/{file_key}')
async def get_skill_file(skill_id: str, file_key: str):
    with _resource_service() as service:
        if service.get_skill_resource(skill_id) is None:
            raise HTTPException(status_code=404, detail='skill_not_found')
        try:
            content = service.read_skill_file(skill_id, file_key)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            'ok': True,
            'file_key': file_key,
            'path': service.list_skill_files(skill_id).get(file_key, ''),
            'content': content,
        }


@router.put('/resources/skills/{skill_id}/files/{file_key}')
async def update_skill_file(skill_id: str, file_key: str, payload: dict = Body(...), session_id: str = Query('web:shared')):
    with _resource_service() as service:
        if service.get_skill_resource(skill_id) is None:
            raise HTTPException(status_code=404, detail='skill_not_found')
        try:
            item = await service.write_skill_file_async(skill_id, file_key, str(payload.get('content') or ''), session_id=session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _record_console_action(
            category='skill',
            audience=AUDIENCE_ALL,
            action=f'edited skill `{skill_id}` file `{file_key}`',
        )
        return {'ok': True, 'item': item}


@router.put('/resources/skills/{skill_id}/policy')
async def update_skill_policy(skill_id: str, payload: dict = Body(...), session_id: str = Query('web:shared')):
    raw_roles = payload.get('allowed_roles')
    try:
        # 与工具面同一个判据：脏角色在门口就挡掉。读侧的降级是保命，不是纠错。
        roles = (
            None
            if raw_roles is None
            else normalize_public_allowed_roles([str(role) for role in list(raw_roles or [])])
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with _resource_service() as service:
        getter = getattr(service, 'get_skill_resource', None)
        before = getter(skill_id) if callable(getter) else None
        item = service.update_skill_policy(
            skill_id,
            session_id=session_id,
            enabled=payload.get('enabled'),
            allowed_roles=roles,
        )
        if item is None:
            raise HTTPException(status_code=404, detail='skill_not_found')
        if before is None or bool(before.enabled) != bool(item.enabled) or list(before.allowed_roles or []) != list(item.allowed_roles or []):
            _record_console_action(
                category='skill',
                audience=AUDIENCE_ALL,
                action=f'changed the access policy for skill `{skill_id}`',
            )
        return {'ok': True, 'item': item.model_dump(mode='json')}


@router.post('/resources/skills/{skill_id}/enable')
async def enable_skill(skill_id: str, session_id: str = Query('web:shared')):
    with _resource_service() as service:
        getter = getattr(service, 'get_skill_resource', None)
        before = getter(skill_id) if callable(getter) else None
        item = service.enable_skill(skill_id, session_id=session_id)
        if item is None:
            raise HTTPException(status_code=404, detail='skill_not_found')
        if before is None or not bool(before.enabled):
            _record_console_action(
                category='skill',
                audience=AUDIENCE_ALL,
                action=f'enabled skill `{skill_id}`',
            )
        return {'ok': True, 'item': item.model_dump(mode='json')}


@router.post('/resources/skills/{skill_id}/disable')
async def disable_skill(skill_id: str, session_id: str = Query('web:shared')):
    with _resource_service() as service:
        getter = getattr(service, 'get_skill_resource', None)
        before = getter(skill_id) if callable(getter) else None
        item = service.disable_skill(skill_id, session_id=session_id)
        if item is None:
            raise HTTPException(status_code=404, detail='skill_not_found')
        if before is None or bool(before.enabled):
            _record_console_action(
                category='skill',
                audience=AUDIENCE_ALL,
                action=f'disabled skill `{skill_id}`',
            )
        return {'ok': True, 'item': item.model_dump(mode='json')}


@router.delete('/resources/skills/{skill_id}')
async def delete_skill(skill_id: str, session_id: str = Query('web:shared')):
    with _resource_service() as service:
        try:
            item = await service.delete_skill_resource_async(skill_id, session_id=session_id)
        except ValueError as exc:
            raise _resource_delete_http_error(exc) from exc
        _record_console_action(
            category='skill',
            audience=AUDIENCE_ALL,
            action=f'deleted skill `{skill_id}`',
        )
        return {'ok': True, 'item': item}


@router.get('/resources/tools')
async def list_tools():
    with _resource_service() as service:
        return {'ok': True, 'items': [item.model_dump(mode='json') for item in service.list_tool_resources()]}


@router.get('/resources/tools/governance-mode')
async def get_governance_mode():
    with _resource_service() as service:
        return {'ok': True, 'item': dict(service.get_governance_mode() or {})}


@router.put('/resources/tools/governance-mode')
async def update_governance_mode(payload: dict = Body(...)):
    raw_enabled = payload.get('enabled') if 'enabled' in payload else None
    raw_whitelist = payload.get('whitelist_tools')
    whitelist_tools: list[str] | None = None
    if raw_whitelist is not None:
        if not isinstance(raw_whitelist, list):
            raise HTTPException(status_code=400, detail='whitelist_tools_must_be_a_list')
        whitelist_tools = [str(item or '') for item in raw_whitelist]
    with _resource_service() as service:
        item = service.update_governance_mode(
            enabled=None if raw_enabled is None else bool(raw_enabled),
            whitelist_tools=whitelist_tools,
        )
        return {'ok': True, 'item': dict(item or {})}


def _exec_approvals_or_503():
    service = _service()
    approvals = getattr(service, 'exec_approvals', None)
    if approvals is None:
        raise HTTPException(status_code=503, detail='exec_approvals_unavailable')
    return approvals


@router.get('/resources/tools/exec-command-whitelist')
async def get_exec_command_whitelist():
    approvals = _exec_approvals_or_503()
    return {
        'ok': True,
        'items': approvals.list_whitelist(),
        'approval_wait_seconds': approvals.get_approval_wait_seconds(),
    }


@router.post('/resources/tools/exec-command-whitelist')
async def add_exec_command_whitelist_entry(payload: dict = Body(...)):
    approvals = _exec_approvals_or_503()
    try:
        entry = approvals.add_whitelist_entry(
            pattern=str(payload.get('pattern') or ''),
            scope=str(payload.get('scope') or 'all'),
            created_by=str(payload.get('created_by') or 'operator'),
            reason=str(payload.get('reason') or ''),
            source_command=str(payload.get('source_command') or ''),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'ok': True, 'item': entry}


@router.post('/resources/tools/exec-command-whitelist/delete')
async def remove_exec_command_whitelist_entry(payload: dict = Body(...)):
    approvals = _exec_approvals_or_503()
    removed = approvals.remove_whitelist_entry(
        pattern=str(payload.get('pattern') or ''),
        scope=str(payload.get('scope') or 'all'),
    )
    return {'ok': True, 'removed': bool(removed)}


@router.put('/resources/tools/exec-approval-wait')
async def update_exec_approval_wait(payload: dict = Body(...)):
    approvals = _exec_approvals_or_503()
    try:
        seconds = float(payload.get('seconds'))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail='seconds_required') from exc
    return {'ok': True, 'approval_wait_seconds': approvals.set_approval_wait_seconds(seconds)}


@router.get('/resources/tools/exec-approvals')
async def list_exec_approvals(status: str = Query('pending'), limit: int = Query(50)):
    approvals = _exec_approvals_or_503()
    normalized_status = str(status or '').strip() or None
    return {'ok': True, 'items': approvals.list_approvals(status=normalized_status, limit=max(1, min(200, int(limit or 50))))}


@router.post('/resources/tools/exec-approvals/{approval_id}/decision')
async def decide_exec_approval(approval_id: str, payload: dict = Body(...)):
    approvals = _exec_approvals_or_503()
    try:
        result = approvals.resolve(
            approval_id,
            decision=str(payload.get('decision') or ''),
            decided_by=str(payload.get('decided_by') or 'operator'),
            scope=str(payload.get('scope') or 'all'),
            reason=str(payload.get('reason') or ''),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail='approval_not_found') from exc
    return {'ok': True, 'item': result}


@router.get('/resources/tools/{tool_id}')
async def get_tool(tool_id: str):
    with _resource_service() as service:
        item = service.get_tool(tool_id)
        if item is None:
            raise HTTPException(status_code=404, detail='tool_not_found')
        return {'ok': True, 'item': item.model_dump(mode='json')}


@router.get('/resources/tools/{tool_id}/toolskill')
async def get_tool_toolskill(tool_id: str):
    with _resource_service() as service:
        payload = service.get_tool_toolskill(tool_id)
        if payload is None:
            raise HTTPException(status_code=404, detail='tool_not_found')
        return {'ok': True, **payload}


@router.put('/resources/tools/{tool_id}/policy')
async def update_tool_policy(tool_id: str, payload: dict = Body(...), session_id: str = Query('web:shared')):
    roles_payload = payload.get('allowed_roles')
    normalized_roles: list[str] | None = None
    if isinstance(roles_payload, list):
        normalized_roles = [str(role) for role in roles_payload]
    with _resource_service() as service:
        getter = getattr(service, 'get_tool', None)
        before = getter(tool_id) if callable(getter) else None
        try:
            item = service.update_tool_policy(
                tool_id,
                session_id=session_id,
                enabled=payload.get('enabled'),
                allowed_roles=normalized_roles,
                execution_mode=payload.get('execution_mode'),
            )
        except ValueError as exc:
            raise _resource_delete_http_error(exc) from exc
        if item is None:
            raise HTTPException(status_code=404, detail='tool_not_found')
        if (
            before is None
            or bool(before.enabled) != bool(item.enabled)
            or list(before.allowed_roles or []) != list(item.allowed_roles or [])
            or str((getattr(before, 'metadata', {}) or {}).get('execution_mode') or '')
            != str((getattr(item, 'metadata', {}) or {}).get('execution_mode') or '')
        ):
            _record_console_action(
                category='tool',
                audience=AUDIENCE_ALL,
                action=f'changed the policy for tool `{tool_id}`',
            )
        return {'ok': True, 'item': item.model_dump(mode='json')}


@router.post('/resources/tools/{tool_id}/enable')
async def enable_tool(tool_id: str, session_id: str = Query('web:shared')):
    with _resource_service() as service:
        getter = getattr(service, 'get_tool', None)
        before = getter(tool_id) if callable(getter) else None
        try:
            item = service.enable_tool(tool_id, session_id=session_id)
        except ValueError as exc:
            raise _resource_delete_http_error(exc) from exc
        if item is None:
            raise HTTPException(status_code=404, detail='tool_not_found')
        if before is None or not bool(before.enabled):
            _record_console_action(
                category='tool',
                audience=AUDIENCE_ALL,
                action=f'enabled tool `{tool_id}`',
            )
        return {'ok': True, 'item': item.model_dump(mode='json')}


@router.post('/resources/tools/{tool_id}/disable')
async def disable_tool(tool_id: str, session_id: str = Query('web:shared')):
    with _resource_service() as service:
        getter = getattr(service, 'get_tool', None)
        before = getter(tool_id) if callable(getter) else None
        try:
            item = service.disable_tool(tool_id, session_id=session_id)
        except ValueError as exc:
            raise _resource_delete_http_error(exc) from exc
        if item is None:
            raise HTTPException(status_code=404, detail='tool_not_found')
        if before is None or bool(before.enabled):
            _record_console_action(
                category='tool',
                audience=AUDIENCE_ALL,
                action=f'disabled tool `{tool_id}`',
            )
        return {'ok': True, 'item': item.model_dump(mode='json')}


@router.delete('/resources/tools/{tool_id}')
async def delete_tool(tool_id: str, session_id: str = Query('web:shared')):
    with _resource_service() as service:
        try:
            item = await service.delete_tool_resource_async(tool_id, session_id=session_id)
        except ValueError as exc:
            raise _resource_delete_http_error(exc) from exc
        _record_console_action(
            category='tool',
            audience=AUDIENCE_ALL,
            action=f'deleted tool `{tool_id}`',
        )
        return {'ok': True, 'item': item}


@router.post('/resources/reload')
async def reload_resources(payload: dict[str, Any] | None = Body(default=None), session_id: str = Query('web:shared')):
    with _resource_service() as service:
        startup = getattr(service, 'startup', None)
        if callable(startup):
            await startup()
        effective_session_id = str((payload or {}).get('session_id') or session_id or 'web:shared')
        result = await service.reload_resources_async(session_id=effective_session_id)
        return {'ok': True, **result}


# ---------------------------------------------------------------------------
# 表情包管理页
#
# 目录即清单：这一组路由不维护任何注册表，读是扫 <workspace>/stickers，写是改
# 目录名与 manifest.json。名字解析全部下沉到 g3ku.stickers.admin（那里 fail-closed：
# 非法名、`..`、绝对路径、指向根外的符号链接一律拒绝），路由层只把
# StickerAdminError 翻成 HTTP 状态码。
#
# 每个写操作返回刷新后的整个包，界面因此不需要"写成功再 GET 一次"，也不会出现
# 写后读到 TTL 内旧值的窗口。
# ---------------------------------------------------------------------------


def _sticker_http_error(exc: 'sticker_admin.StickerAdminError') -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.payload())


def _sticker_flag(payload: dict[str, Any] | None) -> bool:
    value = (payload or {}).get('enabled')
    if isinstance(value, bool):
        return value
    raise HTTPException(
        status_code=400,
        detail={'code': 'invalid_enabled', 'message': 'enabled 必须是布尔值'},
    )


# Windows 只有在目录内没有任何打开的文件句柄时才允许改名；点击启停时缩略图往往
# 还在流出这个目录。退避发生在这里（异步），让那些读取有机会跑完再重试。
_STICKER_RENAME_RETRY_DELAYS = (0.1, 0.2, 0.35, 0.5, 0.75)


async def _sticker_rename_with_retry(operation):
    attempts = len(_STICKER_RENAME_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            return operation()
        except sticker_admin.StickerAdminError as exc:
            if exc.code != 'sticker_rename_busy' or attempt == attempts - 1:
                raise
        await asyncio.sleep(_STICKER_RENAME_RETRY_DELAYS[attempt])
    raise RuntimeError('unreachable sticker rename retry state')


def _stickers_settings_payload(cfg: Config) -> dict[str, Any]:
    injected = int(sticker_catalog.injected_chars())
    limit = int(sticker_catalog.STICKER_INJECTED_CHAR_WARN)
    return {
        'max_per_reply': int(getattr(cfg.stickers, 'max_per_reply', 1)),
        'max_per_reply_limit': 4,
        'theme_max_chars': sticker_admin.THEME_MAX_CHARS,
        'description_max_chars': sticker_admin.CATEGORY_DESCRIPTION_MAX_CHARS,
        'max_upload_files': sticker_admin.MAX_UPLOAD_FILES,
        'max_image_bytes': sticker_admin.MAX_IMAGE_BYTES,
        'injected_chars': injected,
        'injected_limit': limit,
        'over_injected_limit': injected > limit,
    }


def _sticker_image_payload(
    pack_dir_name: str,
    category_dir_name: str,
    image: 'sticker_admin.AdminImage',
) -> dict[str, Any]:
    return {
        'name': image.name,
        'size': image.size,
        'mtime': image.mtime,
        'registered': image.registered,
        'url': sticker_admin.sticker_image_url(pack_dir_name, category_dir_name, image.name),
    }


def _sticker_pack_payload(pack: 'sticker_admin.AdminPack') -> dict[str, Any]:
    return {
        'dir_name': pack.dir_name,
        'key': pack.key,
        'theme': pack.theme,
        'theme_source': pack.theme_source,
        'source': dict(pack.source),
        'enabled': pack.enabled,
        'total': pack.total,
        'pending': sum(item.pending for item in pack.categories),
        'categories': [
            {
                'dir_name': item.dir_name,
                'key': item.key,
                'description': item.description,
                'enabled': item.enabled,
                'count': item.count,
                'registered': item.registered,
                'pending': item.pending,
                'over_limit': item.over_limit,
                'images': [
                    _sticker_image_payload(pack.dir_name, item.dir_name, image)
                    for image in item.images
                ],
            }
            for item in pack.categories
        ],
    }


def _sticker_pack_after(pack_dir_name: str, *, per_category: int | None = None) -> dict[str, Any]:
    # 写操作返回的整包快照必须够页面直接重画：首屏容量按视口列数算（两行减一格），
    # 固定 12 张在宽窗口下不够，而页面合同是不在写后补发 GET。分类上限 36 张，
    # 全量下发仍有界。
    try:
        pack = sticker_admin.read_admin_pack(pack_dir_name, per_category=per_category)
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    return _sticker_pack_payload(pack)


def _audit_sticker_delete(event_type: str, summary: str, **detail: Any) -> None:
    """不可逆删除留一条审计；改名/上传/改描述不留——它们可逆或在 manifest 里可见。"""
    audit_events.emit_audit_event(
        'stickers',
        'warning',
        event_type,
        summary,
        detail={key: value for key, value in detail.items() if value not in (None, '')},
    )


@router.get('/resources/stickers/packs')
async def list_sticker_packs():
    packs = sticker_admin.scan_admin_packs(per_category=0)
    return {'ok': True, 'items': [_sticker_pack_payload(pack) for pack in packs]}


@router.post('/resources/stickers/packs')
async def create_sticker_pack(payload: dict | None = Body(default=None)):
    body = dict(payload or {})
    try:
        created = sticker_admin.create_pack(
            str(body.get('dir_name') or body.get('key') or '').strip(),
            theme=body.get('theme') or '',
        )
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    return {'ok': True, **created, 'item': _sticker_pack_after(created['dir_name'])}


@router.get('/resources/stickers/settings')
async def get_sticker_settings():
    return {'ok': True, **_stickers_settings_payload(load_config())}


@router.put('/resources/stickers/settings')
async def update_sticker_settings(payload: dict | None = Body(default=None)):
    body = payload if isinstance(payload, dict) else {}
    cfg = load_config()
    changed = False
    if 'max_per_reply' in body or 'maxPerReply' in body:
        raw = body.get('max_per_reply', body.get('maxPerReply'))
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={'code': 'invalid_max_per_reply'}) from None
        if not 0 <= value <= 4:
            raise HTTPException(
                status_code=400,
                detail={'code': 'invalid_max_per_reply', 'message': '每轮张数取值 0..4'},
            )
        if value != int(getattr(cfg.stickers, 'max_per_reply', 1)):
            cfg.stickers.max_per_reply = value
            changed = True
    if changed:
        save_config(cfg)
        await _refresh_runtime_after_save('admin_stickers_settings_update')
        _record_console_action(
            category='sticker',
            audience=AUDIENCE_FRONTDOOR,
            action=f'changed the sticker send limit to {int(getattr(cfg.stickers, "max_per_reply", 1))}',
        )
    return {'ok': True, **_stickers_settings_payload(cfg)}


@router.get('/resources/stickers/image')
async def get_sticker_image(
    pack: str = Query(...),
    category: str = Query(...),
    name: str = Query(...),
):
    from g3ku.runtime.api.ceo_media import guess_media_mime

    try:
        # 首次接触任何入口都先接管存量文件：序号=文件名，越早稳定越好。
        sticker_registry.ensure_bootstrap(sticker_admin.pack_dir(pack))
        path = sticker_admin.image_path(pack, category, name)
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    return FileResponse(
        str(path),
        media_type=guess_media_mime(path.name),
        filename=path.name,
        content_disposition_type='inline',
        headers={'Cache-Control': 'no-cache'},
    )


@router.get('/resources/stickers/packs/{pack}')
async def get_sticker_pack(pack: str, per_category: int = Query(12, ge=0, le=200)):
    try:
        item = sticker_admin.read_admin_pack(pack, per_category=per_category)
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    return {'ok': True, 'item': _sticker_pack_payload(item)}


@router.put('/resources/stickers/packs/{pack}/theme')
async def update_sticker_theme(pack: str, payload: dict = Body(...)):
    try:
        sticker_admin.set_theme(pack, payload.get('theme'))
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'changed the theme of sticker pack `{pack}`',
    )
    return {'ok': True, 'item': _sticker_pack_after(pack)}


@router.post('/resources/stickers/packs/{pack}/enabled')
async def set_sticker_pack_enabled(pack: str, payload: dict | None = Body(default=None)):
    enabled = _sticker_flag(payload)
    try:
        new_name = await _sticker_rename_with_retry(
            lambda: sticker_admin.set_enabled(pack, enabled)
        )
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'{"enabled" if enabled else "disabled"} sticker pack `{pack}`',
    )
    return {'ok': True, 'dir_name': new_name, 'item': _sticker_pack_after(new_name)}


@router.post('/resources/stickers/packs/{pack}/categories')
async def create_sticker_category(pack: str, payload: dict = Body(...)):
    try:
        dir_name = sticker_admin.create_category(
            pack,
            payload.get('key') or payload.get('name'),
            payload.get('description'),
        )
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'created sticker category `{pack}/{dir_name}`',
    )
    return {'ok': True, 'dir_name': dir_name, 'item': _sticker_pack_after(pack)}


@router.post('/resources/stickers/packs/{pack}/categories/{category}/register')
async def register_sticker_category(pack: str, category: str):
    try:
        registered = sticker_admin.register_pending(pack, category)
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    if registered:
        _record_console_action(
            category='sticker',
            audience=AUDIENCE_FRONTDOOR,
            action=f'registered {len(registered)} images in sticker category `{pack}/{category}`',
        )
    return {
        'ok': True,
        'registered': registered,
        'item': _sticker_pack_after(pack),
    }


@router.get('/resources/stickers/packs/{pack}/categories/{category}/images')
async def list_sticker_category_images(
    pack: str,
    category: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(120, ge=1, le=500),
):
    try:
        images, total = sticker_admin.list_category_images(
            pack, category, offset=offset, limit=limit
        )
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    return {
        'ok': True,
        'total': total,
        'items': [_sticker_image_payload(pack, category, image) for image in images],
    }


@router.put('/resources/stickers/packs/{pack}/categories/{category}/description')
async def update_sticker_category_description(
    pack: str, category: str, payload: dict = Body(...)
):
    try:
        sticker_admin.set_category_description(pack, category, payload.get('description'))
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'updated the description of sticker category `{pack}/{category}`',
    )
    return {'ok': True, 'item': _sticker_pack_after(pack)}


@router.post('/resources/stickers/packs/{pack}/categories/{category}/enabled')
async def set_sticker_category_enabled(
    pack: str, category: str, payload: dict | None = Body(default=None)
):
    enabled = _sticker_flag(payload)
    try:
        await _sticker_rename_with_retry(
            lambda: sticker_admin.set_category_enabled(pack, category, enabled)
        )
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'{"enabled" if enabled else "disabled"} sticker category `{pack}/{category}`',
    )
    return {'ok': True, 'item': _sticker_pack_after(pack)}


@router.post('/resources/stickers/upload')
async def upload_sticker_images(
    pack: str = Query(...),
    category: str = Query(...),
    files: list[UploadFile] = File(...),
):
    uploads: list[tuple[str, bytes]] = []
    try:
        if len(files) > sticker_admin.MAX_UPLOAD_FILES:
            raise sticker_admin.StickerAdminError(
                'too_many_files',
                f'一次最多上传 {sticker_admin.MAX_UPLOAD_FILES} 张',
                detail={'limit': sticker_admin.MAX_UPLOAD_FILES},
            )
        for upload in files:
            try:
                # 多读一字节即判超限：整包读进内存再比大小，超限请求会先把内存吃掉。
                payload = await upload.read(sticker_admin.MAX_IMAGE_BYTES + 1)
                uploads.append((str(upload.filename or ''), payload))
            finally:
                await upload.close()
        items = sticker_admin.store_uploads(pack, category, uploads)
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'uploaded {len(items)} images to sticker category `{pack}/{category}`',
    )
    return {'ok': True, 'items': items, 'item': _sticker_pack_after(pack)}


@router.delete('/resources/stickers/packs/{pack}/categories/{category}/images')
async def delete_sticker_image(pack: str, category: str, name: str = Query(...)):
    try:
        sticker_admin.delete_image(pack, category, name)
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _audit_sticker_delete(
        'sticker_image_deleted',
        f'删除表情包图片：{pack}/{category}/{name}',
        pack=pack,
        category=category,
        name=name,
    )
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'deleted image `{name}` from sticker category `{pack}/{category}`',
    )
    return {'ok': True, 'item': _sticker_pack_after(pack)}


@router.delete('/resources/stickers/packs/{pack}/categories/{category}')
async def delete_sticker_category(pack: str, category: str):
    try:
        deleted = sticker_admin.delete_category(pack, category)
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _audit_sticker_delete(
        'sticker_category_deleted',
        f"删除表情包分类：{pack}/{category}（{deleted['images']} 张图）",
        pack=pack,
        category=category,
        **deleted,
    )
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'deleted sticker category `{pack}/{category}` ({deleted["images"]} images)',
    )
    return {'ok': True, 'deleted': deleted, 'item': _sticker_pack_after(pack)}


@router.delete('/resources/stickers/packs/{pack}')
async def delete_sticker_pack(pack: str):
    try:
        deleted = sticker_admin.delete_pack(pack)
    except sticker_admin.StickerAdminError as exc:
        raise _sticker_http_error(exc) from exc
    _audit_sticker_delete(
        'sticker_pack_deleted',
        f"删除表情包：{pack}（{deleted['images']} 张图）",
        pack=pack,
        **deleted,
    )
    _record_console_action(
        category='sticker',
        audience=AUDIENCE_FRONTDOOR,
        action=f'deleted sticker pack `{pack}` ({deleted["images"]} images)',
    )
    return {'ok': True, 'deleted': deleted}


def _memory_normalize_scope(value: Any) -> str:
    """管理面作用域：空 / local / global 指全局；其余按群作用域键解析。"""
    raw = str(value or '').strip()
    return '' if raw.lower() in {'', 'local', 'default', 'global'} else raw


def _memory_scope_from_request(request: Request) -> str:
    params = request.query_params or {}
    domain = str(params.get('domain') or '').strip()
    if domain:
        return domain
    return _memory_normalize_scope(params.get('scope'))


def _memory_action_label(manager: Any, memory_id: str) -> str:
    """Model-facing label: the block prints no ids, so name the current line."""
    resolver = getattr(manager, 'memory_line_for_id', None)
    try:
        number = int(resolver(memory_id)) if callable(resolver) else 0
    except Exception:
        number = 0
    return f'line {number}' if number else f'id `{memory_id}`'


def _runtime_memory_manager(scope: str = ''):
    agent = get_agent()
    raw_key = str(scope or '').strip()
    if raw_key.split(':', 1)[0] in {'session', 'group', 'dm', 'task'} and ':' in raw_key:
        # 域键（`session:<key>` / `group:<scope>` / `dm:<scope>` / `task:<id>`）与管理面
        # 新的域目录同一套写法；裸作用域键仍走旧解析。
        return _runtime_memory_manager_for_domain(raw_key)
    normalized_scope = _memory_normalize_scope(scope)
    if normalized_scope:
        router = getattr(agent, 'memory_scope_router', None)
        if router is None:
            raise HTTPException(status_code=503, detail='memory_scope_unavailable')
        manager = router.manager_for_scope(normalized_scope)
        if manager is None:
            raise HTTPException(
                status_code=404,
                detail={'code': 'memory_scope_not_found', 'message': 'unknown memory scope'},
            )
        return manager
    manager = getattr(agent, 'memory_manager', None)
    if manager is None:
        service = getattr(agent, 'main_task_service', None)
        manager = getattr(service, 'memory_manager', None) if service is not None else None
    if manager is None:
        raise HTTPException(status_code=503, detail='memory_manager_unavailable')
    return manager


def _memory_domain_from_request(request: Request) -> str:
    params = request.query_params or {}
    return str(params.get('domain') or params.get('scope') or '').strip()


def _memory_router():
    agent = get_agent()
    router = getattr(agent, 'memory_scope_router', None)
    if router is None:
        raise HTTPException(status_code=503, detail='memory_scope_unavailable')
    return router


def _memory_domain_key_is_wellformed(domain_key: Any) -> bool:
    kind, sep, raw = str(domain_key or '').strip().partition(':')
    return bool(sep) and kind in {'session', 'group', 'dm', 'task'} and bool(raw.strip())


def _runtime_memory_manager_for_domain(
    domain_key: str,
    *,
    read_only: bool = False,
    allow_missing: bool = False,
):
    """按域键取管理器；未知域回 404，不回落到全局。

    `allow_missing=True` 供浏览面读道使用：域键写得对、但这个会话/任务还没有私有记忆
    （目录没落盘）时返回 None，由调用方回空列表——选一个空域不是错误。
    """
    key = str(domain_key or '').strip()
    if not key or key.lower() in {'global', 'local', 'default'}:
        return _runtime_memory_manager('')
    manager = _memory_router().manager_for_domain(key, read_only=read_only)
    if manager is None and allow_missing and _memory_domain_key_is_wellformed(key):
        return None
    if manager is None:
        raise HTTPException(
            status_code=404,
            detail={'code': 'memory_domain_not_found', 'message': 'unknown memory domain'},
        )
    return manager


async def _memory_domain_catalog(*, with_previews: bool = True) -> list[dict[str, Any]]:
    """记忆域目录：全局 + 外部私聊 / 本地会话 / 群会话 / 任务。

    只读列举：不建 manager、不起 worker。标题与预览复用 CEO 会话目录那一份，
    任务取任务大厅的标题与更新时间。聚合读面每几秒就要跑一次，它传
    `with_previews=False` 跳过会话目录与任务大厅那两次重活。
    """
    from g3ku.runtime.memory_scope_router import DOMAIN_GLOBAL, DOMAIN_PRIVATE

    agent = get_agent()
    router = getattr(agent, 'memory_scope_router', None)
    if router is None:
        return [
            {
                'domain': DOMAIN_GLOBAL,
                'domain_key': DOMAIN_GLOBAL,
                'kind': 'global',
                'title': '全局记忆',
                'session_key': '',
                'task_id': '',
                'preview_text': '',
                'updated_at': '',
                'exists': True,
            }
        ]
    session_manager = getattr(agent, 'sessions', None)
    previews = (
        await _memory_local_sync_preview_map(session_manager)
        if with_previews and session_manager is not None
        else {}
    )
    local_session_keys: list[str] = []
    try:
        rows = list(session_manager.list_sessions() or []) if session_manager is not None else []
    except Exception:
        rows = []
    for row in rows:
        key = str((row or {}).get('key') or '').strip()
        if key.startswith('web:'):
            local_session_keys.append(key)
    task_rows: list[dict[str, Any]] = []
    if with_previews:
        try:
            service = _service()
            tasks = await asyncio.to_thread(service.query_service.get_tasks, None, 'all')
            for item in list(tasks or []):
                payload = item.model_dump(mode='json') if hasattr(item, 'model_dump') else dict(item or {})
                if str(payload.get('task_id') or '').strip():
                    task_rows.append(payload)
        except Exception:
            task_rows = []
    domains = list(
        router.list_domains(
            session_keys=local_session_keys,
            task_ids=[str(row.get('task_id') or '') for row in task_rows],
        )
        or []
    )
    task_titles = {
        str(row.get('task_id') or '').strip(): str(row.get('title') or row.get('goal') or '').strip()
        for row in task_rows
    }
    task_updated = {
        str(row.get('task_id') or '').strip(): str(row.get('updated_at') or '').strip()
        for row in task_rows
    }
    enriched: list[dict[str, Any]] = []
    for domain in domains:
        session_key = str(domain.get('session_key') or '').strip()
        task_id = str(domain.get('task_id') or '').strip()
        preview = previews.get(session_key) or {}
        title = str(domain.get('title') or '').strip()
        if session_key and preview.get('title'):
            title = str(preview.get('title') or '').strip() or title
        if task_id and task_titles.get(task_id):
            title = task_titles[task_id]
        enriched.append(
            {
                **domain,
                'domain': str(domain.get('domain') or DOMAIN_PRIVATE),
                'title': title or str(domain.get('domain_key') or ''),
                'preview_text': str(preview.get('preview_text') or '').strip(),
                'updated_at': str(preview.get('updated_at') or task_updated.get(task_id) or '').strip(),
            }
        )
    return enriched


@router.get('/memory/domains')
async def get_memory_domains():
    """记忆域目录：查看记忆的「选择会话或任务」弹窗与聚合读面共用。"""
    return {'ok': True, 'items': await _memory_domain_catalog()}


def _memory_row_domain_fields(domain: dict[str, Any]) -> dict[str, Any]:
    return {
        'domain': str(domain.get('domain') or ''),
        'domain_key': str(domain.get('domain_key') or ''),
        'domain_kind': str(domain.get('kind') or ''),
        'domain_label': str(domain.get('title') or ''),
        'domain_session_key': str(domain.get('session_key') or ''),
        'domain_task_id': str(domain.get('task_id') or ''),
    }


async def _memory_aggregate_page(kind: str, *, limit: int, offset: int) -> dict[str, Any]:
    """跨所有域归并一页：每域只读到本面上界，再按时间归并、切片。

    读侧一律用只读 manager：列举与读投影不建布局、不起 worker，读完即关。
    """
    agent = get_agent()
    if getattr(agent, 'memory_scope_router', None) is None:
        # 没有记忆路由的装配只有一个全局域：退回单域读，行为与聚合前一致。
        manager = _runtime_memory_manager('')
        reader = getattr(manager, {
            'queue': 'list_queue_page',
            'processed': 'list_processed_page',
            'failed': 'list_failed_page',
        }.get(kind, ''), None)
        if not callable(reader):
            raise HTTPException(status_code=503, detail='memory_queue_unavailable')
        payload = await reader(limit=limit, offset=offset)
        return {
            'items': list((payload or {}).get('items') or []),
            'total': int((payload or {}).get('total', 0) or 0),
            'has_more': bool((payload or {}).get('has_more', False)),
        }
    domains = await _memory_domain_catalog(with_previews=False)
    window = max(int(limit or 0), 0) + max(int(offset or 0), 0)
    reader_name = {
        'queue': 'list_queue_page',
        'processed': 'list_processed_page',
        'failed': 'list_failed_page',
    }.get(kind, '')
    if not reader_name:
        raise HTTPException(status_code=400, detail='memory_aggregate_kind_invalid')
    rows: list[dict[str, Any]] = []
    domain_total = 0
    for domain in domains:
        domain_key = str(domain.get('domain_key') or '')
        try:
            manager = _memory_router().manager_for_domain(domain_key, read_only=True)
        except HTTPException:
            manager = None
        if manager is None:
            continue
        reader = getattr(manager, reader_name, None)
        if not callable(reader):
            continue
        try:
            payload = await reader(limit=max(window, 1), offset=0)
        except Exception:
            continue
        finally:
            if domain_key not in {'', 'global'}:
                close = getattr(manager, 'close', None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001 - 只读 manager 关闭失败不影响这一页
                        pass
        fields = _memory_row_domain_fields(domain)
        domain_rows = [
            row
            for row in list((payload or {}).get('items') or [])
            if isinstance(row, dict)
        ]
        for row in domain_rows:
            rows.append({**row, **fields})
        try:
            reported_total = int((payload or {}).get('total', 0) or 0)
        except (TypeError, ValueError):
            reported_total = 0
        # 每域只取回本页窗口内的行，取回条数不是该域总数；总数用各域自报的 total 求和。
        domain_total += max(reported_total, len(domain_rows))
    if kind == 'queue':
        rows.sort(key=lambda item: (str(item.get('created_at') or ''), str(item.get('request_id') or '')))
    elif kind == 'processed':
        rows.sort(key=lambda item: str(item.get('processed_at') or ''), reverse=True)
    else:
        rows.sort(key=lambda item: str(item.get('parked_at') or item.get('failed_at') or ''), reverse=True)
    total = domain_total
    page = rows[offset : offset + limit]
    return {'items': page, 'total': total, 'has_more': offset + limit < total}


async def _memory_processing_count() -> int:
    """跨所有域统计「正在处理的记忆」：status=processing 的队列行，不含排队中的。

    退出快照要把这一项报给操作员：退出会中断正在跑的批次，但队列行留在盘上，
    下次启动 `collect_due_batch` 会重新拾起队头的 processing 行继续跑。读侧一律
    用只读 manager、读完即关，与聚合读面同一套生命周期。
    """
    agent = get_agent()
    if getattr(agent, 'memory_scope_router', None) is None:
        # 没有记忆路由的装配只有一个全局域：与 `_memory_aggregate_page` 同款退路。
        try:
            manager = _runtime_memory_manager('')
        except HTTPException:
            return 0
        counter = getattr(manager, 'count_queue_requests', None)
        if not callable(counter):
            return 0
        try:
            return int(counter(status='processing') or 0)
        except Exception:
            return 0
    domains = await _memory_domain_catalog(with_previews=False)
    total = 0
    for domain in domains:
        domain_key = str(domain.get('domain_key') or '')
        try:
            manager = _memory_router().manager_for_domain(domain_key, read_only=True)
        except HTTPException:
            manager = None
        if manager is None:
            continue
        counter = getattr(manager, 'count_queue_requests', None)
        try:
            if callable(counter):
                total += int(counter(status='processing') or 0)
        except Exception:
            pass
        finally:
            if domain_key not in {'', 'global'}:
                close = getattr(manager, 'close', None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001 - 只读 manager 关闭失败不影响计数
                        pass
    return total


@router.get('/memory/scopes')
async def get_memory_scopes():
    """记忆作用域清单：本地 + 外部会话注册表里出现过的群/DM。"""
    agent = get_agent()
    router = getattr(agent, 'memory_scope_router', None)
    if router is None:
        return {'ok': True, 'items': [{'scope': '', 'kind': 'local', 'title': '本地记忆', 'session_key': ''}]}
    return {'ok': True, 'items': list(router.list_scopes() or [])}


async def _memory_local_sync_preview_map(session_manager: Any) -> dict[str, dict[str, str]]:
    """会话目录里的标题/最新预览；与 CEO 会话栏共用同一份摘要。"""
    try:
        from g3ku.runtime.ceo_catalog_offload import build_ceo_session_catalog_async

        catalog = await build_ceo_session_catalog_async(
            session_manager,
            active_session_id='',
        )
    except Exception:
        return {}
    previews: dict[str, dict[str, str]] = {}
    rows = list(catalog.get('items') or [])
    for group in list(catalog.get('channel_groups') or []):
        rows.extend(list((group or {}).get('items') or []))
    for row in rows:
        if not isinstance(row, dict):
            continue
        session_key = str(row.get('session_id') or '').strip()
        if not session_key:
            continue
        previews[session_key] = {
            'title': str(row.get('title') or '').strip(),
            'preview_text': str(row.get('preview_text') or '').strip(),
            'updated_at': str(row.get('updated_at') or '').strip(),
        }
    return previews


def _memory_local_sync_fallback_preview(session_manager: Any, session_key: str) -> dict[str, str]:
    """目录未覆盖的会话（常见于隐藏渠道行）从转录尾部补预览。"""
    try:
        checker = getattr(session_manager, 'has_transcript', None)
        if callable(checker) and not checker(session_key):
            return {}
        session = session_manager.get_or_create(session_key)
    except Exception:
        return {}
    try:
        from g3ku.runtime.web_ceo_sessions import (
            channel_session_title_override,
            summarize_preview_text,
            transcript_messages,
        )

        messages = transcript_messages(session)
        preview_text = ''
        updated_at = ''
        for item in reversed(messages):
            content = item.get('content') if isinstance(item, dict) else ''
            if not updated_at and isinstance(item, dict):
                updated_at = str(item.get('timestamp') or '').strip()
            preview = summarize_preview_text(content or '')
            if preview:
                preview_text = preview
                break
        return {
            'title': channel_session_title_override(session),
            'preview_text': preview_text,
            'updated_at': updated_at,
        }
    except Exception:
        return {}


async def _memory_local_sync_catalog(*, with_previews: bool = True) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from g3ku.runtime import memory_sync_settings
    from g3ku.runtime.external_sessions import get_external_session_registry
    from g3ku.runtime.session_trust import session_trust

    agent = get_agent()
    session_manager = getattr(agent, 'sessions', None)
    if session_manager is None:
        raise HTTPException(status_code=503, detail='session_manager_unavailable')
    previews = await _memory_local_sync_preview_map(session_manager) if with_previews else {}
    items: list[dict[str, Any]] = []
    entries: dict[str, Any] = {}

    def _item(
        *,
        session_key: str,
        title: str,
        kind: str,
        trust: str,
        origin: str,
        hidden: bool,
        entry: Any = None,
        preview_text: str = '',
        updated_at: str = '',
    ) -> dict[str, Any]:
        default_enabled = memory_sync_settings.default_local_sync(session_key, entry=entry)
        mode = memory_sync_settings.get_session_mode(session_key)
        override_enabled = (
            None
            if mode == memory_sync_settings.MODE_INHERIT
            else mode == memory_sync_settings.MODE_ENABLED
        )
        effective_enabled = memory_sync_settings.effective_local_sync(session_key, entry=entry)
        if kind == 'local':
            identity_label = '本地会话'
        elif kind == 'group':
            identity_label = '群会话'
        elif trust == 'owner':
            identity_label = '操作员私聊'
        else:
            identity_label = '第三方私聊'
        return {
            'session_key': session_key,
            'title': title or session_key,
            'preview_text': str(preview_text or '').strip(),
            'updated_at': str(updated_at or '').strip(),
            'session_kind': kind,
            'session_origin': origin,
            'trust': trust,
            'identity_label': identity_label,
            'hidden': bool(hidden),
            'default_enabled': bool(default_enabled),
            'override_enabled': override_enabled,
            'effective_enabled': bool(effective_enabled),
            'customized': override_enabled is not None,
        }

    # 只列外部会话：本地会话永远读本地记忆，没有可设置的隔离面，因此不进入这张清单，
    # PUT 也随之拒绝 web: 键（未知会话）。
    try:
        registry_entries = list(get_external_session_registry().list_entries() or [])
    except Exception:
        registry_entries = []
    for entry in registry_entries:
        session_key = str(getattr(entry, 'session_key', '') or '').strip()
        if not session_key or session_key in entries:
            continue
        kind = memory_sync_settings.session_kind(session_key, entry=entry)
        if kind == 'local':
            continue
        preview = previews.get(session_key) or {}
        if with_previews and not preview:
            preview = _memory_local_sync_fallback_preview(session_manager, session_key)
        items.append(
            _item(
                session_key=session_key,
                title=(
                    preview.get('title')
                    or str(getattr(entry, 'title', '') or '').strip()
                    or str(getattr(entry, 'external_key', '') or '').strip()
                    or session_key
                ),
                kind=kind,
                trust=session_trust(session_key),
                origin='external',
                hidden=bool(getattr(entry, 'hidden', False)),
                entry=entry,
                preview_text=preview.get('preview_text', ''),
                updated_at=(
                    preview.get('updated_at')
                    or str(getattr(entry, 'last_inbound_at', '') or '').strip()
                    or str(getattr(entry, 'created_at', '') or '').strip()
                ),
            )
        )
        entries[session_key] = entry
    # 先按最近活跃倒序，再按 tab 种类稳定分组；前端只投影当前 tab。
    items.sort(
        key=lambda item: (
            str(item.get('updated_at') or ''),
            str(item.get('title') or '').lower(),
            item['session_key'],
        ),
        reverse=True,
    )
    kind_rank = {'dm': 0, 'group': 1}
    items.sort(key=lambda item: kind_rank.get(str(item.get('session_kind') or ''), 2))
    return items, entries


@router.get('/memory/local-sync/sessions')
async def get_memory_local_sync_sessions():
    items, _entries = await _memory_local_sync_catalog()
    return {'ok': True, 'items': items}


def _memory_isolation_switch_action_text(*, isolated: bool) -> str:
    """切换通知的正文：读写两侧后果 + `scope` 参数是否作废，一次说清。"""
    if isolated:
        return (
            "isolated this session from global memory: it can no longer read or write global "
            "long-term memory, and the `scope` argument of `memory_update` has no effect here — "
            "every memory change lands in this session's private memory"
        )
    return (
        "re-enabled global memory for this session: it can read and write global long-term "
        "memory again, and `memory_update` with `scope=\"global\"` writes global memory"
    )


@router.put('/memory/local-sync/sessions')
async def update_memory_local_sync_sessions(payload: dict | None = Body(default=None)):
    from g3ku.runtime import memory_sync_settings

    body = dict(payload or {})
    raw_items = body.get('items')
    if not isinstance(raw_items, list):
        raise HTTPException(
            status_code=400,
            detail={'code': 'local_sync_items_required', 'message': 'items must be an array'},
        )
    _items, known = await _memory_local_sync_catalog(with_previews=False)
    updates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            raise HTTPException(
                status_code=400,
                detail={'code': 'local_sync_item_invalid', 'message': 'each item must be an object'},
            )
        session_key = str(raw.get('session_key') or raw.get('sessionKey') or '').strip()
        mode = memory_sync_settings.normalize_mode(raw.get('mode'))
        if not session_key or session_key not in known:
            raise HTTPException(
                status_code=400,
                detail={
                    'code': 'local_sync_session_unknown',
                    'message': 'unknown session',
                    'session_key': session_key,
                },
            )
        if not mode:
            raise HTTPException(
                status_code=400,
                detail={
                    'code': 'local_sync_mode_invalid',
                    'message': 'mode must be inherit, enabled or disabled',
                    'session_key': session_key,
                },
            )
        if session_key in seen:
            raise HTTPException(
                status_code=400,
                detail={
                    'code': 'local_sync_session_duplicate',
                    'message': 'duplicate session',
                    'session_key': session_key,
                },
            )
        seen.add(session_key)
        updates.append((session_key, mode))
    # 切换通知按「实际隔离态」判读：override 改了但生效结果没变（例如 inherit 落回
    # 同一个默认值）不算切换，模型不需要一条说"什么都没变"的通知。
    before_isolated = {
        session_key: memory_sync_settings.is_global_memory_isolated(session_key)
        for session_key, _mode in updates
    }
    changed = memory_sync_settings.set_session_modes(updates)
    for session_key, _mode in updates:
        after_isolated = memory_sync_settings.is_global_memory_isolated(session_key)
        if after_isolated == before_isolated.get(session_key):
            continue
        _record_console_action(
            category='memory_scope',
            audience=AUDIENCE_ALL,
            scope=session_scope(session_key),
            action=_memory_isolation_switch_action_text(isolated=after_isolated),
        )
    agent = get_agent()
    audit_logged = False
    audit_error = ''
    try:
        manager = getattr(agent, 'memory_manager', None)
        if manager is None:
            raise RuntimeError('memory_manager_unavailable')
        _append_memory_admin_audit_event(
            manager,
            {
                'action': 'local_memory_sync_update',
                'changed': changed,
                'items': [
                    {'session_key': session_key, 'mode': mode}
                    for session_key, mode in updates
                ],
            },
        )
        audit_logged = True
    except Exception as exc:  # noqa: BLE001 - 设置已落盘，审计失败要可见但不回滚
        audit_error = str(exc or 'memory_admin_audit_write_failed').strip()
    items, _entries = await _memory_local_sync_catalog()
    return {
        'ok': True,
        'items': items,
        'changed': changed,
        'audit_logged': audit_logged,
        'audit_error': audit_error,
    }


def _memory_admin_mutations_enabled() -> bool:
    return _StandaloneResourceService._bool_env('G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS', default=False)


def _memory_admin_mutation_disabled() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            'code': 'memory_admin_mutation_disabled',
            'message': 'memory admin mutations are disabled',
        },
    )


# 管理面是操作员本地面：入队必须带 owner 会话键，否则记忆门按第三方会话丢弃。
MEMORY_ADMIN_SESSION_KEY = "internal:memory_admin"


def _memory_admin_audit_path(manager: Any) -> Path:
    workspace = Path(getattr(manager, 'workspace', Path.cwd()))
    return workspace / 'memory' / 'admin_audit.jsonl'


def _append_memory_admin_audit_event(manager: Any, payload: dict[str, Any]) -> None:
    path = _memory_admin_audit_path(manager)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(payload or {}), ensure_ascii=False)
    with path.open('a', encoding='utf-8') as fh:
        fh.write(line + '\n')


def _queue_row_to_dict(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    field_names = getattr(type(row), '__dataclass_fields__', None)
    if isinstance(field_names, dict):
        return {name: getattr(row, name) for name in field_names}
    keys = (
        'request_id',
        'op',
        'decision_source',
        'payload_text',
        'created_at',
        'status',
        'processing_started_at',
        'last_error_text',
        'last_error_at',
        'retry_after',
        'trigger_source',
        'session_key',
    )
    return {name: getattr(row, name) for name in keys if hasattr(row, name)}


def _queue_row_with_update(row: Any, **updates: Any) -> Any:
    payload = {**_queue_row_to_dict(row), **updates}
    field_names = getattr(type(row), '__dataclass_fields__', None)
    if isinstance(field_names, dict):
        return row.__class__(**payload)
    return payload


async def _retry_memory_queue_head_with_fallback(
    manager: Any,
    *,
    reason: str,
    request_id: str,
) -> dict[str, Any]:
    retry_fn = getattr(manager, 'retry_queue_head', None)
    if callable(retry_fn):
        item = retry_fn(reason=reason)
        if isawaitable(item):
            item = await item
        if isinstance(item, dict):
            item_dict = dict(item)
        else:
            item_dict = _queue_row_to_dict(item)
        try:
            _append_memory_admin_audit_event(
                manager,
                {
                    'action': 'retry_head',
                    'reason': reason,
                    'request_id': request_id,
                    'queue_head_request_id': str(item_dict.get('request_id') or '').strip(),
                    'result': 'ok',
                    'timestamp': now_iso(),
                },
            )
            item_dict['audit_logged'] = True
        except Exception as exc:
            item_dict['audit_logged'] = False
            item_dict['audit_error'] = str(exc or 'memory admin audit write failed').strip()
        return item_dict

    reader = getattr(manager, '_read_queue_requests', None)
    writer = getattr(manager, '_write_queue_requests', None)
    if not callable(reader) or not callable(writer):
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'memory_admin_retry_unavailable',
                'message': 'memory queue retry is unavailable',
            },
        )

    async def _mutate_and_audit() -> dict[str, Any]:
        rows = reader()
        if isawaitable(rows):
            rows = await rows
        rows = list(rows or [])
        if not rows:
            raise HTTPException(
                status_code=409,
                detail={
                    'code': 'memory_admin_queue_empty',
                    'message': 'memory queue is empty',
                },
            )

        original_rows = list(rows)
        head = rows[0]
        head_data = _queue_row_to_dict(head)
        if str(head_data.get('status') or '').strip().lower() != 'processing':
            raise HTTPException(
                status_code=409,
                detail={
                    'code': 'memory_admin_retry_not_applicable',
                    'message': 'queue head is not in processing state',
                },
            )
        retry_after_cleared = bool(str(head_data.get('retry_after') or '').strip())
        rows[0] = _queue_row_with_update(head, retry_after='')
        write_result = writer(rows)
        if isawaitable(write_result):
            await write_result

        try:
            _append_memory_admin_audit_event(
                manager,
                {
                    'action': 'retry_head',
                    'reason': reason,
                    'request_id': request_id,
                    'queue_head_request_id': str(head_data.get('request_id') or '').strip(),
                    'result': 'ok',
                    'timestamp': now_iso(),
                },
            )
        except Exception as exc:
            rollback_result = writer(original_rows)
            if isawaitable(rollback_result):
                await rollback_result
            raise HTTPException(
                status_code=503,
                detail={
                    'code': 'memory_admin_audit_failed',
                    'message': 'memory admin audit write failed',
                },
            ) from exc

        return {
            'request_id': str(head_data.get('request_id') or '').strip(),
            'status': str(head_data.get('status') or '').strip(),
            'retry_after_cleared': retry_after_cleared,
            'last_error_text': str(head_data.get('last_error_text') or '').strip(),
            'reason': reason,
            'audit_logged': True,
        }

    lock = getattr(manager, '_io_lock', None)
    if hasattr(lock, '__enter__') and hasattr(lock, '__exit__'):
        with lock:
            return await _mutate_and_audit()
    return await _mutate_and_audit()


def _memory_read_error(*, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            'code': str(code or '').strip(),
            'message': str(message or '').strip(),
        },
    )


def _audit_read_error(*, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            'code': str(code or '').strip(),
            'message': str(message or '').strip(),
        },
    )


@router.get('/memory/queue')
async def get_memory_queue(
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    scope: str = Query(''),
    domain: str = Query(''),
):
    if not str(scope or '').strip() and not str(domain or '').strip():
        payload = await _memory_aggregate_page('queue', limit=limit, offset=offset)
        return {
            'ok': True,
            'items': list(payload.get('items') or []),
            'total': int(payload.get('total', 0) or 0),
            'has_more': bool(payload.get('has_more', False)),
        }
    manager = _runtime_memory_manager_for_domain(domain or scope)
    reader = getattr(manager, 'list_queue_page', None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail='memory_queue_unavailable')
    try:
        payload = await reader(limit=limit, offset=offset)
    except Exception as exc:
        raise _memory_read_error(
            code='memory_queue_read_failed',
            message='记忆队列暂时不可读取，请稍后刷新。',
        ) from exc
    return {
        'ok': True,
        'items': list(payload.get('items') or []),
        'total': int(payload.get('total', 0) or 0),
        'has_more': bool(payload.get('has_more', False)),
    }


@router.get('/memory/processed')
async def get_memory_processed(
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    scope: str = Query(''),
    domain: str = Query(''),
):
    if not str(scope or '').strip() and not str(domain or '').strip():
        payload = await _memory_aggregate_page('processed', limit=limit, offset=offset)
        return {
            'ok': True,
            'items': list(payload.get('items') or []),
            'total': int(payload.get('total', 0) or 0),
            'has_more': bool(payload.get('has_more', False)),
        }
    manager = _runtime_memory_manager_for_domain(domain or scope)
    reader = getattr(manager, 'list_processed_page', None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail='memory_processed_unavailable')
    try:
        payload = await reader(limit=limit, offset=offset)
    except Exception as exc:
        raise _memory_read_error(
            code='memory_processed_read_failed',
            message='已处理记忆暂时不可读取，请稍后刷新。',
        ) from exc
    return {
        'ok': True,
        'items': list(payload.get('items') or []),
        'total': int(payload.get('total', 0) or 0),
        'has_more': bool(payload.get('has_more', False)),
    }


@router.get('/memory/current')
async def get_current_memories(scope: str = Query(''), domain: str = Query('')):
    manager = _runtime_memory_manager_for_domain(domain or scope, allow_missing=True)
    if manager is None:
        return {'ok': True, 'items': [], 'total': 0, 'mutations_enabled': True}
    reader = getattr(manager, 'list_current_memories', None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail='memory_current_unavailable')
    try:
        items = reader()
        if isawaitable(items):
            items = await items
    except Exception as exc:
        raise _memory_read_error(
            code='memory_current_read_failed',
            message='当前记忆暂时不可读取，请稍后刷新。',
        ) from exc
    return {
        'ok': True,
        'items': list(items or []),
        'total': len(list(items or [])),
        # 记忆内容编辑/删除面不再受 env 门控（审计 + 前端二次确认弹窗即防护），恒为可用。
        'mutations_enabled': True,
    }


@router.get('/memory/retired')
async def get_retired_memories(
    scope: str = Query(''),
    domain: str = Query(''),
    q: str = Query(''),
    limit: int = Query(20),
    offset: int = Query(0),
):
    """已退场记忆的只读列表：分页，可按正文、关键词或 ID 搜索。"""
    manager = _runtime_memory_manager_for_domain(domain or scope, allow_missing=True)
    if manager is None:
        return {'ok': True, 'items': [], 'total': 0, 'limit': limit, 'offset': offset, 'has_more': False}
    reader = getattr(manager, 'list_retired_memories', None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail='memory_retired_unavailable')
    try:
        payload = reader(query=q, limit=limit, offset=offset)
        if isawaitable(payload):
            payload = await payload
    except Exception as exc:
        raise _memory_read_error(
            code='memory_retired_read_failed',
            message='归并记忆暂时不可读取，请稍后刷新。',
        ) from exc
    return dict(payload or {'ok': True, 'items': [], 'total': 0, 'limit': limit, 'offset': offset, 'has_more': False})


@router.post('/memory/keyword-backfill')
async def trigger_keyword_backfill(scope: str = Query(''), domain: str = Query('')):
    """给已退场但没有检索关键词的记忆排一批补关键词请求。"""
    manager = _runtime_memory_manager_for_domain(domain or scope, allow_missing=True)
    if manager is None:
        raise HTTPException(status_code=404, detail='memory_domain_not_found')
    trigger = getattr(manager, 'queue_keyword_backfill', None)
    if not callable(trigger):
        raise HTTPException(status_code=503, detail='memory_keyword_backfill_unavailable')
    try:
        result = trigger()
        if isawaitable(result):
            result = await result
    except Exception as exc:
        raise _memory_read_error(
            code='memory_keyword_backfill_failed',
            message='补关键词请求暂时无法入队，请稍后重试。',
        ) from exc
    return dict(result or {'ok': False, 'reason': 'unknown', 'memory_ids': []})


@router.post('/memory/current/update')
async def update_current_memory(request: Request, payload: dict | None = Body(default=None)):
    """管理页编辑不再直写记忆库：它入队，由记忆 agent 落库。

    两条写道就等于两套闸门——内容扫描、容量梯子、带 before/after 的台账、note 所有权
    两轴原先都只长在队列那一侧。现在只剩一扇门，操作员的原话和 CEO 的请求走同一条道。
    """
    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    body = dict(payload or {})
    memory_id = str(body.get('memory_id') or '').strip()
    memory_body = str(body.get('memory_body') or '').strip()
    minimal_memory = body.get('minimal_memory')
    normalized_minimal = str(minimal_memory).strip() if minimal_memory is not None else ''
    if normalized_minimal:
        minimal_line = f'新最小记忆：{normalized_minimal}'
    elif minimal_memory is None:
        minimal_line = '最小记忆保持不变。'
    else:
        # 操作员把这一格清空是一次显式动作，不能读成"没改"。
        minimal_line = '这条记忆的最小记忆清空（不要再留任何最小记忆）。'
    if not memory_id:
        raise HTTPException(
            status_code=400,
            detail={'code': 'memory_current_invalid_id', 'message': 'memory_id is required'},
        )
    if not memory_body:
        raise HTTPException(
            status_code=400,
            detail={'code': 'memory_current_invalid', 'message': 'memory_body must not be empty'},
        )
    enqueue = getattr(manager, 'enqueue_operator_request', None)
    if not callable(enqueue):
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_current_unavailable', 'message': 'memory update is unavailable'},
        )
    def _memory_line_label(target_id: str) -> str:
        """The block prints no ids, so an operator's id becomes the line it currently sits on.

        A memory that is not resident (already retired, or already gone) keeps its id in the
        wording: the agent has no line to point at and answers that the target is absent.
        """

        resolver = getattr(manager, 'memory_line_for_id', None)
        number = int(resolver(target_id)) if callable(resolver) else 0
        return f'第 {number} 行' if number else f'（id:{target_id} 已不在常驻块里）'

    request_lines = [
        f'操作员在管理页修改长期记忆 {_memory_line_label(memory_id)}。',
        f'新正文：{memory_body}',
        minimal_line,
        '只改这一条记忆，不要新增也不要删除其它记忆。',
    ]
    try:
        queued = await enqueue(
            op='write',
            decision_source='user',
            payload_text='\n'.join(request_lines),
            trigger_source='admin_ui_edit',
            session_key=MEMORY_ADMIN_SESSION_KEY,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={'code': 'memory_current_invalid', 'message': str(exc or 'invalid memory payload')},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_current_update_failed', 'message': str(exc or 'memory update failed')},
        ) from exc
    item = {
        'memory_id': memory_id,
        'status': str(queued.get('status') or ''),
        'request_id': str(queued.get('request_id') or ''),
        'reason': str(body.get('reason') or 'manual').strip() or 'manual',
    }
    _record_console_action(
        category='memory',
        audience=AUDIENCE_FRONTDOOR,
        scope=memory_scope(_memory_scope_from_request(request)),
        action=f'requested an update to long-term memory ({_memory_action_label(manager, memory_id)})',
    )
    try:
        _append_memory_admin_audit_event(
            manager,
            {
                'action': 'update_current_memory',
                'reason': item['reason'],
                'request_id': str(request.headers.get('x-request-id') or '').strip(),
                'memory_id': memory_id,
                'queued_request_id': item['request_id'],
                'queue_status': item['status'],
                'result': 'queued',
                'timestamp': now_iso(),
            },
        )
        item['audit_logged'] = True
    except Exception as exc:
        item['audit_logged'] = False
        item['audit_error'] = str(exc or 'memory admin audit write failed').strip()
    return {'ok': True, 'item': item, **item}


@router.post('/memory/current/uncompress')
async def uncompress_current_memory(request: Request, payload: dict | None = Body(default=None)):
    """回暖一条被容量压缩降级的记忆：只翻转渲染标记，不改任何正文，所以仍是直操作。

    它往常驻块里加回字符，顶到硬顶会被镜像校验整笔拒回并回滚，读数原样带回来。
    """
    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    body = dict(payload or {})
    memory_id = str(body.get('memory_id') or '').strip()
    if not memory_id:
        raise HTTPException(
            status_code=400,
            detail={'code': 'memory_current_invalid_id', 'message': 'memory_id is required'},
        )
    method = getattr(manager, 'uncompress_current_memory', None)
    if not callable(method):
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_current_unavailable', 'message': 'memory un-compress is unavailable'},
        )
    try:
        item = await method(memory_id)
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail={'code': 'memory_current_not_found', 'message': str(exc or 'memory not found')},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={'code': 'memory_current_invalid', 'message': str(exc or 'invalid memory_id')},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_current_uncompress_failed', 'message': str(exc or 'memory un-compress failed')},
        ) from exc
    if bool((item or {}).get('changed')):
        _record_console_action(
            category='memory',
            audience=AUDIENCE_FRONTDOOR,
            scope=memory_scope(_memory_scope_from_request(request)),
            action=f're-expanded long-term memory ({_memory_action_label(manager, memory_id)})',
        )
    try:
        _append_memory_admin_audit_event(
            manager,
            {
                'action': 'uncompress_current_memory',
                'reason': str(body.get('reason') or 'manual').strip() or 'manual',
                'request_id': str(request.headers.get('x-request-id') or '').strip(),
                'memory_id': memory_id,
                'changed': bool((item or {}).get('changed')),
                'resident_chars_after': int((item or {}).get('resident_chars_after') or 0),
                'timestamp': now_iso(),
            },
        )
    except Exception as exc:
        item['audit_logged'] = False
        item['audit_error'] = str(exc or 'memory admin audit write failed').strip()
    return {'ok': True, 'item': item}


@router.post('/memory/current/delete')
async def delete_current_memories(request: Request, payload: dict | None = Body(default=None)):
    """管理页删除同样只入队：由记忆 agent 决定删除还是归并，正文不再被硬删。

    请求里不带笔记：note 文件的回收只认所有权列（`note_ref` / `consolidated_into`），
    在端点里 unlink 会留下指向空文件的指针。
    """
    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    body = dict(payload or {})
    raw_ids = body.get('memory_ids')
    if not isinstance(raw_ids, list):
        raw_ids = [raw_ids] if raw_ids else []
    memory_ids = [str(item or '').strip() for item in raw_ids if str(item or '').strip()]
    if not memory_ids:
        raise HTTPException(
            status_code=400,
            detail={'code': 'memory_current_invalid_id', 'message': 'memory_ids is required'},
        )
    enqueue = getattr(manager, 'enqueue_operator_request', None)
    if not callable(enqueue):
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_current_unavailable', 'message': 'memory delete is unavailable'},
        )
    reason = str(body.get('reason') or 'manual').strip() or 'manual'
    def _delete_line_label(target_id: str) -> str:
        resolver = getattr(manager, 'memory_line_for_id', None)
        number = int(resolver(target_id)) if callable(resolver) else 0
        return f'第 {number} 行' if number else f'（id:{target_id} 已不在常驻块里）'

    request_lines = [
        '操作员在管理页要求删除长期记忆：' + '、'.join(_delete_line_label(memory_id) for memory_id in memory_ids) + '。',
        f'原因：{reason}',
    ]
    request_lines.append('只处理上面点名的记忆，其它记忆保持不变。')
    try:
        queued = await enqueue(
            op='delete',
            decision_source='user',
            payload_text='\n'.join(request_lines),
            trigger_source='admin_ui_delete',
            session_key=MEMORY_ADMIN_SESSION_KEY,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={'code': 'memory_current_invalid', 'message': str(exc or 'invalid memory_ids')},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_current_delete_failed', 'message': str(exc or 'memory delete failed')},
        ) from exc
    item = {
        'memory_ids': memory_ids,
        'status': str(queued.get('status') or ''),
        'request_id': str(queued.get('request_id') or ''),
        'reason': reason,
    }
    _record_console_action(
        category='memory',
        audience=AUDIENCE_FRONTDOOR,
        scope=memory_scope(_memory_scope_from_request(request)),
        action=(
            'requested deletion of long-term memory ('
            + ', '.join(_memory_action_label(manager, memory_id) for memory_id in memory_ids)
            + ')'
        ),
    )
    try:
        _append_memory_admin_audit_event(
            manager,
            {
                'action': 'delete_current_memories',
                'reason': reason,
                'request_id': str(request.headers.get('x-request-id') or '').strip(),
                'memory_ids': memory_ids,
                'queued_request_id': item['request_id'],
                'queue_status': item['status'],
                'result': 'queued',
                'timestamp': now_iso(),
            },
        )
        item['audit_logged'] = True
    except Exception as exc:
        item['audit_logged'] = False
        item['audit_error'] = str(exc or 'memory admin audit write failed').strip()
    return {'ok': True, 'item': item, **item}


@router.get('/memory/notes/{ref}')
async def get_memory_note(ref: str, scope: str = Query(''), domain: str = Query('')):
    manager = _runtime_memory_manager(domain or scope)
    reader = getattr(manager, 'load_note', None)
    if not callable(reader):
        reader = getattr(manager, 'read_note', None)
    if not callable(reader):
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'memory_note_unavailable',
                'message': '记忆 note 预览暂不可用，请稍后刷新。',
            },
        )
    normalized_ref = str(ref or '').strip()
    if not normalized_ref:
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'memory_note_invalid_ref',
                'message': 'note ref is required',
            },
        )
    if not MEMORY_NOTE_REF_RE.fullmatch(normalized_ref) and not MEMORY_NOTE_HANDLE_RE.fullmatch(normalized_ref):
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'memory_note_invalid_ref',
                'message': 'note ref must match note_[a-z0-9_]+, or a handle shown in the memory block',
            },
        )
    # 句柄先进来就要换成实名：编辑走的是只认实名的写端点，预览若把句柄原样回给前端，
    # 用户点开句柄再保存就会撞 400。
    resolver = getattr(manager, 'resolve_note_ref', None)
    read_ref = resolver(normalized_ref) if callable(resolver) else normalized_ref
    read_ref = str(read_ref or '').strip() or normalized_ref
    try:
        body = reader(read_ref)
        if isawaitable(body):
            body = await body
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={
                'code': 'memory_note_not_found',
                'message': '未找到对应的记忆 note。',
                'ref': normalized_ref,
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'memory_note_invalid_ref',
                'message': str(exc) or 'note ref is required',
            },
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'memory_note_read_failed',
                'message': '读取记忆 note 失败，请稍后重试。',
            },
        ) from exc
    return {
        'ok': True,
        'item': {
            'ref': read_ref,
            'body': str(body or ''),
        },
    }


@router.get('/memory/note-names')
async def resolve_memory_note_names(
    refs: str = Query(''),
    scope: str = Query(''),
    domain: str = Query(''),
    session_key: str = Query(''),
):
    """批量把 note 句柄换算成实名，供轨迹里的「读取记忆」列表显示。

    轨迹里的 note 引用是模型调用时的令牌（常驻块印出的句柄），列表要显示名字就
    必须回到产生这份轨迹的记忆域里解析：带 `session_key` 时按该会话的读取顺序
    （隔离域先、本地兜后）换算，否则走管理页当前作用域。解析不出的引用原样返回，
    前端保留令牌而不是编一个名字。
    """
    requested: list[str] = []
    for item in str(refs or '').split(','):
        normalized = item.strip()
        if not normalized or normalized in requested:
            continue
        if not MEMORY_NOTE_REF_RE.fullmatch(normalized) and not MEMORY_NOTE_HANDLE_RE.fullmatch(normalized):
            continue
        requested.append(normalized)
        if len(requested) >= 50:
            break
    if not requested:
        return {'ok': True, 'names': {}}
    view = None
    normalized_session = str(session_key or '').strip()
    if normalized_session:
        router = getattr(get_agent(), 'memory_scope_router', None)
        if router is not None:
            try:
                view = router.view_for_session(normalized_session)
            except Exception:
                view = None
    if view is not None and callable(getattr(view, 'resolve_note_ref', None)):
        resolver = view.resolve_note_ref
    else:
        manager = _runtime_memory_manager(domain or scope)
        resolver = getattr(manager, 'resolve_note_ref', None)
        if not callable(resolver):
            raise HTTPException(
                status_code=503,
                detail={
                    'code': 'memory_note_unavailable',
                    'message': '记忆 note 名暂不可解析，请稍后刷新。',
                },
            )
    names: dict[str, str] = {}
    for ref in requested:
        try:
            names[ref] = str(resolver(ref) or '').strip() or ref
        except Exception:
            names[ref] = ref
    return {'ok': True, 'names': names}


@router.post('/memory/notes/{ref}/update')
async def update_memory_note(request: Request, ref: str, payload: dict | None = Body(default=None)):
    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    body = dict(payload or {})
    normalized_ref = str(ref or '').strip()
    if not normalized_ref or not MEMORY_NOTE_REF_RE.fullmatch(normalized_ref):
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'memory_note_invalid_ref',
                'message': 'note ref must match note_[a-z0-9_]+',
            },
        )
    method = getattr(manager, 'update_note', None)
    if not callable(method):
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'memory_note_unavailable',
                'message': 'memory note update is unavailable',
            },
        )
    try:
        result = await method(normalized_ref, body=str(body.get('body') or ''))
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail={
                'code': 'memory_note_not_found',
                'message': '未找到对应的记忆 note。',
                'ref': normalized_ref,
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'memory_note_invalid',
                'message': str(exc or 'invalid note body'),
            },
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'memory_note_update_failed',
                'message': '记忆 note 修改未成功，请稍后重试。',
            },
        ) from exc
    item = dict(result or {})
    _record_console_action(
        category='memory',
        audience=AUDIENCE_FRONTDOOR,
        scope=memory_scope(_memory_scope_from_request(request)),
        action=f'updated the body of memory note `{normalized_ref}`',
    )
    try:
        _append_memory_admin_audit_event(
            manager,
            {
                'action': 'update_memory_note',
                'reason': str(body.get('reason') or 'manual').strip() or 'manual',
                'request_id': str(request.headers.get('x-request-id') or '').strip(),
                'ref': normalized_ref,
                'result': 'ok',
                'timestamp': now_iso(),
            },
        )
        item['audit_logged'] = True
    except Exception as exc:
        item['audit_logged'] = False
        item['audit_error'] = str(exc or 'memory admin audit write failed').strip()
    return {'ok': True, 'item': item}


@router.post('/memory/admin/retry-head')
async def retry_memory_queue_head(request: Request, payload: dict | None = Body(default=None)):
    if not _memory_admin_mutations_enabled():
        raise _memory_admin_mutation_disabled()

    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    reason = str((payload or {}).get('reason') or 'manual').strip() or 'manual'
    request_id = str(request.headers.get('x-request-id') or '').strip()
    item = await _retry_memory_queue_head_with_fallback(
        manager,
        reason=reason,
        request_id=request_id,
    )
    _record_console_action(
        category='memory',
        audience=AUDIENCE_FRONTDOOR,
        scope=memory_scope(_memory_scope_from_request(request)),
        action='requested a retry of the memory queue head',
    )
    return {'ok': True, 'item': item}


@router.get('/memory/failed')
async def get_memory_failed(
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    scope: str = Query(''),
    domain: str = Query(''),
):
    if not str(scope or '').strip() and not str(domain or '').strip():
        payload = await _memory_aggregate_page('failed', limit=limit, offset=offset)
        return {
            'ok': True,
            'items': list(payload.get('items') or []),
            'total': int(payload.get('total', 0) or 0),
            'has_more': bool(payload.get('has_more', False)),
            'mutations_enabled': True,
        }
    manager = _runtime_memory_manager_for_domain(domain or scope)
    reader = getattr(manager, 'list_failed_page', None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail='memory_failed_unavailable')
    try:
        payload = await reader(limit=limit, offset=offset)
    except Exception as exc:
        raise _memory_read_error(
            code='memory_failed_read_failed',
            message='失败记忆暂时不可读取，请稍后刷新。',
        ) from exc
    return {
        'ok': True,
        'items': list(payload.get('items') or []),
        'total': int(payload.get('total', 0) or 0),
        'has_more': bool(payload.get('has_more', False)),
        # 失败重试/放弃面不再受 env 门控（审计 + 前端二次确认弹窗即防护），恒为可用。
        'mutations_enabled': True,
    }


@router.get('/memory/failed/{failed_id}/payload')
async def get_memory_failed_payload(
    failed_id: str,
    request_id: str = Query(''),
    start_char: int = Query(1, ge=1),
    scope: str = Query(''),
    domain: str = Query(''),
):
    """失败记忆正文的按需一屏（三面共用 `_memory_payload_window` 的实现）。"""
    return await _memory_payload_window(
        kind='failed',
        key=failed_id,
        request_id=request_id,
        start_char=start_char,
        scope=domain or scope,
    )


@router.get('/memory/processed/{batch_id}/payload')
async def get_memory_processed_payload(
    batch_id: str,
    request_id: str = Query(''),
    start_char: int = Query(1, ge=1),
    scope: str = Query(''),
    domain: str = Query(''),
):
    """已处理批次正文的按需一屏：`request_id` 留空取该批次第一条。"""
    return await _memory_payload_window(
        kind='processed',
        key=batch_id,
        request_id=request_id,
        start_char=start_char,
        scope=domain or scope,
    )


@router.get('/memory/queue/{request_id}/payload')
async def get_memory_queue_payload(
    request_id: str,
    start_char: int = Query(1, ge=1),
    scope: str = Query(''),
    domain: str = Query(''),
):
    """队列请求正文的按需一屏。"""
    return await _memory_payload_window(
        kind='queue',
        key=request_id,
        request_id='',
        start_char=start_char,
        scope=domain or scope,
    )


async def _memory_payload_window(
    *,
    kind: str,
    key: str,
    request_id: str,
    start_char: int,
    scope: str = '',
) -> dict:
    """三面共用的取全文口。

    列表口只投载荷首屏（`payload_char_count` / `payload_char_counts`），取全文走这里：
    字符寻址、响应里的 `start_char`/`end_char` 是本次**实际交付**的区间，前端按它推进，
    不按请求参数推进——单条 MB 级载荷就是这样把详情抽屉冻住的。
    """
    manager = _runtime_memory_manager(scope)
    reader = getattr(manager, 'get_payload_window', None)
    if not callable(reader):
        raise HTTPException(status_code=503, detail='memory_payload_unavailable')
    try:
        item = await reader(
            kind,
            str(key or '').strip(),
            request_id=str(request_id or '').strip(),
            start_char=int(start_char or 1),
        )
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail={
                'code': 'memory_payload_not_found',
                'message': str(exc or 'memory payload not found'),
            },
        ) from exc
    except Exception as exc:
        raise _memory_read_error(
            code='memory_payload_read_failed',
            message='记忆正文暂时不可读取，请稍后刷新。',
        ) from exc
    return {'ok': True, 'item': dict(item or {})}


async def _mutate_memory_failed_record(
    manager: Any,
    failed_id: str,
    *,
    action: str,
    reason: str,
    request_id: str,
) -> dict[str, Any]:
    normalized_failed_id = str(failed_id or '').strip()
    if not normalized_failed_id:
        raise HTTPException(
            status_code=400,
            detail={
                'code': 'memory_failed_invalid_id',
                'message': 'failed_id is required',
            },
        )
    method = getattr(manager, f'{action}_failed_record', None)
    if not callable(method):
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'memory_failed_unavailable',
                'message': 'failed memory operations are unavailable',
            },
        )
    try:
        result = await method(normalized_failed_id, reason=reason)
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail={
                'code': 'memory_failed_not_found',
                'message': str(exc or 'failed memory record not found'),
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                'code': 'memory_failed_not_parked',
                'message': str(exc or 'failed memory record is not parked'),
            },
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                'code': 'memory_failed_mutation_failed',
                'message': str(exc or 'failed memory operation failed'),
            },
        ) from exc
    item = dict(result or {})
    try:
        _append_memory_admin_audit_event(
            manager,
            {
                'action': f'{action}_failed',
                'reason': reason,
                'request_id': request_id,
                'failed_id': normalized_failed_id,
                'result': 'ok',
                'timestamp': now_iso(),
            },
        )
        item['audit_logged'] = True
    except Exception as exc:
        item['audit_logged'] = False
        item['audit_error'] = str(exc or 'memory admin audit write failed').strip()
    return item


@router.post('/memory/failed/{failed_id}/retry')
async def retry_memory_failed_record(request: Request, failed_id: str, payload: dict | None = Body(default=None)):
    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    reason = str((payload or {}).get('reason') or 'manual').strip() or 'manual'
    request_id = str(request.headers.get('x-request-id') or '').strip()
    item = await _mutate_memory_failed_record(
        manager,
        failed_id,
        action='retry',
        reason=reason,
        request_id=request_id,
    )
    _record_console_action(
        category='memory',
        audience=AUDIENCE_FRONTDOOR,
        scope=memory_scope(_memory_scope_from_request(request)),
        action='requested a retry of a failed memory batch',
    )
    return {'ok': True, 'item': item}


@router.post('/memory/failed/{failed_id}/discard')
async def discard_memory_failed_record(request: Request, failed_id: str, payload: dict | None = Body(default=None)):
    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    reason = str((payload or {}).get('reason') or 'manual').strip() or 'manual'
    request_id = str(request.headers.get('x-request-id') or '').strip()
    item = await _mutate_memory_failed_record(
        manager,
        failed_id,
        action='discard',
        reason=reason,
        request_id=request_id,
    )
    _record_console_action(
        category='memory',
        audience=AUDIENCE_FRONTDOOR,
        scope=memory_scope(_memory_scope_from_request(request)),
        action='discarded a failed memory batch',
    )
    return {'ok': True, 'item': item}


@router.post('/memory/dream')
async def trigger_memory_dream(request: Request, payload: dict | None = Body(default=None)):
    """操作员手动触发一次全量整理：入队一条 dream，由记忆 worker 尽快消费。"""
    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    method = getattr(manager, 'trigger_manual_dream', None)
    if not callable(method):
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_dream_unavailable', 'message': 'memory dream trigger is unavailable'},
        )
    try:
        result = await method()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_dream_failed', 'message': str(exc or 'memory dream trigger failed')},
        ) from exc
    item = dict(result or {})
    try:
        _append_memory_admin_audit_event(
            manager,
            {
                'action': 'trigger_dream',
                'status': str(item.get('status') or ''),
                'request_id': str(item.get('request_id') or ''),
                'result': 'ok',
                'timestamp': now_iso(),
            },
        )
        item['audit_logged'] = True
    except Exception as exc:
        item['audit_logged'] = False
        item['audit_error'] = str(exc or 'memory admin audit write failed').strip()
    _record_console_action(
        category='memory',
        audience=AUDIENCE_FRONTDOOR,
        scope=memory_scope(_memory_scope_from_request(request)),
        action='triggered a full memory dream sweep',
    )
    return {'ok': True, 'item': item}


@router.post('/memory/queue/{request_id}/cancel')
async def cancel_memory_queue_request(request: Request, request_id: str, payload: dict | None = Body(default=None)):
    """取消一条尚未处理的队列请求：立即出队、不再处理，并写废弃终态记录。"""
    manager = _runtime_memory_manager(_memory_scope_from_request(request))
    reason = str((payload or {}).get('reason') or 'manual').strip() or 'manual'
    method = getattr(manager, 'cancel_queue_request', None)
    if not callable(method):
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_queue_cancel_unavailable', 'message': 'memory queue cancel is unavailable'},
        )
    try:
        result = await method(request_id, reason=reason)
    except KeyError as exc:
        raise HTTPException(
            status_code=404,
            detail={'code': 'memory_queue_not_found', 'message': str(exc or 'memory queue request not found')},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail={'code': 'memory_queue_processing', 'message': str(exc or 'memory queue request is being processed')},
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={'code': 'memory_queue_cancel_failed', 'message': str(exc or 'memory queue cancel failed')},
        ) from exc
    item = dict(result or {})
    try:
        _append_memory_admin_audit_event(
            manager,
            {
                'action': 'cancel_queue_request',
                'reason': reason,
                'request_id': str(item.get('request_id') or request_id),
                'result': 'ok',
                'timestamp': now_iso(),
            },
        )
        item['audit_logged'] = True
    except Exception as exc:
        item['audit_logged'] = False
        item['audit_error'] = str(exc or 'memory admin audit write failed').strip()
    _record_console_action(
        category='memory',
        audience=AUDIENCE_FRONTDOOR,
        scope=memory_scope(_memory_scope_from_request(request)),
        action='cancelled a queued memory request',
    )
    return {'ok': True, 'item': item}


@router.get('/memory/runtime-stats')
async def get_memory_runtime_stats():
    agent = get_agent()
    service = getattr(agent, 'main_task_service', None)
    if service is None:
        raise HTTPException(status_code=503, detail='main_task_service_unavailable')
    await service.startup()

    async def _stats_for(manager: Any | None) -> dict[str, Any] | None:
        if manager is None:
            return None
        stats_fn = getattr(manager, 'stats', None)
        if not callable(stats_fn):
            return {'available': False}
        try:
            stats = await stats_fn()
        except Exception as exc:
            return {
                'available': True,
                'error': str(exc),
            }
        return {
            'available': True,
            'manager_type': type(manager).__name__,
            'stats': stats,
        }

    loop_manager = getattr(agent, 'memory_manager', None)
    service_manager = getattr(service, 'memory_manager', None)
    return {
        'ok': True,
        'item': {
            'same_object': loop_manager is service_manager,
            'loop_manager': await _stats_for(loop_manager),
            'service_manager': await _stats_for(service_manager),
        },
    }


@router.get('/audit/events')
async def get_audit_events(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    level: str | None = Query(default=None),
    subsystem: str | None = Query(default=None),
    since: str | None = Query(default=None),
):
    """日志审计事件流（新在前）；since 为 lastSeen 时间戳时 total 即未读数。"""
    try:
        payload = audit_events.list_audit_events(
            limit=limit,
            offset=offset,
            level=level,
            subsystem=subsystem,
            since=since,
        )
    except Exception as exc:
        raise _audit_read_error(
            code='audit_events_read_failed',
            message='审计事件暂时不可读取，请稍后刷新。',
        ) from exc
    return {
        'ok': True,
        'items': list(payload.get('items') or []),
        'total': int(payload.get('total', 0) or 0),
        'has_more': bool(payload.get('has_more', False)),
    }
