"""节点接入长期记忆：根节点门、块尾声明、取数失败降级、工具面、覆盖层、角色归一化。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.agent.markdown_memory import render_consolidation_block
from g3ku.runtime.context.node_context_selection import NodeContextSelectionResult
from g3ku.runtime.frontdoor.tool_contract import (
    clear_pinned_contract_stores,
    restore_pinned_contract_state,
)
from main.governance.models import ToolRecord
from main.governance.resource_registry import MainRuntimeResourceRegistry
from main.runtime.continuous_node import CONTINUOUS_METADATA_KEY
from main.runtime.react_loop import NODE_MEMORY_HEAD_HEADING, ReActToolLoop
from main.runtime.turn_overlay import (
    AGENT_DELEGATION_BULLET,
    MEMORY_NOTE_READ_BULLET,
    SKILL_REFERENCE_BULLET,
    TURN_ONLY_NOTE_HEADER,
    build_node_turn_only_overlay,
    strip_turn_only_system_note_messages,
)
from main.service.runtime_service import MainRuntimeService


@pytest.fixture(autouse=True)
def _isolate_pinned_contract_stores():
    clear_pinned_contract_stores()
    yield
    clear_pinned_contract_stores()


class _DummyChatBackend:
    async def chat(self, **kwargs):
        raise AssertionError(f"chat backend must not run in these tests: {kwargs!r}")


async def _noop_enqueue_task(_task_id: str) -> None:
    return None


def _service(tmp_path: Path) -> MainRuntimeService:
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="embedded",
    )
    service.global_scheduler.enqueue_task = _noop_enqueue_task
    return service


def _node(*, continuous: bool = False, parent: str = "", kind: str = "execution") -> SimpleNamespace:
    metadata = {CONTINUOUS_METADATA_KEY: True} if continuous else {}
    return SimpleNamespace(metadata=metadata, parent_node_id=parent, node_kind=kind)


def _tool(tool_id: str, roles: list[str]) -> ToolRecord:
    return ToolRecord(
        tool_id=tool_id,
        display_name=tool_id,
        description=tool_id,
        source_path=f"tools/{tool_id}",
        allowed_roles=roles,
    )


def test_memory_sync_allowed_for_any_root_node() -> None:
    service = _service(tmp_path=Path("."))
    assert service._node_memory_sync_allowed(_node(continuous=True)) is True
    assert service._node_memory_sync_allowed(_node()) is True
    assert service._node_memory_sync_allowed(_node(parent="node:parent")) is False
    assert service._node_memory_sync_allowed(_node(kind="acceptance")) is False


def test_visible_tool_names_keep_memory_note_but_drop_memory_update_for_non_root(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(
        service,
        "list_effective_tool_names",
        lambda **kwargs: ["exec", "memory_update", "memory_note", "submit_final_result"],
    )
    root = service._node_visible_tool_names(node=_node(), actor_role="execution", session_key="web:x")
    child = service._node_visible_tool_names(
        node=_node(parent="node:parent"), actor_role="execution", session_key="web:x"
    )
    assert "memory_update" in root and "memory_note" in root
    # 更新记忆是权限派生工具：子节点拿不到；读 note 仍按 RBAC 保留。
    assert "memory_update" not in child
    assert "memory_note" in child and "exec" in child


class _NamedTool:
    def __init__(self, name: str) -> None:
        self.name = name


def _provider_service(memory_note: _NamedTool, memory_update: _NamedTool) -> MainRuntimeService:
    service = object.__new__(MainRuntimeService)
    service.store = SimpleNamespace(
        get_task=lambda task_id: SimpleNamespace(task_id=task_id, session_id="web:shared", metadata={}),
    )
    service._resource_manager = SimpleNamespace(
        tool_instances=lambda: {"memory_note": memory_note, "memory_update": memory_update}
    )
    service._builtin_tool_cache = None
    empty = {"selection": NodeContextSelectionResult(selected_tool_names=[], candidate_tool_names=[])}
    service._node_context_selection_cache = {
        ("task:mem", "node:child"): dict(empty),
        ("task:mem", "node:root"): dict(empty),
    }
    service.list_effective_tool_names = lambda *, actor_role, session_id: [
        "exec",
        "memory_note",
        "memory_update",
        "submit_final_result",
    ]
    service._actor_role_for_node = lambda node: "execution"
    return service


def test_tool_provider_dispatches_memory_note_but_not_memory_update_for_child() -> None:
    """工具面与可见名同一个答案：子节点只留 memory_note，根节点两个都有。"""
    memory_note = _NamedTool("memory_note")
    memory_update = _NamedTool("memory_update")
    service = _provider_service(memory_note, memory_update)
    child = SimpleNamespace(
        task_id="task:mem",
        node_id="node:child",
        node_kind="execution",
        can_spawn_children=False,
        metadata={},
        parent_node_id="node:parent",
    )
    root = SimpleNamespace(
        task_id="task:mem",
        node_id="node:root",
        node_kind="execution",
        can_spawn_children=True,
        metadata={},
        parent_node_id="",
    )

    child_tools = service._tool_provider(child)
    assert child_tools["memory_note"] is memory_note
    assert "memory_update" not in child_tools

    root_tools = service._tool_provider(root)
    assert root_tools["memory_note"] is memory_note
    assert root_tools["memory_update"] is memory_update


def test_snapshot_supplier_skips_non_root_nodes(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task = SimpleNamespace(session_id="web:x")
    assert service._node_memory_snapshot_supplier(task=task, node=_node(parent="node:p")) == ""
    assert service._node_memory_snapshot_supplier(task=task, node=_node(kind="acceptance")) == ""


def test_one_shot_root_reads_the_originating_session_and_task_domains(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    task = SimpleNamespace(session_id="web:x", task_id="task-5")
    calls: list[tuple[str, str]] = []
    view = SimpleNamespace(snapshot_text=lambda: "260101:记忆")

    def _view_for_session(key, task_id=""):
        calls.append((key, task_id))
        return view

    monkeypatch.setattr(
        "g3ku.runtime.memory_scope_router.active_memory_scope_router",
        lambda: SimpleNamespace(view_for_session=_view_for_session),
    )
    assert service._node_memory_snapshot_supplier(task=task, node=_node()) == "260101:记忆"
    # 继承靠发起会话键：会话同步开关由视图按这个键解析，任务不另存一份。
    assert calls == [("web:x", "task-5")]


def test_group_origin_root_reads_and_notifies_only_the_group_scope(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    task = SimpleNamespace(session_id="ext:qq-official-1:group-a", task_id="task-1")
    local_manager = SimpleNamespace(
        latest_memory_revision=lambda: 2,
        memory_notice_delta=lambda since_rev: {"rev": 2, "text": "本地增量", "rebase": False},
    )
    group_manager = SimpleNamespace(
        latest_memory_revision=lambda: 2,
        memory_notice_delta=lambda since_rev: {"rev": 2, "text": "群增量", "rebase": False},
    )
    view = SimpleNamespace(
        kind="group",
        private_kind="group",
        local_manager=local_manager,
        isolated_manager=group_manager,
        session_domain_manager=lambda **kwargs: group_manager,
        task_domain_manager=lambda **kwargs: None,
        manager_for_domain=lambda domain, **kwargs: None if domain == "global" else group_manager,
        snapshot_text=lambda: "## 群聊长期记忆\n群记忆",
    )
    monkeypatch.setattr(
        "g3ku.runtime.memory_scope_router.active_memory_scope_router",
        lambda: SimpleNamespace(view_for_session=lambda key, task_id="": view),
    )
    assert service._node_memory_snapshot_supplier(task=task, node=_node()) == "## 群聊长期记忆\n群记忆"
    assert (
        service._node_memory_notice_provider(
            task=task, node=_node(), group=False, since_rev=0, initialized=True
        )
        is None
    )
    group_delta = service._node_memory_notice_provider(
        task=task, node=_node(), group=True, since_rev=0, initialized=True
    )
    assert group_delta is not None and group_delta["text"] == "群增量"


def test_root_reads_its_own_task_domain_alongside_the_session_domain(
    tmp_path: Path, monkeypatch
) -> None:
    from g3ku.runtime.skill_roster_notice import TASK_MEMORY_NOTICE_HEADING

    service = _service(tmp_path)
    task = SimpleNamespace(session_id="web:x", task_id="task-9")
    task_manager = SimpleNamespace(
        latest_memory_revision=lambda: 7,
        memory_notice_delta=lambda since_rev: {"rev": 7, "text": "任务增量", "rebase": False},
    )
    view = SimpleNamespace(
        kind="local",
        private_kind="session",
        private_key="session-web_x-1234abcd",
        task_domain_key="task-task_9-1234abcd",
        context_signature="local:-:local=1:private=session:session-web_x-1234abcd:task=task-task_9-1234abcd",
        include_local_memory=True,
        local_manager=SimpleNamespace(
            latest_memory_revision=lambda: 1,
            memory_notice_delta=lambda since_rev: {"rev": 1, "text": "全局增量", "rebase": False},
        ),
        session_domain_manager=lambda **kwargs: None,
        task_domain_manager=lambda **kwargs: task_manager,
        manager_for_domain=lambda domain, **kwargs: task_manager,
        snapshot_text=lambda: "## 任务私有记忆\n任务记忆",
    )
    monkeypatch.setattr(
        "g3ku.runtime.memory_scope_router.active_memory_scope_router",
        lambda: SimpleNamespace(view_for_session=lambda key, task_id="": view),
    )
    assert service._node_memory_snapshot_supplier(task=task, node=_node()) == "## 任务私有记忆\n任务记忆"
    scope_meta = service._node_memory_scope_supplier(task=task, node=_node())
    assert scope_meta["private_kind"] == "session"
    assert scope_meta["private_key"] == "session-web_x-1234abcd"
    task_delta = service._node_memory_notice_provider(
        task=task, node=_node(), task_domain=True, since_rev=0, initialized=True
    )
    assert task_delta is not None
    assert task_delta["text"] == "任务增量"
    assert task_delta["heading"] == TASK_MEMORY_NOTICE_HEADING


def test_dm_origin_root_reads_and_notifies_its_isolated_scope(tmp_path: Path, monkeypatch) -> None:
    from g3ku.runtime.skill_roster_notice import DM_MEMORY_NOTICE_HEADING

    service = _service(tmp_path)
    task = SimpleNamespace(session_id="ext:qq-official-1:dm-a", task_id="task-2")
    local_manager = SimpleNamespace(
        latest_memory_revision=lambda: 2,
        memory_notice_delta=lambda since_rev: {"rev": 2, "text": "本地增量", "rebase": False},
    )
    dm_manager = SimpleNamespace(
        latest_memory_revision=lambda: 4,
        memory_notice_delta=lambda since_rev: {"rev": 4, "text": "私聊增量", "rebase": False},
    )
    view = SimpleNamespace(
        kind="dm",
        scope_key="dm-a",
        private_kind="dm",
        private_key="dm-a",
        include_local_memory=False,
        context_signature="dm:dm-a:local=0:private=dm:dm-a:task=-",
        local_manager=local_manager,
        isolated_manager=dm_manager,
        session_domain_manager=lambda **kwargs: dm_manager,
        task_domain_manager=lambda **kwargs: None,
        manager_for_domain=lambda domain, **kwargs: None if domain == "global" else dm_manager,
        snapshot_text=lambda: "## 私聊长期记忆\n私聊记忆",
    )
    monkeypatch.setattr(
        "g3ku.runtime.memory_scope_router.active_memory_scope_router",
        lambda: SimpleNamespace(view_for_session=lambda key, task_id="": view),
    )
    assert service._node_memory_snapshot_supplier(task=task, node=_node()) == "## 私聊长期记忆\n私聊记忆"
    assert service._node_memory_scope_supplier(task=task, node=_node()) == {
        "signature": "dm:dm-a:local=0:private=dm:dm-a:task=-",
        "kind": "dm",
        "includes_local": False,
        "private_kind": "dm",
        "private_key": "dm-a",
    }
    assert (
        service._node_memory_notice_provider(
            task=task, node=_node(), group=False, since_rev=0, initialized=True
        )
        is None
    )
    dm_delta = service._node_memory_notice_provider(
        task=task, node=_node(), group=True, since_rev=0, initialized=True
    )
    assert dm_delta is not None
    assert dm_delta["text"] == "私聊增量"
    assert dm_delta["heading"] == DM_MEMORY_NOTICE_HEADING


def test_root_receives_global_delta_and_children_do_not(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    task = SimpleNamespace(session_id="web:x", task_id="task-4")
    local_manager = SimpleNamespace(
        latest_memory_revision=lambda: 5,
        memory_notice_delta=lambda since_rev: {"rev": 5, "text": "全局增量", "rebase": False},
    )
    view = SimpleNamespace(
        kind="local",
        private_kind="session",
        private_key="session-web_x-1",
        include_local_memory=True,
        local_manager=local_manager,
        session_domain_manager=lambda **kwargs: None,
        task_domain_manager=lambda **kwargs: None,
        manager_for_domain=lambda domain, **kwargs: local_manager,
        snapshot_text=lambda: "",
    )
    monkeypatch.setattr(
        "g3ku.runtime.memory_scope_router.active_memory_scope_router",
        lambda: SimpleNamespace(view_for_session=lambda key, task_id="": view),
    )
    delta = service._node_memory_notice_provider(
        task=task, node=_node(), since_rev=0, initialized=True
    )
    assert delta is not None and delta["text"] == "全局增量"
    assert (
        service._node_memory_notice_provider(
            task=task, node=_node(parent="node:p"), since_rev=0, initialized=True
        )
        is None
    )


def test_snapshot_supplier_reads_scope_view_and_reports_failure(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    task = SimpleNamespace(session_id="web:x", task_id="task-3")
    view = SimpleNamespace(snapshot_text=lambda: "  260101:一条记忆  ")
    router = SimpleNamespace(view_for_session=lambda key, task_id="": view)
    monkeypatch.setattr(
        "g3ku.runtime.memory_scope_router.active_memory_scope_router", lambda: router
    )
    assert service._node_memory_snapshot_supplier(task=task, node=_node()) == "260101:一条记忆"

    def _explode(key, task_id=""):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(
        "g3ku.runtime.memory_scope_router.active_memory_scope_router",
        lambda: SimpleNamespace(view_for_session=_explode),
    )
    # None 专指取数失败：调用侧据此保留上一份冻结值，而不是把头部整块抹掉。
    assert service._node_memory_snapshot_supplier(task=task, node=_node()) is None


def _loop() -> ReActToolLoop:
    return object.__new__(ReActToolLoop)


def test_memory_head_refreshes_on_scope_signature_change() -> None:
    loop = _loop()
    calls: list[int] = []
    scope = {"signature": "local:-:local=1", "kind": "local", "includes_local": True}

    def supplier():
        calls.append(len(calls))
        return f"memory-{len(calls)}"

    def scope_supplier():
        return dict(scope)

    first = loop._node_memory_head_text(
        scope_key="node:t:n",
        supplier=supplier,
        scope_supplier=scope_supplier,
        epoch=1,
        refresh_scope=True,
    )
    same = loop._node_memory_head_text(
        scope_key="node:t:n",
        supplier=supplier,
        scope_supplier=scope_supplier,
        epoch=1,
        refresh_scope=False,
    )
    assert first.startswith("memory-1")
    assert same == first
    assert len(calls) == 1
    assert "## 记忆块的上下文" in first

    scope.update({"signature": "dm:dm-a:local=0", "kind": "dm", "includes_local": False})
    changed = loop._node_memory_head_text(
        scope_key="node:t:n",
        supplier=supplier,
        scope_supplier=scope_supplier,
        epoch=1,
        refresh_scope=True,
    )
    assert changed.startswith("memory-2")
    assert "## 记忆块的上下文" in changed
    assert "## 记忆域" in changed
    assert "本会话的记忆变更只会落在它自己的私有记忆里" in changed
    assert len(calls) == 2


def test_memory_head_context_declaration_only_for_synced_roots() -> None:
    loop = _loop()
    root_text = loop._node_memory_head_text(
        scope_key="node:t:n",
        supplier=lambda: "260101:记忆",
        scope_supplier=lambda: {"signature": "local:-:local=1", "includes_local": True},
        epoch=1,
    )
    assert "## 记忆块的上下文" in root_text
    assert "只有根节点" in root_text
    assert "`note:` 后面的句柄" in root_text
    assert "不要复述 note 正文" in root_text
    assert "## 记忆域" not in root_text

    child_text = loop._node_memory_head_text(
        scope_key="node:t:child",
        supplier=lambda: "260101:记忆",
        scope_supplier=lambda: {},
        epoch=1,
    )
    assert child_text == "260101:记忆"


def test_memory_head_restores_declaration_from_carrier_without_refetch() -> None:
    loop = _loop()
    restore_pinned_contract_state(
        None,
        session_key="node:t:n",
        text=(
            f"## Runtime Contract (pinned)\n名单\n\n{NODE_MEMORY_HEAD_HEADING}\n"
            "260101:恢复正文\n\n## 记忆块的上下文\n- 旧声明"
        ),
        revision=1,
        skill_ids=[],
        epoch=7,
    )
    calls: list[int] = []

    def supplier():
        calls.append(1)
        return "260101:新正文"

    text = loop._node_memory_head_text(scope_key="node:t:n", supplier=supplier, epoch=7)
    assert text.endswith("- 旧声明")
    assert "260101:恢复正文" in text
    assert calls == []


def test_turn_only_overlay_builder_variants() -> None:
    assert build_node_turn_only_overlay(memory_synced=True, can_delegate=True) == "\n".join(
        [TURN_ONLY_NOTE_HEADER, MEMORY_NOTE_READ_BULLET, SKILL_REFERENCE_BULLET, AGENT_DELEGATION_BULLET]
    )
    assert build_node_turn_only_overlay(memory_synced=True, can_delegate=False) == "\n".join(
        [TURN_ONLY_NOTE_HEADER, MEMORY_NOTE_READ_BULLET, SKILL_REFERENCE_BULLET]
    )
    assert build_node_turn_only_overlay(memory_synced=False, can_delegate=True) == "\n".join(
        [TURN_ONLY_NOTE_HEADER, SKILL_REFERENCE_BULLET, AGENT_DELEGATION_BULLET]
    )
    assert build_node_turn_only_overlay(memory_synced=False, can_delegate=False) == "\n".join(
        [TURN_ONLY_NOTE_HEADER, SKILL_REFERENCE_BULLET]
    )


def test_memory_note_turn_only_overlay_respects_node_capabilities() -> None:
    loop = _loop()
    base = {
        "attempt": 1,
        "memory_snapshot_supplier": lambda: "260101:一条记忆",
        "provider_tool_names": ["memory_note"],
    }
    assert loop._memory_note_turn_only_overlay(
        **base, memory_synced=True, can_delegate=False
    ) == build_node_turn_only_overlay(memory_synced=True, can_delegate=False)
    assert loop._memory_note_turn_only_overlay(
        **base, memory_synced=False, can_delegate=True
    ) == build_node_turn_only_overlay(memory_synced=False, can_delegate=True)

    for override in (
        {"attempt": 2},
        {"memory_snapshot_supplier": None},
        {"provider_tool_names": []},
    ):
        assert (
            loop._memory_note_turn_only_overlay(
                **{**base, **override}, memory_synced=True, can_delegate=True
            )
            == ""
        )

    overlay = build_node_turn_only_overlay(memory_synced=True, can_delegate=True)
    messages = loop._apply_temporary_system_overlay(
        [{"role": "user", "content": "问题"}],
        overlay_text=overlay,
    )
    assert messages[-1] == {
        "role": "user",
        "content": overlay,
        "metadata": messages[-1]["metadata"],
    }
    assert strip_turn_only_system_note_messages(messages) == [{"role": "user", "content": "问题"}]


def test_node_turn_only_overlay_text_reads_memory_flag_and_delegation_tools() -> None:
    loop = _loop()
    root = loop._node_turn_only_overlay_text(
        messages=[],
        attempt=1,
        memory_snapshot_supplier=lambda: "260101:记忆",
        provider_tool_names=["memory_note", "spawn_child_nodes"],
        repair_overlay_text=None,
        runtime_context={"memory_sync_allowed_supplier": lambda: True},
    )
    assert root == build_node_turn_only_overlay(memory_synced=True, can_delegate=True)

    child = loop._node_turn_only_overlay_text(
        messages=[],
        attempt=1,
        memory_snapshot_supplier=lambda: "260101:记忆",
        provider_tool_names=["memory_note"],
        repair_overlay_text=None,
        runtime_context={"memory_sync_allowed_supplier": lambda: False},
    )
    assert child == build_node_turn_only_overlay(memory_synced=False, can_delegate=False)


@pytest.mark.parametrize("has_keywords", [False, True])
def test_node_turn_only_overlay_reads_keywords_from_visible_memory_head(has_keywords: bool) -> None:
    loop = _loop()
    # Check the actual pinned head, including a private memory section after the global one.
    memory_text = "260101:常驻记忆\n## 归并记忆\n## 任务私有记忆\n260101:私有记忆"
    if has_keywords:
        memory_text += "\n" + render_consolidation_block([("260101", "私有关键词")])
    messages = loop._apply_node_skill_roster_head(
        [{"role": "system", "content": "system"},
         {"role": "user", "content": "## 归并记忆\n- quoted keyword"}],
        scope_key="node:t:n",
        skill_items=[],
        memory_snapshot_supplier=lambda: memory_text,
        memory_scope_supplier=lambda: {"includes_local": True},
    )
    overlay = loop._node_turn_only_overlay_text(
        messages=messages,
        attempt=1,
        memory_snapshot_supplier=lambda: "随后生成的快照",
        provider_tool_names=["memory_note", "memory_search"],
        repair_overlay_text=None,
        runtime_context={"memory_sync_allowed_supplier": lambda: True},
    )
    assert ("用memory_search工具搜索" in overlay) is has_keywords
    assert "**必须**读取相关note" in overlay


def test_memory_head_freezes_between_reprint_epochs() -> None:
    loop = _loop()
    calls: list[int] = []

    def supplier():
        calls.append(len(calls))
        return f"260101:第 {len(calls)} 版"

    first = loop._node_memory_head_text(scope_key="node:t:n", supplier=supplier, epoch=1)
    again = loop._node_memory_head_text(scope_key="node:t:n", supplier=supplier, epoch=1)
    assert first == again == "260101:第 1 版"
    assert len(calls) == 1

    bumped = loop._node_memory_head_text(scope_key="node:t:n", supplier=supplier, epoch=2)
    assert bumped == "260101:第 2 版"
    assert len(calls) == 2


def test_memory_head_keeps_last_frozen_value_when_read_fails() -> None:
    loop = _loop()
    state = {"fail": False}

    def supplier():
        if state["fail"]:
            return None
        return "260101:冻结正文"

    assert loop._node_memory_head_text(scope_key="node:t:n", supplier=supplier, epoch=1) == "260101:冻结正文"
    state["fail"] = True
    assert loop._node_memory_head_text(scope_key="node:t:n", supplier=supplier, epoch=2) == "260101:冻结正文"


def test_memory_head_absent_when_node_has_no_memory() -> None:
    loop = _loop()
    assert loop._node_memory_head_text(scope_key="node:t:n", supplier=lambda: "", epoch=1) == ""
    assert loop._node_memory_head_text(scope_key="node:t:n", supplier=None, epoch=1) == ""


class _FakeStore:
    def __init__(self, *, touched: set[str] | None = None) -> None:
        self.meta: dict[str, bool] = {}
        self.touched = set(touched or ())
        self.actions: list[dict[str, object]] = []

    def get_bool_meta(self, key: str, *, default: bool = False) -> bool:
        return self.meta.get(key, default)

    def set_bool_meta(self, key: str, value: bool) -> None:
        self.meta[key] = bool(value)

    def has_tool_policy_operator_action(self, tool_id: str) -> bool:
        return tool_id in self.touched


def _registry(store: _FakeStore) -> MainRuntimeResourceRegistry:
    return MainRuntimeResourceRegistry(workspace_root=Path("."), store=store, resource_manager=None)


def test_permission_derived_tool_roles_follow_discovered_defaults() -> None:
    store = _FakeStore()
    registry = _registry(store)
    merged = registry._merge_tools(
        existing_tools={"memory_update": _tool("memory_update", ["ceo"])},
        discovered=[_tool("memory_update", ["ceo", "execution"])],
    )
    assert merged[0].allowed_roles == ["ceo", "execution"]


def test_permission_derived_tool_roles_ignore_operator_history() -> None:
    store = _FakeStore(touched={"memory_update"})
    registry = _registry(store)
    merged = registry._merge_tools(
        existing_tools={"memory_update": _tool("memory_update", ["ceo", "inspection"])},
        discovered=[_tool("memory_update", ["ceo", "execution"])],
    )
    # 角色不再是可编辑维度：历史选择不会把默认值锁回去。
    assert merged[0].allowed_roles == ["ceo", "execution"]


def test_other_tools_keep_persisted_roles() -> None:
    store = _FakeStore()
    registry = _registry(store)
    merged = registry._merge_tools(
        existing_tools={"exec": _tool("exec", ["ceo"])},
        discovered=[_tool("exec", ["ceo", "execution"])],
    )
    assert merged[0].allowed_roles == ["ceo"]


def test_node_lane_has_no_review_window_entrypoint() -> None:
    """节点结构上不可能产生复核队列行：取数口只主动提交，不接复核窗口。"""
    root = Path(__file__).resolve().parents[2]
    offenders: list[str] = []
    for path in (root / "main").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "record_turn_for_review" in text or "flush_review_window" in text:
            offenders.append(str(path.relative_to(root)))
    assert offenders == []
