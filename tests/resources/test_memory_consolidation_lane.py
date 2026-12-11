from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _cfg(*, trigger: int = 16000, target: int = 13000, document_max: int = 20000):
    schema = importlib.import_module("g3ku.config.schema")
    cfg = schema.MemoryToolsConfig()
    cfg.document.compress_trigger_chars = trigger
    cfg.document.compress_target_chars = target
    cfg.document.document_max_chars = document_max
    return cfg


def _manager(tmp_path: Path, **cfg_kwargs):
    return _module().MemoryManager(tmp_path, _cfg(**cfg_kwargs))


def _add(
    manager,
    *,
    body: str,
    minimal: str,
    source: str = "self",
    from_user: bool = False,
    note_ref: str = "",
    now_iso: str = "2026-04-25T00:00:00+08:00",
) -> str:
    row = manager._memory_repo.create_memory(
        memory_body=body,
        minimal_memory=minimal,
        source=source,
        from_user=from_user,
        now_iso=now_iso,
        note_ref=note_ref,
    )
    return str(row["memory_id"])


def _candidate_line(manager, memory_id: str, *, trigger: int = 16000, target: int = 1) -> int:
    """Which candidate number this memory holds in the payload the consolidator was handed.

    Only a row the compress lane already downgraded is ever offered for retirement, so the
    helper puts the row into that state first - asking for a candidate number of a row that
    was never downgraded has no answer.
    """

    manager._memory_repo.mark_compressed(str(memory_id))
    _, picked = manager._build_consolidation_payload(trigger=trigger, target=target)
    return picked.index(str(memory_id)) + 1


def _retire(manager, memory_ids: list[str], category: str) -> None:
    manager._memory_repo.mark_consolidated(memory_ids, category_ref=category)


def _write_category(manager, category: str, body: str) -> None:
    path = manager.index_dir / f"{category}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _markdown_memory():
    return importlib.import_module("g3ku.agent.markdown_memory")


def test_retiring_writes_the_column_and_never_the_delete_button(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    markdown_memory = _markdown_memory()
    try:
        memory_id = _add(manager, body="反代端口改成 8799 之后要重启 nginx", minimal="反代->端口")
        _write_category(manager, "note_local_env", "本机运行环境\n\n## 反代\n端口 8799，改完重启 nginx。\n")

        manager._commit_validated_write(
            module._MemoryValidatedWrite(
                document_text="",
                note_writes={},
                note_refs_written=[],
                memory_chars_after=0,
                document_preview="",
                is_consolidation=True,
                consolidation_writes=[
                    {"note_ref": "note_local_env", "body": "本机运行环境\n\n## 反代\n端口 8799，改完重启 nginx。\n", "edits": []}
                ],
                retirements=[{"memory_id": memory_id, "note_ref": "note_local_env"}],
            )
        )

        rows = {row["memory_id"]: row for row in manager._memory_repo.list_memories()}
        assert memory_id in rows, "retiring must not delete the row"
        assert rows[memory_id]["consolidated_into"] == "note_local_env"
        assert rows[memory_id]["memory_body"] == "反代端口改成 8799 之后要重启 nginx"

        document = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
        entries_text, block_text = markdown_memory.split_consolidation_block(document)
        assert "反代端口改成" not in entries_text
        assert block_text.startswith(markdown_memory.CONSOLIDATION_HEADING)
        assert "本机运行环境" in block_text
        assert f"(note: {markdown_memory.note_handle('note_local_env', category=True)})" in block_text
        assert "note_local_env" not in block_text, "the resident line shows the handle, not the name"
    finally:
        manager.close()


def test_the_reminder_line_only_appears_when_the_block_has_rows(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    markdown_memory = _markdown_memory()
    try:
        _add(manager, body="普通一条记忆", minimal="普通->一条")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:02+08:00")
        document = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
        assert markdown_memory.CONSOLIDATION_HEADING not in document

        memory_id = _add(manager, body="第二条要退场的记忆", minimal="第二条->退场")
        _write_category(manager, "note_tools", "工具技巧\n\n## curl\n带中文的 body 要落文件。\n")
        _retire(manager, [memory_id], "note_tools")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:03+08:00")

        document = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
        assert markdown_memory.CONSOLIDATION_REMINDER in document
    finally:
        manager.close()


def test_a_category_emptied_out_later_loses_its_index_line(tmp_path: Path) -> None:
    """Index rows are derived from the column, not enumerated from the directory: an empty
    category must stop occupying the resident block by itself."""
    manager = _manager(tmp_path)
    markdown_memory = _markdown_memory()
    try:
        memory_id = _add(manager, body="要退场的记忆", minimal="退场->记忆")
        _write_category(manager, "note_ops", "运维\n\n## 端口\n18790\n")
        _retire(manager, [memory_id], "note_ops")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:04+08:00")
        assert "运维" in (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")

        manager._memory_repo.apply_mutation(
            adds=None,
            rewrites=None,
            deletes=[memory_id],
            inspired_memory_ids=None,
            now_iso="2026-04-25T00:00:05+08:00",
        )
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:05+08:00")

        document = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
        assert "运维" not in document
        assert markdown_memory.CONSOLIDATION_HEADING not in document
    finally:
        manager.close()


def test_a_broken_category_link_drops_the_line_and_is_reported(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="指向不存在分类的记忆", minimal="断链->记忆")
        _retire(manager, [memory_id], "note_gone")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:06+08:00")

        assert "note_gone" not in (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")

        report = manager.doctor_report(now_iso="2026-04-25T00:00:07+08:00")
        assert report["broken_category_links"] == ["note_gone"]
        assert report["ok"] is False
        assert report["consolidated_categories"] == 0
    finally:
        manager.close()


def test_the_admin_browser_lists_every_class_with_its_count(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        # 分类按行首次出现排序，行的读序是 (created_at, memory_id)：时间必须给开，
        # 同一时间戳下 memory_id 是随机串，顺序就成了跑一次变一次。
        first = _add(
            manager,
            body="反代端口改成 8799 之后要重启 nginx",
            minimal="本机环境->端口",
            now_iso="2026-04-25T00:00:01+08:00",
        )
        second = _add(
            manager,
            body="网页端口固定 18790，占用时不许自动换",
            minimal="本机环境->网页端口",
            now_iso="2026-04-25T00:00:02+08:00",
        )
        _write_category(
            manager,
            "note_local_env",
            "要改本机端口或重启反代时打开\n\n## 反代端口\n8799\n",
        )
        _retire(manager, [first, second], "note_local_env")
        broken = _add(
            manager,
            body="指向不存在分类的记忆",
            minimal="断链->记忆",
            now_iso="2026-04-25T00:00:03+08:00",
        )
        _retire(manager, [broken], "note_gone")

        items = manager.list_consolidation_categories()
        assert [str(item["note_ref"]) for item in items] == ["note_local_env", "note_gone"]
        assert items[0]["scope_line"] == "要改本机端口或重启反代时打开"
        assert items[0]["entry_count"] == 2
        assert items[0]["unusable"] is False
        assert items[0]["handle"] == _markdown_memory().note_handle("note_local_env", category=True)
        # 常驻行不渲染的断链分类，浏览面仍要列出来：否则操作员看到的是"少了一类"而不是"链断了"。
        assert items[1]["unusable"] is True
        assert items[1]["scope_line"] == ""
        assert items[1]["entry_count"] == 1

        rows, broken_refs = manager._consolidation_categories()
        assert [ref for _line, ref in rows] == ["note_local_env"]
        assert broken_refs == ["note_gone"]
    finally:
        manager.close()


def test_the_consolidation_block_is_excluded_from_both_counting_judgements(tmp_path: Path) -> None:
    """Permanent bytes must not feed a trigger that measures retireable bytes: with the
    block counted, every later commit would queue another consolidation forever. The cap
    is excluded for the same reason, so a wide merge area can always be written."""
    module = _module()
    manager = _manager(tmp_path, trigger=120, target=100, document_max=60)
    try:
        keep = _add(manager, body="K" * 20, minimal="保留->短")
        retire = _add(manager, body="R" * 20, minimal="退场->短")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:08+08:00")

        manager._commit_validated_write(
            module._MemoryValidatedWrite(
                document_text="",
                note_writes={},
                note_refs_written=["note_big"],
                memory_chars_after=0,
                document_preview="",
                is_consolidation=True,
                consolidation_writes=[{"note_ref": "note_big", "body": "大类\n\n" + "S" * 3000 + "\n", "edits": []}],
                retirements=[{"memory_id": retire, "note_ref": "note_big"}],
            )
        )

        markdown_memory = _markdown_memory()
        document = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
        assert markdown_memory.CONSOLIDATION_HEADING in document
        assert f"- 大类 (note: {markdown_memory.note_handle('note_big', category=True)})" in document
        assert "(note: note_big)" not in document
        assert "S" * 3000 not in document, "only the index line is resident; the body loads on demand"
        assert len(document) > 60, "the document exceeds document_max and still landed"
        assert manager._resident_memory_chars() <= 120

        result = manager._compress_memory_snapshot_if_needed(now_iso="2026-04-25T00:00:09+08:00")
        assert result["consolidation_requested"] is False
        assert [row.op for row in manager._read_queue_requests()] == []
        assert keep in {row["memory_id"] for row in manager._memory_repo.list_memories()}
    finally:
        manager.close()


def test_consolidation_staging_refuses_both_directions_of_orphaned_work(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="要退场的记忆", minimal="退场->记忆")

        retired_without_home = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        result = retired_without_home.apply_batch(
            retirements=[{"line": _candidate_line(manager, memory_id), "note_ref": "note_nowhere"}]
        )
        assert result["ok"] is False
        assert "note_nowhere" in json.dumps(result["errors"], ensure_ascii=False)

        written_without_retirement = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        result = written_without_retirement.apply_batch(
            note_writes=[{"note_ref": "note_empty_category", "body": "空分类\n"}]
        )
        assert result["ok"] is False
        assert "note_empty_category" in json.dumps(result["errors"], ensure_ascii=False)

        noop = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        assert noop.apply_batch(no_consolidation_reason="交来的三条都不属于任何分类")["ok"] is True
        mixed = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        assert mixed.apply_batch(
            note_writes=[{"note_ref": "note_x", "body": "x\n"}],
            retirements=[{"line": _candidate_line(manager, memory_id), "note_ref": "note_x"}],
            no_consolidation_reason="同时又说没有",
        )["ok"] is False

        unknown = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        unknown.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_x",
                    "body": "x\n新增一行\n",
                    "new_entries": [{"text": "新增一行", "source_lines": [2]}],
                }
            ],
            retirements=[{"line": 2, "note_ref": "note_x"}],
        )
        with pytest.raises(module._MemoryAgentValidationError, match=r"line 2 is outside the candidate list"):
            manager._build_consolidation_write_from_apply_batch(
                batch=module.MemoryBatch(
                    op="consolidate",
                    items=[
                        module.MemoryQueueRequest(
                            op="consolidate",
                            decision_source="self",
                            payload_text="## 待归并记忆\n1) 要退场的记忆\n",
                            created_at="2026-04-25T00:00:30+08:00",
                            request_id="consolidate_1",
                            consolidation_memory_ids=[memory_id],
                        )
                    ],
                ),
                session=unknown,
            )
    finally:
        manager.close()


def test_category_notes_are_reachable_from_the_ceo_reader_and_the_ordinary_agent(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        _write_category(manager, "note_resume", "简历类\n\n## 排版\n一页 A4。\n")

        assert "一页 A4" in manager.load_note("note_resume")

        session = module._MemoryToolSession(
            snapshot_text=manager.snapshot_text(),
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
            batch_op="write",
        )
        assert "一页 A4" in session.read_note("note_resume")

        prompt = manager._memory_agent_user_prompt(
            batch=module.MemoryBatch(op="write", items=[]),
            snapshot_text=manager.snapshot_text(),
            repair_reason="",
        )
        assert "note_resume" in prompt
    finally:
        manager.close()


def test_an_ordinary_note_owned_by_a_retired_memory_survives_the_sweep(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(
            manager,
            body="细节写在 note 里的一条记忆",
            minimal="细节->见正文",
            note_ref="note_deep",
        )
        note_path = manager.notes_dir / "note_deep.md"
        note_path.write_text("细节正文\n", encoding="utf-8")
        manager._memory_repo.apply_mutation(
            adds=[],
            rewrites=[],
            deletes=[],
            inspired_memory_ids=None,
            now_iso="2026-04-25T00:00:10+08:00",
        )
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:11+08:00")

        _write_category(manager, "note_tools", "工具技巧\n\n## 备注\n略\n")
        _retire(manager, [memory_id], "note_tools")

        records = manager._cleanup_orphan_notes_locked()

        assert all(record["removed"] != "true" for record in records)
        assert note_path.exists()
    finally:
        manager.close()


def test_the_injected_snapshot_carries_the_block_verbatim(tmp_path: Path) -> None:
    """The painted mirror is what the reader gets, byte for byte: nothing is re-rendered on
    the way in, and nothing may re-read `memory/index` while injecting."""
    builder_module = importlib.import_module("g3ku.runtime.frontdoor.message_builder")
    markdown_memory = _markdown_memory()

    entries = (
        "260417:用户偏好：回复先给结论 (note: n12345)\n"
        f"\n{markdown_memory.CONSOLIDATION_HEADING}\n{markdown_memory.CONSOLIDATION_REMINDER}\n"
        "- 工具技巧 (note: c54321)\n"
    )

    message = builder_module.CeoMessageBuilder._memory_snapshot_stable_message(entries)

    content = str(message["content"])
    assert content.startswith("## 长期记忆")
    assert "260417:用户偏好：回复先给结论 (note: n12345)" in content
    assert markdown_memory.CONSOLIDATION_REMINDER in content
    assert "- 工具技巧 (note: c54321)" in content


def test_a_consolidation_that_retires_nothing_leaves_the_store_alone(tmp_path: Path) -> None:
    """A declined consolidation is not a licence for the machine to degrade rows.

    The compress lane already ran before this consolidation was queued, so "nothing retired"
    means the pool is spent and the model says these rows have no category. Degrading them
    here would be the machine overriding a decision a model just made - the noop stands, the
    batch is parked, and `_noop_consolidation_blocks` keeps the same set from being queued
    again on every later commit.
    """
    module = _module()
    manager = _manager(tmp_path, trigger=120, target=100, document_max=20000)
    try:
        first = _add(manager, body="F" * 90, minimal="第一条->短")
        second = _add(manager, body="S" * 90, minimal="第二条->短")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:22+08:00")

        write = module._MemoryValidatedWrite(
            document_text="",
            note_writes={},
            note_refs_written=[],
            memory_chars_after=0,
            document_preview="",
            is_consolidation=True,
            noop_reason="两条都不属于任何分类",
        )
        manager._commit_validated_write(write)

        rows = {row["memory_id"]: row for row in manager._memory_repo.list_memories()}
        assert set(rows) == {first, second}, "a declined consolidation never deletes"
        assert rows[first]["is_compressed"] is False, "the machine does not downgrade on a model's no"
        assert rows[second]["is_compressed"] is False
        assert write.capacity_action == "consolidation_noop"
    finally:
        manager.close()


def test_a_closed_pass_gates_the_same_candidate_set_with_cooldown(tmp_path: Path) -> None:
    """A pass that already judged every candidate must not re-ask on every commit.

    The gate is the pass cooldown, not a cross-round id list: it lifts when the resident
    block grows past `growth_delta_chars`, so the same rows are considered again later.
    """
    module = _module()
    manager = _manager(tmp_path, trigger=120, target=100, document_max=20000)
    try:
        first = _add(manager, body="F" * 90, minimal="第一条->短")
        manager._memory_repo.mark_compressed(first)
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:22+08:00")
        _payload, candidates = manager._build_consolidation_payload(trigger=120, target=100)
        assert candidates == [first]

        inserted, reason, picked = manager._queue_consolidation_at_head(
            now_iso="2026-04-25T00:00:23+08:00", trigger=120, target=100
        )
        assert inserted is True and reason == "queued", (inserted, reason)
        assert picked == [first]

        batch = module.MemoryBatch(
            op="consolidate",
            items=[
                module.MemoryQueueRequest(
                    op="consolidate",
                    decision_source="self",
                    payload_text="## 待归并记忆\n1) 第一条正文\n",
                    created_at="2026-04-25T00:00:22+08:00",
                    request_id="consolidate_1",
                    consolidation_memory_ids=[first],
                )
            ],
        )
        manager._drop_request_ids({"consolidate_1"})
        manager._settle_consolidation_noop(batch=batch, now_iso="2026-04-25T00:00:24+08:00")

        state = manager._read_consolidation_state()
        assert state["last_full_pass_at"] == "2026-04-25T00:00:24+08:00", state
        assert state["excluded_ids"] == [], "a closed pass does not carry a cross-round deny list"

        inserted, reason, _ = manager._queue_consolidation_at_head(
            now_iso="2026-04-25T00:00:30+08:00", trigger=120, target=100
        )
        assert inserted is False and reason == "cooldown", (inserted, reason)
    finally:
        manager.close()


def _app_config(tmp_path: Path) -> object:
    schema = importlib.import_module("g3ku.config.schema")
    return schema.Config.model_validate(
        {
            "agents": {
                "defaults": {
                    "workspace": str(tmp_path),
                    "runtime": "langgraph",
                    "maxTokens": 1,
                    "temperature": 0.1,
                    "maxToolIterations": 1,
                    "memoryWindow": 1,
                    "reasoningEffort": "low",
                },
                "roleIterations": {"memory": 6},
                "roleConcurrency": {"memory": 1},
            },
            "models": {
                "catalog": [
                    {
                        "key": "memory-primary",
                        "providerModel": "openai:gpt-4.1",
                        "apiKey": "demo-key",
                        "enabled": True,
                        "maxTokens": 1,
                        "temperature": 0.1,
                        "reasoningEffort": "low",
                        "retryOn": [],
                        "description": "",
                    }
                ],
                "roles": {"memory": ["memory-primary"]},
            },
            "providers": {"openai": {"apiKey": "", "apiBase": None, "extraHeaders": None}},
        }
    )


def _fake_response(*, content: str = "", tool_calls: list[dict[str, object]] | None = None, usage=None) -> object:
    usage_payload = dict(usage or {})
    return SimpleNamespace(
        content=content,
        tool_calls=list(tool_calls or []),
        usage_metadata=usage_payload,
        response_metadata={"token_usage": usage_payload},
    )


class _FakeToolCallingModel:
    def __init__(self, responses: list[object]):
        self._responses = list(responses)

    def bind_tools(self, tools):
        _ = tools
        return self

    async def chat(self, messages, tools=None, **kwargs):
        _ = tools, kwargs, messages
        if not self._responses:
            raise AssertionError("unexpected extra consolidation agent call")
        next_item = self._responses.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item


async def test_a_consolidate_batch_runs_through_the_consolidator_lane(tmp_path: Path, monkeypatch) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="网页端口是 18790", minimal="网页->端口")
        manager._memory_repo.mark_compressed(memory_id)
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:12+08:00")
        await manager._append_queue_request(
            module.MemoryQueueRequest(
                op="consolidate",
                decision_source="self",
                payload_text="## 待归并记忆\n1) 网页端口是 18790\n",
                created_at="2026-04-25T00:00:13+08:00",
                request_id="consolidate_1",
                consolidation_memory_ids=[memory_id],
            )
        )

        fake_model = _FakeToolCallingModel(
            [
                _fake_response(
                    tool_calls=[
                        {
                            "id": "call-1",
                            "name": "memory_consolidation_apply",
                            "args": {
                                "note_writes": [
                                    {
                                        "note_ref": "note_local_env",
                                        "body": "本机运行环境\n\n## 端口\n网页 18790，反代 8799。\n",
                                        "new_entries": [
                                            {"text": "网页 18790，反代 8799。", "source_lines": [1]}
                                        ],
                                    }
                                ],
                                "retirements": [{"line": 1, "note_ref": "note_local_env"}],
                            },
                        }
                    ],
                    usage={"input_tokens": 5, "output_tokens": 2, "cache_read_tokens": 0},
                ),
                _fake_response(content="done", usage={"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0}),
            ]
        )
        app_config = _app_config(tmp_path)
        monkeypatch.setattr(
            module, "get_runtime_config", lambda force=False: (app_config, 1, False), raising=False
        )
        monkeypatch.setattr(module, "build_chat_model", lambda config, **kwargs: fake_model, raising=False)

        report = await manager.run_due_batch_once(now_iso="2026-04-25T00:00:20+08:00")

        assert report["status"] == "applied"
        rows = {row["memory_id"]: row for row in manager._memory_repo.list_memories()}
        assert rows[memory_id]["consolidated_into"] == "note_local_env"
        assert (manager.index_dir / "note_local_env.md").exists()

        ledger = [
            json.loads(line)
            for line in (tmp_path / "memory" / "ops.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        row = ledger[-1]
        assert row["category_count"] == 1
        assert [change["type"] for change in row["changes"]] == ["category_note", "consolidate"]
        assert row["changes"][1]["original_content"] == "网页端口是 18790"
    finally:
        manager.close()


def test_reconcile_notes_never_invents_a_category_note(tmp_path: Path) -> None:
    """A retired row pointing at a deleted category note is a report, not a file to
    create: a placeholder would put a resident line describing nothing into the block.
    The ordinary note a retired row owns still must not read as an orphan."""
    manager = _manager(tmp_path)
    try:
        ordinary = _add(manager, body="细节在 note 里", minimal="细节->正文", note_ref="note_deep")
        _write_category(manager, "note_details", "细节正文")
        _retire(manager, [ordinary], "note_details")
        category_id = _add(manager, body="分类被删掉的退场记忆", minimal="断链->分类")
        _retire(manager, [category_id], "note_missing_cat")

        report = manager.reconcile_notes(delete_orphans=True)

        assert not (manager.notes_dir / "note_missing_cat.md").exists()
        assert report["broken_category_links"] == ["note_missing_cat"]
        assert report["deleted_orphan_count"] == 0
        assert (manager.notes_dir / "note_deep.md").exists(), ordinary
    finally:
        manager.close()


def test_a_batch_may_only_retire_the_memories_it_was_offered(tmp_path: Path) -> None:
    """The consolidator sees the whole resident block for context. Without a scope check
    an eager batch can retire rows nobody handed it - the live probe did exactly that to
    a seventh row - so the candidate list in the batch payload is the boundary."""
    module = _module()
    manager = _manager(tmp_path)
    try:
        offered = _add(manager, body="被交来的那条要归并的记忆", minimal="交来->归并")
        untouched = _add(manager, body="没被交来的记忆", minimal="没交来->留下")
        manager._memory_repo.mark_compressed(offered)
        manager._memory_repo.mark_compressed(untouched)

        def _session() -> object:
            session = module._ConsolidationToolSession(
                notes_dir=manager.notes_dir,
                index_dir=manager.index_dir,
            )
            # 载荷把候选按 1)、2) 编号端给它，它回的也是这个编号；这里的两条对应交来的顺序。
            session.apply_batch(
                note_writes=[
                    {
                        "note_ref": "note_env",
                        "body": "本机运行环境\n- 端口 18790\n",
                        "edits": [],
                        "new_entries": [{"text": "端口 18790", "source_lines": [1, 2]}],
                    }
                ],
                retirements=[
                    {"line": 1, "note_ref": "note_env"},
                    {"line": 2, "note_ref": "note_env"},
                ],
            )
            return session

        def _batch(payload_ids: list[str]) -> object:
            nl = chr(10)
            body = nl.join(f"{index}) 正文{index}{nl}" for index, _ in enumerate(payload_ids, start=1))
            request = module.MemoryQueueRequest(
                op="consolidate",
                decision_source="self",
                payload_text=(
                    f"## 待归并记忆{nl}{body}{nl}## 现有分类 note{nl}-（还没有分类 note）{nl}"
                ),
                created_at="2026-04-25T00:00:30+08:00",
                request_id="consolidate_scope_1",
                consolidation_memory_ids=list(payload_ids),
            )
            return module.MemoryBatch(op="consolidate", items=[request])

        with pytest.raises(module._MemoryAgentValidationError, match=r"line 2 is outside the candidate list"):
            manager._build_consolidation_write_from_apply_batch(
                batch=_batch([offered]),
                session=_session(),
            )

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_batch([offered, untouched]),
            session=_session(),
        )
        assert len(validated.retirements) == 2

        prompt = manager._consolidation_agent_user_prompt(
            batch=_batch([offered]),
            snapshot_text=manager.snapshot_text(),
            repair_reason="",
        )
        assert "编号只能取上面列出的那些" in prompt
    finally:
        manager.close()


def test_a_category_note_may_not_reuse_an_ordinary_note_name(tmp_path: Path) -> None:
    """两份同名文件共用一个名字，读侧只能命中其中一个：归并侧在暂存层就拒。"""
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口要写进笔记", minimal="端口->笔记", note_ref="note_ports")
        (manager.notes_dir / "note_ports.md").write_text("普通笔记正文\n", encoding="utf-8")

        session = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        result = session.apply_batch(
            note_writes=[{"note_ref": "note_ports", "body": "端口分类\n"}],
            retirements=[{"line": _candidate_line(manager, memory_id), "note_ref": "note_ports"}],
        )

        assert result["ok"] is False
        assert "already an ordinary note" in json.dumps(result["errors"], ensure_ascii=False)
        assert not (manager.index_dir / "note_ports.md").exists()

        # 但"这个名字本来就是我要改的分类 note"必须放行：拦它等于逼 agent 另开一个同类，
        # 归并区就会出现两行一模一样的导航文字（压力测试实测过）
        _write_category(manager, "note_ports", "端口分类\n- 已有条目\n")
        rewrite = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        second = rewrite.apply_batch(
            note_writes=[
                {"note_ref": "note_ports", "edits": [{"old_text": "端口分类", "new_text": "端口分类与重启"}]}
            ],
            retirements=[
                {
                    "line": _candidate_line(manager, memory_id),
                    "note_ref": "note_ports",
                    "existing_entry": "已有条目",
                }
            ],
        )
        assert second["ok"] is True, second
        staged = [w for w in (rewrite.applied_batch or {}).get("note_writes") or [] if w.get("note_ref") == "note_ports"]
        assert staged and staged[0]["edits"], rewrite.applied_batch
    finally:
        manager.close()


def test_an_ordinary_note_may_not_reuse_a_category_note_name(tmp_path: Path) -> None:
    """反方向同一条规则：普通笔记不能占用已被分类 note 使用的名字。"""
    module = _module()
    manager = _manager(tmp_path)
    try:
        _write_category(manager, "note_deploy", "部署分类\n")

        session = module._MemoryToolSession(
            snapshot_text=manager.snapshot_text(),
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        result = session.apply_batch(note_upserts={"note_deploy": "部署笔记\n"})

        assert result["ok"] is False
        assert "already a category note" in json.dumps(result["errors"], ensure_ascii=False)
        assert not (manager.notes_dir / "note_deploy.md").exists()
    finally:
        manager.close()


def test_the_two_note_trees_keep_separate_handles(tmp_path: Path) -> None:
    markdown = _markdown_memory()
    manager = _manager(tmp_path)
    try:
        owner = _add(manager, body="端口细节写在普通笔记里", minimal="端口->普通笔记", note_ref="note_ports")
        (manager.notes_dir / "note_ports.md").write_text("普通笔记正文\n", encoding="utf-8")
        _write_category(manager, "note_ports", "分类笔记正文")
        _retire(manager, [owner], "note_ports")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:06+08:00")

        ordinary_handle = markdown.note_handle("note_ports")
        category_handle = markdown.note_handle("note_ports", category=True)
        assert ordinary_handle.startswith("n")
        assert category_handle.startswith("c")
        assert ordinary_handle != category_handle

        # 归并区那行带的是 c 句柄，读回来必须是 index/ 那份，不是同名普通笔记
        assert f"(note: {category_handle})" in manager._consolidation_block_text()
        assert manager.load_note(category_handle) == "分类笔记正文"
        assert manager.load_note(ordinary_handle) == "普通笔记正文\n"
        assert manager.resolve_note_ref(category_handle) == "note_ports"

        # 库里已经存在的同名冲突不再静默：doctor 报出来
        report = manager.doctor_report(now_iso="2026-04-25T00:00:07+08:00")
        assert report["note_name_collisions"] == ["note_ports"]
        assert "note_name_collisions" in [item["name"] for item in report["checks"] if not item["ok"]]
    finally:
        manager.close()


def test_reconcile_refuses_to_create_an_ordinary_note_over_a_category_name(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        owner = _add(manager, body="细节在笔记里", minimal="细节->笔记", note_ref="note_deep")
        _write_category(manager, "note_deep", "分类正文")
        _retire(manager, [owner], "note_deep")

        report = manager.reconcile_notes()

        # 只查 notes/ 时这个名字算"缺文件"，但造一份出去就坐实了同名两份
        assert report["skipped_name_collisions"] == ["note_deep"]
        assert "note_deep" not in report["created_missing_notes"]
        assert not (manager.notes_dir / "note_deep.md").exists()
    finally:
        manager.close()


def test_the_memory_browser_lists_only_rows_still_in_the_block(tmp_path: Path) -> None:
    """「查看记忆」= 模型仍带着的记忆。退场的行整张表迁出去（库与台账照旧留全）。"""
    manager = _manager(tmp_path)
    try:
        resident = _add(manager, body="仍在上下文里的记忆", minimal="常驻->一条", now_iso="2026-04-25T00:00:01+08:00")
        gone = _add(manager, body="已经搬进分类 note 的记忆", minimal="退场->一条", now_iso="2026-04-25T00:00:02+08:00")
        _write_category(manager, "note_moved", "搬走的那条的分类\n")
        _retire(manager, [gone], "note_moved")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:06+08:00")

        listed = {str(row["memory_id"]) for row in manager.list_current_memories()}
        assert listed == {resident}
        assert len(manager._memory_repo.list_memories()) == 2
        assert {str(row["memory_id"]) for row in manager._memory_repo.list_memories()} == {resident, gone}
    finally:
        manager.close()


def test_the_consolidator_prompt_points_between_notes_in_a_shape_that_opens(tmp_path: Path) -> None:
    """提示词要求的指针形状必须真是读得回来的形状：裸名字谁都看不出那还是一份笔记。"""
    load_prompt = importlib.import_module("main.prompts").load_prompt
    assert "ref:<note 名>" in load_prompt("memory_consolidator.md")

    manager = _manager(tmp_path)
    try:
        ordinary_body = "端口笔记正文\n"
        owner = _add(manager, body="反代端口写在笔记里", minimal="端口->笔记", note_ref="note_ports")
        (manager.notes_dir / "note_ports.md").write_text(ordinary_body, encoding="utf-8")
        _retire(manager, [owner], "note_ports")
        _write_category(manager, "note_deploy", "部署分类\n- ref:note_ports\n")

        category_body = manager.load_note("note_deploy")
        assert "ref:note_ports" in category_body
        assert manager.load_note("note_ports") == ordinary_body
    finally:
        manager.close()


def test_an_over_long_category_scope_line_is_refused_at_staging(tmp_path: Path) -> None:
    """说明行是常驻块里那一行：超线的 body 当场打回，同批改交不消耗只调一次的额度。"""
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="端口要写进笔记", minimal="端口->笔记")
        nl = chr(10)
        long_line = "大类:" + "、".join(f"关键词{index}" for index in range(120))
        assert len(long_line) > 500

        session = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )
        line = _candidate_line(manager, memory_id)
        result = session.apply_batch(
            note_writes=[{"note_ref": "note_scope", "body": long_line + nl + "正文" + nl}],
            retirements=[{"line": line, "note_ref": "note_scope"}],
        )
        assert result["ok"] is False
        assert "the resident row allows" in json.dumps(result["errors"], ensure_ascii=False)
        assert not (manager.index_dir / "note_scope.md").exists()

        second = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_scope",
                    "body": "大类:端口" + nl + "正文" + nl,
                    "new_entries": [{"text": "正文", "source_lines": [line]}],
                }
            ],
            retirements=[{"line": line, "note_ref": "note_scope"}],
        )
        assert second["ok"] is True, second
    finally:
        manager.close()


def test_an_over_long_scope_line_leaves_the_block_but_stays_listed(tmp_path: Path) -> None:
    """闸门只拦交回来的 body；改已有分类的首行超线时，这行不进常驻块，浏览面照样报出来。"""
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="细节在分类里", minimal="细节->分类")
        nl = chr(10)
        long_line = "大类:" + "、".join(f"词{index}" for index in range(140))
        _write_category(manager, "note_long", long_line + nl + "正文" + nl)
        _retire(manager, [memory_id], "note_long")

        rows, broken = manager._consolidation_categories()
        assert rows == []
        assert broken == ["note_long"]
        assert long_line not in manager._consolidation_block_text()

        entries = manager.list_consolidation_categories()
        assert len(entries) == 1
        assert entries[0]["scope_line_over_limit"] is True
        assert entries[0]["unusable"] is True
        assert len(str(entries[0]["scope_line"])) > 500
    finally:
        manager.close()


def test_the_consolidator_prompt_names_the_row_shape_and_its_cap() -> None:
    markdown = _markdown_memory()
    prompt = importlib.import_module("main.prompts").load_prompt("memory_consolidator.md")
    assert "大类:关键词" in prompt
    assert "不得拿 note 名、路径或 id 当关键词" in prompt
    assert f"第一行整行不超过 {markdown.CONSOLIDATION_SCOPE_LINE_MAX_CHARS} 字" in prompt


def _write_batch(module, request_id: str = "write_purge_1"):
    return module.MemoryBatch(
        op="write",
        items=[
            module.MemoryQueueRequest(
                op="write",
                decision_source="self",
                payload_text="把这节导航去掉",
                created_at="2026-04-25T00:00:30+08:00",
                request_id=request_id,
            )
        ],
    )


def _purge_session(manager, module):
    return module._MemoryToolSession(
        snapshot_text=manager.snapshot_text(),
        notes_dir=manager.notes_dir,
        index_dir=manager.index_dir,
    )


def _seed_two_categories(manager, markdown_memory):
    """One category with two retired rows (one owning an ordinary note), one with a single row."""
    env_port = _add(manager, body="反代端口改成 8799 之后要重启 nginx", minimal="反代->端口", note_ref="note_deep")
    env_web = _add(manager, body="本机网页 API 端口是 18790", minimal="网页->端口")
    resume = _add(manager, body="投递版简历须一页且上下留白对称", minimal="简历->留白")
    resident = _add(manager, body="回信先给结论再给依据", minimal="回信->结论")
    for memory_id in (env_port, env_web, resume):
        manager._memory_repo.mark_compressed(memory_id)
    _write_category(manager, "note_local_env", "本机运行环境:端口、反代\n\n## 端口\n8799 与 18790。\n")
    _write_category(manager, "note_resume", "简历与求职:留白、一页\n\n## 版式\n一页留白对称。\n")
    ordinary_note = manager.notes_dir / "note_deep.md"
    ordinary_note.parent.mkdir(parents=True, exist_ok=True)
    ordinary_note.write_text("反代细节\n", encoding="utf-8")
    _retire(manager, [env_port, env_web], "note_local_env")
    _retire(manager, [resume], "note_resume")
    manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:40+08:00")
    return {"env_port": env_port, "env_web": env_web, "resume": resume, "resident": resident}


def test_a_category_purge_removes_the_rows_behind_one_navigation_line(tmp_path: Path) -> None:
    """「这节不要了」得能落地：删的是该分类名下全部退场行，导航行随之消失，
    别的分类、常驻块和其他行的日期一律不动。"""
    module = _module()
    markdown_memory = _markdown_memory()
    manager = _manager(tmp_path)
    try:
        ids = _seed_two_categories(manager, markdown_memory)
        resident_chars = manager._resident_memory_chars()
        before_updated_at = {
            str(row["memory_id"]): str(row["updated_at"]) for row in manager._memory_repo.list_memories()
        }

        session = _purge_session(manager, module)
        handle = markdown_memory.note_handle("note_local_env", category=True)
        staged = session.apply_batch(category_deletes=[handle])
        assert staged.get("ok") is True and staged.get("status") == "batch_staged", staged
        assert session.batch_has_mutation() is True, "整节摘掉是变更，必须走预览+确认"

        session.confirm_batch()
        validated = manager._build_validated_write_from_apply_batch(
            before_text=manager.snapshot_text(),
            session=session,
            batch=_write_batch(module),
        )
        assert validated.purged_categories == [
            {"note_ref": "note_local_env", "memory_ids": sorted([ids["env_port"], ids["env_web"]])}
        ]
        manager._commit_validated_write(validated)

        rows = {str(row["memory_id"]): row for row in manager._memory_repo.list_memories()}
        assert ids["env_port"] not in rows and ids["env_web"] not in rows
        assert ids["resume"] in rows and ids["resident"] in rows
        document = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
        assert "本机运行环境" not in document, "被摘那节的导航行不再常驻"
        resume_handle = markdown_memory.note_handle("note_resume", category=True)
        assert f"简历与求职:留白、一页 (note: {resume_handle})" in document, "另一节不受影响"
        assert manager._resident_memory_chars() == resident_chars, "退场行本就不计常驻字数，摘掉也不该改刻度"
        assert str(rows[ids["resume"]]["updated_at"]) == before_updated_at[ids["resume"]]
        assert str(rows[ids["resident"]]["updated_at"]) == before_updated_at[ids["resident"]]
        # 分类 note 文件不在这条车道的影响范围里：删的是行，`memory/index/` 仍按永久保留处置。
        assert (manager.index_dir / "note_local_env.md").exists()
        # 被删行独占的普通 note 走归属轴回收，理由要说清是谁没的。
        assert not (manager.notes_dir / "note_deep.md").exists()

        changes = manager._build_structured_changes(validated)
        purges = [change for change in changes if change["type"] == "category_purge"]
        assert [str(item["note_ref"]) for item in purges] == ["note_local_env", "note_local_env"]
        assert {str(item["memory_id"]) for item in purges} == {ids["env_port"], ids["env_web"]}
        assert all(str(item["original_content"]).strip() for item in purges), "摘掉的每条都要留原文"
        assert not [change for change in changes if change["type"] == "delete"], "不是普通删除，别混进那一档"
        reaps = [change for change in changes if change["type"] == "note_reaped"]
        assert [(item["note_ref"], item["reason"]) for item in reaps] == [("note_deep", "memory_deleted")]
    finally:
        manager.close()


def test_a_category_purge_lands_only_after_the_confirmation_call(tmp_path: Path) -> None:
    """和增删改同一道门：只暂存不确认，一行都不能少。"""
    module = _module()
    markdown_memory = _markdown_memory()
    manager = _manager(tmp_path)
    try:
        ids = _seed_two_categories(manager, markdown_memory)
        session = _purge_session(manager, module)
        session.apply_batch(
            category_deletes=[markdown_memory.note_handle("note_local_env", category=True)]
        )

        with pytest.raises(module._MemoryAgentValidationError, match="memory_apply_confirm is required"):
            manager._validate_candidate_state(
                batch=_write_batch(module),
                before_text=manager.snapshot_text(),
                session=session,
            )

        rows = {str(row["memory_id"]) for row in manager._memory_repo.list_memories()}
        assert ids["env_port"] in rows and ids["env_web"] in rows
    finally:
        manager.close()


def test_the_purge_preview_names_the_category_and_its_row_count(tmp_path: Path) -> None:
    """预览的 diff 只看常驻行，归并区那一行消失它根本照不到——所以摘节必须自己占一个字段，
    否则模型是在没看见后果的情况下按下的确认。"""
    module = _module()
    markdown_memory = _markdown_memory()
    manager = _manager(tmp_path)
    try:
        _seed_two_categories(manager, markdown_memory)
        session = _purge_session(manager, module)
        session.apply_batch(
            category_deletes=[markdown_memory.note_handle("note_resume", category=True)]
        )

        preview = manager._memory_batch_preview(session)

        assert preview["status"] == "built", preview
        assert preview["purged_categories"] == [{"note_ref": "note_resume", "rows": 1}], preview
    finally:
        manager.close()


def test_category_deletes_are_validated_by_field_name(tmp_path: Path) -> None:
    """形状与解析都按字段名打回：一个不存在的句柄不能让整批静默少摘一节。"""
    module = _module()
    markdown_memory = _markdown_memory()
    manager = _manager(tmp_path)
    try:
        _seed_two_categories(manager, markdown_memory)

        not_a_list = _purge_session(manager, module)
        assert not_a_list.apply_batch(category_deletes="note_local_env")["errors"]["category_deletes"] == (
            "category_deletes must be a list"
        )

        unknown = _purge_session(manager, module)
        unknown.apply_batch(category_deletes=["c00000"])
        unknown.confirm_batch()
        with pytest.raises(module._MemoryAgentValidationError, match=r"category_deletes\[0\]"):
            manager._build_validated_write_from_apply_batch(
                before_text=manager.snapshot_text(),
                session=unknown,
                batch=_write_batch(module),
            )

        empty = _purge_session(manager, module)
        empty.apply_batch(category_deletes=["note_local_env", "note_local_env"])
        empty.confirm_batch()
        built = manager._build_validated_write_from_apply_batch(
            before_text=manager.snapshot_text(),
            session=empty,
            batch=_write_batch(module),
        )
        assert len(built.purged_categories) == 1, "同一节交两次只摘一次"
    finally:
        manager.close()


def test_category_note_edits_without_retirements_are_rejected(tmp_path: Path) -> None:
    """Writing a category note is a retirement batch, not a free note editor.

    The orphan gate only covered `body` writes, so an `edits` write with no
    `retirements` staged cleanly, landed the note text, retired nothing, and then parked
    as a capacity no-op that claimed "no category fits these memories".
    """
    module = _module()
    manager = _manager(tmp_path)
    try:
        _write_category(manager, "note_home", "# 已有分类\n- 触发词\n")
        session = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )

        result = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_home",
                    "edits": [{"old_text": "- 触发词", "new_text": "- 触发词（改）"}],
                }
            ]
        )

        assert result["ok"] is False, result
        assert any(
            "retired memory" in text for text in (result.get("errors") or {}).values()
        ), result
    finally:
        manager.close()


def test_category_note_edits_with_a_retirement_are_accepted(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        _write_category(manager, "note_home", "# 已有分类\n- 触发词\n")
        memory_id = _add(manager, body="要退场的记忆", minimal="退场->记忆")
        line = _candidate_line(manager, memory_id)
        session = module._ConsolidationToolSession(
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
        )

        result = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_home",
                    "edits": [{"old_text": "- 触发词", "new_text": "- 触发词（改）"}],
                    "new_entries": [{"text": "触发词（改）", "source_lines": [line]}],
                }
            ],
            retirements=[{"line": line, "note_ref": "note_home"}],
        )

        assert result["ok"] is True, result

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_source_batch(module, [memory_id]), session=session
        )
        manager._commit_validated_write(validated)
        note_edit = next(
            item for item in manager._build_structured_changes(validated) if item["type"] == "note_edit"
        )
        assert note_edit["old_text"] == "- 触发词"
        assert note_edit["new_text"] == "- 触发词（改）"
        assert note_edit["applied"] is True
    finally:
        manager.close()


def _source_session(manager, module, offered_count: int | None = None, memory_ids: list[str] | None = None):
    rows_by_id = {
        str(row.get("memory_id") or ""): dict(row)
        for row in manager._memory_repo.list_memories()
    }
    offered_candidates = None
    if offered_count is not None:
        ids = list(memory_ids or list(rows_by_id)[: int(offered_count)])
        offered_candidates = {
            index + 1: rows_by_id.get(str(memory_id), {})
            for index, memory_id in enumerate(ids)
        }
    return module._ConsolidationToolSession(
        notes_dir=manager.notes_dir,
        index_dir=manager.index_dir,
        offered_lines=None if offered_count is None else set(range(1, int(offered_count) + 1)),
        offered_candidates=offered_candidates,
    )


def _source_batch(module, memory_ids: list[str], request_id: str = "consolidate_src"):
    return module.MemoryBatch(
        op="consolidate",
        items=[
            module.MemoryQueueRequest(
                op="consolidate",
                decision_source="self",
                payload_text="## 待归并记忆\n",
                created_at="2026-04-25T00:00:30+08:00",
                request_id=request_id,
                consolidation_memory_ids=list(memory_ids),
            )
        ],
    )


def _retired_rows(manager) -> dict[str, str]:
    return {
        str(row["memory_id"]): str(row.get("consolidated_into") or "")
        for row in manager._memory_repo.list_memories()
    }


def test_one_retirement_with_seven_new_lines_is_rejected_atomically(tmp_path: Path) -> None:
    """The live shape: one retired source, seven added lines, one declared.

    Both carriers (whole `body` and local `edits`) must refuse the whole batch and leave
    the note file and the retirement column exactly as they were.
    """

    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="要退场的记忆", minimal="退场->记忆")
        manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n")
        seven = "来源分类\n" + "".join(f"- 新增第{index}行\n" for index in range(1, 8))

        body_session = _source_session(manager, module, offered_count=1)
        body_result = body_session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": seven,
                    "new_entries": [{"text": "新增第1行", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert body_result["ok"] is False, body_result
        assert "6 added line(s)" in json.dumps(body_result["errors"], ensure_ascii=False)
        assert body_session.applied_batch is None
        assert body_session.apply_count == 0

        edits_session = _source_session(manager, module, offered_count=1)
        edits_result = edits_session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "edits": [{"old_text": "来源分类\n", "new_text": seven}],
                    "new_entries": [{"text": "新增第1行", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert edits_result["ok"] is False, edits_result
        assert "6 added line(s)" in json.dumps(edits_result["errors"], ensure_ascii=False)

        assert (manager.index_dir / "note_src.md").read_text(encoding="utf-8") == "来源分类\n"
        assert _retired_rows(manager)[memory_id] == ""
    finally:
        manager.close()


def test_every_missing_or_borrowed_source_shape_is_refused(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="甲记忆", minimal="甲->记忆")
        second = _add(manager, body="乙记忆", minimal="乙->记忆")
        for memory_id in (first, second):
            manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n")
        _write_category(manager, "note_other", "另一分类\n")

        def _errors(note_writes, retirements, *, offered: int = 2):
            session = _source_session(manager, module, offered_count=offered)
            result = session.apply_batch(note_writes=note_writes, retirements=retirements)
            assert result["ok"] is False, result
            return json.dumps(result["errors"], ensure_ascii=False)

        # No declaration at all while the note gains a line.
        assert "not declared in new_entries" in _errors(
            [{"note_ref": "note_src", "body": "来源分类\n- 甲行\n"}],
            [{"line": 1, "note_ref": "note_src"}],
        )
        # Declared text the final note text does not carry.
        assert "not present in the final" in _errors(
            [
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲行\n",
                    "new_entries": [{"text": "另一行", "source_lines": [1]}],
                }
            ],
            [{"line": 1, "note_ref": "note_src"}],
        )
        # Empty source list.
        assert "source_lines" in _errors(
            [
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲行\n",
                    "new_entries": [{"text": "甲行", "source_lines": []}],
                }
            ],
            [{"line": 1, "note_ref": "note_src"}],
        )
        # A source outside the offered candidate list.
        assert "outside the candidate list" in _errors(
            [
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲行\n",
                    "new_entries": [{"text": "甲行", "source_lines": [7]}],
                }
            ],
            [{"line": 1, "note_ref": "note_src"}],
        )
        # An offered candidate that never retires.
        assert "not retired in this batch" in _errors(
            [
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲行\n",
                    "new_entries": [{"text": "甲行", "source_lines": [2]}],
                }
            ],
            [{"line": 1, "note_ref": "note_src"}],
        )
        # A candidate that retires into another category.
        assert "retires into note_other" in _errors(
            [
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲行\n",
                    "new_entries": [{"text": "甲行", "source_lines": [1]}],
                }
            ],
            [{"line": 1, "note_ref": "note_other"}],
        )
        # A retirement nothing carries.
        assert "no new_entries entry carries it" in _errors(
            [
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲行\n",
                    "new_entries": [{"text": "甲行", "source_lines": [1]}],
                }
            ],
            [
                {"line": 1, "note_ref": "note_src"},
                {"line": 2, "note_ref": "note_src"},
            ],
        )
        assert (manager.index_dir / "note_src.md").read_text(encoding="utf-8") == "来源分类\n"
        assert _retired_rows(manager) == {first: "", second: ""}
    finally:
        manager.close()


def test_one_candidate_may_not_feed_two_entries_or_two_categories(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="甲记忆", minimal="甲->记忆")
        manager._memory_repo.mark_compressed(first)
        _write_category(manager, "note_src", "来源分类\n")
        _write_category(manager, "note_other", "另一分类\n")

        same_note = _source_session(manager, module, offered_count=1)
        result = same_note.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲行\n- 乙行\n",
                    "new_entries": [
                        {"text": "甲行", "source_lines": [1]},
                        {"text": "乙行", "source_lines": [1]},
                    ],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert result["ok"] is False, result
        assert "already used by" in json.dumps(result["errors"], ensure_ascii=False)

        two_notes = _source_session(manager, module, offered_count=1)
        result = two_notes.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲行\n",
                    "new_entries": [{"text": "甲行", "source_lines": [1]}],
                },
                {
                    "note_ref": "note_other",
                    "body": "另一分类\n- 甲行另一处\n",
                    "new_entries": [{"text": "甲行另一处", "source_lines": [1]}],
                },
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert result["ok"] is False, result
        assert "not into note_other" in json.dumps(result["errors"], ensure_ascii=False)
    finally:
        manager.close()


def test_two_candidates_may_share_one_declared_entry(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="甲记忆", minimal="甲->记忆", now_iso="2026-04-20T00:00:00+08:00")
        second = _add(manager, body="乙记忆", minimal="乙->记忆", now_iso="2026-04-25T00:00:00+08:00")
        for memory_id in (first, second):
            manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n")

        session = _source_session(manager, module, offered_count=2)
        staged = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 合并后的一行\n",
                    "new_entries": [{"text": "合并后的一行", "source_lines": [1, 2]}],
                }
            ],
            retirements=[
                {"line": 1, "note_ref": "note_src"},
                {"line": 2, "note_ref": "note_src"},
            ],
        )
        assert staged["ok"] is True, staged

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_source_batch(module, [first, second]), session=session
        )
        manager._commit_validated_write(validated)

        body = (manager.index_dir / "note_src.md").read_text(encoding="utf-8")
        assert body.count("合并后的一行") == 1
        retired = _retired_rows(manager)
        assert retired[first] == "note_src" and retired[second] == "note_src"
        # Multi-source takes the newest source date and keeps exactly one prefix.
        assert "- 260425:合并后的一行" in body, body
        change = next(
            item for item in manager._build_structured_changes(validated) if item["type"] == "category_note"
        )
        assert change["new_entries"][0]["source_lines"] == [1, 2]
        assert change["new_entries"][0]["memory_ids"] == [first, second]
    finally:
        manager.close()


def test_two_candidates_may_share_one_existing_entry(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="甲记忆", minimal="甲->记忆")
        second = _add(manager, body="乙记忆", minimal="乙->记忆")
        for memory_id in (first, second):
            manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n- 合并：甲记忆；乙记忆\n")

        session = _source_session(manager, module, offered_count=2)
        staged = session.apply_batch(
            note_writes=[{"note_ref": "note_src", "body": "来源分类\n- 合并：甲记忆；乙记忆\n"}],
            retirements=[
                {"line": 1, "note_ref": "note_src", "existing_entry": "合并：甲记忆；乙记忆"},
                {"line": 2, "note_ref": "note_src", "existing_entry": "合并：甲记忆；乙记忆"},
            ],
        )
        assert staged["ok"] is True, staged

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_source_batch(module, [first, second]), session=session
        )
        manager._commit_validated_write(validated)

        body = (manager.index_dir / "note_src.md").read_text(encoding="utf-8")
        assert body.count("合并：甲记忆；乙记忆") == 1, "an existing entry is never duplicated"
        assert "260425" not in body, "an existing entry keeps its own date"
        change = next(
            item for item in manager._build_structured_changes(validated) if item["type"] == "category_note"
        )
        assert change["existing_entries"][0]["lines"] == [1, 2]
    finally:
        manager.close()


def test_all_retirements_may_use_existing_entries_without_note_write(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="甲记忆", minimal="甲->记忆")
        second = _add(manager, body="乙记忆", minimal="乙->记忆")
        for memory_id in (first, second):
            manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n- 合并：甲记忆；乙记忆\n")
        before_text = (manager.index_dir / "note_src.md").read_text(encoding="utf-8")

        session = _source_session(manager, module, offered_count=2)
        staged = session.apply_batch(
            note_writes=None,
            retirements=[
                {"line": 1, "note_ref": "note_src", "existing_entry": "合并：甲记忆；乙记忆"},
                {"line": 2, "note_ref": "note_src", "existing_entry": "合并：甲记忆；乙记忆"},
            ],
        )
        assert staged["ok"] is True, staged

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_source_batch(module, [first, second]), session=session
        )
        manager._commit_validated_write(validated)

        assert (manager.index_dir / "note_src.md").read_text(encoding="utf-8") == before_text
        retired = _retired_rows(manager)
        assert retired[first] == "note_src" and retired[second] == "note_src"
        change = next(
            item for item in manager._build_structured_changes(validated) if item["type"] == "category_note"
        )
        assert change["content"] == before_text
        assert change["new_entries"] == []
        assert change["existing_entries"][0]["lines"] == [1, 2]
    finally:
        manager.close()


def test_written_category_without_a_retirement_is_refused(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="甲记忆", minimal="甲->记忆")
        manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n- 合并：甲记忆；乙记忆\n")

        session = _source_session(manager, module, offered_count=1)
        result = session.apply_batch(
            note_writes=[{"note_ref": "note_other", "body": "其他分类\n"}],
            retirements=[{"line": 1, "note_ref": "note_src", "existing_entry": "合并：甲记忆；乙记忆"}],
        )

        assert result["ok"] is False, result
        assert "no retirement lands in it" in result["errors"]["note_writes[0]"]
        assert not (manager.index_dir / "note_other.md").exists()
        assert _retired_rows(manager)[memory_id] == ""
    finally:
        manager.close()


def test_existing_entry_must_carry_the_retired_candidate(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="甲记忆", minimal="甲->记忆")
        manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n- 一条无关的既有内容\n")

        session = _source_session(manager, module, offered_count=1, memory_ids=[memory_id])
        result = session.apply_batch(
            note_writes=None,
            retirements=[{"line": 1, "note_ref": "note_src", "existing_entry": "一条无关的既有内容"}],
        )

        assert result["ok"] is False, result
        assert "does not carry this candidate" in result["errors"]["retirements.line1"]
        assert _retired_rows(manager)[memory_id] == ""
    finally:
        manager.close()


def test_existing_entry_must_exist_before_the_batch(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="甲记忆", minimal="甲->记忆")
        manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n")

        session = _source_session(manager, module, offered_count=1, memory_ids=[memory_id])
        result = session.apply_batch(
            note_writes=[{"note_ref": "note_src", "body": "来源分类\n- 甲记忆\n"}],
            retirements=[{"line": 1, "note_ref": "note_src", "existing_entry": "甲记忆"}],
        )

        assert result["ok"] is False, result
        assert "both before and after" in result["errors"]["retirements.line1"]
        assert _retired_rows(manager)[memory_id] == ""
    finally:
        manager.close()


def test_one_retirement_may_not_use_existing_and_new_carriers(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="甲记忆", minimal="甲->记忆")
        manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n- 甲记忆\n")

        session = _source_session(manager, module, offered_count=1, memory_ids=[memory_id])
        result = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 甲记忆\n- 甲记忆补充\n",
                    "new_entries": [{"text": "甲记忆补充", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src", "existing_entry": "甲记忆"}],
        )

        assert result["ok"] is False, result
        assert "already carried by an existing_entry" in result["errors"][
            "note_writes[0].new_entries[0].source_lines"
        ]
        assert _retired_rows(manager)[memory_id] == ""
    finally:
        manager.close()


def test_mixed_batch_keeps_an_audit_only_existing_category(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="甲记忆", minimal="甲->记忆")
        second = _add(manager, body="乙记忆", minimal="乙->记忆")
        for memory_id in (first, second):
            manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_existing", "已有分类\n- 乙记忆\n")
        _write_category(manager, "note_new", "新增分类\n")

        session = _source_session(manager, module, offered_count=2, memory_ids=[first, second])
        staged = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_new",
                    "body": "新增分类\n- 甲记忆\n",
                    "new_entries": [{"text": "甲记忆", "source_lines": [1]}],
                }
            ],
            retirements=[
                {"line": 1, "note_ref": "note_new"},
                {"line": 2, "note_ref": "note_existing", "existing_entry": "乙记忆"},
            ],
        )
        assert staged["ok"] is True, staged

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_source_batch(module, [first, second]), session=session
        )
        manager._commit_validated_write(validated)

        retired = _retired_rows(manager)
        assert retired[first] == "note_new" and retired[second] == "note_existing"
        changes = [item for item in manager._build_structured_changes(validated) if item["type"] == "category_note"]
        by_ref = {item["note_ref"]: item for item in changes}
        assert by_ref["note_new"]["new_entries"][0]["source_lines"] == [1]
        assert by_ref["note_existing"]["new_entries"] == []
        assert by_ref["note_existing"]["existing_entries"][0]["lines"] == [2]
    finally:
        manager.close()


def test_normalized_duplicates_are_refused(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="甲记忆", minimal="甲->记忆")
        second = _add(manager, body="乙记忆", minimal="乙->记忆")
        for memory_id in (first, second):
            manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n- 既有条目\n")

        # Two declared entries that normalize to the same text.
        repeated = _source_session(manager, module, offered_count=2)
        result = repeated.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 既有条目\n- 新增一条\n- 新增一条\n",
                    "new_entries": [
                        {"text": "新增一条", "source_lines": [1]},
                        {"text": "  新增一条  ", "source_lines": [2]},
                    ],
                }
            ],
            retirements=[
                {"line": 1, "note_ref": "note_src"},
                {"line": 2, "note_ref": "note_src"},
            ],
        )
        assert result["ok"] is False, result
        assert "repeat the same normalized entry" in json.dumps(result["errors"], ensure_ascii=False)

        # A declared entry that normalizes onto an existing one (bullet + date prefix).
        existing = _source_session(manager, module, offered_count=1)
        result = existing.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 既有条目\n- 260101:既有条目\n",
                    "new_entries": [{"text": "既有条目", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert result["ok"] is False, result
        assert "duplicates an existing" in json.dumps(result["errors"], ensure_ascii=False)
    finally:
        manager.close()


def test_pure_maintenance_still_lands_when_retirements_are_carried(tmp_path: Path) -> None:
    """Scope rewrites, heading renames, reordering and deletions need no source."""

    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="保留条目", minimal="保留->条目")
        manager._memory_repo.mark_compressed(memory_id)
        _write_category(
            manager,
            "note_src",
            "旧说明行\n\n## 旧小节\n- 保留条目\n- 要删掉的条目\n",
        )

        session = _source_session(manager, module, offered_count=1)
        staged = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "新说明行\n\n## 新小节\n- 保留条目\n",
                    "new_entries": [],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src", "existing_entry": "保留条目"}],
        )
        assert staged["ok"] is True, staged

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_source_batch(module, [memory_id]), session=session
        )
        manager._commit_validated_write(validated)

        body = (manager.index_dir / "note_src.md").read_text(encoding="utf-8")
        assert body.startswith("新说明行")
        assert "## 新小节" in body
        assert "保留条目" in body and "要删掉的条目" not in body
        assert _retired_rows(manager)[memory_id] == "note_src"
    finally:
        manager.close()


def test_edits_must_hit_exactly_once_and_may_not_create_a_note(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="甲记忆", minimal="甲->记忆")
        manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n- 重复行\n- 重复行\n")

        zero_hit = _source_session(manager, module, offered_count=1)
        result = zero_hit.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "edits": [{"old_text": "不存在的片段", "new_text": "新片段"}],
                    "new_entries": [{"text": "新片段", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert result["ok"] is False, result
        assert "matches 0 places" in json.dumps(result["errors"], ensure_ascii=False)

        multi_hit = _source_session(manager, module, offered_count=1)
        result = multi_hit.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "edits": [{"old_text": "重复行", "new_text": "唯一行"}],
                    "new_entries": [{"text": "唯一行", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert result["ok"] is False, result
        assert "matches 2 places" in json.dumps(result["errors"], ensure_ascii=False)

        new_note = _source_session(manager, module, offered_count=1)
        result = new_note.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_brand_new",
                    "edits": [{"old_text": "什么都还没有", "new_text": "新行"}],
                    "new_entries": [{"text": "新行", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_brand_new"}],
        )
        assert result["ok"] is False, result
        assert "does not exist yet" in json.dumps(result["errors"], ensure_ascii=False)

        assert (manager.index_dir / "note_src.md").read_text(encoding="utf-8") == "来源分类\n- 重复行\n- 重复行\n"
        assert not (manager.index_dir / "note_brand_new.md").exists()
        assert _retired_rows(manager)[memory_id] == ""
    finally:
        manager.close()


def test_a_staging_error_keeps_the_apply_budget_and_a_forged_batch_still_fails(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="甲记忆", minimal="甲->记忆")
        manager._memory_repo.mark_compressed(memory_id)
        _write_category(manager, "note_src", "来源分类\n")

        session = _source_session(manager, module, offered_count=1)
        refused = session.apply_batch(
            note_writes=[{"note_ref": "note_src", "body": "来源分类\n- 没有来源的行\n"}],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert refused["ok"] is False
        assert session.apply_count == 0

        corrected = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 有来源的行\n",
                    "new_entries": [{"text": "有来源的行", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert corrected["ok"] is True, corrected
        assert session.apply_count == 1

        # A payload written straight into `applied_batch` cannot skip the contract.
        forged = _source_session(manager, module, offered_count=1)
        forged.apply_count = 1
        forged.applied_batch = {
            "note_writes": [
                {"note_ref": "note_src", "body": "来源分类\n- 伪造的行\n", "edits": [], "new_entries": []}
            ],
            "retirements": [{"line": 1, "note_ref": "note_src", "existing_entry": ""}],
            "no_consolidation_reason": "",
        }
        with pytest.raises(module._MemoryAgentValidationError, match="not declared in new_entries"):
            manager._build_consolidation_write_from_apply_batch(
                batch=_source_batch(module, [memory_id]), session=forged
            )
        assert (manager.index_dir / "note_src.md").read_text(encoding="utf-8") == "来源分类\n"
    finally:
        manager.close()


def test_the_consolidation_tool_schema_exposes_the_nested_source_fields(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        session = _source_session(manager, module, offered_count=1)
        tools = {tool.name: tool for tool in manager._consolidation_agent_tools(session)}
        parameters = tools["memory_consolidation_apply"].openai_schema()["function"]["parameters"]

        def _resolve(node):
            if isinstance(node, dict) and "$ref" in node:
                name = str(node["$ref"]).rsplit("/", 1)[-1]
                return dict((parameters.get("$defs") or {}).get(name) or {})
            if isinstance(node, dict) and "anyOf" in node:
                for option in list(node.get("anyOf") or []):
                    if isinstance(option, dict) and option.get("type") != "null":
                        return _resolve(option)
            return node if isinstance(node, dict) else {}

        properties = dict(parameters.get("properties") or {})
        write_item = _resolve(dict(properties["note_writes"])).get("items") or {}
        write_item = _resolve(dict(write_item))
        new_entries_schema = _resolve(dict((write_item.get("properties") or {})["new_entries"]))
        new_entry_item = _resolve(dict(new_entries_schema.get("items") or {}))
        retire_item = _resolve(dict(_resolve(dict(properties["retirements"])).get("items") or {}))

        assert {"text", "source_lines"} <= set((new_entry_item.get("properties") or {}))
        assert "existing_entry" in (retire_item.get("properties") or {})
        assert new_entry_item.get("additionalProperties") is False
        assert retire_item.get("additionalProperties") is False

        with pytest.raises(Exception):
            tools["memory_consolidation_apply"].invoke(
                {
                    "note_writes": [
                        {
                            "note_ref": "note_src",
                            "body": "来源分类\n- 一行\n",
                            "new_entries": [{"text": "一行", "source_lines": [1], "surprise": 1}],
                        }
                    ],
                    "retirements": [{"line": 1, "note_ref": "note_src"}],
                }
            )
    finally:
        manager.close()


def test_the_date_comes_from_the_binding_not_from_a_body_substring(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="甲记忆正文", minimal="甲->记忆", now_iso="2026-04-21T00:00:00+08:00")
        manager._memory_repo.mark_compressed(first)
        _write_category(manager, "note_src", "来源分类\n")

        session = _source_session(manager, module, offered_count=1)
        staged = session.apply_batch(
            note_writes=[
                {
                    "note_ref": "note_src",
                    "body": "来源分类\n- 261001:改写过的一行\n",
                    "new_entries": [{"text": "改写过的一行", "source_lines": [1]}],
                }
            ],
            retirements=[{"line": 1, "note_ref": "note_src"}],
        )
        assert staged["ok"] is True, staged

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_source_batch(module, [first]), session=session
        )
        manager._commit_validated_write(validated)

        body = (manager.index_dir / "note_src.md").read_text(encoding="utf-8")
        assert "- 260421:改写过的一行" in body, body
        assert "261001" not in body, "the model's own date never survives as a second prefix"
        assert validated.note_line_stamps == {"stamped": 1, "unmatched": 0}
    finally:
        manager.close()


def test_both_prompt_carriers_state_the_source_contract(tmp_path: Path) -> None:
    playbook = importlib.import_module("main.prompts").load_prompt("memory_consolidator.md")
    assert "new_entries" in playbook
    assert "source_lines" in playbook
    assert "existing_entry" in playbook
    assert "规范化" in playbook

    module = _module()
    manager = _manager(tmp_path)
    try:
        prompt = manager._consolidation_agent_user_prompt(
            batch=_source_batch(module, []),
            snapshot_text=manager.snapshot_text(),
            repair_reason="",
        )
        assert "new_entries" in prompt
        assert "source_lines" in prompt
        assert "existing_entry" in prompt
        assert "规范化" in prompt
    finally:
        manager.close()
