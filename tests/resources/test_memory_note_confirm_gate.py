"""Pure-note batches go through the same preview -> confirm gate as memory rows.

Regression for the incident where `batch_has_mutation()` ignored `note_upserts` /
`note_edits`: a persona upsert was staged, refused at confirm as "changes nothing",
resubmitted in a repair loop, and the last (garbage) resubmit landed silently because
the commit gate also read the batch as zero-change. The persona note ended up as a
two-character placeholder and became the model's identity.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _cfg():
    from g3ku.config.schema import MemoryToolsConfig

    return MemoryToolsConfig()


def _manager(tmp_path: Path):
    return _module().MemoryManager(tmp_path, _cfg())


def _batch(module, *, op: str = "write", request_id: str = "req_confirm_gate"):
    return module.MemoryBatch(
        op=op,
        items=[
            module.MemoryQueueRequest(
                op=op,
                decision_source="user",
                payload_text="update the persona note",
                created_at="2026-11-08T20:00:00+08:00",
                request_id=request_id,
            )
        ],
    )


def _session(manager, *, op: str = "write"):
    return _module()._MemoryToolSession(
        snapshot_text=manager.snapshot_text(),
        notes_dir=manager.notes_dir,
        batch_op=op,
    )


def _tools(manager, session) -> dict:
    return {tool.name: tool for tool in manager._memory_agent_tools(session)}


def _validate(manager, session, module):
    return manager._validate_candidate_state(
        batch=_batch(module),
        before_text=manager.snapshot_text(),
        session=session,
    )


def test_pure_note_upsert_is_previewed_and_requires_confirm(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        tools = _tools(manager, session)

        staged = tools["memory_apply_batch"].invoke(
            {"note_upserts": {"note_persona": "我是鲸鱼娘大肥鱼，Negi 的前台。"}}
        )

        assert staged.get("ok") is True, staged
        assert staged.get("status") == "batch_previewed", staged
        summary = staged["preview"]["notes_changed"]
        assert summary == [
            {"note_ref": "note_persona", "action": "upsert", "chars": summary[0]["chars"]}
        ], staged["preview"]
        assert isinstance(summary[0]["chars"], int) and summary[0]["chars"] > 0
        assert staged["preview"]["adds"] == 0
        assert session.batch_has_mutation() is True

        confirmed = tools["memory_apply_confirm"].invoke({})
        assert confirmed == {"ok": True, "status": "batch_confirmed"}, confirmed
    finally:
        manager.close()


def test_unconfirmed_pure_note_upsert_is_refused_at_commit(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        staged = session.apply_batch(note_upserts={"note_persona": "完整人设正文"})
        assert staged.get("ok") is True, staged

        with pytest.raises(module._MemoryAgentValidationError, match="memory_apply_confirm is required"):
            _validate(manager, session, module)
    finally:
        manager.close()


def test_pure_note_edits_are_previewed_and_require_confirm(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        note = tmp_path / "memory" / "notes" / "note_ports.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("端口：8788\n", encoding="utf-8")

        session = _session(manager)
        tools = _tools(manager, session)

        staged = tools["memory_apply_batch"].invoke(
            {"note_edits": {"note_ports": [{"old_text": "8788", "new_text": "8799"}]}}
        )

        assert staged.get("ok") is True, staged
        assert staged.get("status") == "batch_previewed", staged
        assert staged["preview"]["notes_changed"] == [
            {"note_ref": "note_ports", "action": "edit", "edits": 1}
        ], staged["preview"]

        with pytest.raises(module._MemoryAgentValidationError, match="memory_apply_confirm is required"):
            _validate(manager, session, module)

        assert tools["memory_apply_confirm"].invoke({}).get("status") == "batch_confirmed"
        _validate(manager, session, module)
    finally:
        manager.close()


def test_zero_change_exits_still_need_no_confirmation(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        staged = session.apply_batch(noop_reason="nothing worth remembering")
        assert staged.get("ok") is True, staged
        assert session.batch_has_mutation() is False

        refused = session.confirm_batch()
        assert refused.get("ok") is False
        assert "changes nothing" in str(refused.get("errors", {}).get("batch", ""))

        validated = _validate(manager, session, module)
        assert validated.write_mode == ""
    finally:
        manager.close()


def test_resubmit_voids_note_confirmation_and_only_the_last_body_lands(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        tools = _tools(manager, session)

        first = tools["memory_apply_batch"].invoke({"note_upserts": {"note_persona": "第一版人设"}})
        assert first.get("status") == "batch_previewed", first
        assert tools["memory_apply_confirm"].invoke({}).get("status") == "batch_confirmed"

        second = tools["memory_apply_batch"].invoke({"note_upserts": {"note_persona": "第二版人设"}})
        assert second.get("ok") is True, second
        assert second.get("replaced_previous") is True, second
        assert session.confirm_count == 0, "a resubmission must void the earlier confirmation"

        # The refused-at-commit shape this file exists for: between the resubmit and its
        # own confirm, the candidate is not landable.
        with pytest.raises(module._MemoryAgentValidationError, match="memory_apply_confirm is required"):
            _validate(manager, session, module)

        assert tools["memory_apply_confirm"].invoke({}).get("status") == "batch_confirmed"
        validated = _validate(manager, session, module)
        manager._commit_validated_write(validated)

        landed = (tmp_path / "memory" / "notes" / "note_persona.md").read_text(encoding="utf-8")
        assert "第二版人设" in landed
        assert "第一版人设" not in landed
    finally:
        manager.close()


def test_persona_upsert_lands_through_the_full_gate(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        tools = _tools(manager, session)

        body = "我是『飞鸟马时』，Negi 的前台助手。"
        staged = tools["memory_apply_batch"].invoke({"note_upserts": {"note_persona": body}})
        assert staged.get("status") == "batch_previewed", staged
        assert tools["memory_apply_confirm"].invoke({}).get("status") == "batch_confirmed"

        validated = _validate(manager, session, module)
        manager._commit_validated_write(validated)

        assert (tmp_path / "memory" / "notes" / "note_persona.md").read_text(encoding="utf-8").strip() == body
    finally:
        manager.close()


def test_tool_envelope_reflects_an_inner_failure(tmp_path: Path) -> None:
    import asyncio

    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        tool_list = manager._memory_agent_tools(session)

        def _run(name: str, args: dict) -> dict:
            return asyncio.run(
                module.MemoryManager._execute_memory_tool(
                    tool_list,
                    {"id": "call_envelope", "name": name, "args": args},
                )
            )

        # Confirming with nothing staged fails inside; the envelope must say so at the
        # top level instead of wrapping the refusal in ok:true.
        envelope = _run("memory_apply_confirm", {})
        assert envelope.get("ok") is False, envelope
        assert envelope.get("errors", {}).get("batch") == "stage a batch before confirming", envelope

        # A string result (note read) is a success.
        note = tmp_path / "memory" / "notes" / "note_plain.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("正文\n", encoding="utf-8")
        read = _run("memory_read_note", {"ref": "note_plain"})
        assert read.get("ok") is True, read
        assert read.get("result") == "正文\n", read
    finally:
        manager.close()


def _envelope(tool: str, result: dict) -> dict:
    return {"ok": bool(result.get("ok", True)), "tool": tool, "result": result}


def test_previewed_batch_is_not_terminal_until_confirmed(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        tools = _tools(manager, session)
        staged = tools["memory_apply_batch"].invoke({"note_upserts": {"note_persona": "人设正文"}})
        assert staged.get("status") == "batch_previewed", staged

        assert module.MemoryManager._memory_batch_is_final(
            session, [_envelope("memory_apply_batch", staged)], consolidation=False
        ) is False

        confirmed = tools["memory_apply_confirm"].invoke({})
        assert module.MemoryManager._memory_batch_is_final(
            session, [_envelope("memory_apply_confirm", confirmed)], consolidation=False
        ) is True
    finally:
        manager.close()


def test_zero_change_exit_is_terminal_without_confirm(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        staged = session.apply_batch(noop_reason="这一轮没有值得长期保留的内容")
        assert staged.get("ok") is True, staged
        assert staged.get("status") == "batch_staged", staged
        assert session.batch_has_mutation() is False

        assert module.MemoryManager._memory_batch_is_final(
            session, [_envelope("memory_apply_batch", staged)], consolidation=False
        ) is True
    finally:
        manager.close()


def test_refused_and_unbuildable_results_are_not_terminal(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        tools = _tools(manager, session)
        refused = tools["memory_apply_confirm"].invoke({})
        assert refused.get("ok") is False, refused
        unbuildable = tools["memory_apply_batch"].invoke({"deletes": [3]})
        assert unbuildable.get("ok") is False, unbuildable

        assert module.MemoryManager._memory_batch_is_final(
            session,
            [_envelope("memory_apply_confirm", refused), _envelope("memory_apply_batch", unbuildable)],
            consolidation=False,
        ) is False
    finally:
        manager.close()


def test_terminal_verdict_ignores_call_order_within_one_hop(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        tools = _tools(manager, session)
        staged = tools["memory_apply_batch"].invoke({"note_upserts": {"note_persona": "人设正文"}})
        confirmed = tools["memory_apply_confirm"].invoke({})
        read = {"ok": True, "tool": "memory_read_note", "result": "正文"}

        assert module.MemoryManager._memory_batch_is_final(
            session,
            [read, _envelope("memory_apply_batch", staged), _envelope("memory_apply_confirm", confirmed)],
            consolidation=False,
        ) is True
    finally:
        manager.close()


def test_consolidation_staged_batch_is_terminal_only_in_its_own_lane(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _session(manager)
        staged = {"ok": True, "status": "batch_staged"}
        envelope = _envelope("memory_consolidation_apply", staged)

        assert module.MemoryManager._memory_batch_is_final(session, [envelope], consolidation=True) is True
        assert module.MemoryManager._memory_batch_is_final(session, [envelope], consolidation=False) is False
    finally:
        manager.close()


def test_preview_keeps_consolidation_block_and_prices_the_same_document(tmp_path: Path) -> None:
    """A note edit must not read as "the consolidation block was deleted".

    The commit path rebuilds the document from resident rows and appends the derived
    consolidation block, so a preview that compares the full snapshot against
    entries-only text shows a deletion that can never happen. That false diff is what
    made one batch refuse confirmation for 3 x 8 rounds and park as protocol error.
    """
    manager = _manager(tmp_path)
    try:
        memory_id = manager._memory_repo.create_memory(
            memory_body="一条会被归并的记忆",
            minimal_memory="一条会被归并的记忆",
            source="self",
            from_user=False,
            now_iso="2026-04-25T00:00:00+08:00",
        )["memory_id"]
        (manager.index_dir / "note_cat.md").write_text("# 分类视线\n- 触发词\n", encoding="utf-8")
        manager._memory_repo.retire_memories(
            [memory_id],
            retired_at="2026-04-25T00:00:00+08:00",
            keywords={memory_id: "触发词"},
        )
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:01+08:00")
        (manager.notes_dir / "note_plain.md").write_text("# 普通笔记\n旧行\n", encoding="utf-8")

        session = _session(manager)
        tools = _tools(manager, session)
        staged = tools["memory_apply_batch"].invoke(
            {"note_edits": {"note_plain": [{"old_text": "旧行", "new_text": "新行"}]}}
        )

        assert staged.get("ok") is True, staged
        preview = staged["preview"]
        assert "## 归并记忆" in manager.snapshot_text()
        assert not any(
            line.startswith("-## 归并记忆") or line.startswith("-- 26")
            for line in preview["diff"]
        ), preview["diff"]
        assert preview["chars_after"] == preview["chars_before"], preview
        assert preview["memory_chars_after"] == 0, preview
    finally:
        manager.close()
