"""记忆批次改稿通道：预览可以重交，最后一版才算数。

实盘形状：模型把行号数错（19 而不是 18），自己从 diff 里看出误覆盖后重交修正批次，运行时却把
第二次提交判成 "must call memory_apply_batch exactly once"，预览直接 unbuildable，确认也救不
回来，整批按 protocol/rejected 停车。改稿是合法动作：闸门只该管「落地前必须确认」，不该管
「一辈子只能交一次」。
"""
from __future__ import annotations

import importlib
import re
from datetime import date
from pathlib import Path

import pytest


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _cfg():
    schema = importlib.import_module("g3ku.config.schema")
    cfg = schema.MemoryToolsConfig()
    cfg.document.document_max_chars = 20000
    cfg.document.summary_max_chars = 300
    cfg.queue.max_wait_seconds = 0
    return cfg


def _manager(tmp_path: Path):
    return _module().MemoryManager(tmp_path, _cfg())


def _add(manager, *, body: str, minimal: str) -> str:
    row = manager._memory_repo.create_memory(
        memory_body=body,
        minimal_memory=minimal,
        source="self",
        from_user=False,
        now_iso="2026-04-25T00:00:00+08:00",
    )
    return str(row["memory_id"])


def _paint(manager) -> None:
    manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:30+08:00")


def _session(manager, *, op: str = "write"):
    mod = _module()
    return mod._MemoryToolSession(
        snapshot_text=manager.snapshot_text(),
        notes_dir=manager.notes_dir,
        index_dir=manager.index_dir,
        batch_op=op,
    )


def _batch(manager):
    mod = _module()
    return mod.MemoryBatch(
        op="write",
        items=[
            mod.MemoryQueueRequest(
                op="write",
                decision_source="user",
                payload_text="改掉对应那条记忆",
                created_at="2026-04-25T00:00:32+08:00",
                request_id="write_1",
            )
        ],
    )


def _tools(manager, session):
    return {tool.name: tool for tool in manager._memory_agent_tools(session)}


def test_resubmitting_replaces_the_preview_and_lands_the_last_batch(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="第一条旧正文", minimal="旧->一")
        _add(manager, body="第二条旧正文", minimal="旧->二")
        _paint(manager)
        original = manager.snapshot_text().splitlines()
        assert len(original) == 2
        session = _session(manager)
        tools = _tools(manager, session)

        first = tools["memory_apply_batch"].invoke(
            {"rewrites": [{"line": 1, "content": "被覆盖的甲版正文", "minimal_memory": "甲->版"}]}
        )
        assert first["ok"] is True
        assert first["status"] == "batch_previewed"
        assert first["replaced_previous"] is False
        assert first["preview"]["status"] == "built"

        second = tools["memory_apply_batch"].invoke(
            {"rewrites": [{"line": 2, "content": "最终落地的乙版正文", "minimal_memory": "乙->版"}]}
        )
        assert second["ok"] is True, second
        assert second["status"] == "batch_previewed"
        assert second["replaced_previous"] is True
        assert second["preview"]["status"] == "built", second
        assert "no memory_apply_confirm needed" in second["next_step"], second["next_step"]

        confirmed = tools["memory_apply_confirm"].invoke({})
        assert confirmed["status"] == "batch_confirmed"

        validated = manager._validate_candidate_state(
            batch=_batch(manager),
            before_text=manager.snapshot_text(),
            session=session,
        )
        document = validated.document_text
        assert "最终落地的乙版正文" in document
        assert "被覆盖的甲版正文" not in document, "重交后落地的只能是最后一版"
        assert original[0] in document, "第 1 行没被这一版改，必须原样留着"
        assert original[1] not in document, "第 2 行才是这一版改的那条"
    finally:
        manager.close()


def test_resubmitting_voids_the_confirmation_given_to_the_previous_preview(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="旧正文一", minimal="旧->一")
        _add(manager, body="旧正文二", minimal="旧->二")
        _paint(manager)
        session = _session(manager)
        tools = _tools(manager, session)

        tools["memory_apply_batch"].invoke(
            {
                "deletes": [
                    {
                        "line": 1,
                        "reason": "与第 2 行讲同一件事",
                        "authority_basis": "duplicate",
                        "scope_match": True,
                        "replacement_line": 2,
                        "evidence": "两行同 scope 同触发",
                    }
                ]
            }
        )
        assert tools["memory_apply_confirm"].invoke({})["status"] == "batch_confirmed"

        tools["memory_apply_batch"].invoke(
            {
                "deletes": [
                    {
                        "line": 2,
                        "reason": "与第 1 行讲同一件事",
                        "authority_basis": "duplicate",
                        "scope_match": True,
                        "replacement_line": 1,
                        "evidence": "两行同 scope 同触发",
                    }
                ]
            }
        )
        assert session.confirm_count == 0, "重交之后旧确认必须作废，否则没读过的批次会直接落地"

        mod = _module()
        with pytest.raises(mod._MemoryAgentValidationError, match="memory_apply_confirm is required"):
            manager._validate_candidate_state(
                batch=_batch(manager),
                before_text=manager.snapshot_text(),
                session=session,
            )
    finally:
        manager.close()


def test_adds_and_rewrites_land_without_confirm(tmp_path: Path) -> None:
    """纯新增与改写提交即落地：漏调 confirm 不再让整批重跑。"""
    manager = _manager(tmp_path)
    try:
        _add(manager, body="旧正文一", minimal="旧->一")
        _paint(manager)
        session = _session(manager)
        tools = _tools(manager, session)

        staged = tools["memory_apply_batch"].invoke(
            {
                "rewrites": [{"line": 1, "content": "新正文一", "minimal_memory": "新->一"}],
                "adds": [
                    {
                        "content": "新增正文内容一二",
                        "minimal_memory": "新增->正文",
                        "decision_source": "self",
                    }
                ],
            }
        )
        assert staged["ok"] is True, staged
        assert session.confirm_count == 0
        assert session.batch_needs_confirm() is False

        validated = manager._validate_candidate_state(
            batch=_batch(manager),
            before_text=manager.snapshot_text(),
            session=session,
        )
        assert validated is not None
    finally:
        manager.close()


def test_deletes_still_need_confirm(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="旧正文一", minimal="旧->一")
        _add(manager, body="旧正文二", minimal="旧->二")
        _paint(manager)
        session = _session(manager)
        tools = _tools(manager, session)

        staged = tools["memory_apply_batch"].invoke(
            {
                "deletes": [
                    {
                        "line": 2,
                        "reason": "与第 1 行讲同一件事",
                        "authority_basis": "duplicate",
                        "scope_match": True,
                        "replacement_line": 1,
                        "evidence": "两行同 scope 同触发",
                    }
                ]
            }
        )
        assert staged["ok"] is True, staged
        assert session.batch_needs_confirm() is True

        mod = _module()
        with pytest.raises(mod._MemoryAgentValidationError, match="memory_apply_confirm is required"):
            manager._validate_candidate_state(
                batch=_batch(manager),
                before_text=manager.snapshot_text(),
                session=session,
            )
    finally:
        manager.close()


def test_staged_adds_and_rewrites_are_already_terminal(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="旧正文一", minimal="旧->一")
        _paint(manager)
        session = _session(manager)
        tools = _tools(manager, session)

        staged = tools["memory_apply_batch"].invoke(
            {"rewrites": [{"line": 1, "content": "新正文一", "minimal_memory": "新->一"}]}
        )
        assert staged["ok"] is True, staged

        mod = _module()
        envelope = {"ok": True, "tool": "memory_apply_batch", "result": staged}
        assert mod.MemoryManager._memory_batch_is_final(session, [envelope], consolidation=False) is True
    finally:
        manager.close()


def test_delete_reason_pairing_is_a_warning_not_a_refusal(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="旧正文一", minimal="旧->一")
        _add(manager, body="旧正文二", minimal="旧->二")
        _paint(manager)
        session = _session(manager)

        staged = session.apply_batch(deletes=[2])
        assert staged.get("ok") is True, staged
        warnings = [str(item) for item in list(staged.get("warnings") or [])]
        assert any("delete reason" in item for item in warnings), staged
    finally:
        manager.close()


def test_a_batch_that_does_not_build_is_not_staged(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="只有一条", minimal="一->一")
        _paint(manager)
        session = _session(manager)
        tools = _tools(manager, session)

        rejected = tools["memory_apply_batch"].invoke(
            {"rewrites": [{"line": 9, "content": "越界正文", "minimal_memory": "越界->x"}]}
        )
        assert rejected["ok"] is False
        assert "outside the memory block" in rejected["errors"]["batch"]
        assert rejected["preview"]["status"] == "unbuildable"
        assert "call memory_apply_batch again" in rejected["next_step"]
        assert session.applied_batch is None, "建不起来的批次不能留在暂存位，否则确认会重试一个已知失败的载荷"

        confirmed = tools["memory_apply_confirm"].invoke({})
        assert confirmed["ok"] is False
        assert "stage a batch before confirming" in confirmed["errors"]["batch"]
    finally:
        manager.close()


def test_prompt_numbers_resident_lines_and_leaves_the_keyword_block_out(tmp_path: Path) -> None:
    markdown = importlib.import_module("g3ku.agent.markdown_memory")
    manager = _manager(tmp_path)
    try:
        _add(manager, body="第一条", minimal="一->条")
        _add(manager, body="第二条", minimal="二->条")
        _paint(manager)
        snapshot = manager.snapshot_text() + "\n" + markdown.render_consolidation_block(
            [("261018", "归并关键词样例")]
        )
        prompt = manager._memory_agent_user_prompt(
            batch=_batch(manager),
            snapshot_text=snapshot,
            repair_reason="",
        )

        assert "1 " in prompt and "memory_body: 第一条" in prompt
        assert "2 " in prompt and "memory_body: 第二条" in prompt
        # 行卡只列常驻行：派生关键词表不是这份提示的编号面，也不该混进行卡里被当成可改的行。
        assert "## 归并记忆" not in prompt
        assert "归并关键词样例" not in prompt
        assert not re.search(r"^\d+\s+归并关键词样例", prompt, re.MULTILINE)
    finally:
        manager.close()


def test_content_that_copies_the_rendered_prefix_is_cleaned(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="旧正文", minimal="旧->一")
        _paint(manager)
        session = _session(manager)
        tools = _tools(manager, session)
        # 落地那行的日期前缀由运行时按 row.updated_at 现算，所以期望值跟着当天走；
        # 提交体里那份 261018 是「模型抄了渲染前缀」的样本，它必须被摘掉再重钉。
        stamped = date.today().strftime("%y%m%d")

        staged = tools["memory_apply_batch"].invoke(
            {"rewrites": [{"line": 1, "content": "1| 261018:改好之后的正文内容", "minimal_memory": "改->好"}]}
        )
        assert staged["preview"]["status"] == "built", staged
        tools["memory_apply_confirm"].invoke({})

        validated = manager._validate_candidate_state(
            batch=_batch(manager),
            before_text=manager.snapshot_text(),
            session=session,
        )
        document = validated.document_text
        assert f"{stamped}:改好之后的正文内容" in document
        assert "261018:改好之后的正文内容" not in document
        assert not re.search(r"\d{6}:\d{6}:", document), document
        assert "1|" not in document
    finally:
        manager.close()


def test_scope_match_false_drops_only_that_delete(tmp_path: Path) -> None:
    """判不同 scope 的那条 delete 只丢自己，同组其它变更照常落地。"""
    manager = _manager(tmp_path)
    try:
        _add(manager, body="旧正文一", minimal="旧->一")
        _add(manager, body="旧正文二", minimal="旧->二")
        _add(manager, body="旧正文三", minimal="旧->三")
        _paint(manager)
        session = _session(manager)

        staged = session.apply_batch(
            deletes=[
                {
                    "line": 2,
                    "reason": "与第 1 行讲同一件事",
                    "authority_basis": "duplicate",
                    "scope_match": True,
                    "replacement_line": 1,
                    "evidence": "同 scope 同触发",
                },
                {
                    "line": 3,
                    "reason": "与第 1 行不是同一作用域",
                    "authority_basis": "duplicate",
                    "scope_match": False,
                    "replacement_line": 1,
                    "evidence": "触发条件不同",
                },
            ]
        )
        assert staged.get("ok") is True, staged
        warnings = [str(item) for item in list(staged.get("warnings") or [])]
        assert any("line 3 dropped: scope_match=false" in item for item in warnings), warnings
        assert list(session.applied_batch.get("deletes") or []) == [2]
    finally:
        manager.close()


def test_a_line_may_not_be_both_deleted_and_rewritten(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="旧正文一", minimal="旧->一")
        _add(manager, body="旧正文二", minimal="旧->二")
        _paint(manager)
        session = _session(manager)

        staged = session.apply_batch(
            deletes=[
                {
                    "line": 2,
                    "reason": "与第 1 行讲同一件事",
                    "authority_basis": "duplicate",
                    "scope_match": True,
                    "replacement_line": 1,
                    "evidence": "同 scope 同触发",
                }
            ],
            rewrites=[{"line": 2, "content": "只删被取代那一句后的正文"}],
        )
        assert staged.get("ok") is False, staged
        assert "both deleted and rewritten" in str(staged.get("errors", {}).get("batch", ""))
    finally:
        manager.close()


def test_an_add_that_overlaps_a_resident_row_needs_confirm(tmp_path: Path) -> None:
    """近似行提示只提示不拦截，但这类批次要确认一次，模型还能改成 rewrites。"""
    manager = _manager(tmp_path)
    try:
        _add(manager, body="当命令里出现路径时执行前先核该路径真存在", minimal="路径->先核存在")
        _paint(manager)
        session = _session(manager)
        tools = _tools(manager, session)

        staged = tools["memory_apply_batch"].invoke(
            {
                "adds": [
                    {
                        "content": "当命令里出现路径时，执行前先核该路径真存在",
                        "minimal_memory": "路径->先核存在",
                        "decision_source": "self",
                    }
                ]
            }
        )
        assert staged["ok"] is True, staged
        warnings = [str(item) for item in list(staged.get("warnings") or [])]
        assert any("相似度" in item and "第 1 行" in item for item in warnings), warnings
        assert session.batch_needs_confirm() is True
        assert "overlap existing ones" in str(staged.get("next_step") or "")

        mod = _module()
        with pytest.raises(mod._MemoryAgentValidationError, match="memory_apply_confirm is required"):
            manager._validate_candidate_state(
                batch=_batch(manager),
                before_text=manager.snapshot_text(),
                session=session,
            )
        assert tools["memory_apply_confirm"].invoke({})["status"] == "batch_confirmed"
    finally:
        manager.close()


def test_an_unrelated_add_still_lands_without_confirm(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="当命令里出现路径时执行前先核该路径真存在", minimal="路径->先核存在")
        _paint(manager)
        session = _session(manager)

        staged = session.apply_batch(
            adds=[
                {
                    "content": "评论监听巡检台账的行型清单冻结，加行型要报备",
                    "minimal_memory": "台账行型->冻结",
                    "decision_source": "self",
                }
            ]
        )
        assert staged.get("ok") is True, staged
        assert not [item for item in list(staged.get("warnings") or []) if "相似度" in str(item)]
        assert session.batch_needs_confirm() is False
    finally:
        manager.close()


def _session_with_ownership(manager):
    mod = _module()
    return mod._MemoryToolSession(
        snapshot_text=manager.snapshot_text(),
        notes_dir=manager.notes_dir,
        index_dir=manager.index_dir,
        batch_op="write",
        owned_note_refs_fn=lambda: set(manager._memory_repo.owned_note_refs()),
    )


def test_orphan_note_delete_lands_and_reaps_the_file(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="有归属的正文", minimal="有->归属")
        _paint(manager)
        orphan = manager.notes_dir / "note_orphan.md"
        orphan.write_text("# 孤儿\n正文\n", encoding="utf-8")
        session = _session_with_ownership(manager)
        tools = _tools(manager, session)

        staged = tools["memory_apply_batch"].invoke({"note_deletes": ["note_orphan"]})
        assert staged["ok"] is True, staged
        assert session.batch_needs_confirm() is True
        assert tools["memory_apply_confirm"].invoke({})["status"] == "batch_confirmed"

        validated = manager._validate_candidate_state(
            batch=_batch(manager),
            before_text=manager.snapshot_text(),
            session=session,
        )
        assert validated.note_deletes == ["note_orphan"]
        manager._commit_validated_write(validated)
        assert not orphan.exists()
    finally:
        manager.close()


def test_note_delete_refuses_a_note_that_still_has_owners(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        manager._memory_repo.create_memory(
            memory_body="拥有 note 的正文",
            minimal_memory="拥有->note",
            source="self",
            from_user=False,
            note_ref="note_owned",
            now_iso="2026-04-25T00:00:00+08:00",
        )
        _paint(manager)
        (manager.notes_dir / "note_owned.md").write_text("# 有主\n正文\n", encoding="utf-8")
        mod = _module()
        session = mod._MemoryToolSession(
            snapshot_text=manager.snapshot_text(),
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
            batch_op="write",
            owned_note_refs_fn=lambda: set(manager._memory_repo.owned_note_refs()),
        )

        staged = session.apply_batch(note_deletes=["note_owned"])
        assert staged.get("ok") is False, staged
        assert "still has rows pointing at it" in str(staged.get("errors", {}).get("note_deletes[0]", ""))
        assert (manager.notes_dir / "note_owned.md").exists()
    finally:
        manager.close()


def test_note_delete_needs_the_ownership_lookup(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="一条正文", minimal="一->条")
        _paint(manager)
        (manager.notes_dir / "note_orphan.md").write_text("# 孤儿\n正文\n", encoding="utf-8")
        session = _session(manager)

        staged = session.apply_batch(note_deletes=["note_orphan"])
        assert staged.get("ok") is False, staged
        assert "ownership lookup" in str(staged.get("errors", {}).get("note_deletes", ""))
        assert (manager.notes_dir / "note_orphan.md").exists()
    finally:
        manager.close()


def test_note_delete_refuses_the_persona_note(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="一条正文", minimal="一->条")
        _paint(manager)
        (manager.notes_dir / "note_persona.md").write_text("人设\n", encoding="utf-8")
        session = _session_with_ownership(manager)

        staged = session.apply_batch(note_deletes=["note_persona"])
        assert staged.get("ok") is False, staged
        assert "persona note cannot be deleted" in str(staged.get("errors", {}).get("note_deletes[0]", ""))
    finally:
        manager.close()
