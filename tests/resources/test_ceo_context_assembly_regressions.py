from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import g3ku.runtime.frontdoor.message_builder as message_builder_module
from g3ku.core.timefmt import strip_arrival_time_stamp
from g3ku.runtime.context.types import RetrievedContextBundle
from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner
from g3ku.runtime.frontdoor.capability_snapshot import build_capability_snapshot
from g3ku.runtime.frontdoor.message_builder import (
    CeoMessageBuilder,
    adopt_memory_snapshot,
    memory_snapshot_provenance,
    prepare_internal_prompt_seeds,
)
from g3ku.runtime.frontdoor.prompt_builder import CeoPromptBuilder
from g3ku.runtime.frontdoor.tool_contract import (
    build_frontdoor_tool_contract,
    frontdoor_tool_contract_payload_from_message,
    is_frontdoor_tool_contract_message,
    upsert_frontdoor_tool_contract_message,
)
from g3ku.runtime.tool_contract_block import render_tool_contract_block
from g3ku.session.manager import Session
from main.runtime.tool_names import SYNTHETIC_RESIDENT_TOOL_NAMES

CONTRACT_FINGERPRINT = "tcf:" + "a" * 16


def _loader_message(tool_id: str, fingerprint: str = CONTRACT_FINGERPRINT) -> dict:
    """投递形态与真车道同形：JSON 信封的 `content` 字段里装着契约块。

    块在场就是这一跳能调用它的唯一依据，前门判据按 `state["messages"]` 读它。
    """
    payload = {
        "ok": True,
        "tool_id": tool_id,
        "tool_context_fingerprint": fingerprint,
        "content": render_tool_contract_block(tool_id, fingerprint, f"# {tool_id}\n契约正文"),
    }
    return {
        "role": "tool",
        "name": "load_tool_context",
        "tool_call_id": f"call_load_{tool_id}",
        "content": json.dumps(payload, ensure_ascii=False),
    }


class _PromptBuilder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def build(self, *, skills: list) -> str:
        ids = [
            str(getattr(item, "skill_id", "") or "").strip()
            for item in list(skills or [])
            if str(getattr(item, "skill_id", "") or "").strip()
        ]
        self.calls.append(ids)
        return "BASE PROMPT"


class _SplitPromptBuilder:
    def __init__(self) -> None:
        self.base_calls = 0
        self.skill_calls: list[list[str]] = []

    def build(self, *, skills: list) -> str:
        raise AssertionError("message builder should use split prompt builder methods")

    def build_base_prompt(self, *, cache_stamp: str = '', sandbox_tier: str = '') -> str:
        self.base_calls += 1
        return "BASE PROMPT"

    def build_visible_skills_block(self, *, skills: list) -> str:
        ids = [
            str(getattr(item, "skill_id", "") or "").strip()
            for item in list(skills or [])
            if str(getattr(item, "skill_id", "") or "").strip()
        ]
        self.skill_calls.append(ids)
        if not ids:
            return ""
        lines = [
            "## 本轮可见技能",
            "- 只有列出的技能在本轮可见。",
        ]
        lines.extend(f'- `{skill_id}` 在本轮可用。' for skill_id in ids)
        return "\n".join(lines)


class _MemoryManager:
    def __init__(self, response: str = "") -> None:
        self.calls: list[dict[str, object]] = []
        self.response = response

    async def sync_catalog(self, service, *, skill_ids=None, tool_ids=None):
        _ = service, skill_ids, tool_ids
        return {"created": 0, "updated": 0, "removed": 0}

    async def retrieve_context_bundle(self, **kwargs):
        self.calls.append(dict(kwargs))
        records = []
        if self.response:
            records.append(
                {
                    "record_id": "memory-1",
                    "context_type": "memory",
                    "l0": "remembered fact",
                    "l1": self.response,
                    "l2_preview": "",
                    "source": "test",
                    "confidence": 1.0,
                }
            )
        return RetrievedContextBundle(
            query=str(kwargs.get("query") or ""),
            records=records,
        )


def _loop(memory_manager: _MemoryManager) -> SimpleNamespace:
    return SimpleNamespace(
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )


def _session() -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
    )


def _skill(skill_id: str, description: str) -> SimpleNamespace:
    return SimpleNamespace(skill_id=skill_id, display_name=skill_id, description=description)


def _tool_resource_record(
    tool_id: str,
    description: str,
    *,
    callable: bool = True,
    available: bool = True,
    install_dir: str = "",
    metadata: dict[str, object] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        tool_id=tool_id,
        display_name=tool_id,
        description=description,
        callable=callable,
        available=available,
        install_dir=install_dir,
        metadata=dict(metadata or {}),
    )


def _round_history_with_global_zone() -> tuple[list[dict[str, object]], dict[str, object]]:
    messages = [
        {"role": "user", "content": "bootstrap request"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-round-1",
                    "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-round-1", "content": '{"ok": true}'},
        {"role": "assistant", "content": "round one raw detail"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-round-2",
                    "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-round-2", "content": '{"ok": true}'},
        {"role": "assistant", "content": "round two raw detail"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-round-3",
                    "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-round-3", "content": '{"ok": true}'},
        {"role": "assistant", "content": "round three raw detail"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-round-4",
                    "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-round-4", "content": '{"ok": true}'},
        {"role": "assistant", "content": "round four raw detail"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-round-5",
                    "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-round-5", "content": '{"ok": true}'},
        {"role": "assistant", "content": "active round raw detail"},
    ]
    return messages, {}


def test_ceo_prompt_builder_keeps_memory_guidance() -> None:
    builder = CeoPromptBuilder(loop=SimpleNamespace(workspace=Path.cwd()))
    prompt = builder.build(skills=[])
    assert "memory_update" in prompt
    assert "memory_note" in prompt
    assert "memory_write" not in prompt
    assert "memory_delete" not in prompt
    assert "长期记忆" in prompt
    assert "submit_next_stage" not in prompt


def test_capability_snapshot_exposure_revision_ignores_records_outside_exposed_tool_names() -> None:
    first = build_capability_snapshot(
        visible_skills=[],
        visible_tools=[
            _tool_resource_record(
                "agent_browser",
                "Browser automation via semantic shortlist.",
            )
        ],
        visible_tool_names=["agent_browser"],
    )
    second = build_capability_snapshot(
        visible_skills=[],
        visible_tools=[
            _tool_resource_record(
                "agent_browser",
                "Browser automation via semantic shortlist.",
            ),
            _tool_resource_record(
                "hidden_browser_admin",
                "Browser admin lane not exposed to the model.",
            ),
        ],
        visible_tool_names=["agent_browser"],
    )

    assert first.exposure_revision == second.exposure_revision
    assert first.stable_catalog_message == second.stable_catalog_message
    assert first.visible_tool_ids == ("agent_browser",)


def test_capability_snapshot_exposure_revision_ignores_warning_and_install_dir_churn() -> None:
    first = build_capability_snapshot(
        visible_skills=[],
        visible_tools=[
            _tool_resource_record(
                "external_docs",
                "External docs short summary.",
                callable=False,
                available=False,
                install_dir="plugins/external_docs_v1",
                metadata={"warnings": ["missing index"], "l0": "External docs short summary."},
            )
        ],
        visible_tool_names=["load_tool_context"],
    )
    second = build_capability_snapshot(
        visible_skills=[],
        visible_tools=[
            _tool_resource_record(
                "external_docs",
                "External docs short summary.",
                callable=False,
                available=False,
                install_dir="plugins/external_docs_v2",
                metadata={"warnings": ["refresh required"], "l0": "External docs short summary."},
            )
        ],
        visible_tool_names=["load_tool_context"],
    )

    assert first.exposure_revision == second.exposure_revision
    assert first.stable_catalog_message == second.stable_catalog_message



@pytest.mark.asyncio
async def test_message_builder_exposes_all_visible_skills_and_tools_without_any_shortlist() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = SimpleNamespace(
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="need every visible capability for fallback",
        exposure={
            "skills": [
                _skill("focused-skill", "Primary workflow"),
                _skill("secondary-skill", "Secondary workflow"),
            ],
            "tools": [
                _tool_resource_record("agent_browser", "Browser automation"),
                _tool_resource_record("web_fetch", "HTTP fetch helper"),
            ],
            "tool_names": ["filesystem", "agent_browser", "web_fetch"],
        },
        persisted_session=None,
    )

    assert prompt_builder.calls == [[]]
    assert [item["skill_id"] for item in result.trace["selected_skills"]] == [
        "focused-skill",
        "secondary-skill",
    ]
    # `silent` 是常驻内置控制工具：上下文选择一条都没选中时它照样可调用。
    assert result.tool_names == [*SYNTHETIC_RESIDENT_TOOL_NAMES]
    assert result.candidate_tool_names == ["filesystem", "agent_browser", "web_fetch"]
    assert result.trace["retrieval_scope"]["mode"] == "disabled"
    assert result.trace["retrieval_scope"]["allowed_skill_record_ids"] == []
    assert result.trace["retrieval_scope"]["allowed_resource_record_ids"] == []


async def test_message_builder_retrieval_scope_includes_dict_visible_skill_ids() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = SimpleNamespace(
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="need fallback scope",
        exposure={
            "skills": [
                {
                    "skill_id": "dict-skill",
                    "display_name": "Dict Skill",
                    "description": "Dict short summary. Dict details should not appear.",
                    "l0": "Dict short summary.",
                },
                _skill("object-skill", "Object workflow"),
            ],
            "tools": [_tool_resource_record("agent_browser", "Browser automation")],
            "tool_names": ["filesystem", "agent_browser"],
        },
        persisted_session=None,
    )

    assert result.trace["retrieval_scope"]["mode"] == "disabled"
    assert result.trace["retrieval_scope"]["allowed_skill_record_ids"] == []
    assert [item["skill_id"] for item in result.trace["selected_skills"]] == [
        "dict-skill",
        "object-skill",
    ]


@pytest.mark.asyncio
async def test_message_builder_keeps_control_tools_visible_in_tool_selection() -> None:
    builder = CeoMessageBuilder(
        loop=SimpleNamespace(main_task_service=None, memory_manager=None, _memory_runtime_settings=SimpleNamespace(assembly=SimpleNamespace(core_tools=[]))),
        prompt_builder=_PromptBuilder(),
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="install a skill and maybe stop it if needed",
        exposure={
            "skills": [],
            "tools": [],
            "tool_names": [
                "create_async_task",
                "skill-installer",
                "stop_tool_execution",
            ],
        },
        persisted_session=None,
    )

    assert "stop_tool_execution" in result.tool_names
    assert "wait_tool_execution" not in result.tool_names
    assert result.trace["tool_selection"]["reserved_internal_tool_names"] == ["stop_tool_execution"]


@pytest.mark.asyncio
async def test_message_builder_renders_l0_only_skill_and_external_tool_summaries() -> None:
    memory_manager = _MemoryManager(response="")
    loop = SimpleNamespace(
        workspace=Path.cwd(),
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )
    builder = CeoMessageBuilder(
        loop=loop,
        prompt_builder=CeoPromptBuilder(loop=SimpleNamespace(workspace=Path.cwd())),
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="fallback summary mode",
        exposure={
            "skills": [
                {
                    "skill_id": "focused-skill",
                    "display_name": "Focused Skill",
                    "description": "L0 concise skill summary. Detail sentence should not appear.",
                    "l0": "L0 concise skill summary.",
                }
            ],
            "tools": [
                _tool_resource_record(
                    "external_docs",
                    "L0 external tool summary. Detail sentence should not appear.",
                    callable=False,
                    available=False,
                    install_dir="plugins/external_docs",
                    metadata={"l0": "L0 external tool summary."},
                )
            ],
            "tool_names": ["filesystem", "load_tool_context"],
        },
        persisted_session=None,
    )

    system_prompt = str(result.model_messages[0].get("content") or "")
    overlay = str(getattr(result, "turn_overlay_text", "") or "")
    assert "L0 concise skill summary." not in overlay
    assert '`external_docs`' not in system_prompt
    assert "## 本轮候选工具" not in overlay
    assert "Detail sentence should not appear." not in system_prompt
    assert "Detail sentence should not appear." not in overlay


@pytest.mark.asyncio
async def test_message_builder_renders_l0_style_for_object_skills() -> None:
    memory_manager = _MemoryManager(response="")
    loop = SimpleNamespace(
        workspace=Path.cwd(),
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )
    builder = CeoMessageBuilder(
        loop=loop,
        prompt_builder=CeoPromptBuilder(loop=SimpleNamespace(workspace=Path.cwd())),
    )

    object_skill = SimpleNamespace(
        skill_id="object-skill",
        display_name="Object Skill",
        description="Object skill short summary. Object detail sentence should not appear.",
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="fallback summary mode object skill",
        exposure={
            "skills": [object_skill],
            "tools": [],
            "tool_names": ["filesystem", "load_tool_context"],
        },
        persisted_session=None,
    )

    overlay = str(getattr(result, "turn_overlay_text", "") or "")
    system_prompt = str(result.model_messages[0].get("content") or "")
    assert "Object skill short summary." not in overlay
    assert "Object skill short summary." not in system_prompt
    assert "Object detail sentence should not appear." not in overlay


@pytest.mark.asyncio
async def test_message_builder_keeps_non_callable_external_tool_with_empty_install_dir() -> None:
    memory_manager = _MemoryManager(response="")
    loop = SimpleNamespace(
        workspace=Path.cwd(),
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )
    builder = CeoMessageBuilder(
        loop=loop,
        prompt_builder=CeoPromptBuilder(loop=SimpleNamespace(workspace=Path.cwd())),
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="fallback summary mode external tool",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record(
                    "external_docs",
                    "External docs short summary. Detail sentence should not appear.",
                    callable=False,
                    available=False,
                    install_dir="",
                    metadata={"l0": "External docs short summary."},
                )
            ],
            "tool_names": ["filesystem", "load_tool_context"],
        },
        persisted_session=None,
    )

    system_prompt = str(result.model_messages[0].get("content") or "")
    assert '`external_docs`' not in system_prompt
    assert "Install dir not configured" not in system_prompt
    assert [item["tool_id"] for item in result.trace["external_tools"]] == ["external_docs"]


@pytest.mark.asyncio
async def test_message_builder_renders_l0_only_for_unavailable_callable_tool_resource() -> None:
    memory_manager = _MemoryManager(response="")
    loop = SimpleNamespace(
        workspace=Path.cwd(),
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )
    builder = CeoMessageBuilder(
        loop=loop,
        prompt_builder=CeoPromptBuilder(loop=SimpleNamespace(workspace=Path.cwd())),
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="fallback summary mode unavailable callable tool",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record(
                    "agent_browser",
                    "Callable fallback short summary. Later sentence should not appear.",
                    callable=True,
                    available=False,
                    metadata={"l0": "Callable fallback short summary. Later l0 sentence should not appear."},
                )
            ],
            "tool_names": ["filesystem", "load_tool_context"],
        },
        persisted_session=None,
    )

    system_prompt = str(result.model_messages[0].get("content") or "")
    assert "## Capability Exposure Snapshot" in system_prompt
    assert "## Visible Callable Tools" not in system_prompt
    assert "## Visible Skills" not in system_prompt
    assert "## Visible Tool Context Ids" not in system_prompt
    assert '`agent_browser`' not in system_prompt
    assert "Later sentence should not appear." not in system_prompt
    assert "Later l0 sentence should not appear." not in system_prompt


@pytest.mark.asyncio
async def test_message_builder_renders_external_tool_context_for_unavailable_callable_tools() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="please fix the browser automation tool before using it",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record(
                    "agent_browser",
                    "Browser automation via the upstream CLI.",
                    callable=True,
                    available=False,
                    metadata={"warnings": ["missing required bins"]},
                ),
            ],
            "tool_names": ["filesystem", "load_tool_context"],
        },
        persisted_session=None,
    )

    assert "## Capability Exposure Snapshot" in result.system_prompt
    assert "## Visible Callable Tools" not in result.system_prompt
    assert "## Visible Skills" not in result.system_prompt
    assert "## Visible Tool Context Ids" not in result.system_prompt
    assert '`agent_browser`' not in result.system_prompt
    assert "missing required bins" not in result.system_prompt
    assert [item["tool_id"] for item in result.trace["external_tools"]] == ["agent_browser"]


@pytest.mark.asyncio
async def test_message_builder_uses_memory_write_hint_without_memory_retrieval_overlay() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="remembered browser workflow")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="from now on default to the focused browser workflow",
        exposure={
            "skills": [_skill("focused-skill", "Primary workflow")],
            "tools": [_tool_resource_record("agent_browser", "Browser automation via semantic shortlist.")],
            "tool_names": ["filesystem", "agent_browser", "memory_update"],
        },
        persisted_session=None,
    )

    assert memory_manager.calls == []
    assert result.trace["memory_write_hint"]["triggered"] is True


@pytest.mark.asyncio
async def test_message_builder_polls_main_runtime_for_external_resource_changes_before_catalog_sync() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    refresh_calls: list[str] = []

    class _MainService:
        async def maybe_refresh_external_resource_changes(self, *, session_id: str):
            refresh_calls.append(session_id)
            return {"refreshed": True, "catalog_synced": True}

    loop = _loop(memory_manager)
    loop.main_task_service = _MainService()
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    await builder.build_for_ceo(
        session=_session(),
        query_text="browser workflow",
        exposure={
            "skills": [_skill("focused-skill", "Primary workflow")],
            "tools": [_tool_resource_record("agent_browser", "Browser automation via semantic shortlist.")],
            "tool_names": ["filesystem", "agent_browser"],
        },
        persisted_session=None,
    )

    assert refresh_calls == ["web:shared"]


@pytest.mark.asyncio
async def test_message_builder_keeps_callable_and_candidate_tools_separate() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="browser workflow",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record("agent_browser", "Browser automation via semantic shortlist."),
                _tool_resource_record("web_fetch", "HTTP fetch helper."),
            ],
            "tool_names": ["load_tool_context", "agent_browser", "web_fetch"],
        },
        persisted_session=None,
    )

    assert result.tool_names == ["load_tool_context", *SYNTHETIC_RESIDENT_TOOL_NAMES]
    assert result.candidate_tool_names == ["agent_browser", "web_fetch"]


@pytest.mark.asyncio
async def test_message_builder_does_not_append_runtime_tool_contract_tail() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")

    class _MainService:
        def get_tool_toolskill(self, tool_id: str) -> dict[str, object]:
            payloads = {
                "filesystem_write": {"description": "Write file content to disk."},
                "filesystem_edit": {"description": "Edit one file in text-replace or line-range mode."},
            }
            return dict(payloads.get(str(tool_id or "").strip(), {}))

    loop = _loop(memory_manager)
    loop.main_task_service = _MainService()
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="update the file contents",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record(
                    "filesystem_write",
                    "Write a file with full content.",
                ),
                _tool_resource_record(
                    "filesystem_edit",
                    "Edit one file in text-replace or line-range mode.",
                ),
            ],
            "tool_names": ["load_tool_context", "filesystem_write", "filesystem_edit"],
        },
        persisted_session=None,
    )

    overlay = str(result.turn_overlay_text or "")
    assert "candidate_tools = [" not in overlay

    contract_messages = [
        item
        for item in list(result.dynamic_appendix_messages or [])
        if isinstance(item, dict)
        and is_frontdoor_tool_contract_message(item)
    ]

    # 尾块退役：候选数据由发送前的单生产者投递，装配层不再追加合同消息。
    assert contract_messages == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query_text", "expected_tool_id"),
    [
        ("create a new markdown file for the summary", "filesystem_write"),
        ("append a new line to the existing file", "filesystem_edit"),
    ],
)
async def test_message_builder_makes_filesystem_tools_callable_for_write_intents(
    query_text: str,
    expected_tool_id: str,
) -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text=query_text,
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record(
                    "filesystem_write",
                    "Write a file with full content.",
                ),
                _tool_resource_record(
                    "filesystem_edit",
                    "Edit one file in text-replace or line-range mode.",
                ),
                _tool_resource_record(
                    "filesystem_delete",
                    "Delete a local file.",
                ),
            ],
            "tool_names": [
                "load_tool_context",
                "exec",
                "filesystem_write",
                "filesystem_edit",
                "filesystem_delete",
            ],
        },
        persisted_session=None,
    )

    # filesystem_* 是常驻内置：写意图工具直接可调用，不再占候选行。
    assert result.tool_names == [
        "load_tool_context",
        "exec",
        "filesystem_write",
        "filesystem_edit",
        "filesystem_delete",
        *SYNTHETIC_RESIDENT_TOOL_NAMES,
    ]
    assert expected_tool_id not in result.candidate_tool_names


@pytest.mark.asyncio
async def test_message_builder_gives_every_visible_skill_and_tool_without_truncation() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = SimpleNamespace(
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="rank the most relevant concrete tools and skills",
        exposure={
            "skills": [
                _skill(f"skill-{index:02d}", f"skill description {index:02d}")
                for index in range(20)
            ],
            "tools": [
                _tool_resource_record(f"tool-{index:02d}", f"tool description {index:02d}")
                for index in range(20)
            ],
            "tool_names": [f"tool-{index:02d}" for index in range(20)],
        },
        persisted_session=None,
    )

    # 名单与候选都不截断：20 个可见技能、20 个可见工具全部带出，顺序就是可见集顺序。
    assert len(result.trace["selected_skills"]) == 20
    assert len(result.candidate_tool_names) == 20
    assert result.candidate_tool_names[0] == "tool-00"


@pytest.mark.asyncio
async def test_message_builder_keeps_fixed_builtin_resource_tools_out_of_the_candidate_list() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="pick the best tool for browser work",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record("exec", "Read-only shell helper."),
                _tool_resource_record("memory_update", "Queue natural-language memory requests."),
                _tool_resource_record("memory_note", "Load a detailed memory note by short ref."),
                _tool_resource_record("agent_browser", "Browser automation via semantic shortlist."),
            ],
            "tool_names": [
                "load_tool_context",
                "exec",
                "memory_update",
                "memory_note",
                "agent_browser",
            ],
        },
        persisted_session=None,
    )

    assert result.candidate_tool_names[0] == "agent_browser"
    assert "exec" not in result.candidate_tool_names
    assert "memory_update" not in result.candidate_tool_names
    assert "memory_note" not in result.candidate_tool_names


@pytest.mark.asyncio
async def test_message_builder_adds_contract_present_tools_to_callable_list() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="write the skill manifest",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record("content_open", "Open content by ref or path."),
                _tool_resource_record("content_search", "Search content by ref or path."),
                _tool_resource_record("filesystem_write", "Write a file with full content."),
                _tool_resource_record("agent_browser", "Browser automation."),
            ],
            "tool_names": [
                "load_tool_context",
                "content_open",
                "content_search",
                "filesystem_write",
                "agent_browser",
            ],
        },
        persisted_session=None,
        contract_present_tool_names=["filesystem_write"],
    )

    assert result.tool_names == [
        "load_tool_context",
        "content_open",
        "content_search",
        "filesystem_write",
        *SYNTHETIC_RESIDENT_TOOL_NAMES,
    ]
    # content_open / content_search 是常驻内置：不再占候选行。
    assert "content_open" not in result.candidate_tool_names
    assert "content_search" not in result.candidate_tool_names
    assert "agent_browser" in result.candidate_tool_names


@pytest.mark.asyncio
async def test_message_builder_makes_content_tools_callable_without_contract_block() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="inspect the uploaded artifact",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record("content_open", "Open content by ref or path."),
                _tool_resource_record("content_search", "Search content by ref or path."),
            ],
            "tool_names": [
                "load_tool_context",
                "content_open",
                "content_search",
            ],
        },
        persisted_session=None,
        contract_present_tool_names=[],
    )

    # 常驻内置不需要契约块：两个 content 工具都直接进 callable，候选行留空。
    assert result.tool_names == [
        "load_tool_context",
        "content_open",
        "content_search",
        *SYNTHETIC_RESIDENT_TOOL_NAMES,
    ]
    assert result.candidate_tool_names == []


@pytest.mark.asyncio
async def test_message_builder_moves_turn_specific_context_into_overlay_for_stable_prefix() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="authoritative preference")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    persisted_session = Session(key="web:shared")
    persisted_session.add_message("user", "prior question")
    persisted_session.add_message("assistant", "prior answer")

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="from now on default to the focused browser workflow",
        exposure={
            "skills": [_skill("focused-skill", "Primary workflow")],
            "tools": [_tool_resource_record("agent_browser", "Browser automation via semantic shortlist.")],
            "tool_names": ["filesystem", "agent_browser", "memory_update"],
        },
        persisted_session=persisted_session,
        user_content="from now on default to the focused browser workflow",
    )

    contents = [str(item.get("content") or "") for item in result.model_messages]
    rendered_messages = "\n\n".join(contents)
    overlay = str(getattr(result, "turn_overlay_text", "") or "")

    assert contents[0].startswith("BASE PROMPT")
    assert "## Capability Exposure Snapshot" in contents[0]
    assert "## 已检索上下文" not in rendered_messages
    assert "## 本轮最相关的技能" not in rendered_messages
    assert "## 本轮可见技能" not in rendered_messages
    assert "## 长期记忆写入提示" not in rendered_messages
    assert [strip_arrival_time_stamp(item) for item in contents[-3:]] == [
        "prior question",
        "prior answer",
        "from now on default to the focused browser workflow",
    ]
    assert "## 已检索上下文" not in overlay
    assert "## 长期记忆写入提示" in overlay
    assert "## 本轮最相关的技能" not in overlay
    assert "## 本轮可见技能" not in overlay
    assert "## 本轮候选工具" not in overlay
    assert prompt_builder.base_calls == 1
    assert prompt_builder.skill_calls == []
    assert result.trace["turn_overlay_present"] is True
    assert result.trace["stable_prefix_message_count"] == len(result.model_messages)
    assert result.trace["turn_overlay_character_count"] == len(overlay)
    assert str(result.trace["turn_overlay_text_hash"] or "").strip()


@pytest.mark.asyncio
async def test_message_builder_exposes_dynamic_appendix_messages_for_prompt_cache_key_contract() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="authoritative preference")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    persisted_session = Session(key="web:shared")
    persisted_session.add_message("user", "prior question")
    persisted_session.add_message("assistant", "prior answer")

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="from now on default to the focused browser workflow",
        exposure={
            "skills": [_skill("focused-skill", "Primary workflow")],
            "tools": [_tool_resource_record("agent_browser", "Browser automation via semantic shortlist.")],
            "tool_names": ["filesystem", "agent_browser", "memory_update"],
        },
        persisted_session=persisted_session,
        user_content="from now on default to the focused browser workflow",
    )

    stable_messages = list(getattr(result, "stable_messages"))
    dynamic_appendix_messages = list(getattr(result, "dynamic_appendix_messages"))
    stable_contents = [str(item.get("content") or "") for item in stable_messages]
    dynamic_contents = [str(item.get("content") or "") for item in dynamic_appendix_messages]

    assert stable_messages[0]["role"] == "system"
    assert "## 已检索上下文" not in str(stable_messages[0]["content"] or "")
    plain_stable_contents = [strip_arrival_time_stamp(item) for item in stable_contents]
    assert "prior question" in plain_stable_contents
    assert "prior answer" in plain_stable_contents
    assert "from now on default to the focused browser workflow" in plain_stable_contents
    assert any(
        "## 长期记忆写入提示" in str(item.get("content") or "")
        for item in dynamic_appendix_messages
    )
    # 尾块退役：动态附录不再承载 runtime tool contract。
    assert not any(
        "frontdoor_runtime_tool_contract" in str(item.get("content") or "")
        for item in dynamic_appendix_messages
    )
    assert "prior question" not in dynamic_contents
    assert "prior answer" not in dynamic_contents
    assert "from now on default to the focused browser workflow" not in dynamic_contents


@pytest.mark.asyncio
async def test_message_builder_keeps_runtime_contract_out_of_dynamic_appendix() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="write the file with filesystem_write",
        exposure={
            "skills": [_skill("focused-skill", "Primary workflow")],
            "tools": [
                _tool_resource_record("filesystem_write", "Write file content."),
                _tool_resource_record("exec", "Read-only shell helper."),
            ],
            "tool_names": ["exec", "filesystem_write", "load_tool_context"],
        },
        persisted_session=Session(key="web:shared"),
        contract_present_tool_names=["filesystem_write"],
    )

    contract_messages = [
        item
        for item in list(result.dynamic_appendix_messages or [])
        if isinstance(item, dict)
        and is_frontdoor_tool_contract_message(item)
    ]

    # 尾块退役：合同只以头部快照存在，装配层不再追加动态合同消息。
    assert contract_messages == []
    head_text = str(result.stable_messages[0].get("content") or "")
    assert "## Runtime Contract (pinned)" in head_text
    assert "snapshot_note:" in head_text
    assert "## Runtime Tool Contract" not in head_text


@pytest.mark.asyncio
async def test_message_builder_pins_exec_runtime_policy_in_head_instead_of_tail() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = _loop(memory_manager)
    loop.main_task_service = SimpleNamespace(
        _current_exec_runtime_policy_payload=lambda: {
            'mode': 'full_access',
            'guardrails_enabled': False,
            'summary': 'exec will execute shell commands without exec-side guardrails.',
        }
    )
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="inspect the repo with exec",
        exposure={
            "skills": [],
            "tools": [
                _tool_resource_record("exec", "Shell execution helper."),
            ],
            "tool_names": ["exec", "load_tool_context"],
        },
        persisted_session=Session(key="web:shared"),
    )

    contract_messages = [
        item
        for item in list(result.dynamic_appendix_messages or [])
        if isinstance(item, dict)
        and is_frontdoor_tool_contract_message(item)
    ]

    assert contract_messages == []
    head_text = str(result.stable_messages[0].get("content") or "")
    assert "exec_runtime_policy:" in head_text
    assert "mode=full_access" in head_text
    assert "guardrails_enabled=False" in head_text
    assert "exec will execute shell commands without exec-side guardrails." in head_text


def test_frontdoor_dynamic_appendix_records_strip_legacy_contract_messages() -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())

    records = runner._dynamic_appendix_message_records_for_state(
        state={
            "tool_names": ["filesystem_write"],
            "candidate_tool_names": [],
            "candidate_tool_items": [],
            "messages": [_loader_message("filesystem_write")],
            "visible_skill_ids": ["memory"],
            "candidate_skill_ids": ["memory"],
            "rbac_visible_tool_names": ["filesystem_write"],
            "rbac_visible_skill_ids": ["memory"],
            "dynamic_appendix_messages": [
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "message_type": "frontdoor_runtime_tool_contract",
                            "callable_tool_names": ["exec"],
                            "candidate_tool_names": ["filesystem_write"],
                        },
                        ensure_ascii=False,
                    ),
                }
            ],
        }
    )

    contract_messages = [
        item
        for item in records
        if is_frontdoor_tool_contract_message(item)
    ]

    # 尾块退役：state 里的历史合同消息被剥离，不再重建成新尾块。
    assert contract_messages == []


def test_frontdoor_dynamic_appendix_records_require_canonical_tool_state_fields() -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())

    with pytest.raises(RuntimeError, match="运行时工具合同"):
        runner._dynamic_appendix_message_records_for_state(
            state={
                "tool_names": ["filesystem_stat"],
                "candidate_tool_names": [],
                "candidate_tool_items": [],
            }
        )


@pytest.mark.parametrize(
    ("query_text", "expected_terms"),
    [
        ("请记住，今后都默认用中文回复。", {"请记住", "今后", "默认"}),
        ("以后不要再自动改写我的提示词。", {"以后", "不要再"}),
        ("今后别再自动创建新任务。", {"今后", "别再"}),
        ("这个目录结构长期按这个来。", {"长期按这个来"}),
    ],
)
def test_message_builder_detects_chinese_memory_write_phrases(
    query_text: str,
    expected_terms: set[str],
) -> None:
    matched = set(CeoMessageBuilder._detect_memory_write_intent(query_text))

    assert expected_terms.issubset(matched)


def test_frontdoor_tool_contract_upsert_only_strips_legacy_messages() -> None:
    contract = build_frontdoor_tool_contract(
        callable_tool_names=["filesystem_stat", "filesystem_write"],
        candidate_tool_names=["agent_browser"],
        candidate_tool_items=[{"tool_id": "agent_browser", "description": "Browser automation"}],
        visible_skill_ids=["memory"],
        candidate_skill_ids=["memory"],
        rbac_visible_tool_names=["filesystem_stat", "filesystem_write", "agent_browser"],
        rbac_visible_skill_ids=["memory"],
        contract_revision="frontdoor:v1",
    )
    legacy_message = {
        "role": "user",
        "content": {
            "message_type": "frontdoor_runtime_tool_contract",
            "callable_tool_names": ["exec"],
            "candidate_tool_names": ["filesystem_write"],
        },
    }

    assert is_frontdoor_tool_contract_message(legacy_message)
    assert is_frontdoor_tool_contract_message(contract.to_message())

    # 尾块退役：upsert 只剥离历史里的旧合同消息，不再写入新尾块。
    updated = upsert_frontdoor_tool_contract_message([legacy_message], contract)
    assert updated == []
    payload = contract.to_message_payload()
    assert payload["callable_tool_names"] == ["filesystem_stat", "filesystem_write"]
    assert payload["candidate_tools"] == [
        {
            "tool_id": "agent_browser",
            "description": "Browser automation",
        }
    ]
    assert "hydrated_tool_names" not in payload
    assert payload["candidate_skill_ids"] == ["memory"]
    assert "visible_skill_ids" not in payload
    assert "rbac_visible_tool_names" not in payload
    assert "rbac_visible_skill_ids" not in payload


def test_frontdoor_contract_detection_ignores_model_echo_declaring_tool_calls() -> None:
    # 模型把契约抬头复读进自己携带工具调用的回复时，不得被当成注入契约剥离，
    # 否则该回合只剩孤儿工具结果。
    echoed_tool_turn = {
        "role": "assistant",
        "content": (
            "## Runtime Tool Contract\n"
            "kind: frontdoor_runtime_tool_contract\n"
            "callable_tools: `filesystem_write`"
        ),
        "tool_calls": [
            {
                "id": "call_echo_frontdoor",
                "type": "function",
                "function": {"name": "filesystem_write", "arguments": "{}"},
            }
        ],
    }

    assert is_frontdoor_tool_contract_message(echoed_tool_turn) is False
    assert frontdoor_tool_contract_payload_from_message(echoed_tool_turn) is None

    json_echo_turn = {
        "role": "assistant",
        "content": json.dumps(
            {"message_type": "frontdoor_runtime_tool_contract", "callable_tool_names": ["filesystem_write"]},
            ensure_ascii=False,
        ),
        "tool_calls": [
            {"id": "call_json_echo", "type": "function", "function": {"name": "filesystem_write", "arguments": "{}"}}
        ],
    }
    assert is_frontdoor_tool_contract_message(json_echo_turn) is False
    assert frontdoor_tool_contract_payload_from_message(json_echo_turn) is None

    # 无工具调用的真契约（含 legacy user + dict content 形态）识别不变。
    assert is_frontdoor_tool_contract_message(
        {"role": "assistant", "content": "## Runtime Tool Contract\nkind: frontdoor_runtime_tool_contract"}
    )
    assert is_frontdoor_tool_contract_message(
        {"role": "user", "content": {"message_type": "frontdoor_runtime_tool_contract"}}
    )


def test_frontdoor_tool_contract_renders_repair_required_sections_separately() -> None:
    contract = build_frontdoor_tool_contract(
        callable_tool_names=["filesystem_stat", "exec"],
        candidate_tool_names=[],
        candidate_tool_items=[],
        repair_required_tool_items=[
            {
                "tool_id": "agent_browser",
                "description": "Browser automation",
                "reason": "missing required paths",
            }
        ],
        visible_skill_ids=[],
        candidate_skill_ids=[],
        candidate_skill_items=[],
        repair_required_skill_items=[
            {
                "skill_id": "writing-skills",
                "description": "Skill maintenance workflow",
                "reason": "missing required bins",
            }
        ],
        rbac_visible_tool_names=["filesystem_stat", "exec", "agent_browser"],
        rbac_visible_skill_ids=["writing-skills"],
        contract_revision="frontdoor:v1",
    )

    updated = [contract.to_message()]
    payload = contract.to_message_payload()

    assert payload["candidate_tools"] == []
    assert payload["candidate_skill_ids"] == []
    assert payload["repair_required_tools"] == [
        {
            "tool_id": "agent_browser",
            "description": "Browser automation",
            "reason": "missing required paths",
        }
    ]
    assert payload["repair_required_skills"] == [
        {
            "skill_id": "writing-skills",
            "description": "Skill maintenance workflow",
            "reason": "missing required bins",
        }
    ]
    assert "repair_required_tools:" in str(updated[0]["content"] or "")
    # skill 的 repair 行已删：payload 仍带条目（机器状态），渲染交给 load 回执
    assert "repair_required_skills:" not in str(updated[0]["content"] or "")
    contract_text = str(updated[0]["content"] or "")
    # 条目留在块里，处置指令整段移出：它是回合内常量，每跳重贴就是重复付费
    assert "`agent_browser`: Browser automation Reason: missing required paths" in contract_text
    assert "`writing-skills`" not in contract_text
    assert "Reference skill:" not in contract_text
    assert "These tools must be repaired before use." not in contract_text
    assert "Do not call `load_skill_context` until repaired." not in contract_text
    # 唯一载体是稳定提示词，两份都要能在那儿读到；requires 写法指引指向在仓库里的 skill-creator
    prompt = (Path(__file__).resolve().parents[2] / "g3ku/runtime/prompts/ceo_frontdoor.md").read_text(encoding="utf-8")
    assert "`repair-tool`" in prompt
    assert "`skill-creator`" in prompt
    assert "`writing-skills`" not in prompt
    shared = (Path(__file__).resolve().parents[2] / "main/prompts/shared_repair_required.md").read_text(encoding="utf-8")
    assert "repair-tool" in shared
    assert "`skill-creator`" in shared
    assert "`writing-skills`" not in shared
    # 反删规则必须同时住在两份稳定提示词（一处缺失就留一条把真实缺口报成已修复的路径）
    assert "判据只有两条" in prompt
    assert "正文仍需要" in prompt
    assert "判据只有两条" in shared
    assert "正文仍需要的项一律不许删" in shared


def test_frontdoor_tool_contract_renders_attachment_reopen_targets() -> None:
    contract = build_frontdoor_tool_contract(
        callable_tool_names=["create_async_task", "content_open"],
        candidate_tool_names=[],
        candidate_tool_items=[],
        visible_skill_ids=[],
        candidate_skill_ids=[],
        rbac_visible_tool_names=["create_async_task", "content_open"],
        rbac_visible_skill_ids=[],
        contract_revision="frontdoor:v1",
        attachment_reopen_targets=[
            {
                "name": "resume.docx",
                "kind": "file",
                "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "path": "D:/Uploads/resume.docx",
            },
            {
                "name": "jd.png",
                "kind": "image",
                "mime_type": "image/png",
                "path": "D:/Uploads/jd.png",
                "ref": "artifact:artifact:jd123",
            },
        ],
    )

    updated = [contract.to_message()]
    payload = contract.to_message_payload()
    contract_text = str(updated[0]["content"] or "")

    assert payload["attachment_reopen_targets"] == [
        {
            "name": "resume.docx",
            "kind": "file",
            "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "path": "D:/Uploads/resume.docx",
        },
        {
            "name": "jd.png",
            "kind": "image",
            "mime_type": "image/png",
            "path": "D:/Uploads/jd.png",
            "ref": "artifact:artifact:jd123",
        },
    ]
    assert "attachment_reopen_targets:" in contract_text
    # 处置指令归 `ceo_frontdoor.md`「异步任务的文件依赖」那组条款，块里只留句柄
    assert "create_async_task.file_targets` is the authoritative reopen lane" not in contract_text
    assert "describe why the file matters" not in contract_text
    assert "copy the exact `path:` or `ref:` into `create_async_task.task`" not in contract_text
    assert "resume.docx" in contract_text
    assert "D:/Uploads/resume.docx" in contract_text
    assert "jd.png" in contract_text
    assert "artifact:artifact:jd123" in contract_text


@pytest.mark.asyncio
async def test_message_builder_surfaces_current_and_historical_attachment_reopen_targets_in_frontdoor_contract(
    tmp_path: Path,
) -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    history_path = tmp_path / "history-report.pdf"
    history_path.write_text("history upload", encoding="utf-8")
    current_path = tmp_path / "current-jd.png"
    Image.new("RGB", (32, 32), (10, 120, 200)).save(current_path, format="PNG")

    persisted_session = Session(key="web:shared")
    persisted_session.add_message(
        "user",
        "prior upload",
        attachments=[str(history_path)],
        metadata={
            "web_ceo_raw_text": "prior upload",
            "web_ceo_uploads": [
                {
                    "path": str(history_path),
                    "name": history_path.name,
                    "mime_type": "application/pdf",
                    "kind": "file",
                    "size": history_path.stat().st_size,
                }
            ],
        },
    )
    persisted_session.add_message("assistant", "acknowledged")

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="inspect uploaded files",
        exposure={"skills": [], "tools": [], "tool_names": ["create_async_task", "content_open"]},
        persisted_session=persisted_session,
        user_content="inspect uploaded files",
        user_metadata={
            "web_ceo_raw_text": "inspect uploaded files",
            "web_ceo_uploads": [
                {
                    "path": str(current_path),
                    "name": current_path.name,
                    "mime_type": "image/png",
                    "kind": "image",
                    "size": current_path.stat().st_size,
                }
            ],
        },
    )

    contract_messages = [
        item
        for item in list(result.dynamic_appendix_messages or [])
        if is_frontdoor_tool_contract_message(item)
    ]

    # 尾块退役：附件句柄由发送前的单生产者投递，装配层不再追加合同消息。
    assert contract_messages == []


def test_frontdoor_tool_contract_drops_audio_attachment_reopen_targets() -> None:
    """末道闸门：`kind=audio` 从句柄进来也不渲染，别的附件照常渲染。"""
    contract = build_frontdoor_tool_contract(
        callable_tool_names=["create_async_task", "content_open"],
        candidate_tool_names=[],
        candidate_tool_items=[],
        visible_skill_ids=[],
        candidate_skill_ids=[],
        rbac_visible_tool_names=["create_async_task", "content_open"],
        rbac_visible_skill_ids=[],
        contract_revision="frontdoor:v1",
        attachment_reopen_targets=[
            {
                "name": "voice-1.mp3",
                "kind": "audio",
                "mime_type": "audio/mpeg",
                "path": "D:/Uploads/voice-1.mp3",
            },
            {
                "name": "resume.docx",
                "kind": "file",
                "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "path": "D:/Uploads/resume.docx",
            },
        ],
    )

    payload = contract.to_message_payload()
    contract_text = str(contract.to_message()["content"] or "")

    assert payload["attachment_reopen_targets"] == [
        {
            "name": "resume.docx",
            "kind": "file",
            "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "path": "D:/Uploads/resume.docx",
        }
    ]
    assert "voice-1.mp3" not in contract_text
    assert "resume.docx" in contract_text


@pytest.mark.asyncio
async def test_message_builder_excludes_voice_clip_from_attachment_reopen_targets(
    tmp_path: Path,
) -> None:
    """语音条的转写已在正文里，音频句柄不得进契约（也不占 8 条名额）。"""
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    history_voice = tmp_path / "voice-prior.mp3"
    history_voice.write_bytes(b"ID3history")
    current_voice = tmp_path / "voice-current.mp3"
    current_voice.write_bytes(b"ID3current")
    current_file = tmp_path / "notes.txt"
    current_file.write_text("notes", encoding="utf-8")

    persisted_session = Session(key="web:shared")
    persisted_session.add_message(
        "user",
        "用户语音，机器识别结果：prior",
        metadata={
            "web_ceo_raw_text": "用户语音，机器识别结果：prior",
            "web_ceo_uploads": [
                {
                    "path": str(history_voice),
                    "name": history_voice.name,
                    "mime_type": "audio/mpeg",
                    "kind": "audio",
                    "size": history_voice.stat().st_size,
                }
            ],
        },
    )
    persisted_session.add_message("assistant", "acknowledged")

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="inspect uploads",
        exposure={"skills": [], "tools": [], "tool_names": ["create_async_task", "content_open"]},
        persisted_session=persisted_session,
        user_content="inspect uploads",
        user_metadata={
            "web_ceo_raw_text": "inspect uploads",
            "web_ceo_uploads": [
                {
                    "path": str(current_voice),
                    "name": current_voice.name,
                    "mime_type": "audio/mpeg",
                    "kind": "audio",
                    "size": current_voice.stat().st_size,
                },
                {
                    "path": str(current_file),
                    "name": current_file.name,
                    "mime_type": "text/plain",
                    "kind": "file",
                    "size": current_file.stat().st_size,
                },
            ],
        },
    )

    contract_messages = [
        item
        for item in list(result.dynamic_appendix_messages or [])
        if is_frontdoor_tool_contract_message(item)
    ]
    # 尾块退役：音频过滤发生在上游 state 里，装配层不再追加合同消息。
    assert contract_messages == []


def test_web_ceo_uploaded_files_note_skips_voice_clip() -> None:
    from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps

    audio = {
        "name": "voice-1.mp3",
        "path": "D:/Uploads/voice-1.mp3",
        "kind": "audio",
        "mime_type": "audio/mpeg",
    }
    document = {
        "name": "a.pdf",
        "path": "D:/Uploads/a.pdf",
        "kind": "file",
        "mime_type": "application/pdf",
    }

    assert CeoFrontDoorRuntimeOps._web_ceo_uploaded_files_note([audio]) == ""
    note = CeoFrontDoorRuntimeOps._web_ceo_uploaded_files_note([audio, document])
    assert "voice-1.mp3" not in note
    assert "a.pdf" in note
    assert note.startswith("Uploaded attachments:")


@pytest.mark.asyncio
async def test_message_builder_keeps_stable_prefix_identical_across_different_queries() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = SimpleNamespace(
        main_task_service=None,
        memory_manager=memory_manager,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=[],
            )
        ),
    )
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)
    exposure = {
        "skills": [
            _skill("focused-skill", "Focused workflow summary."),
            _skill("secondary-skill", "Secondary workflow summary."),
        ],
        "tools": [
            _tool_resource_record("agent_browser", "Browser automation via semantic shortlist."),
            _tool_resource_record("web_fetch", "HTTP fetch helper."),
        ],
        "tool_names": ["filesystem", "agent_browser", "web_fetch"],
    }

    first = await builder.build_for_ceo(
        session=_session(),
        query_text="focused browser workflow",
        exposure=exposure,
        persisted_session=None,
        user_content="same user turn",
    )
    second = await builder.build_for_ceo(
        session=_session(),
        query_text="fetch workflow details",
        exposure=exposure,
        persisted_session=None,
        user_content="same user turn",
    )

    # 名单与候选都等于全量可见集，因此换一个 query 不产生新的稳定前缀字节。
    assert first.trace["selected_skills"] == second.trace["selected_skills"]
    assert first.candidate_tool_names == second.candidate_tool_names
    assert first.turn_overlay_text == ""
    assert second.turn_overlay_text == ""
    assert first.dynamic_appendix_messages == second.dynamic_appendix_messages
    assert first.stable_messages[0] == second.stable_messages[0]
    assert first.trace["capability_snapshot"] == second.trace["capability_snapshot"]
    assert first.cache_family_revision == second.cache_family_revision
    assert "## Capability Exposure Snapshot" in str(first.stable_messages[0]["content"] or "")
    assert "focused-skill" not in str(first.turn_overlay_text or "")
    assert "secondary-skill" not in str(second.turn_overlay_text or "")


@pytest.mark.asyncio
async def test_message_builder_uses_exposure_revision_when_capability_snapshot_exists() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    snapshot = build_capability_snapshot(
        visible_skills=[
            _skill("focused-skill", "Focused workflow summary."),
            _skill("secondary-skill", "Secondary workflow summary."),
        ],
        visible_tools=[
            _tool_resource_record("agent_browser", "Browser automation via semantic shortlist."),
            _tool_resource_record("web_fetch", "HTTP fetch helper."),
        ],
        visible_tool_names=["filesystem", "agent_browser", "web_fetch"],
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="focused browser workflow",
        exposure={
            "skills": [
                _skill("focused-skill", "Focused workflow summary."),
                _skill("secondary-skill", "Secondary workflow summary."),
            ],
            "tools": [
                _tool_resource_record("agent_browser", "Browser automation via semantic shortlist."),
                _tool_resource_record("web_fetch", "HTTP fetch helper."),
            ],
            "tool_names": ["filesystem", "agent_browser", "web_fetch"],
            "capability_snapshot": snapshot,
        },
        persisted_session=None,
    )

    assert result.cache_family_revision == snapshot.exposure_revision
    stable_system = str(result.stable_messages[0]["content"] or "")
    assert "## Capability Exposure Snapshot" in stable_system
    assert snapshot.exposure_revision in stable_system
    assert "## Visible Callable Tools" not in stable_system
    assert "## Visible Skills" not in stable_system
    assert "## Visible Tool Context Ids" not in stable_system


@pytest.mark.asyncio
async def test_message_builder_stable_head_does_not_follow_live_skill_changes() -> None:
    prompt_builder = _SplitPromptBuilder()
    builder = CeoMessageBuilder(loop=_loop(_MemoryManager(response="")), prompt_builder=prompt_builder)
    session = _session()
    session.state.session_key = "web:stable-head"

    def _exposure(skill_ids: list[str]) -> dict:
        skills = [_skill(skill_id, f"{skill_id} summary.") for skill_id in skill_ids]
        snapshot = build_capability_snapshot(
            visible_skills=skills,
            visible_tools=[_tool_resource_record("agent_browser", "Browser automation.")],
            visible_tool_names=["agent_browser"],
        )
        return {
            "skills": skills,
            "tools": [_tool_resource_record("agent_browser", "Browser automation.")],
            "tool_names": ["agent_browser"],
            "capability_snapshot": snapshot,
        }

    first = await builder.build_for_ceo(
        session=session,
        query_text="first",
        exposure=_exposure(["alpha", "beta"]),
        persisted_session=session,
    )
    # 可见集少了 beta，但 epoch/档位没动：system 首条必须逐字节复用。
    second = await builder.build_for_ceo(
        session=session,
        query_text="second",
        exposure=_exposure(["alpha"]),
        persisted_session=session,
    )

    assert first.stable_messages[0] == second.stable_messages[0]
    assert first.cache_family_revision == second.cache_family_revision
    first_system = str(first.stable_messages[0]["content"] or "")
    second_system = str(second.stable_messages[0]["content"] or "")
    assert "`beta`" in first_system
    assert "`beta`" in second_system


def test_context_assembly_result_dynamic_appendix_model_messages_stays_combined_compatibility_view() -> None:
    from g3ku.runtime.context.types import ContextAssemblyResult

    result = ContextAssemblyResult(
        stable_messages=[
            {"role": "system", "content": "BASE PROMPT"},
            {"role": "user", "content": "prior question"},
        ],
        dynamic_appendix_messages=[
            {"role": "assistant", "content": "## 已检索上下文\n- memory"},
        ],
        tool_names=["filesystem"],
        trace={},
    )

    assert result.model_messages == [
        {"role": "system", "content": "BASE PROMPT"},
        {"role": "user", "content": "prior question"},
        {"role": "assistant", "content": "## 已检索上下文\n- memory"},
    ]


@pytest.mark.asyncio
async def test_message_builder_includes_retrieval_and_full_transcript_without_duplicate_current_user() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="authoritative preference")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    persisted_session = Session(key="web:shared")
    persisted_session.add_message("user", "first question")
    persisted_session.add_message("assistant", "first answer")
    persisted_session.add_message(
        "user",
        "follow up question",
        metadata={"_transcript_turn_id": "turn-2", "_transcript_state": "pending"},
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="follow up question",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=persisted_session,
        user_content="follow up question",
        user_metadata={"_transcript_turn_id": "turn-2"},
    )

    contents = [str(item.get("content") or "") for item in result.model_messages]
    assert contents[0].startswith("BASE PROMPT")
    assert "## Capability Exposure Snapshot" in contents[0]
    assert "## 本轮候选工具" not in "\n\n".join(contents)
    assert "## 本轮最相关的技能" not in "\n\n".join(contents)
    assert not any("frontdoor_runtime_tool_contract" in content for content in contents)
    plain_contents = [strip_arrival_time_stamp(item) for item in contents]
    assert plain_contents.count("follow up question") == 1
    assert plain_contents[-1] == "follow up question"
    assert result.trace["current_user_in_transcript"] is True
    rendered = "\n\n".join(contents)
    assert "Task Continuity" not in rendered
    assert "Stage Context" not in rendered
    assert "Archive Overview" not in rendered
    assert "live_raw_tail" not in rendered


@pytest.mark.asyncio
async def test_message_builder_prefers_checkpoint_history_over_transcript_once_available() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    persisted_session = Session(key="web:shared")
    persisted_session.add_message("user", "bootstrap transcript question")
    persisted_session.add_message("assistant", "bootstrap transcript answer")
    persisted_session.add_message(
        "user",
        "latest question from transcript",
        metadata={"_transcript_turn_id": "turn-2", "_transcript_state": "pending"},
    )

    checkpoint_messages = [
        {"role": "system", "content": "OLD SYSTEM"},
        {"role": "assistant", "content": "## 已检索上下文\n- stale memory"},
        {"role": "user", "content": "checkpoint question"},
        {"role": "assistant", "content": "checkpoint answer"},
        {"role": "user", "content": "follow up question"},
    ]

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="follow up question",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=persisted_session,
        checkpoint_messages=checkpoint_messages,
        user_content="follow up question",
        user_metadata={"_transcript_turn_id": "turn-2"},
    )

    contents = [str(item.get("content") or "") for item in result.model_messages]
    assert contents[0].startswith("BASE PROMPT")
    assert "## Capability Exposure Snapshot" in contents[0]
    assert "OLD SYSTEM" not in contents
    assert "## 已检索上下文\n- stale memory" not in contents
    assert "checkpoint question" in contents
    assert "checkpoint answer" in contents
    assert "bootstrap transcript question" not in contents
    assert "bootstrap transcript answer" not in contents
    assert contents.count("follow up question") == 1
    assert contents[-1] == "follow up question"
    assert result.trace["current_user_in_transcript"] is True


@pytest.mark.asyncio
async def test_message_builder_keeps_batched_user_messages_in_transcript_history_without_duping_current_user() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    persisted_session = Session(key="web:shared")
    persisted_session.add_message("user", "first question")
    persisted_session.add_message("assistant", "first answer")
    persisted_session.add_message(
        "user",
        "first batched follow-up",
        metadata={
            "_transcript_turn_id": "turn-batch-1",
            "_transcript_state": "pending",
            "_transcript_batch_id": "batch-1",
        },
    )
    persisted_session.add_message(
        "user",
        "second batched follow-up",
        metadata={
            "_transcript_turn_id": "turn-batch-2",
            "_transcript_state": "pending",
            "_transcript_batch_id": "batch-1",
        },
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="first batched follow-up\n\nsecond batched follow-up",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=persisted_session,
        user_content="second batched follow-up",
        user_metadata={"_transcript_turn_id": "turn-batch-2", "_transcript_batch_id": "batch-1"},
    )

    contents = [str(item.get("content") or "") for item in result.model_messages]
    plain_contents = [strip_arrival_time_stamp(item) for item in contents]
    assert plain_contents.count("first batched follow-up") == 1
    assert plain_contents.count("second batched follow-up") == 1
    assert plain_contents[-2:] == ["first batched follow-up", "second batched follow-up"]
    assert result.trace["current_user_in_transcript"] is True


@pytest.mark.asyncio
async def test_message_builder_falls_back_to_transcript_when_checkpoint_history_is_incomplete() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    persisted_session = Session(key="web:shared")
    persisted_session.add_message("user", "prior question")
    persisted_session.add_message("assistant", "prior answer")

    checkpoint_messages = [
        {"role": "system", "content": "OLD SYSTEM"},
        {"role": "user", "content": "prior question"},
    ]

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="next question",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=persisted_session,
        checkpoint_messages=checkpoint_messages,
        user_content="next question",
    )

    contents = [str(item.get("content") or "") for item in result.model_messages]
    plain_contents = [strip_arrival_time_stamp(item) for item in contents]
    assert "OLD SYSTEM" not in contents
    assert "prior question" in plain_contents
    assert "prior answer" in plain_contents
    assert plain_contents.count("next question") == 1
    assert plain_contents[-1] == "next question"
    assert result.trace["history_source"] == "transcript"


@pytest.mark.asyncio
async def test_message_builder_keeps_repeated_user_text_after_completed_turn() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    checkpoint_messages = [
        {"role": "system", "content": "OLD SYSTEM"},
        {"role": "user", "content": "repeat this"},
        {"role": "assistant", "content": "done"},
    ]

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="repeat this",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=checkpoint_messages,
        user_content="repeat this",
    )

    contents = [str(item.get("content") or "") for item in result.model_messages]
    plain_contents = [strip_arrival_time_stamp(item) for item in contents]
    assert plain_contents.count("repeat this") == 2
    assert plain_contents[-2:] == ["done", "repeat this"]
    assert result.trace["current_user_in_history"] is False


@pytest.mark.asyncio
async def test_message_builder_does_not_dedupe_same_text_when_turn_ids_mismatch() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    persisted_session = Session(key="web:shared")
    persisted_session.add_message(
        "user",
        "repeat this",
        metadata={"_transcript_turn_id": "old-turn", "_transcript_state": "complete"},
    )
    persisted_session.add_message("assistant", "done")

    checkpoint_messages = [
        {"role": "system", "content": "OLD SYSTEM"},
        {
            "role": "user",
            "content": "repeat this",
            "metadata": {"_transcript_turn_id": "old-turn"},
        },
    ]

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="repeat this",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=persisted_session,
        checkpoint_messages=checkpoint_messages,
        user_content="repeat this",
        user_metadata={"_transcript_turn_id": "new-turn"},
    )

    contents = [str(item.get("content") or "") for item in result.model_messages]
    assert "OLD SYSTEM" not in contents
    plain_contents = [strip_arrival_time_stamp(item) for item in contents]
    assert plain_contents.count("repeat this") == 2
    assert plain_contents[-2:] == ["done", "repeat this"]
    assert result.trace["current_user_in_checkpoint"] is False
    assert result.trace["history_source"] == "transcript"


@pytest.mark.asyncio
async def test_message_builder_keeps_empty_memory_overlay_when_snapshot_reader_is_unavailable() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="durable preference")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="remembered preference",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=[
            {"role": "user", "content": "prior user"},
            {"role": "assistant", "content": "prior answer"},
        ],
        user_content="remembered preference",
    )

    assert result.trace["context_collection"] == {
        "retrieved_record_count": 0,
        "retrieval_scope_mode": "disabled",
        "retrieved_context_present": False,
    }
    assert result.trace["message_injection"] == {
        "history_source": "checkpoint",
        "history_message_count": 2,
        "current_user_appended": True,
        "retrieved_context_in_model_messages": False,
    }
    assert str(result.turn_overlay_text or "") == ""
    assert [
        {**item, "content": strip_arrival_time_stamp(str(item.get("content") or ""))}
        for item in result.model_messages[-3:]
    ] == [
        {"role": "user", "content": "prior user"},
        {"role": "assistant", "content": "prior answer"},
        {"role": "user", "content": "remembered preference"},
    ]


@pytest.mark.asyncio
async def test_message_builder_ignores_stale_retrieved_context_checkpoint_when_snapshot_reader_is_unavailable() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="durable preference")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="remembered preference",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=[
            {"role": "user", "content": "prior user"},
            {"role": "assistant", "content": "prior answer"},
            {"role": "assistant", "content": "## 已检索上下文\n- stale retrieved memory"},
        ],
        user_content="remembered preference",
    )

    overlay_text = str(result.turn_overlay_text or "")
    model_rendered = "\n\n".join(str(item.get("content") or "") for item in result.model_messages)

    assert overlay_text == ""
    assert "stale retrieved memory" in model_rendered
    assert "durable preference" not in overlay_text
    assert "durable preference" not in model_rendered


@pytest.mark.asyncio
async def test_message_builder_trace_includes_frontdoor_context_span_timings() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="durable preference")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="remembered preference",
        exposure={
            "skills": [_skill("focused-skill", "Primary workflow")],
            "tools": [_tool_resource_record("agent_browser", "Browser automation")],
            "tool_names": ["filesystem", "agent_browser"],
        },
        persisted_session=None,
        checkpoint_messages=[
            {"role": "user", "content": "prior user"},
            {"role": "assistant", "content": "prior answer"},
        ],
        user_content="remembered preference",
    )

    spans = dict(result.trace.get("frontdoor_spans_ms") or {})

    assert set(spans) == {
        "collect_context_sources",
        "retrieve_context_bundle",
        "resolve_history_injection",
        "inject_turn_context",
    }
    for value in spans.values():
        assert isinstance(value, (int, float))
        assert float(value) >= 0.0




async def test_message_builder_does_not_inject_global_summary_block_during_history_assembly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = _loop(memory_manager)
    loop.context_length = 200_000
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    persisted_session = Session(key="web:shared")
    persisted_session.add_message(
        "assistant",
        "Heartbeat finished a background inspection.",
        metadata={"source": "heartbeat", "history_visible": False},
    )

    summary_calls = 0

    async def _fake_summary(messages, *, max_output_tokens, model_key=None):
        nonlocal summary_calls
        _ = max_output_tokens, model_key
        summary_calls += 1
        return "## 长期目标\n继续当前任务"

    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.summarize_global_context_model_first",
        _fake_summary,
        raising=False,
    )
    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.estimate_message_tokens",
        lambda messages: 120_000 if messages else 0,
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="continue",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=persisted_session,
        checkpoint_messages=[
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older assistant"},
        ],
        user_content="continue",
    )

    assert summary_calls == 0
    assert "global_summary_present" not in result.trace
    assert "semantic_context_state" not in result.trace
    compression_state = dict(result.trace.get("compression_state_payload") or {})
    assert compression_state.get("status") == ""
    assert compression_state.get("source") == ""


@pytest.mark.asyncio
async def test_message_builder_trace_reports_pre_request_and_effective_prompt_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.estimate_message_tokens",
        lambda messages: len(list(messages or [])) * 50,
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="continue",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        user_content="continue",
    )

    assert "prompt_estimate_tokens" not in result.trace
    # 锚点量的是"这一跳真要发出去的那一份"：稳定上下文全算进来，
    # 尾部契约块与 ephemeral 尾不计入，所以 effective 只会不小于它。
    stable_count = len([item for item in result.stable_messages if isinstance(item, dict)])
    assert result.trace["pre_request_prompt_tokens"] == 50 * stable_count
    assert result.trace["effective_prompt_tokens"] >= 50 * stable_count


@pytest.mark.asyncio
async def test_message_builder_does_not_recompute_or_reuse_global_summary_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = _loop(memory_manager)
    loop.context_length = 200_000
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    summary_calls = 0

    async def _fake_summary(messages, *, max_output_tokens, model_key=None):
        nonlocal summary_calls
        _ = messages, max_output_tokens, model_key
        summary_calls += 1
        return "## Goals\nFresh summary"

    def _fake_estimate(messages):
        rendered = "\n".join(str(item.get("content") or "") for item in list(messages or []) if isinstance(item, dict))
        return 120_000 if "BASE PROMPT" in rendered else 5_000

    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.summarize_global_context_model_first",
        _fake_summary,
        raising=False,
    )
    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.estimate_message_tokens",
        _fake_estimate,
    )
    checkpoint_messages, _seed_state = _round_history_with_global_zone()

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="continue",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=checkpoint_messages,
        user_content="continue",
        semantic_context_state={
            "summary_text": "## Goals\nExisting summary",
            "coverage_history_source": "checkpoint",
            "coverage_message_index": 3,
            "needs_refresh": False,
            "failure_cooldown_until": "",
            "updated_at": "2026-04-13T18:00:00",
        },
    )

    assert summary_calls == 0
    assert "global_summary_present" not in result.trace
    assert "semantic_context_state" not in result.trace


@pytest.mark.asyncio
async def test_message_builder_directly_continues_request_body_seed_without_stage_rebuild() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    _checkpoint_messages, _seed_state = _round_history_with_global_zone()
    request_body_seed_messages = [
        {"role": "system", "content": "BASE PROMPT"},
        {"role": "user", "content": "previous user"},
        {"role": "assistant", "content": "previous final answer"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-exec-1",
                    "type": "function",
                    "function": {"name": "exec", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "name": "exec",
            "tool_call_id": "call-exec-1",
            "content": '{"status":"success"}',
        },
    ]

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="strict follow up",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=[],
        request_body_seed_messages=request_body_seed_messages,
        user_content="strict follow up",
    )

    stable_contents = [str(item.get("content") or "") for item in result.stable_messages]
    model_contents = [str(item.get("content") or "") for item in result.model_messages]
    rendered = "\n\n".join(stable_contents)

    assert stable_contents[0] == "BASE PROMPT"
    assert "previous final answer" in rendered
    tool_call_message = next(item for item in result.stable_messages if item.get("tool_calls"))
    assert tool_call_message["role"] == "assistant"
    assert tool_call_message["content"] == ""
    assert tool_call_message["tool_calls"] == [
        {
            "id": "call-exec-1",
            "type": "function",
            "function": {"name": "exec", "arguments": "{}"},
        }
    ]
    tool_message = next(item for item in result.stable_messages if item.get("role") == "tool")
    assert tool_message["tool_call_id"] == "call-exec-1"
    assert tool_message["name"] == "exec"
    assert stable_contents[-1] == '{"status":"success"}'
    # 续跑轮的这一句仍然原样在场，只是末位 user 会盖上送达时间锚点。
    from g3ku.core.timefmt import MESSAGE_ARRIVAL_TIME_MARKER

    follow_up_rows = [text for text in model_contents if "strict follow up" in text]
    assert follow_up_rows, model_contents
    assert MESSAGE_ARRIVAL_TIME_MARKER in follow_up_rows[0]
    assert str(result.model_messages[-1].get("role") or "") == "user"
    assert "[STAGE_COMPACT]" not in rendered
    assert "[STAGE_RAW]" not in rendered
    assert result.trace["history_source"] == "session_window"


@pytest.mark.asyncio
async def test_message_builder_ignores_global_summary_failure_cooldown_during_history_assembly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = _loop(memory_manager)
    loop.context_length = 200_000
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    summary_calls = 0

    async def _fake_summary(messages, *, max_output_tokens, model_key=None):
        nonlocal summary_calls
        _ = messages, max_output_tokens, model_key
        summary_calls += 1
        return "## Goals\nFresh summary"

    def _fake_estimate(messages):
        rendered = "\n".join(str(item.get("content") or "") for item in list(messages or []) if isinstance(item, dict))
        return 120_000 if "BASE PROMPT" in rendered else 5_000

    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.summarize_global_context_model_first",
        _fake_summary,
        raising=False,
    )
    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.estimate_message_tokens",
        _fake_estimate,
    )
    checkpoint_messages, _seed_state = _round_history_with_global_zone()

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="continue",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=checkpoint_messages,
        user_content="continue",
        semantic_context_state={
            "summary_text": "## Goals\nExisting summary",
            "coverage_history_source": "checkpoint",
            "coverage_message_index": 3,
            "needs_refresh": True,
            "failure_cooldown_until": "2999-01-01T00:00:00",
            "updated_at": "2026-04-13T18:00:00",
        },
    )

    assert summary_calls == 0
    assert "global_summary_present" not in result.trace
    assert "semantic_context_state" not in result.trace


@pytest.mark.asyncio
async def test_message_builder_no_longer_emits_global_summary_threshold_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    loop = _loop(memory_manager)
    loop.context_length = 200_000
    builder = CeoMessageBuilder(loop=loop, prompt_builder=prompt_builder)

    async def _fake_summary(messages, *, max_output_tokens, model_key=None):
        _ = messages, max_output_tokens, model_key
        return "## Goals\nCurrent task"

    monkeypatch.setattr(
        message_builder_module,
        "_resolve_ceo_context_window_tokens",
        lambda loop: 64_000,
        raising=False,
    )
    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.summarize_global_context_model_first",
        _fake_summary,
        raising=False,
    )
    monkeypatch.setattr(
        "g3ku.runtime.frontdoor.message_builder.estimate_message_tokens",
        lambda messages: 120_000 if messages else 0,
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="continue",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=[
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older assistant"},
        ],
        user_content="continue",
    )

    assert "global_summary_trigger_tokens" not in result.trace
    assert "global_summary_pressure_warn_tokens" not in result.trace
    assert "global_summary_force_refresh_tokens" not in result.trace




@pytest.mark.asyncio
async def test_message_builder_history_visibility_checkpoint_round_trip_keeps_hidden_internal_assistant_turn_out_of_history() -> None:
    prompt_builder = _SplitPromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    checkpoint_messages = runner._state_message_records(
            [
                {"role": "user", "content": "checkpoint question"},
                {"role": "assistant", "content": "checkpoint answer"},
                {
                    "role": "assistant",
                    "content": "Background task task:demo-checkpoint finished successfully.",
                    "metadata": {"history_visible": False, "source": "heartbeat"},
                },
            ]
    )

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="follow up question",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=checkpoint_messages,
        user_content="follow up question",
    )

    contents = [str(item.get("content") or "") for item in result.model_messages]
    assert "checkpoint question" in contents
    assert "checkpoint answer" in contents
    assert "Background task task:demo-checkpoint finished successfully." not in contents
    assert strip_arrival_time_stamp(contents[-1]) == "follow up question"
    assert result.trace["history_source"] == "checkpoint"
    assert result.trace["checkpoint_message_count"] == 2


@pytest.mark.asyncio
async def test_message_builder_ignores_same_session_turn_memory_records_for_ceo_history_recall() -> None:
    memory_manager = _MemoryManager(response="")

    async def _retrieve_context_bundle(**kwargs):
        memory_manager.calls.append(dict(kwargs))
        return RetrievedContextBundle(
            query=str(kwargs.get("query") or ""),
            records=[
                {
                    "record_id": "turn-memory-1",
                    "context_type": "memory",
                    "l0": "turn memory",
                    "l1": "turn memory snippet",
                    "l2_preview": "",
                    "source": "turn",
                    "session_key": "web:shared",
                    "channel": "web",
                    "chat_id": "shared",
                    "confidence": 1.0,
                }
            ],
        )

    memory_manager.retrieve_context_bundle = _retrieve_context_bundle  # type: ignore[method-assign]
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=_SplitPromptBuilder())

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="follow up question",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        checkpoint_messages=[
            {"role": "user", "content": "earlier question"},
            {"role": "assistant", "content": "earlier answer"},
        ],
        user_content="follow up question",
    )

    overlay = str(result.turn_overlay_text or "")
    assert "turn memory snippet" not in overlay
    assert memory_manager.calls == []
    assert result.trace["same_session_turn_memory_filtered_count"] == 0
    assert result.trace["retrieved_record_count"] == 0


@pytest.mark.asyncio
async def test_message_builder_keeps_turn_memory_from_different_session_in_shared_chat() -> None:
    memory_manager = _MemoryManager(response="")

    async def _retrieve_context_bundle(**kwargs):
        memory_manager.calls.append(dict(kwargs))
        return RetrievedContextBundle(
            query=str(kwargs.get("query") or ""),
            records=[
                {
                    "record_id": "turn-memory-other-session",
                    "context_type": "memory",
                    "l0": "other session turn memory",
                    "l1": "other session snippet",
                    "l2_preview": "",
                    "source": "turn",
                    "session_key": "web:other",
                    "channel": "web",
                    "chat_id": "shared",
                    "confidence": 1.0,
                }
            ],
        )

    memory_manager.retrieve_context_bundle = _retrieve_context_bundle  # type: ignore[method-assign]
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=_SplitPromptBuilder())

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="follow up question",
        exposure={"skills": [], "tools": [], "tool_names": ["filesystem"]},
        persisted_session=None,
        user_content="follow up question",
    )

    overlay = str(result.turn_overlay_text or "")
    assert "other session snippet" not in overlay
    assert memory_manager.calls == []
    assert result.trace["same_session_turn_memory_filtered_count"] == 0
    assert result.trace["retrieved_record_count"] == 0


@pytest.mark.asyncio
async def test_ceo_context_assembly_injects_memory_snapshot_without_legacy_memory_overlay() -> None:
    loop = SimpleNamespace(
        memory_manager=SimpleNamespace(
            snapshot_text=lambda **_: "---\n2026/4/17-self：\n完成任务必须说明任务总耗时\n",
            sync_catalog=None,
        ),
        main_task_service=None,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=["memory_update", "memory_note"],
            )
        ),
    )
    builder = CeoMessageBuilder(loop=loop, prompt_builder=_PromptBuilder())
    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
    )

    result = await builder._collect_turn_context_sources(
        session=session,
        query_text="记住这个规则",
        exposure={"tool_names": ["memory_update", "memory_note"], "tools": [], "skills": []},
        user_content="记住这个规则",
    )

    overlay = "\n\n".join(result["turn_overlay_parts"])
    assert "2026/4/17-self：" not in overlay
    assert "完成任务必须说明任务总耗时" not in overlay
    assert "完成任务必须说明任务总耗时" in str(result["memory_snapshot_text"] or "")


@pytest.mark.asyncio
async def test_frontdoor_uses_frozen_memory_snapshot_only_once_per_turn() -> None:
    snapshot_calls: list[dict[str, object]] = []
    snapshot_values = iter(
        [
            "---\n2026/4/17-self：\nUse the first frozen snapshot\n",
            "---\n2026/4/17-self：\nDo not hot-reload within the same turn\n",
        ]
    )

    def _snapshot_text(**kwargs):
        snapshot_calls.append(dict(kwargs))
        return next(snapshot_values)

    loop = SimpleNamespace(
        memory_manager=SimpleNamespace(
            snapshot_text=_snapshot_text,
            sync_catalog=None,
        ),
        main_task_service=None,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=["memory_update", "memory_note"],
            )
        ),
    )
    builder = CeoMessageBuilder(loop=loop, prompt_builder=_PromptBuilder())
    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
    )

    result = await builder._collect_turn_context_sources(
        session=session,
        query_text="remember this rule",
        exposure={"tool_names": ["memory_update", "memory_note"], "tools": [], "skills": []},
        user_content="remember this rule",
    )

    overlay = "\n\n".join(result["turn_overlay_parts"])
    assert len(snapshot_calls) == 1
    assert "Use the first frozen snapshot" not in overlay
    assert "Use the first frozen snapshot" in str(result["memory_snapshot_text"] or "")
    assert "Do not hot-reload within the same turn" not in str(result["memory_snapshot_text"] or "")


@pytest.mark.asyncio
async def test_ceo_context_assembly_keeps_memory_snapshot_out_of_turn_overlay_and_in_stable_prefix() -> None:
    loop = SimpleNamespace(
        memory_manager=SimpleNamespace(
            snapshot_text=lambda **_: "260418:Prefer concise answers\n",
            sync_catalog=None,
        ),
        main_task_service=None,
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                core_tools=["memory_update", "memory_note"],
            )
        ),
    )
    builder = CeoMessageBuilder(loop=loop, prompt_builder=_PromptBuilder())
    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
    )

    result = await builder.build_for_ceo(
        session=session,
        query_text="remember this",
        exposure={"tool_names": ["memory_update", "memory_note"], "tools": [], "skills": []},
        persisted_session=None,
        user_content="remember this",
    )

    overlay = str(result.turn_overlay_text or "")
    stable_messages = list(result.stable_messages or [])

    assert "Prefer concise answers" not in overlay
    assert len(stable_messages) >= 2
    assert stable_messages[0]["role"] == "system"
    assert stable_messages[1]["role"] == "assistant"
    assert "id:" not in str(stable_messages[1]["content"] or "")
    assert "260418:Prefer concise answers" in str(stable_messages[1]["content"] or "")


class _MutableMemoryManager:
    """文档可被外部改写的 memory manager，记录读盘与冲刷次序。

    `snapshot_text` 的调用次序就是采纳规则的判据：注入侧一次都不该在采纳点之外读盘。
    """

    def __init__(self, document: str) -> None:
        self.document = document
        self.reads: list[str] = []
        self.events: list[str] = []
        self.sync_catalog = None

    def snapshot_text(self, **_kwargs):
        self.events.append("read")
        self.reads.append(self.document)
        return self.document

    async def flush_review_window(self, **_kwargs):
        self.events.append("flush")
        # 冲刷会同步应用记忆批次：文档从这一刻起才是新版本。
        self.document = "---\nid:Qq11Ww\n2026/9/21-self：\nadopted after flush\n"
        return {"status": "queued"}

    async def run_due_batch_once(self):
        self.events.append("apply")
        return {"status": "applied"}


def _query_builder(manager: _MutableMemoryManager) -> CeoMessageBuilder:
    return CeoMessageBuilder(loop=_loop(manager), prompt_builder=_PromptBuilder())


async def _collect(builder: CeoMessageBuilder, session: SimpleNamespace) -> dict[str, object]:
    return await builder._collect_turn_context_sources(
        session=session,
        query_text="ordinary question",
        exposure={"tool_names": ["memory_update"], "tools": [], "skills": []},
        user_content="ordinary question",
    )


@pytest.mark.asyncio
async def test_memory_snapshot_stays_frozen_between_requests_until_adopted() -> None:
    """快照注入在 message index 1，同轮多次 provider 往返必须逐字节复用同一份文档。

    磁盘被记忆 worker 改写（含同轮内改写）都不算：只有采纳点能换版本，否则轮内前缀漂移
    会把块身后整段历史重铺一遍。
    """
    manager = _MutableMemoryManager("---\nid:AA11aa\n2026/9/1-self：\nfrozen v1\n")
    builder = _query_builder(manager)
    session = _session()

    first = await _collect(builder, session)
    manager.document = "---\nid:BB22bb\n2026/9/2-self：\nhot v2\n"
    second = await _collect(builder, session)

    assert "frozen v1" in str(first["memory_snapshot_text"] or "")
    assert str(second["memory_snapshot_text"] or "") == str(first["memory_snapshot_text"] or "")
    assert manager.reads == ["---\nid:AA11aa\n2026/9/1-self：\nfrozen v1\n"]

    adopt_memory_snapshot(session, memory_manager=manager, reason="token_compression")
    third = await _collect(builder, session)
    assert "hot v2" in str(third["memory_snapshot_text"] or "")
    assert len(manager.reads) == 2


@pytest.mark.asyncio
async def test_compression_turn_tail_adopts_the_snapshot_after_the_review_flush() -> None:
    """顺序契约：冲刷会同步应用记忆批次，先读快照就永远采纳到旧文档。"""
    from g3ku.runtime.session_agent import RuntimeAgentSession

    manager = _MutableMemoryManager("---\nid:AA11aa\n2026/9/1-self：\nbefore flush\n")
    emitted: list[str] = []

    async def _emit(_event_type: str, **payload):
        emitted.append(str(payload.get("kind") or ""))

    stub = SimpleNamespace(
        _loop=SimpleNamespace(memory_manager=manager),
        _state=SimpleNamespace(session_key="web:shared"),
        _emit=_emit,
        _frontdoor_memory_snapshot_text="stale",
    )

    await RuntimeAgentSession._flush_memory_review_after_compression(stub)

    assert manager.events == ["flush", "apply", "read"]
    assert "adopted after flush" in str(stub._frontdoor_memory_snapshot_text or "")
    assert emitted == []


@pytest.mark.asyncio
async def test_compression_flush_runs_off_the_delivery_path() -> None:
    """交付不等冲刷：调度返回时冲刷一次都没跑，让出事件循环后才执行。

    实盘一次压缩轮的批次把 `message_end` 压后 696.7 秒，而记忆更新另有通知带出。
    """
    from g3ku.runtime.session_agent import RuntimeAgentSession

    events: list[str] = []

    async def _body() -> None:
        events.append("flush-start")
        await asyncio.sleep(0.01)
        events.append("flush-end")

    stub = SimpleNamespace(
        _state=SimpleNamespace(session_key="web:shared"),
        _memory_flush_task=None,
        _MEMORY_FLUSH_SLOW_SECONDS=30.0,
        _flush_memory_review_after_compression=_body,
    )

    stub._memory_review_flush_task = lambda: RuntimeAgentSession._memory_review_flush_task(stub)

    RuntimeAgentSession._schedule_memory_review_flush_after_compression(stub)
    assert events == [], "冲刷不得再挡在 message_end 前面"

    task = stub._memory_flush_task
    assert task is not None
    # 同一会话同时只跑一个：后到的并入下一次压缩轮，不叠第二个任务
    RuntimeAgentSession._schedule_memory_review_flush_after_compression(stub)
    assert stub._memory_flush_task is task

    await task
    assert events == ["flush-start", "flush-end"]
    assert stub._memory_flush_task is None


@pytest.mark.asyncio
async def test_background_memory_flush_failure_stays_off_the_turn() -> None:
    from g3ku.runtime.session_agent import RuntimeAgentSession

    async def _boom() -> None:
        raise RuntimeError("memory worker gone")

    stub = SimpleNamespace(
        _state=SimpleNamespace(session_key="web:shared"),
        _memory_flush_task=None,
        _MEMORY_FLUSH_SLOW_SECONDS=30.0,
        _flush_memory_review_after_compression=_boom,
    )
    stub._memory_review_flush_task = lambda: RuntimeAgentSession._memory_review_flush_task(stub)
    RuntimeAgentSession._schedule_memory_review_flush_after_compression(stub)
    await stub._memory_flush_task
    assert stub._memory_flush_task is None


def test_failed_snapshot_read_keeps_the_frozen_value_and_the_old_adoption_stamp() -> None:
    """瞬时读失败（记忆 worker 正在重写 MEMORY.md）不得把整会话钉成空记忆。"""

    class _Boom:
        sync_catalog = None

        def snapshot_text(self, **_kwargs):
            raise OSError("memory/MEMORY.md is being rewritten")

    session = _session()
    session._frontdoor_memory_snapshot_text = "frozen v1"
    session._frontdoor_memory_snapshot_adopted_at = "2026-09-21T00:00:00+08:00"
    session._frontdoor_memory_snapshot_adoption_reason = "token_compression"

    adopted = adopt_memory_snapshot(session, memory_manager=_Boom(), reason="manual_compression")

    assert adopted == "frozen v1"
    assert session._frontdoor_memory_snapshot_adopted_at == "2026-09-21T00:00:00+08:00"
    assert session._frontdoor_memory_snapshot_adoption_reason == "token_compression"


def test_snapshot_adoption_is_per_session_and_reported_in_artifact_provenance() -> None:
    """每个会话各自冻结（不同会话呈现不同版本是规则的一部分），且 provenance 可判读。"""
    manager = _MutableMemoryManager("---\nid:AA11aa\n2026/9/1-self：\nshared doc\n")
    first = _session()
    second = _session()

    assert memory_snapshot_provenance(first) == {}
    adopt_memory_snapshot(first, memory_manager=manager, reason="token_compression")
    first_hash = memory_snapshot_provenance(first)["hash"]
    manager.document = ""
    adopt_memory_snapshot(second, memory_manager=manager, reason="token_compression")

    provenance = memory_snapshot_provenance(second)
    assert first_hash and provenance["hash"] != first_hash
    assert first._frontdoor_memory_snapshot_text == "---\nid:AA11aa\n2026/9/1-self：\nshared doc"
    assert provenance["adoption_reason"] == "token_compression"
    assert provenance["adopted_at"]


def _artifact_payload(runner: CreateAgentCeoFrontDoorRunner, session: SimpleNamespace) -> dict[str, object]:
    return runner._build_frontdoor_request_artifact_payload(
        state={"session_key": "web:shared", "model_refs": ["custom:test-model"]},
        session_key="web:shared",
        turn_id="turn-1",
        request_messages=[{"role": "system", "content": "BASE PROMPT"}],
        tool_schemas=[],
        prompt_cache_key="cache-key",
        prompt_cache_diagnostics={},
        parallel_tool_calls=None,
        request_kind="frontdoor_actual_request",
        request_lane="visible_frontdoor",
        memory_snapshot=memory_snapshot_provenance(session),
    )


def test_actual_request_artifact_reports_memory_snapshot_provenance() -> None:
    """冻结生效与可见性延迟只能靠 artifact 这组字段判读：本地 cache key 与 preflight
    投影都不含记忆块，命中变化在诊断面上本来是不可见的。"""
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    session = _session()
    session._frontdoor_memory_snapshot_text = "---\nid:AA11aa\n2026/9/1-self：\nfrozen v1\n"
    session._frontdoor_memory_snapshot_adopted_at = "2026-09-21T01:00:00+08:00"
    session._frontdoor_memory_snapshot_adoption_reason = "token_compression"

    payload = _artifact_payload(runner, session)
    reported = dict(payload["memory_snapshot"] or {})  # type: ignore[arg-type]
    assert reported["adoption_reason"] == "token_compression"
    assert reported["adopted_at"] == "2026-09-21T01:00:00+08:00"
    assert len(str(reported["hash"])) == 12
    # 尚未采纳过的会话留空字典，不伪造时间戳。
    assert dict(_artifact_payload(runner, _session())["memory_snapshot"] or {}) == {}  # type: ignore[arg-type]






def _paused_user_transcript_message(text: str, **metadata_overrides: object) -> dict[str, object]:
    metadata: dict[str, object] = {"_transcript_state": "paused"}
    metadata.update(metadata_overrides)
    return {"role": "user", "content": text, "metadata": metadata}


def test_paused_user_turn_missing_from_seed_is_reconciled() -> None:
    """发送后立即暂停：暂停回合的请求从未发出，其用户消息必须被对账进下一轮种子。"""
    seed = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "介绍一下有关任务工具的作用"},
        {"role": "assistant", "content": "好的，我来介绍……"},
    ]
    persisted_session = SimpleNamespace(
        messages=[
            {"role": "user", "content": "介绍一下有关任务工具的作用", "metadata": {"_transcript_state": "completed"}},
            {"role": "assistant", "content": "好的，我来介绍……"},
            _paused_user_transcript_message("task_list里面的类型都代表了上面"),
        ]
    )

    reconciled = CreateAgentCeoFrontDoorRunner._reconcile_paused_user_turns_into_seed(
        seed, persisted_session, current_turn_user_content="代表了什么"
    )

    assert reconciled[-1] == {"role": "user", "content": "task_list里面的类型都代表了上面"}
    # 种子前缀不被改动（缓存前缀稳定性）
    assert reconciled[:3] == seed


def test_paused_user_turn_dedupes_seed_and_current_turn() -> None:
    """与种子已有用户消息或当前回合同文本的暂停消息不重复补。"""
    seed = [
        {"role": "user", "content": "第一条"},
        {"role": "assistant", "content": "回复"},
    ]
    persisted_session = SimpleNamespace(
        messages=[
            _paused_user_transcript_message("第一条"),
            _paused_user_transcript_message("当前这条"),
            _paused_user_transcript_message("第三条"),
        ]
    )

    reconciled = CreateAgentCeoFrontDoorRunner._reconcile_paused_user_turns_into_seed(
        seed, persisted_session, current_turn_user_content="当前这条"
    )

    appended = [item for item in reconciled if item not in seed]
    assert appended == [{"role": "user", "content": "第三条"}]


def test_paused_user_turn_reconcile_keeps_transcript_order() -> None:
    seed = [{"role": "user", "content": "第一条"}, {"role": "assistant", "content": "回复"}]
    persisted_session = SimpleNamespace(
        messages=[
            _paused_user_transcript_message("暂停甲"),
            _paused_user_transcript_message("暂停乙"),
        ]
    )

    reconciled = CreateAgentCeoFrontDoorRunner._reconcile_paused_user_turns_into_seed(
        seed, persisted_session, current_turn_user_content="补发"
    )

    assert [item.get("content") for item in reconciled[-2:]] == ["暂停甲", "暂停乙"]


def test_paused_user_turn_reconcile_skips_hidden_and_non_paused() -> None:
    """prompt 不可见的暂停消息不补；非 paused 状态的缺席消息（可能是裁剪产物）不补。"""
    seed = [{"role": "user", "content": "第一条"}, {"role": "assistant", "content": "回复"}]
    persisted_session = SimpleNamespace(
        messages=[
            _paused_user_transcript_message("隐藏的暂停消息", history_visible=False),
            _paused_user_transcript_message("内部暂停消息", prompt_visible=False),
            {"role": "user", "content": "被裁剪的历史消息", "metadata": {"_transcript_state": "completed"}},
            _paused_user_transcript_message("可见的暂停消息"),
        ]
    )

    reconciled = CreateAgentCeoFrontDoorRunner._reconcile_paused_user_turns_into_seed(
        seed, persisted_session, current_turn_user_content="补发"
    )

    assert [item.get("content") for item in reconciled] == ["第一条", "回复", "可见的暂停消息"]


def test_paused_user_turn_reconcile_noop_without_seed() -> None:
    persisted_session = SimpleNamespace(messages=[_paused_user_transcript_message("暂停消息")])
    reconciled = CreateAgentCeoFrontDoorRunner._reconcile_paused_user_turns_into_seed(
        [], persisted_session, current_turn_user_content="补发"
    )
    assert reconciled == []


def _failed_user_transcript_message(text: str, *, turn_id: str) -> dict[str, object]:
    return {
        "role": "user",
        "content": text,
        "metadata": {"_transcript_state": "failed", "_transcript_turn_id": turn_id},
    }


def _runtime_error_transcript_message(text: str, *, turn_id: str) -> dict[str, object]:
    return {
        "role": "assistant",
        "content": f"这一轮处理失败：{text}",
        "turn_id": turn_id,
        "metadata": {
            "source": "runtime_error",
            "error_code": "legacy_session_error",
            "error_message": text,
            "recoverable": True,
        },
    }


def test_failed_user_turn_missing_from_seed_is_reconciled() -> None:
    """prepare 期失败、请求从未发出时，用户消息与错误通知一起进下一轮种子。"""
    seed = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "更早的消息"},
    ]
    persisted_session = SimpleNamespace(
        messages=[
            _failed_user_transcript_message("失败的问题", turn_id="turn-f"),
            _runtime_error_transcript_message("boom", turn_id="turn-f"),
        ]
    )

    reconciled = CreateAgentCeoFrontDoorRunner._reconcile_failed_turns_into_seed(
        seed, persisted_session, current_turn_user_content="新的一条"
    )

    assert reconciled[:2] == seed
    assert reconciled[2] == {"role": "user", "content": "失败的问题"}
    assert reconciled[3]["role"] == "assistant"
    assert "[上一回合未完成 turn_id=turn-f]" in str(reconciled[3]["content"])


def test_failed_user_turn_reconcile_is_idempotent() -> None:
    seed = [{"role": "user", "content": "失败的问题"}]
    persisted_session = SimpleNamespace(
        messages=[
            _failed_user_transcript_message("失败的问题", turn_id="turn-f"),
            _runtime_error_transcript_message("boom", turn_id="turn-f"),
        ]
    )

    first = CreateAgentCeoFrontDoorRunner._reconcile_failed_turns_into_seed(
        seed, persisted_session, current_turn_user_content="新的一条"
    )
    second = CreateAgentCeoFrontDoorRunner._reconcile_failed_turns_into_seed(
        first, persisted_session, current_turn_user_content="新的一条"
    )

    assert second == first


def test_failed_turn_reconcile_noop_without_seed() -> None:
    persisted_session = SimpleNamespace(
        messages=[
            _failed_user_transcript_message("失败的问题", turn_id="turn-f"),
            _runtime_error_transcript_message("boom", turn_id="turn-f"),
        ]
    )
    reconciled = CreateAgentCeoFrontDoorRunner._reconcile_failed_turns_into_seed(
        [], persisted_session, current_turn_user_content="新的一条"
    )
    assert reconciled == []


def test_prepare_internal_prompt_seeds_dedupes_rules_and_moves_events_to_tail() -> None:
    existing_rule = {
        "role": "user",
        "content": "HEARTBEAT RULES",
        "metadata": {"internal_prompt_kind": "heartbeat_rule", "prompt_visible": True},
    }
    changed_rule = {
        "role": "user",
        "content": "HEARTBEAT RULES v2",
        "metadata": {"internal_prompt_kind": "heartbeat_rule", "prompt_visible": True},
    }
    cron_rule = {
        "role": "user",
        "content": "CRON RULES",
        "metadata": {"internal_prompt_kind": "cron_rule", "prompt_visible": True},
    }
    event_bundle = {
        "role": "user",
        "content": "EVENT BUNDLE",
        "metadata": {"internal_prompt_kind": "heartbeat_event_bundle", "prompt_visible": True},
    }
    existing = [existing_rule, event_bundle, {"role": "user", "content": "chat"}]

    rebuilt, kept = prepare_internal_prompt_seeds(
        [existing_rule, changed_rule, cron_rule, event_bundle], existing
    )

    # 规则同文丢弃；规则变化保留。事件束同文从旧位置移除，当前 seed 留到末尾。
    assert [item["content"] for item in kept] == [
        "HEARTBEAT RULES v2",
        "CRON RULES",
        "EVENT BUNDLE",
    ]
    assert [item["content"] for item in rebuilt] == ["HEARTBEAT RULES", "chat"]

    # 暖基线只存 {role, content}，身份靠稳定前缀识别。
    bare_rule = "This is a background heartbeat. Do not explain internal mechanics."
    rebuilt, kept = prepare_internal_prompt_seeds(
        [
            {
                "role": "user",
                "content": bare_rule,
                "metadata": {"internal_prompt_kind": "heartbeat_rule"},
            }
        ],
        [{"role": "user", "content": bare_rule}],
    )
    assert kept == [] and len(rebuilt) == 1

    bare_cron = "你接收到了之前你定时的任务，如下：\n当前定时任务 ID：job-1"
    _, kept = prepare_internal_prompt_seeds(
        [
            {
                "role": "user",
                "content": bare_cron,
                "metadata": {"internal_prompt_kind": "cron_rule"},
            }
        ],
        [{"role": "user", "content": bare_cron}],
    )
    assert kept == []

    bare_cron_event = "[CRON INTERNAL EVENT]\n{\"cron_job_id\":\"job-1\"}"
    rebuilt, kept = prepare_internal_prompt_seeds(
        [
            {
                "role": "user",
                "content": bare_cron_event,
                "metadata": {"internal_prompt_kind": "cron_event_bundle"},
            }
        ],
        [{"role": "user", "content": bare_cron_event}],
    )
    assert rebuilt == []
    assert [item["content"] for item in kept] == [bare_cron_event]


@pytest.mark.asyncio
async def test_builder_fresh_path_skips_rule_seed_already_in_history() -> None:
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    rule = {
        "role": "user",
        "content": "HEARTBEAT RULES",
        "metadata": {"internal_prompt_kind": "heartbeat_rule", "prompt_visible": True},
    }

    persisted_session = SimpleNamespace(messages=[dict(rule)])
    result = await builder.build_for_ceo(
        session=_session(),
        query_text="digest",
        exposure={"skills": [], "tools": [], "tool_names": []},
        persisted_session=persisted_session,
        checkpoint_messages=[],
        request_body_seed_messages=[],
        internal_seed_messages=[dict(rule)],
        user_content="[SESSION EVENTS]",
    )

    contents = [str(item.get("content") or "") for item in result.stable_messages]
    assert contents.count("HEARTBEAT RULES") == 1

    # 规则文本变化时仍要注入新版本；旧版本作为历史保留。
    changed = {
        "role": "user",
        "content": "HEARTBEAT RULES v2",
        "metadata": {"internal_prompt_kind": "heartbeat_rule", "prompt_visible": True},
    }
    changed_result = await builder.build_for_ceo(
        session=_session(),
        query_text="digest",
        exposure={"skills": [], "tools": [], "tool_names": []},
        persisted_session=SimpleNamespace(messages=[dict(rule)]),
        checkpoint_messages=[],
        request_body_seed_messages=[],
        internal_seed_messages=[dict(changed)],
        user_content="[SESSION EVENTS]",
    )
    changed_contents = [str(item.get("content") or "") for item in changed_result.stable_messages]
    assert changed_contents.count("HEARTBEAT RULES") == 1
    assert changed_contents.count("HEARTBEAT RULES v2") == 1


@pytest.mark.asyncio
async def test_builder_fresh_path_injects_internal_seed_messages_after_base_prompt() -> None:
    # 冷启动（无续跑种子）的 cron 内部轮：内部事件消息必须走新建路径注入，
    # 基础系统提示保持首位，不能因种子只有内部消息而丢失。
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    internal_seed = [
        {"role": "system", "content": "CRON REMINDER"},
        {"role": "system", "content": "CRON EVENT BUNDLE"},
    ]
    result = await builder.build_for_ceo(
        session=_session(),
        query_text="执行每日新闻推送",
        exposure={"skills": [], "tools": [], "tool_names": []},
        persisted_session=None,
        checkpoint_messages=[],
        request_body_seed_messages=[],
        internal_seed_messages=list(internal_seed),
        user_content="",
    )

    stable = list(result.stable_messages)
    contents = [str(item.get("content") or "") for item in stable]
    roles = [str(item.get("role") or "") for item in stable]
    # 基础系统提示在第一位
    assert roles[0] == "system"
    assert contents[0].startswith("BASE PROMPT")
    # 内部事件消息被注入（在基础提示之后），且未冒充续跑种子
    assert "CRON REMINDER" in contents
    assert "CRON EVENT BUNDLE" in contents
    assert contents.index("CRON REMINDER") > 0
    # model_messages 首位同样是基础提示
    assert str(result.model_messages[0].get("content") or "").startswith("BASE PROMPT")


@pytest.mark.asyncio
async def test_builder_fresh_path_without_internal_seed_keeps_base_prompt() -> None:
    # 冷启动的普通交互轮（无内部事件）：基础提示照常注入。
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="你好",
        exposure={"skills": [], "tools": [], "tool_names": []},
        persisted_session=None,
        checkpoint_messages=[],
        request_body_seed_messages=[],
        internal_seed_messages=[],
        user_content="你好",
    )

    stable = list(result.stable_messages)
    assert str(stable[0].get("role") or "") == "system"
    assert str(stable[0].get("content") or "").startswith("BASE PROMPT")
    # 当前用户消息被追加（投影会附加送达时间戳装饰，比较前剥离）
    assert any(
        str(item.get("role") or "") == "user"
        and strip_arrival_time_stamp(str(item.get("content") or "")) == "你好"
        for item in stable
    )


@pytest.mark.asyncio
async def test_builder_continuation_path_ignores_separate_internal_seed_param() -> None:
    # 有真实续跑种子时走续跑路径；internal_seed_messages 不再参与（避免重复注入），
    # 内部事件此时已由 prepare 合并进种子。
    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)

    body = [
        {"role": "system", "content": "BASE PROMPT"},
        {"role": "user", "content": "上一轮问题"},
        {"role": "assistant", "content": "上一轮回答"},
    ]
    result = await builder.build_for_ceo(
        session=_session(),
        query_text="本轮问题",
        exposure={"skills": [], "tools": [], "tool_names": []},
        persisted_session=None,
        checkpoint_messages=[],
        request_body_seed_messages=list(body),
        internal_seed_messages=[{"role": "system", "content": "CRON REMINDER"}],
        user_content="本轮问题",
    )

    stable = list(result.stable_messages)
    contents = [str(item.get("content") or "") for item in stable]
    # 续跑路径以种子为准，基础提示来自种子首位
    assert contents[0] == "BASE PROMPT"
    # internal_seed_messages 未被重复注入（续跑路径不使用该参数）
    assert contents.count("CRON REMINDER") == 0


def test_frontdoor_provider_tool_schemas_carry_model_description() -> None:
    """契约不再抄候选工具的一句话说明，provider tools[] 必须真带上它。

    这条是 ③ 的另一半：描述从正文尾部的小白块搬进稳定前置的 schema 面，
    搬过去却仍然为空 = 模型两头都没有说明。
    """
    from types import SimpleNamespace

    from g3ku.runtime.frontdoor._ceo_runtime_ops import _provider_visible_tool_contract

    tool = SimpleNamespace(
        name="agent_browser",
        description="Browser automation via semantic shortlist.",
        parameters={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
    )
    description, parameters = _provider_visible_tool_contract(tool)
    assert description == "Browser automation via semantic shortlist."
    assert isinstance(parameters, dict)
    assert (parameters.get("properties") or {}).get("url")
def test_frontdoor_contract_lists_declared_but_denied_tools() -> None:
    """前门清单钉住后，无权限的名字要靠回合内契约块提前说，不靠模型撞一次拒绝。"""
    contract = build_frontdoor_tool_contract(
        callable_tool_names=["exec"],
        candidate_tool_names=[],
        denied_tool_names=["web_fetch"],
    )

    contract_text = contract.to_message()["content"]
    # D11：本轮可调用面不再渲进尾块——契约不在场也不拦路，那行只剩噪声；拦得住的
    # denied_tools 现在住在回合内契约块。
    assert "callable_tools:" not in contract_text
    assert list((contract.to_message_payload().get("callable_tool_names") or [])) == ["exec"]
    assert "denied_tools" in contract_text
    assert "web_fetch" in contract_text.split("denied_tools", 1)[1]
    assert "无权限" in contract_text

    clean = build_frontdoor_tool_contract(
        callable_tool_names=["exec"],
        candidate_tool_names=[],
    )
    assert "denied_tools" not in clean.to_message()["content"]


@pytest.mark.asyncio
async def test_continuation_lane_decorates_the_current_user_row_with_arrival_time() -> None:
    """续跑轮的最后一条 user 也必须盖送达时间戳。

    另两条装配道（常规注入与内部种子）都走 `_current_user_content_with_arrival_time`，
    续跑那一步曾经自己手搓 `{"role": "user", "content": 原文}`，于是模型在这一路上看不到
    "这条问题是什么时候到的"，而上下文里其它行都带这个锚点。
    """
    from g3ku.core.timefmt import MESSAGE_ARRIVAL_TIME_MARKER

    prompt_builder = _PromptBuilder()
    memory_manager = _MemoryManager(response="")
    builder = CeoMessageBuilder(loop=_loop(memory_manager), prompt_builder=prompt_builder)
    body = [
        {"role": "system", "content": "BASE PROMPT"},
        {"role": "user", "content": "上一轮问题"},
        {"role": "assistant", "content": "上一轮回答"},
    ]

    result = await builder.build_for_ceo(
        session=_session(),
        query_text="本轮问题",
        exposure={"skills": [], "tools": [], "tool_names": []},
        persisted_session=None,
        checkpoint_messages=[],
        request_body_seed_messages=list(body),
        user_content="本轮问题",
    )

    user_rows = [item for item in result.model_messages if str(item.get("role") or "") == "user"]
    assert user_rows, result.model_messages
    assert MESSAGE_ARRIVAL_TIME_MARKER in str(user_rows[-1].get("content") or "")
    # 末位仍是用户的这一句，契约/overlay 没有挤到它后面。
    assert str(result.model_messages[-1].get("role") or "") == "user"


def test_direct_continuation_reprints_the_system_head_only_at_a_reprint_boundary() -> None:
    builder = CeoMessageBuilder(
        loop=_loop(_MemoryManager(response="")),
        prompt_builder=_SplitPromptBuilder(),
    )
    seed = [
        {"role": "system", "content": "OLD HEAD"},
        {"role": "user", "content": "上一轮问题"},
    ]

    def _inject(*, reprint_head: bool):
        _messages, stable, _appendix, _overlay, _current = (
            builder._inject_direct_request_body_continuation(
                request_body_seed_messages=list(seed),
                user_content="本轮问题",
                turn_overlay_parts=[],
                memory_snapshot_text="",
                persona_text="",
                query_text="本轮问题",
                user_metadata=None,
                pinned_contract_text="",
                reprint_head=reprint_head,
                fresh_system_prompt="NEW HEAD",
            )
        )
        return stable

    # 没有重印边界：种子头逐字节保留。
    assert _inject(reprint_head=False)[0]["content"] == "OLD HEAD"
    # 切档/工具面变化：换成本跳刚算出的 system 头，历史行原样保留。
    reprinted = _inject(reprint_head=True)
    assert reprinted[0]["role"] == "system"
    assert reprinted[0]["content"] == "NEW HEAD"
    assert any(str(item.get("content") or "") == "上一轮问题" for item in reprinted)


# ---------------------------------------------------------------------------
# attachment_reopen_targets 自愈退役（2026-11-11 事故：9 天前的截图通知以同一
# 字节常驻每次请求尾块，把压缩后失去锚点的模型带去回答别的事）
# ---------------------------------------------------------------------------


def _attachment_upload_descriptor(path: Path, *, name: str = "捕获.PNG") -> dict:
    return {
        "path": str(path),
        "name": name,
        "mime_type": "image/png",
        "kind": "image",
        "size": 10,
    }


def _attachment_fake_session(rows: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(messages=list(rows), state=SimpleNamespace(session_key="web:shared"))


def _collect_attachment_reopen_targets(rows: list[dict]) -> list[dict]:
    return CeoMessageBuilder._frontdoor_attachment_reopen_targets(
        persisted_session=_attachment_fake_session(rows),
        user_metadata=None,
    )


def test_attachment_reopen_marking_on_content_open_success(tmp_path: Path) -> None:
    """content_open 成功的瞬间，运行时在转录 descriptor 上打 `opened` 标记。

    转录不存工具行——历史扫描没有载体，成功瞬间的标记是唯一持久落点。"""
    target = tmp_path / "shot.png"
    Image.new("RGB", (32, 32), (10, 120, 200)).save(target, format="PNG")
    descriptor = _attachment_upload_descriptor(target)
    saved: list[int] = []

    class _Store:
        def get_or_create(self, _key):
            return SimpleNamespace(
                messages=[
                    {
                        "role": "user",
                        "content": "看下这个截图",
                        "metadata": {"web_ceo_uploads": [descriptor]},
                    }
                ]
            )

        def save(self, _session):
            saved.append(1)

    from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner

    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace(sessions=_Store()))
    marked = runner._mark_attachment_reopen_targets_opened(
        state={"session_key": "web:shared"},
        tool_results=[
            {
                "tool_name": "content_open",
                "status": "success",
                "raw_result": {"ok": True, "operation": "open", "target": "path", "input_path": str(target)},
            }
        ],
    )

    assert marked == 1
    assert descriptor["opened"] is True
    assert saved == [1]
    # 标记后清单自愈：目标退场。
    assert _collect_attachment_reopen_targets(
        [
            {
                "role": "user",
                "content": "看下这个截图",
                "metadata": {"web_ceo_uploads": [descriptor]},
            }
        ]
    ) == []


def test_attachment_reopen_marking_ignores_failure_and_other_tools(tmp_path: Path) -> None:
    target = tmp_path / "shot2.png"
    Image.new("RGB", (32, 32), (10, 120, 200)).save(target, format="PNG")
    descriptor = _attachment_upload_descriptor(target)

    class _Store:
        def get_or_create(self, _key):
            return SimpleNamespace(
                messages=[
                    {
                        "role": "user",
                        "content": "看下这个截图",
                        "metadata": {"web_ceo_uploads": [descriptor]},
                    }
                ]
            )

        def save(self, _session):
            raise AssertionError("失败结果与其他工具不得触发保存")

    from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner

    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace(sessions=_Store()))
    marked = runner._mark_attachment_reopen_targets_opened(
        state={"session_key": "web:shared"},
        tool_results=[
            {"tool_name": "content_open", "status": "error", "raw_result": {"ok": False}},
            {"tool_name": "exec", "status": "success", "raw_result": {"ok": True, "input_path": str(target)}},
        ],
    )

    assert marked == 0
    assert "opened" not in descriptor


def test_attachment_reopen_target_kept_when_never_opened(tmp_path: Path) -> None:
    target = tmp_path / "fresh.png"
    Image.new("RGB", (32, 32), (10, 120, 200)).save(target, format="PNG")
    rows = [
        {
            "role": "user",
            "content": "新的上传",
            "metadata": {"web_ceo_uploads": [_attachment_upload_descriptor(target)]},
        },
        {"role": "assistant", "content": "收到"},
    ]

    targets = _collect_attachment_reopen_targets(rows)

    assert [item["path"] for item in targets] == [str(target)]


def test_attachment_reopen_target_retired_when_file_missing(tmp_path: Path) -> None:
    rows = [
        {
            "role": "user",
            "content": "旧上传",
            "metadata": {
                "web_ceo_uploads": [_attachment_upload_descriptor(tmp_path / "gone.png")]
            },
        },
        {"role": "assistant", "content": "收到"},
    ]

    assert _collect_attachment_reopen_targets(rows) == []


def test_attachment_reopen_target_opened_flag_short_circuits(tmp_path: Path) -> None:
    target = tmp_path / "acked.png"
    Image.new("RGB", (32, 32), (10, 120, 200)).save(target, format="PNG")
    descriptor = _attachment_upload_descriptor(target)
    descriptor["opened"] = True
    rows = [
        {
            "role": "user",
            "content": "已确认的上传",
            "metadata": {"web_ceo_uploads": [descriptor]},
        },
    ]

    assert _collect_attachment_reopen_targets(rows) == []


def test_attachment_reopen_targets_still_capped_after_retirement(tmp_path: Path) -> None:
    # 剔除先于 8 条封顶：已消费目标让位，未消费目标照常按序保留。
    paths: list[Path] = []
    for index in range(CeoMessageBuilder.ATTACHMENT_REOPEN_TARGET_LIMIT + 2):
        target = tmp_path / f"file-{index}.png"
        Image.new("RGB", (32, 32), (10, 120, 200)).save(target, format="PNG")
        paths.append(target)
    rows: list[dict] = []
    for target in paths:
        descriptor = _attachment_upload_descriptor(target)
        if target == paths[0]:
            # 最旧的一条已被打开（运行时在 descriptor 上打了标记）：应被剔除，
            # 封顶让给其余目标。
            descriptor["opened"] = True
        rows.append(
            {
                "role": "user",
                "content": f"上传 {target.name}",
                "metadata": {"web_ceo_uploads": [descriptor]},
            }
        )

    targets = _collect_attachment_reopen_targets(rows)

    assert len(targets) == CeoMessageBuilder.ATTACHMENT_REOPEN_TARGET_LIMIT
    # 收集按转录倒序（最新在前）：已打开的最旧目标被剔除，封顶后首位是最新上传。
    assert targets[0]["path"] == str(paths[CeoMessageBuilder.ATTACHMENT_REOPEN_TARGET_LIMIT + 1])
    assert all(item["path"] != str(paths[0]) for item in targets)
