from __future__ import annotations

import asyncio
import difflib
import hashlib
import inspect
import json
import os
import re
import secrets
import shutil
import sqlite3
import string
import threading
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, get_type_hints

from loguru import logger
from pydantic import BaseModel, ConfigDict, create_model

from g3ku.agent.file_locks import _release_file_lock, _try_acquire_file_lock
from g3ku.agent.markdown_memory import (
    CATEGORY_HANDLE_PREFIX,
    ORDINARY_HANDLE_PREFIX,
    MemoryEntry,
    compact_date,
    format_memory_entry,
    normalize_note_ref,
    note_file_name,
    note_handle,
    parse_memory_document,
    render_consolidation_block,
    split_consolidation_block,
    validate_memory_document,
)
from g3ku.agent.persona import PERSONA_NOTE_REF, persona_digest, persona_note_handle
from g3ku.config.live_runtime import get_runtime_config
from g3ku.jsonl import dumps_jsonl_line, jsonl_lines
from g3ku.providers.base import normalize_usage_payload
from g3ku.providers.chatmodels import build_chat_model
from g3ku.runtime.chunk_compression_plan import resolve_chunk_capacity
from g3ku.runtime.context.summarizer import estimate_tokens
from g3ku.security.content_policy import apply_content_policy
from main.prompts import load_prompt
from main.runtime.chat_backend import (
    ConfigChatBackend,
    build_actual_request_diagnostics,
    deepseek_reasoning_pad_required,
    resolve_send_model_context_window_info,
)
from main.runtime.model_route import (
    LEASE_OUTCOME_SUCCESS,
    RouteCandidateFilters,
    build_model_route_plan,
)
from main.runtime.send_token_preflight import estimate_runtime_provider_request_preview_tokens

# 记忆车道进程级模型路由源（balancer + 轻量回合控制器 + 并发控制器），由 runtime_service
# 构造时设置。记忆 worker 两进程各起一份，attempt 读它按当时上游健康动态选成员；缺席时
# 退回 build_chat_model 的固定顺序链（行为保持）。沿用 memory_scope_router 的进程全局模式。
_MEMORY_MODEL_ROUTE_SOURCE: Any = None


def set_memory_model_route_source(source: Any) -> None:
    global _MEMORY_MODEL_ROUTE_SOURCE
    _MEMORY_MODEL_ROUTE_SOURCE = source


def get_memory_model_route_source() -> Any:
    return _MEMORY_MODEL_ROUTE_SOURCE

# 只服务**入站文本**的两处：legacy import 的候选校验与存量迁移的剥离。新写路径的关系落在
# `note_ref` 列，渲染出来的是从名字派生的句柄，任何判据都不再扫正文里的 `ref:` / `见noteid:`。
_NOTE_REF_RE = re.compile(r"(?:\bref:|见noteid:)(?P<ref>[a-z0-9_]+)\b")
# `note_` + a reader handle. The memory block prints notes as `(note: n1a2b3)`, and models
# have read that literal `note` as part of the name, then written `note_n1a2b3` - which
# validation otherwise treats as a brand-new note. The write lanes resolve it back to the
# one note the handle names; only a handle that matches nothing is refused.
_HANDLE_TOKEN_RE = re.compile(
    rf"^[{re.escape(ORDINARY_HANDLE_PREFIX)}{re.escape(CATEGORY_HANDLE_PREFIX)}][0-9a-f]{{5}}$"
)
_HANDLE_SHAPED_NOTE_REF_RE = re.compile(rf"^note_({_HANDLE_TOKEN_RE.pattern[1:-1]})$")
# A note name quoted in prose (row body or note body). Ownership never comes from these
# tokens - the doctor uses them only to detect mentions no file answers.
_PROSE_NOTE_TOKEN_RE = re.compile(r"\bnote_[a-z0-9_]+\b")

# 模型看到的是带行号的正文（`18| 261018:...`），它抄 content 时会把这两段一起带回来。日期和
# 行号都由系统维护，正文里出现就是重影：`261018:261018:...`。剥掉比打回好——打回要模型再读一遍
# 整块，而这里能确定它抄的是哪一段。
_RENDERED_LINE_NUMBER_RE = re.compile(r"^\s*\d{1,4}\s*[|｜]\s*")
_RENDERED_DATE_PREFIX_RE = re.compile(r"^\s*\d{6}\s*[:：]\s*")


# 容量与 dream 节奏的运行时兜底。schema 默认值、`tools/memory_runtime/resource.yaml` 与这三处
# 读取必须同数：缺字段或程序化构造的配置对象只能落回这里，不能落回另一套旧数字。
_DEFAULT_DOCUMENT_MAX_CHARS = 96000
_DEFAULT_COMPRESS_TRIGGER_CHARS = 80000
_DEFAULT_COMPRESS_TARGET_CHARS = 56000
_DEFAULT_DREAM_TRIGGER_CHANGES = 100
_DEFAULT_DREAM_MIN_INTERVAL_SECONDS = 43200
_DEFAULT_DREAM_MAX_INTERVAL_SECONDS = 86400


def _config_int(source: Any, name: str, default: int) -> int:
    """One integer setting; a missing or unusable attribute reads as `default`.

    An explicit `0` is a value, not a gap: the dream interval fields use it to switch a
    rung off, so only a missing/`None` attribute may fall back.
    """

    raw = getattr(source, name, None)
    if raw is None:
        return int(default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return int(default)


def _document_max_chars(document: Any) -> int:
    return max(_config_int(document, "document_max_chars", _DEFAULT_DOCUMENT_MAX_CHARS) or _DEFAULT_DOCUMENT_MAX_CHARS, 1)


def _compress_trigger_chars(document: Any) -> int:
    return _config_int(document, "compress_trigger_chars", _DEFAULT_COMPRESS_TRIGGER_CHARS) or _DEFAULT_COMPRESS_TRIGGER_CHARS


def _compress_target_chars(document: Any) -> int:
    return _config_int(document, "compress_target_chars", _DEFAULT_COMPRESS_TARGET_CHARS) or _DEFAULT_COMPRESS_TARGET_CHARS


def _dream_trigger_changes(dream_cfg: Any) -> int:
    return max(_config_int(dream_cfg, "trigger_changes", _DEFAULT_DREAM_TRIGGER_CHANGES) or _DEFAULT_DREAM_TRIGGER_CHANGES, 1)


def _dream_min_interval_seconds(dream_cfg: Any) -> int:
    return max(_config_int(dream_cfg, "min_interval_seconds", _DEFAULT_DREAM_MIN_INTERVAL_SECONDS), 0)


def _dream_max_interval_seconds(dream_cfg: Any) -> int:
    # `max_interval_seconds=0` is the operator switch for "no time-only fallback" and must
    # survive an explicit zero.
    return max(_config_int(dream_cfg, "max_interval_seconds", _DEFAULT_DREAM_MAX_INTERVAL_SECONDS), 0)


def _revision_json_list(revision: Any, field_name: str) -> list[str]:
    try:
        values = json.loads(str((revision or {}).get(field_name) or "[]"))
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    return [str(item or "").strip() for item in values if str(item or "").strip()]


def _classify_dream_revision(revision: Any) -> tuple[list[str], list[str]]:
    """What one `memory_revisions` row contributes to the dream pending sets.

    Returns `(memory_ids, note_only_refs)`. A revision that touches any memory row
    contributes only those ids; its `changed_note_refs` are deliberately dropped, because
    counting both would charge one commit twice (the row and the note it owns are the same
    change). Only a revision with no memory-row change at all contributes note refs.

    Current ownership (`rows_by_id[...].note_ref`) is not consulted: it cannot explain a
    historical revision, and it is the other half of the double count.
    """

    memory_ids: list[str] = []
    for field_name in ("added_ids", "changed_ids", "retired_ids"):
        for memory_id in _revision_json_list(revision, field_name):
            if memory_id not in memory_ids:
                memory_ids.append(memory_id)
    if memory_ids:
        return memory_ids, []
    note_refs: list[str] = []
    for note_ref in _revision_json_list(revision, "changed_note_refs"):
        if note_ref not in note_refs:
            note_refs.append(note_ref)
    return [], note_refs


def _strip_note_ref_markers(text: str) -> str:
    """Drop the legacy in-text markers, then tidy the whitespace they leave behind."""
    normalized = str(text or "")
    if not _NOTE_REF_RE.search(normalized):
        return normalized
    stripped = _NOTE_REF_RE.sub("", normalized)
    return re.sub(r"[ \t]{2,}", " ", stripped).strip()
# 归并批次载荷里"本轮交来哪些记忆"的那几行，由 `_build_consolidation_payload` 自己渲染。


def _first_note_ref(text: str) -> str:
    """The note a piece of legacy memory text points at, if any (inbound text only)."""
    match = _NOTE_REF_RE.search(str(text or ""))
    return str(match.group("ref") or "").strip() if match else ""


def _note_anchor_span(body: str, anchor: str) -> tuple[int, int, list[int], str]:
    value = str(anchor or "").strip()
    if not value:
        return 0, 0, [], "anchor must not be empty"
    lines = str(body or "").splitlines(keepends=True)
    matches = [index for index, line in enumerate(lines) if line.strip() == value]
    if not matches:
        return 0, 0, [], f"anchor not found in note: {value}"
    if len(matches) > 1:
        return 0, 0, [index + 1 for index in matches], (
            f"anchor matches {len(matches)} lines; provide a unique line or section heading"
        )
    start = matches[0]
    heading = re.match(r"^(#{1,6})\s+", lines[start].strip())
    # One unique line means that line. Only a heading owns a section; letting a bullet
    # run to EOF made a one-line edit swallow the rest of the note.
    end = start + 1
    if heading:
        level = len(heading.group(1))
        end = len(lines)
        for index in range(start + 1, len(lines)):
            candidate = re.match(r"^(#{1,6})\s+", lines[index].strip())
            if candidate and len(candidate.group(1)) <= level:
                end = index
                break
    return start, end, [start + 1], ""


def _apply_note_edit_ops_to_body(
    body: str, *, ref: str, ops: list[dict[str, str]]
) -> tuple[str, list[dict[str, Any]]]:
    results: list[dict[str, Any]] = []
    current = str(body or "")
    for op_index, op in enumerate(list(ops or [])):
        old_text = str(op.get("old_text") or "")
        anchor = str(op.get("anchor") or "")
        new_text = str(op.get("new_text") or "")
        record: dict[str, Any] = {
            "note_ref": ref,
            "op_index": op_index,
            "old_text": old_text,
            "new_text": new_text,
        }
        if anchor:
            record["anchor"] = anchor
            lines = current.splitlines(keepends=True)
            start, end, candidates, error = _note_anchor_span(current, anchor)
            if error:
                record["applied"] = False
                record["error"] = error
                record["candidates"] = candidates
                results.append(record)
                continue
            original = "".join(lines[start:end])
            replacement = new_text
            if replacement and not replacement.endswith(("\n", "\r")):
                replacement += "\n"
            record["old_text"] = original
            record["anchor_scope_lines"] = end - start
            current = "".join(lines[:start]) + replacement + "".join(lines[end:])
            record["applied"] = True
            results.append(record)
            continue
        occurrences = current.count(old_text) if old_text else 0
        if occurrences == 0:
            record["applied"] = False
            record["error"] = f"old_text not found in note {ref}. Verify the note content."
        elif occurrences > 1:
            record["applied"] = False
            record["error"] = (
                f"old_text matches {occurrences} places in note {ref}; "
                "provide a longer old_text that matches exactly once"
            )
        else:
            current = current.replace(old_text, new_text, 1)
            record["applied"] = True
        results.append(record)
    return current, results


def entry_over_budget_error(*, entry: str, chars: int, limit: int, note_ref: str) -> str:
    """Field error for a staged entry whose body no longer fits one resident line.

    The identity and both counts belong here: this used to collapse into one
    `errors.batch` string carrying only the limit, so the agent had to guess which
    entry to fix and by how much.
    """
    if chars <= limit:
        return ""
    target = (
        f"细节交给 {note_ref}"
        if note_ref
        else "本条没有 note_ref：补 note_ref 并用 note_upserts 把细节交出去"
    )
    return (
        f"{entry} content is {chars} chars, the limit is {limit} (over by {chars - limit})；"
        f"{target}，正文只留触发条件 + 这套做法解决什么 + note 里有什么。"
    )


def entry_near_budget_warning(*, entry: str, chars: int, limit: int, note_ref: str) -> str:
    """Soft warning for an entry that fits the cap but not the entry-line shape.

    Priced at half the cap because that half is what the resident line is allowed to
    hold once the note carries the detail; an entry past it without a note is the shape
    that lets the frontdoor answer a long-term question from the summary alone.
    """
    shape_budget = max(int(limit or 0) // 2, 1)
    if note_ref or chars <= shape_budget:
        return ""
    return (
        f"{entry} content is {chars}/{limit} chars and has no note_ref；入口行预算约 "
        f"{shape_budget} 字，再写就装不下「触发条件 + note 里有什么」。把步骤、阈值、"
        "接口、清单交给 note（补 note_ref + note_upserts），正文只留入口。"
    )


def resolve_note_token(
    token: str,
    ordinary_names: set[str],
    category_names: set[str] | None = None,
) -> str:
    """Map the token a reader was shown back to the note file it stands for.

    The first character picks the tree: `n` is an ordinary note under `memory/notes/`,
    `c` is a category note under `memory/index/`, so one token cannot land in the wrong
    directory. A real file name still resolves: the writing lanes name their notes, and
    rows whose column already holds a name must stay readable. Unknown or ambiguous
    tokens come back unchanged so the caller answers "not found" instead of guessing.
    """
    normalized = str(token or "").strip()
    if not normalized:
        return normalized
    categories = set(category_names or ())
    if normalized in ordinary_names or normalized in categories:
        return normalized
    is_category = normalized[0] == CATEGORY_HANDLE_PREFIX
    if not is_category and normalized[0] != ORDINARY_HANDLE_PREFIX:
        return normalized
    pool = categories if is_category else ordinary_names
    matches = sorted(
        name for name in pool if note_handle(name, category=is_category) == normalized
    )
    if len(matches) == 1:
        return matches[0]
    return normalized

_REVIEW_REPORTED_TOOL_ID_CAP = 5000
# 复核载荷的工具记录渲染：失败记录保留入参与回执原文（防错规则的原料）；成功记录的
# 入参只留短预览，回执默认保留原文（文件内容、命令与送达回执可能只有回执里才有），
# 只有可复读的既有文档读取工具把回执压成短预览。
_REVIEW_TOOL_ARGUMENT_PREVIEW_CHARS = 400
_REVIEW_TOOL_REFERENCE_OUTPUT_PREVIEW_CHARS = 240
_REVIEW_REFERENCE_OUTPUT_TOOLS = frozenset({"memory_note", "load_skill_context"})
_REVIEW_COMPACT_OUTPUT_TOOLS = frozenset({"content_open", "exec", "send_message"})
_REVIEW_TOOL_RECORD_MARKER = "--- tool record ---"
# 纯文本载荷用行首标记分段；自由文本里撞上这些行首时加一个反斜杠，结构解析不靠运气。
_REVIEW_RESERVED_LINE_PREFIXES = (
    "## 窗口回合 ",
    "[turn_id] ",
    "user_messages:",
    "tool_records:",
    "assistant_text:",
    _REVIEW_TOOL_RECORD_MARKER,
)
# 轮次窗口默认 5 轮，攒不满就一直躺在缓冲里（活体实测 48 个会话压着 78 轮、最老 8 天
# 从未送达 memory agent），所以再加一条按龄出口。每 tick 最多倒 2 个会话是入队侧限速，
# 真正的节奏由队列消费侧每个 tick 一批拿着。
_REVIEW_STALE_FLUSH_MAX_AGE_SECONDS = 3600
_REVIEW_STALE_SWEEP_INTERVAL_SECONDS = 60.0
_REVIEW_STALE_FLUSH_SESSIONS_PER_SWEEP = 2
# 复核窗口入队前的拆片目标：链上最小声明窗口 × 这个比例（不写死绝对 token 数，
# 换模型或改窗口声明都自动跟着走）。
_MEMORY_WINDOW_SPLIT_RATIO = 0.5
# 容量压缩的牺牲上限：机器最多把「还能压短的那部分常驻字符」的 7/10 降级成摘要，
# 剩下 3/10（存活序尾部＝最常被点名的那批）永不被机器降级，也因此永远进不了归并候选。
# 分母只算 gain>0 的行：已压行占着字节却省不出字，用全量当分母会让预算先被它们吃光。
COMPRESSIBLE_SACRIFICE_SHARE_NUM = 7
COMPRESSIBLE_SACRIFICE_SHARE_DEN = 10

# 全量 dream 一轮要扫全部常驻行并逐份读 note，固定给 100 轮工具预算（上限，不随
# memory 角色 max_iterations 变化）；普通批次沿用后者。
_DREAM_ROUND_LIMIT = 100

# 主动提交（操作员/CEO 点名要记的）与复核冲刷（运行时按轮次/龄/压缩/边界倒出来的）
# 是两条车道：前者合批，后者恒单行。分类只有这一份判据。
_ACTIVE_TRIGGER_SOURCES = frozenset(
    {
        "memory_update_tool",
        "admin_ui_edit",
        "admin_ui_delete",
        "persona_settings",
    }
)
# 空闲封口的硬顶：连续主动流会一直续等空闲窗，到顶必须发车。
_ACTIVE_SEAL_MAX_SECONDS = 30
# 主动优先的公平例外：复核行等够这么久就插到主动前面，否则持续对话会把复核饿死。
_REVIEW_FAIRNESS_MAX_WAIT_SECONDS = 600
# 调用方读工具写回"被触及"计数时最多等锁多久：读路径不能被 worker 的事务压住。
_TOUCH_BUSY_TIMEOUT_SECONDS = 1.0
# 回流只填到压缩触发线以下，并给下一次写入留这么多字：顶满触发线会让每次提交都再排一轮归并。
_REFLUX_HEADROOM_CHARS = 2000


def _is_machine_reflux_row(row: Any) -> bool:
    """A reflux row is a settlement request, not a memory request: no payload, no model.

    It is kept out of the operator's queue readouts and out of batch collection; the worker
    settles and drops it at the start of its tick.
    """

    return str(getattr(row, "op", "") or "").strip().lower() == "reflux"


def _memory_request_lane(*, op: str, trigger_source: str) -> str:
    """Batching lane of one queue row: only `active` merges; every other lane is single.

    An unrecognized trigger source falls to `review` on purpose: a new enqueue door that
    forgets to register itself then loses merging instead of silently joining somebody
    else's batch.
    """
    normalized_op = str(op or "").strip().lower()
    if normalized_op in {"consolidate", "keyword_backfill", "reflux", "retired_edit"}:
        return "runtime"
    if normalized_op == "dream":
        return "dream"
    if str(trigger_source or "").strip() in _ACTIVE_TRIGGER_SOURCES:
        return "active"
    return "review"

# 增量里"这行不再有效"的小节标题；模型可见文案统一英文。
MEMORY_DELETED_HEADING = "Deleted memories:"
# 一批业务请求最多因"库装不下"被放回队列几次：每次都排一次归并在它前面。归并可能拒收
# 也可能整批失败，不设上限就是让这一批永远在"插归并→归并无效→再插归并"里自旋。
CAPACITY_REPLAY_LIMIT = 2

# 归并每批最多投递的候选条数。全量 300+ 条一次投递会超过模型输出上限（100 条约 5.5 万
# tokens），所以按固定片连续排完，不再按 `resident - target` 截前缀——截前缀会让尾部候选
# 永远轮不到。
_CONSOLIDATION_SLICE_SIZE = 80
_STAGED_DOCUMENT_UNSET = object()
# 记忆三类读面（队列 / 已处理批次 / 失败停车区）共用的载荷窗口，字符寻址，与
# g3ku/content/navigation 的 char 模式同词汇。存储不动：三份文件里仍是完整载荷，
# 回队、重建快照、审计都读原文，投影只发生在返回浏览器的那一份拷贝上。
# 首屏 4000 字符：抽屉正文的成本是排版，实盘一条 1.28MB 载荷让"点开一张卡片"占住主线程 2.9 秒。
# 一屏 20000 字符而不是导航车道的 128000：那一档是给模型读文件的，操作者面每屏只要排版得起。
_MEMORY_PAYLOAD_PREVIEW_CHARS = 4_000
_MEMORY_PAYLOAD_WINDOW_CHARS = 20_000
_DELETE_NOOP_RULE = (
    "delete batch may not use noop_reason; submit the resolved ids in deletes, "
    "or declare already_satisfied when the delete target is no longer in the snapshot"
)
_LEGACY_CLEANUP_RELATIVE_PATHS: tuple[str, ...] = (
    "memory/HISTORY.md",
    "memory/structured_current.jsonl",
    "memory/structured_history.jsonl",
    "memory/structured_state.json",
    "memory/sync_journal.jsonl",
    "memory/sync_state.json",
    "memory/audit.jsonl",
    "memory/pending_facts.jsonl",
    "memory/context_store",
)


@dataclass(slots=True)
class MemoryQueueRequest:
    op: str
    decision_source: str
    payload_text: str
    created_at: str
    request_id: str = ""
    trigger_source: str = ""
    session_key: str = ""
    # 节点道的写入出处：模型在任务节点里调 memory_update 时由运行时上下文带上。
    # 管理页的「来源」按它把请求指回具体节点；空串表示不是节点发起的。
    node_id: str = ""
    task_id: str = ""
    # 写入的域：global=全局记忆，private=该会话/任务的私有域；空串表示老行（按所在
    # manager 自己的域算）。`domain_key` 是管理面按域回跳用的域键。
    memory_domain: str = ""
    domain_key: str = ""
    # 空串由记忆 agent 选域；显式指定或隔离时钉住所选域，异步消费不能扩大权限。
    write_scope: str = ""
    status: str = "pending"
    processing_started_at: str = ""
    last_error_text: str = ""
    last_error_at: str = ""
    retry_after: str = ""
    # How many times this request was put back in the queue because the library had no room
    # for it. Rows written before this field existed read as 0.
    capacity_replay_count: int = 0
    # The candidate set a consolidate row was built from: retirement scope and the noop
    # gate both read this, because the block prints no ids to recover from its payload.
    consolidation_memory_ids: list[str] = field(default_factory=list)
    # The retired rows a retired-edit row was addressed to. The lane resolves them at
    # processing time, so a row that came back in the meantime can be re-routed.
    retired_memory_ids: list[str] = field(default_factory=list)
    # Operator asked to cancel a request that is already in flight. The running attempt
    # polls this between model rounds and aborts before committing; a pending request is
    # dropped outright instead.
    cancel_requested: bool = False


@dataclass(slots=True)
class MemoryBatch:
    op: str
    items: list[MemoryQueueRequest] = field(default_factory=list)


@dataclass(slots=True)
class MemoryPayloadClassification:
    decision_source: str
    memory_kind: str
    enqueue: bool
    replace_mode: str
    reason: str
    normalized_payload_text: str


@dataclass(slots=True)
class AutonomousReviewDecision:
    enqueue: bool
    reason: str
    decision_source: str
    memory_kind: str
    payload_text: str
    sampled: bool = False


class MemoryStrategyV2:
    _IGNORE_TRIGGER_SOURCES = {
        "pre_compression_flush",
        "session_boundary_flush",
    }
    _USER_IDENTITY_PATTERNS = (
        re.compile(r"(?:我叫|我的名字是|我来自|我住在|我的身份是)"),
        re.compile(
            r"\b(?:my name is|i live in|i'm based in|my role is|my identity is|i work on project|i work on the project)\b",
            re.IGNORECASE,
        ),
    )
    _USER_PREFERENCE_PATTERNS = (
        re.compile(r"(?:记住|请记住).*(?:以后|默认|优先|偏好|请用|不要用|总是|一律)"),
        re.compile(r"(?:以后|今后|默认|优先|偏好|请用中文|用中文回复|别用英文)"),
        re.compile(r"\b(?:prefer|default to|by default|from now on|always use|remember that)\b", re.IGNORECASE),
    )
    _USER_CONSTRAINT_PATTERNS = (
        re.compile(r"(?:记住|请记住).*(?:不要|别|必须|先|禁止)"),
        re.compile(r"(?:以后|今后|默认|始终|一律).*(?:不要|别|必须|先|禁止)"),
        re.compile(r"\b(?:from now on|going forward|always|never|by default|remember that)\b.*\b(?:must|do not|don't|never)\b", re.IGNORECASE),
    )
    _SELF_RULE_PATTERNS = (
        re.compile(r"\b(?:report|summarize|include|mention|record)\b", re.IGNORECASE),
        re.compile(r"(?:说明|汇总|报告|写明|包含|记录)"),
    )
    _SELF_TRANSIENT_PATTERNS = (
        re.compile(r"session boundary flush", re.IGNORECASE),
        re.compile(r"pre[-_ ]compression", re.IGNORECASE),
        re.compile(r"\b(?:runtime state|pause state|currently processing|still processing|in progress)\b", re.IGNORECASE),
        re.compile(r"\b(?:processing_started_at|retry_after|last_error_text|request_id|status=pending|status=processing)\b", re.IGNORECASE),
        re.compile(r"(?:会话边界|压缩前刷新|暂停态|正在处理中|仍在处理中|请求编号|重试时间)"),
    )
    _TASK_LOCAL_PATTERNS = (
        re.compile(r"\b(?:attached diff|this change|for this change|this task|this turn|for now|later|yet)\b", re.IGNORECASE),
        re.compile(r"\b(?:i'll do that later|i will do that later|don't run tests yet|do not run tests yet)\b", re.IGNORECASE),
        re.compile(r"\b(?:use the attached|wait for me to|i'll handle|i will handle)\b", re.IGNORECASE),
        re.compile(r"\b(?:right now|today|this command|this one|working on|debugging|currently debugging|currently working on)\b", re.IGNORECASE),
        re.compile(r"\b(?:repo root|bash for this one|for this command)\b", re.IGNORECASE),
        re.compile(r"(?:这个改动|这次改动|这个任务|这一轮|稍后|待会|先不要|附件 diff|附带 diff)"),
    )

    def __init__(self, config: Any):
        self.config = config
        self._review_interval_turns = max(int(getattr(config.queue, "review_interval_turns", 10) or 10), 1)
        self._document_max_chars = _document_max_chars(config.document)

    def classify_memory_payload(
        self,
        *,
        decision_source: str,
        payload_text: str,
        trigger_source: str = "",
        op: str = "write",
    ) -> MemoryPayloadClassification:
        normalized_source = "user" if str(decision_source or "").strip().lower() == "user" else "self"
        normalized_payload = str(payload_text or "").strip()
        normalized_trigger = str(trigger_source or "").strip().lower()
        if not normalized_payload:
            return MemoryPayloadClassification(
                decision_source=normalized_source,
                memory_kind="empty",
                enqueue=False,
                replace_mode="ignore",
                reason="empty_payload",
                normalized_payload_text="",
            )
        if normalized_source == "self" and self._should_ignore_self_memory(
            payload_text=normalized_payload,
            trigger_source=normalized_trigger,
        ):
            return MemoryPayloadClassification(
                decision_source="self",
                memory_kind="self_ignored",
                enqueue=False,
                replace_mode="ignore",
                reason="self_memory_ignored",
                normalized_payload_text=normalized_payload,
            )

        memory_kind = self._classify_kind(normalized_payload)
        if normalized_source == "self" and self._is_task_local_instruction(normalized_payload):
            memory_kind = "self_general"
        promoted_source = normalized_source
        if normalized_source == "self" and memory_kind.startswith("user_"):
            promoted_source = "user"
        elif normalized_source == "user" and memory_kind.startswith("self_"):
            memory_kind = "user_general"

        return MemoryPayloadClassification(
            decision_source=promoted_source,
            memory_kind=memory_kind,
            enqueue=True,
            replace_mode=self._replace_mode(memory_kind=memory_kind, op=op),
            reason="classified",
            normalized_payload_text=normalized_payload,
        )

    def should_enqueue_autonomous_review(
        self,
        *,
        session_key: str,
        turn_id: str,
        user_messages: list[str],
        assistant_text: str,
    ) -> AutonomousReviewDecision:
        normalized_user_messages = [str(item or "").strip() for item in list(user_messages or []) if str(item or "").strip()]
        normalized_assistant = str(assistant_text or "").strip()
        parts = list(normalized_user_messages)
        if normalized_assistant:
            parts.append(normalized_assistant)
        payload_text = "\n".join(parts).strip()
        if not payload_text:
            return AutonomousReviewDecision(
                enqueue=False,
                reason="empty_turn",
                decision_source="self",
                memory_kind="empty",
                payload_text="",
                sampled=False,
            )

        direct_user = self.classify_memory_payload(
            decision_source="self",
            payload_text="\n".join(normalized_user_messages).strip(),
            trigger_source=f"autonomous_review:{str(turn_id or '').strip()}",
        )
        if direct_user.enqueue and direct_user.decision_source == "user":
            return AutonomousReviewDecision(
                enqueue=True,
                reason="direct_user_memory",
                decision_source=direct_user.decision_source,
                memory_kind=direct_user.memory_kind,
                payload_text=payload_text,
                sampled=False,
            )

        if len(payload_text) < 24:
            return AutonomousReviewDecision(
                enqueue=False,
                reason="turn_too_small",
                decision_source="self",
                memory_kind="self_general",
                payload_text=payload_text,
                sampled=False,
            )

        sampled = self._sample_review_window(session_key=session_key, turn_id=turn_id)
        if not sampled:
            return AutonomousReviewDecision(
                enqueue=False,
                reason="outside_review_window",
                decision_source="self",
                memory_kind="self_general",
                payload_text=payload_text,
                sampled=False,
            )

        classification = self.classify_memory_payload(
            decision_source="self",
            payload_text=payload_text,
            trigger_source=f"autonomous_review:{str(turn_id or '').strip()}",
        )
        return AutonomousReviewDecision(
            enqueue=classification.enqueue,
            reason="sampled_review_window",
            decision_source=classification.decision_source,
            memory_kind=classification.memory_kind,
            payload_text=classification.normalized_payload_text,
            sampled=True,
        )

    def prioritize_existing_entries(self, entries: list[MemoryEntry]) -> list[MemoryEntry]:
        ranked: list[tuple[int, int, MemoryEntry]] = []
        for index, entry in enumerate(list(entries or [])):
            classification = self.classify_memory_payload(
                decision_source=str(entry.source or "").strip(),
                payload_text=str(entry.summary or "").strip(),
                trigger_source="memory_snapshot",
            )
            score = self._priority_score(classification.memory_kind)
            if not classification.enqueue:
                score = -100
            ranked.append((score, index, entry))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [entry for _score, _index, entry in ranked]

    def prompt_strategy_snapshot(self, *, batch: MemoryBatch, snapshot_text: str) -> dict[str, Any]:
        existing_entries = parse_memory_document(snapshot_text)
        prioritized_existing = self.prioritize_existing_entries(existing_entries)
        incoming = [
            asdict(
                self.classify_memory_payload(
                    decision_source=item.decision_source,
                    payload_text=item.payload_text,
                    trigger_source=item.trigger_source,
                    op=item.op,
                )
            )
            for item in batch.items
        ]
        return {
            "review_sampling_window": f"1/{self._review_interval_turns} hashed turns unless direct user memory is detected",
            "direct_user_upgrade": [
                "stable identity",
                "stable preference/default",
                "durable workflow constraint",
            ],
            "ignored_self_memory": [
                "session boundary flush",
                "pre-compression payloads",
                "transient runtime or pause state",
            ],
            "near_limit_retention_order": [
                "user identity and hard constraints",
                "user preferences/defaults and long-lived project facts",
                "self workflow rules that still generalize",
                "self transient notes are pruned first",
            ],
            "replace_vs_delete_boundary": {
                "replace_existing": "same user slot or durable rule changed in place",
                "delete_existing": "entry is obsolete without a replacement value",
            },
            "document_max_chars": self._document_max_chars,
            "incoming_classifications": incoming,
            "prioritized_existing_summaries": [str(entry.summary or "") for entry in prioritized_existing[:8]],
        }

    def _classify_kind(self, payload_text: str) -> str:
        if self._is_task_local_instruction(payload_text):
            return "self_general"
        if self._matches_any(self._USER_IDENTITY_PATTERNS, payload_text):
            return "user_identity"
        if self._matches_any(self._USER_PREFERENCE_PATTERNS, payload_text):
            return "user_preference"
        if self._matches_any(self._USER_CONSTRAINT_PATTERNS, payload_text):
            return "user_constraint"
        if self._matches_any(self._SELF_TRANSIENT_PATTERNS, payload_text):
            return "self_transient"
        if self._matches_any(self._SELF_RULE_PATTERNS, payload_text):
            return "self_rule"
        return "self_general"

    def _should_ignore_self_memory(self, *, payload_text: str, trigger_source: str) -> bool:
        if str(trigger_source or "").strip().lower() in self._IGNORE_TRIGGER_SOURCES:
            return True
        stripped = str(payload_text or "").strip()
        if not stripped:
            return True
        if stripped.startswith("[") and '"role"' in stripped and '"content"' in stripped:
            return True
        return self._matches_any(self._SELF_TRANSIENT_PATTERNS, stripped)

    def _is_task_local_instruction(self, payload_text: str) -> bool:
        stripped = str(payload_text or "").strip()
        if not stripped:
            return False
        if self._matches_any(self._TASK_LOCAL_PATTERNS, stripped):
            return True
        # Temporary test-deferral or patch-routing instructions are task-local even if they
        # contain "don't" or "please use", so they must not become durable user memory.
        if re.search(r"\b(?:run tests?|use)\b", stripped, re.IGNORECASE) and re.search(
            r"\b(?:later|yet|attached diff|this change|this command|this one)\b",
            stripped,
            re.IGNORECASE,
        ):
            return True
        if re.search(r"\b(?:debugging|working on)\b", stripped, re.IGNORECASE) and re.search(
            r"\b(?:right now|today|currently|this)\b",
            stripped,
            re.IGNORECASE,
        ):
            return True
        return False

    def _replace_mode(self, *, memory_kind: str, op: str) -> str:
        if str(op or "").strip().lower() == "delete":
            return "delete_existing"
        if memory_kind in {"user_identity", "user_preference", "user_constraint", "self_rule"}:
            return "replace_existing"
        if memory_kind == "self_ignored":
            return "ignore"
        return "append_or_merge"

    @staticmethod
    def _priority_score(memory_kind: str) -> int:
        score_map = {
            "user_identity": 500,
            "user_constraint": 450,
            "user_preference": 400,
            "user_general": 320,
            "self_rule": 220,
            "self_general": 120,
            "self_transient": -20,
            "self_ignored": -100,
            "empty": -200,
        }
        return int(score_map.get(memory_kind, 100))

    def _sample_review_window(self, *, session_key: str, turn_id: str) -> bool:
        sample_key = f"{str(session_key or '').strip()}:{str(turn_id or '').strip()}".encode("utf-8")
        digest = hashlib.sha1(sample_key).hexdigest()
        return int(digest[:8], 16) % self._review_interval_turns == 0

    @staticmethod
    def _matches_any(patterns: tuple[Any, ...], payload_text: str) -> bool:
        return any(pattern.search(str(payload_text or "")) for pattern in patterns)
def _strip_schema_titles(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _strip_schema_titles(value) for key, value in node.items() if key != "title"}
    if isinstance(node, list):
        return [_strip_schema_titles(item) for item in node]
    return node


def _memory_tool_validator(fn: Callable[..., Any], model_name: str) -> type[BaseModel]:
    """Build the argument validator straight from the handler signature.

    The field defaults come from the signature, so an omitted optional stays optional
    and a bare parameter stays required; nothing has to be kept in sync by hand.
    """
    hints = get_type_hints(fn)
    fields: dict[str, tuple[Any, Any]] = {}
    for name, parameter in inspect.signature(fn).parameters.items():
        fields[name] = (
            hints.get(name, Any),
            ... if parameter.default is inspect.Parameter.empty else parameter.default,
        )
    return create_model(model_name, **fields)


@dataclass(frozen=True, slots=True)
class _MemoryTool:
    name: str
    description: str
    parameters: dict[str, Any]
    validator: type[BaseModel]
    handler: Callable[..., Any]

    @property
    def args(self) -> dict[str, Any]:
        return dict(self.parameters.get("properties") or {})

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def invoke(self, args: dict[str, Any]) -> Any:
        validated = self.validator.model_validate(dict(args or {}))
        return self.handler(**validated.model_dump())


def _build_memory_tool(*, name: str, fn: Callable[..., Any]) -> _MemoryTool:
    validator = _memory_tool_validator(fn, name)
    parameters = _strip_schema_titles(validator.model_json_schema())
    parameters.pop("description", None)
    return _MemoryTool(
        name=name,
        description=inspect.cleandoc(str(fn.__doc__ or "")).strip(),
        parameters=parameters,
        validator=validator,
        handler=fn,
    )



def coerce_memory_line(value: object) -> tuple[int, str]:
    """A memory line is a 1-based whole number, written the way the block shows it."""

    text = str(value if value is not None else "").strip()
    if not text:
        return 0, "line must not be empty"
    try:
        number = int(text)
    except ValueError:
        return 0, "line must be a whole number"
    if number < 1:
        return 0, "line must be 1 or greater"
    return number, ""


_NGRAM_PUNCTUATION_RE = re.compile(r"[\s，。；：、,.;:!?！？\"'`“”‘’（）()\[\]【】<>《》|—\-_~*#/\\]+")


def _char_ngrams(text: str, size: int = 4) -> set[str]:
    """Character n-grams of a memory line, punctuation and spacing removed.

    Chinese memory lines carry no word boundaries, so overlap is measured on characters.
    """
    compact = _NGRAM_PUNCTUATION_RE.sub("", str(text or "")).lower()
    if len(compact) < size:
        return {compact} if compact else set()
    return {compact[index : index + size] for index in range(len(compact) - size + 1)}


@dataclass(slots=True)
class _MemoryToolSession:
    snapshot_text: str
    notes_dir: Path
    index_dir: Path | None = None
    batch_op: str = ""
    # The char budget the staged entries are priced against, read from config at session
    # build: the cap is what forces an entry line to stay an entry line.
    summary_max_chars: int = 300
    staged_document: object = _STAGED_DOCUMENT_UNSET
    staged_notes: dict[str, str] = field(default_factory=dict)
    applied_batch: dict[str, Any] | None = None
    apply_batch_count: int = 0
    confirm_count: int = 0
    # True only between a preview the model was handed and the next submission. It is what
    # tells the tool whether the new preview replaced one the model has already read.
    previewed: bool = False
    # Refs this submission auto-corrected. Returned with the staged batch so the model
    # learns the caller's name was wrong without spending a whole repair round on it.
    corrections: list[dict[str, str]] = field(default_factory=list)
    # Live ownership lookup for the note-claim gate: a note_upserts ref with no owner
    # and no claim in this batch would land as a file nothing references - the exact
    # shape the orphan sweep once reaped seconds after writing it. Queried per call so
    # a later batch in the same turn sees the ownership earlier batches created.
    owned_note_refs_fn: Callable[[], set[str]] | None = None
    # Dream runs without a cluster scope: these two only rebuild the request payload
    # the session was opened from (preview and settlement still key off base_revision).
    dream_base_revision: int = 0
    dream_scope_key: str = ""
    dream_request_id: str = ""
    dream_phase: str = ""
    dream_group_id: str = ""
    dream_plan: dict[str, Any] | None = None
    allowed_memory_ids: set[str] = field(default_factory=set)
    allowed_note_refs: set[str] = field(default_factory=set)
    # Adds in the staged batch that look like an existing resident row. The hint rides the
    # apply_batch reply; the batch also needs a confirm so the model can turn the add into a
    # rewrite before it lands.
    similar_add_hits: list[str] = field(default_factory=list)

    def resident_line_texts(self) -> list[str]:
        """The resident block as `[line text]` pairs, read the way the model reads it."""
        pairs: list[str] = []
        for index, raw in enumerate(str(self.snapshot_text or "").splitlines(), start=1):
            text = raw.strip()
            if not text:
                continue
            body = text.split(":", 1)[1] if ":" in text[:8] else text
            body = body.rsplit(" (note:", 1)[0]
            pairs.append(f"{index}\t{body}")
        return pairs

    def similar_resident_lines(self, text: str, *, limit: int = 3, threshold: float = 0.6) -> list[tuple[int, float]]:
        """Resident lines whose wording overlaps `text` most, as `(line, score)`."""
        grams = _char_ngrams(text)
        if not grams:
            return []
        scored: list[tuple[int, float]] = []
        for entry in self.resident_line_texts():
            line_text, _, body = entry.partition("\t")
            other = _char_ngrams(body)
            if not other:
                continue
            union = len(grams | other)
            if not union:
                continue
            score = len(grams & other) / union
            if score >= threshold:
                scored.append((int(line_text), score))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[:limit]

    def note_directories(self) -> list[Path]:
        return [self.index_dir, self.notes_dir] if self.index_dir is not None else [self.notes_dir]

    def _note_exists(self, ref: str) -> bool:
        return any((directory / note_file_name(ref)).exists() for directory in self.note_directories())

    def read_document(self) -> str:
        if self.staged_document is _STAGED_DOCUMENT_UNSET:
            return str(self.snapshot_text or "")
        return str(self.staged_document or "")

    def read_note(self, ref: str) -> str:
        normalized = str(ref or "").strip()
        if not normalized:
            raise ValueError("note ref is required")
        if normalized in self.staged_notes:
            return self.staged_notes[normalized]
        note_file_name(normalized)
        if normalized in {PERSONA_NOTE_REF, persona_note_handle()}:
            persona_path = self.notes_dir / note_file_name(PERSONA_NOTE_REF)
            if persona_path.exists():
                return persona_path.read_text(encoding="utf-8")
            raise FileNotFoundError(f"memory note not found: {normalized} (persona note is unset)")
        ordinary_names = {path.stem for path in self.notes_dir.glob("*.md")} | set(self.staged_notes)
        category_names = {path.stem for path in self.index_dir.glob("*.md")} if self.index_dir is not None else set()
        normalized = resolve_note_token(normalized, ordinary_names, category_names)
        if normalized in self.staged_notes:
            return self.staged_notes[normalized]
        # Category notes live in their own directory and are readable from the ordinary
        # lane: a stale category description is fixed here, only retiring happens elsewhere.
        for directory in self.note_directories():
            path = directory / note_file_name(normalized)
            if path.exists():
                return path.read_text(encoding="utf-8")
        raise FileNotFoundError(f"memory note not found: {normalized}")

    def _note_handle_resolution(self, handle: str) -> str:
        """The single note whose reader handle is `handle`, or empty when none/many match."""
        ordinary_names = {path.stem for path in self.notes_dir.glob("*.md")} | set(self.staged_notes)
        category_names = (
            {path.stem for path in self.index_dir.glob("*.md")} if self.index_dir is not None else set()
        )
        matches = [
            name for name in sorted(ordinary_names) if note_handle(name) == handle
        ] + [
            name for name in sorted(category_names) if note_handle(name, category=True) == handle
        ]
        return matches[0] if len(matches) == 1 else ""

    def _normalize_note_ref(self, ref: str, *, field: str) -> str:
        """Resolve a read handle used as a note ref and record the correction.

        The memory block prints notes as `(note: n1a2b3)`. A model that copies the literal
        `note` into the name writes `note_n1a2b3`; the bare handle is the same mistake
        without the prefix. Both are corrected here instead of costing a repair round.
        The persona is the fixed case: its handle always means the reserved note. An
        unresolvable handle-shaped ref is left for `_unresolved_note_ref_hint` to refuse -
        accepting it would create a note nothing references.
        """
        candidate = str(ref or "").strip()
        match = _HANDLE_SHAPED_NOTE_REF_RE.fullmatch(candidate)
        handle = match.group(1) if match else candidate
        if (
            candidate in {PERSONA_NOTE_REF, persona_note_handle(), f"note_{PERSONA_NOTE_REF}"}
            or handle == persona_note_handle()
        ):
            corrected = PERSONA_NOTE_REF
        elif match and self._note_exists(candidate):
            # The note itself is really named like a handle; a real ref wins over guessing.
            corrected = candidate
        elif _HANDLE_TOKEN_RE.fullmatch(handle):
            corrected = self._note_handle_resolution(handle)
            if not corrected and match:
                # A legacy note may itself be named exactly like the handle; a real file
                # name is still a valid ref even without the `note_` prefix.
                for directory in (self.notes_dir, self.index_dir):
                    if directory is not None and (directory / note_file_name(handle)).exists():
                        corrected = handle
                        break
        else:
            corrected = candidate
        if not corrected:
            return candidate
        if corrected != candidate:
            self.corrections.append({"field": field, "from": candidate, "to": corrected})
        return corrected

    def _unresolved_note_ref_hint(self, ref: str) -> str:
        """Field error for a `note_<handle>` ref whose handle matches no existing note."""
        candidate = str(ref or "").strip()
        if not _HANDLE_SHAPED_NOTE_REF_RE.fullmatch(candidate):
            return ""
        return (
            f"{candidate} is not a note name and its handle matches no existing note. "
            "Use the note ref shown in the existing note list."
        )

    def _correction_warnings(self) -> list[str]:
        return [
            f"{item['field']} used {item['from']!r}, which is not a note name; "
            f"auto-corrected to {item['to']!r}. The batch uses {item['to']!r}."
            for item in self.corrections
        ]

    def write_document(self, content: str) -> str:
        self.staged_document = str(content or "")
        return "document staged"

    def write_note(self, ref: str, content: str) -> str:
        normalized = str(ref or "").strip()
        note_file_name(normalized)
        self.staged_notes[normalized] = str(content or "")
        return f"note staged: {normalized}"

    def batch_has_mutation(self) -> bool:
        """True when the staged batch would change anything durable.

        Note writes count: `note_upserts` / `note_edits` land as real file writes, so a
        batch that only touches notes is a mutating batch and goes through the same
        preview -> confirm gate. Leaving them out here let a pure-note batch skip the
        gate entirely - the incident where a persona upsert was refused at confirm as
        "changes nothing", then overwritten by a garbage resubmit that landed silently.
        """
        payload = dict(self.applied_batch or {})
        return bool(
            list(payload.get("adds") or [])
            or list(payload.get("rewrites") or [])
            or list(payload.get("deletes") or [])
            or dict(payload.get("note_upserts") or {})
            or dict(payload.get("note_edits") or {})
            or list(payload.get("note_section_updates") or [])
            or list(payload.get("note_deletes") or [])
        )

    def batch_needs_confirm(self) -> bool:
        """True when the staged batch removes or overwrites content no later read recovers.

        Adds and row rewrites land without the preview -> confirm round: a rewrite keeps its
        previous body in the ledger, and an add only appends. Deletes and every note write
        replace or remove existing content, so they still go through the read-back gate.
        """
        payload = dict(self.applied_batch or {})
        return bool(
            list(payload.get("deletes") or [])
            or dict(payload.get("note_upserts") or {})
            or dict(payload.get("note_edits") or {})
            or list(payload.get("note_section_updates") or [])
            or list(payload.get("note_deletes") or [])
            or list(self.similar_add_hits or [])
        )

    def confirm_batch(self) -> dict[str, Any]:
        """Commit gate for batches that remove or overwrite existing content.

        The model reads its own edit back as a line diff before it commits, so a wrong
        line number is caught here instead of becoming a legal write to the wrong memory.
        Deletes and note-only batches (note_upserts / note_edits / note_section_updates -
        their read-back lives in the preview's `notes_changed` summary) are the batches
        that need it. Adds and row rewrites keep their previous body in the ledger and land
        without this call. A zero-change batch (noop_reason / already_satisfied) skips the
        round entirely - there is nothing to review. Resubmitting stages a new payload and
        clears this flag, so the diff the model confirmed is always the diff that lands.
        """
        if not isinstance(self.applied_batch, dict):
            return {"ok": False, "errors": {"batch": "stage a batch before confirming"}}
        if not self.batch_has_mutation():
            return {"ok": False, "errors": {"batch": "this batch changes nothing; it needs no confirmation"}}
        if self.confirm_count:
            return {"ok": False, "errors": {"batch": "this batch is already confirmed"}}
        self.confirm_count = 1
        return {"ok": True, "status": "batch_confirmed"}

    def apply_batch(
        self,
        *,
        adds: list[dict[str, Any]] | None = None,
        rewrites: list[dict[str, Any]] | None = None,
        deletes: list[int | dict[str, Any]] | None = None,
        delete_reasons: list[dict[str, Any]] | None = None,
        note_upserts: dict[str, str] | None = None,
        note_edits: dict[str, list[dict[str, str]]] | None = None,
        note_section_updates: list[dict[str, Any]] | None = None,
        note_deletes: list[str] | None = None,
        inspired_lines: list[int] | None = None,
        inspired_memory_ids: list[str] | None = None,
        noop_reason: str | None = None,
        already_satisfied: str | None = None,
    ) -> dict[str, Any]:
        errors: dict[str, str] = {}
        normalized_adds: list[dict[str, str]] = []
        normalized_rewrites: list[dict[str, Any]] = []
        normalized_deletes: list[int] = []
        normalized_delete_reasons: list[dict[str, Any]] = []
        normalized_note_upserts: dict[str, str] = {}
        normalized_note_edits: dict[str, list[dict[str, str]]] = {}
        normalized_note_section_updates: list[dict[str, Any]] = []
        normalized_inspired_lines: list[int] = []
        normalized_inspired_memory_ids: list[str] = []
        normalized_note_deletes: list[str] = []
        budget_rows: list[dict[str, Any]] = []
        budget_warnings: list[str] = []
        shape_warnings: list[str] = []
        self.similar_add_hits = []

        def price(entry: str, content: str, note_ref: str) -> None:
            """Charge one staged body against the resident-line budget, once per entry."""
            if not content:
                return
            over = entry_over_budget_error(
                entry=entry,
                chars=len(content),
                limit=self.summary_max_chars,
                note_ref=note_ref,
            )
            if over:
                errors[f"{entry}.content"] = over
                return
            near = entry_near_budget_warning(
                entry=entry,
                chars=len(content),
                limit=self.summary_max_chars,
                note_ref=note_ref,
            )
            if near:
                budget_warnings.append(near)
            budget_rows.append(
                {
                    "entry": entry,
                    "chars": len(content),
                    "limit": self.summary_max_chars,
                    "note_ref": note_ref,
                }
            )

        normalized_noop_reason = str(noop_reason or "").strip()
        normalized_already_satisfied = str(already_satisfied or "").strip()
        self.corrections.clear()

        raw_adds = list(adds or [])
        if not isinstance(raw_adds, list):
            errors["adds"] = "adds must be a list"
        else:
            for index, item in enumerate(raw_adds):
                if not isinstance(item, dict):
                    errors[f"adds[{index}]"] = "add item must be an object"
                    continue
                content = str(item.get("content") or "").strip()
                minimal_memory = str(item.get("minimal_memory") or "").strip()
                decision_source = str(item.get("decision_source") or "").strip().lower()
                note_ref = self._normalize_note_ref(
                    str(item.get("note_ref") or "").strip(),
                    field=f"adds[{index}].note_ref",
                )
                if not content:
                    errors[f"adds[{index}].content"] = "content must not be empty"
                if content and not minimal_memory:
                    errors[f"adds[{index}].minimal_memory"] = "minimal_memory must not be empty"
                if minimal_memory and ("\n" in minimal_memory or "\r" in minimal_memory):
                    errors[f"adds[{index}].minimal_memory"] = (
                        "minimal_memory must be a single line; put the detail in note_upserts"
                    )
                if decision_source not in {"user", "self"}:
                    errors[f"adds[{index}].decision_source"] = "decision_source must be user or self"
                if note_ref == PERSONA_NOTE_REF:
                    errors[f"adds[{index}].note_ref"] = (
                        "the persona note is reserved for persona updates; "
                        "ordinary memories cannot attach it"
                    )
                elif note_ref:
                    hint = self._unresolved_note_ref_hint(note_ref)
                    if hint:
                        errors[f"adds[{index}].note_ref"] = hint
                if content:
                    price(f"adds[{index}]", content, note_ref)
                if content and minimal_memory and decision_source in {"user", "self"}:
                    normalized_adds.append(
                        {
                            "content": content,
                            "minimal_memory": minimal_memory,
                            "decision_source": decision_source,
                            "note_ref": note_ref,
                        }
                    )

        raw_rewrites = list(rewrites or [])
        if not isinstance(raw_rewrites, list):
            errors["rewrites"] = "rewrites must be a list"
        else:
            for index, item in enumerate(raw_rewrites):
                if not isinstance(item, dict):
                    errors[f"rewrites[{index}]"] = "rewrite item must be an object"
                    continue
                line, line_error = coerce_memory_line(item.get("line"))
                content = str(item.get("content") or "").strip()
                minimal_supplied = "minimal_memory" in item and item.get("minimal_memory") is not None
                minimal_memory = str(item.get("minimal_memory") or "").strip() if minimal_supplied else ""
                note_ref = self._normalize_note_ref(
                    str(item.get("note_ref") or "").strip(),
                    field=f"rewrites[{index}].note_ref",
                )
                if line_error:
                    errors[f"rewrites[{index}].line"] = line_error
                if not content:
                    errors[f"rewrites[{index}].content"] = "content must not be empty"
                if content and minimal_supplied and not minimal_memory:
                    errors[f"rewrites[{index}].minimal_memory"] = "minimal_memory must not be empty"
                if minimal_memory and ("\n" in minimal_memory or "\r" in minimal_memory):
                    errors[f"rewrites[{index}].minimal_memory"] = (
                        "minimal_memory must be a single line; put the detail in note_upserts"
                    )
                if note_ref == PERSONA_NOTE_REF:
                    errors[f"rewrites[{index}].note_ref"] = (
                        "the persona note is reserved for persona updates; "
                        "ordinary memories cannot attach it"
                    )
                elif note_ref:
                    hint = self._unresolved_note_ref_hint(note_ref)
                    if hint:
                        errors[f"rewrites[{index}].note_ref"] = hint
                if line and content:
                    price(f"rewrites[{index}] (line {line})", content, note_ref)
                    normalized_rewrites.append(
                        {
                            "line": line,
                            "content": content,
                            "minimal_memory": minimal_memory if minimal_supplied else None,
                            "note_ref": note_ref,
                        }
                    )

        def _normalize_delete_reason(item: object, field: str) -> dict[str, Any] | None:
            if not isinstance(item, dict):
                errors[field] = "delete reason must be an object"
                return None
            line, line_error = coerce_memory_line(item.get("line"))
            reason = str(item.get("reason") or "").strip()
            basis = str(item.get("authority_basis") or "").strip().lower()
            evidence = str(item.get("evidence") or "").strip()
            replacement_raw = item.get("replacement_line")
            replacement_line = 0
            if replacement_raw is not None and str(replacement_raw).strip():
                replacement_line, replacement_error = coerce_memory_line(replacement_raw)
                if replacement_error:
                    errors[f"{field}.replacement_line"] = replacement_error
            if line_error:
                errors[f"{field}.line"] = line_error
            if not reason:
                errors[f"{field}.reason"] = "reason must not be empty"
            if basis not in {"explicit_supersession", "newer_timestamp", "duplicate", "operator_request"}:
                errors[f"{field}.authority_basis"] = (
                    "authority_basis must be explicit_supersession, newer_timestamp, duplicate, or operator_request"
                )
            if item.get("scope_match") is not True:
                errors[f"{field}.scope_match"] = "scope_match must be true (or false to drop this delete)"
            if basis in {"explicit_supersession", "newer_timestamp", "duplicate"} and not replacement_line:
                errors[f"{field}.replacement_line"] = "replacement_line is required for this authority_basis"
            if basis in {"explicit_supersession", "duplicate"} and not evidence:
                errors[f"{field}.evidence"] = "evidence must not be empty for this authority_basis"
            if line and reason and basis and item.get("scope_match") is True:
                return {
                    "line": line,
                    "reason": reason,
                    "replacement_line": replacement_line or None,
                    "authority_basis": basis,
                    "scope_match": True,
                    "evidence": evidence,
                }
            return None

        raw_deletes = list(deletes or [])
        seen_delete_lines: set[int] = set()
        for index, item in enumerate(raw_deletes):
            if isinstance(item, dict):
                line, line_error = coerce_memory_line(item.get("line"))
                if line_error:
                    errors[f"deletes[{index}].line"] = line_error
                    continue
                if item.get("scope_match") is False:
                    # 判不同 scope 的那条 delete 不落地：整批打回会把同组其它成员一起拖下水。
                    shape_warnings.append(f"delete for line {line} dropped: scope_match=false")
                    continue
                if line in seen_delete_lines:
                    errors[f"deletes[{index}].line"] = "duplicate delete line"
                    continue
                seen_delete_lines.add(line)
                normalized_deletes.append(line)
                normalized = _normalize_delete_reason(item, f"deletes[{index}]")
                if normalized is not None:
                    normalized_delete_reasons.append(normalized)
            else:
                line, line_error = coerce_memory_line(item)
                if line_error:
                    errors[f"deletes[{index}]"] = line_error
                    continue
                if line in seen_delete_lines:
                    errors[f"deletes[{index}]"] = "duplicate delete line"
                    continue
                seen_delete_lines.add(line)
                normalized_deletes.append(line)

        if delete_reasons is not None and not isinstance(delete_reasons, list):
            errors["delete_reasons"] = "delete_reasons must be a list"
        else:
            seen_reason_lines = {item["line"] for item in normalized_delete_reasons}
            for index, item in enumerate(list(delete_reasons or [])):
                normalized = _normalize_delete_reason(item, f"delete_reasons[{index}]")
                if normalized is None:
                    continue
                line = normalized["line"]
                if line in seen_reason_lines:
                    errors[f"delete_reasons[{index}].line"] = "duplicate delete reason line"
                    continue
                seen_reason_lines.add(line)
                normalized_delete_reasons.append(normalized)
            delete_lines = set(normalized_deletes)
            reason_lines = {item["line"] for item in normalized_delete_reasons}
            if delete_lines != reason_lines:
                shape_warnings.append(
                    "every deleted line should have exactly one matching delete reason: "
                    f"deleted lines {sorted(delete_lines)} vs reason lines {sorted(reason_lines)}"
                )
            if normalized_delete_reasons and not delete_lines:
                shape_warnings.append("delete_reasons were supplied without deletes")

        rewrite_lines = {int(item.get("line") or 0) for item in normalized_rewrites}
        both_lines = sorted(set(normalized_deletes) & rewrite_lines)
        if both_lines:
            errors["batch"] = (
                f"lines {both_lines} are both deleted and rewritten; keep the delete or the rewrite, not both"
            )

        raw_note_upserts = dict(note_upserts or {})
        if not isinstance(raw_note_upserts, dict):
            errors["note_upserts"] = "note_upserts must be an object"
        else:
            # A note exists in the block only through a row's `note_ref` column, so an
            # upsert whose ref no row owns is a write into the void: the model pays for
            # the body, nothing ever renders the handle, and before the sweep kept
            # unowned files the same commit deleted the note it had just written
            # (2026-11-11 story-series benchmarks). Ownership must therefore be
            # established in the same breath as the write: either some row already owns
            # the ref, or an add/rewrite in this batch claims it.
            claimed_note_refs = {
                str(item.get("note_ref") or "").strip()
                for item in [*normalized_adds, *normalized_rewrites]
                if str(item.get("note_ref") or "").strip()
            }
            owned_note_refs = set(self.owned_note_refs_fn()) if self.owned_note_refs_fn else set()
            for raw_ref, raw_body in raw_note_upserts.items():
                ref = self._normalize_note_ref(
                    str(raw_ref or "").strip(),
                    field="note_upserts key",
                )
                body = str(raw_body or "")
                hint = self._unresolved_note_ref_hint(ref)
                if hint:
                    errors[f"note_upserts.{ref}"] = hint
                    continue
                try:
                    note_file_name(ref)
                except Exception as exc:
                    errors[f"note_upserts.{ref or '<empty>'}"] = str(exc or "invalid note ref").strip()
                    continue
                # New notes are prefixed so nobody has to guess which of the two
                # directories a name lives in; the two pre-rule notes keep working because
                # only a not-yet-existing ref is held to the prefix.
                if not ref.startswith("note_") and not self._note_exists(ref):
                    errors[f"note_upserts.{ref}"] = "a new note ref must start with note_"
                    continue
                # One name, one file: a category note already owns this stem in the other
                # tree, and two files sharing a stem would put two notes behind one handle.
                if (
                    not (self.notes_dir / note_file_name(ref)).exists()
                    and self.index_dir is not None
                    and (self.index_dir / note_file_name(ref)).exists()
                ):
                    errors[f"note_upserts.{ref}"] = (
                        f"{ref} is already a category note under memory/index/; "
                        "an ordinary note must use another name"
                    )
                    continue
                # The persona note is owned by the reserved name, not by a memory row.
                # An existing file passes untouched: overwriting a body on disk (owned
                # or an orphan/legacy note) creates no new unowned file - the gate only
                # refuses the ref this write would bring into existence unclaimed.
                if (
                    ref != PERSONA_NOTE_REF
                    and not self._note_exists(ref)
                    and ref not in claimed_note_refs
                    and ref not in owned_note_refs
                ):
                    errors[f"note_upserts.{ref}"] = (
                        f"{ref} has no owning memory row and no add/rewrite in this batch claims it; "
                        f"set note_ref='{ref}' on one add or rewrite in this batch "
                        "(a note no row owns never shows up in the block, so nobody can read it)"
                    )
                    continue
                normalized_note_upserts[ref] = body

        # Incremental note editing, on purpose shaped like the ordinary file edit tool:
        # old_text/new_text or a unique anchor/new_text per op; empty new_text deletes
        # that span, and old_text has to match exactly once. Rewriting a whole note to change one
        # line costs the full body on the output side every time and can silently drop
        # paragraphs nobody re-read - measured, the largest note here is 2964 chars.
        raw_note_edits = dict(note_edits or {})
        if not isinstance(note_edits, dict) and note_edits is not None:
            errors["note_edits"] = "note_edits must be an object"
        else:
            for raw_ref, raw_ops in raw_note_edits.items():
                ref = self._normalize_note_ref(
                    str(raw_ref or "").strip(),
                    field="note_edits key",
                )
                hint = self._unresolved_note_ref_hint(ref)
                if hint:
                    errors[f"note_edits.{ref}"] = hint
                    continue
                try:
                    note_file_name(ref)
                except Exception as exc:
                    errors[f"note_edits.{ref or '<empty>'}"] = str(exc or "invalid note ref").strip()
                    continue
                if not isinstance(raw_ops, list):
                    errors[f"note_edits.{ref}"] = "note_edits value must be a list of edits"
                    continue
                ops: list[dict[str, str]] = []
                for index, raw_op in enumerate(raw_ops):
                    if not isinstance(raw_op, dict):
                        errors[f"note_edits.{ref}[{index}]"] = (
                            "each edit must be an object with old_text or anchor, and new_text"
                        )
                        continue
                    old_text = str(raw_op.get("old_text") or "")
                    anchor = str(raw_op.get("anchor") or "")
                    new_text = str(raw_op.get("new_text") or "")
                    if bool(old_text.strip()) == bool(anchor.strip()):
                        errors[f"note_edits.{ref}[{index}]"] = (
                            "provide exactly one of old_text or anchor"
                        )
                        continue
                    if old_text.strip():
                        ops.append({"old_text": old_text, "new_text": new_text})
                    else:
                        ops.append({"anchor": anchor, "new_text": new_text})
                if ops:
                    normalized_note_edits[ref] = ops

        if note_section_updates is not None and not isinstance(note_section_updates, list):
            errors["note_section_updates"] = "note_section_updates must be a list"
        else:
            for index, item in enumerate(list(note_section_updates or [])):
                if not isinstance(item, dict):
                    errors[f"note_section_updates[{index}]"] = "note section update must be an object"
                    continue
                ref = str(item.get("ref") or "").strip()
                section_id = str(item.get("section_id") or "").strip()
                section_key = str(item.get("section_key") or "").strip()
                status = str(item.get("status") or "").strip().lower()
                scope_key = str(item.get("scope_key") or "").strip()
                superseded_by = str(item.get("superseded_by") or "").strip()
                evidence = str(item.get("evidence") or "").strip()
                try:
                    note_file_name(ref)
                except Exception as exc:
                    errors[f"note_section_updates[{index}].ref"] = str(exc or "invalid note ref")
                if bool(section_id) == bool(section_key):
                    errors[f"note_section_updates[{index}]"] = (
                        "provide exactly one of section_id or section_key"
                    )
                if status not in {"unknown", "active", "superseded"}:
                    errors[f"note_section_updates[{index}].status"] = (
                        "status must be unknown, active, or superseded"
                    )
                if ref and (section_id or section_key) and status:
                    normalized_note_section_updates.append(
                        {
                            "ref": ref,
                            "section_id": section_id,
                            "section_key": section_key,
                            "status": status,
                            "scope_key": scope_key,
                            "superseded_by": superseded_by,
                            "evidence": evidence,
                        }
                    )

        raw_inspired_lines = inspired_lines
        if raw_inspired_lines is None:
            raw_inspired_lines = []
        elif not isinstance(raw_inspired_lines, list):
            errors["inspired_lines"] = "inspired_lines must be a list"
        else:
            seen_inspired_lines: set[int] = set()
            for index, item in enumerate(raw_inspired_lines):
                line, line_error = coerce_memory_line(item)
                if line_error:
                    errors[f"inspired_lines[{index}]"] = line_error
                    continue
                if line in seen_inspired_lines:
                    continue
                seen_inspired_lines.add(line)
                normalized_inspired_lines.append(line)

        raw_inspired_memory_ids = inspired_memory_ids
        if raw_inspired_memory_ids is None:
            raw_inspired_memory_ids = []
        elif not isinstance(raw_inspired_memory_ids, list):
            errors["inspired_memory_ids"] = "inspired_memory_ids must be a list"
        else:
            for index, item in enumerate(raw_inspired_memory_ids):
                memory_id = str(item or "").strip()
                if not memory_id:
                    errors[f"inspired_memory_ids[{index}]"] = "memory id must not be empty"
                    continue
                if memory_id in normalized_inspired_memory_ids:
                    continue
                normalized_inspired_memory_ids.append(memory_id)

        raw_note_deletes = list(note_deletes or [])
        if note_deletes is not None and not isinstance(note_deletes, list):
            errors["note_deletes"] = "note_deletes must be a list"
        elif raw_note_deletes and self.owned_note_refs_fn is None:
            errors["note_deletes"] = "note_deletes needs the ownership lookup this session does not have"
        elif raw_note_deletes:
            owned_refs = self.owned_note_refs_fn()
            claimed_refs = {
                str(item.get("note_ref") or "").strip()
                for item in [*normalized_adds, *normalized_rewrites]
                if str(item.get("note_ref") or "").strip()
            } | set(normalized_note_upserts) | set(normalized_note_edits)
            category_names = (
                {path.stem for path in self.index_dir.glob("*.md")} if self.index_dir is not None else set()
            )
            for index, item in enumerate(raw_note_deletes):
                ref = str(item or "").strip()
                if not ref:
                    errors[f"note_deletes[{index}]"] = "note ref must not be empty"
                    continue
                if ref == PERSONA_NOTE_REF:
                    errors[f"note_deletes[{index}]"] = "the persona note cannot be deleted"
                    continue
                if ref in category_names:
                    errors[f"note_deletes[{index}]"] = "category notes are not deleted through this lane"
                    continue
                if not (self.notes_dir / note_file_name(ref)).exists():
                    errors[f"note_deletes[{index}]"] = f"note {ref} does not exist in memory/notes/"
                    continue
                if ref in owned_refs:
                    errors[f"note_deletes[{index}]"] = (
                        f"note {ref} still has rows pointing at it; delete or repoint those rows first"
                    )
                    continue
                if ref in claimed_refs:
                    errors[f"note_deletes[{index}]"] = f"note {ref} is claimed by this same batch"
                    continue
                if ref in normalized_note_deletes:
                    errors[f"note_deletes[{index}]"] = "duplicate note ref"
                    continue
                normalized_note_deletes.append(ref)

        has_mutation = bool(
            normalized_adds
            or normalized_rewrites
            or normalized_deletes
            or normalized_note_upserts
            or normalized_note_edits
            or normalized_note_section_updates
            or normalized_note_deletes
        )
        similar_hits: list[str] = []
        for index, item in enumerate(normalized_adds):
            for line, score in self.similar_resident_lines(str(item.get("content") or "")):
                similar_hits.append(f"adds[{index}] 与第 {line} 行相似度 {score:.2f}")
        if similar_hits:
            shape_warnings.append(
                "这些新增与已有常驻行高度相似：确属重复请改交 rewrites（覆盖旧行）或 deletes+adds，"
                "确认是新事实再 memory_apply_confirm：" + "；".join(similar_hits)
            )
        if normalized_noop_reason and has_mutation:
            errors["noop_reason"] = "noop_reason may not be combined with add, rewrite, delete, note change, note section update, or note delete"
        if normalized_already_satisfied and (has_mutation or normalized_noop_reason):
            errors["already_satisfied"] = (
                "already_satisfied may not be combined with add, rewrite, delete, note change, or noop_reason"
            )
        if self.batch_op == "delete" and normalized_noop_reason:
            errors["noop_reason"] = _DELETE_NOOP_RULE
        if self.batch_op != "delete" and normalized_already_satisfied:
            errors["already_satisfied"] = "already_satisfied is only valid for delete batches"
        if not normalized_noop_reason and not normalized_already_satisfied and not has_mutation:
            errors["batch"] = (
                "at least one add, rewrite, delete, note_upsert, note_edits, note_section_update, noop_reason, or already_satisfied is required"
            )

        if errors:
            result: dict[str, Any] = {"ok": False, "errors": errors}
            warnings = [*self._correction_warnings(), *budget_warnings, *shape_warnings]
            if warnings:
                result["warnings"] = warnings
            return result

        self.apply_batch_count += 1
        # A resubmission replaces the staged payload, so the confirmation attached to the
        # previous preview is void: otherwise confirm(A) -> resubmit(B) would land B without
        # anyone having read B's diff.
        self.confirm_count = 0
        self.previewed = False
        self.similar_add_hits = similar_hits
        self.applied_batch = {
            "adds": normalized_adds,
            "rewrites": normalized_rewrites,
            "deletes": normalized_deletes,
            "delete_reasons": normalized_delete_reasons,
            "note_upserts": normalized_note_upserts,
            "note_edits": normalized_note_edits,
            "note_section_updates": normalized_note_section_updates,
            "note_deletes": normalized_note_deletes,
            "inspired_lines": normalized_inspired_lines,
            "inspired_memory_ids": normalized_inspired_memory_ids,
            "noop_reason": normalized_noop_reason,
            "already_satisfied": normalized_already_satisfied,
        }
        result = {"ok": True, "status": "batch_staged", "entry_budget": budget_rows}
        warnings = [*self._correction_warnings(), *budget_warnings, *shape_warnings]
        if warnings:
            result["warnings"] = warnings
        return result


class _ConsolidationRetirement(BaseModel):
    """One offered candidate leaving the resident block, and the keyword that finds it again."""

    model_config = ConfigDict(extra="forbid")

    memory_id: str
    keyword: str


class _RetiredEditItem(BaseModel):
    """One retired memory this batch rewrites, addressed by id because it has no line."""

    model_config = ConfigDict(extra="forbid")

    memory_id: str
    content: str | None = None
    minimal_memory: str | None = None
    keyword: str | None = None


class _RetiredDeleteItem(BaseModel):
    """One retired memory this batch removes for good, with the reason it goes."""

    model_config = ConfigDict(extra="forbid")

    memory_id: str
    reason: str


# The keyword is a retrieval word: short enough to be typed back into `memory_search`,
# long enough to name something. Length is the only shape gate; whether a keyword is
# precise is measured by how many retired rows it ends up covering.
_KEYWORD_MIN_CHARS = 2
_KEYWORD_MAX_CHARS = 24
_KEYWORD_MAX_COVERAGE_FLOOR = 5
_KEYWORD_MAX_COVERAGE_RATIO = 0.10


def _keyword_shape_error(keyword: str) -> str:
    text = str(keyword or "").strip()
    if len(text) < _KEYWORD_MIN_CHARS:
        return (
            f"keyword must be at least {_KEYWORD_MIN_CHARS} characters; "
            "a one-character keyword cannot name a memory"
        )
    if len(text) > _KEYWORD_MAX_CHARS:
        return (
            f"keyword must be at most {_KEYWORD_MAX_CHARS} characters; "
            "it is a retrieval word, not a sentence"
        )
    return ""


@dataclass(slots=True)
class _ConsolidationToolSession:
    """Staging surface of the consolidation lane: one retrieval keyword per retired row.

    The lane writes nothing but the two columns on the row. Reading an ordinary note stays
    available so a keyword can be chosen against the note the row owns, but no note is
    created, edited or deleted here.
    """

    notes_dir: Path
    offered_ids: set[str] = field(default_factory=set)
    applied_batch: dict[str, Any] | None = None
    apply_count: int = 0

    def read_note(self, ref: str) -> str:
        normalized = str(ref or "").strip()
        if not normalized:
            raise ValueError("note ref is required")
        path = self.notes_dir / note_file_name(normalized)
        if not path.exists():
            raise FileNotFoundError(f"memory note not found: {normalized}")
        return path.read_text(encoding="utf-8")

    def apply_batch(
        self,
        *,
        retirements: list[dict[str, Any]] | None = None,
        no_consolidation_reason: str | None = None,
    ) -> dict[str, Any]:
        errors: dict[str, str] = {}
        normalized: list[dict[str, str]] = []
        raw_retire = retirements if retirements is not None else []
        if not isinstance(raw_retire, list):
            errors["retirements"] = "retirements must be a list"
        else:
            seen: set[str] = set()
            for index, raw in enumerate(raw_retire):
                if not isinstance(raw, dict):
                    errors[f"retirements[{index}]"] = (
                        "retirement must be an object with memory_id and keyword"
                    )
                    continue
                unknown_keys = sorted(set(raw) - {"memory_id", "keyword"})
                if unknown_keys:
                    errors[f"retirements[{index}]"] = f"unknown field(s): {', '.join(unknown_keys)}"
                    continue
                memory_id = str(raw.get("memory_id") or "").strip()
                keyword = str(raw.get("keyword") or "").strip()
                if not memory_id:
                    errors[f"retirements[{index}].memory_id"] = "memory_id must not be empty"
                    continue
                if memory_id not in self.offered_ids:
                    errors[f"retirements[{index}].memory_id"] = (
                        f"{memory_id} is not one of the memories offered in this batch"
                    )
                    continue
                if memory_id in seen:
                    errors[f"retirements[{index}].memory_id"] = f"{memory_id} retires twice in one batch"
                    continue
                if not keyword:
                    errors[f"retirements[{index}].keyword"] = (
                        "each retired memory needs exactly one retrieval keyword"
                    )
                    continue
                shape_error = _keyword_shape_error(keyword)
                if shape_error:
                    errors[f"retirements[{index}].keyword"] = shape_error
                    continue
                seen.add(memory_id)
                normalized.append({"memory_id": memory_id, "keyword": keyword})

        normalized_reason = str(no_consolidation_reason or "").strip()
        if normalized_reason and normalized:
            errors["no_consolidation_reason"] = (
                "no_consolidation_reason may not be combined with retirements"
            )
        if not normalized_reason and not normalized:
            errors["batch"] = "at least one retirement, or a no_consolidation_reason, is required"
        if errors:
            return {"ok": False, "errors": errors}

        self.apply_count += 1
        self.applied_batch = {
            "retirements": normalized,
            "no_consolidation_reason": normalized_reason,
        }
        return {"ok": True, "status": "batch_staged"}


@dataclass(slots=True)
class _RetiredEditToolSession:
    """Staging surface of the retired-edit lane: rows addressed by id, never by line.

    A retired row has no line number, so the resident staging surface cannot address it.
    This lane reaches only the rows this batch was offered and the notes those rows already
    own - no adds, no resident rows, no note it does not own.
    """

    notes_dir: Path
    offered_ids: set[str] = field(default_factory=set)
    owned_note_refs: set[str] = field(default_factory=set)
    applied_batch: dict[str, Any] | None = None
    apply_count: int = 0
    confirm_count: int = 0

    def read_note(self, ref: str) -> str:
        normalized = str(ref or "").strip()
        if not normalized:
            raise ValueError("note ref is required")
        path = self.notes_dir / note_file_name(normalized)
        if not path.exists():
            raise FileNotFoundError(f"memory note not found: {normalized}")
        return path.read_text(encoding="utf-8")

    def batch_needs_confirm(self) -> bool:
        staged = self.applied_batch if isinstance(self.applied_batch, dict) else {}
        return bool(staged.get("deletes") or staged.get("note_upserts") or staged.get("note_edits"))

    def apply_batch(
        self,
        *,
        edits: list[dict[str, Any]] | None = None,
        deletes: list[dict[str, Any]] | None = None,
        note_upserts: dict[str, str] | None = None,
        note_edits: dict[str, list[dict[str, str]]] | None = None,
        no_change_reason: str | None = None,
    ) -> dict[str, Any]:
        errors: dict[str, str] = {}
        normalized_edits: list[dict[str, str]] = []
        normalized_deletes: list[dict[str, str]] = []
        normalized_note_upserts: dict[str, str] = {}
        normalized_note_edits: dict[str, list[dict[str, str]]] = {}
        seen_ids: set[str] = set()

        raw_edits = edits if edits is not None else []
        if not isinstance(raw_edits, list):
            errors["edits"] = "edits must be a list"
        else:
            for index, raw in enumerate(raw_edits):
                if not isinstance(raw, dict):
                    errors[f"edits[{index}]"] = "edit must be an object with memory_id"
                    continue
                unknown_keys = sorted(set(raw) - {"memory_id", "content", "minimal_memory", "keyword"})
                if unknown_keys:
                    errors[f"edits[{index}]"] = f"unknown field(s): {', '.join(unknown_keys)}"
                    continue
                memory_id = str(raw.get("memory_id") or "").strip()
                if not memory_id:
                    errors[f"edits[{index}].memory_id"] = "memory_id must not be empty"
                    continue
                if memory_id not in self.offered_ids:
                    errors[f"edits[{index}].memory_id"] = (
                        f"{memory_id} is not one of the memories offered in this batch"
                    )
                    continue
                if memory_id in seen_ids:
                    errors[f"edits[{index}].memory_id"] = f"{memory_id} appears twice in one batch"
                    continue
                if not any(str(raw.get(key) or "").strip() for key in ("content", "minimal_memory", "keyword")):
                    errors[f"edits[{index}]"] = "an edit needs content, minimal_memory or keyword"
                    continue
                seen_ids.add(memory_id)
                normalized_edits.append(
                    {
                        "memory_id": memory_id,
                        "content": str(raw.get("content") or "").strip(),
                        "minimal_memory": str(raw.get("minimal_memory") or "").strip(),
                        "keyword": str(raw.get("keyword") or "").strip(),
                    }
                )

        raw_deletes = deletes if deletes is not None else []
        if not isinstance(raw_deletes, list):
            errors["deletes"] = "deletes must be a list"
        else:
            for index, raw in enumerate(raw_deletes):
                if not isinstance(raw, dict):
                    errors[f"deletes[{index}]"] = "delete must be an object with memory_id and reason"
                    continue
                unknown_keys = sorted(set(raw) - {"memory_id", "reason"})
                if unknown_keys:
                    errors[f"deletes[{index}]"] = f"unknown field(s): {', '.join(unknown_keys)}"
                    continue
                memory_id = str(raw.get("memory_id") or "").strip()
                reason = str(raw.get("reason") or "").strip()
                if not memory_id:
                    errors[f"deletes[{index}].memory_id"] = "memory_id must not be empty"
                    continue
                if memory_id not in self.offered_ids:
                    errors[f"deletes[{index}].memory_id"] = (
                        f"{memory_id} is not one of the memories offered in this batch"
                    )
                    continue
                if memory_id in seen_ids:
                    errors[f"deletes[{index}].memory_id"] = f"{memory_id} appears twice in one batch"
                    continue
                if not reason:
                    errors[f"deletes[{index}].reason"] = "reason must not be empty"
                    continue
                seen_ids.add(memory_id)
                normalized_deletes.append({"memory_id": memory_id, "reason": reason})

        raw_note_upserts = note_upserts if note_upserts is not None else {}
        if not isinstance(raw_note_upserts, dict):
            errors["note_upserts"] = "note_upserts must be an object of note name to body"
        else:
            for ref, body in dict(raw_note_upserts).items():
                normalized_ref = str(ref or "").strip()
                if normalized_ref not in self.owned_note_refs:
                    errors[f"note_upserts[{normalized_ref or '(empty)'}]"] = (
                        "this lane only writes notes the offered memories already own"
                    )
                    continue
                normalized_note_upserts[normalized_ref] = str(body or "")

        raw_note_edits = note_edits if note_edits is not None else {}
        if not isinstance(raw_note_edits, dict):
            errors["note_edits"] = "note_edits must be an object of note name to edit operations"
        else:
            for ref, ops in dict(raw_note_edits).items():
                normalized_ref = str(ref or "").strip()
                if normalized_ref not in self.owned_note_refs:
                    errors[f"note_edits[{normalized_ref or '(empty)'}]"] = (
                        "this lane only edits notes the offered memories already own"
                    )
                    continue
                if not isinstance(ops, list) or not ops:
                    errors[f"note_edits[{normalized_ref}]"] = "edits must be a non-empty list"
                    continue
                normalized_ops: list[dict[str, str]] = []
                for op_index, op in enumerate(ops):
                    if not isinstance(op, dict):
                        errors[f"note_edits[{normalized_ref}][{op_index}]"] = "edit must be an object"
                        continue
                    if "old_text" in op:
                        normalized_ops.append(
                            {"old_text": str(op.get("old_text") or ""), "new_text": str(op.get("new_text") or "")}
                        )
                    elif "anchor" in op:
                        normalized_ops.append(
                            {"anchor": str(op.get("anchor") or ""), "new_text": str(op.get("new_text") or "")}
                        )
                    else:
                        errors[f"note_edits[{normalized_ref}][{op_index}]"] = "edit needs old_text or anchor"
                normalized_note_edits[normalized_ref] = normalized_ops

        normalized_reason = str(no_change_reason or "").strip()
        has_change = bool(
            normalized_edits or normalized_deletes or normalized_note_upserts or normalized_note_edits
        )
        if normalized_reason and has_change:
            errors["no_change_reason"] = (
                "no_change_reason may not be combined with edits, deletes or note writes"
            )
        if not normalized_reason and not has_change:
            errors["batch"] = "at least one edit or delete, or a no_change_reason, is required"
        if errors:
            return {"ok": False, "errors": errors}

        self.apply_count += 1
        # A later submission replaces the staged batch and voids its confirmation, exactly
        # as the resident lane does.
        self.confirm_count = 0
        self.applied_batch = {
            "edits": normalized_edits,
            "deletes": normalized_deletes,
            "note_upserts": normalized_note_upserts,
            "note_edits": normalized_note_edits,
            "no_change_reason": normalized_reason,
        }
        needs_confirm = self.batch_needs_confirm()
        return {
            "ok": True,
            "status": "batch_staged",
            "needs_confirm": needs_confirm,
            "next_step": (
                "call memory_retired_confirm to land it" if needs_confirm else "staged as final"
            ),
        }

    def confirm(self) -> dict[str, Any]:
        if self.apply_count < 1 or not isinstance(self.applied_batch, dict):
            return {"ok": False, "errors": {"batch": "stage one batch with memory_retired_apply first"}}
        self.confirm_count += 1
        return {"ok": True, "status": "batch_confirmed"}


@dataclass(slots=True)
class _MemoryAttemptResult:
    session: _MemoryToolSession
    usage: dict[str, int]
    final_text: str
    request_artifacts: list[dict[str, Any]] = field(default_factory=list)
    # 本批各轮 model 调用真实走过的 ref（按顺序去重，末位=最后一次答话的那颗）。
    attempted_chain: list[str] = field(default_factory=list)
    # 多域写入：这一轮可写的域与每个域自己的暂存会话（单域车道为 None）。
    domain_entries: list[dict[str, Any]] | None = None
    domain_sessions: dict[str, _MemoryToolSession] | None = None


@dataclass(slots=True)
class _MemoryValidatedWrite:
    document_text: str
    note_writes: dict[str, str]
    note_refs_written: list[str]
    memory_chars_after: int
    document_preview: str
    adds: list[dict[str, str]] = field(default_factory=list)
    rewrites: list[dict[str, str]] = field(default_factory=list)
    deletes: list[str] = field(default_factory=list)
    delete_reasons: dict[str, dict[str, Any]] = field(default_factory=dict)
    note_upserts: dict[str, str] = field(default_factory=dict)
    note_edits: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    note_section_updates: list[dict[str, Any]] = field(default_factory=list)
    note_section_results: list[dict[str, Any]] = field(default_factory=list)
    # Per-op outcome of the incremental note edits, recorded so a failed span is
    # visible instead of quietly leaving the note unchanged.
    note_edit_results: list[dict[str, Any]] = field(default_factory=list)
    inspired_memory_ids: list[str] = field(default_factory=list)
    write_mode: str = ""
    # Revision op this commit records in `memory_revisions`: `write` for ordinary lanes,
    # `dream` for a dream sweep, so the dream scheduler can skip its own changes.
    commit_op: str = "write"
    # Note files this batch deleted because the store stopped owning them, each with
    # the reason the ownership went away.
    reaped_notes: list[dict[str, Any]] = field(default_factory=list)
    # Orphan notes the model asked to clean up: no row points at them, so nothing in the
    # block can reach them. Deleted after the store mutation lands.
    note_deletes: list[str] = field(default_factory=list)
    # Note files ownership no longer claims but the sweep deliberately kept on disk
    # (`ref_dropped` / `unreferenced`): readable by name, claimable by a later batch,
    # and invisible in the block until a row's `note_ref` points at them.
    kept_orphan_notes: list[dict[str, Any]] = field(default_factory=list)
    # Only an explicit operator legacy import may load sqlite from a document.
    adopt_document: bool = False
    # Consolidation lane: the rows this batch retires, each with its retrieval keyword.
    is_consolidation: bool = False
    retirements: list[dict[str, str]] = field(default_factory=list)
    # Keyword backfill lane: already-retired rows that finally get their keyword.
    is_keyword_backfill: bool = False
    keyword_backfill: dict[str, str] = field(default_factory=dict)
    # Retired-edit lane: rows addressed by id, rewritten or removed without ever entering
    # the resident block.
    is_retired_edit: bool = False
    retired_edits: list[dict[str, str]] = field(default_factory=list)
    retired_deletes: list[dict[str, str]] = field(default_factory=list)
    # Retired rows a review batch named as used. They are warmed, never refreshed: the
    # resident commit path does not know them, and they stay out of the resident block.
    mention_retired_ids: list[str] = field(default_factory=list)
    # Post-commit trigger outcome: a consolidation batch queued at the queue head.
    consolidation_requested: bool = False
    consolidation_reason: str = ""
    noop_reason: str = ""
    already_satisfied: str = ""
    compression_triggered: bool = False
    compressed_memory_ids: list[str] = field(default_factory=list)
    # Per-row outcome of the capacity compress lane, with the bytes each downgrade actually
    # gave back (0 for rows that were already at their summary length).
    compressed_details: list[dict[str, Any]] = field(default_factory=list)
    # Which rung of the ladder (compress -> consolidate -> park) this commit ended on.
    capacity_action: str = ""
    deleted_by_compression_ids: list[str] = field(default_factory=list)
    # Original memory bodies (memory_id -> body) captured before a rewrite/delete
    # is applied, so the processed record can show an original vs modified comparison.
    original_bodies: dict[str, str] = field(default_factory=dict)


class _MemoryAgentValidationError(ValueError):
    """The staged batch violates a write rule.

    `capacity_overflow` marks the one violation the machine can fix on its own - the
    resident document is over the hard cap - so the caller knows a compress pass is worth
    running and the candidate recomputed, instead of feeding the same refusal back to the
    model for another round.
    """

    def __init__(self, message: object, *, capacity_overflow: bool = False) -> None:
        super().__init__(str(message or "memory agent output invalid").strip())
        self.capacity_overflow = bool(capacity_overflow)


class _MemoryAgentRuntimeError(RuntimeError):
    pass


class _MemoryProviderError(RuntimeError):
    """发送/调用层失败，与"模型没按协议调工具"区分开。

    携带失败前已累计的 usage 与 request artifacts，供停车记录保留真实成本与线索。
    `discard_reason` 决定停车类别：provider 回包错误按 `provider_error`（瞬时类，
    参与成功信号自动重排），本地发送前预检拒发按 `window_refusal`（确定性失败，
    重试只会重演，等载荷或模型窗口配置变化后人工重试）。
    """

    def __init__(
        self,
        error_text: str,
        *,
        usage: dict[str, int] | None = None,
        request_artifacts: list[dict[str, Any]] | None = None,
        discard_reason: str = "provider_error",
    ):
        super().__init__(error_text)
        self.error_text = str(error_text or "").strip()
        self.usage = dict(usage or {})
        self.request_artifacts = list(request_artifacts or [])
        self.discard_reason = str(discard_reason or "provider_error").strip()


class _MemoryBatchCancelledError(RuntimeError):
    """操作员取消了一条在飞请求：运行循环在轮间发现标记后抛出，提交前中止。

    与 provider 失败不同，这不是故障：上层写 `operator_cancelled` 终态并出队，
    不停车、不重试、不给 dream 记 last_error。
    """

    def __init__(
        self,
        *,
        usage: dict[str, int] | None = None,
        request_artifacts: list[dict[str, Any]] | None = None,
    ):
        super().__init__("memory batch cancelled by operator")
        self.usage = dict(usage or {})
        self.request_artifacts = list(request_artifacts or [])


class _MemorySqliteRepository:
    def __init__(self, path: Path, *, read_only: bool = False):
        self.path = Path(path)
        self.read_only = bool(read_only)
        if self.read_only:
            # Inspection paths must not create a store or migrate an old one: the caller
            # only builds this form when the file is already there.
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _connect(self, *, timeout: float | None = None) -> sqlite3.Connection:
        if self.read_only:
            # The guarantee lives in the driver, not in a per-method check: every write
            # raises `attempt to write a readonly database`.
            conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True)
        elif timeout is None:
            conn = sqlite3.connect(str(self.path))
        else:
            # A caller-side usage signal must not sit behind the worker's transaction for
            # the driver's default five seconds; it is a best-effort counter write.
            conn = sqlite3.connect(str(self.path), timeout=float(timeout))
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    memory_id TEXT PRIMARY KEY,
                    memory_body TEXT NOT NULL,
                    minimal_memory TEXT NOT NULL,
                    source TEXT NOT NULL CHECK(source IN ('user', 'self')),
                    from_user INTEGER NOT NULL DEFAULT 0,
                    refresh_count INTEGER NOT NULL DEFAULT 0,
                    passed_count INTEGER NOT NULL DEFAULT 0,
                    is_compressed INTEGER NOT NULL DEFAULT 0,
                    note_ref TEXT NOT NULL DEFAULT '',
                    consolidated_into TEXT NOT NULL DEFAULT '',
                    retired_at TEXT NOT NULL DEFAULT '',
                    retrieval_keyword TEXT NOT NULL DEFAULT '',
                    last_touched_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_memories_compression
                ON memories(passed_count DESC, refresh_count ASC)
                """
            )
            # 每个真实改变文档的提交写一条修订：会话按 rev 游标消费增量，
            # 不再靠"采纳整份快照"把记忆更新推到模型眼前。
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_revisions (
                    rev INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    op TEXT NOT NULL,
                    added_ids TEXT NOT NULL DEFAULT '[]',
                    changed_ids TEXT NOT NULL DEFAULT '[]',
                    retired_ids TEXT NOT NULL DEFAULT '[]',
                    changed_note_refs TEXT NOT NULL DEFAULT '[]',
                    rendered TEXT NOT NULL DEFAULT '',
                    chars INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_note_meta (
                    note_key TEXT PRIMARY KEY,
                    ref TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('ordinary', 'category')),
                    updated_at TEXT NOT NULL DEFAULT '',
                    content_sha256 TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS note_section_meta (
                    note_key TEXT NOT NULL,
                    section_id TEXT NOT NULL,
                    section_key TEXT NOT NULL,
                    heading_path TEXT NOT NULL DEFAULT '',
                    anchor TEXT NOT NULL DEFAULT '',
                    ordinal INTEGER NOT NULL DEFAULT 0,
                    scope_key TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'unknown'
                        CHECK(status IN ('unknown', 'active', 'superseded')),
                    superseded_by TEXT NOT NULL DEFAULT '',
                    decision_at TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    content_sha256 TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (note_key, section_id)
                )
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_note_section_active_scope
                ON note_section_meta(note_key, scope_key)
                WHERE status = 'active' AND scope_key != ''
                """
            )
            # Stores created before these columns existed get them in place; SQLite has
            # no IF NOT EXISTS for ADD COLUMN, so probe first and keep it re-runnable.
            present = {str(row[1]) for row in conn.execute("PRAGMA table_info(memories)")}
            for column in (
                "note_ref",
                "consolidated_into",
                "retired_at",
                "retrieval_keyword",
                "last_touched_at",
            ):
                if column not in present:
                    conn.execute(f"ALTER TABLE memories ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            revision_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(memory_revisions)")}
            if "changed_note_refs" not in revision_columns:
                conn.execute(
                    "ALTER TABLE memory_revisions ADD COLUMN changed_note_refs TEXT NOT NULL DEFAULT '[]'"
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _note_meta_key(ref: str, kind: str) -> str:
        normalized_ref = str(ref or "").strip()
        normalized_kind = str(kind or "").strip().lower()
        if not normalized_ref:
            raise ValueError("note ref is required")
        if normalized_kind not in {"ordinary", "category"}:
            raise ValueError("note kind must be ordinary or category")
        return f"{normalized_kind}:{normalized_ref}"

    def mark_note_updated(
        self,
        ref: str,
        kind: str,
        updated_at: str,
        content_sha256: str,
    ) -> None:
        normalized_ref = str(ref or "").strip()
        normalized_kind = str(kind or "").strip().lower()
        note_key = self._note_meta_key(normalized_ref, normalized_kind)
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO memory_note_meta(note_key, ref, kind, updated_at, content_sha256)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(note_key) DO UPDATE SET
                        ref = excluded.ref,
                        kind = excluded.kind,
                        updated_at = excluded.updated_at,
                        content_sha256 = excluded.content_sha256
                    """,
                    (
                        note_key,
                        normalized_ref,
                        normalized_kind,
                        str(updated_at or ""),
                        str(content_sha256 or ""),
                    ),
                )
        finally:
            conn.close()

    def read_note_meta(self, ref: str, kind: str) -> dict[str, Any] | None:
        note_key = self._note_meta_key(ref, kind)
        conn = self._connect()
        try:
            try:
                row = conn.execute(
                    "SELECT note_key, ref, kind, updated_at, content_sha256 "
                    "FROM memory_note_meta WHERE note_key = ?",
                    (note_key,),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def delete_note_meta(self, ref: str, kind: str) -> None:
        note_key = self._note_meta_key(ref, kind)
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM memory_note_meta WHERE note_key = ?", (note_key,))
        finally:
            conn.close()

    def list_note_meta(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            try:
                rows = conn.execute(
                    "SELECT note_key, ref, kind, updated_at, content_sha256 "
                    "FROM memory_note_meta ORDER BY kind, ref"
                ).fetchall()
            except sqlite3.OperationalError:
                return []
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def list_note_sections(self, note_key: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            try:
                if note_key is None:
                    rows = conn.execute(
                        "SELECT * FROM note_section_meta ORDER BY note_key, ordinal, section_id"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM note_section_meta WHERE note_key = ? ORDER BY ordinal, section_id",
                        (str(note_key),),
                    ).fetchall()
            except sqlite3.OperationalError:
                return []
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def read_note_section(self, note_key: str, section_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            try:
                row = conn.execute(
                    "SELECT * FROM note_section_meta WHERE note_key = ? AND section_id = ?",
                    (str(note_key), str(section_id)),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def upsert_note_section(
        self,
        *,
        note_key: str,
        section_id: str,
        section_key: str,
        heading_path: str = "",
        anchor: str = "",
        ordinal: int = 0,
        scope_key: str = "",
        status: str = "unknown",
        superseded_by: str = "",
        decision_at: str = "",
        evidence: str = "",
        content_sha256: str = "",
    ) -> None:
        normalized_status = str(status or "unknown").strip().lower()
        if normalized_status not in {"unknown", "active", "superseded"}:
            raise ValueError("note section status must be unknown, active, or superseded")
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO note_section_meta(
                        note_key, section_id, section_key, heading_path, anchor, ordinal,
                        scope_key, status, superseded_by, decision_at, evidence, content_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(note_key, section_id) DO UPDATE SET
                        section_key = excluded.section_key,
                        heading_path = excluded.heading_path,
                        anchor = excluded.anchor,
                        ordinal = excluded.ordinal,
                        scope_key = excluded.scope_key,
                        status = excluded.status,
                        superseded_by = excluded.superseded_by,
                        decision_at = excluded.decision_at,
                        evidence = excluded.evidence,
                        content_sha256 = excluded.content_sha256
                    """,
                    (
                        str(note_key),
                        str(section_id),
                        str(section_key),
                        str(heading_path or ""),
                        str(anchor or ""),
                        int(ordinal or 0),
                        str(scope_key or ""),
                        normalized_status,
                        str(superseded_by or ""),
                        str(decision_at or ""),
                        str(evidence or ""),
                        str(content_sha256 or ""),
                    ),
                )
        finally:
            conn.close()

    def delete_note_sections(self, note_key: str) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM note_section_meta WHERE note_key = ?", (str(note_key),))
        finally:
            conn.close()

    def sync_note_sections(
        self,
        *,
        note_key: str,
        sections: list[dict[str, Any]],
        now_iso: str = "",
        operator_removed: bool = False,
        refresh_existing: bool = True,
    ) -> None:
        conn = self._connect()
        try:
            with conn:
                existing = {
                    str(row["section_id"]): dict(row)
                    for row in conn.execute(
                        "SELECT * FROM note_section_meta WHERE note_key = ?",
                        (str(note_key),),
                    ).fetchall()
                }
                current_ids: set[str] = set()
                for section in sections:
                    section_id = str(section.get("section_id") or "")
                    if not section_id:
                        continue
                    current_ids.add(section_id)
                    current = existing.get(section_id)
                    if current is None:
                        conn.execute(
                            """
                            INSERT INTO note_section_meta(
                                note_key, section_id, section_key, heading_path, anchor, ordinal,
                                scope_key, status, superseded_by, decision_at, evidence, content_sha256
                            ) VALUES (?, ?, ?, ?, ?, ?, '', 'unknown', '', '', '', ?)
                            """,
                            (
                                str(note_key),
                                section_id,
                                str(section.get("section_key") or ""),
                                str(section.get("heading_path") or ""),
                                str(section.get("anchor") or ""),
                                int(section.get("ordinal") or 0),
                                str(section.get("content_sha256") or ""),
                            ),
                        )
                    elif refresh_existing:
                        conn.execute(
                            """
                            UPDATE note_section_meta
                            SET section_key = ?, heading_path = ?, anchor = ?, ordinal = ?, content_sha256 = ?
                            WHERE note_key = ? AND section_id = ?
                            """,
                            (
                                str(section.get("section_key") or ""),
                                str(section.get("heading_path") or ""),
                                str(section.get("anchor") or ""),
                                int(section.get("ordinal") or 0),
                                str(section.get("content_sha256") or ""),
                                str(note_key),
                                section_id,
                            ),
                        )
                if operator_removed:
                    for section_id, row in existing.items():
                        if section_id in current_ids or row.get("status") == "superseded":
                            continue
                        conn.execute(
                            """
                            UPDATE note_section_meta
                            SET status = 'superseded', superseded_by = '', decision_at = ?, evidence = ?
                            WHERE note_key = ? AND section_id = ?
                            """,
                            (
                                str(now_iso),
                                "operator note edit removed section",
                                str(note_key),
                                section_id,
                            ),
                        )
        finally:
            conn.close()

    def append_revision(
        self,
        *,
        created_at: str,
        op: str,
        added_ids: list[str],
        changed_ids: list[str],
        retired_ids: list[str],
        rendered: str,
        changed_note_refs: list[str] | None = None,
    ) -> int:
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO memory_revisions(
                        created_at, op, added_ids, changed_ids, retired_ids, changed_note_refs, rendered, chars
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(created_at or ""),
                        str(op or "write"),
                        json.dumps(sorted({str(item or "").strip() for item in added_ids if str(item or "").strip()}), ensure_ascii=False),
                        json.dumps(sorted({str(item or "").strip() for item in changed_ids if str(item or "").strip()}), ensure_ascii=False),
                        json.dumps(sorted({str(item or "").strip() for item in retired_ids if str(item or "").strip()}), ensure_ascii=False),
                        json.dumps(
                            sorted(
                                {
                                    str(item or "").strip()
                                    for item in list(changed_note_refs or [])
                                    if str(item or "").strip()
                                }
                            ),
                            ensure_ascii=False,
                        ),
                        str(rendered or ""),
                        len(str(rendered or "")),
                    ),
                )
                return int(cursor.lastrowid or 0)
        finally:
            conn.close()

    def latest_revision(self) -> int:
        conn = self._connect()
        try:
            try:
                row = conn.execute("SELECT COALESCE(MAX(rev), 0) AS rev FROM memory_revisions").fetchone()
            except sqlite3.OperationalError:
                return 0
            return int(row["rev"] or 0) if row is not None else 0
        finally:
            conn.close()

    def revisions_after(self, rev: int) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            try:
                rows = conn.execute(
                    "SELECT rev, created_at, op, added_ids, changed_ids, retired_ids, changed_note_refs, rendered, chars"
                    " FROM memory_revisions WHERE rev > ? ORDER BY rev",
                    (int(rev or 0),),
                ).fetchall()
            except sqlite3.OperationalError:
                try:
                    rows = conn.execute(
                        "SELECT rev, created_at, op, added_ids, changed_ids, retired_ids, "
                        "'[]' AS changed_note_refs, rendered, chars"
                        " FROM memory_revisions WHERE rev > ? ORDER BY rev",
                        (int(rev or 0),),
                    ).fetchall()
                except sqlite3.OperationalError:
                    return []
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def backfill_note_refs(self) -> int:
        """Move note ownership out of the free text and into the column, once.

        Ownership of a note file must not depend on whether the row happens to render a
        marker: the projection is lossy for compressed rows (they show the minimal
        string), and a rewrite that paraphrases a rule can drop the marker on the way.
        The same pass deletes the markers it has read, because the projection renders a
        derived handle instead - leaving ` ref:<id>` in the stored text would put
        ownership-looking tokens back into message index 1 for no reader.
        Idempotent: a row with a filled column and no marker is left alone.
        """
        conn = self._connect()
        touched = 0
        try:
            with conn:
                for row in conn.execute(
                    "SELECT memory_id, memory_body, minimal_memory, note_ref FROM memories"
                ).fetchall():
                    stored_ref = str(row["note_ref"] or "").strip()
                    memory_body = str(row["memory_body"] or "")
                    minimal_memory = str(row["minimal_memory"] or "")
                    resolved_ref = stored_ref or (
                        _first_note_ref(minimal_memory) or _first_note_ref(memory_body)
                    )
                    stripped_body = _strip_note_ref_markers(memory_body)
                    stripped_minimal = _strip_note_ref_markers(minimal_memory)
                    if (
                        resolved_ref == stored_ref
                        and stripped_body == memory_body
                        and stripped_minimal == minimal_memory
                    ):
                        continue
                    conn.execute(
                        "UPDATE memories SET memory_body = ?, minimal_memory = ?, note_ref = ? WHERE memory_id = ?",
                        (stripped_body, stripped_minimal, resolved_ref, str(row["memory_id"])),
                    )
                    touched += 1
        finally:
            conn.close()
        return touched

    def referenced_note_refs(self) -> list[str]:
        """Every note name a column still mentions: ownership plus category pointers.

        This is the deletion guard, so it is deliberately wider than ownership - a file no
        row owns that some row still names as its category survives until an operator says
        otherwise. The missing/orphan report reads `owned_note_refs` instead, because a
        category name lives under `memory/index/` and is never a missing note file.
        """
        conn = self._connect()
        try:
            refs: set[str] = set()
            for row in conn.execute("SELECT note_ref, consolidated_into FROM memories").fetchall():
                for value in (str(row["note_ref"] or "").strip(), str(row["consolidated_into"] or "").strip()):
                    if value:
                        refs.add(value)
            return sorted(refs)
        finally:
            conn.close()

    def owned_note_refs(self) -> list[str]:
        """Ordinary note names some row owns (`note_ref`), retired rows included."""
        conn = self._connect()
        try:
            refs: set[str] = set()
            for row in conn.execute("SELECT note_ref FROM memories").fetchall():
                value = str(row["note_ref"] or "").strip()
                if value:
                    refs.add(value)
            return sorted(refs)
        finally:
            conn.close()

    def category_refs(self) -> list[str]:
        """Category note names the store points retired rows at. They live under
        `memory/index/`, and a missing one is a report, never something to create: a
        placeholder category note would put a line describing nothing into the resident
        block."""
        conn = self._connect()
        try:
            refs: set[str] = set()
            for row in conn.execute("SELECT consolidated_into FROM memories").fetchall():
                value = str(row["consolidated_into"] or "").strip()
                if value:
                    refs.add(value)
            return sorted(refs)
        finally:
            conn.close()

    def _generate_id(self, conn: sqlite3.Connection) -> str:
        alphabet = string.ascii_letters + string.digits
        for _ in range(2048):
            candidate = "".join(secrets.choice(alphabet) for _ in range(8))
            exists = conn.execute(
                "SELECT 1 FROM memories WHERE memory_id = ?",
                (candidate,),
            ).fetchone()
            if exists is None:
                return candidate
        raise RuntimeError("unable to allocate unique memory id")

    @staticmethod
    def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
        payload = dict(row)
        payload["from_user"] = bool(payload.get("from_user"))
        payload["is_compressed"] = bool(payload.get("is_compressed"))
        return payload

    @staticmethod
    def _resolve_note_ref(item: dict[str, Any]) -> str:
        """Ownership is the item's `note_ref` field, nothing else.

        The in-text ` ref:<id>` / `见noteid:<id>` markers are not a write path any more:
        they were spliced into the resident line, so every commit re-rendered a token that
        looked like data but was judged only by regex. Legacy text still gets its marker
        read once by `backfill_note_refs`, and `replace_all_from_document` reads the
        hand-written import document - both are inbound-text lanes, not this one.
        """
        return str(item.get("note_ref") or "").strip()

    @staticmethod
    def _normalize_source_and_user_flag(source: str, from_user: bool) -> tuple[str, bool]:
        normalized_source = str(source or "").strip().lower()
        if normalized_source not in {"user", "self"}:
            raise ValueError("source must be user or self")
        normalized_from_user = normalized_source == "user"
        if bool(from_user) != normalized_from_user:
            raise ValueError("from_user must match source")
        return normalized_source, normalized_from_user

    def create_memory(
        self,
        *,
        memory_body: str,
        minimal_memory: str,
        source: str,
        from_user: bool,
        now_iso: str,
        note_ref: str = "",
    ) -> dict[str, Any]:
        normalized_source, normalized_from_user = self._normalize_source_and_user_flag(source, from_user)
        conn = self._connect()
        try:
            memory_id = self._generate_id(conn)
            conn.execute(
                """
                INSERT INTO memories(
                    memory_id,
                    memory_body,
                    minimal_memory,
                    source,
                    from_user,
                    refresh_count,
                    passed_count,
                    is_compressed,
                    note_ref,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?)
                """,
                (
                    memory_id,
                    memory_body,
                    minimal_memory,
                    normalized_source,
                    1 if normalized_from_user else 0,
                    str(note_ref or "").strip(),
                    now_iso,
                    now_iso,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"failed to read back memory row: {memory_id}")
            return self._row_dict(row)
        finally:
            conn.close()

    @staticmethod
    def _mutation_timestamp(now_iso: str, offset: int = 0) -> str:
        base = datetime.fromisoformat(str(now_iso).strip())
        if int(offset or 0) <= 0:
            return base.isoformat()
        return (base + timedelta(microseconds=int(offset))).isoformat()

    @classmethod
    def _snapshot_timestamp(cls, date_text: str, fallback_iso: str, offset: int = 0) -> str:
        stripped = str(date_text or "").strip()
        try:
            year_text, month_text, day_text = stripped.split("/", 2)
            base = datetime(int(year_text), int(month_text), int(day_text))
        except Exception:
            return cls._mutation_timestamp(fallback_iso, offset)
        if int(offset or 0) <= 0:
            return base.isoformat()
        return (base + timedelta(microseconds=int(offset))).isoformat()

    def replace_all_from_document(self, *, document_text: str, now_iso: str, source: str = "self") -> None:
        """Adopt a hand-written document as the whole store (the operator import door).

        The block carries no ids and no source, so imported rows get freshly allocated ids
        and one caller-named source, and a row that already exists is matched by its text -
        the only handle an inbound document can offer. This is an inbound-text lane by
        design; nothing in the running code identifies memories this way.
        """
        entries = parse_memory_document(str(document_text or ""))
        normalized_import_source, import_from_user = self._normalize_source_and_user_flag(
            str(source or "self"), str(source or "").strip().lower() == "user"
        )
        conn = self._connect()
        try:
            existing_rows = {
                str(row["memory_id"]): self._row_dict(row)
                for row in conn.execute("SELECT * FROM memories").fetchall()
            }
            with conn:
                conn.execute("DELETE FROM memories")
                by_text = {
                    str(row.get("memory_body") or "").strip(): row for row in existing_rows.values()
                }
                by_minimal = {
                    str(row.get("minimal_memory") or "").strip(): row for row in existing_rows.values()
                }
                for index, entry in enumerate(entries):
                    normalized_source, normalized_from_user = normalized_import_source, import_from_user
                    summary = str(entry.summary or "").strip()
                    existing_row = dict(by_text.get(summary) or by_minimal.get(summary) or {})
                    if not str(existing_row.get("memory_id") or "").strip():
                        existing_row["memory_id"] = self._generate_id(conn)
                    timestamp = self._snapshot_timestamp(str(entry.date_text or ""), now_iso, index)
                    conn.execute(
                        """
                        INSERT INTO memories(
                            memory_id,
                            memory_body,
                            minimal_memory,
                            source,
                            from_user,
                            refresh_count,
                            passed_count,
                            is_compressed,
                            note_ref,
                            consolidated_into,
                            retired_at,
                            retrieval_keyword,
                            last_touched_at,
                            created_at,
                            updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(existing_row.get("memory_id") or "").strip(),
                            str(existing_row.get("memory_body") or "").strip() or summary,
                            summary,
                            normalized_source,
                            1 if normalized_from_user else 0,
                            int(existing_row.get("refresh_count", 0) or 0),
                            int(existing_row.get("passed_count", 0) or 0),
                            1 if bool(existing_row.get("is_compressed")) else 0,
                            str(existing_row.get("note_ref") or "").strip() or str(entry.note_ref or "").strip(),
                            str(existing_row.get("consolidated_into") or "").strip(),
                            str(existing_row.get("retired_at") or "").strip(),
                            str(existing_row.get("retrieval_keyword") or "").strip(),
                            str(existing_row.get("last_touched_at") or "").strip(),
                            str(existing_row.get("created_at") or timestamp),
                            timestamp,
                        ),
                    )
        finally:
            conn.close()

    def restore_rows(self, *, rows_before: list[dict[str, Any]]) -> None:
        """Roll the store back to a previously read row set, column for column.

        Used when the mirror rejects a batch after sqlite already took it: the applied
        mutation has to be undone exactly, not re-derived from a rendered document
        (rendering is lossy - a compressed row renders as its minimal string).
        """
        conn = self._connect()
        try:
            with conn:
                conn.execute("DELETE FROM memories")
                for row in list(rows_before or []):
                    conn.execute(
                        """
                        INSERT INTO memories(
                            memory_id,
                            memory_body,
                            minimal_memory,
                            source,
                            from_user,
                            refresh_count,
                            passed_count,
                            is_compressed,
                            note_ref,
                            consolidated_into,
                            retired_at,
                            retrieval_keyword,
                            last_touched_at,
                            created_at,
                            updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(row.get("memory_id") or ""),
                            str(row.get("memory_body") or ""),
                            str(row.get("minimal_memory") or ""),
                            str(row.get("source") or ""),
                            1 if bool(row.get("from_user")) else 0,
                            int(row.get("refresh_count", 0) or 0),
                            int(row.get("passed_count", 0) or 0),
                            1 if bool(row.get("is_compressed")) else 0,
                            str(row.get("note_ref") or ""),
                            str(row.get("consolidated_into") or ""),
                            str(row.get("retired_at") or ""),
                            str(row.get("retrieval_keyword") or ""),
                            str(row.get("last_touched_at") or ""),
                            str(row.get("created_at") or ""),
                            str(row.get("updated_at") or ""),
                        ),
                    )
        finally:
            conn.close()

    def apply_mutation(
        self,
        *,
        adds: list[dict[str, Any]] | None,
        rewrites: list[dict[str, Any]] | None,
        deletes: list[str] | None,
        inspired_memory_ids: list[str] | None,
        now_iso: str,
    ) -> None:
        normalized_adds = list(adds or [])
        normalized_rewrites = list(rewrites or [])
        delete_ids = {str(item or "").strip() for item in list(deletes or []) if str(item or "").strip()}
        rewrite_ids = {str(item.get("id") or "").strip() for item in normalized_rewrites if str(item.get("id") or "").strip()}
        refreshed_ids = {
            str(item or "").strip()
            for item in list(inspired_memory_ids or [])
            if str(item or "").strip()
        } | rewrite_ids
        conn = self._connect()
        try:
            with conn:
                added_ids: set[str] = set()
                for index, item in enumerate(normalized_adds):
                    decision_source = str(item.get("decision_source") or "").strip().lower()
                    normalized_source, normalized_from_user = self._normalize_source_and_user_flag(
                        decision_source,
                        decision_source == "user",
                    )
                    memory_id = str(item.get("id") or item.get("memory_id") or "").strip() or self._generate_id(conn)
                    timestamp = self._mutation_timestamp(now_iso, index)
                    add_note_ref = self._resolve_note_ref(item)
                    conn.execute(
                        """
                        INSERT INTO memories(
                            memory_id,
                            memory_body,
                            minimal_memory,
                            source,
                            from_user,
                            refresh_count,
                            passed_count,
                            is_compressed,
                            note_ref,
                            created_at,
                            updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?)
                        """,
                        (
                            memory_id,
                            str(item.get("content") or ""),
                            str(item.get("minimal_memory") or ""),
                            normalized_source,
                            1 if normalized_from_user else 0,
                            add_note_ref,
                            timestamp,
                            timestamp,
                        ),
                    )
                    added_ids.add(memory_id)

                for item in normalized_rewrites:
                    memory_id = str(item.get("id") or "").strip()
                    if not memory_id:
                        continue
                    # A rewrite that paraphrases the rule without repeating the marker
                    # keeps the note it already owned: ownership lives in the column,
                    # not in whether this particular wording carried the marker.
                    rewrite_note_ref = self._resolve_note_ref(item)
                    conn.execute(
                        """
                        UPDATE memories
                        SET
                            memory_body = ?,
                            minimal_memory = ?,
                            note_ref = CASE WHEN ? != '' THEN ? ELSE note_ref END,
                            refresh_count = refresh_count + 1,
                            passed_count = 0,
                            is_compressed = 0,
                            updated_at = CASE WHEN memory_body != ? THEN ? ELSE updated_at END
                        WHERE memory_id = ?
                        """,
                        (
                            str(item.get("content") or ""),
                            str(item.get("minimal_memory") or ""),
                            rewrite_note_ref,
                            rewrite_note_ref,
                            str(item.get("content") or ""),
                            now_iso,
                            memory_id,
                        ),
                    )

                for memory_id in delete_ids:
                    conn.execute("DELETE FROM memories WHERE memory_id = ?", (memory_id,))

                refresh_only_ids = sorted(refreshed_ids - rewrite_ids - delete_ids)
                if refresh_only_ids:
                    placeholders = ", ".join("?" for _ in refresh_only_ids)
                    conn.execute(
                        f"""
                        UPDATE memories
                        SET
                            refresh_count = refresh_count + 1,
                            passed_count = 0
                        WHERE memory_id IN ({placeholders})
                        """,
                        tuple(refresh_only_ids),
                    )

                passed_exclusions = sorted(refreshed_ids | delete_ids | added_ids)
                if passed_exclusions:
                    placeholders = ", ".join("?" for _ in passed_exclusions)
                    conn.execute(
                        f"UPDATE memories SET passed_count = passed_count + 1 WHERE memory_id NOT IN ({placeholders})",
                        tuple(passed_exclusions),
                    )
                else:
                    conn.execute("UPDATE memories SET passed_count = passed_count + 1")
        finally:
            conn.close()

    def list_memories(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM memories ORDER BY created_at, memory_id").fetchall()
            return [self._row_dict(row) for row in rows]
        finally:
            conn.close()

    def fetch_bodies(self, memory_ids: list[str]) -> dict[str, str]:
        """Return {memory_id: memory_body} for the given ids (missing ids omitted)."""
        normalized_ids = sorted({str(item or "").strip() for item in list(memory_ids or []) if str(item or "").strip()})
        if not normalized_ids:
            return {}
        conn = self._connect()
        try:
            placeholders = ", ".join("?" for _ in normalized_ids)
            rows = conn.execute(
                f"SELECT memory_id, memory_body FROM memories WHERE memory_id IN ({placeholders})",
                tuple(normalized_ids),
            ).fetchall()
            return {str(row["memory_id"]): str(row["memory_body"] or "") for row in rows}
        finally:
            conn.close()

    def compression_candidates(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM memories
                ORDER BY passed_count DESC, refresh_count ASC, created_at ASC, memory_id ASC
                """
            ).fetchall()
            return [self._row_dict(row) for row in rows]
        finally:
            conn.close()

    def mark_compressed(self, memory_id: str) -> bool:
        conn = self._connect()
        try:
            cursor = conn.execute(
                "UPDATE memories SET is_compressed = 1 WHERE memory_id = ? AND is_compressed = 0",
                (str(memory_id or "").strip(),),
            )
            conn.commit()
            return int(cursor.rowcount or 0) > 0
        finally:
            conn.close()

    def flatten_multiline_text(self, *, now_iso: str) -> list[str]:
        """One-time shape fix: a memory is one line, so fold any stored line break.

        Whitespace collapses to single spaces - nothing is reworded and nothing is dropped.
        A row that already fits is left completely alone, so this is safe to run twice.
        """

        flattened: list[str] = []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT memory_id, memory_body, minimal_memory FROM memories"
            ).fetchall()
            for memory_id, body, minimal in rows:
                clean_body = re.sub(r"\s+", " ", str(body or "")).strip()
                clean_minimal = re.sub(r"\s+", " ", str(minimal or "")).strip()
                if clean_body == str(body or "") and clean_minimal == str(minimal or ""):
                    continue
                if not clean_body or not clean_minimal:
                    continue
                conn.execute(
                    "UPDATE memories SET memory_body = ?, minimal_memory = ?, updated_at = ? WHERE memory_id = ?",
                    (clean_body, clean_minimal, str(now_iso or ""), str(memory_id)),
                )
                flattened.append(str(memory_id))
            conn.commit()
        finally:
            conn.close()
        return flattened

    def mark_uncompressed(self, memory_id: str) -> bool:
        """Operator-only: put a row back at its full body in the resident block.

        Nothing automatic calls this. A capacity decision the machine made on survival order
        is not wrong because the memory turned out to matter, and an automatic re-promotion
        would oscillate against the trigger line on every commit.
        """
        conn = self._connect()
        try:
            cursor = conn.execute(
                "UPDATE memories SET is_compressed = 0 WHERE memory_id = ? AND is_compressed = 1",
                (str(memory_id or "").strip(),),
            )
            conn.commit()
            return int(cursor.rowcount or 0) > 0
        finally:
            conn.close()

    #: `consolidated_into` no longer names a note - nothing writes category notes any more.
    #: It keeps its only remaining job: "this row left the resident block".
    RETIRED_MARKER = "retired"

    def retire_memories(
        self,
        memory_ids: list[str],
        *,
        retired_at: str,
        keywords: dict[str, str],
    ) -> list[str]:
        """Take rows out of the resident block, one retrieval keyword each; the row stays.

        Retiring is not deleting: the body has to remain for the mirror rebuild, for
        audit, and for note ownership (`note_ref` keeps its note file alive). It is also
        not an edit: `updated_at` stays at the last content change, because that value is
        what the row still claims as its real modification time.
        """

        stamp = str(retired_at or "").strip()
        retired: list[str] = []
        conn = self._connect()
        try:
            for memory_id in list(memory_ids or []):
                normalized = str(memory_id or "").strip()
                if not normalized:
                    continue
                keyword = str((keywords or {}).get(normalized) or "").strip()
                cursor = conn.execute(
                    "UPDATE memories SET consolidated_into = ?, retired_at = ?, retrieval_keyword = ? "
                    "WHERE memory_id = ? AND consolidated_into = ''",
                    (self.RETIRED_MARKER, stamp, keyword, normalized),
                )
                if int(cursor.rowcount or 0) > 0:
                    retired.append(normalized)
            conn.commit()
        finally:
            conn.close()
        return retired

    def retired_rows_missing_keywords(self) -> list[dict[str, Any]]:
        """Retired rows the keyword backfill still has to cover."""

        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM memories WHERE consolidated_into != '' AND retrieval_keyword = '' "
                "ORDER BY created_at, memory_id"
            ).fetchall()
            return [self._row_dict(row) for row in rows]
        finally:
            conn.close()

    def set_retrieval_keywords(self, keywords: dict[str, str]) -> list[str]:
        """Give already-retired rows their keyword; nothing else about the row changes."""

        updated: list[str] = []
        conn = self._connect()
        try:
            for memory_id, keyword in dict(keywords or {}).items():
                normalized = str(memory_id or "").strip()
                text = str(keyword or "").strip()
                if not normalized or not text:
                    continue
                cursor = conn.execute(
                    "UPDATE memories SET retrieval_keyword = ? "
                    "WHERE memory_id = ? AND consolidated_into != '' AND retrieval_keyword = ''",
                    (text, normalized),
                )
                if int(cursor.rowcount or 0) > 0:
                    updated.append(normalized)
            conn.commit()
        finally:
            conn.close()
        return updated

    def touch_retired_rows(
        self,
        memory_ids: list[str],
        *,
        now_iso: str,
        timeout: float | None = None,
    ) -> list[str]:
        """Warm the retired rows a caller actually used.

        `passed_count` goes back to zero and the row is stamped once, so the survival order
        can tell a used row from one nobody has touched since it left the block. Only retired
        rows answer - a resident row keeps the commit-driven counters - and nothing rendered
        changes here, so no revision and no mirror rebuild follow.
        """

        stamp = str(now_iso or "").strip()
        touched: list[str] = []
        conn = self._connect(timeout=timeout)
        try:
            with conn:
                for memory_id in list(memory_ids or []):
                    normalized = str(memory_id or "").strip()
                    if not normalized:
                        continue
                    cursor = conn.execute(
                        "UPDATE memories SET passed_count = 0, last_touched_at = ? "
                        "WHERE memory_id = ? AND consolidated_into != ''",
                        (stamp, normalized),
                    )
                    if int(cursor.rowcount or 0) > 0:
                        touched.append(normalized)
        finally:
            conn.close()
        return touched

    def touch_retired_rows_by_note(
        self,
        note_ref: str,
        *,
        now_iso: str,
        timeout: float | None = None,
    ) -> list[str]:
        """Same warming for every retired row that owns one note."""

        normalized = str(note_ref or "").strip()
        if not normalized:
            return []
        stamp = str(now_iso or "").strip()
        conn = self._connect(timeout=timeout)
        try:
            with conn:
                rows = conn.execute(
                    "SELECT memory_id FROM memories "
                    "WHERE note_ref = ? AND consolidated_into != ''",
                    (normalized,),
                ).fetchall()
                touched = [str(row["memory_id"]) for row in rows]
                if touched:
                    conn.execute(
                        "UPDATE memories SET passed_count = 0, last_touched_at = ? "
                        "WHERE note_ref = ? AND consolidated_into != ''",
                        (stamp, normalized),
                    )
        finally:
            conn.close()
        return touched

    def reflux_rows(self, memory_ids: list[str]) -> list[str]:
        """Bring retired rows back into the resident block; nothing else about them changes.

        The keyword stays on purpose: it is what still finds a row that came back, and the
        derived keyword list drops the line by itself because the row is no longer retired.
        """

        refluxed: list[str] = []
        conn = self._connect()
        try:
            with conn:
                for memory_id in list(memory_ids or []):
                    normalized = str(memory_id or "").strip()
                    if not normalized:
                        continue
                    cursor = conn.execute(
                        "UPDATE memories SET consolidated_into = '', retired_at = '' "
                        "WHERE memory_id = ? AND consolidated_into != ''",
                        (normalized,),
                    )
                    if int(cursor.rowcount or 0) > 0:
                        refluxed.append(normalized)
        finally:
            conn.close()
        return refluxed

    def row_by_id(self, memory_id: str) -> dict[str, Any] | None:
        """One stored row whatever state it is in, or nothing when the id is unknown."""

        normalized = str(memory_id or "").strip()
        if not normalized:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (normalized,)).fetchone()
            return self._row_dict(row) if row is not None else None
        finally:
            conn.close()

    def apply_retired_edit(
        self,
        *,
        edits: list[dict[str, str]] | None,
        deletes: list[str] | None,
        now_iso: str,
    ) -> dict[str, list[str]]:
        """Rewrite or remove rows that already left the resident block.

        An edit is a real use of the memory: both counters go back to zero and the row is
        stamped, while `updated_at` moves only when the body actually changed - the same
        rule a resident rewrite follows. An empty keyword keeps the one the row carries.
        """

        stamp = str(now_iso or "").strip()
        edited: list[str] = []
        deleted: list[str] = []
        conn = self._connect()
        try:
            with conn:
                for item in list(edits or []):
                    memory_id = str(item.get("memory_id") or "").strip()
                    if not memory_id:
                        continue
                    row = conn.execute(
                        "SELECT * FROM memories WHERE memory_id = ? AND consolidated_into != ''",
                        (memory_id,),
                    ).fetchone()
                    if row is None:
                        continue
                    body = str(item.get("content") or "") or str(row["memory_body"] or "")
                    minimal = str(item.get("minimal_memory") or "") or str(row["minimal_memory"] or "")
                    keyword = str(item.get("keyword") or "") or str(row["retrieval_keyword"] or "")
                    body_changed = body != str(row["memory_body"] or "")
                    conn.execute(
                        "UPDATE memories SET memory_body = ?, minimal_memory = ?, retrieval_keyword = ?, "
                        "refresh_count = 0, passed_count = 0, last_touched_at = ?, "
                        "updated_at = CASE WHEN ? != 0 THEN ? ELSE updated_at END "
                        "WHERE memory_id = ? AND consolidated_into != ''",
                        (body, minimal, keyword, stamp, 1 if body_changed else 0, stamp, memory_id),
                    )
                    edited.append(memory_id)
                for memory_id in list(deletes or []):
                    normalized = str(memory_id or "").strip()
                    if not normalized:
                        continue
                    cursor = conn.execute(
                        "DELETE FROM memories WHERE memory_id = ? AND consolidated_into != ''",
                        (normalized,),
                    )
                    if int(cursor.rowcount or 0) > 0:
                        deleted.append(normalized)
        finally:
            conn.close()
        return {"edited": edited, "deleted": deleted}


def _lane_names(values: list[Any]) -> list[str]:
    """停车/重投日志里的车道读数：去重保序，空值画成 ``-`` 而不是漏项。"""
    names: list[str] = []
    for value in values:
        name = str(value or "").strip() or "-"
        if name not in names:
            names.append(name)
    return names


def _emit_audit_memory_parked(record: dict[str, Any], *, trigger: str = "initial") -> None:
    """尽力而为：记忆批次停车写一条日志审计事件（失败绝不阻塞宿主流程）。

    审计里只读；重试/放弃的操作面仍在记忆板块的失败停车面板。
    """
    try:
        from g3ku.audit_events import emit_audit_event

        category = str(record.get("category") or "").strip()
        reason = str(record.get("discard_reason") or "").strip()
        request_ids = list(record.get("request_ids") or [])
        error_text = str(record.get("last_error_text") or "").strip()
        emit_audit_event(
            "memory",
            "error",
            "memory_batch_parked",
            "记忆批次停车：" + str(reason or category or "未知原因")[:120],
            detail={
                "failed_id": str(record.get("failed_id") or "").strip(),
                "category": category,
                "discard_reason": reason,
                "park_count": int(record.get("park_count", 0) or 0),
                "trigger": str(trigger or "initial").strip(),
                "request_count": len(request_ids),
                "error_text": error_text[:500],
            },
        )
    except Exception:
        pass


def run_memory_worker_loop(stop_event, run_batch, run_sweep) -> None:
    # 单循环常驻：每秒 asyncio.run() 的建/毁会在本线程取消缓存套接字 future、
    # 关 IOCP 句柄，与主循环并发即 gh-149123 的跨线程竞态面。Runner 跨批复用
    # 同一个循环，线程退出时才关一次。
    with asyncio.Runner() as runner:
        while not stop_event.wait(1.0):
            try:
                runner.run(run_batch())
            except Exception:
                continue
            try:
                runner.run(run_sweep())
            except Exception:
                continue


class MemoryManager:
    _PROCESSED_BATCH_RETENTION_DAYS = 7

    def __init__(
        self,
        workspace: Path,
        config: Any,
        *,
        read_only_init: bool = False,
        scope_label: str = "",
        scope_kind: str = "local",
        persona_enabled: bool = True,
    ):
        self.workspace = Path(workspace)
        self.config = config
        self.scope_label = str(scope_label or "").strip()
        self.scope_kind = str(scope_kind or "local").strip().lower()
        self.persona_enabled = bool(persona_enabled)
        self._read_only_init = bool(read_only_init)
        self.runtime_dir = self.workspace / ".g3ku"
        self.request_artifacts_dir = self.runtime_dir / "memory-requests"
        self.mem_dir = self.workspace / "memory"
        self.memory_file = self.workspace / str(config.document.memory_file)
        self.notes_dir = self.workspace / str(config.document.notes_dir)
        # Category notes retired memories point at. A separate directory is what makes
        # them permanent: the orphan sweep only globs notes_dir, and ownership of a
        # category note is the `consolidated_into` column, not a `ref:` in the text.
        self.index_dir = self.mem_dir / "index"
        self.queue_file = self.workspace / str(config.queue.queue_file)
        self.ops_file = self.workspace / str(config.queue.ops_file)
        self.failed_file = self.workspace / str(
            getattr(config.queue, "failed_file", "") or "memory/failed.jsonl"
        )
        self.review_state_file = self.mem_dir / "review_state.json"
        # In-flight batch progress mirrored to disk: the queue page is served by a read-only
        # manager that never sees the running manager's memory.
        self.live_progress_file = self.mem_dir / "live_progress.json"
        dream_cfg = getattr(config, "dream", None)
        self.dream_state_file = self.workspace / str(
            getattr(dream_cfg, "state_file", "") or "memory/dream_state.json"
        )
        self._io_lock = threading.RLock()
        self._last_stale_review_sweep_at = 0.0
        self._processed_request_ids_cache: tuple[tuple[int, int], set[str]] | None = None
        # Post-commit note sweep outcomes (reaped / kept orphans) waiting for the next
        # memory-agent turn. The commit happens after the model's turn ends, so the
        # confirm receipt can never carry them; the next turn's user prompt is the
        # first thing the model reads after its notes changed status behind its back.
        self._note_feedback_lines: list[str] = []
        # Live per-request progress for in-flight batches (rounds + token usage), read by
        # the queue projection so the operator sees a running sweep's cost in real time.
        self._live_batch_progress: dict[str, dict[str, Any]] = {}
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._strategy = MemoryStrategyV2(config)
        memory_state_db_path = str(getattr(config, "state_db_path", "") or "memory/memory_state.sqlite3")
        if self._read_only_init:
            # The authority stays in sqlite, so an inspection manager still opens it: without
            # a store every note looks orphan and every category link looks intact, because
            # both axes are columns. Opening it read-only is not booting it - no layout, no
            # backfill, no reconciliation, and the repository skips mkdir and DDL.
            store_path = self.workspace / memory_state_db_path
            if store_path.exists():
                self._memory_repo = _MemorySqliteRepository(store_path, read_only=True)
            return
        preserved_document = self.memory_file.read_text(encoding="utf-8") if self.memory_file.exists() else ""
        preserved_notes = self._read_note_bodies()
        self._ensure_layout()
        self._memory_repo = _MemorySqliteRepository(self.workspace / memory_state_db_path)
        self._restore_preserved_memory_state(
            document_text=preserved_document,
            note_bodies=preserved_notes,
        )
        self._initialize_note_meta()
        self._initialize_note_sections()
        # sqlite is the only authoritative store, so the mirror is reconciled at boot
        # rather than on the next commit. Reconcile (not a bare repaint) because a
        # non-empty mirror that sqlite does not produce is orphan text: it has to be
        # archived as evidence first, never silently overwritten. A boot must never
        # fail because the store is over the document cap, so this is best-effort.
        try:
            with self._io_lock:
                # Ownership has to be in the store before anything reads it from there:
                # rows written while the marker was the only record backfill into
                # `note_ref`. Best-effort for the same reason as the reconciliation.
                self._memory_repo.backfill_note_refs()
                self._reconcile_mirror_with_sqlite_locked(now_iso=self._now_iso(), at_boot=True)
        except Exception as exc:
            logger.error(f"memory mirror reconciliation failed at boot: {exc}")

    def _ensure_layout(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.request_artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.mem_dir.mkdir(parents=True, exist_ok=True)
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self.index_dir.mkdir(parents=True, exist_ok=True)
        if not self.memory_file.exists():
            self.memory_file.write_text("", encoding="utf-8")
        else:
            current = self.memory_file.read_text(encoding="utf-8").strip()
            if current == "# Managed Memory Mirror":
                self.memory_file.write_text("", encoding="utf-8")
        if not self.queue_file.exists():
            self.queue_file.write_text("", encoding="utf-8")
        if not self.ops_file.exists():
            self.ops_file.write_text("", encoding="utf-8")
        if not self.failed_file.exists():
            self.failed_file.write_text("", encoding="utf-8")
        if not self.review_state_file.exists():
            self.review_state_file.write_text('{"sessions": {}}\n', encoding="utf-8")

    def _read_note_bodies(self) -> dict[str, str]:
        if not self.notes_dir.exists():
            return {}
        note_bodies: dict[str, str] = {}
        for path in self.notes_dir.glob("*.md"):
            try:
                note_bodies[path.stem] = path.read_text(encoding="utf-8")
            except OSError:
                continue
        return note_bodies

    def _restore_preserved_memory_state(self, *, document_text: str, note_bodies: dict[str, str]) -> None:
        preserved_document = str(document_text or "")
        if preserved_document.strip():
            current_document = self.memory_file.read_text(encoding="utf-8") if self.memory_file.exists() else ""
            if not current_document.strip():
                self._atomic_write_text(self.memory_file, preserved_document)
        for ref, body in dict(note_bodies or {}).items():
            note_path = self.notes_dir / note_file_name(ref)
            current_body = note_path.read_text(encoding="utf-8") if note_path.exists() else ""
            if note_path.exists() and current_body.strip():
                continue
            note_path.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write_text(note_path, str(body or ""))

    @staticmethod
    def _format_memory_time_minute(value: str) -> str:
        text = str(value or "").strip()
        if not text:
            return "unknown"
        try:
            return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return "unknown"

    @staticmethod
    def _note_content_sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _read_note_body_exact(path: Path) -> str:
        return path.read_bytes().decode("utf-8")

    @staticmethod
    def _note_kind_for_path(path: Path, index_dir: Path) -> str:
        return "category" if path.parent == index_dir else "ordinary"

    def _initialize_note_meta(self) -> None:
        repo = getattr(self, "_memory_repo", None)
        if repo is None or self._read_only_init:
            return
        existing = {(str(item.get("kind") or ""), str(item.get("ref") or "")) for item in repo.list_note_meta()}
        for directory, kind in ((self.notes_dir, "ordinary"), (self.index_dir, "category")):
            for path in directory.glob("*.md"):
                if (kind, path.stem) not in existing:
                    repo.mark_note_updated(path.stem, kind, "", self._note_content_sha256(path))

    def _sync_note_meta_from_file(self, path: Path, *, now_iso: str) -> bool:
        repo = getattr(self, "_memory_repo", None)
        if repo is None or not path.exists():
            return False
        kind = self._note_kind_for_path(path, self.index_dir)
        digest = self._note_content_sha256(path)
        current = repo.read_note_meta(path.stem, kind)
        if current is None:
            repo.mark_note_updated(path.stem, kind, "", digest)
            return False
        if str(current.get("content_sha256") or "") == digest:
            return False
        repo.mark_note_updated(path.stem, kind, now_iso, digest)
        return True

    def _write_note_text(
        self,
        path: Path,
        text: str,
        *,
        now_iso: str,
        operator_removed: bool = False,
    ) -> bool:
        normalized = str(text or "")
        previous = path.read_text(encoding="utf-8") if path.exists() else None
        if previous == normalized:
            repo = getattr(self, "_memory_repo", None)
            if repo is not None and repo.read_note_meta(path.stem, self._note_kind_for_path(path, self.index_dir)) is None:
                repo.mark_note_updated(
                    path.stem,
                    self._note_kind_for_path(path, self.index_dir),
                    "",
                    self._note_content_sha256(path),
                )
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write_text(path, normalized)
        repo = getattr(self, "_memory_repo", None)
        if repo is not None:
            repo.mark_note_updated(
                path.stem,
                self._note_kind_for_path(path, self.index_dir),
                now_iso,
                self._note_content_sha256(path),
            )
        self._sync_note_sections_for_path(path, now_iso=now_iso, operator_removed=operator_removed)
        return True

    def _note_meta_stale(self) -> list[dict[str, Any]]:
        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return []
        meta_by_key = {
            (str(item.get("kind") or ""), str(item.get("ref") or "")): item
            for item in repo.list_note_meta()
        }
        stale: list[dict[str, Any]] = []
        for directory, kind in ((self.notes_dir, "ordinary"), (self.index_dir, "category")):
            for path in directory.glob("*.md"):
                meta = meta_by_key.get((kind, path.stem))
                if meta is None:
                    continue
                actual = self._note_content_sha256(path)
                expected = str(meta.get("content_sha256") or "")
                if expected != actual:
                    stale.append(
                        {
                            "ref": path.stem,
                            "kind": kind,
                            "expected_sha256": expected,
                            "actual_sha256": actual,
                        }
                    )
        return sorted(stale, key=lambda item: (item["kind"], item["ref"]))

    @staticmethod
    def _parse_note_sections(body: str) -> list[dict[str, Any]]:
        text = str(body or "")
        if not text.strip():
            return []
        lines = text.splitlines(keepends=True)
        headings: list[tuple[int, str, str, int]] = []
        stack: list[tuple[int, str]] = []
        sibling_counts: dict[tuple[str, str], int] = {}
        for index, line in enumerate(lines):
            stripped = line.strip()
            match = re.match(r"^(#{1,6})\s+(.+)$", stripped)
            if match is None:
                continue
            level = len(match.group(1))
            title = match.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent_key = " > ".join(title for _level, title in stack)
            sibling_key = (parent_key, title)
            occurrence = sibling_counts.get(sibling_key, 0) + 1
            sibling_counts[sibling_key] = occurrence
            key_title = title if occurrence == 1 else f"{title}#{occurrence}"
            heading_path = " > ".join([*(title for _level, title in stack), key_title])
            headings.append((index, heading_path, stripped, level))
            stack.append((level, title))

        sections: list[dict[str, Any]] = []

        def append_section(section_key: str, heading_path: str, anchor: str, ordinal: int, content: str) -> None:
            if not content.strip():
                return
            section_id = "s" + hashlib.sha1(section_key.encode("utf-8")).hexdigest()[:12]
            sections.append(
                {
                    "section_id": section_id,
                    "section_key": section_key,
                    "heading_path": heading_path,
                    "anchor": anchor,
                    "ordinal": ordinal,
                    "content": content,
                    "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                }
            )

        first_heading = headings[0][0] if headings else len(lines)
        preamble = "".join(lines[:first_heading])
        append_section("(preamble)", "", "", 0, preamble)
        for position, (start, heading_path, anchor, _level) in enumerate(headings):
            end = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
            append_section(heading_path, heading_path, anchor, position + 1, "".join(lines[start:end]))
        cursor = 0
        for section in sections:
            start = text.find(section["content"], cursor)
            if start < 0:
                continue
            end = start + len(section["content"])
            section["start_char"] = start
            section["end_char"] = end
            cursor = end
        return sections

    def _initialize_note_sections(self) -> None:
        repo = getattr(self, "_memory_repo", None)
        if repo is None or self._read_only_init:
            return
        for directory, kind in ((self.notes_dir, "ordinary"), (self.index_dir, "category")):
            for path in directory.glob("*.md"):
                repo.sync_note_sections(
                    note_key=f"{kind}:{path.stem}",
                    sections=self._parse_note_sections(self._read_note_body_exact(path)),
                    refresh_existing=False,
                )

    def _sync_note_sections_for_path(
        self,
        path: Path,
        *,
        now_iso: str,
        operator_removed: bool = False,
    ) -> None:
        repo = getattr(self, "_memory_repo", None)
        if repo is None or not path.exists():
            return
        kind = self._note_kind_for_path(path, self.index_dir)
        repo.sync_note_sections(
            note_key=f"{kind}:{path.stem}",
            sections=self._parse_note_sections(self._read_note_body_exact(path)),
            now_iso=now_iso,
            operator_removed=operator_removed,
        )

    @staticmethod
    def _note_section_evidence_hints(body: str) -> dict[str, list[str]]:
        hints: dict[str, list[str]] = {}
        for section in MemoryManager._parse_note_sections(body):
            matched = [
                " ".join(line.split()).strip(" -")
                for line in str(section.get("content") or "").splitlines()
                if re.search(r"作废|改为|不再使用|取代|替代|定版", line)
            ]
            if matched:
                hints[str(section["section_id"])] = matched[:3]
        return hints

    def _note_section_review_candidates(self, body: str) -> list[dict[str, Any]]:
        sections = self._parse_note_sections(body)
        hints = self._note_section_evidence_hints(body)
        candidates: list[dict[str, Any]] = []
        for source in sections:
            source_id = str(source["section_id"])
            if source_id not in hints:
                continue
            source_terms = self._memory_request_terms(str(source.get("content") or ""))
            scored: list[tuple[int, int, dict[str, Any]]] = []
            for target in sections:
                target_id = str(target["section_id"])
                if target_id == source_id:
                    continue
                target_terms = self._memory_request_terms(str(target.get("content") or ""))
                shared = source_terms & target_terms
                if shared:
                    scored.append((len(shared), int(target.get("ordinal") or 0), target))
            scored.sort(key=lambda item: (-item[0], item[1]))
            for score, _ordinal, target in scored[:2]:
                candidates.append(
                    {
                        "hint_section_id": source_id,
                        "hint_section_key": str(source["section_key"]),
                        "other_section_id": str(target["section_id"]),
                        "other_section_key": str(target["section_key"]),
                        "shared_terms": sorted((source_terms & self._memory_request_terms(str(target.get("content") or ""))))[:8],
                        "evidence_hints": hints[source_id],
                        "score": score,
                    }
                )
        return candidates

    def _note_section_cards(self, note_key: str, *, body: str | None = None) -> list[dict[str, Any]]:
        hints = self._note_section_evidence_hints(body or "")
        return [
            {
                "section_id": str(row.get("section_id") or ""),
                "section_key": str(row.get("section_key") or ""),
                "status": str(row.get("status") or "unknown"),
                "scope_key": str(row.get("scope_key") or ""),
                "superseded_by": str(row.get("superseded_by") or ""),
                "decision_at": self._format_memory_time_minute(str(row.get("decision_at") or "")),
                "evidence": str(row.get("evidence") or ""),
                "evidence_hints": hints.get(str(row.get("section_id") or ""), []),
            }
            for row in self._memory_repo.list_note_sections(note_key)
        ]

    def _note_section_meta_stale(self) -> list[dict[str, Any]]:
        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return []
        parsed_by_note: dict[str, dict[str, dict[str, Any]]] = {}
        for directory, kind in ((self.notes_dir, "ordinary"), (self.index_dir, "category")):
            for path in directory.glob("*.md"):
                note_key = f"{kind}:{path.stem}"
                parsed_by_note[note_key] = {
                    str(section["section_id"]): section
                    for section in self._parse_note_sections(self._read_note_body_exact(path))
                }
        rows = repo.list_note_sections()
        rows_by_id = {
            (str(row.get("note_key") or ""), str(row.get("section_id") or "")): row
            for row in rows
        }
        by_note: dict[str, set[str]] = {}
        for row in rows:
            by_note.setdefault(str(row.get("note_key") or ""), set()).add(str(row.get("section_id") or ""))
        stale: list[dict[str, Any]] = []
        for row in rows:
            note_key = str(row.get("note_key") or "")
            section_id = str(row.get("section_id") or "")
            parsed = parsed_by_note.get(note_key, {}).get(section_id)
            if row.get("status") == "superseded":
                replacement = rows_by_id.get((note_key, str(row.get("superseded_by") or "")))
                if row.get("superseded_by") and replacement is None:
                    stale.append(
                        {
                            "note_key": note_key,
                            "section_id": section_id,
                            "reason": "broken_supersession_reference",
                        }
                    )
                continue
            if parsed is None:
                stale.append(
                    {
                        "note_key": note_key,
                        "section_id": section_id,
                        "reason": "section_missing",
                    }
                )
                continue
            if str(row.get("content_sha256") or "") != str(parsed.get("content_sha256") or ""):
                stale.append(
                    {
                        "note_key": note_key,
                        "section_id": section_id,
                        "reason": "content_hash_mismatch",
                        "expected_sha256": str(row.get("content_sha256") or ""),
                        "actual_sha256": str(parsed.get("content_sha256") or ""),
                    }
                )
            elif str(row.get("section_key") or "") != str(parsed.get("section_key") or ""):
                stale.append(
                    {
                        "note_key": note_key,
                        "section_id": section_id,
                        "reason": "anchor_mismatch",
                    }
                )
        for note_key, parsed in parsed_by_note.items():
            known = by_note.get(note_key, set())
            for section_id in sorted(set(parsed) - known):
                stale.append(
                    {
                        "note_key": note_key,
                        "section_id": section_id,
                        "reason": "section_not_indexed",
                    }
                )
        return sorted(stale, key=lambda item: (item["note_key"], item["section_id"], item["reason"]))

    def start(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="g3ku-memory-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def snapshot_text(self, **_: Any) -> str:
        if not self.memory_file.exists():
            return ""
        return self.memory_file.read_text(encoding="utf-8").strip()

    def _resident_entries(self, rows: list[dict[str, Any]], *, now_iso: str | None = None) -> list[MemoryEntry]:
        """The block's rows in the one order that defines line numbers.

        `list_memories()` is `ORDER BY created_at, memory_id` and retired rows drop out, so
        line N is `entries[N-1]` for the renderer, for the model's addressing and for the
        byte price all at once. Compression and warming flip a flag only - they never move a
        line; only inserts and deletes do, which is why a batch may pin line numbers to the
        snapshot it started from.
        """
        entries: list[MemoryEntry] = []
        for row in rows:
            if str(row.get("consolidated_into") or "").strip():
                # Retired: the row stays (body, ownership, audit), the resident block drops it.
                continue
            updated_at = str(row.get("updated_at") or now_iso or self._now_iso())
            date_text = self._memory_date_text(updated_at)
            memory_body = str(row.get("memory_body") or "").strip()
            minimal_memory = str(row.get("minimal_memory") or "").strip()
            # The column is the whole relationship; what the reader sees is the derived
            # handle, so the resident line adds no topic beyond the stored text itself.
            note_ref = str(row.get("note_ref") or "").strip()
            summary = minimal_memory if row.get("is_compressed") else memory_body
            entries.append(
                MemoryEntry(
                    memory_id=str(row["memory_id"]),
                    date_text=date_text,
                    source=str(row["source"]),
                    summary=summary,
                    note_ref=note_handle(note_ref),
                )
            )
        return entries

    def resident_lines(self) -> list[MemoryEntry]:
        """The live resident entries in line order - the address book the model's lines mean."""

        return self._resident_entries(self._memory_repo.list_memories())

    def _resident_line_map(
        self, rows: list[dict[str, Any]], *, now_iso: str | None = None
    ) -> dict[str, str]:
        return {
            entry.memory_id: format_memory_entry(entry)
            for entry in self._resident_entries(rows, now_iso=now_iso)
        }

    def _record_memory_revision_locked(
        self,
        *,
        now_iso: str,
        op: str,
        rows_before: list[dict[str, Any]],
        rows_after: list[dict[str, Any]],
        changed_note_refs: list[str] | None = None,
    ) -> int:
        """记下这次提交对**居民行**造成的可见变化；没有净变化就不写修订。

        判据是渲染后的行：同一 id 改写、压缩降级、行序变化都算变化，计数器更新不算。
        退场行也进修订（`Deleted memories:` 一节），这样增量能表达"这行不再有效"，
        不必为了删除重发整份文档。
        """
        before = self._resident_line_map(rows_before, now_iso=now_iso)
        after = self._resident_line_map(rows_after, now_iso=now_iso)
        added = [memory_id for memory_id in after if memory_id not in before]
        changed = [
            memory_id
            for memory_id in after
            if memory_id in before and after[memory_id] != before[memory_id]
        ]
        retired = [memory_id for memory_id in before if memory_id not in after]
        normalized_note_refs = sorted(
            {str(item or "").strip() for item in list(changed_note_refs or []) if str(item or "").strip()}
        )
        if not (added or changed or retired or normalized_note_refs):
            return 0
        visible = set(added) | set(changed)
        parts: list[str] = []
        visible_text = "".join(
            after[memory_id] for memory_id in after if memory_id in visible
        ).strip()
        if visible_text:
            parts.append(visible_text)
        deleted_text = "\n".join(
            f"- {before[memory_id].strip()}"
            for memory_id in before
            if memory_id in set(retired)
        ).strip()
        if deleted_text:
            parts.append(f"{MEMORY_DELETED_HEADING}\n{deleted_text}")
        rendered = "\n".join(parts).strip()
        return self._memory_repo.append_revision(
            created_at=now_iso,
            op=op,
            added_ids=added,
            changed_ids=changed,
            retired_ids=retired,
            changed_note_refs=normalized_note_refs,
            rendered=rendered,
        )

    def latest_memory_revision(self) -> int:
        """当前文档对应的最新修订号；没有修订的存量库返回 0。"""
        try:
            return int(self._memory_repo.latest_revision())
        except Exception:
            return 0

    def memory_notice_delta(self, *, since_rev: int, now_iso: str | None = None) -> dict[str, Any]:
        """会话通知车道用的一跳增量：`since_rev` 之后的可见变化。

        只投增量（新增/改写行 + `Deleted memories:` 行 + note 新鲜度）。整份文档只在
        基座初始化与压缩边界出现，这里不再按大小或归并类型改投整篇。
        """
        latest = self.latest_memory_revision()
        since = max(int(since_rev or 0), 0)
        revisions = self._memory_repo.revisions_after(since)
        if not revisions:
            return {"rev": latest, "from_rev": since, "text": "", "rebase": False}
        visible: list[str] = []
        deleted: list[str] = []
        changed_note_refs: set[str] = set()
        seen: set[str] = set()
        for item in revisions:
            for line in str(item.get("rendered") or "").splitlines():
                key = line.strip()
                if not key or key in seen or key == MEMORY_DELETED_HEADING:
                    continue
                seen.add(key)
                (deleted if key.startswith("- ") else visible).append(key)
            try:
                refs = json.loads(str(item.get("changed_note_refs") or "[]"))
            except (TypeError, ValueError):
                refs = []
            if isinstance(refs, list):
                changed_note_refs.update(str(ref or "").strip() for ref in refs if str(ref or "").strip())
        parts: list[str] = []
        if visible:
            parts.append("\n".join(visible))
        if deleted:
            parts.append("\n".join([MEMORY_DELETED_HEADING, *deleted]))
        updated_notes: list[str] = []
        removed_notes: list[str] = []
        category_names = self._category_note_names()
        for ref in sorted(changed_note_refs):
            kind = "category" if ref in category_names else "ordinary"
            path = (self.index_dir if kind == "category" else self.notes_dir) / note_file_name(ref)
            if not path.exists():
                removed_notes.append(f"- {ref} ({kind})")
                continue
            meta = self._memory_repo.read_note_meta(ref, kind) or {}
            updated_at = self._format_memory_time_minute(str(meta.get("updated_at") or ""))
            updated_notes.append(f"- {ref} ({kind}, updated_at={updated_at})")
        if updated_notes:
            parts.append("\n".join(["Updated notes:", *updated_notes]))
        if removed_notes:
            parts.append("\n".join(["Removed notes:", *removed_notes]))
        return {"rev": latest, "from_rev": since, "text": "\n".join(parts).strip(), "rebase": False}

    def reformat_store(self, *, now_iso: str | None = None) -> dict[str, Any]:
        """The one pass that moves everything to the current on-disk shape.

        The resident block is repainted from sqlite, so the new line format arrives with
        the repaint; the only data fix needed first is a stored row whose text spans
        several lines, which no longer has a rendering. Ids keep their stored length - the
        block prints none, so regrowing them would move nothing the reader sees.
        """

        effective_now = str(now_iso or self._now_iso())
        before_bytes = len(self.snapshot_text())
        flattened = self._memory_repo.flatten_multiline_text(now_iso=effective_now)
        self._rebuild_memory_snapshot_from_sqlite(now_iso=effective_now)
        return {
            "ok": True,
            "flattened_rows": flattened,
            "chars_before": before_bytes,
            "chars_after": len(self.snapshot_text()),
            "resident_rows": len(self.resident_lines()),
        }

    def search_retired_and_notes(self, keywords: list[str]) -> dict[str, Any]:
        """Raw keyword hits over this domain's retired rows and ordinary notes.

        The caller merges domains, orders and pages; this only reads the two surfaces the
        caller's context does not already carry.
        """

        from g3ku.agent.memory_search import search_memory_surfaces

        return search_memory_surfaces(
            rows=self._memory_repo.list_memories(),
            notes_dir=self.notes_dir,
            keywords=list(keywords or []),
        )

    def touch_retired_rows(
        self,
        memory_ids: list[str],
        *,
        now_iso: str | None = None,
        timeout: float | None = None,
    ) -> list[str]:
        """Caller-side usage signal: warm the retired rows that were actually used.

        Best effort by design: a read tool must still answer when the store is busy or
        read-only, so a failure is logged and the caller gets an empty list.
        """

        repo = getattr(self, "_memory_repo", None)
        if repo is None or self._read_only_init:
            return []
        try:
            touched = repo.touch_retired_rows(
                list(memory_ids or []),
                now_iso=str(now_iso or self._now_iso()),
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"memory touch failed for retired rows: {exc}")
            return []
        if touched:
            self.enqueue_reflux_request()
        return touched

    def touch_retired_rows_by_note(
        self,
        note_ref: str,
        *,
        now_iso: str | None = None,
        timeout: float | None = None,
    ) -> list[str]:
        """Same signal, for every retired row that owns the note a caller just read."""

        repo = getattr(self, "_memory_repo", None)
        if repo is None or self._read_only_init:
            return []
        try:
            touched = repo.touch_retired_rows_by_note(
                str(note_ref or ""),
                now_iso=str(now_iso or self._now_iso()),
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"memory touch failed for note {note_ref}: {exc}")
            return []
        if touched:
            self.enqueue_reflux_request()
        return touched

    def enqueue_reflux_request(self) -> bool:
        """Ask the worker to settle a reflux; at most one machine row waits at a time.

        The settlement reads the store, not the queue, so a second row would only repeat
        the same decision one tick later.
        """

        if self._read_only_init:
            return False
        try:
            rows = self._read_queue_requests()
            if any(_is_machine_reflux_row(row) for row in rows):
                return False
            rows.append(
                self._normalize_queue_request(
                    MemoryQueueRequest(
                        op="reflux",
                        decision_source="self",
                        payload_text="",
                        created_at=self._now_iso(),
                        request_id=self._request_id("reflux"),
                        trigger_source="memory_usage_signal",
                    )
                )
            )
            self._write_queue_requests(rows)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"memory reflux enqueue failed: {exc}")
            return False

    def _reflux_candidates(self) -> list[dict[str, Any]]:
        """Retired rows a caller actually used that outrank the coldest row we still keep.

        `compression_candidates()` is the one survival order both capacity steps read, so
        "warmer than the coldest resident row" is a position in that list rather than a
        second ranking. Warmest first: the budget goes to the rows most worth keeping.
        """

        ordered = self._memory_repo.compression_candidates()
        coldest_resident = next(
            (
                index
                for index, row in enumerate(ordered)
                if not str(row.get("consolidated_into") or "").strip()
            ),
            None,
        )
        if coldest_resident is None:
            return []
        candidates = [
            row
            for row in ordered[coldest_resident + 1 :]
            if str(row.get("consolidated_into") or "").strip()
            and str(row.get("last_touched_at") or "").strip()
        ]
        candidates.reverse()
        return candidates

    def _reflux_budget_chars(self) -> int:
        """Room a reflux may spend: up to the trigger line, minus the headroom we keep."""

        trigger = _compress_trigger_chars(self.config.document)
        return max(trigger - _REFLUX_HEADROOM_CHARS - self._resident_memory_chars(), 0)

    def _reflux_row_cost(self, row: dict[str, Any]) -> int:
        """What the row will cost once it is back, measured with the mirror's own ruler."""

        probe = dict(row)
        probe["consolidated_into"] = ""
        return self._row_rendered_chars(probe)

    def _run_reflux_settlement(self, *, now_iso: str, request_ids: list[str]) -> dict[str, Any]:
        """Bring the warmest used rows back, within the room the block still has.

        No revision is written: a row that comes back changes the mirror, and the session
        picks the new base up at its next boundary - notifying it here would open a second
        path into message index 1.
        """

        budget = self._reflux_budget_chars()
        picked: list[tuple[dict[str, Any], int]] = []
        used = 0
        for row in self._reflux_candidates():
            cost = self._reflux_row_cost(row)
            if cost <= 0 or used + cost > budget:
                continue
            used += cost
            picked.append((row, cost))
        if not picked:
            return {"refluxed": [], "chars": 0}

        rows_before = self._memory_repo.list_memories()
        try:
            refluxed = self._memory_repo.reflux_rows(
                [str(row.get("memory_id") or "").strip() for row, _cost in picked]
            )
            self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
        except Exception:
            try:
                self._memory_repo.restore_rows(rows_before=rows_before)
                self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
            except Exception as restore_exc:
                logger.error(f"memory reflux rollback failed: {restore_exc}")
            raise

        priced = {str(row.get("memory_id") or "").strip(): (row, cost) for row, cost in picked}
        changes: list[dict[str, Any]] = []
        for memory_id in refluxed:
            if memory_id not in priced:
                continue
            row, rendered_chars = priced[memory_id]
            # Keep the returned body in the ledger, like a consolidation keeps what left.
            summary = (row.get("memory_body") or row.get("minimal_memory")) or ""
            changes.append(
                {
                    "type": "reflux",
                    "memory_id": memory_id,
                    "content": str(summary).strip(),
                    "passed_count": int(row.get("passed_count") or 0),
                    "refresh_count": int(row.get("refresh_count") or 0),
                    "last_touched_at": str(row.get("last_touched_at") or ""),
                    "rendered_chars": int(rendered_chars),
                }
            )
        self._append_ops_payload(
            {
                "batch_id": self._request_id("reflux"),
                "op": "reflux",
                "source_op": "reflux",
                "status": "applied",
                "processed_at": now_iso,
                "request_ids": [str(item or "").strip() for item in list(request_ids or []) if str(item or "").strip()],
                "request_count": len(list(request_ids or [])),
                "decision_sources": ["self"],
                "session_keys": [""],
                "memory_domains": [""],
                "domain_keys": [""],
                "payload_texts": [""],
                "trigger_sources": ["memory_usage_signal"],
                "memory_chars_after": self._resident_memory_chars(),
                "changes": changes,
            }
        )
        return {"refluxed": [str(item["memory_id"]) for item in changes], "chars": used}

    def _settle_pending_reflux(self, now_iso: str) -> None:
        """One machine settlement per tick, before any batch is collected.

        The row is dropped whether or not it found room: a reflux is an opportunity, not a
        request, so it never parks and never waits for an operator.
        """

        rows = [row for row in self._read_queue_requests() if _is_machine_reflux_row(row)]
        if not rows:
            return
        request_ids = [str(row.request_id or "").strip() for row in rows if str(row.request_id or "").strip()]
        try:
            self._run_reflux_settlement(now_iso=now_iso, request_ids=request_ids)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"memory reflux settlement failed: {exc}")
        self._drop_request_ids(set(request_ids))

    def memory_row(self, memory_id: str) -> dict[str, Any] | None:
        """One stored row whatever state it is in, for callers that resolve an id."""

        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return None
        try:
            return repo.row_by_id(memory_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"memory row lookup failed for {memory_id}: {exc}")
            return None

    async def enqueue_retired_edit_request(
        self,
        *,
        session_key: str,
        decision_source: str,
        payload_text: str,
        trigger_source: str,
        retired_memory_ids: list[str],
        node_id: str = "",
        task_id: str = "",
        memory_domain: str = "",
        domain_key: str = "",
    ) -> dict[str, Any]:
        """Queue a change aimed at retired rows; the lane resolves the ids when it runs."""

        ids = [str(item or "").strip() for item in list(retired_memory_ids or []) if str(item or "").strip()]
        payload = str(payload_text or "").strip()
        if not ids:
            return {"ok": False, "status": "rejected", "reason": "retired_memory_ids_required"}
        if not payload:
            return {"ok": False, "status": "rejected", "reason": "empty_payload"}
        request = MemoryQueueRequest(
            op="retired_edit",
            decision_source=self._normalize_decision_source(decision_source),
            payload_text=payload,
            created_at=self._now_iso(),
            session_key=str(session_key or "").strip(),
            node_id=str(node_id or "").strip(),
            task_id=str(task_id or "").strip(),
            memory_domain=str(memory_domain or "").strip().lower(),
            domain_key=str(domain_key or "").strip(),
            trigger_source=str(trigger_source or "").strip(),
            request_id=self._request_id("retired_edit"),
            retired_memory_ids=ids,
        )
        # Ahead of the review backlog like any other submission, but never merged with it:
        # the runtime lane takes one row at a time.
        self._insert_queue_request_runtime(request)
        return {"ok": True, "request_id": request.request_id, "status": "queued"}

    def _reroute_retired_edit_rows(self, now_iso: str) -> None:
        """Re-address a retired-edit row whose target moved, instead of refusing it.

        The memory agent reads the newest store, so a row that flowed back is an ordinary
        resident row now: the request becomes a normal write that names the ids as a hint.
        A row that is gone from the store has nothing left to change, so it is dropped with
        a ledger line rather than replayed against nothing.
        """

        rows = self._read_queue_requests()
        if not any(str(row.op or "").strip().lower() == "retired_edit" for row in rows):
            return
        updated: list[MemoryQueueRequest] = []
        changed = False
        for row in rows:
            if str(row.op or "").strip().lower() != "retired_edit":
                updated.append(row)
                continue
            if self._global_queue_access_revoked(MemoryBatch(op=row.op, items=[row])):
                updated.append(row)
                continue
            still_retired: list[str] = []
            back_in_block: list[str] = []
            gone: list[str] = []
            for memory_id in list(getattr(row, "retired_memory_ids", []) or []):
                stored = self._memory_repo.row_by_id(memory_id)
                if stored is None:
                    gone.append(memory_id)
                elif str(stored.get("consolidated_into") or "").strip():
                    still_retired.append(memory_id)
                else:
                    back_in_block.append(memory_id)
            if not back_in_block and not gone:
                updated.append(row)
                continue
            changed = True
            if still_retired:
                updated.append(
                    self._normalize_queue_request(replace(row, retired_memory_ids=still_retired))
                )
            if back_in_block:
                updated.append(
                    self._normalize_queue_request(
                        replace(
                            row,
                            op="write",
                            request_id=self._request_id("write"),
                            payload_text=(
                                f"{str(row.payload_text or '').strip()}\n"
                                f"（这些记忆现在在常驻块里，按内容找到它们：{', '.join(back_in_block)}）"
                            ),
                            retired_memory_ids=[],
                        )
                    )
                )
            if gone and not still_retired and not back_in_block:
                self._append_ops_payload(
                    {
                        "batch_id": self._request_id("retired_edit"),
                        "op": "retired_edit",
                        "source_op": "retired_edit",
                        "status": "discarded",
                        "discard_reason": "retired_memory_gone",
                        "processed_at": now_iso,
                        "request_ids": [str(row.request_id or "").strip()],
                        "request_count": 1,
                        "decision_sources": [str(row.decision_source or "")],
                        "session_keys": [str(row.session_key or "")],
                        "memory_domains": [str(row.memory_domain or "")],
                        "domain_keys": [str(row.domain_key or "")],
                        "payload_texts": [str(row.payload_text or "")],
                    }
                )
        if changed:
            self._write_queue_requests(updated)

    def _retired_edit_agent_system_prompt(self) -> str:
        return load_prompt("memory_retired_editor.md").strip()

    def _retired_edit_agent_tools(self, session: _RetiredEditToolSession) -> list[_MemoryTool]:
        def memory_read_note(ref: str) -> str:
            """Read one ordinary note by ref without the .md suffix."""

            return session.read_note(ref)

        def memory_retired_apply(
            edits: list[_RetiredEditItem] | None = None,
            deletes: list[_RetiredDeleteItem] | None = None,
            note_upserts: dict[str, str] | None = None,
            note_edits: dict[str, list[dict[str, str]]] | None = None,
            no_change_reason: str | None = None,
        ) -> dict[str, Any]:
            """Stage one complete batch over the retired memories this request named.

            `edits` rewrites a memory's body, its minimal line or its retrieval keyword;
            `deletes` removes one for good and needs a reason; `note_upserts` and
            `note_edits` only reach the notes those memories already own. A batch that
            deletes a row or writes a note lands only after `memory_retired_confirm`.
            """

            return session.apply_batch(
                edits=[
                    item if isinstance(item, dict) else item.model_dump() for item in list(edits or [])
                ],
                deletes=[
                    item if isinstance(item, dict) else item.model_dump() for item in list(deletes or [])
                ],
                note_upserts=dict(note_upserts or {}),
                note_edits=dict(note_edits or {}),
                no_change_reason=no_change_reason,
            )

        def memory_retired_confirm() -> dict[str, Any]:
            """Land the staged batch that deletes a row or writes a note."""

            return session.confirm()

        return [
            _build_memory_tool(name="memory_read_note", fn=memory_read_note),
            _build_memory_tool(name="memory_retired_apply", fn=memory_retired_apply),
            _build_memory_tool(name="memory_retired_confirm", fn=memory_retired_confirm),
        ]

    def _retired_edit_agent_user_prompt(self, *, batch: MemoryBatch, repair_reason: str) -> str:
        requests = [
            {
                "request_id": item.request_id,
                "op": item.op,
                "payload_text": item.payload_text,
                "created_at": item.created_at,
            }
            for item in batch.items
        ]
        rows = {
            str(row.get("memory_id") or "").strip(): row
            for row in self._memory_repo.list_memories()
        }
        offered: list[str] = []
        for item in batch.items:
            for memory_id in list(getattr(item, "retired_memory_ids", []) or []):
                normalized = str(memory_id or "").strip()
                if normalized and normalized not in offered:
                    offered.append(normalized)
        blocks: list[str] = []
        for index, memory_id in enumerate(offered, start=1):
            row = rows.get(memory_id)
            if row is None or not str(row.get("consolidated_into") or "").strip():
                continue
            head = (
                f"{index}) [memory_id={memory_id}] "
                f"keyword={str(row.get('retrieval_keyword') or '(none)')}"
            )
            note_ref = str(row.get("note_ref") or "").strip()
            if note_ref:
                head += f" (note: {note_ref})"
            block = f"{head}\nmemory_body: {str(row.get('memory_body') or '').strip()}"
            if note_ref:
                try:
                    note_body = (self.notes_dir / note_file_name(note_ref)).read_text(encoding="utf-8")
                except OSError:
                    note_body = ""
                if note_body.strip():
                    block += f"\nnote_body ({note_ref}):\n{note_body.strip()}"
            blocks.append(block)
        repair_block = f"\n上一轮输出无效：{repair_reason}\n请修复后重试。\n" if repair_reason else ""
        return (
            "下面是本批可以改的退场记忆。它们已经不在常驻块里，所以按 memory_id 寻址，"
            "没有行号：\n"
            f"{chr(10).join(blocks) if blocks else '(本批没有仍在退场的目标)'}\n\n"
            f"待处理请求：\n{self._memory_request_prompt_block(requests)}\n"
            "提交要求：\n"
            "- 只允许用 memory_retired_apply 交一次；改完重交会覆盖前一版并作废它的确认。\n"
            "- edits 的 memory_id 只能取本批交来的那些；正文仍是一行，minimal_memory 不得长于正文。\n"
            "- keyword 改掉以后，这条记忆就靠新词被 memory_search 找回来：必须精确，不许笼统。\n"
            "- deletes 会把这条记忆连同它独占的 note 一起删掉，必须给 reason。\n"
            "- note_upserts / note_edits 只能动这些记忆已经拥有的 note。\n"
            "- 涉及 deletes 或 note 写入的批次要再调一次 memory_retired_confirm 才落地。\n"
            "- 本轮无需任何变更时单独提交 no_change_reason。\n"
            f"{repair_block}"
        )

    def _build_retired_edit_from_apply_batch(
        self,
        *,
        batch: MemoryBatch,
        session: _RetiredEditToolSession,
    ) -> _MemoryValidatedWrite:
        if not isinstance(session.applied_batch, dict):
            raise _MemoryAgentValidationError(
                "retired edit agent must stage a batch with memory_retired_apply"
            )
        if session.batch_needs_confirm() and session.confirm_count != 1:
            raise _MemoryAgentValidationError(
                "memory_retired_confirm is required before this batch lands"
            )
        payload = dict(session.applied_batch)
        offered = {
            str(memory_id or "").strip()
            for item in list(batch.items or [])
            for memory_id in list(getattr(item, "retired_memory_ids", []) or [])
            if str(memory_id or "").strip()
        }
        rows = {
            str(row.get("memory_id") or "").strip(): row
            for row in self._memory_repo.list_memories()
        }
        summary_limit = int(getattr(self.config.document, "summary_max_chars", 300) or 300)

        def _retired_row(field: str, index: int, memory_id: str) -> dict[str, Any]:
            if memory_id not in offered:
                raise _MemoryAgentValidationError(
                    f"{field}[{index}]: {memory_id or '(empty)'} was not offered in this batch"
                )
            row = rows.get(memory_id)
            if row is None:
                raise _MemoryAgentValidationError(f"{field}[{index}]: {memory_id} is not in the store")
            if not str(row.get("consolidated_into") or "").strip():
                raise _MemoryAgentValidationError(f"{field}[{index}]: {memory_id} is not retired")
            return row

        edits: list[dict[str, str]] = []
        for index, item in enumerate(list(payload.get("edits") or [])):
            memory_id = str(item.get("memory_id") or "").strip()
            row = _retired_row("edits", index, memory_id)
            raw_content = str(item.get("content") or "").strip()
            content = (
                self._normalize_memory_content_text(raw_content, field=f"edits[{index}].content")
                if raw_content
                else str(row.get("memory_body") or "")
            )
            body_changed = content != str(row.get("memory_body") or "")
            raw_minimal = str(item.get("minimal_memory") or "").strip()
            if raw_minimal:
                minimal = self._normalize_minimal_memory_text(
                    raw_minimal, summary_max_chars=summary_limit
                )
            elif body_changed:
                minimal = content
            else:
                minimal = str(row.get("minimal_memory") or "")
            if len(minimal) > len(content):
                raise _MemoryAgentValidationError(self._minimal_too_long_message(len(minimal), len(content)))
            keyword = str(row.get("retrieval_keyword") or "")
            raw_keyword = str(item.get("keyword") or "").strip()
            if raw_keyword:
                shape_error = _keyword_shape_error(raw_keyword)
                if shape_error:
                    raise _MemoryAgentValidationError(f"edits[{index}].keyword: {shape_error}")
                keyword = raw_keyword
            edits.append(
                {
                    "memory_id": memory_id,
                    "content": content,
                    "minimal_memory": minimal,
                    "keyword": keyword,
                }
            )

        deletes: list[dict[str, str]] = []
        for index, item in enumerate(list(payload.get("deletes") or [])):
            memory_id = str(item.get("memory_id") or "").strip()
            _retired_row("deletes", index, memory_id)
            reason = str(item.get("reason") or "").strip()
            if not reason:
                raise _MemoryAgentValidationError(f"deletes[{index}].reason must not be empty")
            deletes.append({"memory_id": memory_id, "reason": reason})

        changed_keywords = [
            {"memory_id": item["memory_id"], "keyword": item["keyword"]}
            for item in edits
            if item["keyword"] != str(rows.get(item["memory_id"], {}).get("retrieval_keyword") or "")
        ]
        if changed_keywords:
            self._refuse_over_broad_keywords(
                retirements=changed_keywords, rows=rows, already_retired=True
            )

        owned_refs = {
            str(rows[memory_id].get("note_ref") or "").strip()
            for memory_id in offered
            if memory_id in rows
        } - {""}
        note_upserts = {str(ref or "").strip(): str(body or "") for ref, body in dict(payload.get("note_upserts") or {}).items()}
        note_edits = dict(payload.get("note_edits") or {})
        for ref in [*note_upserts, *note_edits]:
            if str(ref or "").strip() not in owned_refs:
                raise _MemoryAgentValidationError(
                    f"note {ref} is not owned by a memory offered in this batch"
                )

        return _MemoryValidatedWrite(
            document_text=self._managed_document_text(
                self._document_text_from_sqlite_rows(self._memory_repo.list_memories())
            ),
            note_writes=note_upserts,
            note_refs_written=sorted(note_upserts),
            memory_chars_after=self._resident_memory_chars(),
            document_preview=self._document_preview(self.snapshot_text()),
            is_retired_edit=True,
            retired_edits=edits,
            retired_deletes=deletes,
            note_upserts=note_upserts,
            note_edits=note_edits,
            noop_reason=str(payload.get("no_change_reason") or "").strip(),
            original_bodies=self._memory_repo.fetch_bodies(
                [item["memory_id"] for item in edits] + [item["memory_id"] for item in deletes]
            ),
            commit_op="retired_edit",
        )

    def _commit_retired_edit_locked(self, validated: _MemoryValidatedWrite, *, now_iso: str) -> None:
        """Rewrite or remove retired rows; the resident block never sees this commit.

        No structured resident mutation runs, so no resident revision is written - only a
        note this batch touched still produces the note-only revision the notice lane
        expects.
        """

        rows_before = self._memory_repo.list_memories()
        rows_before_by_id = {str(row.get("memory_id") or "").strip(): row for row in rows_before}
        changed_note_refs: set[str] = set()
        for ref, body in dict(validated.note_writes or {}).items():
            note_path = self._note_write_path(ref)
            if self._write_note_text(note_path, body, now_iso=now_iso):
                changed_note_refs.add(str(ref or "").strip())
        edit_paths = {
            str(ref): self._note_edit_target(str(ref)) for ref in dict(validated.note_edits or {})
        }
        edit_hashes_before = {
            ref: self._note_content_sha256(path) if path.exists() else ""
            for ref, path in edit_paths.items()
        }
        validated.note_edit_results = self._apply_note_edits_locked(
            validated.note_edits, now_iso=now_iso
        )
        for ref, path in edit_paths.items():
            if path.exists() and self._note_content_sha256(path) != edit_hashes_before[ref]:
                changed_note_refs.add(ref)
        for ref in sorted(changed_note_refs):
            path = self._note_edit_target(ref)
            if path.exists():
                self._sync_note_sections_for_path(path, now_iso=now_iso)

        try:
            outcome = self._memory_repo.apply_retired_edit(
                edits=validated.retired_edits,
                deletes=[str(item.get("memory_id") or "").strip() for item in validated.retired_deletes],
                now_iso=now_iso,
            )
            self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
        except Exception:
            try:
                self._memory_repo.restore_rows(rows_before=rows_before)
                self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
            except Exception as restore_exc:
                logger.error(f"memory retired edit rollback failed: {restore_exc}")
            raise

        rows_after = self._memory_repo.list_memories()
        owned_after = {
            str(row.get("note_ref") or "").strip() for row in rows_after if str(row.get("note_ref") or "").strip()
        }
        written_refs = {str(ref or "").strip() for ref in list(validated.note_refs_written or [])}
        for memory_id in outcome["deleted"]:
            ref = str(rows_before_by_id.get(memory_id, {}).get("note_ref") or "").strip()
            if not ref or ref in owned_after or ref in written_refs:
                continue
            try:
                (self.notes_dir / note_file_name(ref)).unlink()
            except OSError:
                continue
            self._memory_repo.delete_note_meta(ref, "ordinary")
            self._memory_repo.delete_note_sections(f"ordinary:{ref}")
            validated.reaped_notes.append({"note_ref": ref, "reason": "memory_deleted"})
            changed_note_refs.add(ref)

        self._record_memory_revision_locked(
            now_iso=now_iso,
            op="retired_edit",
            rows_before=rows_before,
            rows_after=rows_after,
            changed_note_refs=sorted(changed_note_refs),
        )
        validated.memory_chars_after = self._resident_memory_chars()
        validated.document_preview = self._document_preview(self.snapshot_text())
        if outcome["edited"]:
            # An edit is a use: the rows are warm again and may come back at the next settlement.
            self.enqueue_reflux_request()

    def memory_line_for_id(self, memory_id: str) -> int:
        """The 1-based line a stored memory currently occupies, or 0 when it is not resident.

        The operator surface names memories by id (its list came from the API), the model
        names them by line (the block prints no ids), and this is the only translation.
        """

        wanted = str(memory_id or "").strip()
        if not wanted:
            return 0
        for index, entry in enumerate(self.resident_lines()):
            if str(entry.memory_id or "").strip() == wanted:
                return index + 1
        return 0

    def _document_text_from_sqlite_rows(self, rows: list[dict[str, Any]], *, now_iso: str | None = None) -> str:
        entries = self._resident_entries(rows, now_iso=now_iso)
        return self._normalize_document_text("".join(format_memory_entry(entry) for entry in entries))

    def _retired_date_text(self, retired_at: str) -> str:
        """`YYMMDD` for one retired row, or empty when the retirement time is unknown.

        A row retired before this column existed keeps an empty stamp rather than a
        guessed one: it renders without a date and sorts as the oldest line, so the
        20,000-char cap drops it first.
        """

        text = str(retired_at or "").strip()
        if not text:
            return ""
        try:
            return compact_date(self._memory_date_text(text))
        except Exception:
            return ""

    def _consolidation_block_text(self) -> str:
        """The retired-memory keyword list the resident block carries.

        One line per retired row that has a retrieval keyword, oldest first. The renderer
        caps the list and truncates at a whole line, so the oldest retirements drop out
        before the block can grow past its budget.
        """

        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return ""
        rows: list[tuple[str, str]] = []
        for row in repo.list_memories():
            if not str(row.get("consolidated_into") or "").strip():
                continue
            keyword = str(row.get("retrieval_keyword") or "").strip()
            if not keyword:
                continue
            rows.append((self._retired_date_text(str(row.get("retired_at") or "")), keyword))
        rows.sort(key=lambda item: item[0])
        return render_consolidation_block(rows)

    def _resident_memory_chars(self) -> int:
        """Length of the memory entries the trigger and the cap are measured against.

        The consolidation block is permanent by design, so counting it would let the
        trigger fire on bytes no batch can ever retire away.
        """
        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return len(split_consolidation_block(self.snapshot_text())[0])
        return len(self._document_text_from_sqlite_rows(repo.list_memories()))

    def _reconcile_mirror_with_sqlite_locked(self, *, now_iso: str, at_boot: bool = False) -> str:
        """Align the mirror with sqlite. sqlite is the only authoritative store.

        Returns "", "drift_archived", "rebuilt_from_sqlite" or "legacy_mirror_kept".
        The mirror never writes into sqlite: a truncated or hand-edited `MEMORY.md` used
        to be parsed back into the store here, which is how already-compressed rows lost
        their full body (the rendered form of a compressed row *is* its minimal string)
        and how one torn write could wipe the library.

        With `at_boot`, a mirror that yields no managed entries at all is left alone:
        that is the shape of a pre-migration legacy `MEMORY.md`, which `import-legacy`
        and `cleanup-legacy` still have to read. Mid-session (no `at_boot`) the same
        content is archived and repainted, because a commit must not leave a divergent
        projection standing.
        """
        current_snapshot = self._normalize_document_text(self.snapshot_text())
        sqlite_snapshot = self._normalize_document_text(
            self._managed_document_text(
                self._document_text_from_sqlite_rows(self._memory_repo.list_memories(), now_iso=now_iso)
            )
        )
        if current_snapshot == sqlite_snapshot:
            return ""
        if current_snapshot:
            if at_boot and not parse_memory_document(current_snapshot):
                logger.warning(
                    "memory/MEMORY.md holds no managed memory blocks; treating it as pre-migration "
                    "legacy input and leaving it for `negi memory import-legacy` / `cleanup-legacy`"
                )
                return "legacy_mirror_kept"
            # A non-empty mirror that sqlite does not produce: external edit, pasted
            # text, or a torn write. Keep it as evidence, then repaint it from sqlite.
            self._archive_snapshot_locked()
            self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
            return "drift_archived"
        self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
        return "rebuilt_from_sqlite"

    def _archive_snapshot_locked(self) -> Path:
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        target = self.memory_file.with_name(f"{self.memory_file.name}.bak.{stamp}")
        try:
            shutil.copyfile(self.memory_file, target)
        except OSError:
            return self.memory_file
        return target

    @staticmethod
    def _atomic_write_text(path: Path, text: str) -> None:
        """Write through a same-directory temp file, then ``os.replace``.

        Readers must never observe a half-written mirror: ``MEMORY.md`` is injected at
        message index 1, so a truncated document is a torn prompt prefix rather than a
        recoverable read error. The temp file stays beside the target so the replace
        never crosses filesystems.
        """
        temp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex[:12]}.tmp")
        try:
            with open(temp_path, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except BaseException:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _validate_memory_document_text(self, document_text: str) -> None:
        entries_text, _block_text = split_consolidation_block(document_text)
        validate_memory_document(
            entries_text,
            summary_max_chars=int(getattr(self.config.document, "summary_max_chars", 300) or 300),
            document_max_chars=_document_max_chars(self.config.document),
            enforce_line_cap=False,
        )

    def _managed_document_text(self, entries_text: str) -> str:
        """Compose the mirror: resident memory entries, then the derived consolidation block."""
        block_text = self._consolidation_block_text()
        if not block_text:
            return entries_text
        return f"{entries_text}\n{block_text}" if entries_text else block_text

    def _rebuild_memory_snapshot_from_sqlite(self, *, now_iso: str | None = None) -> None:
        document_text = self._managed_document_text(
            self._document_text_from_sqlite_rows(self._memory_repo.list_memories(), now_iso=now_iso)
        )
        self._validate_memory_document_text(document_text)
        self._atomic_write_text(self.memory_file, document_text)

    async def _append_queue_request(self, request: MemoryQueueRequest) -> None:
        with self._io_lock:
            rows = self._read_queue_requests()
            rows.append(self._normalize_queue_request(request))
            self._write_queue_requests(rows)

    def _insert_queue_request_at_head(self, request: MemoryQueueRequest) -> None:
        """Push a runtime-generated batch to the front: it must run before the requests
        whose memories it is about to retire, and FIFO ordering is the only guarantee the
        queue has (no new queue state is introduced for it)."""
        rows = self._read_queue_requests()
        rows.insert(0, self._normalize_queue_request(request))
        self._write_queue_requests(rows)

    def _insert_queue_request_active(self, request: MemoryQueueRequest) -> None:
        """Put an operator/CEO submission ahead of the review backlog.

        Never ahead of a batch already in flight or a consolidation that must run first:
        the queue's single-in-flight invariant is "the processing row is rows[0]".
        """
        with self._io_lock:
            rows = self._read_queue_requests()
            self._insert_active_row(rows, request)
            self._write_queue_requests(rows)

    def _insert_active_row(self, rows: list[MemoryQueueRequest], request: MemoryQueueRequest) -> None:
        index = len(rows)
        for position, row in enumerate(rows):
            if str(row.status or "").strip() == "processing":
                continue
            if str(row.op or "").strip().lower() == "consolidate":
                continue
            if _memory_request_lane(op=row.op, trigger_source=row.trigger_source) != "active":
                index = position
                break
        rows.insert(index, self._normalize_queue_request(request))

    def _insert_queue_request_runtime(self, request: MemoryQueueRequest) -> None:
        """Place a runtime-lane submission ahead of the review backlog, in submission order.

        Rows of the same op stay FIFO: a later submission must not jump ahead of an earlier
        one that is waiting for the same lane. Consolidation and the in-flight head still
        come first.
        """

        rows = self._read_queue_requests()
        index = len(rows)
        op = str(request.op or "").strip().lower()
        for position, row in enumerate(rows):
            if str(row.status or "").strip() == "processing":
                continue
            row_op = str(row.op or "").strip().lower()
            if row_op in {"consolidate", op}:
                continue
            if _memory_request_lane(op=row.op, trigger_source=row.trigger_source) != "active":
                index = position
                break
        rows.insert(index, self._normalize_queue_request(request))
        self._write_queue_requests(rows)

    def _promote_aged_review_row(self, *, now_iso: str) -> bool:
        """Move a review row that waited past the fairness window in front of the active lane.

        Without it a continuous conversation starves the review backlog forever, and the
        age-based flush exists precisely to guarantee short sessions still land. The row is
        moved rather than selected because a batch may only be taken from the head.
        """
        rows = self._read_queue_requests()
        aged_index: int | None = None
        aged_seconds = -1
        for position, row in enumerate(rows):
            if str(row.status or "pending").strip() != "pending":
                continue
            if _memory_request_lane(op=row.op, trigger_source=row.trigger_source) != "review":
                continue
            waited = self._seconds_since(row.created_at, now_iso)
            if waited >= _REVIEW_FAIRNESS_MAX_WAIT_SECONDS and waited > aged_seconds:
                aged_index, aged_seconds = position, waited
        if aged_index is None:
            return False
        target = 0
        for position, row in enumerate(rows):
            if str(row.status or "").strip() == "processing":
                target = position + 1
                continue
            if str(row.op or "").strip().lower() == "consolidate":
                target = position + 1
                continue
            break
        if aged_index == target:
            return False
        promoted = rows.pop(aged_index)
        rows.insert(target, promoted)
        self._write_queue_requests(rows)
        return True

    def count_queue_requests(self, *, status: str = "") -> int:
        """Count queue rows, optionally only those in one status. Read-only by design.

        The shutdown running-work snapshot runs while memory batches may be
        mid-write; it must not project rows or touch the queue file, so this reads
        the same list `collect_due_batch` reads and counts in place.
        """
        wanted = str(status or "").strip().lower()
        rows = [row for row in self._read_queue_requests() if not _is_machine_reflux_row(row)]
        if not wanted:
            return len(rows)
        return sum(
            1
            for row in rows
            if str(getattr(row, "status", "") or "").strip().lower() == wanted
        )

    async def list_queue(self, *, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        rows = [row for row in self._read_queue_requests() if not _is_machine_reflux_row(row)]
        start = max(int(offset or 0), 0)
        end = start + max(int(limit or 0), 0)
        return [asdict(item) for item in rows[start:end]]

    async def list_queue_page(self, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        rows = [row for row in self._read_queue_requests() if not _is_machine_reflux_row(row)]
        disk_progress = self._read_live_progress_file()
        start = max(int(offset or 0), 0)
        page_size = max(int(limit or 0), 0)
        end = start + page_size
        return {
            # 只对这一页做投影：单条入队载荷实测最大 400,264 字符，整份给浏览器就是抽屉卡死的来源。
            "items": [
                self._project_queue_row_for_read(asdict(item), disk_progress=disk_progress)
                for item in rows[start:end]
            ],
            "total": len(rows),
            "has_more": end < len(rows),
        }

    async def list_processed_page(self, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        rows = self._read_processed_batches()
        ordered = list(reversed(rows))
        start = max(int(offset or 0), 0)
        page_size = max(int(limit or 0), 0)
        end = start + page_size
        items = [
            self._project_processed_row_for_read(
                self._backfill_reflux_change_contents(self._backfill_legacy_changes(row))
            )
            for row in ordered[start:end]
        ]
        return {
            "items": items,
            "total": len(ordered),
            "has_more": end < len(ordered),
        }

    def list_current_memories(self) -> list[dict[str, Any]]:
        """Return the memory rows still living in the resident block, with all persisted fields.

        Includes memory_id, memory_body, minimal_memory, source, from_user,
        refresh_count, passed_count, is_compressed, note_ref, consolidated_into,
        created_at, updated_at. Rows that left the resident block (`consolidated_into`
        set) are excluded: this is the "view memories" surface, and a retired row is no
        longer memory the model carries - its text now lives in the category note, which
        the 归并记忆 browser shows. The rows themselves stay in sqlite.
        """
        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return []
        return [
            row
            for row in repo.list_memories()
            if not str(row.get("consolidated_into") or "").strip()
        ]

    async def uncompress_current_memory(self, memory_id: str) -> dict[str, Any]:
        """回暖一条被容量压缩降级的行：操作员点名才做，机器永不自己做。

        回暖往常驻块里加字符，可能直接把文档顶到硬顶：镜像校验不过就整笔回滚，
        绝不留"库改了、镜像没写"的中间态。返回体带三个读数（回暖后的字数、触发线、
        硬顶），让操作员看得见自己把余量吃掉了多少。
        """
        target_id = str(memory_id or "").strip()
        if not target_id:
            raise ValueError("memory_id is required")
        now_iso = self._now_iso()
        with self._io_lock:
            repo = getattr(self, "_memory_repo", None)
            if repo is None:
                raise KeyError(f"memory store unavailable: {target_id}")
            row = next(
                (item for item in repo.list_memories() if str(item.get("memory_id") or "").strip() == target_id),
                None,
            )
            if row is None:
                raise KeyError(f"memory not found: {target_id}")
            if not bool(row.get("is_compressed")):
                return {
                    "memory_id": target_id,
                    "changed": False,
                    "resident_chars_after": self._resident_memory_chars(),
                    "compress_trigger_chars": _compress_trigger_chars(self.config.document),
                    "document_max_chars": _document_max_chars(self.config.document),
                }
            rows_before = repo.list_memories()
            if not repo.mark_uncompressed(target_id):
                raise KeyError(f"memory not uncompressed: {target_id}")
            try:
                self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
            except Exception:
                try:
                    repo.restore_rows(rows_before=rows_before)
                    self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
                except Exception as restore_exc:
                    logger.error(f"memory un-compress rollback failed: {restore_exc}")
                raise
        return {
            "memory_id": target_id,
            "changed": True,
            "resident_chars_after": self._resident_memory_chars(),
            "compress_trigger_chars": _compress_trigger_chars(self.config.document),
            "document_max_chars": _document_max_chars(self.config.document),
        }

    async def update_note(self, ref: str, *, body: str) -> dict[str, Any]:
        """管理员编辑 note 正文（note 预览窗的受控编辑面，无删除能力）。"""
        normalized_ref = str(ref or "").strip()
        if not normalized_ref:
            raise ValueError("note ref is required")
        new_body = str(body or "")
        if not new_body.strip():
            raise ValueError("note body must not be empty")
        with self._io_lock:
            try:
                path = self._note_path(normalized_ref)
            except FileNotFoundError as exc:
                raise KeyError(f"memory note not found: {normalized_ref}") from exc
            now_iso = self._now_iso()
            changed = self._write_note_text(path, new_body, now_iso=now_iso, operator_removed=True)
            if changed:
                rows = self._memory_repo.list_memories()
                self._record_memory_revision_locked(
                    now_iso=now_iso,
                    op="write",
                    rows_before=rows,
                    rows_after=rows,
                    changed_note_refs=[path.stem],
                )
            meta = self._memory_repo.read_note_meta(path.stem, self._note_kind_for_path(path, self.index_dir)) or {}
        return {
            "ref": path.stem,
            "body": new_body,
            "updated_at": str(meta.get("updated_at") or ""),
        }

    def _persona_note_path(self) -> Path:
        return self.notes_dir / note_file_name(PERSONA_NOTE_REF)

    def persona_text(self) -> str:
        """The persona body, or empty when unset.

        Read the ordinary file directly, never through `_note_path`: the bare-name
        resolver prefers `memory/notes/` and then falls back to `memory/index/`, so a
        category note that happens to share the reserved name must not become the
        persona body. Group-scope managers have `persona_enabled=False`.
        """
        if not self.persona_enabled:
            return ""
        try:
            return self._persona_note_path().read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""
        except OSError:
            return ""

    def set_persona(self, text: str) -> dict[str, Any]:
        """Write the persona note directly (onboarding save lane).

        This is the operator-triggered write, not a memory commit: it creates or
        overwrites the one reserved note under `notes_dir`, never a memory row. The
        memory agent may still refine the same file through `note_edits` /
        `note_upserts` afterwards.
        """
        if not self.persona_enabled:
            raise ValueError("persona is not managed by this memory scope")
        body = str(text or "").strip()
        if not body:
            raise ValueError("persona text must not be empty")
        with self._io_lock:
            path = self._persona_note_path()
            now_iso = self._now_iso()
            changed = self._write_note_text(path, self._normalize_note_text(body), now_iso=now_iso)
            if changed:
                rows = self._memory_repo.list_memories()
                self._record_memory_revision_locked(
                    now_iso=now_iso,
                    op="write",
                    rows_before=rows,
                    rows_after=rows,
                    changed_note_refs=[PERSONA_NOTE_REF],
                )
            meta = self._memory_repo.read_note_meta(PERSONA_NOTE_REF, "ordinary") or {}
        return {
            "ref": PERSONA_NOTE_REF,
            "body": body,
            "digest": persona_digest(body),
            "updated_at": str(meta.get("updated_at") or ""),
        }

    def _is_persona_note_ref(self, ref: str) -> bool:
        normalized = str(ref or "").strip()
        if not normalized:
            return False
        if normalized in {PERSONA_NOTE_REF, persona_note_handle()}:
            return True
        try:
            resolved = resolve_note_token(
                normalized,
                self._ordinary_note_names(),
                self._category_note_names(),
            )
        except Exception:
            return False
        return resolved == PERSONA_NOTE_REF

    def _dangling_prose_note_refs(self) -> dict[str, list[str]]:
        """note_-shaped names prose mentions that no note file answers.

        Ownership is the `note_ref` column, so a body mentioning a note by name binds
        nothing - but readers still follow the name (`read_note` globs the directory),
        and a dangling mention is the exact shape the story-series benchmarks incident
        surfaced as: the block kept advertising a name whose file had been swept.
        Structural vocabulary (note_ref / note_upserts / ...) is excluded so an entry
        describing the memory system itself does not count as a note mention.
        """
        reserved = {
            "note_ref",
            "note_refs",
            "note_upserts",
            "note_edits",
            "note_reaped",
            "note_writes",
            "note_stage",
            "note_staged",
            "note_index",
            "note_handle",
            "note_handles",
            "note_file",
            "note_name",
            "note_names",
        }
        dangling: dict[str, list[str]] = {}
        try:
            rows = self._memory_repo.list_memories()
        except Exception:
            rows = []
        bodies: list[tuple[str, str]] = [
            (str(row.get("memory_body") or ""), "row") for row in rows
        ]
        for directory, source in ((self.notes_dir, "note"), (self.index_dir, "category")):
            for path in directory.glob("*.md"):
                try:
                    bodies.append((path.read_text(encoding="utf-8"), source))
                except OSError:
                    continue
        for text, source in bodies:
            for match in _PROSE_NOTE_TOKEN_RE.finditer(str(text)):
                token = match.group(0)
                if token in reserved or token == PERSONA_NOTE_REF:
                    continue
                if self._note_file_exists_anywhere(token):
                    continue
                sources = dangling.setdefault(token, [])
                if source not in sources:
                    sources.append(source)
        return dict(sorted(dangling.items()))

    def _note_file_exists_anywhere(self, ref: str) -> bool:
        for directory in (self.notes_dir, self.index_dir):
            if (directory / note_file_name(ref)).exists():
                return True
        return False

    def doctor_report(
        self,
        *,
        now_iso: str | None = None,
        stuck_after_seconds: int = 300,
    ) -> dict[str, Any]:
        snapshot_text = self.snapshot_text()
        entries_text, consolidation_text = split_consolidation_block(snapshot_text)
        summary_limit = int(getattr(self.config.document, "summary_max_chars", 300) or 300)
        document_limit = _document_max_chars(self.config.document)
        document_error = ""
        document_valid = True
        # The migration list for a lowered cap: resident lines still over the write contract.
        # Read off the rendered document, not the store - doctor also runs against a read-only
        # manager with no state db, and the rendered line is the thing that can answer in
        # place of a note. It is a work list, not a document defect, so the shape check below
        # stops charging the cap and this finding carries it.
        over_cap_lines = sorted(
            (
                (len(str(item.summary or "").strip()), str(item.note_ref or ""))
                for item in parse_memory_document(entries_text)
                if len(str(item.summary or "").strip()) > summary_limit
            ),
            reverse=True,
        )
        try:
            validate_memory_document(
                entries_text,
                summary_max_chars=summary_limit,
                document_max_chars=document_limit,
                enforce_line_cap=False,
            )
        except Exception as exc:
            document_valid = False
            document_error = str(exc or "invalid memory document").strip()

        note_refs = self._owned_note_refs()
        note_files = self._note_file_refs()
        # A ref a category file answers is not missing: the read side resolves bare
        # names ordinary-first, category-fallback, so both trees count as present. A
        # notes_dir-only glob turned every row that points at its retired category note
        # into a phantom "missing" entry on a store where the ordinary file had already
        # been folded into memory/index/.
        missing_note_refs = sorted(
            ref
            for ref in note_refs
            if ref not in note_files and ref not in self._category_note_names()
        )
        orphan_notes = sorted(
            ref for ref in note_files if ref not in note_refs and ref != PERSONA_NOTE_REF
        )
        dangling_mentions = self._dangling_prose_note_refs()
        name_collisions = self._note_name_collisions()
        note_meta_stale = self._note_meta_stale()
        note_section_meta_stale = self._note_section_meta_stale()
        resident_retirement_leftovers = self._resident_retirement_leftovers()
        queue_rows, queue_parse_errors = self._read_queue_requests_with_diagnostics()
        stuck_processing_head = self._stuck_processing_head(
            queue_rows=queue_rows,
            now_iso=now_iso,
            stuck_after_seconds=stuck_after_seconds,
        )
        parked_records = [
            record
            for record in self._read_failed_records()
            if str(record.get("status") or "").strip() == "parked"
        ]
        checks = [
            {
                "name": "memory_document",
                "ok": document_valid,
                "detail": "valid"
                if document_valid
                else (document_error or "memory document contains invalid blocks"),
            },
            {
                "name": "over_cap_lines",
                "ok": not over_cap_lines,
                "detail": (
                    "none"
                    if not over_cap_lines
                    else "%d resident rows over %d chars; longest %s"
                    % (
                        len(over_cap_lines),
                        summary_limit,
                        ", ".join(
                            "%d%s" % (chars, ("(note)" if ref else ""))
                            for chars, ref in over_cap_lines[:5]
                        ),
                    )
                ),
            },
            {
                "name": "missing_note_refs",
                "ok": not missing_note_refs,
                "detail": "none" if not missing_note_refs else ", ".join(missing_note_refs),
            },
            {
                "name": "orphan_notes",
                "ok": not orphan_notes,
                "detail": "none" if not orphan_notes else ", ".join(orphan_notes),
            },
            {
                "name": "dangling_note_mentions",
                "ok": not dangling_mentions,
                "detail": "none"
                if not dangling_mentions
                else ", ".join(
                    f"{ref}({'+'.join(sources)})" for ref, sources in dangling_mentions.items()
                ),
            },
            {
                "name": "note_name_collisions",
                "ok": not name_collisions,
                "detail": "none" if not name_collisions else ", ".join(name_collisions),
            },
            {
                "name": "resident_retirement_leftovers",
                "ok": not resident_retirement_leftovers,
                "detail": "none"
                if not resident_retirement_leftovers
                else ", ".join(resident_retirement_leftovers[:8]),
            },
            {
                "name": "note_meta_stale",
                "ok": not note_meta_stale,
                "detail": "none"
                if not note_meta_stale
                else ", ".join(f"{item['ref']}({item['kind']})" for item in note_meta_stale),
            },
            {
                "name": "note_section_meta_stale",
                "ok": not note_section_meta_stale,
                "detail": "none"
                if not note_section_meta_stale
                else ", ".join(
                    f"{item['note_key']}:{item['section_id']}({item['reason']})"
                    for item in note_section_meta_stale[:8]
                ),
            },
            {
                "name": "queue_parse_errors",
                "ok": not queue_parse_errors,
                "detail": "none"
                if not queue_parse_errors
                else ", ".join(
                    f"line {int(item.get('line', 0) or 0)}: {str(item.get('error') or 'unknown parse error')}"
                    for item in queue_parse_errors
                ),
            },
            {
                "name": "stuck_processing_head",
                "ok": stuck_processing_head is None,
                "detail": "none"
                if stuck_processing_head is None
                else f"{stuck_processing_head['request_id']} age={stuck_processing_head['age_seconds']}s",
            },
            {
                "name": "failed_parked",
                "ok": not parked_records,
                "detail": "none"
                if not parked_records
                else ", ".join(
                    f"{str(record.get('failed_id') or '')}({str(record.get('category') or '')})"
                    for record in parked_records[:5]
                )
                + (f" +{len(parked_records) - 5} more" if len(parked_records) > 5 else ""),
            },
        ]
        return {
            "ok": all(bool(item["ok"]) for item in checks),
            "status": "ok" if all(bool(item["ok"]) for item in checks) else "issues_found",
            "checks": checks,
            "memory_document_valid": document_valid,
            "memory_document_error": document_error,
            "memory_note_refs": note_refs,
            "missing_note_refs": missing_note_refs,
            "orphan_notes": orphan_notes,
            "dangling_note_mentions": dangling_mentions,
            "persona_note_present": self._persona_note_path().exists(),
            "persona_note_chars": len(self.persona_text()),
            "note_name_collisions": name_collisions,
            "resident_retirement_leftovers": resident_retirement_leftovers,
            "note_meta_stale": note_meta_stale,
            "note_section_meta_stale": note_section_meta_stale,
            "consolidation_chars": len(consolidation_text),
            "queue_depth": len(queue_rows),
            "queue_head": asdict(queue_rows[0]) if queue_rows else None,
            "queue_parse_errors": queue_parse_errors,
            "stuck_processing_head": stuck_processing_head,
            "failed_parked_count": len(parked_records),
        }

    def reconcile_notes(self, *, delete_orphans: bool = False) -> dict[str, Any]:
        # Two ownership axes: `note_ref` owns a file under memory/notes/, while
        # `consolidated_into` only points at a category note under memory/index/. Creating
        # a placeholder for the second kind would put a resident line describing nothing.
        note_refs = self._memory_repo.owned_note_refs()
        note_files = self._note_file_refs()
        missing_note_refs = sorted(ref for ref in note_refs if ref not in note_files)
        orphan_notes = sorted(
            ref for ref in note_files if ref not in note_refs and ref != PERSONA_NOTE_REF
        )
        category_names = self._category_note_names()
        created_notes: list[str] = []
        deleted_notes: list[str] = []
        skipped_collisions: list[str] = []
        now_iso = self._now_iso()

        for ref in missing_note_refs:
            if ref in category_names:
                # The name is taken by a category note in the other tree. Creating an
                # ordinary note here would leave two files behind one name, so the repair
                # stops and reports instead of papering over the ownership question.
                skipped_collisions.append(ref)
                continue
            note_path = self.notes_dir / note_file_name(ref)
            note_path.parent.mkdir(parents=True, exist_ok=True)
            self._write_note_text(
                note_path,
                self._normalize_note_text(
                    f"Placeholder note created by reconcile-notes for ref:{ref}."
                ),
                now_iso=now_iso,
            )
            created_notes.append(ref)

        if delete_orphans:
            for ref in orphan_notes:
                note_path = self.notes_dir / note_file_name(ref)
                if not note_path.exists():
                    continue
                try:
                    note_path.unlink()
                except OSError:
                    continue
                self._memory_repo.delete_note_meta(ref, "ordinary")
                self._memory_repo.delete_note_sections(f"ordinary:{ref}")
                deleted_notes.append(ref)

        if created_notes or deleted_notes:
            rows = self._memory_repo.list_memories()
            self._record_memory_revision_locked(
                now_iso=now_iso,
                op="write",
                rows_before=rows,
                rows_after=rows,
                changed_note_refs=[*created_notes, *deleted_notes],
            )
        return {
            "ok": True,
            "status": "reconciled",
            "memory_note_refs": note_refs,
            "created_missing_notes": created_notes,
            "created_missing_count": len(created_notes),
            "orphan_notes_detected": orphan_notes,
            "skipped_name_collisions": skipped_collisions,
            "deleted_orphan_notes": deleted_notes,
            "deleted_orphan_count": len(deleted_notes),
            "delete_orphans": bool(delete_orphans),
        }

    def import_legacy(
        self,
        legacy_path: Path | str,
        *,
        apply: bool = False,
    ) -> dict[str, Any]:
        path = Path(legacy_path)
        rows = self._load_legacy_rows(path)
        document_text, note_writes = self._build_legacy_import_payload(rows)
        note_refs = self._legacy_note_refs_from_text(document_text)
        report = {
            "ok": True,
            "status": "dry_run" if not apply else "applied",
            "legacy_path": str(path),
            "entry_count": len(parse_memory_document(document_text)),
            "note_ref_count": len(note_refs),
            "note_refs": note_refs,
            "document_preview": self._document_preview(document_text),
            "apply": bool(apply),
        }
        if not apply:
            return report

        if self.snapshot_text().strip():
            raise ValueError("memory/MEMORY.md is non-empty; import-legacy only applies to an empty target")
        if self._read_queue_requests():
            raise ValueError("memory queue is not empty; flush or reconcile the queue before import-legacy --apply")

        validated = _MemoryValidatedWrite(
            document_text=document_text,
            note_writes={ref: self._normalize_note_text(body) for ref, body in note_writes.items()},
            note_refs_written=sorted(note_writes.keys()),
            memory_chars_after=len(document_text),
            document_preview=self._document_preview(document_text),
            adopt_document=True,
        )
        self._commit_validated_write(validated)
        report["note_refs_written"] = list(validated.note_refs_written)
        return report

    def legacy_cleanup_report(self, *, apply: bool = False) -> dict[str, Any]:
        existing_paths: list[str] = []
        data_bearing_paths: list[str] = []
        resolved_paths: list[Path] = []

        for relative_path in _LEGACY_CLEANUP_RELATIVE_PATHS:
            path = self.workspace / relative_path
            if not path.exists():
                continue
            existing_paths.append(relative_path)
            resolved_paths.append(path)
            if path.is_dir():
                try:
                    has_children = any(path.iterdir())
                except OSError:
                    has_children = True
                if has_children:
                    data_bearing_paths.append(relative_path)
                continue
            try:
                if path.read_text(encoding="utf-8").strip():
                    data_bearing_paths.append(relative_path)
            except OSError:
                data_bearing_paths.append(relative_path)

        report = {
            "ok": True,
            "status": "dry_run" if not apply else "applied",
            "apply": bool(apply),
            "existing_paths": existing_paths,
            "data_bearing_paths": data_bearing_paths,
            "deleted_paths": [],
            "queue_depth": len(self._read_queue_requests()),
            "memory_document_empty": not bool(self.snapshot_text().strip()),
        }
        if not apply:
            return report

        if self._read_queue_requests():
            raise ValueError("memory queue is not empty; flush or reconcile the queue before cleanup-legacy --apply")
        if not self.snapshot_text().strip() and data_bearing_paths:
            raise ValueError(
                "legacy memory artifacts still contain data while memory/MEMORY.md is empty; "
                "run import-legacy first or delete them only after manual review"
            )

        deleted_paths: list[str] = []
        for relative_path, path in zip(existing_paths, resolved_paths):
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except FileNotFoundError:
                continue
            deleted_paths.append(relative_path)
        report["deleted_paths"] = deleted_paths
        return report

    async def collect_due_batch(self, *, now_iso: str) -> MemoryBatch | None:
        rows = [row for row in self._read_queue_requests() if not _is_machine_reflux_row(row)]
        if not rows:
            return None
        head = rows[0]

        def same_source(row: MemoryQueueRequest) -> bool:
            # 同一全局队列可服务多个会话；不同来源的私有域不能合并进一份模型上下文。
            return (row.session_key, row.task_id, row.write_scope) == (
                head.session_key, head.task_id, head.write_scope
            )

        if str(head.status or "pending").strip() == "processing":
            retry_after = self._parse_optional_iso(head.retry_after)
            if retry_after is not None and retry_after > datetime.fromisoformat(str(now_iso).strip()):
                return None
            items: list[MemoryQueueRequest] = []
            for row in rows:
                if str(row.status or "").strip() != "processing" or row.op != head.op or not same_source(row):
                    break
                items.append(row)
            return MemoryBatch(op=head.op, items=items) if items else None

        # 复核冲刷与归并恒单行：一条处理记录就是它自己，不与任何别的请求同批。归属因此
        # 可读（一条记录 = 一个会话的一次冲刷），代价是批次数比混批时略多。
        if _memory_request_lane(op=head.op, trigger_source=head.trigger_source) != "active":
            return MemoryBatch(op=head.op, items=[head])

        max_chars = int(getattr(self.config.queue, "batch_max_chars", 50000) or 50000)
        current_chars = 0
        hit_char_boundary = False
        items: list[MemoryQueueRequest] = []
        for row in rows:
            if str(row.status or "pending").strip() != "pending":
                break
            if row.op != head.op or not same_source(row):
                break
            if _memory_request_lane(op=row.op, trigger_source=row.trigger_source) != "active":
                break
            next_chars = current_chars + len(str(row.payload_text or ""))
            if items and next_chars > max_chars:
                hit_char_boundary = True
                break
            current_chars = next_chars
            items.append(row)

        if not items:
            return None
        if hit_char_boundary or current_chars >= max_chars:
            return MemoryBatch(op=head.op, items=items)
        # 空闲封口：等这一轮 burst 不再有新行到达，而不是等队首躺够固定窗。固定窗会把
        # 同一轮的并行提交切成两批，内部 agent 因此多跑一轮并重复付一次常驻记忆块。
        idle_seconds = self._seconds_since(items[-1].created_at, now_iso)
        head_age = self._seconds_since(head.created_at, now_iso)
        if (
            idle_seconds < int(getattr(self.config.queue, "max_wait_seconds", 3) or 3)
            and head_age < _ACTIVE_SEAL_MAX_SECONDS
        ):
            return None
        return MemoryBatch(op=head.op, items=items)

    def _ordinary_note_names(self) -> set[str]:
        return {path.stem for path in self.notes_dir.glob("*.md")}

    def _category_note_names(self) -> set[str]:
        return {path.stem for path in self.index_dir.glob("*.md")}

    def _note_name_collisions(self) -> list[str]:
        """Names present as both an ordinary note and a category note.

        Handles no longer collide (the prefix picks the tree), but a reader that passes the
        bare name still gets `memory/notes/` first, so the 归并区 line for that name points
        at the wrong file. The write gates refuse to create more; this reports what is
        already there.
        """
        return sorted(self._ordinary_note_names() & self._category_note_names())

    def _resident_retirement_leftovers(self) -> list[str]:
        """Resident rows that still carry a retirement stamp.

        A row that came back clears both retirement columns and keeps only its keyword, so
        a resident row with a `retired_at` means a reflux landed without its columns. The
        keyword itself is not a leftover: it is what still finds the row.
        """

        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return []
        try:
            rows = repo.list_memories()
        except Exception:
            return []
        return sorted(
            str(row.get("memory_id") or "").strip()
            for row in rows
            if not str(row.get("consolidated_into") or "").strip()
            and str(row.get("retired_at") or "").strip()
        )

    def resolve_note_ref(self, ref: str) -> str:
        """Map the handle the resident block shows back to the note file it stands for.

        The admin read lane needs the real name rather than the token: the note update
        endpoint only accepts names, so a preview opened by handle has to remember what
        it actually resolved to.
        """
        normalized = str(ref or "").strip()
        if not normalized:
            return ""
        return resolve_note_token(normalized, self._ordinary_note_names(), self._category_note_names())

    def _note_path(self, ref: str) -> Path:
        """一条 note 只有一个定位判据：普通区先、分类区（`memory/index/`）兜后。

        读侧与写侧必须共用它：分类 note 的名字同样带 `note_` 前缀、也照样过 ref
        正则，只查 `notes_dir` 的写法会让"预览读得到、编辑保存 404"留在车上。
        """
        normalized = normalize_note_ref(ref)
        if not normalized:
            raise FileNotFoundError("memory note ref is required")
        ordinary_names = self._ordinary_note_names()
        category_names = self._category_note_names()
        file_name = note_file_name(resolve_note_token(normalized, ordinary_names, category_names))
        if file_name == note_file_name(PERSONA_NOTE_REF):
            persona_path = self.notes_dir / file_name
            if persona_path.exists():
                return persona_path
            raise FileNotFoundError(
                f"memory note not found: {normalized} - the persona note is reserved to "
                "memory/notes/ and has no category fallback"
            )
        prefer_index = (
            normalized[0] == CATEGORY_HANDLE_PREFIX and normalized not in (ordinary_names | category_names)
        )
        for directory in ((self.index_dir, self.notes_dir) if prefer_index else (self.notes_dir, self.index_dir)):
            path = directory / file_name
            if path.exists():
                return path
        raise FileNotFoundError(
            f"memory note not found: {normalized} - pass the handle alone, without the 'note:' "
            "label the block prints in front of it, or a note name without the '.md' suffix"
        )

    def load_note(self, ref: str) -> str:
        """Read one note for the CEO's `memory_note` tool: ordinary notes and category
        notes both resolve, so a retired memory stays reachable. The token's first
        character picks the tree; a bare file name keeps the ordinary-first order.

        A caller reading a note is a usage signal for every retired memory that owns it.
        The internal agent reads through its own session helper, so this lane stays
        caller-side only.
        """

        path = self._note_path(ref)
        text = path.read_text(encoding="utf-8")
        self.touch_retired_rows_by_note(path.stem, timeout=_TOUCH_BUSY_TIMEOUT_SECONDS)
        return text

    def close(self) -> None:
        self._stop_event.set()
        worker = self._worker_thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        self._worker_thread = None

    def _memory_worker_lock_path(self) -> Path:
        return self.mem_dir / ".worker.lock"

    def _memory_worker_lock_metadata(self) -> dict[str, object]:
        return {
            "pid": int(os.getpid()),
            "thread": str(threading.current_thread().name or "").strip() or "unknown",
            "workspace": str(self.workspace),
            "kind": "memory_worker",
        }

    def _try_acquire_memory_worker_lease(self) -> Any | None:
        return _try_acquire_file_lock(
            self._memory_worker_lock_path(),
            metadata=self._memory_worker_lock_metadata(),
        )

    @staticmethod
    def _request_id(prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:12]}"

    @staticmethod
    def _now_iso() -> str:
        return datetime.now().astimezone().isoformat()

    @staticmethod
    def _parse_optional_iso(value: str | None) -> datetime | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text)
        except Exception:
            return None

    @classmethod
    def _retry_after_iso(cls, now_iso: str, seconds: int) -> str:
        now = datetime.fromisoformat(str(now_iso or "").strip())
        return (now + timedelta(seconds=max(int(seconds or 0), 0))).isoformat()

    @staticmethod
    def _seconds_since(start_iso: str, end_iso: str) -> int:
        start = datetime.fromisoformat(str(start_iso or "").strip())
        end = datetime.fromisoformat(str(end_iso or "").strip())
        return max(0, int((end - start).total_seconds()))

    @staticmethod
    def _normalize_decision_source(value: str) -> str:
        normalized = str(value or "").strip().lower()
        return "user" if normalized == "user" else "self"

    def classify_memory_payload(
        self,
        *,
        decision_source: str,
        payload_text: str,
        trigger_source: str = "",
        op: str = "write",
    ) -> MemoryPayloadClassification:
        return self._strategy.classify_memory_payload(
            decision_source=decision_source,
            payload_text=payload_text,
            trigger_source=trigger_source,
            op=op,
        )

    def should_enqueue_autonomous_review(
        self,
        *,
        session_key: str,
        turn_id: str,
        user_messages: list[str],
        assistant_text: str,
    ) -> AutonomousReviewDecision:
        return self._strategy.should_enqueue_autonomous_review(
            session_key=session_key,
            turn_id=turn_id,
            user_messages=user_messages,
            assistant_text=assistant_text,
        )

    def prioritize_existing_entries(self, entries: list[MemoryEntry]) -> list[MemoryEntry]:
        return self._strategy.prioritize_existing_entries(entries)

    def _worker_loop(self) -> None:
        run_memory_worker_loop(
            self._stop_event, self.run_due_batch_once, self.sweep_stale_review_windows
        )

    def _normalize_queue_request(self, request: MemoryQueueRequest) -> MemoryQueueRequest:
        return MemoryQueueRequest(
            op=str(request.op or "").strip(),
            decision_source=self._normalize_decision_source(request.decision_source),
            payload_text=str(request.payload_text or "").strip(),
            created_at=str(request.created_at or "").strip() or self._now_iso(),
            request_id=str(request.request_id or "").strip() or self._request_id(str(request.op or "memory")),
            trigger_source=str(request.trigger_source or "").strip(),
            session_key=str(request.session_key or "").strip(),
            node_id=str(getattr(request, "node_id", "") or "").strip(),
            task_id=str(getattr(request, "task_id", "") or "").strip(),
            memory_domain=str(getattr(request, "memory_domain", "") or "").strip().lower(),
            domain_key=str(getattr(request, "domain_key", "") or "").strip(),
            write_scope=str(request.write_scope or "").strip().lower(),
            status=str(request.status or "pending").strip() or "pending",
            processing_started_at=str(request.processing_started_at or "").strip(),
            last_error_text=str(request.last_error_text or "").strip(),
            last_error_at=str(request.last_error_at or "").strip(),
            retry_after=str(request.retry_after or "").strip(),
            capacity_replay_count=max(int(getattr(request, "capacity_replay_count", 0) or 0), 0),
            consolidation_memory_ids=[
                str(item or "").strip()
                for item in list(getattr(request, "consolidation_memory_ids", []) or [])
                if str(item or "").strip()
            ],
            retired_memory_ids=[
                str(item or "").strip()
                for item in list(getattr(request, "retired_memory_ids", []) or [])
                if str(item or "").strip()
            ],
            cancel_requested=bool(getattr(request, "cancel_requested", False)),
        )

    def _read_queue_requests(self) -> list[MemoryQueueRequest]:
        if not self.queue_file.exists():
            return []
        with self._io_lock:
            return [
                self._normalize_queue_request(MemoryQueueRequest(**json.loads(line)))
                for line in jsonl_lines(self.queue_file.read_text(encoding="utf-8"))
            ]

    def _read_queue_requests_with_diagnostics(self) -> tuple[list[MemoryQueueRequest], list[dict[str, Any]]]:
        if not self.queue_file.exists():
            return [], []
        with self._io_lock:
            lines = jsonl_lines(self.queue_file.read_text(encoding="utf-8"))
        rows: list[MemoryQueueRequest] = []
        parse_errors: list[dict[str, Any]] = []
        for line_number, line in enumerate(lines, start=1):
            if not str(line or "").strip():
                continue
            try:
                payload = json.loads(line)
                if not isinstance(payload, dict):
                    raise ValueError("queue row must be a JSON object")
                rows.append(self._normalize_queue_request(MemoryQueueRequest(**payload)))
            except Exception as exc:
                error_text = str(exc or exc.__class__.__name__).strip() or exc.__class__.__name__
                parse_errors.append(
                    {
                        "line": line_number,
                        "error": error_text,
                    }
                )
        return rows, parse_errors

    def _write_queue_requests(self, rows: list[MemoryQueueRequest]) -> None:
        with self._io_lock:
            text = "\n".join(dumps_jsonl_line(asdict(item)) for item in rows)
            self._atomic_write_text(self.queue_file, (f"{text}\n" if text else ""))

    def _write_processed_batches(self, rows: list[dict[str, Any]]) -> None:
        with self._io_lock:
            text = "\n".join(dumps_jsonl_line(item) for item in rows)
            self._atomic_write_text(self.ops_file, (f"{text}\n" if text else ""))

    def _read_processed_batches(self, *, prune_expired: bool = True, now_iso: str | None = None) -> list[dict[str, Any]]:
        if not self.ops_file.exists():
            return []
        with self._io_lock:
            rows = [
                json.loads(line)
                for line in jsonl_lines(self.ops_file.read_text(encoding="utf-8"))
            ]
        if not prune_expired:
            return rows
        kept_rows, changed = self._prune_processed_batches(rows, now_iso=now_iso)
        if changed and not self._read_only_init:
            self._write_processed_batches(kept_rows)
        return kept_rows

    def _processed_batches_file_key(self) -> tuple[int, int] | None:
        try:
            stat = self.ops_file.stat()
        except OSError:
            return None
        return (int(stat.st_size), int(stat.st_mtime_ns))

    def _processed_request_ids(self) -> set[str]:
        """已处理批次的 request_id 集合，按台账文件的 (size, mtime_ns) 缓存。

        `ops.jsonl` 每行连批次正文一起存，实盘 20 行就是 1.69 MB，而这个集合每次
        due-batch 节拍都要过一遍——全量读+解析因此成了循环上的头几名。失效判据只用
        文件身份就够：写入走 `_write_processed_batches`（同进程、同 `_io_lock`），
        size 与 mtime 必变；跨进程追加同样会变。剪枝窗口按天计（
        `_PROCESSED_BATCH_RETENTION_DAYS`），所以"文件没动就不重读"不会让任何一条
        过期判定迟到到有意义的粒度。返回副本，调用方改集合不会污染缓存。
        """
        key = self._processed_batches_file_key()
        cached = self._processed_request_ids_cache
        if key is not None and cached is not None and cached[0] == key:
            return set(cached[1])
        request_ids: set[str] = set()
        for payload in self._read_processed_batches():
            if not isinstance(payload, dict):
                continue
            for raw_request_id in list(payload.get("request_ids") or []):
                normalized = str(raw_request_id or "").strip()
                if normalized:
                    request_ids.add(normalized)
        if key is not None:
            self._processed_request_ids_cache = (key, request_ids)
        return set(request_ids)

    def _drop_processed_queue_requests(self, *, processed_request_ids: set[str] | None = None) -> list[str]:
        known_processed = set(processed_request_ids or set())
        if not known_processed:
            known_processed = self._processed_request_ids()
        if not known_processed:
            return []

        rows = self._read_queue_requests()
        remaining: list[MemoryQueueRequest] = []
        dropped: list[str] = []
        seen: set[str] = set()
        for row in rows:
            if row.request_id in known_processed:
                if row.request_id not in seen:
                    dropped.append(row.request_id)
                    seen.add(row.request_id)
                continue
            remaining.append(row)
        if dropped:
            self._write_queue_requests(remaining)
        return dropped

    def _append_ops_payload(self, payload: dict[str, Any]) -> None:
        rows = self._read_processed_batches()
        rows.append(dict(payload or {}))
        self._write_processed_batches(rows)

    def _note_file_refs(self) -> set[str]:
        return {path.stem for path in self.notes_dir.glob("*.md")}

    def _stuck_processing_head(
        self,
        *,
        queue_rows: list[MemoryQueueRequest],
        now_iso: str | None,
        stuck_after_seconds: int,
    ) -> dict[str, Any] | None:
        if not queue_rows:
            return None
        head = queue_rows[0]
        if str(head.status or "").strip() != "processing":
            return None
        effective_now = self._parse_optional_iso(now_iso) or datetime.now().astimezone()
        retry_after = self._parse_optional_iso(head.retry_after)
        if retry_after is not None and retry_after > effective_now:
            return None
        started_at = self._parse_optional_iso(head.processing_started_at) or self._parse_optional_iso(head.created_at)
        if started_at is None:
            return {
                "request_id": head.request_id,
                "op": head.op,
                "age_seconds": None,
                "processing_started_at": head.processing_started_at,
                "retry_after": head.retry_after,
                "last_error_text": head.last_error_text,
            }
        age_seconds = max(0, int((effective_now - started_at).total_seconds()))
        if age_seconds < max(int(stuck_after_seconds or 0), 0):
            return None
        return {
            "request_id": head.request_id,
            "op": head.op,
            "age_seconds": age_seconds,
            "processing_started_at": head.processing_started_at,
            "retry_after": head.retry_after,
            "last_error_text": head.last_error_text,
        }

    def _load_legacy_rows(self, path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            raise FileNotFoundError(f"legacy import file not found: {path}")
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError("legacy import file is empty")
        if path.suffix.lower() == ".jsonl":
            rows = [json.loads(line) for line in jsonl_lines(text)]
        else:
            payload = json.loads(text)
            if isinstance(payload, list):
                rows = payload
            elif isinstance(payload, dict) and isinstance(payload.get("entries"), list):
                rows = payload["entries"]
            else:
                raise ValueError("legacy import payload must be a JSON array, JSONL file, or an object with an entries list")
        normalized = [dict(item) for item in rows if isinstance(item, dict)]
        if not normalized:
            raise ValueError("legacy import payload does not contain any object entries")
        return normalized

    def _build_legacy_import_payload(self, rows: list[dict[str, Any]]) -> tuple[str, dict[str, str]]:
        entries: list[MemoryEntry] = []
        note_writes: dict[str, str] = {}
        allocated_ids: set[str] = set()
        for index, row in enumerate(rows, start=1):
            date_text = str(row.get("date_text") or "").strip()
            source = str(row.get("source") or "").strip().lower()
            summary = str(row.get("summary") or "").strip()
            note_ref = str(row.get("note_ref") or "").strip()
            note_text = str(row.get("note_text") or "").strip()
            if not date_text or not source or not summary:
                raise ValueError(f"legacy import row {index} is missing date_text, source, or summary")
            if source not in {"user", "self"}:
                raise ValueError(f"legacy import row {index} has unsupported source: {source}")
            if note_ref and f"ref:{note_ref}" not in summary:
                summary = f"{summary} ref:{note_ref}"
            memory_id = self._generate_memory_id(allocated_ids)
            allocated_ids.add(memory_id)
            entries.append(
                MemoryEntry(
                    memory_id=memory_id,
                    date_text=date_text,
                    source=source,
                    summary=summary,
                    note_ref=note_ref,
                )
            )
            if note_ref:
                if not note_text and not (self.notes_dir / note_file_name(note_ref)).exists():
                    raise ValueError(f"legacy import row {index} references {note_ref} without note_text")
                if note_text:
                    note_writes[note_ref] = note_text

        document_text = "".join(format_memory_entry(entry) for entry in entries)
        validate_memory_document(
            document_text,
            summary_max_chars=int(getattr(self.config.document, "summary_max_chars", 300) or 300),
            document_max_chars=_document_max_chars(self.config.document),
        )
        note_refs = self._legacy_note_refs_from_text(document_text)
        missing_refs = sorted(ref for ref in note_refs if ref not in note_writes and ref not in self._note_file_refs())
        if missing_refs:
            raise ValueError(f"legacy import payload is missing note bodies for refs: {', '.join(missing_refs)}")
        return document_text, note_writes

    def _mark_batch_processing(self, items: list[MemoryQueueRequest], now_iso: str) -> None:
        request_ids = {item.request_id for item in items}
        rows = self._read_queue_requests()
        updated: list[MemoryQueueRequest] = []
        for row in rows:
            if row.request_id in request_ids:
                updated.append(
                    row.__class__(
                        **{
                            **asdict(row),
                            "status": "processing",
                            "processing_started_at": row.processing_started_at or now_iso,
                            "last_error_text": "",
                            "last_error_at": "",
                            "retry_after": "",
                        }
                    )
                )
            else:
                updated.append(row)
        self._write_queue_requests(updated)

    def _mark_batch_error(self, batch: MemoryBatch, now_iso: str, error_text: str) -> dict[str, Any]:
        request_ids = {item.request_id for item in batch.items}
        rows = self._read_queue_requests()
        updated: list[MemoryQueueRequest] = []
        retry_after = self._retry_after_iso(now_iso, 30)
        for row in rows:
            if row.request_id in request_ids:
                updated.append(
                    row.__class__(
                        **{
                            **asdict(row),
                            "status": "processing",
                            "processing_started_at": row.processing_started_at or now_iso,
                            "last_error_text": str(error_text or "").strip(),
                            "last_error_at": now_iso,
                            "retry_after": retry_after,
                        }
                    )
                )
            else:
                updated.append(row)
        self._write_queue_requests(updated)
        return {
            "ok": False,
            "status": "error",
            "op": batch.op,
            "processed": 0,
            "request_ids": [item.request_id for item in batch.items],
            "error": str(error_text or "").strip(),
            "retry_after": retry_after,
        }

    def _mark_batch_blocked(self, batch: MemoryBatch, now_iso: str, error_text: str) -> dict[str, Any]:
        payload = self._mark_batch_error(batch, now_iso, error_text)
        payload["status"] = "blocked"
        return payload

    def _drop_request_ids(self, request_ids: set[str]) -> None:
        remaining = [row for row in self._read_queue_requests() if row.request_id not in request_ids]
        self._write_queue_requests(remaining)

    def _memory_model_chain(self, runtime_config: Any) -> list[str]:
        try:
            return [str(item or "").strip() for item in runtime_config.get_role_model_keys("memory") if str(item or "").strip()]
        except Exception:
            return []

    @staticmethod
    def _merge_attempted_model_chain(target: list[str], refs: Any) -> None:
        """按顺序并入某一发真实走过的 ref：重复的只保留首次出现。

        记忆批次是多轮循环，同一颗模型通常每轮都在；走过 a 再降级到 b、下一轮又回到 a，
        读出来仍是 `a -> b`。
        """
        for item in list(refs or []):
            ref = str(item or "").strip()
            if ref and ref not in target:
                target.append(ref)

    def _memory_route_binding_key(self) -> str:
        # 按 scope 粘滞：本地 manager 与各群 manager 各有独立绑定键，互不干扰。
        return f"memory:{self.scope_label or 'local'}"

    @staticmethod
    def _memory_attempted_refs(response: Any) -> list[str]:
        """台账桥接：FallbackProvider 填 attempted_model_chain；ConfigChatBackend 填 attempts。

        两套形状不互换，这里统一成按序的 model_key 列表，保住「这一批真实走过哪些模型」。
        """
        refs = getattr(response, "attempted_model_chain", None)
        if refs:
            return list(refs)
        return [
            str(getattr(attempt, "model_key", "") or "").strip()
            for attempt in list(getattr(response, "attempts", None) or [])
        ]

    async def _build_memory_chat_call(self, runtime_config: Any, tool_schemas: list[Any]):
        """返回 (chat_call, release)。含组且路由源在场时走 ConfigChatBackend + 每批动态选成员；
        否则退回 build_chat_model 固定顺序链（行为保持）。

        记忆每批按当时上游负载/429 健康选成员（短上下文，换成员缓存代价小）：release 释放
        lease 并解绑，下一批重新选。provider 错误仍批内停车，组内轮换只发生在单发 chat 内部。
        """
        source = get_memory_model_route_source()
        turn_controller = getattr(source, "turn_controller", None)
        balancer = getattr(source, "balancer", None)
        concurrency = getattr(source, "concurrency_controller", None)
        plan = None
        if turn_controller is not None and balancer is not None:
            try:
                plan = build_model_route_plan(runtime_config, "memory", revision=0)
            except Exception:
                plan = None
        if plan is not None and plan.load_balance_group_keys:
            binding_key = self._memory_route_binding_key()
            try:
                lease = await turn_controller.acquire_turn(
                    task_id="memory",
                    node_id=binding_key,
                    route_plan=plan,
                    filters=RouteCandidateFilters(),
                )
            except Exception:
                lease = None
            if lease is not None:
                backend = ConfigChatBackend(runtime_config)
                model_refs = list(plan.candidate_model_keys)

                async def group_chat_call(request_messages: list[dict[str, Any]]) -> Any:
                    return await backend.chat(
                        messages=request_messages,
                        tools=tool_schemas or None,
                        model_refs=model_refs,
                        model_routes=plan,
                        node_turn_lease=lease,
                        node_turn_controller=turn_controller,
                        model_concurrency_controller=concurrency,
                    )

                def release_group_route() -> None:
                    turn_controller.release_turn(lease, outcome=LEASE_OUTCOME_SUCCESS)
                    turn_controller.forget_route_binding(binding_key)

                return group_chat_call, release_group_route

        model = build_chat_model(runtime_config, role="memory")

        async def direct_chat_call(request_messages: list[dict[str, Any]]) -> Any:
            return await model.chat(request_messages, tools=tool_schemas or None)

        return direct_chat_call, (lambda: None)

    def _memory_round_limit(self, runtime_config: Any, *, batch_op: str) -> int:
        if str(batch_op or "").strip().lower() == "dream":
            return _DREAM_ROUND_LIMIT
        limit = int(runtime_config.get_role_max_iterations("memory") or 8)
        return max(limit, 1)

    async def _run_memory_agent_attempt(
        self,
        *,
        batch: MemoryBatch,
        runtime_config: Any,
        before_text: str,
        repair_reason: str,
        queue_request_ids: list[str],
        model_chain: list[str],
        lane: str = "memory",
    ) -> _MemoryAttemptResult:
        consolidation = lane in {"consolidate", "keyword_backfill"}
        retired_edit = lane == "retired_edit"
        domain_entries: list[dict[str, Any]] | None = None
        domain_sessions: dict[str, _MemoryToolSession] | None = None
        if retired_edit:
            offered_ids = [
                str(memory_id or "").strip()
                for item in list(batch.items or [])
                for memory_id in list(getattr(item, "retired_memory_ids", []) or [])
            ]
            rows_by_id = {
                str(row.get("memory_id") or "").strip(): row
                for row in self._memory_repo.list_memories()
            }
            session: Any = _RetiredEditToolSession(
                notes_dir=self.notes_dir,
                offered_ids={memory_id for memory_id in offered_ids if memory_id},
                owned_note_refs={
                    str(rows_by_id[memory_id].get("note_ref") or "").strip()
                    for memory_id in offered_ids
                    if memory_id in rows_by_id and str(rows_by_id[memory_id].get("note_ref") or "").strip()
                },
            )
            tools = self._retired_edit_agent_tools(session)
            system_prompt = self._retired_edit_agent_system_prompt()
            user_prompt = self._retired_edit_agent_user_prompt(
                batch=batch, repair_reason=repair_reason
            )
        elif consolidation:
            offered_ids = [
                str(memory_id or "").strip()
                for item in list(batch.items or [])
                for memory_id in list(getattr(item, "consolidation_memory_ids", []) or [])
            ]
            session: Any = _ConsolidationToolSession(
                notes_dir=self.notes_dir,
                # Only the memories this batch was offered may retire; anything else is
                # refused at staging instead of one repair round later.
                offered_ids={memory_id for memory_id in offered_ids if memory_id},
            )
            tools = self._consolidation_agent_tools(session)
            system_prompt = self._consolidation_agent_system_prompt()
            user_prompt = (
                self._keyword_backfill_agent_user_prompt(
                    batch=batch, repair_reason=repair_reason
                )
                if lane == "keyword_backfill"
                else self._consolidation_agent_user_prompt(
                    batch=batch,
                    snapshot_text=before_text,
                    repair_reason=repair_reason,
                )
            )
        else:
            session = _MemoryToolSession(
                snapshot_text=before_text,
                notes_dir=self.notes_dir,
                index_dir=self.index_dir,
                batch_op=str(batch.op or "").strip().lower(),
                summary_max_chars=int(getattr(self.config.document, "summary_max_chars", 300) or 300),
                owned_note_refs_fn=lambda: set(self._memory_repo.owned_note_refs()),
            )
            if session.batch_op == "dream" and batch.items:
                payload = self._dream_payload_from_item(batch.items[0])
                session.dream_base_revision = self._dream_payload_base_revision(payload)
                session.dream_scope_key = str(payload.get("scope_key") or "").strip() or "full"
                session.dream_request_id = str(batch.items[0].request_id or "").strip()
                session.dream_phase = str(payload.get("phase") or "").strip().lower() or "review"
                session.dream_group_id = str(payload.get("group_id") or "").strip()
                if session.dream_phase == "apply":
                    session.allowed_memory_ids = {
                        str(item or "").strip()
                        for item in list(payload.get("memory_ids") or [])
                        if str(item or "").strip()
                    }
                    session.allowed_note_refs = {
                        str(item or "").strip()
                        for item in list(payload.get("note_refs") or [])
                        if str(item or "").strip()
                    }
            if session.batch_op == "dream":
                tools = self._memory_agent_tools(session)
                system_prompt = self._memory_agent_system_prompt(batch_op=session.batch_op)
                user_prompt = self._dream_agent_user_prompt(
                    batch=batch,
                    snapshot_text=before_text,
                    repair_reason=repair_reason,
                )
            else:
                # 写车道按调用方权限和入队指定的域约束 agent。
                domain_entries = self._memory_batch_domains(batch)
                domain_sessions: dict[str, _MemoryToolSession] = {}
                for entry in domain_entries:
                    if entry["manager"] is not None:
                        domain_sessions[entry["id"]] = self._memory_domain_session(entry["manager"], batch)
                tools = self._memory_agent_domain_tools(
                    batch=batch,
                    domains=domain_entries,
                    sessions=domain_sessions,
                )
                system_prompt = self._memory_agent_system_prompt(batch_op=session.batch_op)
                user_prompt = self._memory_agent_user_prompt_domains(
                    batch=batch,
                    domains=domain_entries,
                    repair_reason=repair_reason,
                )
        tool_schemas = [item.openai_schema() for item in list(tools or [])]
        chat_call, release_memory_route = await self._build_memory_chat_call(runtime_config, tool_schemas)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": user_prompt,
            },
        ]
        usage_total = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
        attempted_chain: list[str] = []
        request_artifacts: list[dict[str, Any]] = []
        round_limit = self._memory_round_limit(runtime_config, batch_op=batch.op)
        final_text = ""
        try:
            for _ in range(round_limit):
                if self._global_queue_access_revoked(batch):
                    raise _MemoryProviderError(
                        "Global memory access revoked before sending",
                        usage=usage_total, request_artifacts=request_artifacts, discard_reason="agent_fault",
                    )
                if self._batch_cancel_requested(queue_request_ids):
                    raise _MemoryBatchCancelledError(usage=usage_total, request_artifacts=request_artifacts)
                self._note_live_round(queue_request_ids, usage_total)
                request_messages = apply_content_policy(self._memory_request_messages(messages))
                self._memory_window_guard(
                    runtime_config=runtime_config,
                    model_chain=list(model_chain or []),
                    request_messages=request_messages,
                    tool_schemas=tool_schemas,
                    usage_total=usage_total,
                    request_artifacts=request_artifacts,
                )
                response = await chat_call(request_messages)
                self._merge_attempted_model_chain(attempted_chain, self._memory_attempted_refs(response))
                round_usage = self._extract_usage(response)
                self._merge_usage(usage_total, round_usage)
                self._set_live_usage(queue_request_ids, usage_total)
                artifact = self._persist_memory_request_artifact(
                    phase="agent",
                    batch_op=batch.op,
                    queue_request_ids=queue_request_ids,
                    model_chain=model_chain,
                    request_messages=request_messages,
                    response=response,
                    usage_delta=round_usage,
                )
                if artifact is not None:
                    request_artifacts.append(artifact)
                # Provider 错误响应（429/超时/上游错误被 provider 层转为 finish_reason="error"
                # 的正常返回值）必须在这里显式识别：否则它会伪装成"模型没调工具"的协议违规，
                # 真实根因被校验错误掩盖，usage/工件也全为空。
                provider_error_text = self._provider_error_text(response)
                if provider_error_text:
                    raise _MemoryProviderError(
                        provider_error_text,
                        usage=usage_total,
                        request_artifacts=request_artifacts,
                    )
                final_text = self._response_text(response)
                tool_calls = self._normalize_tool_calls(response)
                if not tool_calls:
                    break
                messages.append(
                    {
                        "role": "assistant",
                        "content": final_text,
                        # provider 要求 arguments 是 JSON 字符串；这一跳以前由适配壳完成，
                        # 直连后由落盘侧自己规范成 OpenAI 形状（与 worker 车道同一做法）。
                        "tool_calls": [
                            {
                                "id": call.get("id"),
                                "type": "function",
                                "function": {
                                    "name": str(call.get("name") or ""),
                                    "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False),
                                },
                            }
                            for call in tool_calls
                        ],
                    }
                )
                hop_results: list[dict[str, Any]] = []
                for tool_call in tool_calls:
                    result = await self._execute_memory_tool(tools, tool_call)
                    hop_results.append(result)
                    messages.append(
                        {
                            "role": "tool",
                            "content": json.dumps(result, ensure_ascii=False),
                            "tool_call_id": str(tool_call.get("id") or ""),
                            "name": str(tool_call.get("name") or ""),
                        }
                    )
                if domain_sessions is not None:
                    if self._memory_domain_batches_final(domain_sessions, hop_results):
                        break
                elif self._memory_batch_is_final(
                    session, hop_results, consolidation=consolidation, retired_edit=retired_edit
                ):
                    break
        finally:
            release_memory_route()
        return _MemoryAttemptResult(
            session=session,
            usage=usage_total,
            final_text=final_text,
            request_artifacts=request_artifacts,
            attempted_chain=attempted_chain,
            domain_entries=domain_entries,
            domain_sessions=domain_sessions,
        )

    @staticmethod
    def _memory_batch_is_final(
        session: Any,
        results: list[dict[str, Any]],
        *,
        consolidation: bool,
        retired_edit: bool = False,
    ) -> bool:
        """True when this hop already produced the batch's final staged state.

        Asking the model for one more hop after the commit gate passed bought nothing: the
        batch verdict downstream is read from the staged session, and that closing hop's
        text has no consumer. A staged preview that still needs the confirm gate is NOT
        final - that gate is the only place a wrong line number is still catchable. Adds
        and row rewrites need no confirm, so staging them is already the final state.
        """
        for envelope in results:
            if not isinstance(envelope, dict) or not envelope.get("ok"):
                continue
            inner = envelope.get("result")
            if not isinstance(inner, dict):
                continue
            tool = str(envelope.get("tool") or "").strip()
            if retired_edit:
                if tool == "memory_retired_confirm" and inner.get("status") == "batch_confirmed":
                    return True
                if (
                    tool == "memory_retired_apply"
                    and inner.get("status") == "batch_staged"
                    and not session.batch_needs_confirm()
                ):
                    return True
                continue
            if consolidation:
                if tool == "memory_consolidation_apply" and inner.get("status") == "batch_staged":
                    return True
                continue
            if tool == "memory_apply_confirm" and inner.get("status") == "batch_confirmed":
                return True
            if tool == "memory_dream_plan" and inner.get("status") == "plan_staged":
                return True
            if (
                tool == "memory_apply_batch"
                and inner.get("status") in {"batch_staged", "batch_previewed"}
                and not session.batch_needs_confirm()
            ):
                return True
        return False

    def _memory_agent_system_prompt(self, *, batch_op: str = "write") -> str:
        prompt_name = "memory_agent_dream.md" if str(batch_op or "").strip().lower() == "dream" else "memory_agent.md"
        return load_prompt(prompt_name).strip()

    def _consolidation_agent_system_prompt(self) -> str:
        return load_prompt("memory_consolidator.md").strip()

    def _consolidation_agent_tools(self, session: _ConsolidationToolSession) -> list[_MemoryTool]:
        def memory_read_note(ref: str) -> str:
            """Read one ordinary note by ref without the .md suffix."""

            return session.read_note(ref)

        def memory_consolidation_apply(
            retirements: list[_ConsolidationRetirement] | None = None,
            no_consolidation_reason: str | None = None,
        ) -> dict[str, Any]:
            """Stage one complete consolidation batch.

            Every retired memory carries exactly one `keyword`: the word `memory_search`
            matches later to bring this memory back. It must be precise - a keyword that
            would cover too many retired memories is refused as a whole batch - and it may
            repeat a keyword another memory already uses. A batch that retires nothing
            gives `no_consolidation_reason` instead.
            """

            return session.apply_batch(
                # The tool validator already turned the nested models into plain dicts.
                retirements=[item if isinstance(item, dict) else item.model_dump() for item in list(retirements or [])],
                no_consolidation_reason=no_consolidation_reason,
            )

        return [
            _build_memory_tool(name="memory_read_note", fn=memory_read_note),
            _build_memory_tool(name="memory_consolidation_apply", fn=memory_consolidation_apply),
        ]

    def _consolidation_agent_user_prompt(
        self,
        *,
        batch: MemoryBatch,
        snapshot_text: str,
        repair_reason: str,
    ) -> str:
        requests = [
            {
                "request_id": item.request_id,
                "op": item.op,
                "payload_text": item.payload_text,
                "created_at": item.created_at,
            }
            for item in batch.items
        ]
        repair_block = f"\n上一轮输出无效：{repair_reason}\n请修复后重试。\n" if repair_reason else ""
        return (
            f"当前记忆正文：\n{snapshot_text or '(empty)'}\n\n"
            f"待归并请求：\n{self._memory_request_prompt_block(requests)}\n"
            "提交要求：\n"
            "- 只允许使用一次 memory_consolidation_apply 完成本批归并。\n"
            "- retirements 每条给出 memory_id（只能取本批交来的那些）和 keyword。\n"
            "- keyword 是这条记忆以后被 memory_search 找回来的那个词：必须精确，不许笼统"
            "（「任务」「配置」这类词覆盖太多条，整批会被拒绝）；可以与别的记忆用同一个词。\n"
            "- 每条退场记忆恰好一个 keyword；一个词覆盖的退场记忆超过上限时整批拒绝。\n"
            "- 要看这条记忆拥有的 note 再决定关键词时，先用 memory_read_note 读它。\n"
            "- 一条都不退场时单独提交 no_consolidation_reason。\n"
            f"{repair_block}"
        )

    @staticmethod
    def _response_text(response: Any) -> str:
        content = getattr(response, "content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(str(item) for item in content)
        return str(content or "")

    @staticmethod
    def _normalize_tool_calls(response: Any) -> list[dict[str, Any]]:
        raw_calls = list(getattr(response, "tool_calls", None) or [])
        normalized: list[dict[str, Any]] = []
        for index, raw_call in enumerate(raw_calls):
            if not isinstance(raw_call, dict):
                if getattr(raw_call, "name", None) is None:
                    continue
                raw_call = {
                    "name": getattr(raw_call, "name", ""),
                    "args": getattr(raw_call, "arguments", None),
                    "id": getattr(raw_call, "id", None),
                }
            name = str(raw_call.get("name") or "").strip()
            if not name and isinstance(raw_call.get("function"), dict):
                name = str(raw_call["function"].get("name") or "").strip()
            raw_args = raw_call.get("args")
            if raw_args is None and "arguments" in raw_call:
                raw_args = raw_call.get("arguments")
            if raw_args is None and isinstance(raw_call.get("function"), dict):
                raw_args = raw_call["function"].get("arguments")
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = {"value": raw_args}
            if not isinstance(raw_args, dict):
                raw_args = {}
            normalized.append(
                {
                    "id": str(raw_call.get("id") or f"memory-call-{index + 1}"),
                    "name": name,
                    "args": raw_args,
                }
            )
        return normalized

    @staticmethod
    def _provider_error_text(response: Any) -> str:
        """从模型响应中识别 provider 层错误（错误响应被当作正常返回值传回）。

        provider 失败（429、超时、上游 5xx）会以 finish_reason="error" 的响应形态
        到达这里，而不是抛异常；不显式识别就会伪装成"模型没调工具"的协议违规。
        """
        direct_error_text = str(getattr(response, "error_text", "") or "").strip()
        if direct_error_text:
            return direct_error_text
        if str(getattr(response, "finish_reason", "") or "").strip().lower() == "error":
            content_text = str(getattr(response, "content", "") or "").strip()
            return content_text or "provider returned an error response"
        metadata = getattr(response, "response_metadata", None)
        if not isinstance(metadata, dict):
            return ""
        error_text = str(metadata.get("error_text") or "").strip()
        if error_text:
            return error_text
        finish_reason = str(metadata.get("finish_reason") or "").strip().lower()
        if finish_reason == "error":
            content_text = str(getattr(response, "content", "") or "").strip()
            return content_text or "provider returned an error response"
        return ""

    @staticmethod
    def _extract_usage(response: Any) -> dict[str, int]:
        total = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
        candidates = [
            getattr(response, "usage_metadata", None),
            getattr(response, "usage", None),
            (getattr(response, "response_metadata", None) or {}).get("token_usage")
            if isinstance(getattr(response, "response_metadata", None), dict)
            else None,
            (getattr(response, "response_metadata", None) or {}).get("usage")
            if isinstance(getattr(response, "response_metadata", None), dict)
            else None,
        ]
        for candidate in candidates:
            normalized = normalize_usage_payload(candidate)
            total["input_tokens"] = max(total["input_tokens"], int(normalized.get("input_tokens", 0) or 0))
            total["output_tokens"] = max(total["output_tokens"], int(normalized.get("output_tokens", 0) or 0))
            total["cache_read_tokens"] = max(total["cache_read_tokens"], int(normalized.get("cache_hit_tokens", 0) or 0))
        return total

    @staticmethod
    def _merge_usage(target: dict[str, int], delta: dict[str, int]) -> None:
        for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
            target[key] = int(target.get(key, 0) or 0) + int(delta.get(key, 0) or 0)

    @staticmethod
    def _normalize_document_text(text: str) -> str:
        stripped = str(text or "").strip()
        return f"{stripped}\n" if stripped else ""

    @staticmethod
    def _normalize_note_text(text: str) -> str:
        stripped = str(text or "").strip()
        return f"{stripped}\n" if stripped else ""

    @staticmethod
    def _document_preview(document_text: str) -> str:
        text = str(document_text or "").strip()
        if len(text) <= 240:
            return text
        return text[:237].rstrip() + "..."

    @staticmethod
    def _inline_preview_text(text: str, *, max_chars: int = 240) -> str:
        value = " ".join(str(text or "").split())
        limit = max(int(max_chars or 0), 0)
        if not value or not limit:
            return ""
        if len(value) <= limit:
            return value
        if limit <= 3:
            return value[:limit]
        return value[: limit - 3].rstrip() + "..."

    def _build_change_preview(self, validated: _MemoryValidatedWrite | None) -> str:
        if validated is None:
            return ""
        if str(validated.noop_reason or "").strip():
            return ""

        parts: list[str] = []
        for item in list(validated.adds or []):
            content = self._inline_preview_text(item.get("content") or "")
            if content:
                parts.append(f"新增：{content}")
        for item in list(validated.rewrites or []):
            memory_id = str(item.get("id") or "").strip()
            content = self._inline_preview_text(item.get("content") or "")
            if memory_id and content:
                parts.append(f"修改 {memory_id}：{content}")
            elif content:
                parts.append(f"修改：{content}")
        for memory_id in list(validated.deletes or []):
            normalized_id = str(memory_id or "").strip()
            if normalized_id:
                reason = str((validated.delete_reasons or {}).get(normalized_id, {}).get("reason") or "").strip()
                parts.append(f"删除 {normalized_id}：{reason}" if reason else f"删除 {normalized_id}")
        for ref, body in sorted(dict(validated.note_upserts or {}).items()):
            normalized_ref = str(ref or "").strip()
            body_preview = self._inline_preview_text(body or "")
            if normalized_ref and body_preview:
                parts.append(f"更新 note ref:{normalized_ref}：{body_preview}")
            elif normalized_ref:
                parts.append(f"更新 note ref:{normalized_ref}")
        for item in list(validated.note_section_updates or []):
            ref = str(item.get("ref") or "").strip()
            key = str(item.get("section_key") or item.get("section_id") or "").strip()
            if ref and key:
                parts.append(f"Note 段落 {ref}/{key}：{item.get('before_status') or 'new'}→{item.get('status') or 'unknown'}")
        for item in list(validated.retired_edits or []):
            memory_id = str(item.get("memory_id") or "").strip()
            content = self._inline_preview_text(item.get("content") or "")
            if memory_id and content:
                parts.append(f"改退场记忆 {memory_id}：{content}")
        for item in list(validated.retired_deletes or []):
            memory_id = str(item.get("memory_id") or "").strip()
            reason = str(item.get("reason") or "").strip()
            if memory_id:
                parts.append(f"删退场记忆 {memory_id}：{reason}" if reason else f"删退场记忆 {memory_id}")
        if not parts:
            return ""
        return self._inline_preview_text("；".join(parts), max_chars=400)

    def _build_structured_changes(self, validated: _MemoryValidatedWrite | None) -> list[dict[str, Any]]:
        """Build a full, untruncated, per-memory description of every change in a batch.

        Each entry describes a single memory mutation so the frontend can render one
        block per memory and, for rewrites, show the original vs modified text.
        """
        if validated is None:
            return []
        if str(validated.noop_reason or "").strip():
            return []

        original_bodies = dict(validated.original_bodies or {})
        changes: list[dict[str, Any]] = []
        for item in list(validated.compressed_details or []):
            memory_id = str(item.get("memory_id") or "").strip()
            if not memory_id:
                continue
            # The machine's own capacity move, recorded per memory with what it gave back:
            # 0 means the row was already at its summary length and was downgraded only so
            # consolidation may retire it later. The body and its summary ride along so the
            # ledger can show the same before/after a rewrite does.
            changes.append(
                {
                    "type": "compress_for_capacity",
                    "memory_id": memory_id,
                    "freed_chars": int(item.get("freed_chars") or 0),
                    "content": str(item.get("content") or ""),
                    "original_content": str(item.get("original_content") or ""),
                }
            )
        for item in list(validated.retirements or []):
            memory_id = str(item.get("memory_id") or "").strip()
            if not memory_id:
                continue
            changes.append(
                {
                    "type": "consolidate",
                    "memory_id": memory_id,
                    "keyword": str(item.get("keyword") or ""),
                    # The body that left the resident block: the only record showing what
                    # a retired memory used to say.
                    "original_content": original_bodies.get(memory_id, ""),
                }
            )
        for item in list(validated.adds or []):
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            changes.append(
                {
                    "type": "add",
                    "memory_id": str(item.get("id") or item.get("memory_id") or "").strip(),
                    "content": str(item.get("content") or ""),
                }
            )
        for item in list(validated.rewrites or []):
            memory_id = str(item.get("id") or "").strip()
            content = str(item.get("content") or "").strip()
            if not content and not memory_id:
                continue
            changes.append(
                {
                    "type": "rewrite",
                    "memory_id": memory_id,
                    "original_content": original_bodies.get(memory_id, ""),
                    "content": str(item.get("content") or ""),
                }
            )
        for memory_id in list(validated.deletes or []):
            normalized_id = str(memory_id or "").strip()
            if not normalized_id:
                continue
            reason_meta = dict((validated.delete_reasons or {}).get(normalized_id) or {})
            change = {
                "type": "delete",
                "memory_id": normalized_id,
                "original_content": original_bodies.get(normalized_id, ""),
            }
            if reason_meta.get("reason"):
                change.update(
                    {
                        "delete_reason": reason_meta["reason"],
                        "authority_basis": reason_meta.get("authority_basis", ""),
                        "replacement_memory_id": reason_meta.get("replacement_memory_id", ""),
                        "scope_match": reason_meta.get("scope_match", True),
                        "evidence": reason_meta.get("evidence", ""),
                    }
                )
            changes.append(change)
        for item in list(validated.retired_edits or []):
            memory_id = str(item.get("memory_id") or "").strip()
            if not memory_id:
                continue
            changes.append(
                {
                    "type": "retired_edit",
                    "memory_id": memory_id,
                    "original_content": original_bodies.get(memory_id, ""),
                    "content": str(item.get("content") or ""),
                    "minimal_memory": str(item.get("minimal_memory") or ""),
                    "keyword": str(item.get("keyword") or ""),
                }
            )
        for item in list(validated.retired_deletes or []):
            memory_id = str(item.get("memory_id") or "").strip()
            if not memory_id:
                continue
            changes.append(
                {
                    "type": "retired_delete",
                    "memory_id": memory_id,
                    "original_content": original_bodies.get(memory_id, ""),
                    "delete_reason": str(item.get("reason") or ""),
                }
            )
        for ref, body in sorted(dict(validated.note_upserts or {}).items()):
            normalized_ref = str(ref or "").strip()
            if not normalized_ref:
                continue
            changes.append(
                {
                    "type": "note_upsert",
                    "note_ref": normalized_ref,
                    "content": str(body or ""),
                }
            )
        for item in list(validated.note_edit_results or []):
            normalized_ref = str(item.get("note_ref") or "").strip()
            if not normalized_ref:
                continue
            changes.append(
                {
                    "type": "note_edit",
                    "note_ref": normalized_ref,
                    "op_index": item.get("op_index", 0),
                    # Keeping old_text is the point: it is the only diff record that
                    # exists for a note, so a dropped paragraph becomes visible.
                    "old_text": str(item.get("old_text") or ""),
                    "new_text": str(item.get("new_text") or ""),
                    "applied": bool(item.get("applied")),
                    "error": str(item.get("error") or ""),
                }
            )
        for item in list(validated.note_section_results or []):
            normalized_ref = str(item.get("ref") or "").strip()
            if not normalized_ref:
                continue
            changes.append(
                {
                    "type": "note_section",
                    "note_ref": normalized_ref,
                    "section_id": str(item.get("section_id") or ""),
                    "section_key": str(item.get("section_key") or ""),
                    "status": str(item.get("status") or "unknown"),
                    "scope_key": str(item.get("scope_key") or ""),
                    "superseded_by": str(item.get("superseded_by") or ""),
                    "decision_at": str(item.get("decision_at") or ""),
                    "evidence": str(item.get("evidence") or ""),
                    "old_content": str(item.get("old_content") or ""),
                    "replacement_content": str(item.get("replacement_content") or ""),
                }
            )
        for item in list(validated.reaped_notes or []):
            normalized_ref = str(item.get("note_ref") or "").strip()
            if not normalized_ref:
                continue
            changes.append(
                {
                    "type": "note_reaped",
                    "note_ref": normalized_ref,
                    "reason": str(item.get("reason") or "unreferenced").strip(),
                }
            )
        return changes

    # Legacy processed rows kept only a flattened `新增：…；修改 ID：…；删除 ID；更新 note ref:…`
    # preview. A new segment starts after a `；` that is followed by one of those markers.
    _LEGACY_PREVIEW_SEGMENT_SPLIT = re.compile(r"；(?=(?:新增：|修改[ ：]|删除 |更新 note ref:))")

    @classmethod
    def _parse_legacy_change_preview(cls, preview: str) -> list[dict[str, Any]]:
        """Best-effort reconstruction of structured changes from a legacy change_preview.

        Rows committed before the structured `changes` payload carry only the joined,
        whitespace-flattened, 400-char preview text. Split it back into per-memory
        entries so the operator UI renders them in the same block layout. Original
        bodies of rewrites/deletes were never captured for those rows, so the entries
        are flagged with `original_missing` instead of inventing a before-text.
        """
        text = str(preview or "").strip()
        if not text:
            return []
        changes: list[dict[str, Any]] = []
        for segment in cls._LEGACY_PREVIEW_SEGMENT_SPLIT.split(text):
            segment = segment.strip()
            if not segment:
                continue
            if segment.startswith("新增："):
                content = segment[len("新增："):].strip()
                if content:
                    changes.append({"type": "add", "memory_id": "", "content": content})
                continue
            if segment.startswith("修改："):
                content = segment[len("修改："):].strip()
                if content:
                    changes.append(
                        {
                            "type": "rewrite",
                            "memory_id": "",
                            "original_content": "",
                            "original_missing": True,
                            "content": content,
                        }
                    )
                continue
            if segment.startswith("修改 "):
                head, _, content = segment.partition("：")
                memory_id = head[len("修改 "):].strip()
                content = content.strip()
                if memory_id or content:
                    changes.append(
                        {
                            "type": "rewrite",
                            "memory_id": memory_id,
                            "original_content": "",
                            "original_missing": True,
                            "content": content,
                        }
                    )
                continue
            if segment.startswith("删除 "):
                memory_id = segment[len("删除 "):].strip().rstrip("；").strip()
                if memory_id:
                    changes.append(
                        {
                            "type": "delete",
                            "memory_id": memory_id,
                            "original_content": "",
                            "original_missing": True,
                        }
                    )
                continue
            if segment.startswith("更新 note ref:"):
                head, separator, content = segment.partition("：")
                note_ref = head[len("更新 note ref:"):].strip()
                content = content.strip() if separator else ""
                if note_ref:
                    changes.append(
                        {
                            "type": "note_upsert",
                            "note_ref": note_ref,
                            "content": content,
                        }
                    )
                continue
        return changes

    def _backfill_legacy_changes(self, row: dict[str, Any]) -> dict[str, Any]:
        """Attach reconstructed `changes` to a legacy processed row for display.

        Read-only enrichment: the persisted row is never rewritten, and rows that
        already carry structured `changes` (or have no parsable preview) pass through
        unchanged. `changes_reconstructed` marks rows whose blocks were rebuilt from
        the lossy preview rather than recorded at commit time.
        """
        if not isinstance(row, dict) or row.get("changes"):
            return row
        changes = self._parse_legacy_change_preview(row.get("change_preview"))
        if not changes:
            return row
        enriched = dict(row)
        enriched["changes"] = changes
        enriched["changes_reconstructed"] = True
        return enriched

    def _backfill_reflux_change_contents(self, row: dict[str, Any]) -> dict[str, Any]:
        """Fill missing reflux change bodies from the store for display.

        Ledger rows written before the settlement kept `content` name only the memory
        id; the row itself stays in sqlite, so its current rendering can ride along.
        Read-only enrichment: the ledger file is never rewritten, and a row deleted
        from the store keeps its id only.
        """

        if not isinstance(row, dict) or str(row.get("op") or "").strip().lower() != "reflux":
            return row
        changes = row.get("changes")
        if not isinstance(changes, list) or not changes:
            return row
        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return row
        patched = False
        enriched_changes: list[Any] = []
        for change in changes:
            if (
                not isinstance(change, dict)
                or str(change.get("type") or "").strip().lower() != "reflux"
                or str(change.get("content") or "").strip()
            ):
                enriched_changes.append(change)
                continue
            memory_id = str(change.get("memory_id") or "").strip()
            stored = repo.row_by_id(memory_id) if memory_id else None
            summary = (
                str((stored.get("memory_body") or stored.get("minimal_memory")) or "").strip()
                if stored is not None
                else ""
            )
            if not summary:
                enriched_changes.append(change)
                continue
            item = dict(change)
            item["content"] = summary
            enriched_changes.append(item)
            patched = True
        if not patched:
            return row
        enriched = dict(row)
        enriched["changes"] = enriched_changes
        return enriched

    def _commit_consolidation_locked(self, validated: _MemoryValidatedWrite, *, now_iso: str) -> None:
        """Retire the rows and stamp one retrieval keyword each.

        Nothing but the mirror is written: no category note exists any more, and no
        revision is recorded on purpose - a retirement must not reach the session as a
        notice, and the frozen resident block keeps its bytes until the next boundary.
        """

        rows_before = self._memory_repo.list_memories()
        keywords = {
            str(item.get("memory_id") or "").strip(): str(item.get("keyword") or "").strip()
            for item in list(validated.retirements or [])
            if str(item.get("memory_id") or "").strip()
        }
        try:
            self._memory_repo.retire_memories(
                list(keywords), retired_at=now_iso, keywords=keywords
            )
            self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
        except Exception:
            try:
                self._memory_repo.restore_rows(rows_before=rows_before)
                self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
            except Exception as restore_exc:
                logger.error(f"memory consolidation rollback failed: {restore_exc}")
            raise
        validated.memory_chars_after = self._resident_memory_chars()
        validated.document_preview = self._document_preview(self.snapshot_text())
        if not validated.retirements:
            # The compress lane already ran before this consolidation was ever queued, so
            # "nothing retired" means the pool is spent and the consolidator found no home
            # for these rows. Degrading rows here would be the machine silently overriding a
            # decision a model just made, so the noop stands; `run_due_batch_once` parks it
            # and `_noop_consolidation_blocks` keeps the same candidate set from being
            # queued again.
            validated.capacity_action = "consolidation_noop"

    def _build_consolidation_write_from_apply_batch(
        self,
        *,
        batch: MemoryBatch,
        session: _ConsolidationToolSession,
    ) -> _MemoryValidatedWrite:
        if session.apply_count != 1 or not isinstance(session.applied_batch, dict):
            raise _MemoryAgentValidationError(
                "consolidation agent must call memory_consolidation_apply exactly once"
            )
        payload = dict(session.applied_batch)
        raw_retirements = [dict(item) for item in list(payload.get("retirements") or [])]
        noop_reason = str(payload.get("no_consolidation_reason") or "").strip()

        offered = {
            str(memory_id or "").strip()
            for item in list(batch.items or [])
            for memory_id in list(getattr(item, "consolidation_memory_ids", []) or [])
            if str(memory_id or "").strip()
        }
        rows = {
            str(row.get("memory_id") or "").strip(): row
            for row in self._memory_repo.list_memories()
        }

        retirements: list[dict[str, str]] = []
        for index, item in enumerate(raw_retirements):
            memory_id = str(item.get("memory_id") or "").strip()
            keyword = str(item.get("keyword") or "").strip()
            if memory_id not in offered:
                raise _MemoryAgentValidationError(
                    f"retirements[{index}]: {memory_id or '(empty)'} was not offered in this batch"
                )
            row = rows.get(memory_id)
            if row is None:
                raise _MemoryAgentValidationError(
                    f"retirements[{index}]: {memory_id} is not in the store"
                )
            if str(row.get("consolidated_into") or "").strip():
                raise _MemoryAgentValidationError(
                    f"retirements[{index}]: {memory_id} is already retired"
                )
            shape_error = _keyword_shape_error(keyword)
            if shape_error:
                raise _MemoryAgentValidationError(f"retirements[{index}]: {shape_error}")
            retirements.append({"memory_id": memory_id, "keyword": keyword})

        self._refuse_over_broad_keywords(retirements=retirements, rows=rows)

        return _MemoryValidatedWrite(
            document_text=self._managed_document_text(
                self._document_text_from_sqlite_rows(self._memory_repo.list_memories())
            ),
            note_writes={},
            note_refs_written=[],
            memory_chars_after=self._resident_memory_chars(),
            document_preview=self._document_preview(self.snapshot_text()),
            is_consolidation=True,
            retirements=retirements,
            original_bodies=self._memory_repo.fetch_bodies(
                [str(item.get("memory_id") or "").strip() for item in retirements]
            ),
            noop_reason=noop_reason,
        )

    def _keyword_backfill_agent_user_prompt(self, *, batch: MemoryBatch, repair_reason: str) -> str:
        requests = [
            {
                "request_id": item.request_id,
                "op": item.op,
                "payload_text": item.payload_text,
                "created_at": item.created_at,
            }
            for item in batch.items
        ]
        repair_block = f"\n上一轮输出无效：{repair_reason}\n请修复后重试。\n" if repair_reason else ""
        return (
            f"待补关键词请求：\n{self._memory_request_prompt_block(requests)}\n"
            "提交要求：\n"
            "- 只允许使用一次 memory_consolidation_apply。\n"
            "- retirements 每条给出 memory_id（只能取本批交来的那些）和 keyword。\n"
            "- 这些记忆已经退场，本次只补关键词，不会再退场一次。\n"
            "- keyword 是以后用 memory_search 把这条记忆找回来的那个词：必须精确（2–24 字），"
            "不许笼统；可以与别的记忆用同一个词，但一个词覆盖的退场记忆超过上限时整批拒绝。\n"
            "- 一条都不补时单独提交 no_consolidation_reason。\n"
            f"{repair_block}"
        )

    def _build_keyword_backfill_payload(self) -> tuple[str, list[str]]:
        """One slice of already-retired rows that still carry no retrieval keyword."""

        picked: list[str] = []
        blocks: list[str] = []
        for row in self._memory_repo.retired_rows_missing_keywords():
            if len(picked) >= _CONSOLIDATION_SLICE_SIZE:
                break
            memory_id = str(row.get("memory_id") or "").strip()
            body = str(row.get("memory_body") or "").strip()
            if not memory_id or not body:
                continue
            picked.append(memory_id)
            head = f"{len(blocks) + 1}) [memory_id={memory_id}]"
            note_ref = str(row.get("note_ref") or "").strip()
            if note_ref:
                head += f" (note: {note_ref})"
            blocks.append(f"{head} {body}")
        if not picked:
            return "", []
        payload = (
            "下面每条记忆已经从长期记忆块退场，但还没有检索关键词。\n"
            f"本批共 {len(picked)} 条，单批最多 {_CONSOLIDATION_SLICE_SIZE} 条。\n"
            "给每条写一个能把它找回来的关键词；它们不会再退场一次。\n\n"
            "## 待补关键词的记忆\n" + "\n\n".join(blocks) + "\n"
        )
        return payload, picked

    def _queued_keyword_backfill_request(self) -> MemoryQueueRequest | None:
        for row in self._read_queue_requests():
            if str(row.op or "").strip().lower() == "keyword_backfill":
                return row
        return None

    def queue_keyword_backfill(self, *, now_iso: str | None = None) -> dict[str, Any]:
        """Queue one slice that gives already-retired rows their retrieval keyword."""

        effective_now = str(now_iso or self._now_iso())
        if self._queued_keyword_backfill_request() is not None:
            return {"ok": False, "reason": "already_queued", "memory_ids": []}
        payload, memory_ids = self._build_keyword_backfill_payload()
        if not memory_ids:
            return {"ok": False, "reason": "nothing_to_backfill", "memory_ids": []}
        self._insert_queue_request_at_head(
            MemoryQueueRequest(
                op="keyword_backfill",
                decision_source="self",
                payload_text=payload,
                created_at=effective_now,
                request_id=self._request_id("keyword_backfill"),
                trigger_source="operator_keyword_backfill",
                consolidation_memory_ids=list(memory_ids),
            )
        )
        return {"ok": True, "reason": "queued", "memory_ids": list(memory_ids)}

    def _build_keyword_backfill_from_apply_batch(
        self,
        *,
        batch: MemoryBatch,
        session: _ConsolidationToolSession,
    ) -> _MemoryValidatedWrite:
        if session.apply_count != 1 or not isinstance(session.applied_batch, dict):
            raise _MemoryAgentValidationError(
                "keyword backfill agent must call memory_consolidation_apply exactly once"
            )
        payload = dict(session.applied_batch)
        raw = [dict(item) for item in list(payload.get("retirements") or [])]
        offered = {
            str(memory_id or "").strip()
            for item in list(batch.items or [])
            for memory_id in list(getattr(item, "consolidation_memory_ids", []) or [])
            if str(memory_id or "").strip()
        }
        rows = {
            str(row.get("memory_id") or "").strip(): row
            for row in self._memory_repo.list_memories()
        }

        keywords: dict[str, str] = {}
        for index, item in enumerate(raw):
            memory_id = str(item.get("memory_id") or "").strip()
            keyword = str(item.get("keyword") or "").strip()
            if memory_id not in offered:
                raise _MemoryAgentValidationError(
                    f"retirements[{index}]: {memory_id or '(empty)'} was not offered in this batch"
                )
            row = rows.get(memory_id)
            if row is None:
                raise _MemoryAgentValidationError(
                    f"retirements[{index}]: {memory_id} is not in the store"
                )
            if not str(row.get("consolidated_into") or "").strip():
                raise _MemoryAgentValidationError(
                    f"retirements[{index}]: {memory_id} is not retired"
                )
            if str(row.get("retrieval_keyword") or "").strip():
                raise _MemoryAgentValidationError(
                    f"retirements[{index}]: {memory_id} already has a keyword"
                )
            shape_error = _keyword_shape_error(keyword)
            if shape_error:
                raise _MemoryAgentValidationError(f"retirements[{index}]: {shape_error}")
            keywords[memory_id] = keyword

        self._refuse_over_broad_keywords(
            retirements=[{"memory_id": key, "keyword": value} for key, value in keywords.items()],
            rows=rows,
            already_retired=True,
        )

        return _MemoryValidatedWrite(
            document_text=self._managed_document_text(
                self._document_text_from_sqlite_rows(self._memory_repo.list_memories())
            ),
            note_writes={},
            note_refs_written=[],
            memory_chars_after=self._resident_memory_chars(),
            document_preview=self._document_preview(self.snapshot_text()),
            is_keyword_backfill=True,
            keyword_backfill=keywords,
        )

    def _commit_keyword_backfill_locked(
        self, validated: _MemoryValidatedWrite, *, now_iso: str
    ) -> None:
        """Give already-retired rows their keyword; nothing else about them changes."""

        rows_before = self._memory_repo.list_memories()
        keywords = {
            str(key or "").strip(): str(value or "").strip()
            for key, value in dict(validated.keyword_backfill or {}).items()
            if str(key or "").strip() and str(value or "").strip()
        }
        try:
            self._memory_repo.set_retrieval_keywords(keywords)
            self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
        except Exception:
            try:
                self._memory_repo.restore_rows(rows_before=rows_before)
                self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
            except Exception as restore_exc:
                logger.error(f"memory keyword backfill rollback failed: {restore_exc}")
            raise
        validated.memory_chars_after = self._resident_memory_chars()
        validated.document_preview = self._document_preview(self.snapshot_text())

    def list_retired_memories(
        self, *, query: str = "", limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """Read-only retired rows for the operator surface, newest retirement first."""

        rows = [
            row
            for row in self._memory_repo.list_memories()
            if str(row.get("consolidated_into") or "").strip()
        ]
        needle = str(query or "").strip().casefold()
        if needle:
            rows = [
                row
                for row in rows
                if needle in str(row.get("memory_body") or "").casefold()
                or needle in str(row.get("retrieval_keyword") or "").casefold()
                or needle in str(row.get("memory_id") or "").casefold()
            ]
        rows.sort(
            key=lambda row: (str(row.get("retired_at") or ""), str(row.get("memory_id") or "")),
            reverse=True,
        )
        start = max(int(offset or 0), 0)
        size = max(1, min(int(limit or 50), 200))
        page = rows[start : start + size]
        return {
            "ok": True,
            "items": [
                {
                    "memory_id": str(row.get("memory_id") or ""),
                    "body": str(row.get("memory_body") or ""),
                    "keyword": str(row.get("retrieval_keyword") or ""),
                    "retired_at": str(row.get("retired_at") or ""),
                    "last_touched_at": str(row.get("last_touched_at") or ""),
                    "note_ref": str(row.get("note_ref") or ""),
                }
                for row in page
            ],
            "total": len(rows),
            "limit": size,
            "offset": start,
            "has_more": start + size < len(rows),
        }

    def _refuse_over_broad_keywords(
        self,
        *,
        retirements: list[dict[str, str]],
        rows: dict[str, dict[str, Any]],
        already_retired: bool = False,
    ) -> None:
        """Refuse a batch whose keywords would each answer for too many retired memories.

        A keyword is the only handle a retired memory keeps, so one that covers a crowd
        brings nothing back. The cap is measured over the whole retired set this batch
        included, so a word that is already broad cannot be widened further.
        """

        if not retirements:
            return
        retired_total = sum(
            1 for row in rows.values() if str(row.get("consolidated_into") or "").strip()
        ) + (0 if already_retired else len(retirements))
        cap = max(
            _KEYWORD_MAX_COVERAGE_FLOOR,
            int(retired_total * _KEYWORD_MAX_COVERAGE_RATIO),
        )
        existing: Counter[str] = Counter(
            str(row.get("retrieval_keyword") or "").strip().casefold()
            for row in rows.values()
            if str(row.get("consolidated_into") or "").strip()
            and str(row.get("retrieval_keyword") or "").strip()
        )
        batch_counts = Counter(
            str(item.get("keyword") or "").strip().casefold() for item in retirements
        )
        for keyword, count in sorted(batch_counts.items()):
            total = int(existing.get(keyword, 0)) + count
            if total > cap:
                raise _MemoryAgentValidationError(
                    f"keyword {keyword!r} would cover {total} retired memories (cap {cap}); "
                    "pick a more precise keyword"
                )

    def _commit_validated_write(self, validated: _MemoryValidatedWrite) -> None:
        now_iso = self._now_iso()
        with self._io_lock:
            if validated.is_keyword_backfill:
                self._commit_keyword_backfill_locked(validated, now_iso=now_iso)
                return
            if validated.is_consolidation:
                self._commit_consolidation_locked(validated, now_iso=now_iso)
                return
            if validated.is_retired_edit:
                self._commit_retired_edit_locked(validated, now_iso=now_iso)
                return
            # Note bodies land before the store mutation. If the mutation is later
            # rejected, an orphan note file is only surplus bytes - the next successful
            # commit's orphan sweep removes them; the store itself is rolled back whole.
            changed_note_refs: set[str] = set()
            for ref, body in validated.note_writes.items():
                note_path = self._note_write_path(ref)
                if self._write_note_text(note_path, body, now_iso=now_iso):
                    changed_note_refs.add(str(ref or "").strip())
            edit_paths = {
                str(ref): self._note_edit_target(str(ref))
                for ref in dict(validated.note_edits or {})
            }
            edit_hashes_before = {
                ref: self._note_content_sha256(path) if path.exists() else ""
                for ref, path in edit_paths.items()
            }
            validated.note_edit_results = self._apply_note_edits_locked(
                validated.note_edits, now_iso=now_iso
            )
            for ref, path in edit_paths.items():
                if path.exists() and self._note_content_sha256(path) != edit_hashes_before[ref]:
                    changed_note_refs.add(ref)
            section_body_writes = {
                str(item.get("ref") or ""): str(item.get("note_body_after") or "")
                for item in list(validated.note_section_updates or [])
                if str(item.get("ref") or "")
            }
            for ref, body in section_body_writes.items():
                path = self._note_edit_target(ref)
                normalized_body = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
                if self._write_note_text(path, normalized_body, now_iso=now_iso):
                    changed_note_refs.add(ref)
            self._apply_note_section_updates_locked(validated, now_iso=now_iso)
            changed_note_refs.update(
                str(item.get("ref") or "").strip()
                for item in list(validated.note_section_results or [])
                if str(item.get("ref") or "").strip()
            )
            for ref in sorted(changed_note_refs):
                path = self._note_edit_target(ref)
                if path.exists():
                    self._sync_note_sections_for_path(path, now_iso=now_iso)
            self._reconcile_mirror_with_sqlite_locked(now_iso=now_iso)
            # Capture the original bodies of rewritten/deleted memories before the
            # mutation is applied so the processed record can show before/after text.
            if not validated.original_bodies:
                affected_ids = [str(item.get("id") or "").strip() for item in list(validated.rewrites or [])]
                affected_ids += [str(item or "").strip() for item in list(validated.deletes or [])]
                validated.original_bodies = self._memory_repo.fetch_bodies(affected_ids)
            has_structured_mutation = bool(
                list(validated.adds or [])
                or list(validated.rewrites or [])
                or list(validated.deletes or [])
                or list(validated.inspired_memory_ids or [])
            )
            rows_before = self._memory_repo.list_memories()
            try:
                if has_structured_mutation:
                    self._memory_repo.apply_mutation(
                        adds=validated.adds,
                        rewrites=validated.rewrites,
                        deletes=validated.deletes,
                        inspired_memory_ids=validated.inspired_memory_ids,
                        now_iso=now_iso,
                    )
                elif validated.adopt_document:
                    # The only surviving document -> sqlite direction: an explicit
                    # operator legacy import, never an ordinary commit.
                    self._memory_repo.replace_all_from_document(
                        document_text=validated.document_text,
                        now_iso=now_iso,
                    )
                self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
            except Exception:
                # The mirror is the last gate. When it refuses a document (over the hard
                # cap, or an entry that no longer round-trips) sqlite must go back to
                # exactly the rows it held - not to a re-derived document, whose
                # rendering is lossy for compressed rows.
                try:
                    self._memory_repo.restore_rows(rows_before=rows_before)
                    self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
                except Exception as restore_exc:
                    logger.error(f"memory commit rollback failed: {restore_exc}")
                raise
            prior_owner_by_ref: dict[str, str] = {
                str(row.get("note_ref") or "").strip(): str(row.get("memory_id") or "").strip()
                for row in rows_before
                if str(row.get("note_ref") or "").strip()
            }
            surviving_ids = {str(row.get("memory_id") or "").strip() for row in self._memory_repo.list_memories()}
            # Notes this commit wrote never leave in that same commit, whatever the
            # ownership columns say mid-commit: the write and the claim land together
            # (the claim gate sees to that), and a same-commit sweep is how a freshly
            # written note used to vanish without any reader seeing it.
            commit_written_refs = {
                str(ref or "").strip() for ref in list(validated.note_refs_written or [])
            } - {""}

            # Orphan notes the model asked to clean up. This runs after the store mutation
            # so a rolled-back batch never leaves a deleted file behind.
            for ref in list(validated.note_deletes or []):
                path = self.notes_dir / note_file_name(ref)
                try:
                    path.unlink()
                except OSError:
                    continue
                self._memory_repo.delete_note_meta(ref, "ordinary")
                self._memory_repo.delete_note_sections(f"ordinary:{ref}")
                validated.reaped_notes.append({"note_ref": ref, "reason": "model_note_cleanup"})
                self._note_feedback_lines.append(
                    f"- note {ref} 已按本批要求清理：没有任何行指向它，文件随之退场"
                )

            def _record_orphan_fate(records: list[dict[str, str]]) -> None:
                for record in records:
                    ref = str(record.get("note_ref") or "").strip()
                    if not ref:
                        continue
                    reason = str(record.get("reason") or "unreferenced")
                    if record.get("removed") == "true":
                        validated.reaped_notes.append({"note_ref": ref, "reason": reason})
                        changed_note_refs.add(ref)
                        self._note_feedback_lines.append(
                            f"- note {ref} 已回收（{reason}）：拥有它的记忆行被删除，note 正文随之退场"
                        )
                    else:
                        validated.kept_orphan_notes.append({"note_ref": ref, "reason": reason})
                        self._note_feedback_lines.append(
                            f"- note {ref} 失去所有者（{reason}），文件保留在 memory/notes/ 但没有任何行的 "
                            f"note_ref 指向它：要让它可读，就在下一批把某条 add/rewrite 的 note_ref 指到 {ref}"
                        )

            _record_orphan_fate(
                self._cleanup_orphan_notes_locked(
                    exempt_refs=commit_written_refs,
                    prior_owner_by_ref=prior_owner_by_ref,
                    surviving_owner_ids=surviving_ids,
                )
            )
            # Rows this commit just wrote are exempt from this round's compression: they are
            # the newest bytes in the block, and demoting one here hides the body the model
            # produced before any reader ever saw it.
            written_this_commit = sorted(
                surviving_ids - {str(row.get("memory_id") or "").strip() for row in rows_before}
            )
            compression_result = self._run_post_commit_compression_locked(
                now_iso=now_iso,
                exclude_ids=written_this_commit,
            )
            # Compression may delete rows; the second sweep reclassifies against the
            # post-compression store so a note whose owner was compressed away leaves
            # with its row instead of drifting unowned.
            _record_orphan_fate(
                self._cleanup_orphan_notes_locked(
                    exempt_refs=commit_written_refs,
                    prior_owner_by_ref=prior_owner_by_ref,
                    surviving_owner_ids={
                        str(row.get("memory_id") or "").strip() for row in self._memory_repo.list_memories()
                    },
                )
            )
            validated.memory_chars_after = self._resident_memory_chars()
            validated.document_preview = self._document_preview(self.snapshot_text())
            validated.compression_triggered = bool(compression_result.get("compression_triggered"))
            validated.compressed_memory_ids = list(compression_result.get("compressed_memory_ids") or [])
            validated.deleted_by_compression_ids = list(compression_result.get("deleted_by_compression_ids") or [])
            validated.consolidation_requested = bool(compression_result.get("consolidation_requested"))
            validated.consolidation_reason = str(compression_result.get("consolidation_reason") or "").strip()
            if compression_result.get("compressed_details"):
                validated.compressed_details = list(compression_result.get("compressed_details") or [])
            if validated.mention_retired_ids:
                # A review batch that named retired rows as used warms them. It does not
                # refresh them: the resident commit path above never saw these rows.
                self.touch_retired_rows(validated.mention_retired_ids, now_iso=now_iso)
            # The pre-commit lane may already have named the rung this commit ended on; the
            # post-commit pass only overwrites it when it actually took a capacity action.
            post_action = str(compression_result.get("capacity_action") or "").strip()
            if post_action:
                validated.capacity_action = post_action
            self._record_memory_revision_locked(
                now_iso=now_iso,
                op=str(getattr(validated, "commit_op", "") or "write"),
                rows_before=rows_before,
                rows_after=self._memory_repo.list_memories(),
                changed_note_refs=sorted(changed_note_refs),
            )

    @classmethod
    def _processed_batch_retention_delta(cls) -> timedelta:
        return timedelta(days=int(cls._PROCESSED_BATCH_RETENTION_DAYS))

    def _prune_processed_batches(
        self,
        rows: list[dict[str, Any]],
        *,
        now_iso: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        effective_now = self._parse_optional_iso(now_iso) or self._parse_optional_iso(self._now_iso()) or datetime.now().astimezone()
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=datetime.now().astimezone().tzinfo)
        cutoff = effective_now - self._processed_batch_retention_delta()
        kept_rows: list[dict[str, Any]] = []
        changed = False
        for payload in list(rows or []):
            if not isinstance(payload, dict):
                changed = True
                continue
            processed_at = self._parse_optional_iso(payload.get("processed_at"))
            if processed_at is None:
                kept_rows.append(payload)
                continue
            if processed_at.tzinfo is None:
                processed_at = processed_at.replace(tzinfo=effective_now.tzinfo)
            if processed_at < cutoff:
                changed = True
                continue
            kept_rows.append(payload)
        return kept_rows, changed

    def _run_post_commit_compression_locked(self, *, now_iso: str, exclude_ids: list[str] | None = None) -> dict[str, Any]:
        return self._compress_memory_snapshot_if_needed(now_iso=now_iso, exclude_ids=exclude_ids)

    def _queued_consolidation_request(self) -> MemoryQueueRequest | None:
        for row in self._read_queue_requests():
            if str(row.op or "").strip().lower() == "consolidate":
                return row
        return None

    def _consolidation_candidate_rows(self) -> list[dict[str, Any]]:
        """Rows the machine may retire: only rows the compression lane already downgraded.

        A memory leaves the resident block only after the machine has first judged it
        worth downgrading to its summary line. That ordering is the whole ladder - compress,
        then consolidate, then park - and it makes the survival sort mean something: the
        rows handed to the consolidator are the ones the model has stopped using twice over.
        Already-retired rows are skipped, and `from_user` rows are eligible on the same
        terms as any other: retirement moves the text into a category note and never
        deletes the row, so a user-stated fact stays readable and editable.
        """
        return [
            row
            for row in self._memory_repo.compression_candidates()
            if bool(row.get("is_compressed")) and not str(row.get("consolidated_into") or "").strip()
        ]

    def _build_consolidation_payload(
        self,
        *,
        trigger: int,
        target: int,
        exclude_ids: list[str] | None = None,
    ) -> tuple[str, list[str]]:
        resident = self._resident_memory_chars()
        # How much room this batch has to free. The consolidator is still a capacity move:
        # it receives the least-used compressed rows only until their rendered length covers
        # that room. The 80-item cap is an output-budget limit for one model call, not the
        # batch target; a pass continues in slices only when one slice cannot free enough.
        need = max(resident - target, 1)
        excluded = {
            str(item or "").strip()
            for item in list(exclude_ids or [])
            if str(item or "").strip()
        }
        picked: list[str] = []
        blocks: list[str] = []
        taken = 0
        for row in self._consolidation_candidate_rows():
            if len(picked) >= _CONSOLIDATION_SLICE_SIZE:
                break
            memory_id = str(row.get("memory_id") or "").strip()
            body = str(row.get("memory_body") or "").strip()
            if not memory_id or not body or memory_id in excluded:
                continue
            note_ref = str(row.get("note_ref") or "").strip()
            picked.append(memory_id)
            # Price the room by what the row occupies now: a downgraded row only prints its
            # summary line, so pricing by `memory_body` would claim room the block never frees.
            taken += self._row_rendered_chars(row)
            head = f"{len(blocks) + 1}) [memory_id={memory_id}]"
            if note_ref:
                head += f" (note: {note_ref})"
            blocks.append(f"{head} {body}")
            if taken >= need:
                break
        if not picked:
            return "", []
        payload = (
            f"长期记忆到达归并线：常驻 {resident} 字，触发线 {trigger} 字，目标 {target} 字。\n"
            f"本批需要释放约 {need} 字；按存活序取最前面的 {len(picked)} 条，单批最多 {_CONSOLIDATION_SLICE_SIZE} 条。\n"
            "下面每条退场后都要留下一个能把它找回来的关键词。\n\n"
            "## 待归并记忆\n" + "\n\n".join(blocks) + "\n"
        )
        return payload, picked

    def _row_rendered_chars(self, row: dict[str, Any], *, as_compressed: bool | None = None) -> int:
        """What this row costs the resident block right now, measured with the mirror's own ruler.

        Compression only swaps which column the renderer prints, so the sacrifice a row can
        make is exactly the difference between those two renderings - never a row count and
        never the raw column length. `as_compressed` previews the other rendering.
        """
        probe = dict(row)
        if as_compressed is not None:
            probe["is_compressed"] = 1 if as_compressed else 0
        return len(self._document_text_from_sqlite_rows([probe]))

    def _compression_pool_rows(
        self,
        *,
        exclude_ids: list[str] | None = None,
        share_num: int = COMPRESSIBLE_SACRIFICE_SHARE_NUM,
        share_den: int = COMPRESSIBLE_SACRIFICE_SHARE_DEN,
    ) -> list[tuple[dict[str, Any], int]]:
        """Rows the machine may downgrade, in survival order, capped at a share of the bytes.

        Two structural facts shape this:

        - The budget's denominator is the rendered bytes of rows that *can* shrink
          (`gain > 0`), not the whole resident block. Rows already at their minimal form
          hold bytes nobody can sacrifice, so counting them would let the guard spend the
          whole budget on rows it never marks and leave a token pool.
        - A row that gains nothing (`gain == 0`) is still marked when the walk passes it.
          Marking costs zero bytes and consolidation only accepts downgraded rows, so
          skipping them would strand those memories in the resident block forever.
          `gain < 0` (a minimal line longer than the body) is never marked: downgrading it
          would *grow* the block and the loop that stops at `target` would never stop.
        """
        excluded = {str(item or "").strip() for item in list(exclude_ids or []) if str(item or "").strip()}
        scored: list[tuple[dict[str, Any], int, int]] = []
        for row in self._memory_repo.compression_candidates():
            if str(row.get("consolidated_into") or "").strip() or bool(row.get("is_compressed")):
                continue
            memory_id = str(row.get("memory_id") or "").strip()
            if not memory_id or memory_id in excluded:
                continue
            rendered = self._row_rendered_chars(row)
            gain = rendered - self._row_rendered_chars(row, as_compressed=True)
            if gain < 0:
                continue
            scored.append((row, gain, rendered))
        budget = sum(rendered for _, gain, rendered in scored if gain > 0) * max(int(share_num), 0) // max(int(share_den), 1)
        pool: list[tuple[dict[str, Any], int]] = []
        consumed = 0
        for row, gain, rendered in scored:
            if gain == 0:
                pool.append((row, 0))
                continue
            # The first shrinking row is always taken: a rounded-down budget on a small
            # library would otherwise leave the machine with no move at all.
            if consumed and consumed + rendered > budget:
                break
            consumed += rendered
            pool.append((row, gain))
        return pool

    def _compress_pool_to_target(
        self,
        *,
        now_iso: str,
        target: int,
        exclude_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Downgrade rows until the block is at target or the pool runs out. Never deletes."""
        compressed: list[dict[str, Any]] = []
        for row, gain in self._compression_pool_rows(exclude_ids=exclude_ids):
            if self._resident_memory_chars() <= target:
                break
            memory_id = str(row.get("memory_id") or "").strip()
            if not memory_id or not self._memory_repo.mark_compressed(memory_id):
                continue
            # Both renderings travel with the ledger entry: the operator reads a downgrade
            # as a before/after of the same row, and the summary column is the only place
            # the block still prints.
            compressed.append(
                {
                    "memory_id": memory_id,
                    "freed_chars": max(int(gain), 0),
                    "content": str(row.get("minimal_memory") or "").strip(),
                    "original_content": str(row.get("memory_body") or "").strip(),
                }
            )
            self._rebuild_memory_snapshot_from_sqlite(now_iso=now_iso)
        return compressed

    def _compress_memory_snapshot_if_needed(
        self,
        *,
        now_iso: str | None = None,
        exclude_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Over the trigger line: compress first, consolidate only if compressing ran out.

        Nothing is ever deleted here. The delete lane used to retire 18 memories in one
        machine pass with the model never knowing. `deleted_by_compression_ids` stays in the
        result shape (and stays empty) because the ledger and the admin surface read it.
        `exclude_ids` carries the rows this very commit wrote: downgrading them on the pass
        that follows the write would hide the full body before any reader ever saw it.
        """
        effective_now = str(now_iso or self._now_iso()).strip()
        trigger = _compress_trigger_chars(self.config.document)
        target = _compress_target_chars(self.config.document)
        result: dict[str, Any] = {
            "compression_triggered": False,
            "compressed_memory_ids": [],
            "compressed_details": [],
            "deleted_by_compression_ids": [],
            "consolidation_requested": False,
            "consolidation_memory_ids": [],
            "consolidation_reason": "",
            "capacity_action": "",
        }
        if self._resident_memory_chars() <= trigger:
            return result

        # The ladder is compress -> consolidate -> park. Compression is a machine move: it
        # costs no model round, keeps every word of the body in the store, and leaves the
        # memory in the resident block where the model still reads it. Consolidation asks a
        # model to rewrite several memories into a category note and takes them out of sight,
        # so it only runs once compression has no room left to give.
        compressed = self._compress_pool_to_target(now_iso=effective_now, target=target, exclude_ids=exclude_ids)
        if compressed:
            result["compression_triggered"] = True
            result["compressed_memory_ids"] = [str(item.get("memory_id") or "") for item in compressed]
            result["compressed_details"] = compressed
            result["capacity_action"] = "compressed"
        # The rung below is judged against `target`, not the trigger that started the ladder:
        # a block sitting between the two means compression has already given everything it
        # can, and `compress_target_chars` would otherwise take part in no decision at all -
        # every later commit would re-enter here, find an empty pool, and call it done.
        if self._resident_memory_chars() <= target:
            return result
        inserted, reason, memory_ids = self._queue_consolidation_at_head(
            now_iso=effective_now,
            trigger=trigger,
            target=target,
        )
        result["consolidation_reason"] = reason
        result["consolidation_memory_ids"] = memory_ids
        if inserted:
            result["consolidation_requested"] = True
            result["consolidation_reason"] = "after_compression" if compressed else "queued"
            result["capacity_action"] = "consolidation_queued"
        return result

    def _consolidation_state_path(self) -> Path:
        return self.memory_file.parent / "consolidation_state.json"

    def _read_consolidation_state(self) -> dict[str, Any]:
        """Pass-local exclusion plus the cooldown that follows a completed full pass.

        `excluded_ids` is not a cross-round deny list: it only keeps rows the model just
        declined from being re-offered inside the same pass, and it is cleared when the
        pass ends. The cooldown says "every candidate was already judged"; it lifts when
        the resident block grows past `growth_delta_chars` or `cooldown_seconds` elapses,
        so a row that was skipped last time is considered again.
        """
        default: dict[str, Any] = {
            "pass_id": "",
            "started_at": "",
            "excluded_ids": [],
            "last_full_pass_at": "",
            "resident_chars_at_pass": 0,
            "cooldown_seconds": 86400,
            "growth_delta_chars": 2000,
        }
        try:
            payload = json.loads(
                self._consolidation_state_path().read_text(encoding="utf-8") or "{}"
            )
        except (OSError, ValueError):
            return default
        if not isinstance(payload, dict):
            return default
        state = dict(default)
        for key in ("pass_id", "started_at", "last_full_pass_at"):
            state[key] = str(payload.get(key) or "").strip()
        state["excluded_ids"] = sorted(
            {
                str(item or "").strip()
                for item in list(payload.get("excluded_ids") or [])
                if str(item or "").strip()
            }
        )
        for key in ("resident_chars_at_pass", "cooldown_seconds", "growth_delta_chars"):
            try:
                state[key] = max(int(payload.get(key, default[key]) or 0), 0)
            except (TypeError, ValueError):
                pass
        return state

    def _write_consolidation_state(self, state: dict[str, Any]) -> None:
        path = self._consolidation_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write_text(
            path,
            json.dumps(dict(state or {}), ensure_ascii=False, indent=2) + "\n",
        )

    def _consolidation_cooldown_active(self, *, now_iso: str) -> bool:
        state = self._read_consolidation_state()
        last = self._parse_optional_iso(state.get("last_full_pass_at"))
        now = self._parse_optional_iso(now_iso)
        if last is None or now is None:
            return False
        cooldown = int(state.get("cooldown_seconds") or 0)
        if cooldown <= 0:
            return False
        growth = int(state.get("growth_delta_chars") or 0)
        baseline = int(state.get("resident_chars_at_pass") or 0)
        if self._resident_memory_chars() >= baseline + growth:
            return False
        return (now - last).total_seconds() < cooldown

    def _finish_consolidation_pass(self, *, now_iso: str) -> None:
        state = self._read_consolidation_state()
        state.update(
            {
                "pass_id": "",
                "started_at": "",
                "excluded_ids": [],
                "last_full_pass_at": now_iso,
                "resident_chars_at_pass": self._resident_memory_chars(),
            }
        )
        self._write_consolidation_state(state)

    def _queue_consolidation_at_head(
        self,
        *,
        now_iso: str,
        trigger: int,
        target: int,
    ) -> tuple[bool, str, list[str]]:
        """Put one consolidation slice in front of the requests whose memories it retires.

        Every caller respects the cooldown: a pass that already judged every candidate will
        not produce room by asking the same model again, and capacity replay needs the same
        answer as the post-commit trigger - if nothing can be retired, the write parks for an
        operator instead of spinning the same consolidation.
        """
        if self._consolidation_cooldown_active(now_iso=now_iso):
            return False, "cooldown", []
        if self._queued_consolidation_request() is not None:
            return False, "already_queued", []
        state = self._read_consolidation_state()
        payload, memory_ids = self._build_consolidation_payload(
            trigger=trigger,
            target=target,
            exclude_ids=list(state.get("excluded_ids") or []),
        )
        if not memory_ids:
            # Nothing eligible is left in this pass: either the compress lane has not
            # produced candidates yet, or every remaining row was already declined.
            return False, "no_compressed_candidates", []
        self._insert_queue_request_at_head(
            MemoryQueueRequest(
                op="consolidate",
                decision_source="self",
                payload_text=payload,
                created_at=now_iso,
                request_id=self._request_id("consolidate"),
                trigger_source="compression_trigger",
                consolidation_memory_ids=list(memory_ids),
            )
        )
        if not state.get("pass_id"):
            state["pass_id"] = uuid.uuid4().hex
            state["started_at"] = now_iso
            self._write_consolidation_state(state)
        return True, "queued", memory_ids

    def _maybe_queue_next_consolidation(self, *, now_iso: str) -> dict[str, Any]:
        """Queue the next slice of a full pass, or close the pass.

        Closing is what arms the cooldown: every candidate has been judged, so asking the
        model again without new candidates would only re-spend the same tokens.
        """
        trigger = _compress_trigger_chars(self.config.document)
        target = _compress_target_chars(self.config.document)
        if self._resident_memory_chars() <= target:
            self._finish_consolidation_pass(now_iso=now_iso)
            return {"queued": False, "reason": "at_target", "memory_ids": []}
        if self._consolidation_cooldown_active(now_iso=now_iso):
            return {"queued": False, "reason": "cooldown", "memory_ids": []}
        inserted, reason, memory_ids = self._queue_consolidation_at_head(
            now_iso=now_iso,
            trigger=trigger,
            target=target,
        )
        if not inserted and reason == "no_compressed_candidates":
            self._finish_consolidation_pass(now_iso=now_iso)
        return {"queued": inserted, "reason": reason, "memory_ids": list(memory_ids)}

    def _settle_consolidation_noop(self, *, batch: MemoryBatch, now_iso: str) -> None:
        """Record the declined slice, then offer the rest of the pass to the model."""
        state = self._read_consolidation_state()
        excluded = list(state.get("excluded_ids") or [])
        for item in list(batch.items):
            for memory_id in list(getattr(item, "consolidation_memory_ids", []) or []):
                normalized = str(memory_id or "").strip()
                if normalized and normalized not in excluded:
                    excluded.append(normalized)
        state["excluded_ids"] = excluded
        if not state.get("pass_id"):
            state["pass_id"] = uuid.uuid4().hex
            state["started_at"] = now_iso
        self._write_consolidation_state(state)
        self._maybe_queue_next_consolidation(now_iso=now_iso)

    def _referenced_note_refs(self) -> list[str]:
        """Note names any column still mentions - the set the orphan sweep must never delete.

        Ownership alone would be narrower: a legacy name that exists in both trees is
        still named by `consolidated_into`, and deleting the file under `memory/notes/`
        over that pointer is unrecoverable.
        """
        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return []
        return repo.referenced_note_refs()

    def _owned_note_refs(self) -> list[str]:
        """Ordinary note names the store owns (`note_ref`), retired rows included.

        Ownership is a column and nothing else: the projection shows derived handles and a
        compressed row renders only its minimal line, so reading it out of rendered text
        would both miss live notes and hand back tokens that are not file names. The
        category axis stays out of this list on purpose - those refs live under
        `memory/index/`, and a missing one is `broken_category_links`, never a missing note
        file. Inspection paths read the same columns: a store-less manager would call every
        owned note an orphan.
        """
        repo = getattr(self, "_memory_repo", None)
        if repo is None:
            return []
        return repo.owned_note_refs()

    def _note_write_path(self, ref: str) -> Path:
        """Where a whole-file note write lands.

        An existing category note is rewritten in place under `memory/index`; everything
        else is an ordinary note. The ordinary lane may fix a stale category description,
        but it cannot invent a category - that is the consolidator's job.
        """
        if self._is_persona_note_ref(ref):
            return self.notes_dir / note_file_name(PERSONA_NOTE_REF)
        name = note_file_name(ref)
        indexed = self.index_dir / name
        if indexed.exists():
            return indexed
        return self.notes_dir / name

    def _note_edit_target(self, ref: str) -> Path:
        """Edits land on whichever directory actually holds the note."""
        if self._is_persona_note_ref(ref):
            return self.notes_dir / note_file_name(PERSONA_NOTE_REF)
        name = note_file_name(ref)
        for candidate in (self.notes_dir / name, self.index_dir / name):
            if candidate.exists():
                return candidate
        return self.notes_dir / name

    def _apply_note_edits_locked(
        self,
        note_edits: dict[str, list[dict[str, str]]] | None,
        *,
        directory: Path | None = None,
        now_iso: str,
    ) -> list[dict[str, Any]]:
        """Apply incremental note edits after whole-file writes, one op at a time.

        A miss does not fail the batch. The measured cost of the old whole-file-only
        path is on the output side and on fidelity: growing one line meant resubmitting
        the entire note (largest here: 2964 chars), and any paragraph the agent did not
        re-read could disappear with nothing in the ledger to show it.
        """
        results: list[dict[str, Any]] = []
        for ref, ops in sorted(dict(note_edits or {}).items()):
            path = (
                directory / note_file_name(ref)
                if directory is not None
                else self._note_edit_target(ref)
            )
            if not path.exists():
                for op_index, _op in enumerate(list(ops or [])):
                    results.append(
                        {
                            "note_ref": ref,
                            "op_index": op_index,
                            "applied": False,
                            "error": f"note not found: {ref}",
                            "old_text": str(_op.get("old_text") or ""),
                            "anchor": str(_op.get("anchor") or ""),
                            "new_text": str(_op.get("new_text") or ""),
                        }
                    )
                continue
            body = path.read_text(encoding="utf-8")
            updated, edit_results = _apply_note_edit_ops_to_body(body, ref=ref, ops=list(ops or []))
            results.extend(edit_results)
            if updated != body:
                self._write_note_text(path, self._normalize_note_text(updated), now_iso=now_iso)
        return results

    def _apply_note_section_updates_locked(
        self,
        validated: _MemoryValidatedWrite,
        *,
        now_iso: str,
    ) -> None:
        results: list[dict[str, Any]] = []
        ordered = sorted(
            list(validated.note_section_updates or []),
            key=lambda item: 1 if str(item.get("status") or "") == "active" else 0,
        )
        for update in ordered:
            self._memory_repo.upsert_note_section(
                note_key=str(update.get("note_key") or ""),
                section_id=str(update.get("section_id") or ""),
                section_key=str(update.get("section_key") or ""),
                heading_path=str(update.get("heading_path") or ""),
                anchor=str(update.get("anchor") or ""),
                ordinal=int(update.get("ordinal") or 0),
                scope_key=str(update.get("scope_key") or ""),
                status=str(update.get("status") or "unknown"),
                superseded_by=str(update.get("superseded_by") or ""),
                decision_at=str(update.get("decision_at") or now_iso),
                evidence=str(update.get("evidence") or ""),
                content_sha256=str(update.get("content_sha256") or ""),
            )
            results.append(dict(update))
        validated.note_section_results = results

    def _cleanup_orphan_notes_locked(
        self,
        *,
        exempt_refs: set[str] | None = None,
        prior_owner_by_ref: dict[str, str] | None = None,
        surviving_owner_ids: set[str] | None = None,
    ) -> list[dict[str, str]]:
        """Decide the fate of note files ownership no longer claims; return the records.

        A file leaves `memory/notes/` only for `memory_deleted`: the model explicitly
        deleted the row that owned the note, so the experience is retired and the file
        has to follow it out of the readable namespace (the read paths glob this
        directory, so anything left behind stays reachable by name). A rewrite that
        moved the row's ref elsewhere (`ref_dropped`) and a file no row ever owned
        (`unreferenced`) stay on disk - they remain readable and claimable by a later
        batch, and a note that the same commit just wrote must never be removed by that
        commit (the story-series benchmarks note was once reaped seconds after its own
        batch wrote it). `exempt_refs` carries the refs this commit wrote; those are
        never swept. Without commit context every orphan classifies as `unreferenced`,
        so a bare call removes nothing and only reports.

        The removal is reported to the caller so it reaches the terminal ledger: an
        unrecoverable file deletion that leaves no trace cannot be triaged later. Kept
        orphans are reported too, so the next batch can be told which files lost their
        owner instead of silently drifting outside the block.
        """
        active_refs = set(self._referenced_note_refs())
        # The persona note is owned by the reserved name, not by a memory row; without
        # this it would be reaped on the first commit after it is written.
        active_refs.add(PERSONA_NOTE_REF)
        exempt = {str(ref or "").strip() for ref in (exempt_refs or set())} - {""}
        owners = dict(prior_owner_by_ref or {})
        surviving = set(surviving_owner_ids or ())
        records: list[dict[str, str]] = []
        for path in self.notes_dir.glob("*.md"):
            ref = path.stem
            if ref in active_refs:
                continue
            owner = owners.get(ref, "")
            if not owner:
                reason = "unreferenced"
            elif owner not in surviving:
                reason = "memory_deleted"
            else:
                reason = "ref_dropped"
            record = {"note_ref": ref, "reason": reason, "removed": "false"}
            if reason != "memory_deleted" or ref in exempt:
                records.append(record)
                continue
            try:
                path.unlink()
            except OSError:
                continue
            self._memory_repo.delete_note_meta(ref, "ordinary")
            self._memory_repo.delete_note_sections(f"ordinary:{ref}")
            record["removed"] = "true"
            records.append(record)
        return records

    @staticmethod
    def _legacy_note_refs_from_text(document_text: str) -> list[str]:
        """Inbound-text only: a hand-written legacy document has no column to read."""
        return sorted({match.group("ref") for match in _NOTE_REF_RE.finditer(str(document_text or ""))})

    def _read_review_state(self) -> dict[str, Any]:
        default_state = {"sessions": {}}
        if not self.review_state_file.exists():
            return default_state
        with self._io_lock:
            try:
                payload = json.loads(self.review_state_file.read_text(encoding="utf-8") or "{}")
            except Exception:
                return default_state
        if not isinstance(payload, dict):
            return default_state
        sessions = payload.get("sessions")
        if not isinstance(sessions, dict):
            return default_state
        normalized_sessions: dict[str, Any] = {}
        for raw_session_key, raw_state in sessions.items():
            session_key = str(raw_session_key or "").strip()
            if not session_key or not isinstance(raw_state, dict):
                continue
            pending_turns = [
                dict(item)
                for item in list(raw_state.get("pending_turns") or [])
                if isinstance(item, dict)
            ]
            reported_tool_keys: list[str] = []
            seen_reported_tool_keys: set[str] = set()
            for raw_reported_key in list(raw_state.get("reported_tool_keys") or []):
                normalized_reported_key = str(raw_reported_key or "").strip()
                if not normalized_reported_key or normalized_reported_key in seen_reported_tool_keys:
                    continue
                seen_reported_tool_keys.add(normalized_reported_key)
                reported_tool_keys.append(normalized_reported_key)
            reported_tool_keys = reported_tool_keys[-_REVIEW_REPORTED_TOOL_ID_CAP:]
            normalized_sessions[session_key] = {
                "pending_turns": pending_turns,
                "reported_tool_keys": reported_tool_keys,
            }
        return {"sessions": normalized_sessions}

    def _write_review_state(self, payload: dict[str, Any]) -> None:
        normalized = dict(payload or {})
        sessions = normalized.get("sessions")
        if not isinstance(sessions, dict):
            normalized["sessions"] = {}
        with self._io_lock:
            self._atomic_write_text(
                self.review_state_file,
                json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
            )

    def _review_window_turns(self) -> int:
        return max(int(getattr(self.config.queue, "review_interval_turns", 5) or 5), 1)

    @staticmethod
    def _review_turn_fingerprint(turn: dict[str, Any]) -> str:
        """缓冲轮次的身份：`turn_id` 可能为空，载荷本身才是稳定的一半。"""
        source = (
            f"{str(turn.get('turn_id') or '').strip()}\n"
            f"{str(turn.get('payload_text') or '').strip()}"
        )
        return hashlib.sha256(source.encode("utf-8")).hexdigest()[:32]

    def _merge_review_session_state(self, *, session_key: str, session_state: dict[str, Any]) -> None:
        """把一个会话的状态盖到最新副本上写回。

        整份按内存副本覆盖会把另一个会话抹掉：web 与 worker 两个进程都各自起记忆 tick
        （两边的 `run_due_batch_once` 都抢得到 lease 的时机不同），而 `_io_lock` 只在进程内互斥。
        """
        normalized_session = str(session_key or "").strip()
        if not normalized_session:
            return
        with self._io_lock:
            state = self._read_review_state()
            sessions = dict(state.get("sessions") or {})
            sessions[normalized_session] = session_state
            self._write_review_state({"sessions": sessions})

    def _clear_review_turns(self, *, session_key: str, flushed_fingerprints: set[str]) -> None:
        """只摘本次倒掉的轮次，游标与并发刚 append 的那一轮都原样留着。

        倒掉＝从缓冲里删掉，这是防重复扫的唯一落点：5 轮触发与按龄触发共用同一份缓冲，
        谁先把这几轮摘掉，另一个就再也看不到它们。
        """
        normalized_session = str(session_key or "").strip()
        if not normalized_session or not flushed_fingerprints:
            return
        with self._io_lock:
            state = self._read_review_state()
            sessions = dict(state.get("sessions") or {})
            session_state = dict(sessions.get(normalized_session) or {})
            pending = [
                dict(item)
                for item in list(session_state.get("pending_turns") or [])
                if isinstance(item, dict)
            ]
            session_state["pending_turns"] = [
                item
                for item in pending
                if MemoryManager._review_turn_fingerprint(item) not in flushed_fingerprints
            ]
            sessions[normalized_session] = session_state
            self._write_review_state({"sessions": sessions})

    def _pop_review_session_state(self, *, session_key: str) -> None:
        normalized_session = str(session_key or "").strip()
        if not normalized_session:
            return
        with self._io_lock:
            state = self._read_review_state()
            sessions = dict(state.get("sessions") or {})
            if normalized_session not in sessions:
                return
            sessions.pop(normalized_session, None)
            self._write_review_state({"sessions": sessions})

    def _stale_review_flush_candidates(self, *, now: datetime) -> list[tuple[float, str]]:
        """返回躺够阈值的会话（age 秒, session_key），按最老优先。"""
        state = self._read_review_state()
        aged: list[tuple[float, str]] = []
        for session_key, session_state in dict(state.get("sessions") or {}).items():
            newest: datetime | None = None
            turn_count = 0
            for item in list(session_state.get("pending_turns") or []):
                if not isinstance(item, dict):
                    continue
                turn_count += 1
                created = self._parse_optional_iso(str(item.get("created_at") or ""))
                if created is None:
                    continue
                if created.tzinfo is None:
                    created = created.replace(tzinfo=now.tzinfo)
                if newest is None or created > newest:
                    newest = created
            if not turn_count or newest is None:
                continue
            age_seconds = max(0.0, (now - newest).total_seconds())
            if age_seconds < _REVIEW_STALE_FLUSH_MAX_AGE_SECONDS:
                continue
            aged.append((age_seconds, str(session_key or "").strip()))
        aged.sort(key=lambda item: -item[0])
        return aged

    async def sweep_stale_review_windows(self, *, force: bool = False) -> dict[str, Any]:
        """按龄倒篮：攒不满轮次窗口的短会话也要送达 memory agent。

        自己抢记忆 worker lease，因此只有 worker 节拍会扫，且进程之间不会把同一个会话倒
        两次；会话侧的压缩冲刷 inline 调 `run_due_batch_once` 时不会被这里追加的批次顶到
        用户那一跳上。
        """
        if self._read_only_init:
            return {"ok": True, "status": "skipped", "reason": "read_only_manager"}
        monotonic = time.monotonic()
        if not force and monotonic - self._last_stale_review_sweep_at < _REVIEW_STALE_SWEEP_INTERVAL_SECONDS:
            return {"ok": True, "status": "skipped", "reason": "sweep_not_due"}
        worker_lease = self._try_acquire_memory_worker_lease()
        if worker_lease is None:
            return {"ok": True, "status": "skipped", "reason": "worker_lease_unavailable"}
        try:
            self._last_stale_review_sweep_at = monotonic
            candidates = self._stale_review_flush_candidates(now=datetime.now().astimezone())
            if not candidates:
                return {"ok": True, "status": "idle", "flushed_sessions": 0}
            flushed: list[dict[str, Any]] = []
            for _age_seconds, session_key in candidates[:_REVIEW_STALE_FLUSH_SESSIONS_PER_SWEEP]:
                result = await self.flush_review_window(
                    session_key=session_key,
                    trigger_source="stale_buffer",
                )
                if str(result.get("status") or "").strip() == "queued":
                    flushed.append(
                        {
                            "session_key": session_key,
                            "request_ids": list(result.get("request_ids") or []),
                            "split_parts": int(result.get("split_parts") or 0),
                        }
                    )
            if flushed:
                logger.info(
                    "复核窗口按龄冲刷：{} 个会话入队（候选 {} 个，阈值 {} 秒）",
                    len(flushed),
                    len(candidates),
                    _REVIEW_STALE_FLUSH_MAX_AGE_SECONDS,
                )
            return {"ok": True, "status": "flushed", "flushed_sessions": len(flushed), "detail": flushed}
        finally:
            _release_file_lock(worker_lease)

    @staticmethod
    def _memory_date_text(now_iso: str | None = None) -> str:
        value = datetime.fromisoformat(str(now_iso or MemoryManager._now_iso()).strip())
        return f"{value.year}/{value.month}/{value.day}"

    def _generate_memory_id(self, existing_ids: set[str]) -> str:
        alphabet = string.ascii_letters + string.digits
        for _ in range(2048):
            candidate = "".join(secrets.choice(alphabet) for _ in range(8))
            if candidate not in existing_ids:
                return candidate
        raise RuntimeError("unable to allocate unique memory id")

    @staticmethod
    def _normalize_memory_content_text(text: str, *, field: str = "memory content") -> str:
        normalized = str(text or "").strip()
        # The block prints `18| 261018:text`, so a model copying a line into `content` brings
        # the address and the date along. Both are system-owned: strip them instead of
        # rejecting, because a rejection costs another full read of the block.
        normalized = _RENDERED_LINE_NUMBER_RE.sub("", normalized).strip()
        normalized = _RENDERED_DATE_PREFIX_RE.sub("", normalized).strip()
        if not normalized:
            raise _MemoryAgentValidationError(f"{field} must not be empty")
        if "\n" in normalized or "\r" in normalized:
            raise _MemoryAgentValidationError(f"{field} must be one line")
        if _NOTE_REF_RE.search(normalized):
            # 关系不是正文的一部分：写进文本就没人读得到（列才是权威），还会在常驻行里留下
            # 像数据的魔法串。宁可当场打回，让模型改交 `note_ref` 字段。
            raise _MemoryAgentValidationError(
                "note ownership goes in the item's note_ref field; do not write ref: or 见noteid: into the memory text"
            )
        return normalized

    def _normalize_minimal_memory_text(self, text: str, *, summary_max_chars: int) -> str:
        normalized = self._normalize_memory_content_text(text, field="minimal_memory")
        if len(normalized) > max(int(summary_max_chars or 0), 1):
            raise _MemoryAgentValidationError(f"minimal_memory exceeds {summary_max_chars} chars")
        return normalized

    @staticmethod
    def _minimal_too_long_message(minimal_len: int, body_len: int) -> str:
        return (
            f"minimal_memory 有 {minimal_len} 字，正文只有 {body_len} 字；最小记忆不能比正文长。"
            "把细节放进 note，最小记忆只留“条件->要求关键词”"
        )

    @staticmethod
    def _allowed_review_flush_sources() -> set[str]:
        return {"token_compression", "session_boundary", "stale_buffer"}

    @staticmethod
    def _message_to_request_dict(message: Any) -> dict[str, Any]:
        if isinstance(message, dict):
            return dict(message)
        message_type = str(getattr(message, "type", "") or "").strip().lower()
        if message_type == "system":
            role = "system"
        elif message_type == "human":
            role = "user"
        elif message_type == "tool":
            role = "tool"
        else:
            role = "assistant"
        payload = {
            "role": role,
            "content": MemoryManager._response_text(message),
        }
        if role == "tool":
            name = str(getattr(message, "name", "") or "").strip()
            tool_call_id = str(getattr(message, "tool_call_id", "") or "").strip()
            if name:
                payload["name"] = name
            if tool_call_id:
                payload["tool_call_id"] = tool_call_id
        elif role == "assistant":
            tool_calls = MemoryManager._normalize_tool_calls(message)
            if tool_calls:
                payload["tool_calls"] = tool_calls
        return payload

    def _memory_window_guard(
        self,
        *,
        runtime_config: Any,
        model_chain: list[str],
        request_messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]] | None,
        usage_total: dict[str, int],
        request_artifacts: list[dict[str, Any]],
    ) -> None:
        """记忆车道不切块：估算请求超过容量就带真实原因失败，不逐轮撞同一个 400。

        容量只取 声明窗口 − 输出余量（与节点/会话车道同一个函数推导），**不**套
        它们那道"实测跨度 × 0.9"夹刀：记忆批次是 append-only 的多轮循环，下一轮必然
        把上一轮的 prompt、模型输出和工具结果一起重发，估算恒大于此前任何一轮的真实
        跨度，夹刀等于让每一批都死在第 2 轮。窗口声明虚高时由 provider 的回包判——
        那条路径仍按 `provider_error` 停车。超限即止，拒发按 `window_refusal` 停车，
        是确定性失败，不参与成功信号自动重排。
        """
        refs = [str(item or "").strip() for item in list(model_chain or []) if str(item or "").strip()]
        if not refs:
            return
        try:
            info = resolve_send_model_context_window_info(config=runtime_config, model_refs=refs)
            window = int(getattr(info, "context_window_tokens", 0) or 0)
        except Exception:
            return
        if window <= 0:
            return
        try:
            estimated = int(estimate_runtime_provider_request_preview_tokens(
                provider_request_body=None,
                request_messages=list(request_messages or []),
                tool_schemas=list(tool_schemas or []),
            ) or 0)
        except Exception:
            return
        capacity, _source = resolve_chunk_capacity(
            context_window_tokens=window,
            envelope_tokens=0,
        )
        if capacity > 0 and estimated <= capacity:
            return
        raise _MemoryProviderError(
            (
                "memory send exceeds model window: "
                f"估算={estimated} 容量={capacity} 窗口={window}"
            ),
            usage=dict(usage_total),
            request_artifacts=list(request_artifacts),
            discard_reason="window_refusal",
        )

    def _memory_request_messages(self, messages: list[Any]) -> list[dict[str, Any]]:
        return [self._message_to_request_dict(message) for message in list(messages or [])]

    @staticmethod
    def _extract_provider_request_metadata(response: Any) -> dict[str, Any]:
        metadata = getattr(response, "response_metadata", None)
        if not isinstance(metadata, dict):
            metadata = {}
        metadata = {
            **metadata,
            "provider_request_meta": getattr(response, "provider_request_meta", None)
            or metadata.get("provider_request_meta"),
            "provider_request_body": getattr(response, "provider_request_body", None)
            or metadata.get("provider_request_body"),
        }
        return {
            "provider_request_id": str(
                metadata.get("provider_request_id") or metadata.get("request_id") or ""
            ).strip(),
            "provider_request_meta": metadata.get("provider_request_meta"),
            "provider_request_body": metadata.get("provider_request_body"),
        }

    def _persist_memory_request_artifact(
        self,
        *,
        phase: str,
        batch_op: str,
        queue_request_ids: list[str],
        model_chain: list[str],
        request_messages: list[dict[str, Any]],
        response: Any,
        usage_delta: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        provider_metadata = self._extract_provider_request_metadata(response)
        if not (
            provider_metadata["provider_request_id"]
            or provider_metadata["provider_request_meta"] is not None
            or provider_metadata["provider_request_body"] is not None
        ):
            return None
        artifact_id = self._request_id("memory_request")
        artifact_path = self.request_artifacts_dir / f"{artifact_id}.json"
        round_usage = self._normalized_usage_dict(usage_delta)
        usage_counted = any(int(value or 0) > 0 for value in round_usage.values())
        payload = {
            "artifact_id": artifact_id,
            "created_at": self._now_iso(),
            "phase": str(phase or "").strip() or "memory",
            "batch_op": str(batch_op or "").strip() or "write",
            "queue_request_ids": [str(item or "").strip() for item in list(queue_request_ids or []) if str(item or "").strip()],
            "model_chain": [str(item or "").strip() for item in list(model_chain or []) if str(item or "").strip()],
            "request_messages": list(request_messages or []),
            # 终态工具调用（plan_staged / batch_confirmed）结束循环后没有下一请求把它带进
            # 历史，response 不落盘就永远看不到最终提交的参数与回执。response 已在手，逐发记下。
            "response": {
                "text": self._response_text(response),
                "tool_calls": [
                    {
                        "id": call.get("id"),
                        "name": str(call.get("name") or ""),
                        "arguments": call.get("args") or {},
                    }
                    for call in self._normalize_tool_calls(response)
                ],
            },
            "actual_request_diagnostics": build_actual_request_diagnostics(
                request_messages=request_messages,
                tool_schemas=None,
                pad_reasoning=deepseek_reasoning_pad_required(
                    self.config,
                    str((list(model_chain or []) or [""])[0] or "").strip(),
                ),
            ),
            "provider_request_id": provider_metadata["provider_request_id"],
            "provider_request_meta": provider_metadata["provider_request_meta"],
            "provider_request_body": provider_metadata["provider_request_body"],
            "usage": round_usage,
            "usage_counted": usage_counted,
        }
        self._atomic_write_text(artifact_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return {
            "artifact_id": artifact_id,
            "path": str(artifact_path.resolve()),
            "provider_request_id": provider_metadata["provider_request_id"],
            "usage_counted": usage_counted,
        }

    @staticmethod
    def _usage_counted_request_count(request_artifacts: list[dict[str, Any]]) -> int:
        """这一批把 token 交进 usage 账的请求数，与同一行的 `usage` 合计同源。

        逐发判据只有一条：工件自己记的 `usage_counted`（provider 回包里三项有任一非 0）。
        """
        return sum(1 for artifact in list(request_artifacts or []) if (artifact or {}).get("usage_counted"))

    @staticmethod
    def _provider_request_ids_from_artifacts(request_artifacts: list[dict[str, Any]]) -> list[str]:
        provider_request_ids: list[str] = []
        seen: set[str] = set()
        for artifact in list(request_artifacts or []):
            provider_request_id = str((artifact or {}).get("provider_request_id") or "").strip()
            if not provider_request_id or provider_request_id in seen:
                continue
            seen.add(provider_request_id)
            provider_request_ids.append(provider_request_id)
        return provider_request_ids

    @staticmethod
    def _request_artifact_paths(request_artifacts: list[dict[str, Any]]) -> list[str]:
        return [
            str((artifact or {}).get("path") or "").strip()
            for artifact in list(request_artifacts or [])
            if str((artifact or {}).get("path") or "").strip()
        ]

    @staticmethod
    def _precheck_batch_for_processing(batch: MemoryBatch) -> str:
        if not isinstance(batch, MemoryBatch) or not list(batch.items or []):
            return "empty_batch"
        for item in batch.items:
            if not str(item.payload_text or "").strip():
                return "empty_payload_text"
        return ""

    def _append_terminal_history(
        self,
        *,
        batch: MemoryBatch,
        status: str,
        op: str,
        processed_at: str,
        discard_reason: str = "",
        usage: dict[str, int] | None = None,
        model_chain: list[str] | None = None,
        attempted_model_chain: list[str] | None = None,
        attempt_count: int = 0,
        validated: _MemoryValidatedWrite | None = None,
        validated_writes: list[_MemoryValidatedWrite] | None = None,
        written_domains: list[dict[str, Any]] | None = None,
        dream_sweep: dict[str, Any] | None = None,
        provider_request_ids: list[str] | None = None,
        request_artifact_paths: list[str] | None = None,
        usage_counted_requests: int | None = None,
        error: str = "",
        fallback: str = "",
    ) -> dict[str, Any]:
        payload = {
            "batch_id": self._request_id(batch.op),
            "op": str(op or "").strip() or batch.op,
            "source_op": batch.op,
            "status": str(status or "").strip() or "applied",
            "processed_at": str(processed_at or "").strip() or self._now_iso(),
            "request_ids": [item.request_id for item in batch.items],
            "request_count": len(batch.items),
            "decision_sources": [item.decision_source for item in batch.items],
            # 与 request_ids 同下标对齐的出处，管理页「来源」按它把已处理批次指回会话/节点。
            "session_keys": [str(getattr(item, "session_key", "") or "").strip() for item in batch.items],
            "memory_domains": [
                str(getattr(item, "memory_domain", "") or "").strip().lower() for item in batch.items
            ],
            "domain_keys": [str(getattr(item, "domain_key", "") or "").strip() for item in batch.items],
            "payload_texts": [item.payload_text for item in batch.items],
            "usage": {
                "input_tokens": int((usage or {}).get("input_tokens", 0) or 0),
                "output_tokens": int((usage or {}).get("output_tokens", 0) or 0),
                "cache_read_tokens": int((usage or {}).get("cache_read_tokens", 0) or 0),
            },
            "model_chain": [str(item or "").strip() for item in list(model_chain or []) if str(item or "").strip()],
            # 这一批真实走过的 ref（末位=最后一次答话的那颗）。与上面的 model_chain（当时
            # 配置的整条角色链）分开存：只看配置链分不出是否降级、降级到了哪一位。
            "attempted_model_chain": [
                str(item or "").strip() for item in list(attempted_model_chain or []) if str(item or "").strip()
            ],
            "attempt_count": int(attempt_count or 0),
            "provider_request_ids": [str(item or "").strip() for item in list(provider_request_ids or []) if str(item or "").strip()],
            "request_artifact_paths": [str(item or "").strip() for item in list(request_artifact_paths or []) if str(item or "").strip()],
            # 与上面的 usage 合计同源：只数 provider 回包里真给了 token 的那几发。
            "usage_counted_requests": int(usage_counted_requests or 0),
        }
        if written_domains:
            # 多域写入：这一批真正落到哪些域由记忆 agent 决定，台账按实际落写的域记，
            # 而不是按请求当初排进的那个队列记。
            payload["memory_domains"] = [str(item.get("domain") or "") for item in written_domains]
            payload["domain_keys"] = [str(item.get("domain_key") or "") for item in written_domains]
            payload["written_domains"] = [dict(item) for item in written_domains]
        # 处理时长：在飞请求有 processing_started_at；未处理就取消的请求退到 created_at，
        # 读面据此显示"处理时长"而不是把结束时点当开始时间。
        started_at = ""
        for item in batch.items:
            started_at = (
                str(getattr(item, "processing_started_at", "") or "").strip()
                or str(item.created_at or "").strip()
            )
            if started_at:
                break
        if started_at:
            payload["started_at"] = started_at
            start_dt = self._parse_optional_iso(started_at)
            end_dt = self._parse_optional_iso(payload["processed_at"])
            if start_dt is not None and end_dt is not None:
                payload["processing_duration_ms"] = max(int((end_dt - start_dt).total_seconds() * 1000), 0)
        payload.update(self._dream_metadata_from_batch(batch))
        # 按龄冲刷与轮次窗口/压缩冲刷共用同一条入队出口，没有这个字段就数不出"靠龄倒了几次"。
        trigger_sources = sorted(
            {str(item.trigger_source or "").strip() for item in batch.items if str(item.trigger_source or "").strip()}
        )
        if trigger_sources:
            payload["trigger_sources"] = trigger_sources
        node_ids = [str(getattr(item, "node_id", "") or "").strip() for item in batch.items]
        if any(node_ids):
            payload["node_ids"] = node_ids
            payload["task_ids"] = [str(getattr(item, "task_id", "") or "").strip() for item in batch.items]
        normalized_discard_reason = str(discard_reason or "").strip()
        if normalized_discard_reason:
            payload["discard_reason"] = normalized_discard_reason
        normalized_error = str(error or "").strip()
        if normalized_error:
            payload["error"] = normalized_error
        normalized_fallback = str(fallback or "").strip()
        if normalized_fallback:
            payload["fallback"] = normalized_fallback
        if isinstance(dream_sweep, dict):
            plan_path = str(dream_sweep.get("plan_path") or "").strip()
            if plan_path:
                payload["dream_plan_path"] = plan_path
            summary = dream_sweep.get("summary")
            if isinstance(summary, dict):
                payload["dream_plan_summary"] = dict(summary)
            group_results = dream_sweep.get("group_results")
            if isinstance(group_results, list):
                payload["dream_group_results"] = list(group_results)
            plan = dream_sweep.get("plan")
            if isinstance(plan, dict) and isinstance(plan.get("drift"), dict):
                payload["dream_plan_drift"] = dict(plan["drift"])
        writes = list(validated_writes or [])
        if validated is not None and not writes:
            writes = [validated]
        if writes:
            payload["memory_chars_after"] = self._resident_memory_chars()
            payload["note_refs_written"] = sorted(
                {
                    str(ref or "").strip()
                    for item in writes
                    for ref in list(item.note_refs_written or [])
                    if str(ref or "").strip()
                }
            )
            payload["document_preview"] = self._document_preview(self.snapshot_text())
            change_previews = [self._build_change_preview(item) for item in writes]
            change_preview = "\n\n".join(text for text in change_previews if text)
            if change_preview:
                payload["change_preview"] = change_preview
            structured_changes = [
                change
                for item in writes
                for change in self._build_structured_changes(item)
            ]
            if structured_changes:
                payload["changes"] = structured_changes
            payload["inspired_memory_ids"] = sorted(
                {
                    str(memory_id or "").strip()
                    for item in writes
                    for memory_id in list(item.inspired_memory_ids or [])
                    if str(memory_id or "").strip()
                }
            )
            payload["compression_triggered"] = any(bool(item.compression_triggered) for item in writes)
            payload["compressed_memory_ids"] = sorted(
                {
                    str(memory_id or "").strip()
                    for item in writes
                    for memory_id in list(item.compressed_memory_ids or [])
                    if str(memory_id or "").strip()
                }
            )
            payload["deleted_by_compression_ids"] = sorted(
                {
                    str(memory_id or "").strip()
                    for item in writes
                    for memory_id in list(item.deleted_by_compression_ids or [])
                    if str(memory_id or "").strip()
                }
            )
            capacity_actions = [str(item.capacity_action or "").strip() for item in writes if str(item.capacity_action or "").strip()]
            if capacity_actions:
                payload["capacity_action"] = capacity_actions[-1]
                payload["capacity_chars_after"] = self._resident_memory_chars()
            consolidation_reasons = sorted(
                {
                    str(item.consolidation_reason or "").strip()
                    for item in writes
                    if str(item.consolidation_reason or "").strip()
                }
            )
            if any(item.consolidation_requested for item in writes) or consolidation_reasons:
                payload["consolidation_requested"] = any(bool(item.consolidation_requested) for item in writes)
                if consolidation_reasons:
                    payload["consolidation_reason"] = "; ".join(consolidation_reasons)
            write_modes = sorted({str(item.write_mode or "").strip().lower() for item in writes if str(item.write_mode or "").strip()})
            if write_modes:
                payload["write_mode"] = write_modes[0] if len(write_modes) == 1 else "mixed"
            normalized_noop_reason = next(
                (str(item.noop_reason or "").strip() for item in writes if str(item.noop_reason or "").strip()),
                "",
            )
            if normalized_noop_reason:
                payload["noop_reason"] = normalized_noop_reason
            normalized_already_satisfied = next(
                (str(item.already_satisfied or "").strip() for item in writes if str(item.already_satisfied or "").strip()),
                "",
            )
            if normalized_already_satisfied:
                payload["already_satisfied"] = normalized_already_satisfied
        self._append_ops_payload(payload)
        return payload

    @staticmethod
    def _review_turn_tool_record_key(tool: dict[str, Any]) -> str:
        tool_call_id = str(tool.get("tool_call_id") or "").strip()
        if tool_call_id:
            return tool_call_id
        fingerprint_source = json.dumps(
            {
                "tool_name": str(tool.get("tool_name") or "").strip(),
                "arguments_text": str(tool.get("arguments_text") or "").strip(),
                "output_head": str(tool.get("output_text") or "").strip()[:64],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return f"fingerprint:{hashlib.sha256(fingerprint_source.encode('utf-8')).hexdigest()[:24]}"

    @staticmethod
    def _collect_turn_tool_records(turns: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for turn in list(turns or []):
            if not isinstance(turn, dict):
                continue
            mid_text = str(turn.get("text") or "").strip()
            for tool in list(turn.get("tools") or []):
                if not isinstance(tool, dict):
                    continue
                tool_name = str(tool.get("tool_name") or "").strip()
                if not tool_name:
                    continue
                status = str(tool.get("status") or "").strip().lower()
                records.append(
                    {
                        "key": MemoryManager._review_turn_tool_record_key(tool),
                        "tool_name": tool_name,
                        "status": status or "unknown",
                        "mid_text": mid_text,
                        "arguments_path": str(tool.get("arguments_path") or "").strip(),
                        "tool_purpose": str(tool.get("tool_purpose") or "").strip(),
                        "arguments_text": str(tool.get("arguments_text") or "").strip(),
                        "output_text": str(tool.get("output_text") or "").strip(),
                    }
                )
        return records

    @staticmethod
    def _compact_review_tool_output(tool_name: str, output_text: str) -> str:
        """回执 JSON 信封的去重与压缩：只删空值、镜像字段和重复路径，不动内容正文。"""

        if tool_name not in _REVIEW_COMPACT_OUTPUT_TOOLS:
            return output_text
        try:
            payload = json.loads(output_text)
        except Exception:
            return output_text
        if not isinstance(payload, dict):
            return output_text
        data = dict(payload)
        if tool_name == "content_open":
            ref = data.get("ref")
            if ref:
                for key in ("requested_ref", "resolved_ref", "input_ref"):
                    if data.get(key) == ref:
                        data.pop(key, None)
            if data.get("resolved_ref") == data.get("requested_ref"):
                data.pop("resolved_ref", None)
            if data.get("input_path") and data.get("input_path") == data.get("requested_path"):
                data.pop("input_path", None)
            image_target = data.get("runtime_image_target")
            if isinstance(image_target, dict):
                image_target = dict(image_target)
                if image_target.get("mime_type") == data.get("mime_type"):
                    image_target.pop("mime_type", None)
                if image_target.get("source_ref") in {data.get("requested_ref"), data.get("resolved_ref"), ref}:
                    image_target.pop("source_ref", None)
                if image_target.get("path") in {data.get("requested_path"), data.get("input_path")}:
                    image_target.pop("path", None)
                if image_target:
                    data["runtime_image_target"] = image_target
                else:
                    data.pop("runtime_image_target", None)
        elif tool_name == "exec":
            ref = data.get("ref")
            if ref and data.get("resolved_ref") == ref:
                data.pop("resolved_ref", None)
            if data.get("wrapper_ref") == "":
                data.pop("wrapper_ref", None)
            if data.get("tail_preview") == "":
                data.pop("tail_preview", None)
            for key in ("stdout_truncated", "stderr_truncated", "output_truncated"):
                if data.get(key) is False:
                    data.pop(key, None)
            for key in ("stdout_captured_bytes", "stderr_captured_bytes"):
                if data.get(key) == 0:
                    data.pop(key, None)
        elif tool_name == "send_message":
            if data.get("legal_targets_truncated") is False:
                data.pop("legal_targets_truncated", None)
            if data.get("legal_targets") == []:
                data.pop("legal_targets", None)
            results = []
            for item in list(data.get("results") or []):
                if not isinstance(item, dict):
                    results.append(item)
                    continue
                entry = dict(item)
                if entry.get("reason") == "":
                    entry.pop("reason", None)
                if entry.get("chain_id") == entry.get("message_id"):
                    entry.pop("chain_id", None)
                if entry.get("resolved_node_id") == entry.get("target"):
                    entry.pop("resolved_node_id", None)
                entry.pop("worker_command_id", None)
                for key in list(entry):
                    if entry[key] in ("", [], {}, None):
                        entry.pop(key, None)
                results.append(entry)
            if isinstance(data.get("results"), list):
                data["results"] = results
        for key in list(data):
            if data[key] in ("", [], {}, None):
                data.pop(key, None)
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _review_single_line(value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
        return MemoryManager._review_guard_markers(text)

    @staticmethod
    def _review_guard_markers(text: str) -> str:
        value = str(text or "")
        if not value:
            return ""
        lines = value.split("\n")
        for index, line in enumerate(lines):
            if any(line.startswith(prefix) for prefix in _REVIEW_RESERVED_LINE_PREFIXES):
                lines[index] = "\\" + line
        return "\n".join(lines)

    @staticmethod
    def _review_tool_record_block(record: dict[str, Any]) -> str:
        lines: list[str] = []
        for key in ("tool_name", "status", "mid_text", "arguments_path", "tool_purpose"):
            value = MemoryManager._review_single_line(record.get(key))
            if value:
                lines.append(f"{key}: {value}")
        for key in ("arguments_text", "output_text"):
            value = MemoryManager._review_guard_markers(str(record.get(key) or "").strip())
            if value:
                lines.append(f"{key}:")
                lines.append(value)
        return "\n".join(lines)

    @staticmethod
    def _review_tool_record_view(record: dict[str, Any]) -> dict[str, Any]:
        """复核载荷里一条工具记录的可见面：内部编号与游标键不进正文。"""

        status = str(record.get("status") or "").strip() or "unknown"
        tool_name = str(record.get("tool_name") or "").strip()
        entry: dict[str, Any] = {
            "tool_name": tool_name,
            "status": status,
        }
        for key in ("mid_text", "arguments_path", "tool_purpose"):
            value = str(record.get(key) or "").strip()
            if value:
                entry[key] = value
        failed = status.lower() != "success"
        reference_output = tool_name in _REVIEW_REFERENCE_OUTPUT_TOOLS
        for key in ("arguments_text", "output_text"):
            value = str(record.get(key) or "").strip()
            if not value:
                continue
            if key == "output_text" and not failed and not reference_output:
                value = MemoryManager._compact_review_tool_output(tool_name, value)
            if not failed and (key == "arguments_text" or reference_output):
                limit = (
                    _REVIEW_TOOL_REFERENCE_OUTPUT_PREVIEW_CHARS
                    if key == "output_text"
                    else _REVIEW_TOOL_ARGUMENT_PREVIEW_CHARS
                )
                if len(value) > limit:
                    value = value[:limit].rstrip() + "…"
            entry[key] = value
        return entry

    @staticmethod
    def _review_window_payload(*, session_key: str, pending_turns: list[dict[str, Any]]) -> str:
        sections = [f"[session_key] {str(session_key or '').strip()}"]
        for index, item in enumerate(list(pending_turns or []), start=1):
            payload_text = str(item.get("payload_text") or "").strip()
            if not payload_text:
                continue
            sections.append(f"## 窗口回合 {index}")
            sections.append(payload_text)
        return "\n\n".join(sections).strip()

    @staticmethod
    def _review_turn_payload(
        *,
        turn_id: str,
        user_messages: list[str],
        assistant_text: str,
        tool_records: list[dict[str, Any]] | None = None,
    ) -> str:
        parts = [f"[turn_id] {str(turn_id or '').strip() or '(unknown)'}"]
        normalized_user_messages = [
            MemoryManager._review_guard_markers(str(item or "").strip())
            for item in list(user_messages or [])
            if str(item or "").strip()
        ]
        if normalized_user_messages:
            parts.append("user_messages:")
            parts.extend(f"- {item}" for item in normalized_user_messages)
        records = [
            MemoryManager._review_tool_record_view(record)
            for record in list(tool_records or [])
            if isinstance(record, dict)
        ]
        if records:
            parts.append("tool_records:")
            for record in records:
                parts.append(_REVIEW_TOOL_RECORD_MARKER)
                parts.append(MemoryManager._review_tool_record_block(record))
        assistant = MemoryManager._review_guard_markers(str(assistant_text or "").strip())
        if assistant:
            parts.append("assistant_text:")
            parts.append(assistant)
        return "\n".join(str(item) for item in parts if str(item).strip()).strip()

    @staticmethod
    def _window_turn_sections(section: str, *, max_tokens: int) -> list[str]:
        """单个窗口回合超容量时按工具记录边界切；一条记录是不可分原子组，永不腰斩。

        回合头（turn_id、user_messages）和回合尾（assistant_text）每片都完整带上：
        拆的是"带多少条工具记录"，不是"少带这一轮说了什么"。
        """

        value = str(section or "")
        tool_marker = "\ntool_records:\n"
        if tool_marker not in value:
            return [value]
        head, _, body_and_tail = value.partition(tool_marker)
        # 升级前入队、仍在缓冲里的旧轮次仍是 JSON 数组记录，保留旧边界切法直到它们冲刷完。
        if body_and_tail.lstrip().startswith("["):
            stripped = body_and_tail.lstrip()
            offset = len(body_and_tail) - len(stripped)
            try:
                records, consumed = json.JSONDecoder().raw_decode(stripped)
            except ValueError:
                return [value]
            if not isinstance(records, list) or len(records) < 2:
                return [value]
            tail = body_and_tail[offset + consumed:]
            record_sizes = [
                max(1, estimate_tokens(json.dumps(record, ensure_ascii=False, indent=2)))
                for record in records
            ]
            budget = max(1, max_tokens - estimate_tokens(f"{head}{tool_marker}{tail}"))
            if sum(record_sizes) <= budget:
                return [value]
            sections: list[str] = []
            group: list[Any] = []
            used_tokens = 0
            for record, size in zip(records, record_sizes):
                if group and used_tokens + size > budget:
                    sections.append(f"{head}{tool_marker}{json.dumps(group, ensure_ascii=False, indent=2)}{tail}")
                    group = [record]
                    used_tokens = size
                else:
                    group.append(record)
                    used_tokens += size
            if group:
                sections.append(f"{head}{tool_marker}{json.dumps(group, ensure_ascii=False, indent=2)}{tail}")
            return sections or [value]
        record_marker = _REVIEW_TOOL_RECORD_MARKER
        tail_marker = "\nassistant_text:\n"
        if tail_marker in body_and_tail:
            body, _, tail_rest = body_and_tail.partition(tail_marker)
            tail = tail_marker + tail_rest
        else:
            body, tail = body_and_tail, ""
        lines = body.split("\n")
        if not lines or lines[0] != record_marker:
            return [value]
        blocks: list[str] = []
        current: list[str] = []
        for line in lines[1:]:
            if line == record_marker:
                blocks.append("\n".join(current))
                current = []
            else:
                current.append(line)
        blocks.append("\n".join(current))
        if len(blocks) < 2:
            return [value]

        def render_group(group_blocks: list[str]) -> str:
            return "\n".join(f"{record_marker}\n{block}" for block in group_blocks)

        record_sizes = [
            max(1, estimate_tokens(f"{record_marker}\n{block}"))
            for block in blocks
        ]
        budget = max(1, max_tokens - estimate_tokens(f"{head}{tool_marker}{tail}"))
        if sum(record_sizes) <= budget:
            return [value]
        sections = []
        group_blocks: list[str] = []
        used_tokens = 0
        for block, size in zip(blocks, record_sizes):
            if group_blocks and used_tokens + size > budget:
                sections.append(f"{head}{tool_marker}{render_group(group_blocks)}{tail}")
                group_blocks = [block]
                used_tokens = size
            else:
                group_blocks.append(block)
                used_tokens += size
        if group_blocks:
            sections.append(f"{head}{tool_marker}{render_group(group_blocks)}{tail}")
        return sections or [value]

    @classmethod
    def _split_window_payload(cls, payload_text: str, *, max_tokens: int) -> list[str]:
        """复核窗口的拆片：先按窗口回合装箱，单回合仍超则按工具记录边界再切。

        目标不是少带内容（工具记录按精简后的可见面继续全带），而是让每一片都落在发送闸门
        之内——超容量的整批只会停在停车区等人工，那条路上没有自动出口。
        单片仍超（一个 stage 就装不下）时照原样发出，由闸门按真实原因拒。
        """

        value = str(payload_text or "").strip()
        if not value or max_tokens <= 0 or estimate_tokens(value) <= max_tokens:
            return [value] if value else []
        header, _, rest = value.partition("\n\n")
        if not header.startswith("[session_key]"):
            return [value]
        turns = [part.strip() for part in re.split(r"\n\n(?=## 窗口回合 )", rest) if part.strip()]
        if not turns:
            return [value]
        header_tokens = estimate_tokens(header)
        pieces: list[str] = []
        bucket: list[str] = []
        used_tokens = 0

        def flush() -> None:
            nonlocal used_tokens
            if not bucket:
                return
            pieces.append("\n\n".join([header, *bucket]).strip())
            bucket.clear()
            used_tokens = 0

        def emit(section: str) -> None:
            nonlocal used_tokens
            section_tokens = estimate_tokens(section)
            if bucket and used_tokens + section_tokens > max(1, max_tokens - header_tokens):
                flush()
            bucket.append(section)
            used_tokens += section_tokens

        for section in turns:
            if header_tokens + estimate_tokens(section) > max_tokens:
                flush()
                for sub in cls._window_turn_sections(section, max_tokens=max(1, max_tokens - header_tokens)):
                    emit(sub)
                continue
            emit(section)
        flush()
        return pieces or [value]

    def _memory_window_split_target_tokens(self, ratio: float = _MEMORY_WINDOW_SPLIT_RATIO) -> int:
        """拆片目标 = 记忆链上最小声明窗口 × 调用方给定比例；拿不到配置时返回 0。"""

        try:
            runtime_config, _revision, _changed = get_runtime_config()
        except Exception:
            return 0
        windows: list[int] = []
        for ref in list(self._memory_model_chain(runtime_config) or []):
            try:
                info = resolve_send_model_context_window_info(config=runtime_config, model_refs=[ref])
            except Exception:
                continue
            value = int(getattr(info, "context_window_tokens", 0) or 0)
            if value > 0:
                windows.append(value)
        if not windows:
            return 0
        return int(min(windows) * max(float(ratio or 0.0), 0.01))

    def _read_dream_state(self) -> dict[str, Any]:
        default = {
            "last_seen_revision": 0,
            "pending_memory_ids": [],
            "pending_note_refs": [],
            "pending_since": "",
            "last_attempted_at": "",
            "last_succeeded_at": "",
            "last_succeeded_revision": 0,
            "last_error": "",
        }
        try:
            payload = json.loads(self.dream_state_file.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            return default
        if not isinstance(payload, dict):
            return default
        state = dict(default)
        # Legacy cursor/cluster fields may still sit in the file; they are ignored.
        for key in ("last_seen_revision", "last_succeeded_revision"):
            try:
                state[key] = max(int(payload.get(key, 0) or 0), 0)
            except (TypeError, ValueError):
                pass
        for key in ("pending_memory_ids", "pending_note_refs"):
            state[key] = sorted(
                {
                    str(item or "").strip()
                    for item in list(payload.get(key) or [])
                    if str(item or "").strip()
                }
            )
        for key in ("pending_since", "last_attempted_at", "last_succeeded_at", "last_error"):
            state[key] = str(payload.get(key) or "").strip()
        return state

    def _write_dream_state(self, state: dict[str, Any]) -> None:
        self.dream_state_file.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write_text(
            self.dream_state_file,
            json.dumps(dict(state or {}), ensure_ascii=False, indent=2) + "\n",
        )

    @staticmethod
    def _dream_payload_from_item(item: MemoryQueueRequest) -> dict[str, Any]:
        try:
            payload = json.loads(str(item.payload_text or ""))
        except (TypeError, ValueError):
            return {}
        return dict(payload) if isinstance(payload, dict) else {}

    @staticmethod
    def _dream_payload_base_revision(payload: dict[str, Any]) -> int:
        try:
            return max(int(payload.get("base_revision", 0) or 0), 0)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _dream_metadata_from_batch(cls, batch: MemoryBatch) -> dict[str, Any]:
        if str(batch.op or "").strip().lower() != "dream" or not batch.items:
            return {}
        payload = cls._dream_payload_from_item(batch.items[0])
        metadata = {
            "dream_mode": str(payload.get("mode") or "full").strip() or "full",
            "dream_scope_key": str(payload.get("scope_key") or "full").strip() or "full",
            "dream_base_revision": cls._dream_payload_base_revision(payload),
            "dream_reason": str(payload.get("reason") or "").strip(),
        }
        return {
            key: value
            for key, value in metadata.items()
            if key in ("dream_mode", "dream_scope_key", "dream_base_revision") or value != ""
        }

    def _memory_note_index(
        self, refs: set[str] | None = None, *, detail: bool = False
    ) -> list[dict[str, Any]]:
        rows = self._memory_repo.list_memories()
        ordinary_names = self._ordinary_note_names()
        category_names = self._category_note_names()
        selected = set(refs) if refs is not None else ordinary_names | category_names
        report = self.doctor_report()
        dangling = dict(report.get("dangling_note_mentions") or {})
        stale_refs = {str(item.get("ref") or "") for item in report.get("note_meta_stale", [])}
        result: list[dict[str, Any]] = []
        for ref in sorted(selected):
            kind = "category" if ref in category_names else "ordinary"
            path = (self.index_dir if kind == "category" else self.notes_dir) / note_file_name(ref)
            try:
                body = path.read_text(encoding="utf-8")
            except OSError:
                body = ""
            scope_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
            owners = [row for row in rows if str(row.get("note_ref") or "").strip() == ref]
            findings: list[str] = []
            if ref in report.get("missing_note_refs", []):
                findings.append("missing_note_ref")
            if kind == "ordinary" and ref in report.get("orphan_notes", []):
                findings.append("orphan_note")
            if kind == "category" and ref in report.get("broken_category_links", []):
                findings.append("broken_category_link")
            if ref in dangling:
                findings.append("dangling_note_mention")
            if ref in stale_refs:
                findings.append("note_meta_stale")
            meta = self._memory_repo.read_note_meta(ref, kind) or {}
            item = {
                "ref": ref,
                "kind": kind,
                "scope_line": scope_line,
                "owner_count": len(owners),
                "note_updated_at": self._format_memory_time_minute(str(meta.get("updated_at") or "")),
                "doctor_findings": findings,
            }
            if detail:
                item["sections"] = self._note_section_cards(f"{kind}:{ref}", body=body)
                item["section_review_candidates"] = self._note_section_review_candidates(body)
            else:
                hints = self._note_section_evidence_hints(body)
                candidates = self._note_section_review_candidates(body)
                item["section_count"] = len(self._parse_note_sections(body))
                item["has_evidence_hints"] = bool(hints)
                item["has_section_review_candidates"] = bool(candidates)
            result.append(item)
        return result

    def _memory_entry_view(self, row: dict[str, Any], *, line: int) -> dict[str, Any]:
        memory_id = str(row.get("memory_id") or "")
        source = str(row.get("source") or "") or "unknown"
        created_at = self._format_memory_time_minute(str(row.get("created_at") or ""))
        updated_at = self._format_memory_time_minute(str(row.get("updated_at") or ""))
        body = str(row.get("memory_body") or "").strip()
        note_ref = str(row.get("note_ref") or "").strip()
        note_meta = ""
        if note_ref and re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(note_ref)}(?![A-Za-z0-9_])",
            body,
        ) is None:
            note_meta = f" note_ref={note_ref}"
        card = (
            f"{line} {memory_id} {source}{note_meta} "
            f"created_at={created_at} updated_at={updated_at}\n"
            f"memory_body: {body}"
        )
        return {
            "line": line,
            "memory_id": memory_id,
            "source": source,
            "note_ref": note_ref,
            "created_at": created_at,
            "updated_at": updated_at,
            "memory_body": body,
            "card": card,
        }

    def _memory_row_card(self, row: dict[str, Any], *, line_by_id: dict[str, int]) -> str:
        return self._memory_entry_view(
            row, line=line_by_id.get(str(row.get("memory_id") or ""), 0)
        )["card"]

    def _memory_read_entry(self, line: int) -> dict[str, Any]:
        number = int(line or 0)
        entries = self.resident_lines()
        if number < 1 or number > len(entries):
            raise ValueError(f"line {number} is outside the memory block ({len(entries)} lines)")
        entry = entries[number - 1]
        row = next(
            (item for item in self._memory_repo.list_memories() if str(item.get("memory_id") or "") == entry.memory_id),
            {},
        )
        return self._memory_entry_view(row, line=number)

    def _dream_full_scope_snapshot(self) -> dict[str, list[str]]:
        rows = [
            row
            for row in self._memory_repo.list_memories()
            if not str(row.get("consolidated_into") or "").strip()
        ]
        memory_ids = sorted(
            {str(row.get("memory_id") or "").strip() for row in rows} - {""}
        )
        note_refs = sorted(self._ordinary_note_names() | self._category_note_names())
        return {"memory_ids": memory_ids, "note_refs": note_refs}

    async def _maybe_enqueue_dream_locked(
        self, now_iso: str, *, force: bool = False
    ) -> MemoryQueueRequest | None:
        dream_cfg = getattr(self.config, "dream", None)
        if dream_cfg is None or (not bool(getattr(dream_cfg, "enabled", False)) and not force):
            return None
        if self._read_queue_requests():
            return None
        with self._io_lock:
            state = self._read_dream_state()
            all_revisions = self._memory_repo.revisions_after(int(state.get("last_seen_revision", 0) or 0))
            revisions = [
                item
                for item in all_revisions
                if str(item.get("op") or "").strip().lower() != "dream"
            ]
            # A failed sweep keeps its pending set and is retried only when new external
            # changes arrive (or on an explicit force): dream's own committed revisions
            # advance the watermark but do not re-arm the scheduler.
            if not force and state.get("last_error") and not revisions:
                if all_revisions:
                    state["last_seen_revision"] = max(int(item.get("rev", 0) or 0) for item in all_revisions)
                    self._write_dream_state(state)
                return None
            pending_ids = set(state.get("pending_memory_ids") or [])
            pending_refs = set(state.get("pending_note_refs") or [])
            first_pending_at = ""
            state_changed = False
            for revision in revisions:
                revision_ids, revision_refs = _classify_dream_revision(revision)
                if not revision_ids and not revision_refs:
                    continue
                first_pending_at = first_pending_at or str(revision.get("created_at") or "")
                pending_ids.update(revision_ids)
                pending_refs.update(revision_refs)
            if all_revisions:
                state["last_seen_revision"] = max(int(item.get("rev", 0) or 0) for item in all_revisions)
                state_changed = True
            state["pending_memory_ids"] = sorted(pending_ids)
            state["pending_note_refs"] = sorted(pending_refs)
            if (pending_ids or pending_refs) and not state.get("pending_since"):
                state["pending_since"] = first_pending_at or now_iso
                state_changed = True
            if not (pending_ids or pending_refs) and state.get("pending_since"):
                state["pending_since"] = ""
                state_changed = True

            trigger_changes = _dream_trigger_changes(dream_cfg)
            min_interval = _dream_min_interval_seconds(dream_cfg)
            max_interval = _dream_max_interval_seconds(dream_cfg)
            last_attempt = self._parse_optional_iso(state.get("last_attempted_at"))
            interval_ok = last_attempt is None or self._seconds_since(state["last_attempted_at"], now_iso) >= min_interval
            count_trigger = len(pending_ids) + len(pending_refs) >= trigger_changes
            pending_since = self._parse_optional_iso(state.get("pending_since"))
            time_trigger = bool(
                max_interval > 0
                and (pending_ids or pending_refs)
                and pending_since is not None
                and self._seconds_since(state["pending_since"], now_iso) >= max_interval
            )
            if not force and not (interval_ok and (count_trigger or time_trigger)):
                if state_changed:
                    self._write_dream_state(state)
                return None
            reason = "change_threshold" if count_trigger else ("time_fallback" if time_trigger else "manual")
            if force:
                reason = "manual"
            scope = self._dream_full_scope_snapshot()
            if not scope["memory_ids"] and not scope["note_refs"]:
                if state_changed:
                    self._write_dream_state(state)
                return None
            payload = {
                "mode": "full",
                "scope_key": "full",
                "base_revision": int(state.get("last_seen_revision", 0) or 0),
                "reason": reason,
                "memory_ids": scope["memory_ids"],
                "note_refs": scope["note_refs"],
            }
            request = MemoryQueueRequest(
                op="dream",
                decision_source="self",
                payload_text=json.dumps(payload, ensure_ascii=False),
                created_at=now_iso,
                request_id=self._request_id("dream"),
                trigger_source="dream_cli" if force else "dream_scheduler",
            )
            await self._append_queue_request(request)
            state["last_attempted_at"] = now_iso
            state["last_error"] = ""
            self._write_dream_state(state)
            return request

    async def enqueue_dream_request(
        self,
        *,
        reason: str = "manual",
        base_revision: int | None = None,
        trigger_source: str = "dream_scheduler",
    ) -> dict[str, Any]:
        scope = self._dream_full_scope_snapshot()
        payload = {
            "mode": "full",
            "scope_key": "full",
            "base_revision": (
                self.latest_memory_revision() if base_revision is None else max(int(base_revision or 0), 0)
            ),
            "reason": str(reason or "").strip() or "manual",
            "memory_ids": scope["memory_ids"],
            "note_refs": scope["note_refs"],
        }
        request = MemoryQueueRequest(
            op="dream",
            decision_source="self",
            payload_text=json.dumps(payload, ensure_ascii=False),
            created_at=self._now_iso(),
            request_id=self._request_id("dream"),
            trigger_source=str(trigger_source or "dream_scheduler").strip() or "dream_scheduler",
        )
        await self._append_queue_request(request)
        return {"ok": True, "request_id": request.request_id, "status": "queued"}

    async def trigger_manual_dream(self) -> dict[str, Any]:
        """Operator-triggered full sweep: enqueue one dream ahead of the waiting backlog.

        Dedupes against an already queued/in-flight dream so repeated clicks do not stack
        sweeps. The row is inserted behind any processing/consolidate head, keeping the
        queue's single-in-flight invariant ("the processing row is rows[0]").
        """
        with self._io_lock:
            rows = self._read_queue_requests()
            for row in rows:
                if str(row.op or "").strip().lower() == "dream":
                    return {"ok": True, "status": "already_queued", "request_id": row.request_id}
            scope = self._dream_full_scope_snapshot()
            now_iso = self._now_iso()
            payload = {
                "mode": "full",
                "scope_key": "full",
                "base_revision": self.latest_memory_revision(),
                "reason": "manual",
                "memory_ids": scope["memory_ids"],
                "note_refs": scope["note_refs"],
            }
            request = MemoryQueueRequest(
                op="dream",
                decision_source="self",
                payload_text=json.dumps(payload, ensure_ascii=False),
                created_at=now_iso,
                request_id=self._request_id("dream"),
                trigger_source="dream_cli",
            )
            index = 0
            for position, row in enumerate(rows):
                if str(row.status or "").strip() == "processing":
                    index = position + 1
                    continue
                if str(row.op or "").strip().lower() == "consolidate":
                    index = position + 1
                    continue
                break
            rows.insert(index, self._normalize_queue_request(request))
            self._write_queue_requests(rows)
            state = self._read_dream_state()
            state["last_attempted_at"] = now_iso
            state["last_error"] = ""
            self._write_dream_state(state)
            return {"ok": True, "status": "queued", "request_id": request.request_id}

    async def cancel_queue_request(self, request_id: str, *, reason: str = "manual") -> dict[str, Any]:
        """Cancel a queue request: drop a pending one, or flag an in-flight one to abort.

        A pending request has applied nothing (the agent commits only after preview +
        confirm), so removing it rolls the intended operation back to before processing.
        A request already in flight is flagged `cancel_requested`; the running attempt
        polls that flag between model rounds and aborts before committing, then finalizes
        the same `operator_cancelled` terminal row.
        """
        target = str(request_id or "").strip()
        if not target:
            raise KeyError("memory queue request not found: (empty)")
        with self._io_lock:
            rows = self._read_queue_requests()
            row = next((item for item in rows if item.request_id == target), None)
            if row is None:
                raise KeyError(f"memory queue request not found: {target}")
            if str(row.status or "pending").strip() == "processing":
                row.cancel_requested = True
                self._write_queue_requests(rows)
                return {
                    "request_id": target,
                    "status": "cancel_requested",
                    "op": row.op,
                    "batch_id": "",
                }
            batch = MemoryBatch(op=row.op, items=[row])
            terminal = self._append_terminal_history(
                batch=batch,
                status="discarded",
                op=row.op,
                processed_at=self._now_iso(),
                discard_reason="operator_cancelled",
            )
            self._drop_request_ids({target})
            return {
                "request_id": target,
                "status": "cancelled",
                "op": row.op,
                "batch_id": str(terminal.get("batch_id") or "").strip(),
            }

    def _batch_cancel_requested(self, request_ids: list[str]) -> bool:
        wanted = {str(item or "").strip() for item in list(request_ids or []) if str(item or "").strip()}
        if not wanted:
            return False
        for row in self._read_queue_requests():
            if row.request_id in wanted and bool(getattr(row, "cancel_requested", False)):
                return True
        return False

    def _persist_live_progress(self) -> None:
        """Mirror the in-flight progress to disk for readers that are not this manager."""
        payload = {str(rid): dict(prog) for rid, prog in self._live_batch_progress.items()}
        try:
            if not payload:
                self.live_progress_file.unlink(missing_ok=True)
                return
            self.live_progress_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.live_progress_file.with_name(self.live_progress_file.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.live_progress_file)
        except OSError:
            pass

    def _read_live_progress_file(self) -> dict[str, dict[str, Any]]:
        try:
            raw = self.live_progress_file.read_text(encoding="utf-8")
        except OSError:
            return {}
        try:
            data = json.loads(raw)
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): dict(value) for key, value in data.items() if isinstance(value, dict)}

    def _note_live_round(self, request_ids: list[str], usage: dict[str, int]) -> None:
        for rid in {str(item or "").strip() for item in list(request_ids or []) if str(item or "").strip()}:
            prog = self._live_batch_progress.setdefault(rid, {"rounds": 0, "usage": {}})
            prog["rounds"] = int(prog.get("rounds", 0) or 0) + 1
            prog["usage"] = dict(usage or {})
            prog["updated_at"] = self._now_iso()
        self._persist_live_progress()

    def _set_live_usage(self, request_ids: list[str], usage: dict[str, int]) -> None:
        for rid in {str(item or "").strip() for item in list(request_ids or []) if str(item or "").strip()}:
            prog = self._live_batch_progress.setdefault(rid, {"rounds": 0, "usage": {}})
            prog["usage"] = dict(usage or {})
            prog["updated_at"] = self._now_iso()
        self._persist_live_progress()

    def _set_live_dream_phase(
        self,
        request_ids: list[str],
        *,
        phase: str,
        group_index: int = 0,
        group_total: int = 0,
        group_id: str = "",
    ) -> None:
        for rid in {str(item or "").strip() for item in list(request_ids or []) if str(item or "").strip()}:
            prog = self._live_batch_progress.setdefault(rid, {"rounds": 0, "usage": {}})
            prog.update(
                {
                    "phase": str(phase or ""),
                    "group_index": int(group_index or 0),
                    "group_total": int(group_total or 0),
                    "group_id": str(group_id or ""),
                }
            )
            prog["updated_at"] = self._now_iso()
        self._persist_live_progress()

    def _clear_live_progress(self, request_ids: list[str]) -> None:
        for rid in {str(item or "").strip() for item in list(request_ids or []) if str(item or "").strip()}:
            self._live_batch_progress.pop(rid, None)
        self._persist_live_progress()

    def _finalize_cancelled_batch(self, batch: MemoryBatch, result: dict[str, Any], *, now_iso: str) -> dict[str, Any]:
        """An in-flight batch observed its cancel flag: record terminal, drop, no commit.

        Nothing was committed (the abort happens before `_commit_validated_write`), so the
        library is already at its pre-processing state. Dream state is left untouched: a
        cancelled sweep is not a failure and must not set `last_error`.
        """
        terminal = self._append_terminal_history(
            batch=batch,
            status="discarded",
            op=batch.op,
            processed_at=now_iso,
            discard_reason="operator_cancelled",
            usage=result.get("usage"),
            model_chain=result.get("model_chain"),
            attempted_model_chain=result.get("attempted_model_chain"),
            attempt_count=int(result.get("attempt_count", 0) or 0),
        )
        self._drop_request_ids({item.request_id for item in batch.items})
        self._clear_live_progress([item.request_id for item in batch.items])
        return {
            "ok": True,
            "status": "cancelled",
            "op": batch.op,
            "processed": 0,
            "request_ids": [item.request_id for item in batch.items],
            "batch_id": str(terminal.get("batch_id") or "").strip(),
            "processed_at": now_iso,
        }

    def _settle_dream_batch(self, batch: MemoryBatch | MemoryQueueRequest, *, status: str, now_iso: str) -> None:
        if isinstance(batch, MemoryQueueRequest):
            item = batch
        else:
            if str(batch.op or "").strip().lower() != "dream" or not batch.items:
                return
            item = batch.items[0]
        if str(item.op or "").strip().lower() != "dream":
            return
        payload = self._dream_payload_from_item(item)
        with self._io_lock:
            state = self._read_dream_state()
            if status == "applied":
                # Full sweep: pending becomes exactly the external changes that landed
                # while this dream was in flight. Dream's own commit is skipped so a
                # successful sweep never re-triggers itself.
                base_revision = self._dream_payload_base_revision(payload)
                pending_ids: set[str] = set()
                pending_refs: set[str] = set()
                first_pending_at = ""
                for revision in self._memory_repo.revisions_after(base_revision):
                    if str(revision.get("op") or "").strip().lower() == "dream":
                        continue
                    revision_ids, revision_refs = _classify_dream_revision(revision)
                    if not revision_ids and not revision_refs:
                        continue
                    first_pending_at = first_pending_at or str(revision.get("created_at") or "")
                    pending_ids.update(revision_ids)
                    pending_refs.update(revision_refs)
                state["pending_memory_ids"] = sorted(pending_ids)
                state["pending_note_refs"] = sorted(pending_refs)
                state["pending_since"] = first_pending_at if (pending_ids or pending_refs) else ""
                state["last_succeeded_at"] = now_iso
                state["last_succeeded_revision"] = self.latest_memory_revision()
                state["last_error"] = ""
            else:
                state["last_error"] = str(status or "failed")
            self._write_dream_state(state)

    async def _enqueue_review_window_requests(
        self,
        *,
        session_key: str,
        payload_text: str,
        decision_source: str,
        trigger_source: str,
    ) -> list[MemoryQueueRequest]:
        """复核窗口入队的唯一出口：超容量就拆成多条 pending 行，逐条消化。

        入队侧不做载荷内容判定：一条记忆该不该成立归内部 memory agent，谁能把内容写进
        这份共享前缀由审批模式与 RBAC 决定，不是一张正则表能替它回答的问题。
        """

        # 旧管理器手里的窗口也可能在切换的同一拍被压缩或按龄冲刷。
        from g3ku.agent.memory_relocation import private_review_target

        redirect = private_review_target(self, session_key)
        owner, domain_key = redirect or (self, "")
        max_tokens = owner._memory_window_split_target_tokens()
        requests: list[MemoryQueueRequest] = []
        for piece in self._split_window_payload(payload_text, max_tokens=max_tokens):
            if not str(piece or "").strip():
                continue
            requests.append(
                MemoryQueueRequest(
                    op="write",
                    decision_source=decision_source,
                    payload_text=piece,
                    created_at=self._now_iso(),
                    request_id=self._request_id("write"),
                    session_key=str(session_key or "").strip(),
                    trigger_source=trigger_source,
                    memory_domain="private" if redirect else "",
                    write_scope="private" if redirect else "",
                    domain_key=domain_key,
                )
            )
        for request in requests:
            await owner._append_queue_request(request)
        if len(requests) > 1:
            logger.info(
                "复核窗口超单片容量，按 {} 片分别入队：session={} 目标={} tok",
                len(requests),
                str(session_key or "").strip(),
                max_tokens,
            )
        return requests

    async def record_turn_for_review(
        self,
        *,
        session_key: str,
        turn_id: str,
        user_messages: list[str],
        assistant_text: str,
        turns: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        normalized_session = str(session_key or "").strip()
        if not normalized_session:
            return {"ok": True, "status": "ignored", "reason": "missing_session_key"}
        state = self._read_review_state()
        session_state = dict((state.get("sessions") or {}).get(normalized_session) or {})
        reported_tool_keys = [
            str(key or "").strip()
            for key in list(session_state.get("reported_tool_keys") or [])
            if str(key or "").strip()
        ]
        reported_tool_key_set = set(reported_tool_keys)
        collected_tool_records = self._collect_turn_tool_records(turns)
        new_tool_records = [
            record for record in collected_tool_records if record["key"] not in reported_tool_key_set
        ]
        # 记录时全量捕获：本轮新出现的工具记录不设每轮数量上限，全部固化进缓冲载荷。
        next_reported_tool_keys = (
            reported_tool_keys + [str(record.get("key") or "").strip() for record in new_tool_records]
        )[-_REVIEW_REPORTED_TOOL_ID_CAP:]
        pending_turns = [
            dict(item)
            for item in list(session_state.get("pending_turns") or [])
            if isinstance(item, dict)
        ]
        payload_text = self._review_turn_payload(
            turn_id=turn_id,
            user_messages=user_messages,
            assistant_text=assistant_text,
            tool_records=new_tool_records,
        )
        if not payload_text:
            return {"ok": True, "status": "ignored", "reason": "empty_turn"}
        pending_turns.append(
            {
                "turn_id": str(turn_id or "").strip(),
                "payload_text": payload_text,
                "created_at": self._now_iso(),
            }
        )
        if len(pending_turns) < self._review_window_turns():
            self._merge_review_session_state(
                session_key=normalized_session,
                session_state={
                    "pending_turns": pending_turns,
                    "reported_tool_keys": next_reported_tool_keys,
                },
            )
            return {
                "ok": True,
                "status": "buffered",
                "pending_turn_count": len(pending_turns),
            }
        payload = self._review_window_payload(session_key=normalized_session, pending_turns=pending_turns)
        self._merge_review_session_state(
            session_key=normalized_session,
            session_state={
                "pending_turns": pending_turns,
                "reported_tool_keys": next_reported_tool_keys,
            },
        )
        self._clear_review_turns(
            session_key=normalized_session,
            flushed_fingerprints={
                self._review_turn_fingerprint(item) for item in pending_turns
            },
        )
        requests = await self._enqueue_review_window_requests(
            session_key=normalized_session,
            payload_text=payload,
            decision_source="self",
            trigger_source="ordinary_turn_window",
        )
        return {
            "ok": True,
            "status": "queued",
            "request_id": str(requests[0].request_id if requests else ""),
            "request_ids": [request.request_id for request in requests],
            "split_parts": len(requests),
            "pending_turn_count": 0,
        }

    async def flush_review_window(
        self,
        *,
        session_key: str,
        trigger_source: str,
    ) -> dict[str, Any]:
        normalized_session = str(session_key or "").strip()
        if not normalized_session:
            return {"ok": True, "status": "ignored", "reason": "missing_session_key"}
        normalized_trigger = str(trigger_source or "").strip() or "token_compression"
        if normalized_trigger not in self._allowed_review_flush_sources():
            return {"ok": True, "status": "ignored", "reason": "unsupported_trigger_source"}
        state = self._read_review_state()
        session_state = dict((state.get("sessions") or {}).get(normalized_session) or {})
        pending_turns = [
            dict(item)
            for item in list(session_state.get("pending_turns") or [])
            if isinstance(item, dict)
        ]
        if not pending_turns:
            return {"ok": True, "status": "idle", "reason": "no_pending_turns"}
        payload = self._review_window_payload(session_key=normalized_session, pending_turns=pending_turns)
        # 只摘本次倒掉的轮次，两个游标留在原位：这条落点就是"5 轮触发与按龄触发不会把
        # 同一批轮次送两次"的全部保证——谁先摘掉，另一个再读就看不见它们。
        self._clear_review_turns(
            session_key=normalized_session,
            flushed_fingerprints={
                self._review_turn_fingerprint(item) for item in pending_turns
            },
        )
        requests = await self._enqueue_review_window_requests(
            session_key=normalized_session,
            payload_text=payload,
            decision_source="self",
            trigger_source=normalized_trigger,
        )
        return {
            "ok": True,
            "status": "queued",
            "request_id": str(requests[0].request_id if requests else ""),
            "request_ids": [request.request_id for request in requests],
            "split_parts": len(requests),
            "pending_turn_count": 0,
        }

    def clear_review_window(self, *, session_key: str) -> None:
        normalized_session = str(session_key or "").strip()
        if not normalized_session:
            return
        self._pop_review_session_state(session_key=normalized_session)

    async def enqueue_operator_request(
        self,
        *,
        op: str,
        decision_source: str,
        payload_text: str,
        trigger_source: str,
        session_key: str = "",
        node_id: str = "",
        task_id: str = "",
        memory_domain: str = "",
        domain_key: str = "",
        write_scope: str = "",
    ) -> dict[str, Any]:
        """The one door every memory write goes through, operator page included.

        Two doors meant two sets of gates: the capacity ladder, the ledger row with
        before/after text and the note-ownership axes all lived on the queue side
        only. This is the shared entry; nothing writes the store from a request handler.
        Admission is not decided here: the batch's own contract and the internal memory
        agent own that judgement, and approval mode plus RBAC own who may submit at all.
        """
        normalized_op = str(op or "write").strip().lower()
        if normalized_op not in {"write", "delete"}:
            raise ValueError(f"unsupported memory request op: {normalized_op}")
        normalized_payload = str(payload_text or "").strip()
        if not normalized_payload:
            return {"ok": True, "status": "ignored", "reason": "empty_payload"}
        request = MemoryQueueRequest(
            op=normalized_op,
            decision_source=self._normalize_decision_source(decision_source),
            payload_text=normalized_payload,
            created_at=self._now_iso(),
            session_key=str(session_key or "").strip(),
            node_id=str(node_id or "").strip(),
            task_id=str(task_id or "").strip(),
            memory_domain=str(memory_domain or "").strip().lower(),
            domain_key=str(domain_key or "").strip(),
            write_scope=write_scope,
            trigger_source=str(trigger_source or "").strip(),
            request_id=self._request_id(normalized_op),
        )
        if _memory_request_lane(op=request.op, trigger_source=request.trigger_source) == "active":
            self._insert_queue_request_active(request)
        else:
            await self._append_queue_request(request)
        return {"ok": True, "request_id": request.request_id, "status": "queued"}

    async def enqueue_write_request(
        self,
        *,
        session_key: str,
        decision_source: str,
        payload_text: str,
        trigger_source: str,
        node_id: str = "",
        task_id: str = "",
        memory_domain: str = "",
        domain_key: str = "",
        write_scope: str = "",
    ) -> dict[str, Any]:
        return await self.enqueue_operator_request(
            op="write",
            decision_source=decision_source,
            payload_text=payload_text,
            trigger_source=trigger_source,
            session_key=session_key,
            node_id=node_id,
            task_id=task_id,
            memory_domain=memory_domain,
            domain_key=domain_key,
            write_scope=write_scope,
        )

    async def enqueue_autonomous_review(
        self,
        *,
        session_key: str,
        channel: str,
        chat_id: str,
        user_messages: list[str],
        assistant_text: str,
        turn_id: str,
        turns: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        _ = channel, chat_id
        return await self.record_turn_for_review(
            session_key=session_key,
            turn_id=turn_id,
            user_messages=user_messages,
            assistant_text=assistant_text,
            turns=turns,
        )

    async def enqueue_pre_compression_flush(
        self,
        *,
        session_key: str,
        channel: str,
        chat_id: str,
        context_messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        _ = channel, chat_id, context_messages
        return await self.flush_review_window(
            session_key=session_key,
            trigger_source="pre_compression_flush",
        )

    async def enqueue_session_boundary_flush(
        self,
        *,
        session_key: str,
        channel: str = "",
        chat_id: str = "",
        trigger_source: str = "session_boundary",
    ) -> dict[str, Any]:
        _ = channel, chat_id, trigger_source
        result = await self.flush_review_window(
            session_key=session_key,
            trigger_source="session_boundary",
        )
        self.clear_review_window(session_key=session_key)
        return result

    def _stage_dream_plan(
        self,
        session: _MemoryToolSession,
        *,
        opened_note_refs: list[str],
        groups: list[dict[str, Any]],
        uncertain: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if session.batch_op != "dream" or session.dream_phase != "review":
            return {"ok": False, "errors": {"batch": "memory_dream_plan is only valid in dream review phase"}}
        scope = self._dream_full_scope_snapshot()
        current_ids = set(scope["memory_ids"])
        current_notes = set(scope["note_refs"])
        errors: dict[str, str] = {}

        def _ids(raw: object, field: str) -> set[str]:
            if not isinstance(raw, list):
                errors[field] = f"{field} must be a list"
                return set()
            return {str(item or "").strip() for item in raw if str(item or "").strip()}

        def _refs(raw: object, field: str) -> set[str]:
            if not isinstance(raw, list):
                errors[field] = f"{field} must be a list"
                return set()
            return {
                session._normalize_note_ref(str(item or "").strip(), field=field)
                for item in raw
                if str(item or "").strip()
            }

        # 覆盖清单由运行时按当前快照回填：模型只交 opened/groups/uncertain，不再手工枚举全部
        # 常驻 id（抄写摩擦曾让一次真实 noop 付出 18 次拒绝）。全量行卡投递是运行时保证，
        # 覆盖证据落在投递与 opened/groups/uncertain，而不是模型的复制能力。
        reviewed_ids = set(current_ids)
        reviewed_refs = set(current_notes)
        opened_refs = _refs(opened_note_refs, "opened_note_refs")
        if not opened_refs <= current_notes:
            errors["opened_note_refs"] = f"opened notes must be current notes: {sorted(opened_refs - current_notes)[:12]}"

        allowed_kinds = {
            "duplicate",
            "explicit_supersession",
            "rewrite",
            "note_conflict",
            "note_cleanup",
        }
        normalized_groups: list[dict[str, Any]] = []
        group_ids: set[str] = set()
        claimed_ids: set[str] = set()
        claimed_refs: set[str] = set()
        if not isinstance(groups, list):
            errors["groups"] = "groups must be a list"
            groups = []
        for index, raw_group in enumerate(groups):
            field = f"groups[{index}]"
            if not isinstance(raw_group, dict):
                errors[field] = "group must be an object"
                continue
            group_id = str(raw_group.get("group_id") or "").strip()
            kind = str(raw_group.get("kind") or "").strip().lower()
            reason = str(raw_group.get("reason") or "").strip()
            evidence = str(raw_group.get("evidence") or "").strip()
            replacement = str(raw_group.get("replacement_memory_id") or "").strip()
            memory_ids = _ids(raw_group.get("memory_ids") or [], f"{field}.memory_ids")
            note_refs = _refs(raw_group.get("note_refs") or [], f"{field}.note_refs")
            if not group_id:
                errors[f"{field}.group_id"] = "group_id is required"
            elif group_id in group_ids:
                errors[f"{field}.group_id"] = "group_id is duplicated"
            group_ids.add(group_id)
            if kind not in allowed_kinds:
                errors[f"{field}.kind"] = f"unsupported kind: {kind or '(empty)'}"
            if not reason:
                errors[f"{field}.reason"] = "reason is required"
            if not memory_ids and not note_refs:
                errors[field] = "group must name at least one memory or note"
            unknown_ids = memory_ids - current_ids
            unknown_refs = note_refs - current_notes
            if unknown_ids:
                errors[f"{field}.memory_ids"] = f"unknown resident ids: {sorted(unknown_ids)[:12]}"
            if unknown_refs:
                errors[f"{field}.note_refs"] = f"unknown note refs: {sorted(unknown_refs)[:12]}"
            overlap_ids = memory_ids & claimed_ids
            overlap_refs = note_refs & claimed_refs
            if overlap_ids:
                errors[f"{field}.memory_ids"] = f"rows already claimed by another group: {sorted(overlap_ids)[:12]}"
            if overlap_refs:
                errors[f"{field}.note_refs"] = f"notes already claimed by another group: {sorted(overlap_refs)[:12]}"
            if kind in {"duplicate", "explicit_supersession"}:
                if len(memory_ids) < 2:
                    errors[f"{field}.memory_ids"] = f"{kind} requires a target and replacement"
                if replacement not in memory_ids:
                    errors[f"{field}.replacement_memory_id"] = "replacement must be one of the group memory ids"
                if not evidence:
                    errors[f"{field}.evidence"] = "evidence is required"
            claimed_ids.update(memory_ids)
            claimed_refs.update(note_refs)
            normalized_groups.append(
                {
                    "group_id": group_id,
                    "kind": kind,
                    "memory_ids": sorted(memory_ids),
                    "note_refs": sorted(note_refs),
                    "replacement_memory_id": replacement,
                    "reason": reason,
                    "evidence": evidence,
                }
            )

        normalized_uncertain: list[dict[str, Any]] = []
        if uncertain is None:
            uncertain = []
        if not isinstance(uncertain, list):
            errors["uncertain"] = "uncertain must be a list"
            uncertain = []
        for index, raw_item in enumerate(uncertain):
            field = f"uncertain[{index}]"
            if not isinstance(raw_item, dict):
                errors[field] = "uncertain item must be an object"
                continue
            memory_ids = _ids(raw_item.get("memory_ids") or [], f"{field}.memory_ids")
            note_refs = _refs(raw_item.get("note_refs") or [], f"{field}.note_refs")
            reason = str(raw_item.get("reason") or "").strip()
            if not memory_ids and not note_refs:
                errors[field] = "uncertain item must name a memory or note"
            if not reason:
                errors[f"{field}.reason"] = "reason is required"
            if memory_ids - current_ids:
                errors[f"{field}.memory_ids"] = f"unknown resident ids: {sorted(memory_ids - current_ids)[:12]}"
            if note_refs - current_notes:
                errors[f"{field}.note_refs"] = f"unknown note refs: {sorted(note_refs - current_notes)[:12]}"
            if memory_ids & claimed_ids or note_refs & claimed_refs:
                errors[field] = "uncertain item overlaps an action group"
            normalized_uncertain.append(
                {"memory_ids": sorted(memory_ids), "note_refs": sorted(note_refs), "reason": reason}
            )

        if errors:
            return {"ok": False, "errors": errors}
        base_revision = int(getattr(session, "dream_base_revision", 0) or 0)
        current_revision = int(self.latest_memory_revision())
        plan = {
            "version": 1,
            "base_revision": base_revision,
            "reviewed_memory_ids": sorted(reviewed_ids),
            "reviewed_note_refs": sorted(reviewed_refs),
            "opened_note_refs": sorted(opened_refs),
            "groups": normalized_groups,
            "uncertain": normalized_uncertain,
        }
        if current_revision != base_revision:
            # 复审期间常驻集漂移：记标记供审计，不拒绝（拒绝会强制重审，代价远高于按稳定 id 落地）。
            plan["drift"] = {"base_revision": base_revision, "current_revision": current_revision}
        session.dream_plan = plan
        return {
            "ok": True,
            "status": "plan_staged",
            "summary": {
                "resident_rows": len(current_ids),
                "reviewed_rows": len(reviewed_ids),
                "notes": len(current_notes),
                "reviewed_notes": len(reviewed_refs),
                "opened_notes": len(opened_refs),
                "groups": len(normalized_groups),
                "uncertain": len(normalized_uncertain),
            },
        }

    def _dream_plan_path(self, request_id: str) -> Path:
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(request_id or "dream")).strip("._") or "dream"
        return self.request_artifacts_dir / f"dream_plan_{safe_id}.json"

    def _persist_dream_plan(self, session: _MemoryToolSession) -> str:
        if not isinstance(session.dream_plan, dict) or not session.dream_request_id:
            return ""
        path = self._dream_plan_path(session.dream_request_id)
        payload = {
            "request_id": session.dream_request_id,
            "base_revision": session.dream_base_revision,
            "created_at": self._now_iso(),
            "plan": session.dream_plan,
        }
        self._atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return str(path)

    def _memory_agent_tools(self, session: _MemoryToolSession) -> list[_MemoryTool]:
        def memory_read_note(ref: str) -> str:
            """Read one existing note by ref without the .md suffix."""

            return session.read_note(ref)

        def memory_read_entry(line: int) -> dict[str, Any]:
            """Read one resident memory as the same full row card used in ordinary and dream input."""

            return self._memory_read_entry(line)

        def memory_note_index() -> list[dict[str, Any]]:
            """List a compact index of ordinary and category notes; use memory_read_notes for section details and review candidates."""

            return self._memory_note_index()

        def memory_read_notes(refs: list[str]) -> dict[str, Any]:
            """Read several note bodies with section metadata and review candidates; a missing ref is reported without dropping the others."""

            notes: dict[str, str] = {}
            errors: dict[str, str] = {}
            section_meta: dict[str, list[dict[str, Any]]] = {}
            section_review_candidates: dict[str, list[dict[str, Any]]] = {}
            for raw_ref in list(refs or []):
                ref = str(raw_ref or "").strip()
                if not ref:
                    continue
                try:
                    notes[ref] = session.read_note(ref)
                    resolved = self.resolve_note_ref(ref)
                    kind = "category" if resolved in self._category_note_names() else "ordinary"
                    section_meta[ref] = self._note_section_cards(f"{kind}:{resolved}", body=notes[ref])
                    section_review_candidates[ref] = self._note_section_review_candidates(notes[ref])
                except Exception as exc:
                    errors[ref] = str(exc or "memory note read failed").strip()
            return {
                "notes": notes,
                "section_meta": section_meta,
                "section_review_candidates": section_review_candidates,
                "errors": errors,
            }

        def memory_apply_batch(
            adds: list[dict[str, Any]] | None = None,
            rewrites: list[dict[str, Any]] | None = None,
            deletes: list[int | dict[str, Any]] | None = None,
            delete_reasons: list[dict[str, Any]] | None = None,
            note_upserts: dict[str, str] | None = None,
            note_edits: dict[str, list[dict[str, str]]] | None = None,
            note_section_updates: list[dict[str, Any]] | None = None,
            note_deletes: list[str] | None = None,
            inspired_lines: list[int] | None = None,
            inspired_memory_ids: list[str] | None = None,
            noop_reason: str | None = None,
            already_satisfied: str | None = None,
        ) -> dict[str, Any]:
            """Stage one complete memory mutation batch.

            The model sees one full row card per memory: `line memory_id source
            [note_ref=<ref>] created_at=... updated_at=...` followed by `memory_body: ...`.
            The body stays verbatim; note metadata appears only when the body does not already
            mention that note. `rewrites` takes `{line, content, minimal_memory?, note_ref?}`;
            omit `minimal_memory` to keep the old summary when content is unchanged, or to use
            the new content as a safe summary.
            `deletes` accepts line numbers or objects containing `line`, `reason`,
            `authority_basis`, `scope_match`, and optional `replacement_line` / `evidence`.
            The separate `delete_reasons` list remains available for mixed or legacy calls.
            `inspired_lines` takes the line numbers this request actually decided on. Lines
            outside the block are refused per item, the rest of the batch still stands.
            `inspired_memory_ids` names retired memories this request actually used, by the
            `retired_memory_id` a memory_search answer in this batch's tool records carried;
            only a review batch accepts it, and only for ids that answer showed. Do
            not write a date, id, `note_ref=` metadata or row-card prefix into `content` -
            note ownership belongs in the item's `note_ref` field.

            Submitting again replaces the staged batch and voids its confirmation: use that
            to correct a preview you do not accept, then read the new diff and confirm that
            one. Only the last submission can land. A batch that deletes rows or writes
            notes still needs `memory_apply_confirm`; adds and row rewrites land as soon as
            they are staged.

            `note_upserts` writes whole notes ({ref: body}; the persona is `note_persona`);
            `note_edits` patches existing notes with either `{old_text, new_text}` or
            `{anchor, new_text}`. An anchor is one unique line or section heading; an empty
            `new_text` deletes that line or section.
            Both are batch mutations: the preview summarizes them under `notes_changed` and
            `note_edit_preview` (per-op match, anchor scope, candidates, and resulting note
            size), and they land only after `memory_apply_confirm`.

            `note_section_updates` declares paragraph authority: each item names a ref and
            exactly one of section_id/section_key, then sets unknown/active/superseded.
            Superseding requires scope_key, superseded_by, and evidence; the replacement must
            exist in the submitted note body. A confirmed supersession removes the old
            paragraph automatically; use note_edits only when the replacement text also needs
            editing. The preview's `note_section_preview` shows both full paragraphs.
            """

            replaced_previous = session.previewed
            staged = session.apply_batch(
                adds=adds,
                rewrites=rewrites,
                deletes=deletes,
                delete_reasons=delete_reasons,
                note_upserts=note_upserts,
                note_edits=note_edits,
                note_section_updates=note_section_updates,
                note_deletes=note_deletes,
                inspired_lines=inspired_lines,
                inspired_memory_ids=inspired_memory_ids,
                noop_reason=noop_reason,
                already_satisfied=already_satisfied,
            )
            if staged.get("ok") and session.batch_has_mutation():
                preview = self._memory_batch_preview(session)
                if preview.get("status") != "built":
                    # A batch the machine cannot build is not a staged batch: leaving it
                    # staged would let a confirm (or the commit gate) retry a payload that
                    # already failed, which is exactly the loop this replaces.
                    session.applied_batch = None
                    session.similar_add_hits = []
                    failure: dict[str, Any] = {
                        "ok": False,
                        "errors": {"batch": str(preview.get("error") or "batch did not build")},
                        "preview": preview,
                        "next_step": "fix this batch and call memory_apply_batch again; nothing was staged",
                    }
                    if staged.get("warnings"):
                        failure["warnings"] = staged["warnings"]
                    return failure
                staged["status"] = "batch_previewed"
                staged["preview"] = preview
                failed_note_edits = [
                    item for item in preview.get("note_edit_preview", []) if not item.get("applied")
                ]
                if failed_note_edits:
                    staged.setdefault("warnings", []).append(
                        f"note_edit_preview has {len(failed_note_edits)} failed op(s); "
                        "fix them before memory_apply_confirm"
                    )
                session.previewed = True
                staged["replaced_previous"] = replaced_previous
                if session.similar_add_hits:
                    staged["next_step"] = (
                        "this batch adds rows that overlap existing ones; read the warnings, "
                        "resubmit with rewrites if they are duplicates, otherwise call "
                        "memory_apply_confirm() once"
                    )
                elif session.batch_needs_confirm():
                    staged["next_step"] = (
                        "this preview replaced the earlier one and voided its confirmation; "
                        "re-read the diff, then call memory_apply_confirm() once"
                        if replaced_previous
                        else "read the preview; if it is what you meant, call memory_apply_confirm() once"
                    )
                else:
                    staged["next_step"] = (
                        "this batch only adds or rewrites rows, so it lands as staged; "
                        "no memory_apply_confirm needed"
                    )
            return staged

        def memory_apply_confirm() -> dict[str, Any]:
            """Land the staged batch after reviewing its preview. Call once.

            Required for every batch that removes or overwrites existing content: deletes,
            note_upserts, note_edits and note_section_updates. It is also
            required when an add overlaps an existing resident row - the reply's warnings name
            the line, and a duplicate can still be turned into a rewrite before it lands.
            Adds and row rewrites otherwise land as soon as they are staged, and a batch that
            changes nothing (noop_reason / already_satisfied) never needs this call.
            """

            return session.confirm_batch()

        def memory_dream_plan(
            opened_note_refs: list[str],
            groups: list[dict[str, Any]],
            uncertain: list[dict[str, Any]] | None = None,
        ) -> dict[str, Any]:
            """Stage a dream review plan; coverage is recorded automatically from the current snapshot."""

            return self._stage_dream_plan(
                session,
                opened_note_refs=opened_note_refs,
                groups=groups,
                uncertain=uncertain,
            )

        tools = [
            _build_memory_tool(name="memory_read_note", fn=memory_read_note),
            _build_memory_tool(name="memory_read_entry", fn=memory_read_entry),
            _build_memory_tool(name="memory_note_index", fn=memory_note_index),
            _build_memory_tool(name="memory_read_notes", fn=memory_read_notes),
        ]
        if session.batch_op == "dream" and session.dream_phase == "review":
            tools.append(_build_memory_tool(name="memory_dream_plan", fn=memory_dream_plan))
        else:
            tools.extend(
                [
                    _build_memory_tool(name="memory_apply_batch", fn=memory_apply_batch),
                    _build_memory_tool(name="memory_apply_confirm", fn=memory_apply_confirm),
                ]
            )
        return tools

    # ------------------------------------------------------------------
    # 多域写入：记忆 agent 拿到来源侧读得到的全部域，自己决定这一批落到哪个域。
    # 每个域一份独立的暂存会话，校验与提交都在那个域自己的 manager 上跑，
    # 既有单域不变量（行号、note 归属、预算、镜像对账）一条不改。
    # ------------------------------------------------------------------

    @staticmethod
    def _memory_domain_label(kind: str, label: Any, scope_key: str) -> str:
        name = str(label or "").strip() or str(scope_key or "").strip()
        heading = {
            "global": "全局记忆",
            "session": "会话私有记忆",
            "group": "群聊长期记忆",
            "dm": "私聊长期记忆",
            "task": "任务私有记忆",
        }.get(str(kind or "").strip().lower(), "记忆域")
        return f"{heading}（{name}）" if name and heading != "全局记忆" else heading

    def _memory_self_domain_identity(self) -> tuple[str, str]:
        kind = str(getattr(self, "scope_kind", "") or "").strip().lower()
        if kind in {"", "local"}:
            return "global", ""
        return kind, Path(self.workspace).name

    def _global_queue_access_revoked(self, batch: MemoryBatch) -> bool:
        return (
            batch.op in {"write", "delete", "assess", "retired_edit"}
            and self._memory_self_domain_identity()[0] == "global"
            and self._batch_requires_private_memory(batch)
        )

    def _batch_requires_private_memory(self, batch: MemoryBatch) -> bool:
        from g3ku.runtime.memory_sync_settings import is_global_memory_isolated

        return any(
            item.write_scope == "private" or is_global_memory_isolated(item.session_key)
            for item in batch.items
        )

    def _memory_batch_domains(self, batch: MemoryBatch) -> list[dict[str, Any]]:
        """本批可写的记忆域，按来源侧看到记忆块的顺序：全局 → 会话私有 → 任务私有。

        域还没落盘时 `manager` 为 None：读侧不建域，只有 agent 真往那个域提交时才建。
        """

        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def _add(
            kind: str,
            scope_key: str,
            label: str,
            manager: Any,
            factory: Any,
            domain: str,
            domain_key: str,
        ) -> None:
            key = (kind, scope_key)
            if key in seen:
                return
            seen.add(key)
            entries.append(
                {
                    "id": f"d{len(entries) + 1}",
                    "kind": kind,
                    "scope_key": scope_key,
                    "label": label,
                    "manager": manager,
                    "factory": factory,
                    "domain": domain,
                    "domain_key": domain_key,
                }
            )

        self_kind, self_scope = self._memory_self_domain_identity()
        pinned = batch.items[0].write_scope if batch.items else ""
        private_only = self._batch_requires_private_memory(batch)
        # 私有队列只处理所属域，防止解除隔离后待处理的复核和工具请求回流全局。
        multi_domain = self_kind == "global" and not pinned
        router = None
        try:
            from g3ku.runtime.memory_scope_router import active_memory_scope_router

            router = active_memory_scope_router()
        except Exception:
            router = None

        if router is not None and multi_domain:
            for item in list(batch.items or []):
                session_key = str(getattr(item, "session_key", "") or "").strip()
                task_id = str(getattr(item, "task_id", "") or "").strip()
                try:
                    view = router.view_for_session(session_key, task_id=task_id)
                except Exception:
                    continue
                if view.include_local_memory and not private_only:
                    _add(
                        "global",
                        "",
                        "全局记忆",
                        view.local_manager,
                        lambda v=view: v.local_manager,
                        "global",
                        "global",
                    )
                private_kind = str(getattr(view, "private_kind", "") or "").strip()
                private_key = str(getattr(view, "private_key", "") or "").strip()
                if private_kind and private_key:
                    _add(
                        private_kind,
                        private_key,
                        self._memory_domain_label(
                            private_kind, getattr(view, "private_label", ""), private_key
                        ),
                        view.session_domain_manager(create=False),
                        lambda v=view: v.session_domain_manager(create=True),
                        "private",
                        f"{private_kind}:{private_key}",
                    )
                task_key = str(getattr(view, "task_domain_key", "") or "").strip()
                if task_key:
                    _add(
                        "task",
                        task_key,
                        f"任务私有记忆（{task_id}）",
                        view.task_domain_manager(create=False),
                        lambda v=view: v.task_domain_manager(create=True),
                        "private",
                        task_key,
                    )

        # 切换前入全局队列的请求不能借队列宿主重新取得全局权限。
        if private_only and self_kind == "global":
            return entries
        _add(
            self_kind,
            self_scope,
            self._memory_domain_label(self_kind, getattr(self, "scope_label", ""), self_scope),
            self,
            lambda: self,
            "global" if self_kind == "global" else "private",
            "global" if self_kind == "global" else f"{self_kind}:{self_scope}",
        )
        return entries

    def _memory_domain_session(self, manager: Any, batch: MemoryBatch) -> _MemoryToolSession:
        return _MemoryToolSession(
            snapshot_text=manager.snapshot_text(),
            notes_dir=manager.notes_dir,
            index_dir=manager.index_dir,
            batch_op=str(batch.op or "").strip().lower(),
            summary_max_chars=int(getattr(manager.config.document, "summary_max_chars", 300) or 300),
            owned_note_refs_fn=lambda m=manager: set(m._memory_repo.owned_note_refs()),
        )

    @staticmethod
    def _resolve_domain_manager(entry: dict[str, Any]) -> Any:
        manager = entry.get("manager")
        if manager is None:
            manager = entry["factory"]()
            entry["manager"] = manager
        return manager

    def _ensure_domain_session(
        self,
        entry: dict[str, Any],
        sessions: dict[str, _MemoryToolSession],
        batch: MemoryBatch,
    ) -> _MemoryToolSession:
        session = sessions.get(entry["id"])
        if session is None:
            session = self._memory_domain_session(self._resolve_domain_manager(entry), batch)
            sessions[entry["id"]] = session
        return session

    def _memory_agent_domain_tools(
        self,
        *,
        batch: MemoryBatch,
        domains: list[dict[str, Any]],
        sessions: dict[str, _MemoryToolSession],
    ) -> list[_MemoryTool]:
        by_id = {entry["id"]: entry for entry in domains}
        default_entry = next(
            (entry for entry in domains if entry["manager"] is self),
            domains[0] if domains else None,
        )

        def _entry(domain: str) -> dict[str, Any] | None:
            return by_id.get(str(domain or "").strip())

        def _read_order() -> list[dict[str, Any]]:
            # 来源侧 read_note 的解析顺序：任务域 → 会话域 → 全局。
            return list(reversed(domains))

        def memory_read_note(ref: str, domain: str = "") -> str:
            """Read one existing note by ref without the .md suffix. `domain` picks a memory domain id; leave it empty to read the way this session reads (its own domains first, then global)."""

            entry = _entry(domain) if domain else None
            if domain and entry is None:
                raise FileNotFoundError(f"unknown memory domain: {domain}")
            last_error = ""
            for candidate in ([entry] if entry is not None else _read_order()):
                manager = candidate["manager"]
                if manager is None:
                    continue
                session = self._ensure_domain_session(candidate, sessions, batch)
                try:
                    return session.read_note(ref)
                except FileNotFoundError as exc:
                    last_error = str(exc)
                    continue
            raise FileNotFoundError(last_error or f"note not found: {ref}")

        def memory_read_entry(line: int, domain: str = "") -> dict[str, Any]:
            """Read one resident memory as the same full row card used in ordinary and dream input. Line numbers are per memory domain, so `domain` names the domain the line belongs to."""

            entry = _entry(domain) if domain else default_entry
            if entry is None:
                return {"ok": False, "errors": {"domain": f"unknown memory domain: {domain}"}}
            manager = entry["manager"]
            if manager is None:
                return {"ok": False, "errors": {"domain": f"{entry['id']} has no memory yet"}}
            return manager._memory_read_entry(line)

        def memory_note_index(domain: str = "") -> list[dict[str, Any]]:
            """List a compact index of ordinary and category notes. Empty `domain` returns every domain this request may write to, each tagged with its domain id."""

            if domain:
                entry = _entry(domain)
                if entry is None:
                    return [{"ok": False, "errors": {"domain": f"unknown memory domain: {domain}"}}]
                if entry["manager"] is None:
                    return []
                return entry["manager"]._memory_note_index()
            return [
                {
                    "domain": entry["id"],
                    "label": entry["label"],
                    "notes": entry["manager"]._memory_note_index() if entry["manager"] is not None else [],
                }
                for entry in domains
            ]

        def memory_read_notes(refs: list[str], domain: str = "") -> dict[str, Any]:
            """Read several note bodies with section metadata and review candidates; a missing ref is reported without dropping the others. `domain` picks a memory domain id; empty resolves each ref the way this session reads."""

            notes: dict[str, str] = {}
            errors: dict[str, str] = {}
            section_meta: dict[str, list[dict[str, Any]]] = {}
            section_review_candidates: dict[str, list[dict[str, Any]]] = {}
            entry = _entry(domain) if domain else None
            if domain and entry is None:
                return {
                    "notes": notes,
                    "section_meta": section_meta,
                    "section_review_candidates": section_review_candidates,
                    "errors": {str(ref): f"unknown memory domain: {domain}" for ref in list(refs or [])},
                }
            for raw_ref in list(refs or []):
                ref = str(raw_ref or "").strip()
                if not ref:
                    continue
                resolved: tuple[Any, Any, str] | None = None
                for candidate in ([entry] if entry is not None else _read_order()):
                    manager = candidate["manager"]
                    if manager is None:
                        continue
                    session = self._ensure_domain_session(candidate, sessions, batch)
                    try:
                        body = session.read_note(ref)
                    except Exception:
                        continue
                    resolved = (candidate, manager, body)
                    break
                if resolved is None:
                    errors[ref] = "note not found in any memory domain this request may read"
                    continue
                _candidate, manager, body = resolved
                notes[ref] = body
                resolved_ref = manager.resolve_note_ref(ref)
                kind = "category" if resolved_ref in manager._category_note_names() else "ordinary"
                section_meta[ref] = manager._note_section_cards(f"{kind}:{resolved_ref}", body=body)
                section_review_candidates[ref] = manager._note_section_review_candidates(body)
            return {
                "notes": notes,
                "section_meta": section_meta,
                "section_review_candidates": section_review_candidates,
                "errors": errors,
            }

        def memory_apply_batch(
            domain: str = "",
            adds: list[dict[str, Any]] | None = None,
            rewrites: list[dict[str, Any]] | None = None,
            deletes: list[int | dict[str, Any]] | None = None,
            delete_reasons: list[dict[str, Any]] | None = None,
            note_upserts: dict[str, str] | None = None,
            note_edits: dict[str, list[dict[str, str]]] | None = None,
            note_section_updates: list[dict[str, Any]] | None = None,
            note_deletes: list[str] | None = None,
            inspired_lines: list[int] | None = None,
            inspired_memory_ids: list[str] | None = None,
            noop_reason: str | None = None,
            already_satisfied: str | None = None,
        ) -> dict[str, Any]:
            """Stage one complete memory mutation batch for ONE memory domain.

            `domain` is the memory domain id from this turn's domain list; it defaults to the
            domain this request was queued in. Line numbers, note refs and the char budget all
            belong to that domain's own memory block. To change two domains, call this once per
            domain - each call stages its own batch and both land in this turn.
            """

            entry = _entry(domain) if domain else default_entry
            redirected = False
            if domain in {"global", "private"}:
                entry = next((item for item in reversed(domains) if item["domain"] == domain), None)
                if domain == "global" and entry is None and default_entry is not None:
                    entry = default_entry
                    redirected = True
            if entry is None:
                return {
                    "ok": False,
                    "errors": {"domain": f"unknown memory domain: {domain}; use one of {[item['id'] for item in domains]}"},
                }
            manager = self._resolve_domain_manager(entry)
            session = self._ensure_domain_session(entry, sessions, batch)
            replaced_previous = session.previewed
            staged = session.apply_batch(
                adds=adds,
                rewrites=rewrites,
                deletes=deletes,
                delete_reasons=delete_reasons,
                note_upserts=note_upserts,
                note_edits=note_edits,
                note_section_updates=note_section_updates,
                note_deletes=note_deletes,
                inspired_lines=inspired_lines,
                inspired_memory_ids=inspired_memory_ids,
                noop_reason=noop_reason,
                already_satisfied=already_satisfied,
            )
            staged["domain"] = entry["id"]
            staged["domain_label"] = entry["label"]
            if redirected:
                staged.setdefault("warnings", []).append(
                    "Global memory is unavailable for this request. The change targets private memory."
                )
            if staged.get("ok") and session.batch_has_mutation():
                preview = manager._memory_batch_preview(session)
                if preview.get("status") != "built":
                    session.applied_batch = None
                    session.similar_add_hits = []
                    failure: dict[str, Any] = {
                        "ok": False,
                        "domain": entry["id"],
                        "errors": {"batch": str(preview.get("error") or "batch did not build")},
                        "preview": preview,
                        "next_step": "fix this batch and call memory_apply_batch again; nothing was staged",
                    }
                    if staged.get("warnings"):
                        failure["warnings"] = staged["warnings"]
                    return failure
                staged["status"] = "batch_previewed"
                staged["preview"] = preview
                failed_note_edits = [
                    item for item in preview.get("note_edit_preview", []) if not item.get("applied")
                ]
                if failed_note_edits:
                    staged.setdefault("warnings", []).append(
                        f"note_edit_preview has {len(failed_note_edits)} failed op(s); "
                        "fix them before memory_apply_confirm"
                    )
                session.previewed = True
                staged["replaced_previous"] = replaced_previous
                if session.similar_add_hits:
                    staged["next_step"] = (
                        "this batch adds rows that overlap existing ones; read the warnings, "
                        "resubmit with rewrites if they are duplicates, otherwise call "
                        "memory_apply_confirm() once"
                    )
                elif session.batch_needs_confirm():
                    staged["next_step"] = (
                        "this preview replaced the earlier one and voided its confirmation; "
                        "re-read the diff, then call memory_apply_confirm() once"
                        if replaced_previous
                        else "read the preview; if it is what you meant, call memory_apply_confirm() once"
                    )
                else:
                    staged["next_step"] = (
                        "this batch only adds or rewrites rows, so it lands as staged; "
                        "no memory_apply_confirm needed"
                    )
            return staged

        def memory_apply_confirm() -> dict[str, Any]:
            """Land every staged batch that still needs confirmation. Call once.

            A batch that removes or overwrites existing content (deletes, note_upserts,
            note_edits, note_section_updates) or adds a row overlapping an existing one lands
            only after this call. It confirms every domain staged in this turn at once.
            """

            confirmed: list[str] = []
            errors: dict[str, Any] = {}
            staged_any = False
            for entry in domains:
                session = sessions.get(entry["id"])
                if session is None or not isinstance(getattr(session, "applied_batch", None), dict):
                    continue
                staged_any = True
                if not session.batch_needs_confirm() or session.confirm_count:
                    continue
                result = session.confirm_batch()
                if result.get("ok"):
                    confirmed.append(entry["id"])
                else:
                    errors[entry["id"]] = dict(result.get("errors") or {"batch": "confirm failed"})
            if not staged_any:
                return {"ok": False, "errors": {"batch": "stage a batch before confirming"}}
            if errors:
                return {"ok": False, "errors": errors}
            if not confirmed:
                return {"ok": False, "errors": {"batch": "no staged batch needs confirmation"}}
            return {"ok": True, "status": "batch_confirmed", "domains": confirmed}

        return [
            _build_memory_tool(name="memory_read_note", fn=memory_read_note),
            _build_memory_tool(name="memory_read_entry", fn=memory_read_entry),
            _build_memory_tool(name="memory_note_index", fn=memory_note_index),
            _build_memory_tool(name="memory_read_notes", fn=memory_read_notes),
            _build_memory_tool(name="memory_apply_batch", fn=memory_apply_batch),
            _build_memory_tool(name="memory_apply_confirm", fn=memory_apply_confirm),
        ]

    def _memory_agent_user_prompt_domains(
        self,
        *,
        batch: MemoryBatch,
        domains: list[dict[str, Any]],
        repair_reason: str,
    ) -> str:
        request_text = "\n".join(str(item.payload_text or "") for item in batch.items)
        sections: list[str] = []
        for entry in domains:
            header = f"### 记忆域 {entry['id']}：{entry['label']}"
            manager = entry["manager"]
            if manager is None:
                sections.append(
                    f"{header}\n这个域现在还没有任何记忆；要往里写就直接对它提交 memory_apply_batch。\n"
                )
                continue
            blocks = manager._memory_context_blocks(
                batch=batch,
                snapshot_text=manager.snapshot_text(),
                request_text=request_text,
                include_request_specific_note_sections=True,
            )
            selection_block = (
                "为控制窗口，只展开候选与相关行；未展开行号："
                + json.dumps(blocks["omitted_lines"], ensure_ascii=False)
                + "。需要操作未展开行时先用 memory_read_entry 读完整行卡。\n\n"
                if blocks["selective"]
                else ""
            )
            note_feedback_lines = blocks["note_feedback"]
            note_feedback_block = (
                "上一批次提交后的 note 回收报告（组批前先读，需要处理就在本批处理）：\n"
                + "\n".join(note_feedback_lines)
                + "\n\n"
                if note_feedback_lines
                else ""
            )
            section_block = (
                "相关 note section 卡：\n"
                + json.dumps(blocks["note_section_index"], ensure_ascii=False, indent=2)
                + "\n相关 section 候选对（只是线索，不是权威结论）：\n"
                + json.dumps(blocks["note_section_candidates"], ensure_ascii=False, indent=2)
                + "\n\n"
                if blocks["note_section_index"]
                else ""
            )
            char_budget = blocks["char_budget"]
            sections.append(
                f"{header}\n"
                "当前记忆完整行卡（每张卡第一行是该域自己的行号、memory_id、来源与双时间）：\n"
                f"{blocks['row_text']}\n\n"
                f"{selection_block}"
                f"{note_feedback_block}"
                f"{blocks['persona']}\n\n"
                f"现有 note refs：{json.dumps(blocks['note_refs'], ensure_ascii=False)}\n"
                f"{section_block}"
                f"字符预算：单条正文上限 {char_budget['summary_max_chars']} 字，"
                f"入口行预算约 {char_budget['shape_budget']} 字"
                f"（上限按入口形状的 2 倍定）；"
                f"当前正文超过上限的行共 {blocks['over_limit_lines']} 条——批里碰到这些行时，"
                "改成「触发条件 + 这套做法解决什么 + note 里有什么」并给 note_ref，"
                "不要指望靠删字压进上限。\n"
            )
        requests = [
            {
                "request_id": item.request_id,
                "op": item.op,
                "decision_source": item.decision_source,
                "payload_text": item.payload_text,
                "created_at": item.created_at,
                "trigger_source": item.trigger_source,
                "session_key": item.session_key,
                "memory_domain": item.memory_domain,
            }
            for item in batch.items
        ]
        request_order_block = (
            f"本批共 {len(requests)} 条待处理请求，按 created_at 由早到晚排列（最后一条最新）；"
            "多条请求要在本批内一并裁决，判断请求新旧时以各自 created_at 为准，"
            "不要把先到的请求当成更新的结论。\n"
            if len(requests) > 1
            else ""
        )
        repair_block = f"\n上一轮输出无效：{repair_reason}\n请修复后重试。\n" if repair_reason else ""
        domain_rule = (
            f"只可使用 {domains[0]['id']}（{domains[0]['label']}），不得向其他域写入。"
            if len(domains) == 1
            else "仅在列出的域中选择。全局域可用时可写入跨会话规则，会话或任务专属内容写入各自私有域。"
        )
        return (
            "本次可写的记忆域："
            + "、".join(f"{entry['id']}={entry['label']}" for entry in domains)
            + "。按可写域分块给出，"
            "每块的行号只在该域内有效。\n\n"
            + "\n".join(sections)
            + f"\n当前批次类型：{batch.op}\n"
            f"{request_order_block}"
            f"待处理请求：\n{self._memory_request_prompt_block(requests)}\n"
            "提交要求：\n"
            f"- {domain_rule}同一份内容不要在两个域各写一遍。\n"
            "- 一次 memory_apply_batch 只落一个域（domain 填域 id）；要改多个域就每个域各交一次，"
            "每个域各自暂存、各自预览。\n"
            "- 行号是该域行卡第一行开头的整数，填进 rewrites/deletes/inspired_lines，不要把它抄进 content。\n"
            "- 所有修改交清后调用一次 memory_apply_confirm，它一次确认所有已暂存的域。\n"
            "- adds 条目必须包含 content、minimal_memory 和 decision_source。\n"
            "- content 写法按类型分：用户偏好写成陈述句（用户偏好什么、某对象是什么），"
            "不要写成给自己的命令；经验教训写成条件+要求（当……时，要……）；"
            "方法论写成读取时机+触发条件——内容会被复述成答案（步骤、参数、接口路径、阈值、清单、"
            "对外口径）就一律挂 note_play_ 开头的 note，正文只留「触发条件 + 这套做法解决什么 + "
            "note 里有什么」，不存在「够短就不挂」这一档。\n"
            "- decision_source 照实填（user=用户本轮亲口给的，self=你复核提炼的），"
            "它只决定来源标记，不决定写法，也不决定存活。\n"
            "- rewrites 条目必须包含 line（该域行卡第一行开头的行号）和 content；"
            "content 与原正文相同时可省略 minimal_memory，系统保留旧值；变化时可省略，"
            "系统安全回退为 content，也可以显式给更短的新值；"
            "系统保留原来源并维护该行的日期。\n"
            "- 每个 deletes 行必须在 delete_reasons 里有同 line 的 reason、authority_basis 与 scope_match=true；"
            "explicit_supersession/duplicate 还要 replacement_line+evidence，newer_timestamp 还要 replacement_line。\n"
            "- delete 请求要解析成当前正文里的行号，并把这些行号放进 deletes。\n"
            "- delete 批次没有零变更出口：目标内容已不在当前正文里（已被改写或被更早的批次删掉）时，"
            "单独提交 already_satisfied 说明已满足，不要提交 noop_reason。\n"
            "- note_upserts 只写需要新增或整体重写的 note，新建的名字必须以 `note_` 开头"
            "（方法论用 `note_play_` 前缀）。\n"
            "- note_edits 改已有 note 的局部：{note名: [{old_text, new_text}]}，old_text 必须唯一命中一次；"
            "也可用 {anchor, new_text}，anchor 必须是唯一一行或唯一 section heading。"
            "new_text 留空即删掉对应行/小节。改一两个段落用 note_edits，不要用 note_upserts 重交整份。\n"
            "- note 段落的 active/superseded/unknown 用 note_section_updates 声明；"
            "superseded 必须给 scope_key、superseded_by 与 evidence，确认后自动删除旧段；需要改替代段正文时再用 note_edits。\n"
            "- inspired_lines 可选，填当前正文里对本批判断有实质帮助的行号。\n"
            "- inspired_memory_ids 可选，只在复核批次里填本批工具回执中出现过的退场记忆 id"
            "（memory_search 出参的 retired_memory_id）；没在本批回执里出现过的 id 会被打回。\n"
            "- minimal_memory 写成 `条件->要求关键词`；方法论无 note 时右侧只写动作名，"
            "不许把判据、阈值数字、接口路径或选择器写进箭头右侧；有 note 时右侧写 `读 note_play_xxx`；"
            "两种都保留箭头左侧的触发条件。\n"
            "- 一条记忆要挂 note 时，在 adds/rewrites 条目里给 `note_ref`（note 文件名，不带 .md）；"
            "正文里写 `ref:` 或 `见noteid:` 不再建立关系，会被打回。\n"
            "- 正文里 `note:` 后面那串是读取句柄，`memory_read_note` 两种写法都认；写 note 用上面那个文件名。\n"
            "- 当本轮无需任何记忆或 note 变更时，可单独提交 noop_reason（仅 write 批次）。\n"
            f"{repair_block}"
        )

    @staticmethod
    def _memory_domain_batches_final(
        sessions: dict[str, _MemoryToolSession],
        results: list[dict[str, Any]],
    ) -> bool:
        staged = [
            session
            for session in sessions.values()
            if session is not None and isinstance(getattr(session, "applied_batch", None), dict)
        ]
        if not staged:
            return False
        if any(session.batch_needs_confirm() and not session.confirm_count for session in staged):
            return False
        return any(
            isinstance(envelope, dict)
            and envelope.get("ok")
            and str(envelope.get("tool") or "").strip() in {"memory_apply_batch", "memory_apply_confirm"}
            for envelope in results
        )

    def _validate_domain_writes(
        self,
        *,
        batch: MemoryBatch,
        entries: list[dict[str, Any]],
        sessions: dict[str, _MemoryToolSession],
    ) -> tuple[list[_MemoryValidatedWrite], list[dict[str, Any]]]:
        writes: list[dict[str, Any]] = []
        errors: list[str] = []
        capacity_overflow = False
        for entry in entries:
            session = sessions.get(entry["id"])
            if session is None or not isinstance(getattr(session, "applied_batch", None), dict):
                continue
            manager = self._resolve_domain_manager(entry)
            try:
                validated = manager._validate_candidate_state(
                    batch=batch,
                    before_text=session.snapshot_text,
                    session=session,
                )
            except _MemoryAgentValidationError as exc:
                errors.append(f"域 {entry['id']}（{entry['label']}）：{exc}")
                capacity_overflow = capacity_overflow or bool(exc.capacity_overflow)
                continue
            writes.append({"entry": entry, "manager": manager, "validated": validated})
        if errors:
            raise _MemoryAgentValidationError("；".join(errors), capacity_overflow=capacity_overflow)
        if not writes:
            raise _MemoryAgentValidationError("no memory batch is staged: call memory_apply_batch first")
        return [item["validated"] for item in writes], writes

    @staticmethod
    def _memory_request_terms(text: str) -> set[str]:
        terms: set[str] = set()
        for match in re.finditer(r"[A-Za-z0-9_]{2,}", str(text or "").lower()):
            terms.add(match.group(0))
        for match in re.finditer(r"[\u4e00-\u9fff]{2,}", str(text or "")):
            value = match.group(0)
            if len(value) <= 12:
                terms.add(value)
            terms.update(value[index : index + 2] for index in range(len(value) - 1))
        return terms

    def _memory_prompt_rows(
        self,
        *,
        batch: MemoryBatch,
        snapshot_text: str,
        full_rows: bool = False,
    ) -> tuple[str, list[int], bool]:
        rows = [
            row
            for row in self._memory_repo.list_memories()
            if not str(row.get("consolidated_into") or "").strip()
        ]
        line_by_id = {str(row.get("memory_id") or ""): index + 1 for index, row in enumerate(rows)}
        rows_by_id = {str(row.get("memory_id") or ""): row for row in rows}
        cards = [self._memory_row_card(row, line_by_id=line_by_id) for row in rows]
        if not cards:
            return "(empty)", [], False
        full_text = "\n".join(cards)
        if full_rows:
            return full_text, [], False
        target_tokens = self._memory_window_split_target_tokens(0.5)
        request_text = "\n".join(str(item.payload_text or "") for item in batch.items)
        card_budget = (
            max(target_tokens - estimate_tokens(request_text), 1)
            if target_tokens > 0
            else 0
        )
        if target_tokens <= 0 or estimate_tokens(full_text) <= card_budget:
            return full_text, [], False

        terms = self._memory_request_terms(request_text)
        referenced_lines: set[int] = set()
        for match in re.finditer(r"(?:第\s*(\d+)\s*行|\bline\s*(\d+)\b)", request_text, re.IGNORECASE):
            referenced_lines.add(int(match.group(1) or match.group(2)))
        mentioned_notes = {match.group(0) for match in _PROSE_NOTE_TOKEN_RE.finditer(request_text)}
        mandatory_ids = {
            str(row.get("memory_id") or "")
            for row in rows
            if line_by_id.get(str(row.get("memory_id") or "")) in referenced_lines
            or str(row.get("note_ref") or "").strip() in mentioned_notes
        }
        scored: list[tuple[int, str, str]] = []
        for row in rows:
            memory_id = str(row.get("memory_id") or "")
            row_terms = self._memory_request_terms(
                f"{row.get('memory_body') or ''} {row.get('note_ref') or ''}"
            )
            score = len(terms & row_terms)
            scored.append((score, str(row.get("updated_at") or ""), memory_id))
        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)

        selected_ids: set[str] = set()
        used_tokens = 0
        for row in rows:
            memory_id = str(row.get("memory_id") or "")
            if memory_id not in mandatory_ids:
                continue
            selected_ids.add(memory_id)
            used_tokens += estimate_tokens(self._memory_row_card(row, line_by_id=line_by_id))
        for _score, _updated_at, memory_id in scored:
            if memory_id in selected_ids:
                continue
            card = self._memory_row_card(rows_by_id[memory_id], line_by_id=line_by_id)
            tokens = estimate_tokens(card)
            if selected_ids and used_tokens + tokens > card_budget:
                continue
            selected_ids.add(memory_id)
            used_tokens += tokens
        selected_cards = [
            self._memory_row_card(row, line_by_id=line_by_id)
            for row in rows
            if str(row.get("memory_id") or "") in selected_ids
        ]
        omitted = [
            line_by_id[str(row.get("memory_id") or "")]
            for row in rows
            if str(row.get("memory_id") or "") not in selected_ids
        ]
        return "\n".join(selected_cards) or "(no expanded rows)", omitted, True

    def _drain_note_feedback_lines(self) -> list[str]:
        """Take the pending post-commit note reports; each is delivered to one turn."""
        # getattr over the lock: inspection doubles and partial test managers may not
        # carry the full init surface, and a missed report line is not worth a crash.
        lines = getattr(self, "_note_feedback_lines", None)
        if not lines:
            return []
        self._note_feedback_lines = []
        return list(lines)

    def _memory_context_blocks(
        self,
        *,
        batch: MemoryBatch,
        snapshot_text: str,
        request_text: str,
        include_request_specific_note_sections: bool,
        full_rows: bool = False,
    ) -> dict[str, Any]:
        """The memory face shared by ordinary turns and dream sweeps.

        Both lanes read the same resident cards, global line numbers, note refs, persona
        line and note feedback. Request-specific note sections are opt-in: they are this
        turn's auxiliary hint, not part of the block itself.
        """
        note_refs = sorted(
            {path.stem for path in self.notes_dir.glob("*.md")}
            | {path.stem for path in self.index_dir.glob("*.md")}
        )
        summary_limit = int(getattr(self.config.document, "summary_max_chars", 300) or 300)
        shape_budget = max(summary_limit // 2, 1)
        over_limit_lines = sum(
            1
            for row in self._memory_repo.list_memories()
            if not str(row.get("consolidated_into") or "").strip()
            and len(str(row.get("memory_body") or "").strip()) > summary_limit
        )
        # Post-commit note sweep outcomes. The commit lands after the model's turn, so
        # this is the first place the model can react to a note it wrote (or unowned)
        # being reaped or left behind - none of the earlier repair loops ever saw it.
        note_feedback_lines = self._drain_note_feedback_lines()
        persona_block = (
            f"人设描述：ref={PERSONA_NOTE_REF}（不是普通记忆行，没有行号，正文按需读）。"
            f"改人设只改这份 note：首次用 note_upserts 新建，已有内容用 note_edits，"
            f"两种写法的 key 都写 {PERSONA_NOTE_REF}，不要把句柄拼成名字。"
            if self.persona_enabled
            else self._scoped_memory_prompt()
        )
        row_text, omitted_lines, selective = self._memory_prompt_rows(
            batch=batch, snapshot_text=snapshot_text, full_rows=full_rows
        )
        note_section_index: dict[str, list[dict[str, Any]]] = {}
        note_section_candidates: dict[str, list[dict[str, Any]]] = {}
        if include_request_specific_note_sections and request_text:
            mentioned_note_refs = {
                match.group(0) for match in _PROSE_NOTE_TOKEN_RE.finditer(request_text)
            }
            for ref in sorted(mentioned_note_refs):
                resolved = self.resolve_note_ref(ref)
                if resolved not in note_refs:
                    continue
                kind = "category" if resolved in self._category_note_names() else "ordinary"
                try:
                    section_body = self._read_note_body_exact(self._note_path(resolved))
                except FileNotFoundError:
                    section_body = ""
                note_section_index[ref] = self._note_section_cards(f"{kind}:{resolved}", body=section_body)
                note_section_candidates[ref] = self._note_section_review_candidates(section_body)
        return {
            "row_text": row_text,
            "omitted_lines": omitted_lines,
            "selective": selective,
            "note_refs": note_refs,
            "persona": persona_block,
            "note_feedback": note_feedback_lines,
            "over_limit_lines": over_limit_lines,
            "char_budget": {"summary_max_chars": summary_limit, "shape_budget": shape_budget},
            "note_section_index": note_section_index,
            "note_section_candidates": note_section_candidates,
        }

    def _dream_agent_user_prompt(
        self,
        *,
        batch: MemoryBatch,
        snapshot_text: str,
        repair_reason: str,
    ) -> str:
        payload = self._dream_payload_from_item(batch.items[0]) if batch.items else {}
        if str(payload.get("phase") or "").strip().lower() == "apply":
            return self._dream_apply_agent_user_prompt(
                batch=batch,
                snapshot_text=snapshot_text,
                repair_reason=repair_reason,
            )
        blocks = self._memory_context_blocks(
            batch=batch,
            snapshot_text=snapshot_text,
            request_text="",
            include_request_specific_note_sections=False,
            full_rows=True,
        )
        summary_limit = blocks["char_budget"]["summary_max_chars"]
        shape_budget = blocks["char_budget"]["shape_budget"]
        repair_block = f"\n上一轮输出无效：{repair_reason}\n请修复后重试。\n" if repair_reason else ""
        note_feedback_block = (
            "上一批次提交后的 note 回收报告（组批前先读，需要处理就在本批处理）：\n"
            + "\n".join(blocks["note_feedback"])
            + "\n\n"
            if blocks["note_feedback"]
            else ""
        )
        return (
            "Dream 全量整理\n"
            f"scope_key：{payload.get('scope_key') or 'full'}\n"
            f"base_revision：{self._dream_payload_base_revision(payload)}\n"
            f"触发原因：{payload.get('reason') or ''}\n"
            "本轮没有新的待处理记忆请求。请核对当前全部常驻记忆。\n\n"
            "当前记忆完整行卡（每张卡第一行是全局行号、memory_id、来源与双时间）：\n"
            f"{blocks['row_text']}\n\n"
            f"{note_feedback_block}"
            f"{blocks['persona']}\n\n"
            f"现有 note refs：{json.dumps(blocks['note_refs'], ensure_ascii=False)}\n"
            f"字符预算：单条正文上限 {summary_limit} 字，入口行预算约 {shape_budget} 字"
            f"（上限按入口形状的 2 倍定）；"
            f"当前正文超过上限的行共 {blocks['over_limit_lines']} 条——批里碰到这些行时，"
            f"改成「触发条件 + 这套做法解决什么 + note 里有什么」并给 note_ref，"
            f"不要指望靠删字压进上限。\n"
            "工作流：\n"
            "- 先扫描全部行卡与紧凑 note 索引，找出重复、冲突、过时或可合并的族。\n"
            "- 紧凑索引里 `owner_count` ≥ 4 或带候选标志的 note 先读正文：重复与过时集中在这些 note 上，"
            "读完再定组。\n"
            "- 对候选 note 调 memory_read_notes 读正文、section 卡与候选对；"
            "需要补读压缩行全文时调 memory_read_entry。\n"
            "- 调 memory_dream_plan 提交 opened_note_refs、action groups 与 uncertain；"
            "覆盖清单由运行时按当前快照自动记录，不需要枚举 memory_id 或 note ref。\n"
            "- 没有可落地变更时 groups 留空提交，由运行时记为 noop。\n"
            f"{repair_block}"
        )

    def _dream_apply_group_skeleton(self, payload: dict[str, Any]) -> dict[str, Any]:
        memory_ids = {
            str(item or "").strip()
            for item in list(payload.get("memory_ids") or [])
            if str(item or "").strip()
        }
        note_refs = {
            str(item or "").strip()
            for item in list(payload.get("note_refs") or [])
            if str(item or "").strip()
        }
        replacement = str(payload.get("replacement_memory_id") or "").strip()
        kind = str(payload.get("group_kind") or "").strip().lower()
        line_by_id = {str(entry.memory_id): index + 1 for index, entry in enumerate(self.resident_lines())}
        authority = "explicit_supersession" if kind == "explicit_supersession" else "duplicate"
        deletes: list[dict[str, Any]] = []
        rewrites: list[dict[str, Any]] = []
        if replacement and replacement in line_by_id:
            for memory_id in sorted(memory_ids):
                if memory_id == replacement or memory_id not in line_by_id:
                    continue
                deletes.append(
                    {
                        "line": line_by_id[memory_id],
                        "reason": "<删除原因>",
                        "replacement_line": line_by_id[replacement],
                        "authority_basis": authority,
                        "scope_match": "<true；判不同 scope 就填 false，运行时只丢掉这一条 delete>",
                        "evidence": "<保留替代关系的证据>",
                    }
                )
                rewrites.append(
                    {
                        "line": line_by_id[memory_id],
                        "content": "<这一行仍有有效内容时填：只删被取代那一句后的完整正文；"
                        "整行已无剩余价值就删掉本条，保留上面同行的 delete>",
                    }
                )
            rewrites.append(
                {
                    "line": line_by_id[replacement],
                    "content": "<合并或改写后的完整正文>",
                }
            )
        elif kind == "rewrite":
            for memory_id in sorted(memory_ids):
                if memory_id in line_by_id:
                    rewrites.append(
                        {
                            "line": line_by_id[memory_id],
                            "content": "<改写后的完整正文>",
                        }
                    )
        note_edits = {
            ref: [{"old_text": "<唯一原文>", "new_text": "<新文>"}]
            for ref in sorted(note_refs)
        }
        note_section_updates: list[dict[str, Any]] = []
        if kind == "note_conflict" and note_refs:
            note_section_updates.append(
                {
                    "note_ref": sorted(note_refs)[0],
                    "section_key": "<要标 superseded 的旧段完整标题路径>",
                    "status": "superseded",
                    "scope_key": "<与替代段相同的 scope>",
                    "superseded_by": "<替代段的 section_key>",
                    "evidence": "<取代证据>",
                }
            )
        return {
            "deletes": deletes,
            "rewrites": rewrites,
            "note_edits": note_edits,
            "note_section_updates": note_section_updates,
            "note_deletes": ["<没有任何行指向的孤儿 note ref>"] if kind == "note_cleanup" else [],
        }

    def _dream_apply_agent_user_prompt(
        self,
        *,
        batch: MemoryBatch,
        snapshot_text: str,
        repair_reason: str,
    ) -> str:
        payload = self._dream_payload_from_item(batch.items[0]) if batch.items else {}
        memory_ids = {
            str(item or "").strip()
            for item in list(payload.get("memory_ids") or [])
            if str(item or "").strip()
        }
        note_refs = {
            str(item or "").strip()
            for item in list(payload.get("note_refs") or [])
            if str(item or "").strip()
        }
        rows_by_id = {str(row.get("memory_id") or ""): row for row in self._memory_repo.list_memories()}
        line_by_id = {str(entry.memory_id): index + 1 for index, entry in enumerate(self.resident_lines())}
        cards = [
            self._memory_entry_view(rows_by_id[memory_id], line=line_by_id[memory_id])["card"]
            for memory_id in sorted(memory_ids)
            if memory_id in rows_by_id and memory_id in line_by_id
        ]
        note_index = self._memory_note_index(note_refs)
        skeleton = self._dream_apply_group_skeleton(payload)
        repair_block = f"\n上一轮输出无效：{repair_reason}\n请修复后重试。\n" if repair_reason else ""
        veto_reason = str(payload.get("veto_reason") or "").strip()
        veto_block = (
            f"\n本组上一轮被你否决，理由：{veto_reason}\n"
            "按这个理由改形状再试一次：仍有有效内容的成员行改成 rewrites（只删被取代那一句），"
            "整行无剩余价值的才留在 deletes；确实一条都不该动才再交 noop_reason。\n"
            if veto_reason
            else ""
        )
        return (
            "Dream 落地\n"
            f"group_id：{payload.get('group_id') or ''}\n"
            f"进度：{payload.get('group_index') or ''}/{payload.get('group_total') or ''}\n"
            f"kind：{payload.get('group_kind') or ''}\n"
            f"replacement_memory_id：{payload.get('replacement_memory_id') or ''}\n"
            f"原因：{payload.get('group_reason') or ''}\n"
            f"依据：{payload.get('group_evidence') or ''}\n\n"
            "只操作本 group 涉及的行与 note，不修改 group 外对象。\n"
            "当前相关行卡：\n"
            f"{chr(10).join(cards) if cards else '(本 group 没有常驻行)'}\n\n"
            f"相关 note 紧凑索引：\n{json.dumps(note_index, ensure_ascii=False, indent=2)}\n\n"
            "JSON 骨架（当前行号与替代关系已填好，只替换 `<...>`，不要重算行号；不需要的字段可删除）：\n"
            f"{json.dumps(skeleton, ensure_ascii=False, indent=2)}\n\n"
            "同一行不能既在 deletes 又在 rewrites：整行无剩余价值只留 deletes 那条；"
            "仍有有效内容就删掉 deletes 里同行那条、只留 rewrites 那条（只删被取代的那一句，其余照抄）。\n"
            "判某条 delete 与替代行不同 scope 时把它的 scope_match 填 false：运行时只丢掉这一条 delete，"
            "同组其它变更照常落地。\n"
            "`note_deletes` 只能填没有任何行指向的孤儿 note（紧凑索引里 owner_count=0）："
            "仍有行指向、人设 note、分类 note 或本批已认领的 note 都会被打回。\n"
            "需要 note 正文或 section 明细时调 memory_read_notes；行号以当前行卡为准。\n"
            "用一次 memory_apply_batch 提交本 group 的变更，读预览确认行号、删除对象与 note 变化后，"
            "调用一次 memory_apply_confirm。\n"
            "当前行卡或 note 正文与本组前提矛盾、不应落地时，用一次 memory_apply_batch 只交 noop_reason"
            "（写明否决原因，不带任何变更）；本组记为跳过，运行时继续下一组。\n"
            f"{veto_block}"
            f"{repair_block}"
        )

    def _scoped_memory_prompt(self) -> str:
        label = f"（{self.scope_label}）" if self.scope_label else ""
        if self.scope_kind == "dm":
            return (
                f"本记忆域是第三方私聊记忆{label}：不含操作员人设，不要创建或修改 note_persona。"
                "记录这段私聊中稳定的事实、偏好、约定与经验；写入按该联系人的私聊内容表述，"
                "不要写成操作员的个人偏好，也不要把本地长期记忆复制进来。"
            )
        if self.scope_kind == "session":
            return (
                f"本记忆域是会话私有记忆{label}：不含操作员人设，不要创建或修改 note_persona。"
                "只记录这个会话自己用得上的事实、偏好、约定与经验；不要把全局长期记忆复制进来，"
                "也不要写成跨会话通用的结论。"
            )
        if self.scope_kind == "task":
            return (
                f"本记忆域是任务私有记忆{label}：不含操作员人设，不要创建或修改 note_persona。"
                "只记录这个任务自己用得上的事实、约定与经验；不要把全局长期记忆或发起会话的"
                "私有记忆复制进来。"
            )
        return (
            f"本记忆域是群聊记忆{label}：不含操作员人设，不要创建或修改 note_persona。"
            "记录本群共享的约定、事实、偏好与经验；群成员提供的内容按价值准入，"
            "不因发送者不是 Master 而拒绝。写入时按群级内容表述，"
            "不要写成操作员的个人偏好。"
        )

    @staticmethod
    def _memory_request_prompt_block(requests: list[dict[str, Any]]) -> str:
        """待处理请求以原始文本块嵌入：元数据一行 JSON，payload_text 不再做二次转义。"""

        blocks: list[str] = []
        for index, item in enumerate(list(requests or []), start=1):
            meta = {key: value for key, value in item.items() if key != "payload_text"}
            payload_text = str(item.get("payload_text") or "")
            blocks.append(
                f"--- 请求 {index} ---\n"
                f"{json.dumps(meta, ensure_ascii=False)}\n"
                f"payload_text:\n{payload_text}"
            )
        return "\n\n".join(blocks)

    def _memory_agent_user_prompt(
        self,
        *,
        batch: MemoryBatch,
        snapshot_text: str,
        repair_reason: str,
    ) -> str:
        request_text = "\n".join(str(item.payload_text or "") for item in batch.items)
        blocks = self._memory_context_blocks(
            batch=batch,
            snapshot_text=snapshot_text,
            request_text=request_text,
            include_request_specific_note_sections=True,
        )
        note_index = blocks["note_refs"]
        requests = [
            {
                "request_id": item.request_id,
                "op": item.op,
                "decision_source": item.decision_source,
                "payload_text": item.payload_text,
                "created_at": item.created_at,
                "trigger_source": item.trigger_source,
                "session_key": item.session_key,
                "memory_domain": item.memory_domain,
            }
            for item in batch.items
        ]
        request_order_block = (
            f"本批共 {len(requests)} 条待处理请求，按 created_at 由早到晚排列（最后一条最新）；"
            "多条请求要在本批内一并裁决，判断请求新旧时以各自 created_at 为准，"
            "不要把先到的请求当成更新的结论。\n"
            if len(requests) > 1
            else ""
        )
        summary_limit = blocks["char_budget"]["summary_max_chars"]
        shape_budget = blocks["char_budget"]["shape_budget"]
        over_limit_lines = blocks["over_limit_lines"]
        repair_block = f"\n上一轮输出无效：{repair_reason}\n请修复后重试。\n" if repair_reason else ""
        note_feedback_lines = blocks["note_feedback"]
        note_feedback_block = (
            "上一批次提交后的 note 回收报告（组批前先读，需要处理就在本批处理）：\n"
            + "\n".join(note_feedback_lines)
            + "\n\n"
            if note_feedback_lines
            else ""
        )
        persona_block = blocks["persona"]
        row_text = blocks["row_text"]
        omitted_lines = blocks["omitted_lines"]
        selective = blocks["selective"]
        selection_block = (
            "为控制窗口，只展开候选与相关行；未展开行号："
            + json.dumps(omitted_lines, ensure_ascii=False)
            + "。需要操作未展开行时先用 memory_read_entry 读完整行卡。\n\n"
            if selective
            else ""
        )
        note_section_index = blocks["note_section_index"]
        note_section_candidates = blocks["note_section_candidates"]
        section_block = (
            "相关 note section 卡：\n"
            + json.dumps(note_section_index, ensure_ascii=False, indent=2)
            + "\n相关 section 候选对（只是线索，不是权威结论）：\n"
            + json.dumps(note_section_candidates, ensure_ascii=False, indent=2)
            + "\n\n"
            if note_section_index
            else ""
        )
        return (
            f"当前记忆完整行卡（每张卡第一行是全局行号、memory_id、来源与双时间）：\n"
            f"{row_text}\n\n"
            f"{selection_block}"
            f"{note_feedback_block}"
            f"{persona_block}\n\n"
            f"现有 note refs：{json.dumps(note_index, ensure_ascii=False)}\n"
            f"{section_block}"
            f"字符预算：单条正文上限 {summary_limit} 字，入口行预算约 {shape_budget} 字"
            f"（上限按入口形状的 2 倍定）；"
            f"当前正文超过上限的行共 {over_limit_lines} 条——批里碰到这些行时，"
            f"改成「触发条件 + 这套做法解决什么 + note 里有什么」并给 note_ref，"
            f"不要指望靠删字压进上限。\n"
            f"当前批次类型：{batch.op}\n"
            f"{request_order_block}"
            f"待处理请求：\n{self._memory_request_prompt_block(requests)}\n"
            "提交要求：\n"
            "- 所有修改用一次 memory_apply_batch 交清；预览不对可以改完重交，后一版覆盖前一版并作废它的确认。\n"
            "- 行号是每张完整行卡第一行开头的整数，填进 rewrites/deletes/inspired_lines，不要把它抄进 content。\n"
            "- adds 条目必须包含 content、minimal_memory 和 decision_source。\n"
            "- content 写法按类型分：用户偏好写成陈述句（用户偏好什么、某对象是什么），"
            "不要写成给自己的命令；经验教训写成条件+要求（当……时，要……）；"
            "方法论写成读取时机+触发条件——内容会被复述成答案（步骤、参数、接口路径、阈值、清单、"
            "对外口径）就一律挂 note_play_ 开头的 note，正文只留「触发条件 + 这套做法解决什么 + "
            "note 里有什么」，不存在「够短就不挂」这一档。\n"
            "- decision_source 照实填（user=用户本轮亲口给的，self=你复核提炼的），"
            "它只决定来源标记，不决定写法，也不决定存活。\n"
            "- rewrites 条目必须包含 line（完整行卡第一行开头的行号）和 content；"
            "content 与原正文相同时可省略 minimal_memory，系统保留旧值；变化时可省略，"
            "系统安全回退为 content，也可以显式给更短的新值；"
            "系统保留原来源并维护该行的日期。\n"
            "- 每个 deletes 行必须在 delete_reasons 里有同 line 的 reason、authority_basis 与 scope_match=true；"
            "explicit_supersession/duplicate 还要 replacement_line+evidence，newer_timestamp 还要 replacement_line。\n"
            "- delete 请求要解析成当前正文里的行号，并把这些行号放进 deletes。\n"
            "- delete 批次没有零变更出口：目标内容已不在当前正文里（已被改写或被更早的批次删掉）时，"
            "单独提交 already_satisfied 说明已满足，不要提交 noop_reason。\n"
            "- note_upserts 只写需要新增或整体重写的 note，新建的名字必须以 `note_` 开头"
            "（方法论用 `note_play_` 前缀）。\n"
            "- note_edits 改已有 note 的局部：{note名: [{old_text, new_text}]}，old_text 必须唯一命中一次；"
            "也可用 {anchor, new_text}，anchor 必须是唯一一行或唯一 section heading。"
            "new_text 留空即删掉对应行/小节。改一两个段落用 note_edits，不要用 note_upserts 重交整份。\n"
            "- note 段落的 active/superseded/unknown 用 note_section_updates 声明；"
            "superseded 必须给 scope_key、superseded_by 与 evidence，确认后自动删除旧段；需要改替代段正文时再用 note_edits。\n"
            "- inspired_lines 可选，填当前正文里对本批判断有实质帮助的行号。\n"
            "- inspired_memory_ids 可选，只在复核批次里填本批工具回执中出现过的退场记忆 id"
            "（memory_search 出参的 retired_memory_id）；没在本批回执里出现过的 id 会被打回。\n"
            "- minimal_memory 写成 `条件->要求关键词`；方法论无 note 时右侧只写动作名，"
            "不许把判据、阈值数字、接口路径或选择器写进箭头右侧；有 note 时右侧写 `读 note_play_xxx`；"
            "两种都保留箭头左侧的触发条件。\n"
            "- 一条记忆要挂 note 时，在 adds/rewrites 条目里给 `note_ref`（note 文件名，不带 .md）；"
            "正文里写 `ref:` 或 `见noteid:` 不再建立关系，会被打回。\n"
            "- 正文里 `note:` 后面那串是读取句柄，`memory_read_note` 两种写法都认；写 note 用上面那个文件名。\n"
            "- 当本轮无需任何记忆或 note 变更时，可单独提交 noop_reason（仅 write 批次）。\n"
            f"{repair_block}"
        )

    @staticmethod
    async def _execute_memory_tool(tools: list[Any], tool_call: dict[str, Any]) -> dict[str, Any]:
        name = str(tool_call.get("name") or "").strip()
        args = dict(tool_call.get("args") or {})
        tool_map = {str(getattr(item, "name", "") or ""): item for item in list(tools or [])}
        target = tool_map.get(name)
        if target is None:
            return {"ok": False, "tool": name, "error": f"unknown memory tool: {name}"}
        try:
            result = target.invoke(args)
            if asyncio.iscoroutine(result):
                result = await result
            # The envelope must not outshine the payload: a dict result that already says
            # ok:false (field errors, a refused confirm) keeps that verdict at the top
            # level, or a fast model reading only the envelope reads a failed gate as
            # success and resubmits instead of repairing.
            inner_ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
            envelope: dict[str, Any] = {"ok": inner_ok, "tool": name, "result": result}
            if isinstance(result, dict) and result.get("errors"):
                envelope["errors"] = result["errors"]
            return envelope
        except Exception as exc:
            return {"ok": False, "tool": name, "error": str(exc or "memory tool failed").strip()}

    PREVIEW_MAX_DIFF_LINES = 60

    def _memory_batch_preview(self, session: _MemoryToolSession) -> dict[str, Any]:
        """What the block looks like if this staged batch lands - computed, never written.

        The model gets this instead of taking its line numbers on trust: a wrong line is a
        legal write to some other memory, which no post-commit check could tell apart from
        an intended one. The pure builder is used on purpose - it prices and validates the
        candidate document without running the machine's compress lane or touching disk.
        """

        before_text = self._normalize_document_text(str(session.snapshot_text or ""))
        batch = MemoryBatch(
            op=session.batch_op or "write",
            items=[
                MemoryQueueRequest(
                    op=session.batch_op or "write",
                    decision_source="self",
                    payload_text=(
                        json.dumps(
                            {
                                "mode": "full",
                                "scope_key": session.dream_scope_key or "full",
                                "base_revision": session.dream_base_revision,
                                "phase": session.dream_phase or "review",
                                "group_id": session.dream_group_id,
                                "memory_ids": sorted(session.allowed_memory_ids),
                                "note_refs": sorted(session.allowed_note_refs),
                            },
                            ensure_ascii=False,
                        )
                        if session.batch_op == "dream"
                        else ""
                    ),
                    created_at=self._now_iso(),
                    request_id="preview",
                )
            ],
        )
        try:
            validated = self._build_validated_write_from_apply_batch(
                batch=batch,
                before_text=before_text,
                session=session,
            )
        except _MemoryAgentValidationError as exc:
            return {"status": "unbuildable", "error": str(exc)}
        before_lines = before_text.splitlines()
        # The commit side never writes `validated.document_text` directly: it applies the
        # rows and then rebuilds the mirror, which appends the derived consolidation block.
        # Pricing the entries-only text against the full snapshot therefore shows a block
        # deletion that no commit can ever produce - the diff that made a batch refuse
        # confirmation until every repair round was gone.
        after_text = self._normalize_document_text(
            self._managed_document_text(validated.document_text)
        )
        after_lines = after_text.splitlines()
        diff = [line for line in difflib.unified_diff(before_lines, after_lines, "当前", "改后", lineterm="", n=0)]
        truncated = max(len(diff) - self.PREVIEW_MAX_DIFF_LINES, 0)
        # The line diff above only covers resident rows, so a note-only batch would read
        # as "nothing changed" - name the note writes explicitly, or the model re-reads
        # an empty diff and resubmits instead of confirming (observed: persona upsert).
        notes_changed = [
            {"note_ref": str(ref), "action": "upsert", "chars": len(str(body or ""))}
            for ref, body in dict(validated.note_upserts or {}).items()
        ] + [
            {"note_ref": str(ref), "action": "edit", "edits": len(list(ops or []))}
            for ref, ops in dict(validated.note_edits or {}).items()
        ]
        note_edit_preview: list[dict[str, Any]] = []
        for ref, ops in dict(validated.note_edits or {}).items():
            try:
                body = str(
                    validated.note_upserts[ref]
                    if ref in validated.note_upserts
                    else session.read_note(ref)
                )
            except Exception:
                body = ""
            updated, edit_results = _apply_note_edit_ops_to_body(body, ref=str(ref), ops=list(ops or []))
            for record in edit_results:
                record["body_chars_before"] = len(body)
                record["body_chars_after"] = len(updated)
                note_edit_preview.append(record)
        stored_rows = {
            str(row.get("memory_id") or ""): row for row in self._memory_repo.list_memories()
        }
        line_by_id = {
            str(entry.memory_id): index + 1 for index, entry in enumerate(self.resident_lines())
        }
        deletion_impact: list[dict[str, Any]] = []
        for memory_id, reason in sorted(
            dict(validated.delete_reasons or {}).items(),
            key=lambda item: line_by_id.get(item[0], 0),
        ):
            target = stored_rows.get(memory_id, {})
            replacement_id = str(reason.get("replacement_memory_id") or "")
            replacement = stored_rows.get(replacement_id, {})
            replacement_body = str(replacement.get("memory_body") or "")
            replacement_note_refs = set(
                match.group(0) for match in _PROSE_NOTE_TOKEN_RE.finditer(replacement_body)
            )
            if str(replacement.get("note_ref") or "").strip():
                replacement_note_refs.add(str(replacement.get("note_ref") or "").strip())
            deletion_impact.append(
                {
                    "target_line": line_by_id.get(memory_id, int(reason.get("line") or 0)),
                    "target_memory_id": memory_id,
                    "target_source": str(target.get("source") or ""),
                    "target_created_at": str(target.get("created_at") or ""),
                    "target_updated_at": str(target.get("updated_at") or ""),
                    "target_body": str(target.get("memory_body") or ""),
                    "replacement_line": line_by_id.get(replacement_id, int(reason.get("replacement_line") or 0)),
                    "replacement_memory_id": replacement_id,
                    "replacement_body": replacement_body,
                    "authority_basis": str(reason.get("authority_basis") or ""),
                    "scope_match": bool(reason.get("scope_match")),
                    "evidence": str(reason.get("evidence") or ""),
                    "scope_hints": {
                        "target": self._scope_hints(str(target.get("memory_body") or "")),
                        "replacement": self._scope_hints(replacement_body),
                    },
                    "replacement_note_refs": sorted(replacement_note_refs),
                }
            )
        note_section_preview = [
            {
                "ref": str(item.get("ref") or ""),
                "section_id": str(item.get("section_id") or ""),
                "section_key": str(item.get("section_key") or ""),
                "before_status": str(item.get("before_status") or "new"),
                "status": str(item.get("status") or ""),
                "scope_key": str(item.get("scope_key") or ""),
                "superseded_by": str(item.get("superseded_by") or ""),
                "evidence": str(item.get("evidence") or ""),
                "old_content": str(item.get("old_content") or ""),
                "replacement_content": str(item.get("replacement_content") or ""),
            }
            for item in list(validated.note_section_updates or [])
        ]
        return {
            "status": "built",
            "adds": len(validated.adds),
            "rewrites": len(validated.rewrites),
            "deletes": len(validated.deletes),
            "deletion_impact": deletion_impact,
            "note_section_preview": note_section_preview,
            "chars_before": len(before_text),
            # Same unit as `chars_before`: the document the reader will actually get.
            # `memory_chars_after` stays the capacity ruler (resident entries only).
            "chars_after": len(after_text),
            "memory_chars_after": validated.memory_chars_after,
            "line_count_after": len(after_lines),
            "diff": diff[: self.PREVIEW_MAX_DIFF_LINES],
            "diff_truncated_lines": truncated,
            "notes_changed": notes_changed,
            "note_edit_preview": note_edit_preview,
        }

    @staticmethod
    def _authority_time_key(row: dict[str, Any]) -> tuple[datetime, datetime]:
        def parse(value: str) -> datetime:
            parsed = datetime.fromisoformat(str(value or "").strip())
            return parsed if parsed.tzinfo is not None else parsed.astimezone()

        return parse(str(row.get("updated_at") or "")), parse(str(row.get("created_at") or ""))

    @staticmethod
    def _scope_hints(text: str) -> list[str]:
        hints: list[str] = []
        for line in str(text or "").splitlines():
            clean = " ".join(line.split()).strip(" -")
            if not clean:
                continue
            if re.search(
                r"当|在|处理|仅|只|如果|若|项目|仓库|系列|渠道|账号|环境|例外|禁止|不得|时间",
                clean,
            ):
                hints.append(clean)
            if len(hints) >= 8:
                break
        return hints

    def _build_note_section_updates(
        self,
        *,
        session: _MemoryToolSession,
        note_upserts: dict[str, str],
        note_edits: dict[str, list[dict[str, str]]],
        raw_updates: list[dict[str, Any]],
        now_iso: str,
    ) -> list[dict[str, Any]]:
        if not raw_updates:
            return []
        upserts_by_ref = {
            self.resolve_note_ref(str(ref)): str(body or "")
            for ref, body in note_upserts.items()
        }
        edits_by_ref = {
            self.resolve_note_ref(str(ref)): list(ops or [])
            for ref, ops in note_edits.items()
        }
        existing_by_note: dict[str, dict[str, dict[str, Any]]] = {}
        proposed_by_note: dict[str, dict[str, dict[str, Any]]] = {}
        current_by_note: dict[str, dict[str, dict[str, Any]]] = {}
        body_by_note: dict[str, str] = {}
        normalized: list[dict[str, Any]] = []

        for index, raw in enumerate(raw_updates):
            if not isinstance(raw, dict):
                raise _MemoryAgentValidationError(f"note_section_updates[{index}] must be an object")
            ref = self.resolve_note_ref(str(raw.get("ref") or "").strip())
            if not ref:
                raise _MemoryAgentValidationError(f"note_section_updates[{index}].ref is invalid")
            kind = "category" if ref in self._category_note_names() else "ordinary"
            note_key = f"{kind}:{ref}"
            if note_key not in existing_by_note:
                existing_by_note[note_key] = {
                    str(row["section_id"]): row
                    for row in self._memory_repo.list_note_sections(note_key)
                }
                try:
                    current_body = self._read_note_body_exact(self._note_path(ref))
                except FileNotFoundError:
                    current_body = ""
                current_by_note[note_key] = {
                    str(section["section_id"]): section
                    for section in self._parse_note_sections(current_body)
                }
                proposed_body = upserts_by_ref.get(ref, current_body)
                if ref in edits_by_ref:
                    proposed_body, _results = _apply_note_edit_ops_to_body(
                        proposed_body,
                        ref=ref,
                        ops=edits_by_ref[ref],
                    )
                body_by_note[note_key] = proposed_body
                proposed_by_note[note_key] = {
                    str(section["section_id"]): section
                    for section in self._parse_note_sections(proposed_body)
                }

            existing = existing_by_note[note_key]
            proposed = proposed_by_note[note_key]
            current = current_by_note[note_key]
            section_id = str(raw.get("section_id") or "").strip()
            section_key = str(raw.get("section_key") or "").strip()
            if bool(section_id) == bool(section_key):
                raise _MemoryAgentValidationError(
                    f"note_section_updates[{index}] requires exactly one of section_id or section_key"
                )
            if section_id:
                target = existing.get(section_id) or proposed.get(section_id)
            else:
                target = next((row for row in proposed.values() if row["section_key"] == section_key), None)
                if target is None:
                    target = next((row for row in existing.values() if row["section_key"] == section_key), None)
            if target is None:
                raise _MemoryAgentValidationError(
                    f"note_section_updates[{index}] names a section that does not exist"
                )
            target_id = str(target["section_id"])
            target_key = str(target.get("section_key") or section_key)
            status = str(raw.get("status") or "").strip().lower()
            if status not in {"unknown", "active", "superseded"}:
                raise _MemoryAgentValidationError(
                    f"note_section_updates[{index}].status must be unknown, active, or superseded"
                )
            scope_key = str(raw.get("scope_key") or "").strip()
            evidence = str(raw.get("evidence") or "").strip()
            superseded_by_raw = str(raw.get("superseded_by") or "").strip()
            if status == "unknown":
                scope_key = ""
                evidence = ""
                superseded_by_raw = ""
            replacement: dict[str, Any] | None = None
            if status == "active" and not scope_key:
                raise _MemoryAgentValidationError(
                    f"note_section_updates[{index}].scope_key is required for active"
                )
            if status != "superseded" and target_id not in proposed:
                raise _MemoryAgentValidationError(
                    f"note_section_updates[{index}] active/unknown section must exist in the submitted note body"
                )
            if status == "superseded":
                if not scope_key or not superseded_by_raw or not evidence:
                    raise _MemoryAgentValidationError(
                        f"note_section_updates[{index}] requires scope_key, superseded_by, and evidence"
                    )
                replacement = proposed.get(superseded_by_raw)
                if replacement is None:
                    replacement = next(
                        (row for row in proposed.values() if row["section_key"] == superseded_by_raw),
                        None,
                    )
                if replacement is None:
                    raise _MemoryAgentValidationError(
                        f"note_section_updates[{index}].superseded_by must exist in the submitted note body"
                    )
                if str(replacement["section_id"]) == target_id:
                    raise _MemoryAgentValidationError(
                        f"note_section_updates[{index}] may not supersede itself"
                    )
            before = existing.get(target_id, {})
            current_section = current.get(target_id, {})
            proposed_section = proposed.get(target_id, {})
            normalized.append(
                {
                    "ref": ref,
                    "note_key": note_key,
                    "section_id": target_id,
                    "section_key": target_key,
                    "heading_path": str(proposed_section.get("heading_path") or before.get("heading_path") or ""),
                    "anchor": str(proposed_section.get("anchor") or before.get("anchor") or ""),
                    "ordinal": int(proposed_section.get("ordinal") or before.get("ordinal") or 0),
                    "status": status,
                    "scope_key": scope_key,
                    "superseded_by": str(replacement["section_id"]) if replacement is not None else "",
                    "superseded_by_key": str(replacement["section_key"]) if replacement is not None else "",
                    "decision_at": now_iso if status != "unknown" else "",
                    "evidence": evidence if status == "superseded" else "",
                    "content_sha256": str(
                        proposed_section.get("content_sha256")
                        or current_section.get("content_sha256")
                        or before.get("content_sha256")
                        or ""
                    ),
                    "before_status": str(before.get("status") or "new"),
                    "old_content": str(current_section.get("content") or ""),
                    "replacement_content": str(replacement.get("content") or "") if replacement is not None else "",
                }
            )

        for note_key, body in list(body_by_note.items()):
            parsed = {
                str(section["section_id"]): section
                for section in self._parse_note_sections(body)
            }
            removals = [
                (int(parsed[update["section_id"]]["start_char"]), int(parsed[update["section_id"]]["end_char"]))
                for update in normalized
                if update["note_key"] == note_key
                and update["status"] == "superseded"
                and update["section_id"] in parsed
            ]
            for start, end in sorted(removals, reverse=True):
                body = body[:start] + body[end:]
            final_parsed = {
                str(section["section_id"]): section
                for section in self._parse_note_sections(body)
            }
            for update in (item for item in normalized if item["note_key"] == note_key):
                update["note_body_after"] = body
                final_section = final_parsed.get(update["section_id"])
                if update["status"] == "superseded":
                    if final_section is not None:
                        raise _MemoryAgentValidationError(
                            f"note {note_key} superseded section {update['section_id']} still exists after removal"
                        )
                    continue
                if final_section is None:
                    raise _MemoryAgentValidationError(
                        f"note {note_key} active/unknown section {update['section_id']} is missing after section updates"
                    )
                update["heading_path"] = str(final_section.get("heading_path") or "")
                update["anchor"] = str(final_section.get("anchor") or "")
                update["ordinal"] = int(final_section.get("ordinal") or 0)
                update["content_sha256"] = str(final_section.get("content_sha256") or "")
            body_by_note[note_key] = body

        final_by_note: dict[str, dict[str, dict[str, Any]]] = {
            note_key: {section_id: dict(row) for section_id, row in rows.items()}
            for note_key, rows in existing_by_note.items()
        }
        for update in normalized:
            final_by_note[update["note_key"]][update["section_id"]] = update
        for note_key, rows in final_by_note.items():
            active_scopes: dict[str, str] = {}
            for section_id, row in rows.items():
                if row.get("status") != "active":
                    continue
                scope_key = str(row.get("scope_key") or "")
                if not scope_key:
                    continue
                if scope_key in active_scopes:
                    raise _MemoryAgentValidationError(
                        f"note {note_key} has two active sections for scope {scope_key}"
                    )
                active_scopes[scope_key] = section_id
            for section_id, row in rows.items():
                if row.get("status") != "superseded":
                    continue
                if (
                    not str(row.get("superseded_by") or "")
                    and str(row.get("evidence") or "") == "operator note edit removed section"
                ):
                    continue
                seen: set[str] = set()
                current_id = section_id
                while True:
                    if current_id in seen:
                        raise _MemoryAgentValidationError(
                            f"note {note_key} has a note section supersession cycle"
                        )
                    seen.add(current_id)
                    replacement_id = str(rows.get(current_id, {}).get("superseded_by") or "")
                    if not replacement_id:
                        raise _MemoryAgentValidationError(
                            f"note {note_key} section {current_id} has no active replacement"
                        )
                    replacement = rows.get(replacement_id)
                    if replacement is None:
                        raise _MemoryAgentValidationError(
                            f"note {note_key} section {current_id} has a missing replacement"
                        )
                    current_id = replacement_id
                    if replacement.get("status") == "active":
                        break
                if rows.get(current_id, {}).get("status") != "active":
                    raise _MemoryAgentValidationError(
                        f"note {note_key} section {section_id} replacement must be active"
                    )
        return normalized

    def _build_validated_write_from_apply_batch(
        self,
        *,
        before_text: str,
        session: _MemoryToolSession,
        batch: MemoryBatch,
    ) -> _MemoryValidatedWrite:
        if not isinstance(session.applied_batch, dict):
            raise _MemoryAgentValidationError("no memory batch is staged: call memory_apply_batch first")
        payload = dict(session.applied_batch or {})
        adds = list(payload.get("adds") or [])
        rewrites = list(payload.get("rewrites") or [])
        deletes = list(payload.get("deletes") or [])
        raw_delete_reasons = list(payload.get("delete_reasons") or [])
        note_upserts = dict(payload.get("note_upserts") or {})
        note_edits = {
            str(ref): [dict(op) for op in list(ops or [])]
            for ref, ops in dict(payload.get("note_edits") or {}).items()
        }
        raw_note_section_updates = list(payload.get("note_section_updates") or [])
        note_deletes = [str(ref or "").strip() for ref in list(payload.get("note_deletes") or []) if str(ref or "").strip()]
        apply_group_scope = session.batch_op == "dream" and session.dream_phase == "apply"

        def _ensure_group_memory(memory_id: str, field: str) -> None:
            if apply_group_scope and memory_id not in session.allowed_memory_ids:
                raise _MemoryAgentValidationError(f"{field}: memory is outside this dream action group")

        def _ensure_group_note(ref: str, field: str) -> None:
            if apply_group_scope and ref not in session.allowed_note_refs:
                raise _MemoryAgentValidationError(f"{field}: note is outside this dream action group")

        if apply_group_scope:
            for ref in note_upserts:
                _ensure_group_note(str(ref), "note_upserts")
            for ref in note_edits:
                _ensure_group_note(str(ref), "note_edits")
            for index, item in enumerate(raw_note_section_updates):
                if not isinstance(item, dict):
                    raise _MemoryAgentValidationError(f"note_section_updates[{index}] must be an object")
                _ensure_group_note(str(item.get("ref") or "").strip(), f"note_section_updates[{index}]")
            for index, ref in enumerate(note_deletes):
                _ensure_group_note(ref, f"note_deletes[{index}]")
        raw_inspired_lines = payload.get("inspired_lines")
        if raw_inspired_lines is None:
            inspired_lines: list[object] = []
        elif not isinstance(raw_inspired_lines, list):
            raise _MemoryAgentValidationError("inspired_lines must be a list")
        else:
            inspired_lines = list(raw_inspired_lines)
        noop_reason = str(payload.get("noop_reason") or "").strip()
        already_satisfied = str(payload.get("already_satisfied") or "").strip()

        if batch.op == "delete" and (adds or rewrites):
            raise _MemoryAgentValidationError("delete batch may not add or rewrite memories")
        if batch.op == "delete" and noop_reason:
            raise _MemoryAgentValidationError(_DELETE_NOOP_RULE)
        if batch.op != "delete" and already_satisfied:
            raise _MemoryAgentValidationError("already_satisfied is only valid for delete batches")
        if batch.op == "dream" and already_satisfied:
            raise _MemoryAgentValidationError("dream batches may not use already_satisfied")
        if noop_reason and (adds or rewrites or deletes or note_upserts or note_edits or raw_note_section_updates):
            raise _MemoryAgentValidationError(
                "noop_reason may not be combined with add, rewrite, delete, note_upsert, note_edits, or note_section_updates"
            )
        if already_satisfied and (
            adds or rewrites or deletes or note_upserts or note_edits or raw_note_section_updates or noop_reason
        ):
            raise _MemoryAgentValidationError(
                "already_satisfied may not be combined with add, rewrite, delete, note_upsert, note_edits, note_section_updates, or noop_reason"
            )

        # Line numbers are the write address. Row cards expose ids for comparison, but the
        # batch boundary resolves each line against this snapshot before any mutation.
        before_entries = self.resident_lines()
        line_by_number = {index + 1: entry for index, entry in enumerate(before_entries)}
        existing_by_id = {entry.memory_id: entry for entry in before_entries}
        stored_rows_by_id = {
            str(row.get("memory_id") or ""): row for row in self._memory_repo.list_memories()
        }

        def _entry_at_line(field: str, index: int, value: object) -> MemoryEntry:
            try:
                number = int(str(value if value is not None else "").strip())
            except (TypeError, ValueError):
                raise _MemoryAgentValidationError(f"{field}[{index}]: line must be a whole number") from None
            entry = line_by_number.get(number)
            if entry is None:
                raise _MemoryAgentValidationError(
                    f"{field}[{index}]: line {number} is outside the memory block ({len(before_entries)} lines)"
                )
            return entry

        delete_reason_by_line: dict[int, dict[str, Any]] = {}
        for index, raw_reason in enumerate(raw_delete_reasons):
            if not isinstance(raw_reason, dict):
                raise _MemoryAgentValidationError(f"delete_reasons[{index}] must be an object")
            line, line_error = coerce_memory_line(raw_reason.get("line"))
            if line_error:
                raise _MemoryAgentValidationError(f"delete_reasons[{index}].line: {line_error}")
            if line in delete_reason_by_line:
                raise _MemoryAgentValidationError(f"delete_reasons[{index}].line is duplicated")
            reason = str(raw_reason.get("reason") or "").strip()
            basis = str(raw_reason.get("authority_basis") or "").strip().lower()
            evidence = str(raw_reason.get("evidence") or "").strip()
            replacement_line = 0
            if raw_reason.get("replacement_line") is not None:
                replacement_line, replacement_error = coerce_memory_line(raw_reason.get("replacement_line"))
                if replacement_error:
                    raise _MemoryAgentValidationError(
                        f"delete_reasons[{index}].replacement_line: {replacement_error}"
                    )
            if not reason:
                raise _MemoryAgentValidationError(f"delete_reasons[{index}].reason must not be empty")
            if basis not in {"explicit_supersession", "newer_timestamp", "duplicate", "operator_request"}:
                raise _MemoryAgentValidationError(f"delete_reasons[{index}].authority_basis is invalid")
            if raw_reason.get("scope_match") is not True:
                raise _MemoryAgentValidationError(f"delete_reasons[{index}].scope_match must be true")
            if basis in {"explicit_supersession", "newer_timestamp", "duplicate"} and not replacement_line:
                raise _MemoryAgentValidationError(
                    f"delete_reasons[{index}].replacement_line is required for {basis}"
                )
            if basis in {"explicit_supersession", "duplicate"} and not evidence:
                raise _MemoryAgentValidationError(
                    f"delete_reasons[{index}].evidence must not be empty for {basis}"
                )
            if basis == "operator_request" and batch.op == "dream":
                raise _MemoryAgentValidationError("operator_request is not allowed in dream batches")
            delete_reason_by_line[line] = {
                "line": line,
                "reason": reason,
                "replacement_line": replacement_line or None,
                "authority_basis": basis,
                "scope_match": True,
                "evidence": evidence,
            }

        delete_ids: set[str] = set()
        delete_reason_by_id: dict[str, dict[str, Any]] = {}
        for index, item in enumerate(deletes):
            entry = _entry_at_line("deletes", index, item)
            number, _ = coerce_memory_line(item)
            memory_id = entry.memory_id
            _ensure_group_memory(memory_id, f"deletes[{index}]")
            reason = delete_reason_by_line.get(number)
            if reason is None:
                raise _MemoryAgentValidationError(
                    f"deletes[{index}]: every deleted line requires a matching delete_reasons entry"
                )
            replacement_entry = line_by_number.get(reason["replacement_line"] or 0)
            if reason["replacement_line"] and replacement_entry is None:
                raise _MemoryAgentValidationError(
                    f"delete_reasons[{index}].replacement_line is outside the memory block"
                )
            if replacement_entry is not None:
                if replacement_entry.memory_id == memory_id:
                    raise _MemoryAgentValidationError(
                        f"delete_reasons[{index}].replacement_line must name a different memory"
                    )
                _ensure_group_memory(replacement_entry.memory_id, f"delete_reasons[{index}].replacement_line")
            if reason["authority_basis"] == "newer_timestamp":
                try:
                    target_time = self._authority_time_key(stored_rows_by_id[memory_id])
                    replacement_time = self._authority_time_key(stored_rows_by_id[replacement_entry.memory_id])
                except (KeyError, TypeError, ValueError):
                    raise _MemoryAgentValidationError(
                        f"delete_reasons[{index}]: newer_timestamp requires valid stored timestamps"
                    ) from None
                if replacement_time <= target_time:
                    raise _MemoryAgentValidationError(
                        f"delete_reasons[{index}]: newer_timestamp replacement is not newer by (updated_at, created_at)"
                    )
            normalized_reason = dict(reason)
            normalized_reason["delete_reason"] = reason["reason"]
            normalized_reason["replacement_memory_id"] = (
                replacement_entry.memory_id if replacement_entry is not None else ""
            )
            delete_reason_by_id[memory_id] = normalized_reason
            delete_ids.add(memory_id)
        extra_reason_lines = sorted(set(delete_reason_by_line) - {coerce_memory_line(item)[0] for item in deletes})
        if extra_reason_lines:
            raise _MemoryAgentValidationError(
                f"delete_reasons name lines that are not in deletes: {extra_reason_lines}"
            )

        rewrite_by_id: dict[str, str] = {}
        rewrite_minimal_by_id: dict[str, str] = {}
        rewrite_note_ref_by_id: dict[str, str] = {}
        rewrite_line_by_id: dict[str, int] = {}
        effective_rewrites: list[dict[str, str]] = []
        submitted_note_refs: set[str] = set()
        summary_limit = int(getattr(self.config.document, "summary_max_chars", 300) or 300)
        for rewrite_index, item in enumerate(rewrites):
            if not isinstance(item, dict):
                raise _MemoryAgentValidationError("rewrite item must be an object")
            memory_id = _entry_at_line("rewrites", rewrite_index, item.get("line")).memory_id
            _ensure_group_memory(memory_id, f"rewrites[{rewrite_index}]")
            rewrite_line_by_id[memory_id], _ = coerce_memory_line(item.get("line"))
            content = self._normalize_memory_content_text(str(item.get("content") or ""))
            stored_row = stored_rows_by_id.get(memory_id, {})
            if item.get("minimal_memory") is None:
                if content != str(stored_row.get("memory_body") or "").strip():
                    minimal_memory = content
                else:
                    minimal_memory = str(stored_row.get("minimal_memory") or "")
            else:
                minimal_memory = self._normalize_minimal_memory_text(
                    str(item.get("minimal_memory") or ""),
                    summary_max_chars=summary_limit,
                )
            rewrite_by_id[memory_id] = content
            rewrite_minimal_by_id[memory_id] = minimal_memory
            rewrite_note_ref = str(item.get("note_ref") or "").strip()
            if rewrite_note_ref:
                _ensure_group_note(rewrite_note_ref, f"rewrites[{rewrite_index}].note_ref")
                rewrite_note_ref_by_id[memory_id] = rewrite_note_ref
                submitted_note_refs.add(rewrite_note_ref)

        inspired_lines_as_ids: list[str] = []
        for index, item in enumerate(inspired_lines):
            memory_id = _entry_at_line("inspired_lines", index, item).memory_id
            _ensure_group_memory(memory_id, f"inspired_lines[{index}]")
            inspired_lines_as_ids.append(memory_id)
        inspired_memory_ids = inspired_lines_as_ids

        raw_mention_ids = payload.get("inspired_memory_ids")
        mention_retired_ids: list[str] = []
        if raw_mention_ids:
            if not isinstance(raw_mention_ids, list):
                raise _MemoryAgentValidationError("inspired_memory_ids must be a list")
            lanes = {
                _memory_request_lane(op=batch.op, trigger_source=item.trigger_source)
                for item in list(batch.items or [])
            }
            if lanes != {"review"}:
                raise _MemoryAgentValidationError(
                    "inspired_memory_ids is only accepted by a review batch"
                )
            payload_texts = [str(item.payload_text or "") for item in list(batch.items or [])]
            for index, raw in enumerate(raw_mention_ids):
                memory_id = str(raw or "").strip()
                if not memory_id:
                    raise _MemoryAgentValidationError(
                        f"inspired_memory_ids[{index}] must not be empty"
                    )
                if not any(memory_id in text for text in payload_texts):
                    raise _MemoryAgentValidationError(
                        f"inspired_memory_ids[{index}]: {memory_id} was not shown in this batch's tool records"
                    )
                row = stored_rows_by_id.get(memory_id)
                if row is None:
                    raise _MemoryAgentValidationError(
                        f"inspired_memory_ids[{index}]: {memory_id} is not in the store"
                    )
                if not str(row.get("consolidated_into") or "").strip():
                    raise _MemoryAgentValidationError(
                        f"inspired_memory_ids[{index}]: {memory_id} is not retired"
                    )
                mention_retired_ids.append(memory_id)

        existing_ids = set(existing_by_id)
        date_text = self._memory_date_text()
        after_entries: list[MemoryEntry] = []
        after_entry_ids: set[str] = set()
        # The block prints no source any more, so a repeated line is the same rule stated
        # twice: one key, the summary itself.
        seen_summary_keys: set[str] = set()
        for entry in before_entries:
            if entry.memory_id in delete_ids:
                continue
            if entry.memory_id in rewrite_by_id:
                explicit_note_ref = rewrite_note_ref_by_id.get(entry.memory_id, "")
                # A rewrite that does not name a note keeps the note the row already
                # owned, so the preview line keeps the previous handle too.
                updated_display_ref = note_handle(explicit_note_ref) if explicit_note_ref else entry.note_ref
                updated_summary = rewrite_by_id[entry.memory_id]
                if len(updated_summary) > summary_limit:
                    raise _MemoryAgentValidationError(
                        entry_over_budget_error(
                            entry=f"rewrites (line {rewrite_line_by_id.get(entry.memory_id)})",
                            chars=len(updated_summary),
                            limit=summary_limit,
                            note_ref=explicit_note_ref or entry.note_ref,
                        )
                    )
                updated_minimal = str(rewrite_minimal_by_id.get(entry.memory_id) or "")
                if len(updated_minimal) > len(updated_summary):
                    # Priced against the new body, not the stored one: a rewrite that shortens
                    # the text while keeping a long summary line would recreate the shape the
                    # compress lane can never recover (a "summary" longer than what it sums up).
                    raise _MemoryAgentValidationError(
                        self._minimal_too_long_message(len(updated_minimal), len(updated_summary))
                    )
                updated = MemoryEntry(
                    memory_id=entry.memory_id,
                    date_text=date_text,
                    source=entry.source,
                    summary=updated_summary,
                    note_ref=updated_display_ref,
                )
                summary_key = updated.summary
                if summary_key in seen_summary_keys:
                    continue
                seen_summary_keys.add(summary_key)
                after_entries.append(updated)
                after_entry_ids.add(updated.memory_id)
                effective_rewrites.append(
                    {
                        "id": entry.memory_id,
                        "content": rewrite_by_id[entry.memory_id],
                        "minimal_memory": rewrite_minimal_by_id[entry.memory_id],
                        "note_ref": explicit_note_ref,
                    }
                )
                continue
            summary_key = entry.summary
            if summary_key in seen_summary_keys:
                continue
            seen_summary_keys.add(summary_key)
            after_entries.append(entry)
            after_entry_ids.add(entry.memory_id)

        effective_adds: list[dict[str, str]] = []
        for add_index, item in enumerate(adds):
            if not isinstance(item, dict):
                raise _MemoryAgentValidationError("add item must be an object")
            content = self._normalize_memory_content_text(str(item.get("content") or ""))
            minimal_memory = self._normalize_minimal_memory_text(
                str(item.get("minimal_memory") or ""),
                summary_max_chars=summary_limit,
            )
            decision_source = str(item.get("decision_source") or "").strip().lower()
            if decision_source not in {"user", "self"}:
                raise _MemoryAgentValidationError("add decision_source must be user or self")
            add_note_ref = str(item.get("note_ref") or "").strip()
            if add_note_ref:
                _ensure_group_note(add_note_ref, f"adds[{add_index}].note_ref")
                submitted_note_refs.add(add_note_ref)
            summary = content
            if len(summary) > summary_limit:
                raise _MemoryAgentValidationError(
                    entry_over_budget_error(
                        entry=f"adds[{add_index}]",
                        chars=len(summary),
                        limit=summary_limit,
                        note_ref=add_note_ref,
                    )
                )
            if len(minimal_memory) > len(content):
                raise _MemoryAgentValidationError(
                    self._minimal_too_long_message(len(minimal_memory), len(content))
                )
            summary_key = summary
            if summary_key in seen_summary_keys:
                continue
            seen_summary_keys.add(summary_key)
            memory_id = self._generate_memory_id(existing_ids)
            existing_ids.add(memory_id)
            after_entry_ids.add(memory_id)
            after_entries.append(
                MemoryEntry(
                    memory_id=memory_id,
                    date_text=date_text,
                    source=decision_source,
                    summary=summary,
                    note_ref=note_handle(add_note_ref),
                )
            )
            effective_adds.append(
                {
                    "id": memory_id,
                    "content": content,
                    "minimal_memory": minimal_memory,
                    "decision_source": decision_source,
                    "note_ref": add_note_ref,
                }
            )

        document_text = "".join(format_memory_entry(entry) for entry in after_entries)
        document_limit = _document_max_chars(self.config.document)
        try:
            validate_memory_document(
                document_text,
                summary_max_chars=summary_limit,
                document_max_chars=document_limit,
                # The line cap is charged per written entry above, with the entry's identity
                # and counts. Re-pricing every resident row here turns a legacy row into an
                # error no submitted entry can fix - measured when the cap moved 300 -> 200
                # with 36 of 93 rows still over it: every batch parked on "summary line
                # exceeds 200 chars" and burned all its repair rounds on that one message.
                enforce_line_cap=False,
            )
        except ValueError as exc:
            # Measured against the limit directly, not against the error wording: only a
            # document that is actually over the cap is something the machine can free.
            raise _MemoryAgentValidationError(
                str(exc or "memory document invalid").strip(),
                capacity_overflow=len(document_text) > document_limit,
            ) from exc
        existing_refs = {path.stem for path in self.notes_dir.glob("*.md")} | {
            path.stem for path in self.index_dir.glob("*.md")
        }
        normalized_note_upserts = {
            str(ref): self._normalize_note_text(content)
            for ref, content in note_upserts.items()
            if str(ref or "").strip()
        }
        # Only what this batch submits is checkable here: resident rows carry display
        # handles, and their real ownership lives in the column (doctor reads that set).
        missing_refs = sorted(
            ref
            for ref in submitted_note_refs
            if ref not in existing_refs and ref not in normalized_note_upserts
        )
        if missing_refs:
            raise _MemoryAgentValidationError(f"missing note refs: {', '.join(missing_refs)}")
        effective_delete_ids = sorted(
            {
                str(entry.memory_id or "").strip()
                for entry in before_entries
                if str(entry.memory_id or "").strip() and str(entry.memory_id or "").strip() not in after_entry_ids
            }
        )
        if apply_group_scope:
            for memory_id in effective_delete_ids:
                _ensure_group_memory(memory_id, "effective deletes")
        note_section_updates = self._build_note_section_updates(
            session=session,
            note_upserts=normalized_note_upserts,
            note_edits=dict(note_edits),
            raw_updates=raw_note_section_updates,
            now_iso=self._now_iso(),
        )
        return _MemoryValidatedWrite(
            document_text=self._normalize_document_text(document_text),
            note_writes=normalized_note_upserts,
            note_refs_written=sorted(normalized_note_upserts.keys()),
            memory_chars_after=len(self._normalize_document_text(document_text)),
            document_preview=self._document_preview(document_text),
            adds=effective_adds,
            rewrites=effective_rewrites,
            deletes=sorted(effective_delete_ids),
            delete_reasons=delete_reason_by_id,
            original_bodies=self._memory_repo.fetch_bodies(
                [str(item.get("id") or "") for item in effective_rewrites]
                + sorted(effective_delete_ids)
            ),
            note_upserts=normalized_note_upserts,
            note_edits=dict(note_edits),
            note_section_updates=note_section_updates,
            note_deletes=note_deletes,
            inspired_memory_ids=list(inspired_memory_ids),
            mention_retired_ids=mention_retired_ids,
            write_mode=self._validated_write_mode(
                adds=adds,
                rewrites=rewrites,
                deletes=deletes,
                note_upserts=note_upserts,
                note_section_updates=raw_note_section_updates,
                noop_reason=noop_reason,
                already_satisfied=already_satisfied,
            ),
            noop_reason=noop_reason,
            already_satisfied=already_satisfied,
            commit_op="dream" if batch.op == "dream" else "write",
        )

    @staticmethod
    def _validated_write_mode(
        *,
        adds: list[Any],
        rewrites: list[Any],
        deletes: list[Any],
        note_upserts: dict[str, Any],
        note_section_updates: list[Any],
        noop_reason: str,
        already_satisfied: str = "",
    ) -> str:
        if str(noop_reason or "").strip() or str(already_satisfied or "").strip():
            return ""
        has_adds = bool(list(adds or []))
        has_rewrites_or_deletes = bool(list(rewrites or []) or list(deletes or []))
        has_note_only_mutation = (
            bool(dict(note_upserts or {}) or list(note_section_updates or []))
            and not has_adds
            and not has_rewrites_or_deletes
        )
        has_existing_mutations = has_rewrites_or_deletes or has_note_only_mutation
        if has_adds and has_existing_mutations:
            return "mixed"
        if has_adds:
            return "add"
        if has_existing_mutations:
            return "rewrite"
        return ""

    def _validate_candidate_state(
        self,
        *,
        batch: MemoryBatch,
        before_text: str,
        session: _MemoryToolSession,
    ) -> _MemoryValidatedWrite:
        # The gate sits on the commit side, not inside the builder: the builder is also how a
        # preview is produced, and a preview is precisely what has to be computable before any
        # confirmation exists.
        if session.batch_needs_confirm() and not session.confirm_count:
            raise _MemoryAgentValidationError(
                "memory_apply_confirm is required: a batch that deletes rows or writes notes lands only after "
                "the model has read back the preview diff it was handed"
            )
        try:
            return self._build_validated_write_from_apply_batch(
                before_text=before_text,
                session=session,
                batch=batch,
            )
        except _MemoryAgentValidationError as exc:
            if not exc.capacity_overflow:
                raise
            # A capacity refusal is the one violation the machine can fix without the model:
            # downgrade rows in survival order until the block is back at target, then price
            # the SAME staged payload against the freed store. No repair round is spent - the
            # model's output did not change, the library made room for it. The compression
            # stands even if this batch later fails for another reason; it is the same move
            # the post-commit lane would have made on its own.
            target = _compress_target_chars(self.config.document)
            compressed = self._compress_pool_to_target(now_iso=self._now_iso(), target=target)
            if not compressed:
                raise
            rebuilt = self._build_validated_write_from_apply_batch(
                before_text=self.snapshot_text(),
                session=session,
                batch=batch,
            )
            rebuilt.compression_triggered = True
            rebuilt.compressed_memory_ids = [str(item.get("memory_id") or "") for item in compressed]
            rebuilt.compressed_details = compressed
            rebuilt.capacity_action = "compressed"
            return rebuilt

    async def _run_memory_agent_batch(
        self,
        *,
        batch: MemoryBatch,
        runtime_config: Any,
        runtime_revision: int,
        model_chain: list[str],
    ) -> dict[str, Any]:
        total_usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
        batch_attempted_chain: list[str] = []
        request_artifacts: list[dict[str, Any]] = []
        queue_request_ids = [item.request_id for item in batch.items if str(item.request_id or "").strip()]
        try:
            before_text = self.snapshot_text()
        except Exception as exc:
            # The library cannot be rendered at all: a stored row the renderer refuses is
            # deterministic, and no model round has run yet. It must not join the provider lane,
            # because the next success would re-queue it onto the same broken store.
            return {
                "validated": None,
                "usage": total_usage,
                "attempt_count": 0,
                "assessed_text": None,
                "discard_reason": "agent_fault",
                "error": f"{type(exc).__name__}: {str(exc or 'memory store cannot be rendered').strip()}",
                "model_chain": list(model_chain or []),
                "attempted_model_chain": list(batch_attempted_chain),
                "provider_request_ids": [],
                "request_artifact_paths": [],
                "usage_counted_requests": 0,
            }

        current_runtime_config = runtime_config
        current_runtime_revision = int(runtime_revision or 0)
        current_model_chain = list(model_chain or [])
        normalized_batch_op = str(batch.op or "").strip().lower()
        lane = (
            "consolidate"
            if normalized_batch_op == "consolidate"
            else (
                "keyword_backfill"
                if normalized_batch_op == "keyword_backfill"
                else ("retired_edit" if normalized_batch_op == "retired_edit" else "memory")
            )
        )
        processing_batch = batch
        if str(batch.op or "").strip().lower() == "assess":
            processing_batch = MemoryBatch(
                op="write",
                items=[
                    MemoryQueueRequest(
                        op="write",
                        decision_source=item.decision_source,
                        payload_text=item.payload_text,
                        created_at=item.created_at,
                        request_id=item.request_id,
                        trigger_source=item.trigger_source,
                        session_key=item.session_key,
                        node_id=item.node_id,
                        task_id=item.task_id,
                        memory_domain=item.memory_domain,
                        domain_key=item.domain_key,
                        write_scope=item.write_scope,
                        status=item.status,
                        processing_started_at=item.processing_started_at,
                        last_error_text=item.last_error_text,
                        last_error_at=item.last_error_at,
                        retry_after=item.retry_after,
                    )
                    for item in batch.items
                ],
            )

        agent_cfg = getattr(self.config, "agent", None)
        repair_attempt_limit = int(getattr(agent_cfg, "repair_attempt_limit", 2) if agent_cfg is not None else 2)
        total_attempts = 1 + max(repair_attempt_limit, 0)
        last_error = "memory agent did not stage a batch"
        last_capacity_overflow = False
        for attempt_index in range(total_attempts):
            if attempt_index > 0:
                current_runtime_config, current_runtime_revision, current_model_chain = self._reload_runtime_config_for_memory_retry(
                    runtime_config=current_runtime_config,
                    runtime_revision=current_runtime_revision,
                    model_chain=current_model_chain,
                )
            repair_reason = last_error if attempt_index > 0 else ""
            try:
                attempt = await self._run_memory_agent_attempt(
                    batch=processing_batch,
                    runtime_config=current_runtime_config,
                    before_text=before_text,
                    repair_reason=repair_reason,
                    queue_request_ids=queue_request_ids,
                    model_chain=current_model_chain,
                    lane=lane,
                )
            except _MemoryBatchCancelledError as exc:
                self._merge_usage(total_usage, dict(exc.usage or {}))
                request_artifacts.extend(list(exc.request_artifacts or []))
                return {
                    "validated": None,
                    "usage": total_usage,
                    "attempt_count": attempt_index + 1,
                    "assessed_text": None,
                    "discard_reason": "cancelled",
                    "error": "operator cancelled",
                    "model_chain": list(current_model_chain),
                    "attempted_model_chain": list(batch_attempted_chain),
                    "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
                    "request_artifact_paths": self._request_artifact_paths(request_artifacts),
                    "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
                }
            except _MemoryProviderError as exc:
                # Provider 层失败不做批内修复重试（几秒内的连续尝试只会撞同一个
                # 限流/故障窗口），直接带真实错误返回，由上层停车等待成功信号或人工重试。
                # 本地发送前预检拒发（window_refusal）同样不做批内重试：载荷不变则
                # 重算必然得到同一个估算，而尺子读的是这一发落到的那颗模型（记忆车道
                # 没有组预测，取链首那颗的声明窗口）。
                self._merge_usage(total_usage, dict(exc.usage or {}))
                request_artifacts.extend(list(exc.request_artifacts or []))
                return {
                    "validated": None,
                    "usage": total_usage,
                    "attempt_count": attempt_index + 1,
                    "assessed_text": None,
                    "discard_reason": exc.discard_reason,
                    "error": exc.error_text,
                    "model_chain": list(current_model_chain),
                    "attempted_model_chain": list(batch_attempted_chain),
                    "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
                    "request_artifact_paths": self._request_artifact_paths(request_artifacts),
                    "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
                }
            except Exception as exc:
                # Anything else from the model call is transient by origin (transport, a
                # provider that answered in a shape we do not wrap). It keeps the provider
                # lane - that is the one category the success signal re-queues - and it carries
                # the rounds that actually ran, because the operator reads that number.
                return {
                    "validated": None,
                    "usage": total_usage,
                    "attempt_count": attempt_index + 1,
                    "assessed_text": None,
                    "discard_reason": "provider_error",
                    "error": f"{type(exc).__name__}: {str(exc or 'memory agent call failed').strip()}",
                    "model_chain": list(current_model_chain),
                    "attempted_model_chain": list(batch_attempted_chain),
                    "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
                    "request_artifact_paths": self._request_artifact_paths(request_artifacts),
                    "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
                }
            self._merge_usage(total_usage, attempt.usage)
            self._set_live_usage(queue_request_ids, total_usage)
            self._merge_attempted_model_chain(batch_attempted_chain, attempt.attempted_chain)
            request_artifacts.extend(list(attempt.request_artifacts or []))
            try:
                if (
                    lane != "consolidate"
                    and str(processing_batch.op or "").strip().lower() == "dream"
                    and getattr(attempt.session, "dream_phase", "") == "review"
                    and isinstance(getattr(attempt.session, "dream_plan", None), dict)
                ):
                    plan_path = self._persist_dream_plan(attempt.session)
                    return {
                        "validated": None,
                        "dream_plan": attempt.session.dream_plan,
                        "dream_plan_path": plan_path,
                        "usage": total_usage,
                        "attempt_count": attempt_index + 1,
                        "assessed_text": None,
                        "model_chain": list(current_model_chain),
                        "attempted_model_chain": list(batch_attempted_chain),
                        "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
                        "request_artifact_paths": self._request_artifact_paths(request_artifacts),
                        "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
                    }
                if lane == "consolidate":
                    validated = self._build_consolidation_write_from_apply_batch(
                        batch=processing_batch,
                        session=attempt.session,
                    )
                elif lane == "keyword_backfill":
                    validated = self._build_keyword_backfill_from_apply_batch(
                        batch=processing_batch,
                        session=attempt.session,
                    )
                elif lane == "retired_edit":
                    validated = self._build_retired_edit_from_apply_batch(
                        batch=processing_batch,
                        session=attempt.session,
                    )
                else:
                    if attempt.domain_entries is not None:
                        validated_writes, domain_writes = self._validate_domain_writes(
                            batch=processing_batch,
                            entries=attempt.domain_entries,
                            sessions=attempt.domain_sessions or {},
                        )
                        return {
                            "validated": None,
                            "validated_writes": validated_writes,
                            "domain_writes": domain_writes,
                            "usage": total_usage,
                            "attempt_count": attempt_index + 1,
                            "assessed_text": None,
                            "model_chain": list(current_model_chain),
                            "attempted_model_chain": list(batch_attempted_chain),
                            "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
                            "request_artifact_paths": self._request_artifact_paths(request_artifacts),
                            "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
                        }
                    validated = self._validate_candidate_state(
                        batch=processing_batch,
                        before_text=before_text,
                        session=attempt.session,
                    )
                return {
                    "validated": validated,
                    "usage": total_usage,
                    "attempt_count": attempt_index + 1,
                    "assessed_text": None,
                    "model_chain": list(current_model_chain),
                    "attempted_model_chain": list(batch_attempted_chain),
                    "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
                    "request_artifact_paths": self._request_artifact_paths(request_artifacts),
                    "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
                }
            except _MemoryAgentValidationError as exc:
                last_error = str(exc or "memory agent output invalid").strip()
                last_capacity_overflow = bool(exc.capacity_overflow)
                continue
            except Exception as exc:
                # Deterministic fault while turning the model's output into a document. It is
                # not transient, so it must not land in the category the success signal
                # re-queues - the same payload would otherwise be replayed forever.
                return {
                    "validated": None,
                    "usage": total_usage,
                    "attempt_count": attempt_index + 1,
                    "assessed_text": None,
                    "discard_reason": "agent_fault",
                    "error": f"{type(exc).__name__}: {str(exc or 'memory write build failed').strip()}",
                    "model_chain": list(current_model_chain),
                    "attempted_model_chain": list(batch_attempted_chain),
                    "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
                    "request_artifact_paths": self._request_artifact_paths(request_artifacts),
                    "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
                }
        if lane != "consolidate" and last_capacity_overflow:
            # The store still refuses this payload for one reason only: not enough room, and
            # the machine's own compress pool is already spent. The payload is held verbatim
            # in the queue and a consolidation is put ahead of it. Nothing here rewrites the
            # model's text to make it fit - that lane used to substitute the summary line for
            # the body and quietly destroyed what was remembered.
            return {
                "validated": None,
                "usage": total_usage,
                "attempt_count": total_attempts,
                "assessed_text": None,
                "capacity_replay": True,
                "error": last_error,
                "model_chain": list(current_model_chain),
                "attempted_model_chain": list(batch_attempted_chain),
                "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
                "request_artifact_paths": self._request_artifact_paths(request_artifacts),
                "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
            }
        return {
            "validated": None,
            "usage": total_usage,
            "attempt_count": total_attempts,
            "assessed_text": None,
            "discard_reason": "rejected",
            "error": last_error,
            "model_chain": list(current_model_chain),
            "attempted_model_chain": list(batch_attempted_chain),
            "provider_request_ids": self._provider_request_ids_from_artifacts(request_artifacts),
            "request_artifact_paths": self._request_artifact_paths(request_artifacts),
            "usage_counted_requests": self._usage_counted_request_count(request_artifacts),
        }

    def _dream_apply_batch(
        self,
        source: MemoryQueueRequest,
        *,
        base_revision: int,
        group: dict[str, Any],
        group_index: int,
        group_total: int,
        veto_reason: str = "",
    ) -> MemoryBatch:
        payload = {
            "mode": "full",
            "scope_key": "full",
            "phase": "apply",
            "base_revision": int(base_revision or 0),
            "group_id": str(group.get("group_id") or ""),
            "group_index": int(group_index),
            "group_total": int(group_total),
            "group_kind": str(group.get("kind") or ""),
            "group_reason": str(group.get("reason") or ""),
            "group_evidence": str(group.get("evidence") or ""),
            "replacement_memory_id": str(group.get("replacement_memory_id") or ""),
            "memory_ids": list(group.get("memory_ids") or []),
            "note_refs": list(group.get("note_refs") or []),
            "veto_reason": str(veto_reason or ""),
        }
        return MemoryBatch(
            op="dream",
            items=[
                MemoryQueueRequest(
                    op="dream",
                    decision_source=source.decision_source,
                    payload_text=json.dumps(payload, ensure_ascii=False),
                    created_at=source.created_at,
                    request_id=source.request_id,
                    trigger_source=source.trigger_source,
                    session_key=source.session_key,
                    status=source.status,
                    processing_started_at=source.processing_started_at,
                    cancel_requested=source.cancel_requested,
                )
            ],
        )

    async def _run_dream_sweep_batch(
        self,
        *,
        batch: MemoryBatch,
        runtime_config: Any,
        runtime_revision: int,
        model_chain: list[str],
    ) -> dict[str, Any]:
        request_ids = [item.request_id for item in batch.items if str(item.request_id or "").strip()]
        self._set_live_dream_phase(request_ids, phase="review")
        review = await self._run_memory_agent_batch(
            batch=batch,
            runtime_config=runtime_config,
            runtime_revision=runtime_revision,
            model_chain=model_chain,
        )
        if review.get("discard_reason") == "cancelled":
            return {
                **review,
                "dream_sweep": {
                    "status": "cancelled",
                    "plan": {},
                    "plan_path": "",
                    "group_results": [],
                    "summary": {
                        "resident_rows": 0,
                        "reviewed_rows": 0,
                        "notes": 0,
                        "reviewed_notes": 0,
                        "opened_notes": 0,
                        "groups_total": 0,
                        "groups_applied": 0,
                        "groups_failed": 0,
                        "uncertain": 0,
                    },
                },
            }
        if review.get("discard_reason") or review.get("capacity_replay"):
            return review
        plan = review.get("dream_plan")
        if not isinstance(plan, dict):
            return {
                **review,
                "discard_reason": "rejected",
                "error": str(review.get("error") or "dream review did not produce a plan"),
            }

        groups = list(plan.get("groups") or [])
        plan_path = str(review.get("dream_plan_path") or "")
        total_usage = dict(review.get("usage") or {})
        attempted_chain = list(review.get("attempted_model_chain") or [])
        artifact_paths = list(review.get("request_artifact_paths") or [])
        provider_ids: list[str] = []
        seen_provider_ids: set[str] = set()
        for item in list(review.get("provider_request_ids") or []):
            value = str(item or "").strip()
            if value and value not in seen_provider_ids:
                seen_provider_ids.add(value)
                provider_ids.append(value)
        attempt_count = int(review.get("attempt_count", 0) or 0)
        usage_counted = int(review.get("usage_counted_requests", 0) or 0)
        current_model_chain = list(review.get("model_chain") or model_chain)
        committed_writes: list[_MemoryValidatedWrite] = []
        group_results: list[dict[str, Any]] = []

        def _dream_summary() -> dict[str, Any]:
            counts = {"failed": 0, "skipped": 0, "not_attempted": 0}
            for item in group_results:
                key = str(item.get("status") or "").strip()
                if key in counts:
                    counts[key] += 1
            return {
                "resident_rows": len(plan.get("reviewed_memory_ids") or []),
                "reviewed_rows": len(plan.get("reviewed_memory_ids") or []),
                "notes": len(plan.get("reviewed_note_refs") or []),
                "reviewed_notes": len(plan.get("reviewed_note_refs") or []),
                "opened_notes": len(plan.get("opened_note_refs") or []),
                "groups_total": len(groups),
                "groups_applied": len(committed_writes),
                "groups_failed": counts["failed"],
                "groups_skipped": counts["skipped"],
                "groups_not_attempted": counts["not_attempted"],
                "uncertain": len(plan.get("uncertain") or []),
            }

        def _incomplete_result(
            status: str,
            error: str,
            *,
            group_id: str = "",
            discard_reason: str = "",
            capacity_replay: bool = False,
            not_attempted: list[str] | None = None,
        ) -> dict[str, Any]:
            if group_id:
                group_status = "cancelled" if status == "cancelled" else "failed"
                group_results.append({"group_id": group_id, "status": group_status, "error": error, "changes": 0})
            for remaining_id in list(not_attempted or []):
                group_results.append({"group_id": remaining_id, "status": "not_attempted", "changes": 0})
            result = {
                "validated": None,
                "validated_writes": committed_writes,
                "usage": total_usage,
                "attempt_count": attempt_count,
                "model_chain": current_model_chain,
                "attempted_model_chain": attempted_chain,
                "provider_request_ids": provider_ids,
                "request_artifact_paths": artifact_paths,
                "usage_counted_requests": usage_counted,
                "error": error,
                "dream_sweep": {
                    "status": status,
                    "plan": plan,
                    "plan_path": plan_path,
                    "group_results": group_results,
                    "summary": _dream_summary(),
                },
            }
            if discard_reason:
                result["discard_reason"] = discard_reason
            if capacity_replay:
                result["capacity_replay"] = True
            return result

        if not groups:
            if self._batch_cancel_requested(request_ids):
                return _incomplete_result("cancelled", "operator cancelled")
            snapshot = self.snapshot_text()
            noop = _MemoryValidatedWrite(
                document_text=snapshot,
                note_writes={},
                note_refs_written=[],
                memory_chars_after=self._resident_memory_chars(),
                document_preview=self._document_preview(snapshot),
                noop_reason="full review found no changes",
                commit_op="dream",
            )
            return {
                "validated": noop,
                "validated_writes": [],
                "usage": total_usage,
                "attempt_count": attempt_count,
                "model_chain": current_model_chain,
                "attempted_model_chain": attempted_chain,
                "provider_request_ids": provider_ids,
                "request_artifact_paths": artifact_paths,
                "usage_counted_requests": usage_counted,
                "dream_sweep": {
                    "status": "applied",
                    "plan": plan,
                    "plan_path": plan_path,
                    "group_results": [],
                    "summary": _dream_summary(),
                },
            }

        source = batch.items[0]
        base_revision = self._dream_payload_base_revision(self._dream_payload_from_item(source))
        for index, group in enumerate(groups, 1):
            group_id = str(group.get("group_id") or f"g{index}")
            remaining_ids = [
                str(g.get("group_id") or f"g{i + 1}")
                for i, g in enumerate(groups)
                if i >= index
            ]
            self._set_live_dream_phase(
                request_ids,
                phase="apply",
                group_index=index,
                group_total=len(groups),
                group_id=group_id,
            )
            veto_reason = ""
            while True:
                apply_batch = self._dream_apply_batch(
                    source,
                    base_revision=base_revision,
                    group=group,
                    group_index=index,
                    group_total=len(groups),
                    veto_reason=veto_reason,
                )
                try:
                    part = await self._run_memory_agent_batch(
                        batch=apply_batch,
                        runtime_config=runtime_config,
                        runtime_revision=runtime_revision,
                        model_chain=current_model_chain,
                    )
                except Exception as exc:
                    error = f"{type(exc).__name__}: {str(exc or 'dream group call failed').strip()}"
                    status = "partially_applied" if committed_writes else "failed"
                    return _incomplete_result(
                        status,
                        error,
                        group_id=group_id,
                        discard_reason="" if committed_writes else "provider_error",
                        not_attempted=remaining_ids,
                    )
                self._merge_usage(total_usage, dict(part.get("usage") or {}))
                self._set_live_usage(request_ids, total_usage)
                self._merge_attempted_model_chain(attempted_chain, list(part.get("attempted_model_chain") or []))
                artifact_paths.extend(list(part.get("request_artifact_paths") or []))
                for item in list(part.get("provider_request_ids") or []):
                    value = str(item or "").strip()
                    if value and value not in seen_provider_ids:
                        seen_provider_ids.add(value)
                        provider_ids.append(value)
                attempt_count += int(part.get("attempt_count", 0) or 0)
                usage_counted += int(part.get("usage_counted_requests", 0) or 0)
                if part.get("model_chain"):
                    current_model_chain = list(part.get("model_chain") or current_model_chain)

                discard_reason = str(part.get("discard_reason") or "").strip()
                # 系统性故障（provider/窗口/容量/取消/确定性构建故障）继续无益：硬停并补记未尝试组。
                if discard_reason in {"cancelled", "provider_error", "window_refusal", "agent_fault"} or part.get("capacity_replay"):
                    if discard_reason == "cancelled":
                        status = "cancelled"
                    else:
                        status = "partially_applied" if committed_writes else "failed"
                    error = str(part.get("error") or discard_reason or "dream group failed")
                    return _incomplete_result(
                        status,
                        error,
                        group_id=group_id,
                        discard_reason=discard_reason or "rejected",
                        capacity_replay=bool(part.get("capacity_replay")),
                        not_attempted=remaining_ids,
                    )
                # 组内语义失败（修复耗尽 rejected）：本组未提交、不污染后续组，记 failed 后继续跑完计划。
                if discard_reason:
                    group_results.append(
                        {
                            "group_id": group_id,
                            "status": "failed",
                            "error": str(part.get("error") or discard_reason).strip(),
                            "changes": 0,
                        }
                    )
                    break

                validated = part.get("validated")
                if not isinstance(validated, _MemoryValidatedWrite):
                    group_results.append(
                        {
                            "group_id": group_id,
                            "status": "failed",
                            "error": "dream action group did not produce a mutation",
                            "changes": 0,
                        }
                    )
                    break
                noop_reason = str(validated.noop_reason or "").strip()
                if noop_reason:
                    if not veto_reason:
                        # 第一次否决：把理由带回去，让模型按理由改形状再试一次（本轮内）。
                        veto_reason = noop_reason
                        continue
                    group_results.append(
                        {
                            "group_id": group_id,
                            "status": "skipped",
                            "reason": noop_reason,
                            "changes": 0,
                            "retried": True,
                        }
                    )
                    break
                if self._batch_cancel_requested(request_ids):
                    return _incomplete_result(
                        "cancelled",
                        "operator cancelled",
                        group_id=group_id,
                        discard_reason="cancelled" if not committed_writes else "",
                        not_attempted=remaining_ids,
                    )
                try:
                    self._commit_validated_write(validated)
                except Exception as exc:
                    error = f"{type(exc).__name__}: {str(exc or 'dream group commit failed').strip()}"
                    status = "partially_applied" if committed_writes else "failed"
                    return _incomplete_result(
                        status,
                        error,
                        group_id=group_id,
                        discard_reason="agent_fault" if not committed_writes else "",
                        not_attempted=remaining_ids,
                    )
                committed_writes.append(validated)
                group_results.append(
                    {
                        "group_id": group_id,
                        "status": "applied",
                        "changes": len(self._build_structured_changes(validated)),
                    }
                )
                break
        failed_ids = [
            str(item.get("group_id") or "")
            for item in group_results
            if str(item.get("status") or "").strip() == "failed"
        ]
        if failed_ids:
            status = "partially_applied"
            error = "dream action groups failed: " + ", ".join(failed_ids)
        else:
            status = "applied"
            error = ""
        return {
            "validated": None,
            "validated_writes": committed_writes,
            "usage": total_usage,
            "attempt_count": attempt_count,
            "model_chain": current_model_chain,
            "attempted_model_chain": attempted_chain,
            "provider_request_ids": provider_ids,
            "request_artifact_paths": artifact_paths,
            "usage_counted_requests": usage_counted,
            **({"error": error} if error else {}),
            "dream_sweep": {
                "status": status,
                "plan": plan,
                "plan_path": plan_path,
                "group_results": group_results,
                "summary": _dream_summary(),
            },
        }

    def _finalize_dream_sweep_batch(
        self,
        batch: MemoryBatch,
        result: dict[str, Any],
        *,
        now_iso: str,
    ) -> dict[str, Any]:
        request_ids = [item.request_id for item in batch.items]
        self._clear_live_progress(request_ids)
        sweep = dict(result.get("dream_sweep") or {})
        status = str(sweep.get("status") or "").strip().lower()
        writes = list(result.get("validated_writes") or [])
        if not writes and isinstance(result.get("validated"), _MemoryValidatedWrite):
            writes = [result["validated"]]
        processed_at = self._now_iso()
        effective_model_chain = list(result.get("model_chain") or [])
        attempted_chain = list(result.get("attempted_model_chain") or [])
        usage = dict(result.get("usage") or {})
        artifact_paths = list(result.get("request_artifact_paths") or [])
        provider_ids = list(result.get("provider_request_ids") or [])
        attempt_count = int(result.get("attempt_count", 0) or 0)
        usage_counted = int(result.get("usage_counted_requests", 0) or 0)

        if status == "applied":
            self._settle_dream_batch(batch, status="applied", now_iso=processed_at)
            self._drop_request_ids(set(request_ids))
            self._purge_failed_records_for_request_ids(set(request_ids))
            requeued_failed = self._requeue_next_parked_on_success(now_iso=now_iso)
            terminal = self._append_terminal_history(
                batch=batch,
                status="applied",
                op=batch.op,
                processed_at=processed_at,
                usage=usage,
                model_chain=effective_model_chain,
                attempted_model_chain=attempted_chain,
                attempt_count=attempt_count,
                validated=result.get("validated"),
                validated_writes=writes,
                dream_sweep=sweep,
                provider_request_ids=provider_ids,
                request_artifact_paths=artifact_paths,
                usage_counted_requests=usage_counted,
            )
            return {
                "ok": True,
                "status": "applied",
                "op": batch.op,
                "processed": len(batch.items),
                "request_ids": request_ids,
                "attempt_count": attempt_count,
                "usage": dict(terminal["usage"]),
                "model_chain": effective_model_chain,
                "provider_request_ids": provider_ids,
                "request_artifact_paths": artifact_paths,
                "processed_at": processed_at,
                **self._dream_metadata_from_batch(batch),
                **({"noop_reason": str(terminal.get("noop_reason") or "").strip()} if str(terminal.get("noop_reason") or "").strip() else {}),
                "dream_plan_summary": dict(sweep.get("summary") or {}),
                "dream_group_results": list(sweep.get("group_results") or []),
                "dream_plan_path": str(sweep.get("plan_path") or ""),
                **({"requeued_failed_id": str(requeued_failed.get("failed_id") or "")} if requeued_failed else {}),
            }

        if status == "cancelled":
            self._settle_dream_batch(batch, status="operator_cancelled", now_iso=processed_at)
            self._drop_request_ids(set(request_ids))
            terminal = self._append_terminal_history(
                batch=batch,
                status="discarded",
                op=batch.op,
                processed_at=processed_at,
                discard_reason="operator_cancelled",
                usage=usage,
                model_chain=effective_model_chain,
                attempted_model_chain=attempted_chain,
                attempt_count=attempt_count,
                validated_writes=writes,
                dream_sweep=sweep,
                provider_request_ids=provider_ids,
                request_artifact_paths=artifact_paths,
                usage_counted_requests=usage_counted,
            )
            return {
                "ok": True,
                "status": "cancelled",
                "op": batch.op,
                "processed": len(batch.items),
                "request_ids": request_ids,
                "attempt_count": attempt_count,
                "usage": dict(terminal["usage"]),
                "model_chain": effective_model_chain,
                "provider_request_ids": provider_ids,
                "request_artifact_paths": artifact_paths,
                "processed_at": processed_at,
                "discard_reason": "operator_cancelled",
                "dream_plan_summary": dict(sweep.get("summary") or {}),
                "dream_group_results": list(sweep.get("group_results") or []),
                "dream_plan_path": str(sweep.get("plan_path") or ""),
            }

        error = str(result.get("error") or sweep.get("error") or "dream sweep failed").strip()
        self._settle_dream_batch(batch, status=f"partially_applied: {error}", now_iso=processed_at)
        self._drop_request_ids(set(request_ids))
        terminal = self._append_terminal_history(
            batch=batch,
            status="partially_applied",
            op=batch.op,
            processed_at=processed_at,
            error=error,
            usage=usage,
            model_chain=effective_model_chain,
            attempted_model_chain=attempted_chain,
            attempt_count=attempt_count,
            validated_writes=writes,
            dream_sweep=sweep,
            provider_request_ids=provider_ids,
            request_artifact_paths=artifact_paths,
            usage_counted_requests=usage_counted,
        )
        return {
            "ok": False,
            "status": "partially_applied",
            "op": batch.op,
            "processed": len(batch.items),
            "request_ids": request_ids,
            "attempt_count": attempt_count,
            "usage": dict(terminal["usage"]),
            "model_chain": effective_model_chain,
            "provider_request_ids": provider_ids,
            "request_artifact_paths": artifact_paths,
            "processed_at": processed_at,
            "error": error,
            "dream_plan_summary": dict(sweep.get("summary") or {}),
            "dream_group_results": list(sweep.get("group_results") or []),
            "dream_plan_path": str(sweep.get("plan_path") or ""),
        }

    def relocate_isolated_work(self) -> None:
        """Try immediately after a settings change. An active worker rechecks before commit."""
        from g3ku.agent.memory_relocation import reconcile

        lease = self._try_acquire_memory_worker_lease()
        if lease is None:
            return
        try:
            self._drop_processed_queue_requests()
            reconcile(self, force=True)
        finally:
            _release_file_lock(lease)

    def _redirect_revoked_batch(self, batch: MemoryBatch) -> dict[str, Any] | None:
        from g3ku.agent.memory_relocation import portable, reconcile

        if not all(portable(row) for row in batch.items):
            return None
        ids = {row.request_id for row in batch.items}
        if self._batch_cancel_requested(list(ids)):
            return None
        moved = reconcile(self, force=True)
        if ids <= moved:
            return {"ok": True, "status": "redirected", "processed": 0, "request_ids": sorted(ids)}
        # 目标 worker 忙时保留原请求，钉住私有域，避免随后解除隔离把它发回全局。
        with self._io_lock:
            rows = self._read_queue_requests()
            waiting = [
                replace(row, write_scope="private", status="pending", processing_started_at="", retry_after="")
                for row in rows if row.request_id in ids
            ]
            self._write_queue_requests([row for row in rows if row.request_id not in ids] + waiting)
        self._clear_live_progress(list(ids))
        return {"ok": True, "status": "awaiting_private_domain", "processed": 0, "request_ids": sorted(ids)}

    async def run_due_batch_once(
        self, *, now_iso: str | None = None, force_dream: bool = False
    ) -> dict[str, Any]:
        worker_lease = self._try_acquire_memory_worker_lease()
        if worker_lease is None:
            return {"ok": True, "status": "worker_lease_unavailable", "processed": 0}

        try:
            processed_request_ids = self._processed_request_ids()
            dropped_request_ids = self._drop_processed_queue_requests(
                processed_request_ids=processed_request_ids,
            )
            from g3ku.agent.memory_relocation import reconcile

            moved = reconcile(self)
            if moved:
                return {"ok": True, "status": "redirected", "processed": 0, "request_ids": sorted(moved)}
            effective_now = str(now_iso or self._now_iso()).strip()
            self._promote_aged_review_row(now_iso=effective_now)
            # 回流先结算：它抢的是已存在的有用记忆，新写入排在这一批之后。
            self._settle_pending_reflux(effective_now)
            # 退场编辑的目标若已回流，请求改走常驻道，而不是被拒或对着空目标重放。
            self._reroute_retired_edit_rows(effective_now)
            batch = await self.collect_due_batch(now_iso=effective_now)
            if batch is None or not batch.items:
                dream_request = await self._maybe_enqueue_dream_locked(effective_now, force=force_dream)
                if dream_request is not None:
                    batch = await self.collect_due_batch(now_iso=effective_now)
            if batch is None or not batch.items:
                if dropped_request_ids:
                    return {
                        "ok": True,
                        "status": "already_processed",
                        "processed": 0,
                        "request_ids": list(dropped_request_ids),
                    }
                return {"ok": True, "status": "idle", "processed": 0}
            duplicate_request_ids = [
                item.request_id
                for item in batch.items
                if str(item.request_id or "").strip() in processed_request_ids
            ]
            if duplicate_request_ids:
                self._drop_request_ids(set(duplicate_request_ids))
                return {
                    "ok": True,
                    "status": "already_processed",
                    "processed": 0,
                    "request_ids": list(duplicate_request_ids),
                }
            if self._global_queue_access_revoked(batch):
                redirected = self._redirect_revoked_batch(batch)
                if redirected is not None:
                    return redirected
            precheck_error = self._precheck_batch_for_processing(batch)
            if precheck_error:
                self._drop_request_ids({item.request_id for item in batch.items})
                self._settle_dream_batch(batch, status=f"precheck_failed: {precheck_error}", now_iso=effective_now)
                processed_at = self._now_iso()
                self._append_terminal_history(
                    batch=batch,
                    status="discarded",
                    op=batch.op,
                    processed_at=processed_at,
                    discard_reason="precheck_failed",
                    error=precheck_error,
                )
                return {
                    "ok": True,
                    "status": "discarded",
                    "discard_reason": "precheck_failed",
                    "op": batch.op,
                    "processed": len(batch.items),
                    "request_ids": [item.request_id for item in batch.items],
                    "processed_at": processed_at,
                }
            if str(batch.items[0].status or "pending").strip() != "processing":
                self._mark_batch_processing(batch.items, effective_now)
            self._clear_live_progress([item.request_id for item in batch.items])

            try:
                runtime_config, _revision, _changed = get_runtime_config()
            except Exception as exc:
                error_text = str(exc or "memory runtime config unavailable")
                self._settle_dream_batch(batch, status=f"config_error: {error_text}", now_iso=effective_now)
                return self._mark_batch_error(batch, effective_now, error_text)

            model_chain = self._memory_model_chain(runtime_config)
            if not model_chain:
                self._settle_dream_batch(batch, status="blocked: memory role not configured", now_iso=effective_now)
                return self._mark_batch_blocked(batch, effective_now, "memory role not configured")

            try:
                if self._global_queue_access_revoked(batch):
                    result = {"discard_reason": "agent_fault", "error": "Global memory access revoked before processing"}
                elif str(batch.op or "").strip().lower() == "dream":
                    result = await self._run_dream_sweep_batch(
                        batch=batch,
                        runtime_config=runtime_config,
                        runtime_revision=int(_revision or 0),
                        model_chain=model_chain,
                    )
                else:
                    result = await self._run_memory_agent_batch(
                        batch=batch,
                        runtime_config=runtime_config,
                        runtime_revision=int(_revision or 0),
                        model_chain=model_chain,
                    )
            except Exception as exc:
                if self._global_queue_access_revoked(batch):
                    redirected = self._redirect_revoked_batch(batch)
                    if redirected is not None:
                        return redirected
                # 运行时异常（含 provider 抛出的链路耗尽错误）按瞬时失败停车：
                # 离开主队列、保留完整载荷与错误，等成功信号或人工重试，不再队头无限自旋。
                # 停车读数由 `_park_failed_batch` 统一打一条，这里不再重复一行只带异常文本的告警。
                failed_record = self._park_failed_batch(
                    batch,
                    category="provider_error",
                    discard_reason="agent_exception",
                    error=str(exc or "memory batch failed").strip(),
                    usage=None,
                    model_chain=model_chain,
                    attempt_count=0,
                    trigger="exception",
                    now_iso=effective_now,
                )
                self._settle_dream_batch(batch, status="provider_error: agent_exception", now_iso=effective_now)
                return self._parked_batch_report(batch, failed_record, discard_reason="agent_exception")

            # 在记忆模型推理期间也可能切换隔离。旧全局行号/退场 id 不能套到私有库上。
            if result.get("discard_reason") != "cancelled" and self._global_queue_access_revoked(batch):
                if self._batch_cancel_requested([item.request_id for item in batch.items]):
                    return self._finalize_cancelled_batch(batch, result, now_iso=effective_now)
                redirected = self._redirect_revoked_batch(batch)
                if redirected is not None:
                    return redirected
                result.pop("capacity_replay", None)
                result["discard_reason"] = "agent_fault"
                result["error"] = (
                    "Global memory access revoked. This edit references a specific memory in its original domain."
                )
            sweep_result = result.get("dream_sweep")
            if isinstance(sweep_result, dict) and (
                str(sweep_result.get("status") or "").strip().lower() in {"applied", "cancelled", "partially_applied"}
                or bool(result.get("validated_writes"))
            ):
                return self._finalize_dream_sweep_batch(batch, result, now_iso=effective_now)

            if bool(result.get("capacity_replay")):
                return await self._replay_capacity_batch(
                    batch,
                    result,
                    effective_model_chain=list(result.get("model_chain") or model_chain),
                    now_iso=effective_now,
                )

            discard_reason = str(result.get("discard_reason") or "").strip()
            effective_model_chain = list(result.get("model_chain") or model_chain)
            attempted_model_chain = list(result.get("attempted_model_chain") or [])
            if discard_reason == "cancelled":
                self._clear_live_progress([item.request_id for item in batch.items])
                return self._finalize_cancelled_batch(batch, result, now_iso=effective_now)
            if discard_reason:
                self._clear_live_progress([item.request_id for item in batch.items])
                # 处理失败不再写 durable discarded 终态并删行（数据永久丢失），
                # 而是移入失败停车区 memory/failed.jsonl：
                # - provider_error（限流/超时等瞬时错误）→ 队列下次成功应用时自动重入队尾
                # - window_refusal（本地发送前预检拒发）→ 确定性失败，仅人工重试
                # - agent_fault（把模型输出写成文档时确定性抛错）→ 仅人工重试，重跑才会换个写法
                # - rejected（模型真实响应但违反协议）→ 仅人工确认重试
                # 终态记录推迟到操作员显式放弃（discard）时才写入 ops.jsonl。
                if discard_reason == "provider_error":
                    category = "provider_error"
                elif discard_reason == "window_refusal":
                    category = "window_refusal"
                elif discard_reason == "agent_fault":
                    # Not the provider lane: that one is the only category a later success
                    # re-queues, and a deterministic write fault replays identically.
                    category = "agent_fault"
                else:
                    category = "protocol"
                failed_record = self._park_failed_batch(
                    batch,
                    category=category,
                    discard_reason=discard_reason,
                    error=str(result.get("error") or "").strip(),
                    usage=result.get("usage"),
                    model_chain=effective_model_chain,
                    attempted_model_chain=attempted_model_chain,
                    attempt_count=int(result.get("attempt_count", 0) or 0),
                    provider_request_ids=list(result.get("provider_request_ids") or []),
                    request_artifact_paths=list(result.get("request_artifact_paths") or []),
                    usage_counted_requests=int(result.get("usage_counted_requests") or 0),
                    trigger="initial",
                    now_iso=effective_now,
                )
                self._settle_dream_batch(
                    batch,
                    status=f"{category}: {str(result.get('error') or '').strip()}",
                    now_iso=effective_now,
                )
                return self._parked_batch_report(
                    batch,
                    failed_record,
                    discard_reason=discard_reason,
                    usage=result.get("usage"),
                    attempt_count=int(result.get("attempt_count", 0) or 0),
                    model_chain=effective_model_chain,
                    provider_request_ids=list(result.get("provider_request_ids") or []),
                    request_artifact_paths=list(result.get("request_artifact_paths") or []),
                    usage_counted_requests=int(result.get("usage_counted_requests") or 0),
                )

            # 先提交、后销队列行：`_commit_validated_write` 是显式会抛的（镜像校验失败
            # 回滚 SQLite 后 re、归并提交失败 re、快照文档校验 ValueError），而外层
            # worker 只有 `except Exception: continue`。队列行若在提交前就删掉，抛错时
            # 这批"记住/修改/忘记"既没停车记录也没终态行，无痕消失——库里回滚了、请求
            # 却没了。反向窗口（提交成功、销行前崩溃）只是一次重放，代价小一个量级。
            if self._batch_cancel_requested([item.request_id for item in batch.items]):
                self._clear_live_progress([item.request_id for item in batch.items])
                return self._finalize_cancelled_batch(batch, result, now_iso=effective_now)
            domain_writes = list(result.get("domain_writes") or [])
            if domain_writes:
                committed_domains: list[str] = []
                try:
                    for item in domain_writes:
                        item["manager"]._commit_validated_write(item["validated"])
                        committed_domains.append(str(item["entry"]["label"] or item["entry"]["id"]))
                except Exception as exc:
                    # 多域提交中途失败：已落的域不会回滚，请求整体停车，错误里点名已落的域，
                    # 操作员重试时能看见哪几处已经写过。
                    self._clear_live_progress([item.request_id for item in batch.items])
                    failed_record = self._park_failed_batch(
                        batch,
                        category="agent_fault",
                        discard_reason="agent_fault",
                        error=(
                            f"memory commit failed after applying {', '.join(committed_domains) or 'no domain'}: "
                            f"{type(exc).__name__}: {str(exc or 'memory commit failed').strip()}"
                        ),
                        usage=result.get("usage"),
                        model_chain=effective_model_chain,
                        attempted_model_chain=attempted_model_chain,
                        attempt_count=int(result.get("attempt_count", 0) or 0),
                        provider_request_ids=list(result.get("provider_request_ids") or []),
                        request_artifact_paths=list(result.get("request_artifact_paths") or []),
                        usage_counted_requests=int(result.get("usage_counted_requests") or 0),
                        trigger="initial",
                        now_iso=effective_now,
                    )
                    return self._parked_batch_report(
                        batch,
                        failed_record,
                        discard_reason="agent_fault",
                        usage=result.get("usage"),
                        attempt_count=int(result.get("attempt_count", 0) or 0),
                        model_chain=effective_model_chain,
                        provider_request_ids=list(result.get("provider_request_ids") or []),
                        request_artifact_paths=list(result.get("request_artifact_paths") or []),
                        usage_counted_requests=int(result.get("usage_counted_requests") or 0),
                    )
            else:
                self._commit_validated_write(result["validated"])
            self._settle_dream_batch(batch, status="applied", now_iso=self._now_iso())
            self._drop_request_ids({item.request_id for item in batch.items})
            self._clear_live_progress([item.request_id for item in batch.items])
            # 成功信号：清掉本批 request_id 对应的停车记录（终于成功了），
            # 并把停车区里最早的一条 provider/瞬时错误批次重新入队尾（无成功信号则永不自动重试）。
            self._purge_failed_records_for_request_ids({item.request_id for item in batch.items})
            requeued_failed = self._requeue_next_parked_on_success(now_iso=effective_now)
            validated_outcome = result.get("validated")
            if (
                validated_outcome is not None
                and validated_outcome.is_consolidation
                and not validated_outcome.retirements
            ):
                # The consolidator declined this slice. Keep the record (the operator reads it
                # as "these rows have no category home right now"), then hand the rest of the
                # pass to the model instead of stopping the whole sweep here.
                self._park_failed_batch(
                    batch,
                    category="capacity_noop",
                    discard_reason="consolidation_noop",
                    error=(
                        str(validated_outcome.noop_reason or "").strip()
                        or "consolidator submitted no retirements"
                    ),
                    usage=result.get("usage"),
                    model_chain=effective_model_chain,
                    attempted_model_chain=attempted_model_chain,
                    attempt_count=int(result.get("attempt_count") or 0),
                    provider_request_ids=list(result.get("provider_request_ids") or []),
                    request_artifact_paths=list(result.get("request_artifact_paths") or []),
                    usage_counted_requests=int(result.get("usage_counted_requests") or 0),
                    trigger="consolidation_noop",
                    now_iso=effective_now,
                )
                self._settle_consolidation_noop(batch=batch, now_iso=effective_now)
            elif validated_outcome is not None and validated_outcome.is_keyword_backfill:
                # One slice landed: keep going until no retired row is left without a keyword.
                self.queue_keyword_backfill(now_iso=effective_now)
            elif validated_outcome is not None and validated_outcome.is_consolidation:
                # A fixed slice landed: continue the pass until the candidate pool is empty
                # or the resident block is back at target, then close it (which arms the
                # cooldown).
                self._maybe_queue_next_consolidation(now_iso=effective_now)
            processed_at = self._now_iso()
            fallback = str(result.get("fallback") or "").strip()
            processed_payload = self._append_terminal_history(
                batch=batch,
                status="applied",
                op="write" if batch.op == "assess" else batch.op,
                processed_at=processed_at,
                usage=result.get("usage"),
                model_chain=effective_model_chain,
                attempted_model_chain=attempted_model_chain,
                attempt_count=int(result["attempt_count"]),
                validated=result.get("validated"),
                validated_writes=list(result.get("validated_writes") or []),
                written_domains=[
                    {
                        "id": str(item["entry"]["id"]),
                        "label": str(item["entry"]["label"]),
                        "domain": str(item["entry"]["domain"]),
                        "domain_key": str(item["entry"]["domain_key"]),
                    }
                    for item in domain_writes
                ],
                provider_request_ids=list(result.get("provider_request_ids") or []),
                request_artifact_paths=list(result.get("request_artifact_paths") or []),
                usage_counted_requests=int(result.get("usage_counted_requests") or 0),
                fallback=fallback,
            )
            return {
                "ok": True,
                "status": "applied",
                "op": batch.op,
                "processed": len(batch.items),
                "request_ids": [item.request_id for item in batch.items],
                "attempt_count": int(result["attempt_count"]),
                "usage": dict(processed_payload["usage"]),
                "model_chain": list(effective_model_chain),
                "provider_request_ids": list(processed_payload["provider_request_ids"]),
                "request_artifact_paths": list(processed_payload["request_artifact_paths"]),
                "processed_at": processed_at,
                **self._dream_metadata_from_batch(batch),
                **({"noop_reason": str(processed_payload.get("noop_reason") or "").strip()} if str(processed_payload.get("noop_reason") or "").strip() else {}),
                **(
                    {"already_satisfied": str(processed_payload.get("already_satisfied") or "").strip()}
                    if str(processed_payload.get("already_satisfied") or "").strip()
                    else {}
                ),
                **({"fallback": fallback} if fallback else {}),
                **({"requeued_failed_id": str(requeued_failed.get("failed_id") or "")} if requeued_failed else {}),
            }
        finally:
            _release_file_lock(worker_lease)

    # ------------------------------------------------------------------
    # 失败停车区（memory/failed.jsonl）
    #
    # 处理失败的批次不再写 durable discarded 终态并删除队列行，而是整体移入
    # 停车区文件：主队列继续流动，失败批次保留完整载荷与错误历史。
    # - category=provider_error：限流/超时/上游错误等瞬时失败。队列每次成功
    #   应用新批次时（成功信号），自动把停车区里最早的一条重新入队尾；没有
    #   成功信号则一直停车，不产生任何自动重试成本，也不设次数上限。
    # - category=window_refusal：本地发送前预检拒发（载荷估算超过这一发落点模型的
    #   容量＝其声明窗口 − 输出余量）。
    #   载荷不变则重算必然同一个数，属确定性失败，不参与成功信号自动重排，只接受
    #   人工重试（换模型窗口声明或批内载荷变小之后才有意义）。
    # - category=protocol：模型真实响应但违反 memory_apply_batch 协议（批内
    #   已做过修复重试），只接受人工确认重试。
    # 只有操作员显式放弃（discard）时才写入 ops.jsonl 终态记录，request_id
    # 由此进入已处理集合完成幂等闭环。
    # ------------------------------------------------------------------

    def _read_failed_records(self) -> list[dict[str, Any]]:
        if not self.failed_file.exists():
            return []
        with self._io_lock:
            lines = jsonl_lines(self.failed_file.read_text(encoding="utf-8"))
        rows: list[dict[str, Any]] = []
        for line in lines:
            if not str(line or "").strip():
                continue
            try:
                payload = json.loads(line)
            except Exception:
                continue
            if isinstance(payload, dict):
                rows.append(payload)
        return rows

    def _write_failed_records(self, rows: list[dict[str, Any]]) -> None:
        with self._io_lock:
            text = "\n".join(dumps_jsonl_line(row) for row in rows)
            self.failed_file.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write_text(self.failed_file, (f"{text}\n" if text else ""))

    def _failed_queue_row_from_payload(self, payload: Any) -> MemoryQueueRequest | None:
        try:
            data = dict(payload or {})
            field_names = set(MemoryQueueRequest.__dataclass_fields__)
            row = MemoryQueueRequest(**{key: value for key, value in data.items() if key in field_names})
        except Exception:
            return None
        row = self._normalize_queue_request(row)
        row.status = "pending"
        row.processing_started_at = ""
        row.retry_after = ""
        return row

    @staticmethod
    def _normalized_usage_dict(usage: dict[str, int] | None) -> dict[str, int]:
        return {
            "input_tokens": int((usage or {}).get("input_tokens", 0) or 0),
            "output_tokens": int((usage or {}).get("output_tokens", 0) or 0),
            "cache_read_tokens": int((usage or {}).get("cache_read_tokens", 0) or 0),
        }

    def _reset_queue_requests_for_replay(self, request_ids: list[str]) -> list[int]:
        """Put a refused batch back in the queue and return its replay counts.

        The rows were marked `processing` before the model ran. A capacity refusal is not a
        verdict on the payload, so the rows go back to `pending` in the same FIFO position
        with the counter bumped - the next tick takes the head, which is now the
        consolidation that frees the room they need.
        """
        ids = {str(item or "").strip() for item in list(request_ids or []) if str(item or "").strip()}
        if not ids:
            return []
        rows = self._read_queue_requests()
        counts: list[int] = []
        for row in rows:
            if row.request_id not in ids:
                continue
            row.status = "pending"
            row.processing_started_at = ""
            row.capacity_replay_count = int(row.capacity_replay_count or 0) + 1
            counts.append(int(row.capacity_replay_count))
        self._write_queue_requests(rows)
        return counts

    async def _replay_capacity_batch(
        self,
        batch: MemoryBatch,
        result: dict[str, Any],
        *,
        effective_model_chain: list[str],
        now_iso: str,
    ) -> dict[str, Any]:
        """Rung three of the ladder: free room, retry the payload, and only then give up.

        The machine has already spent its compress pool (`_validate_candidate_state` ran it
        and recomputed), so the only way this batch can still land is a consolidation moving
        several memories into category notes. The payload is never shortened to make it fit.

        The replay is capped: a consolidation can decline (`no_consolidation_reason`) or fail,
        and an uncapped retry loop would spin this batch against it forever - which is exactly
        how the provider-error requeue lane behaved before it got a bound.
        """
        trigger = _compress_trigger_chars(self.config.document)
        target = _compress_target_chars(self.config.document)
        counts = self._reset_queue_requests_for_replay([item.request_id for item in batch.items])
        replays = max(counts) if counts else CAPACITY_REPLAY_LIMIT
        error_text = str(result.get("error") or "").strip()
        if replays <= CAPACITY_REPLAY_LIMIT:
            inserted, reason, memory_ids = self._queue_consolidation_at_head(
                now_iso=now_iso,
                trigger=trigger,
                target=target,
            )
            logger.warning(
                "memory batch over capacity; held {} request(s) in queue behind a consolidation (replay {})",
                len(batch.items),
                replays,
            )
            return {
                "ok": True,
                "status": "capacity_replay",
                "op": batch.op,
                "processed": 0,
                "request_ids": [item.request_id for item in batch.items],
                "capacity_replay_count": replays,
                "consolidation_queued": inserted,
                "consolidation_reason": reason,
                "consolidation_memory_ids": memory_ids,
                "attempt_count": int(result.get("attempt_count") or 0),
                "usage": self._normalized_usage_dict(result.get("usage")),
                "model_chain": list(effective_model_chain),
                "error": error_text,
            }
        failed_record = self._park_failed_batch(
            batch,
            category="capacity",
            discard_reason="capacity_exhausted",
            error=error_text,
            usage=result.get("usage"),
            model_chain=effective_model_chain,
            attempted_model_chain=list(result.get("attempted_model_chain") or []),
            attempt_count=int(result.get("attempt_count") or 0),
            provider_request_ids=list(result.get("provider_request_ids") or []),
            request_artifact_paths=list(result.get("request_artifact_paths") or []),
            usage_counted_requests=int(result.get("usage_counted_requests") or 0),
            trigger="capacity",
            now_iso=now_iso,
        )
        self._settle_dream_batch(batch, status=f"capacity: {error_text}", now_iso=now_iso)
        # A capacity park is a decision the operator has to be able to find without opening
        # the failure surface: the ledger row names the rung the ladder stopped on.
        self._append_terminal_history(
            batch=batch,
            status="parked",
            op=batch.op,
            processed_at=self._now_iso(),
            discard_reason="capacity_exhausted",
            error=error_text,
            usage=result.get("usage"),
            model_chain=effective_model_chain,
            attempted_model_chain=list(result.get("attempted_model_chain") or []),
            attempt_count=int(result.get("attempt_count") or 0),
            provider_request_ids=list(result.get("provider_request_ids") or []),
            request_artifact_paths=list(result.get("request_artifact_paths") or []),
            usage_counted_requests=int(result.get("usage_counted_requests") or 0),
        )
        report = self._parked_batch_report(
            batch,
            failed_record,
            discard_reason="capacity_exhausted",
            usage=result.get("usage"),
            attempt_count=int(result.get("attempt_count") or 0),
            model_chain=effective_model_chain,
            provider_request_ids=list(result.get("provider_request_ids") or []),
            request_artifact_paths=list(result.get("request_artifact_paths") or []),
        )
        report["capacity_action"] = "parked"
        report["capacity_replay_count"] = replays
        return report

    def _park_failed_batch(
        self,
        batch: MemoryBatch,
        *,
        category: str,
        discard_reason: str,
        error: str,
        usage: dict[str, int] | None = None,
        model_chain: list[str] | None = None,
        attempted_model_chain: list[str] | None = None,
        attempt_count: int = 0,
        provider_request_ids: list[str] | None = None,
        request_artifact_paths: list[str] | None = None,
        usage_counted_requests: int = 0,
        trigger: str = "initial",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        now = str(now_iso or "").strip() or self._now_iso()
        request_ids = [str(item.request_id or "").strip() for item in batch.items]
        id_set = {rid for rid in request_ids if rid}
        normalized_attempted_chain = [
            str(item or "").strip() for item in list(attempted_model_chain or []) if str(item or "").strip()
        ]
        rows = self._read_failed_records()
        existing: dict[str, Any] | None = None
        for row in rows:
            row_ids = {str(rid or "").strip() for rid in list(row.get("request_ids") or [])}
            if row_ids & id_set:
                existing = row
                break
        history_entry = {
            "at": now,
            "category": str(category or "").strip(),
            "discard_reason": str(discard_reason or "").strip(),
            "error": str(error or "").strip(),
            "trigger": str(trigger or "initial").strip(),
        }
        merged_usage = self._normalized_usage_dict(usage)
        if existing is not None:
            existing_usage = self._normalized_usage_dict(existing.get("usage_total"))
            self._merge_usage(existing_usage, merged_usage)
            history = list(existing.get("error_history") or [])
            history.append(history_entry)
            existing.update(
                {
                    "op": batch.op,
                    "request_ids": request_ids,
                    "items": [asdict(item) for item in batch.items],
                    "category": str(category or "").strip(),
                    "discard_reason": str(discard_reason or "").strip(),
                    "status": "parked",
                    "parked_at": now,
                    "requeued_at": "",
                    "park_count": int(existing.get("park_count", 0) or 0) + 1,
                    "llm_attempt_count": int(existing.get("llm_attempt_count", 0) or 0) + max(int(attempt_count or 0), 0),
                    "usage_counted_requests": int(existing.get("usage_counted_requests", 0) or 0)
                    + max(int(usage_counted_requests or 0), 0),
                    "last_error_text": history_entry["error"],
                    "last_error_at": now,
                    "error_history": history[-50:],
                    "usage_total": existing_usage,
                }
            )
            if model_chain:
                existing["model_chain"] = [str(item or "").strip() for item in list(model_chain) if str(item or "").strip()]
            if normalized_attempted_chain:
                existing["attempted_model_chain"] = normalized_attempted_chain
            for key, values in (
                ("provider_request_ids", provider_request_ids),
                ("request_artifact_paths", request_artifact_paths),
            ):
                if not values:
                    continue
                merged = list(existing.get(key) or [])
                for value in values:
                    normalized_value = str(value or "").strip()
                    if normalized_value and normalized_value not in merged:
                        merged.append(normalized_value)
                existing[key] = merged
            record = existing
        else:
            created_ats = [str(item.created_at or "").strip() for item in batch.items if str(item.created_at or "").strip()]
            record = {
                "failed_id": self._request_id("failed"),
                "op": batch.op,
                "request_ids": request_ids,
                "items": [asdict(item) for item in batch.items],
                "category": str(category or "").strip(),
                "discard_reason": str(discard_reason or "").strip(),
                "status": "parked",
                "created_at": min(created_ats) if created_ats else now,
                "first_parked_at": now,
                "parked_at": now,
                "requeued_at": "",
                "park_count": 1,
                "llm_attempt_count": max(int(attempt_count or 0), 0),
                "usage_counted_requests": max(int(usage_counted_requests or 0), 0),
                "auto_requeue_count": 0,
                "manual_retry_count": 0,
                "last_error_text": history_entry["error"],
                "last_error_at": now,
                "error_history": [history_entry],
                "usage_total": merged_usage,
                "model_chain": [str(item or "").strip() for item in list(model_chain or []) if str(item or "").strip()],
                "attempted_model_chain": normalized_attempted_chain,
                "provider_request_ids": [str(item or "").strip() for item in list(provider_request_ids or []) if str(item or "").strip()],
                "request_artifact_paths": [str(item or "").strip() for item in list(request_artifact_paths or []) if str(item or "").strip()],
            }
            rows.append(record)
        if str(batch.op or "").strip().lower() == "consolidate" and int(record.get("park_count") or 0) >= 2:
            # A consolidation that cannot get through twice must not leave the block over the
            # line with nobody working on it: take whatever the compress lane still has.
            # Rows added since the consolidation was queued are fresh pool - this never deletes.
            with self._io_lock:
                degraded = self._compress_pool_to_target(
                    now_iso=now,
                    target=_compress_target_chars(self.config.document),
                )
            if degraded:
                record["compression_fallback_ids"] = [str(item.get("memory_id") or "") for item in degraded]
                logger.warning(
                    "memory consolidation parked twice; downgraded {} memories to their minimal form",
                    len(degraded),
                )
        self._write_failed_records(rows)
        self._drop_request_ids(id_set)
        _emit_audit_memory_parked(record, trigger=str(trigger or "initial").strip())
        # 停车是"队列看起来空了、这批却再也不会自己回来"的唯一时刻，所以这一行要自己把
        # 等谁讲清楚：provider_error 只在下一批成功应用时重投一条，其余档只吃人工重试。
        logger.warning(
            "memory batch parked: failed_id={} op={} category={} trigger_sources={} session_keys={} "
            "request_ids={} park_count={} auto_requeue_count={} {} error={}",
            str(record.get("failed_id") or "").strip(),
            str(batch.op or "").strip(),
            str(record.get("category") or "").strip(),
            _lane_names([item.trigger_source for item in batch.items]),
            _lane_names([item.session_key for item in batch.items]),
            request_ids,
            int(record.get("park_count", 0) or 0),
            int(record.get("auto_requeue_count", 0) or 0),
            (
                "auto_retry=next_applied_batch"
                if str(record.get("category") or "").strip() == "provider_error"
                else "auto_retry=none_manual_only"
            ),
            str(record.get("last_error_text") or "").strip()[:160],
        )
        return record

    def _parked_batch_report(
        self,
        batch: MemoryBatch,
        record: dict[str, Any],
        *,
        discard_reason: str = "",
        usage: dict[str, int] | None = None,
        attempt_count: int = 0,
        model_chain: list[str] | None = None,
        provider_request_ids: list[str] | None = None,
        request_artifact_paths: list[str] | None = None,
        usage_counted_requests: int | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "parked",
            "discard_reason": str(discard_reason or record.get("discard_reason") or "").strip(),
            "category": str(record.get("category") or "").strip(),
            "failed_id": str(record.get("failed_id") or "").strip(),
            "op": batch.op,
            "processed": 0,
            "request_ids": [item.request_id for item in batch.items],
            "attempt_count": int(attempt_count or 0),
            "usage": self._normalized_usage_dict(usage if usage is not None else record.get("usage_total")),
            "model_chain": list(model_chain if model_chain is not None else (record.get("model_chain") or [])),
            "provider_request_ids": list(provider_request_ids if provider_request_ids is not None else (record.get("provider_request_ids") or [])),
            "request_artifact_paths": list(request_artifact_paths if request_artifact_paths is not None else (record.get("request_artifact_paths") or [])),
            "usage_counted_requests": int(
                usage_counted_requests if usage_counted_requests is not None else (record.get("usage_counted_requests") or 0)
            ),
            "parked_at": str(record.get("parked_at") or "").strip(),
        }

    def _purge_failed_records_for_request_ids(self, request_ids: set[str]) -> None:
        id_set = {str(rid or "").strip() for rid in request_ids if str(rid or "").strip()}
        if not id_set:
            return
        rows = self._read_failed_records()
        remaining: list[dict[str, Any]] = []
        changed = False
        for row in rows:
            row_ids = {str(rid or "").strip() for rid in list(row.get("request_ids") or [])}
            if row_ids & id_set:
                changed = True
                continue
            remaining.append(row)
        if changed:
            self._write_failed_records(remaining)

    def _requeue_failed_record(
        self,
        rows: list[dict[str, Any]],
        record: dict[str, Any],
        *,
        trigger: str,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        now = str(now_iso or "").strip() or self._now_iso()
        queue_rows = self._read_queue_requests()
        existing_ids = {str(row.request_id or "").strip() for row in queue_rows}
        requeued_ids: list[str] = []
        split_target = self._memory_window_split_target_tokens()
        for item_payload in list(record.get("items") or []):
            row = self._failed_queue_row_from_payload(item_payload)
            if row is None:
                continue
            if row.request_id and row.request_id in existing_ids:
                continue
            # 重排走与入队同一个拆片器：停车区里存的仍是整份载荷，原样回队只会在
            # 闸门上再撞同一次拒发（实盘那条 1.28MB 记录就是这么停了四轮）。
            for index, piece in enumerate(self._split_window_payload(str(row.payload_text or ""), max_tokens=split_target)):
                piece_row = (
                    row
                    if index == 0
                    else replace(row, request_id=self._request_id(str(row.op or "write")))
                )
                piece_row.payload_text = str(piece or "")
                if piece_row.request_id and piece_row.request_id in existing_ids:
                    continue
                queue_rows.append(piece_row)
                if piece_row.request_id:
                    existing_ids.add(piece_row.request_id)
                requeued_ids.append(piece_row.request_id)
        self._write_queue_requests(queue_rows)
        history = list(record.get("error_history") or [])
        history.append({"at": now, "event": "requeued", "trigger": str(trigger or "auto").strip()})
        record["error_history"] = history[-50:]
        record["status"] = "requeued"
        record["requeued_at"] = now
        if str(trigger or "").strip() == "manual":
            record["manual_retry_count"] = int(record.get("manual_retry_count", 0) or 0) + 1
        else:
            record["auto_requeue_count"] = int(record.get("auto_requeue_count", 0) or 0) + 1
        self._write_failed_records(rows)
        logger.info(
            "memory parked batch requeued: failed_id={} trigger={} op={} category={} trigger_sources={} "
            "session_keys={} request_ids={} queue_rows={} park_count={}",
            str(record.get("failed_id") or "").strip(),
            str(trigger or "auto").strip(),
            str(record.get("op") or "").strip(),
            str(record.get("category") or "").strip(),
            _lane_names([str(item.get("trigger_source") or "") for item in list(record.get("items") or []) if isinstance(item, dict)]),
            _lane_names([str(item.get("session_key") or "") for item in list(record.get("items") or []) if isinstance(item, dict)]),
            requeued_ids,
            len(queue_rows),
            int(record.get("park_count", 0) or 0),
        )
        return {
            "failed_id": str(record.get("failed_id") or "").strip(),
            "request_ids": requeued_ids,
            "trigger": str(trigger or "auto").strip(),
            "requeued_at": now,
        }

    def _requeue_next_parked_on_success(self, *, now_iso: str | None = None) -> dict[str, Any] | None:
        """成功信号驱动的自动重试：每次成功应用批次后，把停车区里最早的一条
        provider/瞬时错误批次重新入队尾。没有成功信号就永远不会自动重试。"""
        if not bool(getattr(self.config.queue, "auto_requeue_on_success", True)):
            return None
        rows = self._read_failed_records()
        candidates = [
            row
            for row in rows
            if str(row.get("status") or "").strip() == "parked"
            and str(row.get("category") or "").strip() == "provider_error"
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda row: (str(row.get("first_parked_at") or ""), str(row.get("created_at") or "")))
        return self._requeue_failed_record(rows, candidates[0], trigger="auto", now_iso=now_iso)

    @staticmethod
    def _window_payload_chars(text: str, *, start_char: int, limit_chars: int) -> dict[str, Any]:
        """按字符切一段载荷：`start_char`/`end_char` 是 1-based 闭区间，与 content 车道 char 模式同词汇。"""

        value = str(text or "")
        total = len(value)
        start = max(1, min(int(start_char or 1), max(total, 1)))
        body = value[start - 1 : start - 1 + max(1, int(limit_chars or 1))]
        end = start + len(body) - 1 if body else start - 1
        return {
            "text": body,
            "start_char": start,
            "end_char": end,
            "char_count": total,
            "truncated": end < total,
        }

    def _project_payload_for_read(self, text: str) -> dict[str, Any]:
        """单份载荷的首屏投影：给投影后的正文与原文长度，是否截断由两者相减判出。"""

        window = self._window_payload_chars(
            str(text or ""),
            start_char=1,
            limit_chars=_MEMORY_PAYLOAD_PREVIEW_CHARS,
        )
        return {"text": window["text"], "char_count": window["char_count"]}

    def dream_scope_view(self, payload_text: str) -> dict[str, Any] | None:
        """把 dream 载荷解析成用户可读的整理范围（读侧增强，不改存储）。

        全量载荷只给摘要（resident 行数与 note 数），不展开 300+ 条正文；旧 cluster 载荷
        仍按 id 回 sqlite 展开行卡并标出行号、退场去向与缺失。任何解析失败返回 None。
        """
        try:
            payload = json.loads(str(payload_text or ""))
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        mode = str(payload.get("mode") or "").strip().lower()
        scope_key = str(payload.get("scope_key") or "").strip()
        cluster_key = str(payload.get("cluster_key") or "").strip()
        if mode == "full" or (scope_key == "full" and not cluster_key):
            return {
                "mode": "full",
                "scope_key": scope_key or "full",
                "reason": str(payload.get("reason") or "").strip(),
                "base_revision": int(payload.get("base_revision") or 0),
                "memory_count": len(list(payload.get("memory_ids") or [])),
                "note_count": len(list(payload.get("note_refs") or [])),
            }
        if not cluster_key:
            return None
        repo = getattr(self, "_memory_repo", None)
        rows = repo.list_memories() if repo is not None else []
        row_by_id = {str(row.get("memory_id") or ""): row for row in rows}
        line_by_id = {str(entry.memory_id): index + 1 for index, entry in enumerate(self.resident_lines())}
        ordinary = self._ordinary_note_names()
        category = self._category_note_names()

        memories: list[dict[str, Any]] = []
        for raw_id in list(payload.get("memory_ids") or []):
            memory_id = str(raw_id or "").strip()
            if not memory_id:
                continue
            row = row_by_id.get(memory_id)
            retired_into = str((row or {}).get("consolidated_into") or "").strip()
            memories.append({
                "memory_id": memory_id,
                "line": line_by_id.get(memory_id),
                "body": str((row or {}).get("memory_body") or ""),
                "minimal_memory": str((row or {}).get("minimal_memory") or ""),
                "note_ref": str((row or {}).get("note_ref") or "").strip(),
                "retired_into": retired_into,
                "missing": row is None,
                "updated_at": str((row or {}).get("updated_at") or ""),
            })

        notes: list[dict[str, Any]] = []
        for raw_ref in list(payload.get("note_refs") or []):
            ref = str(raw_ref or "").strip()
            if not ref:
                continue
            kind = "ordinary" if ref in ordinary else ("category" if ref in category else "unknown")
            try:
                self._note_path(ref)
                exists = True
            except (FileNotFoundError, ValueError):
                exists = False
            notes.append({"ref": ref, "kind": kind, "exists": exists})

        return {
            "cluster_key": str(payload.get("cluster_key") or "").strip(),
            "reason": str(payload.get("reason") or "").strip(),
            "base_revision": int(payload.get("base_revision") or 0),
            "memories": memories,
            "notes": notes,
        }

    def _project_failed_record_for_read(self, record: dict[str, Any]) -> dict[str, Any]:
        """读侧投影：`items[].payload_text` 只留首屏，整份载荷仍留在停车区文件里供回队。"""

        projected_items: list[dict[str, Any]] = []
        for payload in list(record.get("items") or []):
            item = dict(payload) if isinstance(payload, dict) else {}
            window = self._project_payload_for_read(str(item.get("payload_text") or ""))
            item["payload_text"] = window["text"]
            item["payload_char_count"] = window["char_count"]
            projected_items.append(item)
        projected = dict(record)
        projected["items"] = projected_items
        if str(record.get("op") or "").strip().lower() == "dream":
            original_items = [item for item in list(record.get("items") or []) if isinstance(item, dict)]
            if original_items:
                projected["dream_scope"] = self.dream_scope_view(str(original_items[0].get("payload_text") or ""))
        return projected

    def _project_processed_row_for_read(self, row: dict[str, Any]) -> dict[str, Any]:
        """终态行的 `payload_texts` 逐条投首屏，另给一条等长的 `payload_char_counts`。

        两个数组按同一下标对齐，截断与否由 `len(text) < char_counts[i]` 判出，
        不再放第三个平行标志位（三份同源读数会各说各话）。
        """

        projected = dict(row)
        windows = [self._project_payload_for_read(str(text or "")) for text in list(row.get("payload_texts") or [])]
        projected["payload_texts"] = [window["text"] for window in windows]
        projected["payload_char_counts"] = [window["char_count"] for window in windows]
        if str(row.get("op") or row.get("source_op") or "").strip().lower() == "dream":
            original_texts = [str(text or "") for text in list(row.get("payload_texts") or [])]
            if original_texts:
                projected["dream_scope"] = self.dream_scope_view(original_texts[0])
        return projected

    def _project_queue_row_for_read(
        self,
        row: dict[str, Any],
        *,
        disk_progress: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        projected = dict(row)
        window = self._project_payload_for_read(str(row.get("payload_text") or ""))
        projected["payload_text"] = window["text"]
        projected["payload_char_count"] = window["char_count"]
        if str(row.get("op") or "").strip().lower() == "dream":
            projected["dream_scope"] = self.dream_scope_view(str(row.get("payload_text") or ""))
        if str(row.get("status") or "").strip().lower() == "processing":
            request_id = str(row.get("request_id") or "").strip()
            prog = getattr(self, "_live_batch_progress", {}).get(request_id)
            if not prog and disk_progress is not None:
                prog = disk_progress.get(request_id)
            if prog:
                projected["live_progress"] = {
                    "rounds": int(prog.get("rounds", 0) or 0),
                    "usage": dict(prog.get("usage") or {}),
                    "phase": str(prog.get("phase") or ""),
                    "group_index": int(prog.get("group_index", 0) or 0),
                    "group_total": int(prog.get("group_total", 0) or 0),
                    "group_id": str(prog.get("group_id") or ""),
                    "updated_at": str(prog.get("updated_at") or ""),
                }
        return projected

    def _locate_memory_payload_text(self, kind: str, key: str, request_id: str) -> tuple[str, str]:
        """按 (kind, key[, request_id]) 取回**原文**载荷：三类读面的分页共用这一处定位。"""

        if kind == "failed":
            record = next(
                (row for row in self._read_failed_records() if str(row.get("failed_id") or "").strip() == key),
                None,
            )
            if record is None:
                raise KeyError(f"failed memory record not found: {key}")
            items = [item for item in list(record.get("items") or []) if isinstance(item, dict)]
        elif kind == "processed":
            row = next(
                (item for item in self._read_processed_batches() if str(item.get("batch_id") or "").strip() == key),
                None,
            )
            if row is None:
                raise KeyError(f"processed memory batch not found: {key}")
            texts = [str(text or "") for text in list(row.get("payload_texts") or [])]
            ids = [str(rid or "").strip() for rid in list(row.get("request_ids") or [])]
            index = 0
            if request_id:
                if request_id not in ids:
                    raise KeyError(f"processed memory payload not found: {key}/{request_id}")
                index = ids.index(request_id)
            if index >= len(texts):
                raise KeyError(f"processed memory payload not found: {key}/{request_id or 'first item'}")
            return ids[index] if index < len(ids) else request_id, texts[index]
        else:  # queue
            row = next(
                (item for item in self._read_queue_requests() if str(item.request_id or "").strip() == key),
                None,
            )
            if row is None:
                raise KeyError(f"memory queue request not found: {key}")
            return key, str(row.payload_text or "")

        item = None
        if request_id:
            item = next(
                (row for row in items if str(row.get("request_id") or "").strip() == request_id),
                None,
            )
        else:
            item = items[0] if items else None
        if item is None:
            raise KeyError(f"memory payload not found: {key}/{request_id or 'first item'}")
        return str(item.get("request_id") or "").strip(), str(item.get("payload_text") or "")

    async def get_payload_window(
        self,
        kind: str,
        key: str,
        *,
        request_id: str = "",
        start_char: int = 1,
    ) -> dict[str, Any]:
        """取全文一屏：三类记忆读面共用一个分页实现，按 kind/key 定位原文再切窗。"""

        normalized_kind = str(kind or "").strip().lower()
        normalized_key = str(key or "").strip()
        if normalized_kind not in ("failed", "processed", "queue") or not normalized_key:
            raise KeyError(f"unsupported memory payload source: {normalized_kind or '(empty kind)'}/{normalized_key}")
        located_request_id, text = self._locate_memory_payload_text(
            normalized_kind, normalized_key, str(request_id or "").strip()
        )
        window = self._window_payload_chars(
            text,
            start_char=int(start_char or 1),
            limit_chars=_MEMORY_PAYLOAD_WINDOW_CHARS,
        )
        return {
            "kind": normalized_kind,
            "key": normalized_key,
            "request_id": located_request_id,
            **window,
        }

    async def list_failed_page(self, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        rows = self._read_failed_records()
        parked = [row for row in rows if str(row.get("status") or "").strip() == "parked"]
        parked.sort(key=lambda row: str(row.get("parked_at") or ""), reverse=True)
        start = max(int(offset or 0), 0)
        page_size = max(int(limit or 0), 0)
        end = start + page_size
        return {
            # 只对这一页做投影：整份载荷可能上百 KB 一条，全量复制会随文件线性变贵。
            "items": [self._project_failed_record_for_read(row) for row in parked[start:end]],
            "total": len(parked),
            "has_more": end < len(parked),
        }

    async def retry_failed_record(self, failed_id: str, *, reason: str = "manual") -> dict[str, Any]:
        target = str(failed_id or "").strip()
        rows = self._read_failed_records()
        record = next((row for row in rows if str(row.get("failed_id") or "").strip() == target), None)
        if record is None:
            raise KeyError(f"failed memory record not found: {target}")
        if str(record.get("status") or "").strip() != "parked":
            raise ValueError(f"failed memory record is not parked (status={record.get('status')})")
        summary = self._requeue_failed_record(rows, record, trigger="manual")
        summary["reason"] = str(reason or "manual").strip()
        return summary

    async def discard_failed_record(self, failed_id: str, *, reason: str = "manual") -> dict[str, Any]:
        target = str(failed_id or "").strip()
        rows = self._read_failed_records()
        record = next((row for row in rows if str(row.get("failed_id") or "").strip() == target), None)
        if record is None:
            raise KeyError(f"failed memory record not found: {target}")
        items: list[MemoryQueueRequest] = []
        for item_payload in list(record.get("items") or []):
            row = self._failed_queue_row_from_payload(item_payload)
            if row is not None:
                items.append(row)
        if not items:
            items = [
                MemoryQueueRequest(
                    op=str(record.get("op") or "write"),
                    decision_source="self",
                    payload_text="",
                    created_at=str(record.get("created_at") or ""),
                    request_id=str(rid or ""),
                )
                for rid in list(record.get("request_ids") or [])
            ]
        batch = MemoryBatch(op=str(record.get("op") or "write"), items=items)
        terminal = self._append_terminal_history(
            batch=batch,
            status="discarded",
            op=str(record.get("op") or "write"),
            processed_at=self._now_iso(),
            discard_reason="operator_discarded",
            usage=record.get("usage_total"),
            model_chain=record.get("model_chain"),
            attempted_model_chain=record.get("attempted_model_chain"),
            attempt_count=int(record.get("llm_attempt_count", 0) or 0),
            provider_request_ids=record.get("provider_request_ids"),
            request_artifact_paths=record.get("request_artifact_paths"),
            usage_counted_requests=int(record.get("usage_counted_requests") or 0),
            error=str(record.get("last_error_text") or "").strip(),
        )
        # 记录可能处于 requeued 状态（行已回到队列），放弃时把队列行一并清掉；
        # 终态记录已写入 ops.jsonl，request_id 进入已处理集合，幂等去重兜底。
        self._drop_request_ids({str(rid or "").strip() for rid in list(record.get("request_ids") or []) if str(rid or "").strip()})
        self._write_failed_records(
            [row for row in self._read_failed_records() if str(row.get("failed_id") or "").strip() != target]
        )
        return {
            "failed_id": target,
            "status": "discarded",
            "batch_id": str(terminal.get("batch_id") or "").strip(),
            "request_ids": list(record.get("request_ids") or []),
            "reason": str(reason or "manual").strip(),
            "error_history_count": len(list(record.get("error_history") or [])),
        }

    def _reload_runtime_config_for_memory_retry(
        self,
        *,
        runtime_config: Any,
        runtime_revision: int,
        model_chain: list[str],
    ) -> tuple[Any, int, list[str]]:
        try:
            refreshed_config, refreshed_revision, _changed = get_runtime_config(force=False)
        except Exception:
            return runtime_config, int(runtime_revision or 0), list(model_chain or [])
        normalized_revision = int(refreshed_revision or 0)
        if normalized_revision == int(runtime_revision or 0):
            return runtime_config, int(runtime_revision or 0), list(model_chain or [])
        refreshed_chain = self._memory_model_chain(refreshed_config)
        return refreshed_config, normalized_revision, list(refreshed_chain)
