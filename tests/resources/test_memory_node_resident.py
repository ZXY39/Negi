from __future__ import annotations

from types import SimpleNamespace

from main.service.runtime_service import MainRuntimeService


def _service(*, visible_names: list[str]) -> MainRuntimeService:
    service = object.__new__(MainRuntimeService)
    service._actor_role_for_node = lambda node: "execution"
    service.list_effective_tool_names = lambda *, actor_role, session_id: list(visible_names)
    return service


def _callable_names(service: MainRuntimeService, node: SimpleNamespace) -> list[str]:
    visible = service._node_visible_tool_names(
        node=node, actor_role="execution", session_key="web:x"
    )
    return service._callable_tool_names_for_node(
        task=SimpleNamespace(session_id="web:x"),
        node=node,
        visible_tool_names=visible,
        request_messages=[],
    )


def test_memory_note_is_callable_without_a_contract_block_on_a_node() -> None:
    service = _service(visible_names=["exec", "memory_note", "memory_update"])
    root = SimpleNamespace(node_kind="execution", can_spawn_children=True, parent_node_id="")

    callable_names = _callable_names(service, root)

    assert "memory_note" in callable_names
    assert "memory_update" in callable_names


def test_memory_update_stays_root_only_in_the_node_callable_set() -> None:
    service = _service(visible_names=["exec", "memory_note", "memory_update"])
    child = SimpleNamespace(node_kind="execution", can_spawn_children=False, parent_node_id="node:p")

    callable_names = _callable_names(service, child)

    assert "memory_note" in callable_names
    assert "memory_update" not in callable_names


def _provider_declared_names(service: MainRuntimeService, node: SimpleNamespace) -> list[str]:
    service.store = SimpleNamespace(
        get_task=lambda task_id: SimpleNamespace(task_id=task_id, session_id="web:x", metadata={}),
        get_node=lambda node_id: node,
    )
    service._resource_manager = SimpleNamespace(tool_instances=lambda: {})
    service._node_context_selection_cache = {}
    service.execution_visible_tool_lightweight_items = lambda **kwargs: []
    payload = service._select_model_visible_tool_schema_payload(
        task_id="task:mem",
        node_id="node:root",
        node_kind="execution",
        visible_tools={},
        runtime_context={"tool_contract_presence": {}},
    )
    return list(payload.get("provider_tool_names") or [])


def test_memory_update_stays_root_only_in_the_provider_declaration() -> None:
    service = _service(visible_names=["exec", "memory_note", "memory_update"])
    root = SimpleNamespace(node_kind="execution", can_spawn_children=True, parent_node_id="")
    child = SimpleNamespace(node_kind="execution", can_spawn_children=False, parent_node_id="node:p")

    root_names = _provider_declared_names(service, root)
    child_service = _service(visible_names=["exec", "memory_note", "memory_update"])
    child_names = _provider_declared_names(child_service, child)

    assert "memory_update" in root_names
    assert "memory_note" in root_names
    assert "memory_update" not in child_names
    assert "memory_note" in child_names
