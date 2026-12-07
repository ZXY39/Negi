"""节点接入长期记忆：种类门、头部冻结、取数失败降级、角色迁移守卫、复核隔离。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.runtime.context.node_context_selection import NodeContextSelectionResult
from g3ku.runtime.frontdoor.tool_contract import (
    clear_pinned_contract_stores,
    restore_pinned_contract_state,
)
from main.governance.models import ToolRecord
from main.governance.resource_registry import (
    MEMORY_TOOL_NODE_ROLE_WIDENING_META_KEY,
    MainRuntimeResourceRegistry,
)
from main.runtime.continuous_node import CONTINUOUS_METADATA_KEY
from main.runtime.react_loop import NODE_MEMORY_HEAD_HEADING, ReActToolLoop
from main.runtime.turn_overlay import (
    MEMORY_NOTE_READ_TURN_ONLY_OVERLAY,
    MEMORY_NOTE_READ_TURN_ONLY_OVERLAY_WITH_UPDATE_NOTICE,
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


def _node(*, continuous: bool = True, parent: str = "", kind: str = "execution") -> SimpleNamespace:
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


def test_memory_sync_allowed_only_for_continuous_root(tmp_path: Path) -> None:
    service = _service(tmp_path)
    assert service._node_memory_sync_allowed(_node()) is True
    assert service._node_memory_sync_allowed(_node(continuous=False)) is False
    assert service._node_memory_sync_allowed(_node(parent="node:parent")) is False
    assert service._node_memory_sync_allowed(_node(kind="acceptance")) is False


def test_visible_tool_names_keep_memory_tools_for_any_node(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(
        service,
        "list_effective_tool_names",
        lambda **kwargs: ["exec", "memory_update", "memory_note", "submit_final_result"],
    )
    root = service._node_visible_tool_names(node=_node(), actor_role="execution", session_key="web:x")
    child = service._node_visible_tool_names(
        node=_node(continuous=False), actor_role="execution", session_key="web:x"
    )
    assert "memory_update" in root and "memory_note" in root
    # 工具面只按 RBAC：非 continuous 子节点照旧保留两个记忆工具。
    assert "memory_update" in child and "memory_note" in child
    assert "exec" in child


class _NamedTool:
    def __init__(self, name: str) -> None:
        self.name = name


def test_tool_provider_dispatches_memory_tools_for_non_continuous_node() -> None:
    """宣传与派发同一个答案：RBAC 可见的记忆工具在任意节点都拿到实例。"""
    memory_note = _NamedTool("memory_note")
    memory_update = _NamedTool("memory_update")
    service = object.__new__(MainRuntimeService)
    service.store = SimpleNamespace(
        get_task=lambda task_id: SimpleNamespace(task_id=task_id, session_id="web:shared", metadata={}),
    )
    service._resource_manager = SimpleNamespace(
        tool_instances=lambda: {"memory_note": memory_note, "memory_update": memory_update}
    )
    service._builtin_tool_cache = None
    service._node_context_selection_cache = {
        ("task:mem", "node:child"): {
            "selection": NodeContextSelectionResult(selected_tool_names=[], candidate_tool_names=[])
        }
    }
    service.list_effective_tool_names = lambda *, actor_role, session_id: [
        "exec",
        "memory_note",
        "memory_update",
        "submit_final_result",
    ]
    service._actor_role_for_node = lambda node: "execution"
    node = SimpleNamespace(
        task_id="task:mem",
        node_id="node:child",
        node_kind="execution",
        can_spawn_children=False,
        metadata={},
        parent_node_id="node:parent",
    )

    provided = service._tool_provider(node)

    assert provided["memory_note"] is memory_note
    assert provided["memory_update"] is memory_update


def test_snapshot_supplier_returns_empty_for_other_nodes(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task = SimpleNamespace(session_id="web:x")
    assert service._node_memory_snapshot_supplier(task=task, node=_node(continuous=False)) == ""
    assert service._node_memory_snapshot_supplier(task=task, node=_node(parent="node:p")) == ""


def test_group_origin_node_reads_and_notifies_only_the_group_scope(tmp_path: Path, monkeypatch) -> None:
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


def test_node_reads_its_own_task_domain_alongside_the_session_domain(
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


def test_dm_origin_node_reads_and_notifies_its_isolated_scope(tmp_path: Path, monkeypatch) -> None:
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
    assert first == same == "memory-1"
    assert len(calls) == 1

    scope.update({"signature": "dm:dm-a:local=0", "kind": "dm", "includes_local": False})
    changed = loop._node_memory_head_text(
        scope_key="node:t:n",
        supplier=supplier,
        scope_supplier=scope_supplier,
        epoch=1,
        refresh_scope=True,
    )
    assert changed.startswith("memory-2")
    assert "## 记忆域" in changed
    assert "`scope` 参数在本会话作废" in changed
    assert len(calls) == 2


def test_memory_note_turn_only_overlay_requires_first_memory_capable_attempt() -> None:
    loop = _loop()
    kwargs = {
        "attempt": 1,
        "memory_snapshot_supplier": lambda: "260101:一条记忆",
        "provider_tool_names": ["memory_note"],
    }
    overlay = loop._memory_note_turn_only_overlay(**kwargs)
    assert overlay == MEMORY_NOTE_READ_TURN_ONLY_OVERLAY
    notified = loop._memory_note_turn_only_overlay(
        **kwargs,
        messages=[{"role": "user", "content": "[RUNTIME_NOTICE]\n### Long-term memory updates\n- note_a"}],
    )
    assert notified == MEMORY_NOTE_READ_TURN_ONLY_OVERLAY_WITH_UPDATE_NOTICE
    group_notified = loop._memory_note_turn_only_overlay(
        **kwargs,
        messages=[{"role": "user", "content": "[RUNTIME_NOTICE]\n### Group memory updates\n- note_a"}],
    )
    assert group_notified == MEMORY_NOTE_READ_TURN_ONLY_OVERLAY_WITH_UPDATE_NOTICE
    dm_notified = loop._memory_note_turn_only_overlay(
        **kwargs,
        messages=[{"role": "user", "content": "[RUNTIME_NOTICE]\n### Private chat memory updates\n- note_a"}],
    )
    assert dm_notified == MEMORY_NOTE_READ_TURN_ONLY_OVERLAY_WITH_UPDATE_NOTICE

    messages = loop._apply_temporary_system_overlay(
        [{"role": "user", "content": "问题"}],
        overlay_text=overlay,
    )
    assert messages[-1] == {
        "role": "user",
        "content": f"System note for this turn only:\n{MEMORY_NOTE_READ_TURN_ONLY_OVERLAY}",
    }
    assert strip_turn_only_system_note_messages(messages) == [{"role": "user", "content": "问题"}]

    for override in (
        {"attempt": 2},
        {"memory_snapshot_supplier": None},
        {"provider_tool_names": []},
    ):
        assert loop._memory_note_turn_only_overlay(**{**kwargs, **override}) == ""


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


def test_memory_head_restores_from_carrier_without_refetch() -> None:
    loop = _loop()
    restore_pinned_contract_state(
        None,
        session_key="node:t:n",
        text=f"## Runtime Contract (pinned)\n名单\n\n{NODE_MEMORY_HEAD_HEADING}\n260101:恢复正文",
        revision=1,
        skill_ids=[],
        epoch=7,
    )
    calls: list[int] = []

    def supplier():
        calls.append(1)
        return "260101:新正文"

    text = loop._node_memory_head_text(scope_key="node:t:n", supplier=supplier, epoch=7)
    assert text == "260101:恢复正文"
    assert calls == []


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

    def append_operator_action(self, **kwargs) -> dict[str, object]:
        self.actions.append(dict(kwargs))
        return dict(kwargs)


def _registry(store: _FakeStore) -> MainRuntimeResourceRegistry:
    return MainRuntimeResourceRegistry(workspace_root=Path("."), store=store, resource_manager=None)


def test_role_widening_adopts_discovered_roles_for_legacy_ceo_only() -> None:
    store = _FakeStore()
    registry = _registry(store)
    merged = registry._merge_tools(
        existing_tools={"memory_update": _tool("memory_update", ["ceo"])},
        discovered=[_tool("memory_update", ["ceo", "execution"])],
        apply_memory_node_role_widening=True,
    )
    assert merged[0].allowed_roles == ["ceo", "execution"]


def test_role_widening_skips_tools_the_operator_touched() -> None:
    store = _FakeStore(touched={"memory_update"})
    registry = _registry(store)
    merged = registry._merge_tools(
        existing_tools={"memory_update": _tool("memory_update", ["ceo"])},
        discovered=[_tool("memory_update", ["ceo", "execution"])],
        apply_memory_node_role_widening=True,
    )
    assert merged[0].allowed_roles == ["ceo"]


def test_role_widening_never_overrides_a_different_persisted_choice() -> None:
    store = _FakeStore()
    registry = _registry(store)
    merged = registry._merge_tools(
        existing_tools={"memory_update": _tool("memory_update", ["ceo", "inspection"])},
        discovered=[_tool("memory_update", ["ceo", "execution"])],
        apply_memory_node_role_widening=True,
    )
    assert merged[0].allowed_roles == ["ceo", "inspection"]


def test_role_widening_is_flag_gated_and_idempotent() -> None:
    store = _FakeStore()
    registry = _registry(store)
    assert registry._should_widen_memory_tool_node_roles() is True
    without_flag = registry._merge_tools(
        existing_tools={"memory_update": _tool("memory_update", ["ceo"])},
        discovered=[_tool("memory_update", ["ceo", "execution"])],
    )
    assert without_flag[0].allowed_roles == ["ceo"]
    registry._mark_memory_tool_node_roles_widened()
    assert store.meta[MEMORY_TOOL_NODE_ROLE_WIDENING_META_KEY] is True
    assert registry._should_widen_memory_tool_node_roles() is False


def test_widening_report_leaves_an_audit_trail_outside_the_operator_category() -> None:
    store = _FakeStore()
    registry = _registry(store)
    registry._report_memory_tool_node_role_widening(
        existing_tools={"memory_update": _tool("memory_update", ["ceo"])},
        merged=[_tool("memory_update", ["ceo", "execution"])],
    )
    assert len(store.actions) == 1
    # 迁移自己的留痕不许被读成"操作员改过策略"，否则下一次守卫会误判。
    assert store.actions[0]["category"] == "tool_migration"
    assert store.has_tool_policy_operator_action("memory_update") is False


def test_node_lane_has_no_review_window_entrypoint() -> None:
    """节点结构上不可能产生复核队列行：取数口只主动提交，不接复核窗口。"""
    root = Path(__file__).resolve().parents[2]
    offenders: list[str] = []
    for path in (root / "main").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "record_turn_for_review" in text or "flush_review_window" in text:
            offenders.append(str(path.relative_to(root)))
    assert offenders == []
