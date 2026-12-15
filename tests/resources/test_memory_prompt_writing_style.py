from __future__ import annotations

import importlib
from pathlib import Path


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _repo_file(rel: str) -> Path:
    return Path(__file__).resolve().parents[2] / rel


def test_memory_agent_prompt_states_style_by_type() -> None:
    """Both carriers the memory agent reads must state the same three-way split.

    The prose playbook in main/prompts/memory_agent.md and the rule block appended to
    the request are edited separately; a one-sided change leaves the agent with two
    different instructions about how a memory line should read.
    """
    text = _repo_file("main/prompts/memory_agent.md").read_text(encoding="utf-8")
    assert "按类型分" in text
    assert "陈述句" in text
    assert "条件+要求" in text
    for type_name in ("用户偏好", "经验教训", "方法论"):
        assert type_name in text
    assert "note_play_" in text

    source = _repo_file("g3ku/agent/memory_agent_runtime.py").read_text(encoding="utf-8")
    assert "content 写法按类型分" in source
    assert "note_play_" in source


def _cfg():
    from g3ku.config.schema import MemoryToolsConfig

    return MemoryToolsConfig()


def test_built_user_prompt_carries_the_style_rule(tmp_path: Path) -> None:
    module = _module()
    manager = module.MemoryManager(tmp_path, _cfg())
    try:
        batch = module.MemoryBatch(
            op="write",
            items=[
                module.MemoryQueueRequest(
                    op="write",
                    decision_source="user",
                    payload_text="用户要求：结论放在最前面。",
                    created_at="2026-04-17T10:00:00+08:00",
                    request_id="write_style_1",
                )
            ],
        )
        prompt = manager._memory_agent_user_prompt(
            batch=batch,
            snapshot_text="---\nid:Ab12Cd\n2026/4/17-user：\n用户偏好：回复先给结论。\n",
            repair_reason="",
        )
        assert "用户偏好写成陈述句" in prompt
        assert "经验教训写成条件+要求" in prompt
        assert "方法论写成读取时机+触发条件" in prompt
    finally:
        manager.close()


def test_memory_agent_prompt_names_the_sticker_breadcrumb_shape() -> None:
    """`[已发表情包：…]` 的标签是三段键，提示词按同一形状教它抄。

    编号是投递道给的，要不要留在记忆正文里由提示词的写法规范决定；标签哪天改成两段，
    这一段就成了一句假指引，用户的逐张表态会静默退回按分类归纳。
    """
    text = _repo_file("main/prompts/memory_agent.md").read_text(encoding="utf-8")
    assert "已发表情包" in text
    assert "<包>/<分类>/<序号>" in text
    assert "不要收成分类名" in text

    marker = _repo_file("g3ku/stickers/marker.py").read_text(encoding="utf-8")
    assert 'delivered.append(f"{pack_key}/{value}/{sent_index}")' in marker


def test_auto_review_batches_index_skills_and_notes_instead_of_copying() -> None:
    """自动入队批次里读过的 skill / note 已经是现成文档：记忆只写索引，不抄正文。

    复核载荷会把整段回合的工具记录一并送达，`load_skill_context` / `memory_note`
    的输出很容易被整段抄进记忆，既挤占常驻行又与原文漂移；这条规则只提自动入队
    批次，用户显式要求记住的内容不受影响。
    """
    text = _repo_file("main/prompts/memory_agent.md").read_text(encoding="utf-8")
    assert "自动入队的复核批次" in text
    assert "不要把它们大段重复抄进记忆" in text
    assert "只给索引" in text


def test_pending_request_prompt_embeds_payload_text_without_json_escaping(tmp_path: Path) -> None:
    module = _module()
    manager = module.MemoryManager(tmp_path, _cfg())
    try:
        payload_text = (
            "[session_key] web:raw\n\n## 窗口回合 1\n\n[turn_id] turn-raw\n"
            "tool_records:\n--- tool record ---\n"
            'tool_name: exec\nstatus: success\narguments_text:\n{"command": "dir"}\n'
            "output_text:\nok\nassistant_text:\n回答"
        )
        batch = module.MemoryBatch(
            op="write",
            items=[
                module.MemoryQueueRequest(
                    op="write",
                    decision_source="self",
                    payload_text=payload_text,
                    created_at="2026-12-15T10:00:00+08:00",
                    request_id="write_raw_1",
                )
            ],
        )
        prompt = manager._memory_agent_user_prompt(
            batch=batch,
            snapshot_text="---\nid:Ab12Cd\n2026/12/15-self：\n测试规则。\n",
            repair_reason="",
        )
        assert '"request_id": "write_raw_1"' in prompt
        assert f"payload_text:\n{payload_text}" in prompt
        assert '\\"command\\"' not in prompt
        assert '{"command": "dir"}' in prompt
    finally:
        manager.close()
