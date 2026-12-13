from __future__ import annotations

import json
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from g3ku.content import rg_backend
from g3ku.core.results import ContentEnvelope, ContentHandle
from g3ku.runtime.tool_contract_block import contract_text_length
from g3ku.utils.helpers import model_data_root, resolve_model_path
from g3ku.utils.path_roots import (
    current_read_roots,
    enforce_roots,
    normalize_roots,
    runtime_read_roots,
)


def _normalized_roots(value: Any) -> tuple[Path, ...]:
    return normalize_roots(value)

INLINE_CHAR_LIMIT = 6000
DEFAULT_OPEN_LINES = 80
MAX_OPEN_LINES = 200
INLINE_OPEN_RESULT_CHAR_LIMIT = 16000
INLINE_OPEN_RESULT_LINE_LIMIT = 260
DEFAULT_SEARCH_LIMIT = 10
# 资源 uri 的方案名：写侧只出 negi://，已沉淀在转录与工具结果里的旧方案名继续可读。
RESOURCE_URI_SCHEME = "negi://"
LEGACY_RESOURCE_URI_SCHEME = "g3ku://"
RESOURCE_URI_PREFIXES = (
    f"{RESOURCE_URI_SCHEME}skill/",
    f"{RESOURCE_URI_SCHEME}resource/tool/",
    f"{LEGACY_RESOURCE_URI_SCHEME}skill/",
    f"{LEGACY_RESOURCE_URI_SCHEME}resource/tool/",
)
MAX_SEARCH_LIMIT = 50
_HEAD_PREVIEW_LINES = 6
_TAIL_PREVIEW_LINES = 6
_PREVIEW_CHAR_LIMIT = 220
# 工具结果外置后内联信封里携带的结果预览额度：足够暴露结果结构与首条条目
# （如派生结果里的子节点目标/状态），又不挤占过多上下文。所有外置工具结果
# 共用同一信封契约，不按工具类别特殊化。
_TOOL_RESULT_EXTERNALIZED_PREVIEW_LINES = 6
_TOOL_RESULT_EXTERNALIZED_PREVIEW_CHARS = 800
# 目录误用是 content path 模式唯一的高频错法，文案必须自带两条出路：只说"不是文件"
# 会让模型对同一个目录连打数次，直到自己改道 exec。
DIRECTORY_PATH_ERROR_HINT = (
    "path is not a file: {target} — path mode opens exactly one existing file. "
    "To see what the directory holds, call filesystem_stat with paths=[this path]. "
    "To search text across the files under it, use exec (Get-ChildItem -Recurse / Select-String)."
)
_MAX_WRAPPER_DEPTH = 8
# content_open 行模式（默认 / start_line/end_line / around_line/window）的单次
# 打开"正文"上限（字符数，只计正文内容，不含元数据）。行对齐取整：只回显完整行，
# 绝不在行中途截断；"单体一行" 的巨型 artifact（外置单行 JSON 等）走单行兜底，
# 按字符截断并提示改用 start_char/end_char 或 exec 定向提取。
OPEN_EXCERPT_CHAR_LIMIT = 16000
# content_open 字符模式（显式 start_char/end_char）的单次打开正文上限。提高上限
# 是为了让单行/大块内容用更少调用分页读完；仍远低于整文件，避免撑爆上下文窗口。
# 注意：对中文内容 128000 字符约合 6.4 万~8.5 万 token，成本较高，谨慎用满。
CHAR_MODE_OPEN_CHAR_LIMIT = 128000
# 截断提示语预留字符数：_excerpt/_char_excerpt 把正文压到 (上限 - 该预留) 以内，
# 追加提示后整体仍不超过对应上限。
_OPEN_NOTICE_RESERVE = 400
# content_search 单条命中 preview 的字符上限：单行巨型文件命中时，preview 若不限
# 长会膨胀成整行并把结果撑过内联闸门；超限则截断并以省略号标记。
SEARCH_PREVIEW_CHAR_LIMIT = 2000
# 行号栏：行模式的 excerpt 与 search preview 每行前缀 "N: "（与 rg -n 同形状），让
# 被引行号与正文落在同一个数上——此前正文不带号，模型与验收节点都只能肉眼数行。
# 字符模式（start_char/end_char）与二进制/图片占位正文不加栏：前者不是整行，后者
# 的行数本来就不是文件事实。
LINE_GUTTER_SEPARATOR = ": "
# 导航读端（content_open / content_search / content_describe）单次整读的目标体积上限。
# 读端是「整份读进内存再切片/逐行扫」，没有流式路径，所以目标体积直接决定内存峰值。
# 8 MiB 的口径：高于已知最大正常用例（task_node_detail(detail_level="full") 实测
# 7,024,971 字符），不误伤既有行为；exec 全量输出登记成 artifact 后上限抬到 64 MiB，
# 没有这道守卫时一次 content_search(ref) 就能吃掉数百 MB RAM。
CONTENT_READ_SIZE_LIMIT_BYTES = 8 * 1024 * 1024
CONTENT_SIZE_LIMIT_HINT = (
    "target exceeds the navigation read limit: {target} ({size_bytes} bytes > {limit_bytes} bytes). "
    "content_open / content_search read a target whole, so they cannot serve this one at any range. "
    "Use exec instead: rg -n <pattern> <path> for line numbers, rg -n -C 5 <pattern> <path> for "
    "context (Windows: Select-String -Pattern <pattern> -Path <path> -Context 5), or write the "
    "needed slice to a smaller file and open that file."
)
RG_STREAM_SIZE_LIMIT_HINT = (
    "target exceeds the streaming search limit: {target} ({size_bytes} bytes > {limit_bytes} bytes). "
    "Slice it first: exec rg -n <pattern> <path>, or write the needed slice to a smaller file and search that."
)


def _numbered_line(line_number: int, text: str) -> str:
    return f"{int(line_number)}{LINE_GUTTER_SEPARATOR}{text}"


def _numbered_gutter_budget(last_line_number: int) -> int:
    """该区间内最宽的一枚行号栏（含分隔符），用于上限累加。"""
    return len(str(max(1, int(last_line_number)))) + len(LINE_GUTTER_SEPARATOR)


# 二进制目标字节级搜索的流式分块大小与命中上下文窗口（字节）。
# 流式扫描避免把大文件整份读进内存；overlap 保证跨块边界的签名（如 PDF 尾部标记）不被漏掉。
_BINARY_SEARCH_CHUNK_BYTES = 4 * 1024 * 1024
_BINARY_SEARCH_CONTEXT_BYTES = 48
# canonical wrapper 探测的窥视窗口：信封是带 ≤800 字符预览的小 JSON，256 KiB 足够。
# 超过窗口且不是 gzip 的 artifact 不可能是 wrapper（信封由运行时外置逻辑生成，尺寸有界）。
_WRAPPER_PEEK_BYTES = 256 * 1024
# Internal runtime tools that are intentionally inlined even when their payloads
# exceed INLINE_CHAR_LIMIT. Keys are `tool_result:<model-facing tool name>` — the
# exact string both delivery sites build (_ceo_support.py, react_loop.py), not the
# resource directory name; a `*_cn` spelling here silently never matches.
# The ceiling keeps the exception bounded: task_node_detail(detail_level="full")
# measured 7,024,971 chars on 2026-10-11, and inlining that is a window death.
_ALWAYS_INLINE_TOOL_RESULT_SOURCES = frozenset(
    {
        "tool_result:memory_note",
        "tool_result:create_async_task",
        "tool_result:task_failed_nodes",
        "tool_result:task_list",
        "tool_result:task_node_detail",
        "tool_result:task_progress",
        "tool_result:task_summary",
    }
)
# Direct-load context tools return the final body the agent should read in the
# same turn. They stay on explicit hardcoded rules and must not depend on the
# manifest-level tool_result_inline_full flag.
_DIRECT_LOAD_INLINE_TOOL_RESULT_SOURCES = frozenset(
    {
        "tool_result:load_skill_context",
        "tool_result:load_tool_context",
    }
)


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return _json_dumps(value)
    return str(value or "")


def _line_count(text: str) -> int:
    if not text:
        return 0
    return len(text.splitlines())


def _preview_text(text: str, *, lines: int, max_chars: int = _PREVIEW_CHAR_LIMIT) -> str:
    selected = "\n".join(text.splitlines()[: max(1, int(lines or 1))]).strip()
    if len(selected) <= max_chars:
        return selected
    return selected[:max_chars].rstrip() + "..."


def _tail_preview_text(text: str, *, lines: int, max_chars: int = _PREVIEW_CHAR_LIMIT) -> str:
    selected = "\n".join(text.splitlines()[-max(1, int(lines or 1)) :]).strip()
    if len(selected) <= max_chars:
        return selected
    return selected[:max_chars].rstrip() + "..."


def _search_refine_payload(*, query: str, cap: int, ref: str, handle: ContentHandle, scope_type: str = 'file') -> dict[str, Any]:
    suggestions = [
        'Use a more specific symbol, function name, or field name.',
        'Open a narrower excerpt first, then search within that smaller context.',
        'Reduce the path or file scope before retrying the same query.',
    ]
    return {
        'ok': True,
        'ref': ref,
        'requested_ref': handle.requested_ref,
        'resolved_ref': handle.resolved_ref or handle.ref,
        'wrapper_ref': handle.wrapper_ref,
        'wrapper_depth': handle.wrapper_depth,
        'source_kind': handle.source_kind,
        'display_name': handle.display_name,
        'line_count': handle.line_count,
        'char_count': handle.char_count,
        'query': query,
        'scope_type': scope_type,
        'hits': [],
        'count': 0,
        'overflow': True,
        'requires_refine': True,
        'cap': cap,
        'overflow_lower_bound': cap + 1,
        'message': f'Search matched more than {cap} results. Refine the query before retrying.',
        'suggestions': suggestions,
    }


def _display_name(display_name: str, *, source_kind: str, fallback: str) -> str:
    return str(display_name or "").strip() or str(fallback or "").strip() or str(source_kind or "content")


def _runtime_task_id(runtime: dict[str, Any] | None) -> str:
    payload = runtime if isinstance(runtime, dict) else {}
    task_id = str(payload.get("task_id") or payload.get("project_id") or "").strip()
    if task_id:
        return task_id
    session_key = str(payload.get("session_key") or "").strip() or "shared"
    return f"adhoc:{session_key}"


def _runtime_node_id(runtime: dict[str, Any] | None) -> str | None:
    payload = runtime if isinstance(runtime, dict) else {}
    node_id = str(payload.get("node_id") or payload.get("unit_id") or "").strip()
    return node_id or None


def _content_summary(handle: ContentHandle, *, include_preview: bool = True) -> str:
    label = handle.display_name or handle.source_kind or "content"
    content_ref = handle.resolved_ref or handle.ref
    if handle.content_display_replaced:
        # 二进制/图片目标：展示文本是占位串，行数/字符数是占位串的统计。显式写清真实体积，
        # 并禁止从占位统计推断文件事实——2026-09-17 的「34 字节空壳」误判即源于此。
        mime_type = str(handle.mime_type or "").strip() or "application/octet-stream"
        summary = (
            f"Binary file {label} ({mime_type}, {int(handle.size_bytes or 0)} bytes on disk). "
            "Content is not displayed by content tools: line/char counts and preview below describe a "
            "placeholder string, not the file. Do not derive file size, type or validity from them. "
            f"Use content_search (byte-level) / content_open with ref={content_ref}. "
            "Do not pass this ref as filesystem path."
        )
    else:
        summary = (
            f"Externalized {label} "
            f"({int(handle.line_count or 0)} lines, {int(handle.char_count or 0)} chars). "
            f"Use content_search/content_open with ref={content_ref}. Do not pass this ref as filesystem path."
        )
    if str(handle.invocation_text or "").strip():
        summary = f"{summary}\nInvocation: {str(handle.invocation_text or '').strip()}"
    if str(handle.canonical_summary or "").strip():
        return f"{summary}\nCanonical summary: {str(handle.canonical_summary or '').strip()}"
    if handle.origin_ref and handle.origin_ref != handle.ref:
        summary = f"{summary}\nOrigin ref: {handle.origin_ref}"
    if include_preview and handle.head_preview:
        return f"{summary}\nHead preview:\n{handle.head_preview}"
    return summary


def _compact_summary_text(summary: str) -> str:
    text = str(summary or "").strip()
    marker = "\nHead preview:\n"
    if marker in text:
        text = text.split(marker, 1)[0].rstrip()
    return text


def _externalized_tool_result_preview(
    text: str,
    *,
    max_chars: int = _TOOL_RESULT_EXTERNALIZED_PREVIEW_CHARS,
) -> str:
    lines = list(text.splitlines()[: max(1, _TOOL_RESULT_EXTERNALIZED_PREVIEW_LINES)])
    preview = "\n".join(lines).strip()
    if not preview:
        return ""
    if len(preview) <= max_chars:
        return preview
    return preview[:max_chars].rstrip() + "..."


def _full_output_hint(value: Any) -> dict[str, Any] | None:
    """读出工具载荷里声明的「全量输出已登记成 artifact」事实（exec 的 tee 产物）。

    有它时信封的 ref 指向那份全量 artifact，而不是把残缺载荷再存一份：载荷里的
    头尾摘录仍作预览，但 ref 与规模读数都以全量为准。没有它时一切照旧。
    """
    payload = _parsed_json_payload(value)
    if not isinstance(payload, dict):
        return None
    ref = str(payload.get("full_output_ref") or "").strip()
    if not ref.startswith("artifact:"):
        return None
    return {
        "ref": ref,
        "line_count": int(payload.get("full_output_line_count") or 0),
        "char_count": int(payload.get("full_output_char_count") or 0),
        "size_bytes": int(payload.get("full_output_size_bytes") or 0),
        "truncated": bool(payload.get("full_output_truncated")),
    }


def _tool_result_externalization_summary(
    handle: ContentHandle,
    *,
    call_status: str = "",
    preview: str = "",
) -> str:
    """外置工具结果的内联信封摘要。

    统一覆盖所有被外置的工具结果（不按工具类别特殊化）：显式给出调用成败、
    外置 ref、总行数/字符数与结果预览，并要求用 content_open 读取完整结果。
    不再回显调用入参——入参模型自己刚提交过，回显只会挤占上下文并诱导
    「载荷过大导致调用失败」之类误读。
    """
    label = handle.display_name or handle.source_kind or "tool"
    content_ref = handle.resolved_ref or handle.ref
    normalized_status = str(call_status or "").strip().lower()
    if normalized_status == "error":
        opening = f"Tool call failed: {label} error output externalized"
    elif normalized_status == "success":
        opening = f"Tool call succeeded: {label} result externalized"
    else:
        opening = f"Tool call output externalized: {label}"
    summary = (
        f"{opening} "
        f"({int(handle.line_count or 0)} lines, {int(handle.char_count or 0)} chars). "
        f'Read the full output with content_open(ref="{content_ref}"). '
        "Do not pass this ref as filesystem path."
    )
    if str(handle.canonical_summary or "").strip():
        summary = f"{summary}\nCanonical summary: {str(handle.canonical_summary or '').strip()}"
    elif handle.origin_ref and handle.origin_ref != handle.ref:
        summary = f"{summary}\nOrigin ref: {handle.origin_ref}"
    preview_text = str(preview or "").strip()
    if preview_text:
        summary = f"{summary}\nPreview:\n{preview_text}"
    return summary


_ARTIFACT_REF_PATTERN = re.compile(r"artifact:(?:artifact:)?[A-Za-z0-9_-]+")


def artifact_ref_from_id(artifact_id: Any) -> str:
    """Build the canonical content ref for an artifact id.

    Artifact ids are already namespaced (``artifact:<hex>``), so the ref is
    the id itself. Legacy double-prefixed refs (``artifact:artifact:<hex>``)
    remain resolvable for backward compatibility, but new refs are always
    single-prefixed.
    """
    normalized = str(artifact_id or "").strip()
    if not normalized:
        return ""
    return normalized if normalized.startswith("artifact:") else f"artifact:{normalized}"


def _artifact_id_from_ref(normalized_ref: str) -> str:
    """Extract the lookup key from an artifact content ref.

    Accepts both the current single-prefix form (``artifact:<hex>``) and the
    legacy double-prefix form (``artifact:artifact:<hex>``).
    """
    remainder = normalized_ref.split(":", 1)[1]
    if remainder.startswith("artifact:"):
        return remainder
    return f"artifact:{remainder}"


def _artifact_not_found_message(artifact_id: str) -> str:
    return (
        f"artifact not found: {artifact_id}. "
        "Artifact ids are system-assigned and cannot be guessed. "
        "Use a ref exactly as provided by a task terminal event ('Result output ref'), "
        "task progress/node detail output, or a previous content tool result, "
        "and pass it via the ref parameter. "
        "（artifact id 由系统分配，不能猜测；请使用任务终态事件、任务进度/节点详情"
        "或先前 content 工具返回中给出的原始 ref。）"
    )


def _inline_tool_payload_fits_limits(payload: Any) -> bool:
    serialized = _stringify(payload)
    return (
        len(serialized) <= INLINE_OPEN_RESULT_CHAR_LIMIT
        and _line_count(serialized) <= INLINE_OPEN_RESULT_LINE_LIMIT
    )


def _top_level_ref(payload: dict[str, Any], *keys: str) -> str:
    for key in keys:
        text = str(payload.get(key) or "").strip()
        if text:
            return text
    return ""


def _extract_origin_ref(value: Any) -> str:
    envelope = parse_content_envelope(value)
    if envelope is not None and str(envelope.ref or "").strip():
        return str(envelope.ref or "").strip()

    payload = _parsed_json_payload(value)
    if not isinstance(payload, dict):
        return ""
    top_level = _top_level_ref(payload, "requested_ref", "resolved_ref", "ref", "origin_ref")
    if top_level:
        return top_level
    handle = payload.get("handle")
    if isinstance(handle, dict):
        handle_ref = _top_level_ref(handle, "requested_ref", "resolved_ref", "ref", "origin_ref")
        if handle_ref:
            return handle_ref
    return ""


def _parsed_json_payload(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _structured_resolved_ref_and_depth(value: Any) -> tuple[str, int]:
    payload = _parsed_json_payload(value)
    if not isinstance(payload, dict):
        return "", 0
    resolved_ref = str(payload.get("resolved_ref") or "").strip()
    if not resolved_ref:
        return "", 0
    try:
        wrapper_depth = max(0, int(payload.get("wrapper_depth") or 0))
    except (TypeError, ValueError):
        wrapper_depth = 0
    if wrapper_depth:
        return resolved_ref, wrapper_depth
    wrapper_ref = str(payload.get("wrapper_ref") or "").strip()
    requested_ref = str(payload.get("requested_ref") or payload.get("ref") or "").strip()
    if wrapper_ref or (requested_ref and requested_ref != resolved_ref):
        return resolved_ref, 1
    return resolved_ref, 0


def _structured_ref_payload(value: Any) -> tuple[str, str]:
    payload = _parsed_json_payload(value)
    if not isinstance(payload, dict):
        return "", ""
    canonical_ref = str(payload.get("resolved_ref") or "").strip()
    wrapper_ref = str(payload.get("wrapper_ref") or payload.get("requested_ref") or payload.get("ref") or "").strip()
    if canonical_ref and wrapper_ref == canonical_ref:
        wrapper_ref = ""
    return canonical_ref, wrapper_ref


def _should_keep_inline_direct_load_tool_result(value: Any, *, source_kind: str) -> bool:
    normalized = str(source_kind or "").strip().lower()
    if normalized not in _DIRECT_LOAD_INLINE_TOOL_RESULT_SOURCES:
        return False
    payload = _parsed_json_payload(value)
    if not isinstance(payload, dict):
        return False
    if payload.get("ok") is not True:
        return False
    level = str(payload.get("level") or "").strip().lower()
    if level != "l2":
        return False
    uri = str(payload.get("uri") or "").strip()
    if not uri.startswith(RESOURCE_URI_PREFIXES):
        return False
    content = payload.get("content")
    l0 = payload.get("l0")
    l1 = payload.get("l1")
    if not isinstance(content, str):
        return False
    if not isinstance(l0, str) or not isinstance(l1, str):
        return False
    return True


def _should_keep_inline_spawn_child_tool_result(payload: dict[str, Any]) -> bool:
    children = payload.get("children")
    if not isinstance(children, list) or not all(isinstance(item, dict) for item in children):
        return False
    return _inline_tool_payload_fits_limits(payload)


def _should_keep_inline_search_tool_result(payload: dict[str, Any]) -> bool:
    if payload.get("ok") is not True:
        return False
    hits = payload.get("hits")
    if not isinstance(hits, list):
        return False
    if payload.get("count") in {None, ""}:
        return False
    if "query" not in payload or "overflow" not in payload or "requires_refine" not in payload or "cap" not in payload:
        return False
    if any(not isinstance(item, dict) for item in hits):
        return False
    if any("line" not in item or "preview" not in item for item in hits):
        return False
    return _inline_tool_payload_fits_limits(payload)


def _should_keep_inline_tool_contract(value: Any) -> bool:
    """契约块必须原样留在上下文里。

    块被换成 6 行预览信封时，在场判据看不见它——该工具从此**永远水合不上且没有任何报错**，
    症状只是"某些工具反复走冲动调用"（D10）。26 份 toolskill 实测最大 6001 字符（
    `manage_task_nodes`，正好压在 `INLINE_CHAR_LIMIT` 上），上限沿用 always-inline 那档
    16000，留一倍以上余量；真顶到上限时靠 `tool_contract_presence` 读数发现，不靠猜。

    判据按**内容**而不是按 `tool_result:<名>` 枚举：投递道是"任何已授权工具都可能带块"，
    列名字迟早漏一条，而且名字拼错（`*_cn`）在这里是静默失效。
    """
    length = contract_text_length(value)
    return 0 < length <= OPEN_EXCERPT_CHAR_LIMIT


def _should_keep_inline_tool_result(value: Any, *, source_kind: str) -> bool:
    normalized = str(source_kind or "").strip().lower()
    if _should_keep_inline_tool_contract(value):
        return True
    if normalized in _ALWAYS_INLINE_TOOL_RESULT_SOURCES:
        return len(_stringify(value)) <= OPEN_EXCERPT_CHAR_LIMIT
    if _should_keep_inline_direct_load_tool_result(value, source_kind=source_kind):
        return True
    payload = _parsed_json_payload(value)
    if not isinstance(payload, dict):
        return False
    if normalized == "tool_result:content_open":
        excerpt = str(payload.get("excerpt") or "").strip()
        has_line_range = payload.get("start_line") not in {None, ""} and payload.get("end_line") not in {None, ""}
        has_char_range = payload.get("start_char") not in {None, ""} and payload.get("end_char") not in {None, ""}
        if not excerpt or not (has_line_range or has_char_range):
            return False
        # content_open 节选按"正文内容"计字符，元数据不计入：_excerpt/_char_excerpt
        # 已把正文截断到当次模式上限（行模式 16000 / 字符模式 128000），这里只需确认
        # 正文未超最大上限即可内联。若沿用旧逻辑量"节选+元数据"的序列化总长，接近
        # 上限的节选会因元数据开销被误外部化，触发打开→外部化→指回原 ref 的死循环。
        return len(excerpt) <= CHAR_MODE_OPEN_CHAR_LIMIT
    if normalized == "tool_result:content_search":
        return _should_keep_inline_search_tool_result(payload)
    if normalized == "tool_result:spawn_child_nodes":
        return _should_keep_inline_spawn_child_tool_result(payload)
    if normalized not in {"tool_result:content", "tool_result:filesystem"}:
        return False
    excerpt = str(payload.get("excerpt") or "").strip()
    if excerpt and payload.get("start_line") not in {None, ""} and payload.get("end_line") not in {None, ""}:
        if normalized == "tool_result:content":
            # 多动作 content 工具的 open 结果：与 content_open 一样按正文计字符（元
            # 数据不计入），但保留既有行数闸门——超过 MAX_OPEN_LINES 的多行结果仍需
            # 外部化（该契约由回归测试锁定）。
            return len(excerpt) <= CHAR_MODE_OPEN_CHAR_LIMIT and _line_count(excerpt) <= MAX_OPEN_LINES
        return _inline_tool_payload_fits_limits(payload) and _line_count(excerpt) <= MAX_OPEN_LINES
    return _should_keep_inline_search_tool_result(payload)


def tool_result_delivery_policy(
    value: Any,
    *,
    source_kind: str,
    tool_result_inline_full: bool = False,
) -> str:
    normalized = str(source_kind or "").strip().lower()
    text = _stringify(value)
    if normalized.startswith("tool_result:"):
        if bool(tool_result_inline_full):
            return "inline_full"
        if _should_keep_inline_tool_result(value, source_kind=source_kind):
            return "inline_small"
    if len(text) <= INLINE_CHAR_LIMIT:
        return "inline_small"
    return "summary_with_ref"


def _looks_like_react_node_payload(value: Any, *, runtime: dict[str, Any] | None = None) -> bool:
    payload: dict[str, Any] | None = None
    if isinstance(value, dict):
        payload = value
    elif isinstance(value, str):
        text = value.strip()
        if not text.startswith("{"):
            return False
        try:
            parsed = json.loads(text)
        except Exception:
            return False
        if isinstance(parsed, dict):
            payload = parsed
    if not isinstance(payload, dict):
        return False
    required_keys = {"task_id", "node_id", "node_kind", "goal", "prompt"}
    if not required_keys.issubset(payload.keys()):
        return False
    if not isinstance(runtime, dict):
        return True
    runtime_task_id = str(runtime.get("task_id") or "").strip()
    runtime_node_id = str(runtime.get("node_id") or "").strip()
    runtime_node_kind = str(runtime.get("node_kind") or "").strip().lower()
    payload_task_id = str(payload.get("task_id") or "").strip()
    payload_node_id = str(payload.get("node_id") or "").strip()
    payload_node_kind = str(payload.get("node_kind") or "").strip().lower()
    if runtime_task_id and payload_task_id and runtime_task_id != payload_task_id:
        return False
    if runtime_node_id and payload_node_id and runtime_node_id != payload_node_id:
        return False
    if runtime_node_kind and payload_node_kind and runtime_node_kind != payload_node_kind:
        return False
    return True


def parse_content_envelope(value: Any) -> ContentEnvelope | None:
    if isinstance(value, ContentEnvelope):
        return value
    payload: dict[str, Any] | None = None
    if isinstance(value, dict):
        payload = value
    elif isinstance(value, str):
        text = value.strip()
        if not text.startswith("{"):
            return None
        try:
            parsed = json.loads(text)
        except Exception:
            return None
        if isinstance(parsed, dict):
            payload = parsed
    if not isinstance(payload, dict) or str(payload.get("type") or "").strip() != "content_ref":
        return None
    raw_handle = payload.get("handle")
    handle = None
    if isinstance(raw_handle, dict):
        handle = ContentHandle(
            ref=str(raw_handle.get("ref") or payload.get("ref") or "").strip(),
            artifact_id=str(raw_handle.get("artifact_id") or "").strip(),
            uri=str(raw_handle.get("uri") or "").strip(),
            source_kind=str(raw_handle.get("source_kind") or "text").strip() or "text",
            display_name=str(raw_handle.get("display_name") or "").strip(),
            mime_type=str(raw_handle.get("mime_type") or "text/plain").strip() or "text/plain",
            origin_ref=str(raw_handle.get("origin_ref") or "").strip(),
            size_bytes=int(raw_handle.get("size_bytes") or 0),
            line_count=int(raw_handle.get("line_count") or 0),
            char_count=int(raw_handle.get("char_count") or 0),
            content_display_replaced=bool(raw_handle.get("content_display_replaced")),
            head_preview=str(raw_handle.get("head_preview") or "").strip(),
            tail_preview=str(raw_handle.get("tail_preview") or "").strip(),
            requested_ref=str(raw_handle.get("requested_ref") or "").strip(),
            resolved_ref=str(raw_handle.get("resolved_ref") or "").strip(),
            wrapper_ref=str(raw_handle.get("wrapper_ref") or "").strip(),
            wrapper_depth=int(raw_handle.get("wrapper_depth") or 0),
            invocation_text=str(raw_handle.get("invocation_text") or "").strip(),
            canonical_summary=str(raw_handle.get("canonical_summary") or "").strip(),
        )
    return ContentEnvelope(
        type="content_ref",
        summary=str(payload.get("summary") or "").strip(),
        ref=str(payload.get("ref") or getattr(handle, "ref", "") or "").strip(),
        resolved_ref=str(payload.get("resolved_ref") or getattr(handle, "resolved_ref", "") or "").strip(),
        wrapper_ref=str(payload.get("wrapper_ref") or getattr(handle, "wrapper_ref", "") or "").strip(),
        handle=handle,
        next_actions=[str(item) for item in list(payload.get("next_actions") or []) if str(item or "").strip()],
    )


def content_summary_and_ref(value: Any) -> tuple[str, str]:
    envelope = parse_content_envelope(value)
    if envelope is not None:
        canonical_ref = str(envelope.resolved_ref or getattr(envelope.handle, "resolved_ref", "") or envelope.ref or "")
        return envelope.summary, canonical_ref
    structured_ref, _wrapper_ref = _structured_ref_payload(value)
    if structured_ref:
        return _stringify(value), structured_ref
    if isinstance(value, (dict, list)):
        return _stringify(value), ""
    return str(value or ""), ""


def content_ref(value: Any) -> str:
    return content_summary_and_ref(value)[1]


@dataclass
class ResolvedTarget:
    """`ref`/`path` 的定位结果——只回答"目标是谁"，不含正文。

    定位阶段唯一的读取是 canonical wrapper 的窥视/解包（信封是小 JSON）。
    正文由 `_load_target_text` 单独加载，两条出口（整读 / 流式搜索）才能分开。
    """

    ref: str
    artifact_id: str
    uri: str
    source_kind: str
    display_name: str
    mime_type: str
    origin_ref: str
    invocation_text: str
    requested_ref: str
    resolved_ref: str
    wrapper_ref: str
    wrapper_depth: int
    is_gzip: bool = False
    artifact: Any = None
    # artifact 记录里的原始字节数（gzip 守卫按它判，不按磁盘压缩体积）。
    record_size_bytes: int | None = None
    # path 目标的磁盘字节数（handle.size_bytes 口径）；artifact 为 None。
    file_size_bytes: int | None = None
    # gzip wrapper 解包时已经读过正文，避免 `_load_target_text` 重复解压。
    preloaded_text: str | None = None


class ContentNavigationService:
    def __init__(
        self,
        *,
        workspace: Path,
        allowed_dir: Path | None = None,
        allowed_roots: Any = None,
        artifact_store: Any = None,
        artifact_lookup: Any = None,
        rg_threshold_bytes: int | None = None,
        rg_max_bytes: int | None = None,
        rg_path: str = "",
    ) -> None:
        self._workspace = Path(workspace).resolve()
        self._allowed_dir = Path(allowed_dir).resolve() if allowed_dir is not None else None
        # 档位根清单（只读档）：非空时优先于 `allowed_dir`，且是**多根**。
        self._allowed_roots = _normalized_roots(allowed_roots)
        self._artifact_store = artifact_store
        self._artifact_lookup = artifact_lookup
        threshold = (
            int(rg_threshold_bytes)
            if rg_threshold_bytes is not None
            else rg_backend.RG_DEFAULT_THRESHOLD_BYTES
        )
        self._rg_threshold_bytes = max(0, threshold)
        ceiling = (
            int(rg_max_bytes)
            if rg_max_bytes is not None
            else rg_backend.RG_DEFAULT_MAX_BYTES
        )
        self._rg_max_bytes = max(self._rg_threshold_bytes, ceiling)
        self._rg_path = str(rg_path or "")

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        return self._allowed_roots

    def with_runtime_roots(self, runtime: dict[str, Any] | None) -> "ContentNavigationService":
        """按当次调用的档位根派生一个新实例（工具实例是共享的，不能就地改）。"""
        roots = runtime_read_roots(runtime)
        if not roots or roots == self._allowed_roots:
            return self
        return ContentNavigationService(
            workspace=self._workspace,
            allowed_dir=None,
            allowed_roots=roots,
            artifact_store=self._artifact_store,
            artifact_lookup=self._artifact_lookup,
            rg_threshold_bytes=self._rg_threshold_bytes,
            rg_max_bytes=self._rg_max_bytes,
            rg_path=self._rg_path,
        )

    def register_full_output_file(
        self,
        *,
        source_path: Any,
        runtime: dict[str, Any] | None = None,
        display_name: str = "exec full output",
        source_kind: str = "tool_result:exec",
        source_encoding: str = "utf-8",
    ) -> dict[str, Any] | None:
        """把一份远超内存预算的全量输出文件登记成 artifact，返回 ref 与规模读数。

        工具（exec）只负责把原始字节 tee 到文件并嗅出编码；登记归这里，因为 task/node
        归属口径（`_runtime_task_id` 的 adhoc 兜底）与 artifact store 都在本服务手上。
        登记走流式入口，全程不把整份内容读进内存。失败返回 None，调用方据此如实
        退回「中段未保留」，不谎报有全量。
        """
        register = getattr(self._artifact_store, "create_text_artifact_from_file", None)
        if not callable(register):
            return None
        try:
            record, line_count, char_count = register(
                task_id=_runtime_task_id(runtime),
                node_id=_runtime_node_id(runtime),
                kind=source_kind,
                title=display_name,
                source_path=source_path,
                source_encoding=source_encoding,
            )
        except Exception:
            return None
        ref = artifact_ref_from_id(getattr(record, "artifact_id", ""))
        if not ref:
            return None
        return {
            "ref": ref,
            "line_count": int(line_count or 0),
            "char_count": int(char_count or 0),
            "size_bytes": int(getattr(record, "size_bytes", 0) or 0),
        }

    def maybe_externalize_text(
        self,
        value: Any,
        *,
        runtime: dict[str, Any] | None = None,
        display_name: str = "",
        source_kind: str = "text",
        mime_type: str = "text/plain",
        force: bool = False,
        delivery_metadata: dict[str, Any] | None = None,
    ) -> ContentEnvelope | None:
        envelope = parse_content_envelope(value)
        if envelope is not None and not force:
            return envelope
        text = _stringify(value)
        if not text:
            return None
        if not force and tool_result_delivery_policy(
            value,
            source_kind=source_kind,
            tool_result_inline_full=bool((delivery_metadata or {}).get("tool_result_inline_full", False)),
        ) != "summary_with_ref":
            return None
        display = _display_name(display_name, source_kind=source_kind, fallback=source_kind)
        origin_ref = _extract_origin_ref(value)
        invocation_text = str((delivery_metadata or {}).get("invocation_text") or "").strip()
        full_output = _full_output_hint(value)
        if full_output is not None:
            # ref 指向已登记的全量 artifact，不再把残缺载荷存成第二份。预览仍取载荷
            # 头部（与其他工具同形），但行数/字符数/体积换成全量的读数，否则信封会
            # 把头尾摘录的规模说成整份输出的规模。
            artifact_id = _artifact_id_from_ref(full_output["ref"])
            artifact = self._lookup_artifact(artifact_id)
            handle = self._build_handle(
                ref=full_output["ref"],
                artifact_id=artifact_id,
                uri=str(getattr(artifact, "path", "") or ""),
                source_kind=source_kind,
                display_name=display,
                mime_type=mime_type,
                origin_ref=origin_ref,
                invocation_text=invocation_text,
                text=text,
                file_size_bytes=full_output["size_bytes"] or None,
            )
            handle.line_count = int(full_output["line_count"])
            handle.char_count = int(full_output["char_count"])
            handle.requested_ref = handle.ref
            handle.resolved_ref = handle.ref
            summary = _tool_result_externalization_summary(
                handle,
                call_status=str((delivery_metadata or {}).get("tool_status") or ""),
                preview=_externalized_tool_result_preview(text),
            )
            if full_output["truncated"]:
                summary = (
                    f"{summary}\nFull output file was itself capped; content beyond the cap was not retained."
                )
            return ContentEnvelope(
                summary=summary,
                ref=handle.ref,
                resolved_ref=handle.ref,
                handle=handle,
            )
        handle = self._persist_text(
            text,
            runtime=runtime,
            display_name=display,
            source_kind=source_kind,
            mime_type=mime_type,
            origin_ref=origin_ref,
            invocation_text=invocation_text,
        )
        resolved_ref, nested_depth = self._resolved_ref_and_depth_from_value(value)
        handle = self._apply_handle_refs(
            handle,
            requested_ref=handle.ref,
            resolved_ref=resolved_ref,
            wrapper_ref=handle.ref if resolved_ref and resolved_ref != handle.ref else "",
            wrapper_depth=(1 + nested_depth) if resolved_ref and resolved_ref != handle.ref else 0,
        )
        handle.canonical_summary = self._canonical_summary_for_handle(handle)
        if source_kind.startswith("tool_result:"):
            summary = _tool_result_externalization_summary(
                handle,
                call_status=str((delivery_metadata or {}).get("tool_status") or ""),
                preview=_externalized_tool_result_preview(text),
            )
        else:
            summary = _content_summary(handle)
        return ContentEnvelope(
            summary=summary,
            ref=handle.ref,
            resolved_ref=handle.resolved_ref,
            wrapper_ref=handle.wrapper_ref,
            handle=handle,
        )

    def externalize_for_message(
        self,
        value: Any,
        *,
        runtime: dict[str, Any] | None = None,
        display_name: str = "",
        source_kind: str = "message",
        force: bool = False,
        compact: bool = False,
        delivery_metadata: dict[str, Any] | None = None,
    ) -> Any:
        envelope = self.maybe_externalize_text(
            value,
            runtime=runtime,
            display_name=display_name,
            source_kind=source_kind,
            force=force,
            delivery_metadata=delivery_metadata,
        )
        if envelope is None:
            return value
        if compact:
            handle_source_kind = (
                str(getattr(envelope.handle, "source_kind", "") or "").strip().lower()
                if envelope.handle is not None
                else ""
            )
            if handle_source_kind.startswith("tool_result:"):
                # 工具结果信封的摘要本身即为模型面契约（成败 + ref + 预览），
                # 不得再走 compact 的"剥预览"重建。
                return _json_dumps(envelope.to_model_dict(summary_override=envelope.summary))
            summary = _compact_summary_text(envelope.summary)
            if envelope.handle is not None:
                summary = _content_summary(envelope.handle, include_preview=False)
            return _json_dumps(envelope.to_model_dict(summary_override=summary))
        return _json_dumps(envelope.to_dict())

    def summarize_for_storage(
        self,
        value: Any,
        *,
        runtime: dict[str, Any] | None = None,
        display_name: str = "",
        source_kind: str = "content",
        force: bool = False,
        delivery_metadata: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        envelope = self.maybe_externalize_text(
            value,
            runtime=runtime,
            display_name=display_name,
            source_kind=source_kind,
            force=force,
            delivery_metadata=delivery_metadata,
        )
        if envelope is not None:
            return envelope.summary, envelope.ref
        return content_summary_and_ref(value)

    def prepare_messages_for_model(
        self,
        messages: list[dict[str, Any]],
        *,
        runtime: dict[str, Any] | None = None,
        source_prefix: str = "message",
    ) -> list[dict[str, Any]]:
        prepared: list[dict[str, Any]] = []
        preserved_node_payload = False
        for index, message in enumerate(list(messages or [])):
            if not isinstance(message, dict):
                prepared.append(message)
                continue
            role = str(message.get("role") or "").strip().lower()
            if role not in {"user", "assistant", "tool"}:
                prepared.append(dict(message))
                continue
            updated = dict(message)
            if "content" in updated:
                preserve_inline = (
                    not preserved_node_payload
                    and role == "user"
                    and str(source_prefix or "").strip().lower() == "react"
                    and _looks_like_react_node_payload(updated.get("content"), runtime=runtime)
                )
                if preserve_inline:
                    preserved_node_payload = True
                else:
                    updated["content"] = self.externalize_for_message(
                        updated.get("content"),
                        runtime=runtime,
                        display_name=f"{source_prefix}-{role}-{index + 1}",
                        source_kind=f"{source_prefix}_{role}",
                        compact=True,
                    )
            prepared.append(updated)
        return prepared

    def describe(self, *, ref: str | None = None, path: str | None = None, view: str = "canonical") -> dict[str, Any]:
        text, handle = self._resolve(ref=ref, path=path, view=view)
        return {
            "ok": True,
            "ref": handle.ref,
            "requested_ref": handle.requested_ref,
            "resolved_ref": handle.resolved_ref or handle.ref,
            "wrapper_ref": handle.wrapper_ref,
            "wrapper_depth": handle.wrapper_depth,
            "handle": handle.to_dict(),
            "summary": _content_summary(handle),
            "size_bytes": handle.size_bytes,
            "line_count": handle.line_count,
            "char_count": handle.char_count,
            "mime_type": handle.mime_type,
            "content_display_replaced": bool(handle.content_display_replaced),
        }

    def head(self, *, ref: str | None = None, path: str | None = None, lines: int = DEFAULT_OPEN_LINES, view: str = "canonical") -> dict[str, Any]:
        return self._excerpt(ref=ref, path=path, start_line=1, end_line=max(1, min(int(lines or DEFAULT_OPEN_LINES), MAX_OPEN_LINES)), view=view)

    def tail(self, *, ref: str | None = None, path: str | None = None, lines: int = DEFAULT_OPEN_LINES, view: str = "canonical") -> dict[str, Any]:
        text, handle = self._resolve(ref=ref, path=path, view=view)
        all_lines = text.splitlines()
        # 单行（或空）内容：行寻址取不到"尾部"，改用字符寻址回显末尾一段，
        # 而不是像旧逻辑那样退化成回显头部。
        if len(all_lines) <= 1:
            total = len(text)
            start_char = max(1, total - OPEN_EXCERPT_CHAR_LIMIT + 1)
            return self._char_excerpt(ref=ref, path=path, start_char=start_char, end_char=total, view=view)
        size = max(1, min(int(lines or DEFAULT_OPEN_LINES), MAX_OPEN_LINES))
        start_line = max(1, len(all_lines) - size + 1)
        return self._excerpt(ref=ref, path=path, start_line=start_line, end_line=len(all_lines), view=view)

    def open(
        self,
        *,
        ref: str | None = None,
        path: str | None = None,
        view: str = "canonical",
        start_line: int | None = None,
        end_line: int | None = None,
        around_line: int | None = None,
        window: int | None = None,
        start_char: int | None = None,
        end_char: int | None = None,
    ) -> dict[str, Any]:
        has_char_selector = start_char is not None or end_char is not None
        has_range_selector = start_line is not None or end_line is not None
        has_around_selector = around_line is not None or window is not None
        # 两族数值选择器同时在场时做确定性消歧：行寻址优先（契约自己就写行寻址是默认，
        # 字符族本是单行/超大内容的兜底；首行超限的字符兜底也让降级停在"更小摘录 +
        # 续读指引"）。消歧必须留痕：回执其余字段与一次正常行模式调用逐字段相同，
        # 没有 selector_conflict 模型就无从知道自己的字符请求被丢弃。
        selector_conflict: dict[str, Any] | None = None
        if has_char_selector and (has_range_selector or has_around_selector):
            selector_conflict = {
                "used": "line",
                "discarded": {"start_char": start_char, "end_char": end_char},
            }
            start_char = None
            end_char = None
            has_char_selector = False
        if has_char_selector:
            if start_char is not None and int(start_char) < 1:
                raise ValueError("start_char must be >= 1")
            if end_char is not None and int(end_char) < 1:
                raise ValueError("end_char must be >= 1")
            sc = int(start_char or 1)
            ec = int(end_char) if end_char is not None else sc + CHAR_MODE_OPEN_CHAR_LIMIT - 1
            if ec < sc:
                raise ValueError("end_char must be >= start_char")
            return self._char_excerpt(ref=ref, path=path, start_char=sc, end_char=ec, view=view)
        if has_range_selector and has_around_selector:
            raise ValueError("choose either start_line/end_line or around_line/window, not both")
        if start_line is not None and int(start_line) < 1:
            raise ValueError("start_line must be >= 1")
        if end_line is not None and int(end_line) < 1:
            raise ValueError("end_line must be >= 1")
        if around_line is not None and int(around_line) < 1:
            raise ValueError("around_line must be >= 1")
        if window is not None and int(window) < 1:
            raise ValueError("window must be >= 1")
        if window is not None and around_line is None:
            raise ValueError("window requires around_line")
        if around_line is not None:
            span = min(int(window or DEFAULT_OPEN_LINES), MAX_OPEN_LINES)
            half = max(1, span // 2)
            start_line = max(1, int(around_line) - half)
            end_line = max(start_line, int(around_line) + half)
            payload = self._excerpt(ref=ref, path=path, start_line=start_line, end_line=end_line, view=view)
        elif has_range_selector:
            start = max(1, int(start_line or 1))
            finish = max(start, int(end_line or start))
            if (finish - start + 1) > MAX_OPEN_LINES:
                finish = start + MAX_OPEN_LINES - 1
            payload = self._excerpt(ref=ref, path=path, start_line=start, end_line=finish, view=view)
        else:
            # 默认（未传任何 line/char 参数）：从第 1 行起按字符上限行对齐取整，不再
            # 固定 80 行；小文件可一次读全，密集文件停在最后一个不超限的整行。
            payload = self._excerpt(ref=ref, path=path, start_line=1, end_line=None, view=view)
        if selector_conflict is not None:
            payload["selector_conflict"] = selector_conflict
        return payload

    @staticmethod
    def is_image_mime_type(mime_type: str | None) -> bool:
        return str(mime_type or "").strip().lower().startswith("image/")

    @staticmethod
    def _guess_path_mime_type(path: Path) -> str:
        guessed, _ = mimetypes.guess_type(str(path))
        return str(guessed or "application/octet-stream").strip() or "application/octet-stream"

    @staticmethod
    def _path_file_size(path: Path) -> int:
        """磁盘真实字节数；取不到时回 0，让 _build_handle 回落到文本编码长度。"""
        try:
            return int(path.stat().st_size)
        except OSError:
            return 0

    def open_target_descriptor(
        self,
        *,
        ref: str | None = None,
        path: str | None = None,
        view: str = "canonical",
        _requested_ref: str = "",
        _wrapper_ref: str = "",
        _wrapper_depth: int = 0,
        _visited_refs: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        resolved_view = self._normalize_view(view)
        if path:
            file_path = self._resolve_workspace_path(path)
            # 图片 reopen 走这条分支且只读扩展名就返回 ok:True，缺文件时必须在这里失败：
            # 抛错让 tool 的 except 收成 ok:False 工具错误，绝不允许把不存在的路径交给
            # 下一轮多模态请求（先例：node:9749c1299074 因此整节点停车）。
            if not file_path.exists():
                raise FileNotFoundError(f"path not found: {path}")
            if not file_path.is_file():
                raise ValueError(DIRECTORY_PATH_ERROR_HINT.format(target=path))
            mime_type = self._guess_path_mime_type(file_path)
            try:
                ref_path = str(file_path.relative_to(self._workspace)).replace("\\", "/")
            except ValueError:
                ref_path = str(file_path)
            path_ref = f"path:{ref_path}"
            return {
                "path": str(file_path),
                "requested_ref": _requested_ref or path_ref,
                "resolved_ref": path_ref,
                "wrapper_ref": _wrapper_ref,
                "wrapper_depth": _wrapper_depth,
                "display_name": file_path.name,
                "mime_type": mime_type,
                "source_kind": "file_path",
            }

        normalized_ref = self._normalize_ref(ref)
        if normalized_ref.startswith("path:"):
            file_path = self._resolve_ref_workspace_path(normalized_ref[5:])
            if not file_path.exists():
                raise FileNotFoundError(f"path not found: {normalized_ref[5:]}")
            if not file_path.is_file():
                raise ValueError(DIRECTORY_PATH_ERROR_HINT.format(target=normalized_ref[5:]))
            mime_type = self._guess_path_mime_type(file_path)
            try:
                ref_path = str(file_path.relative_to(self._workspace)).replace("\\", "/")
            except ValueError:
                ref_path = str(file_path)
            path_ref = f"path:{ref_path}"
            return {
                "path": str(file_path),
                "requested_ref": _requested_ref or normalized_ref,
                "resolved_ref": path_ref,
                "wrapper_ref": _wrapper_ref,
                "wrapper_depth": _wrapper_depth,
                "display_name": file_path.name,
                "mime_type": mime_type,
                "source_kind": "file_path",
            }
        if not normalized_ref.startswith("artifact:"):
            raise ValueError(
                f"unsupported content ref: {normalized_ref or '<empty>'}. "
                "Artifact content must be opened via an artifact: ref passed as `ref`; "
                "filesystem paths must be passed via the `path` parameter instead."
            )
        if normalized_ref in _visited_refs:
            raise ValueError("content ref cycle detected")
        if _wrapper_depth > _MAX_WRAPPER_DEPTH:
            raise ValueError(f"content ref wrapper depth exceeded: {_MAX_WRAPPER_DEPTH}")
        artifact_id = _artifact_id_from_ref(normalized_ref)
        artifact = self._lookup_artifact(artifact_id)
        if artifact is None:
            bare_id = normalized_ref.split(":", 1)[1]
            if bare_id != artifact_id:
                artifact = self._lookup_artifact(bare_id)
            if artifact is not None:
                artifact_id = bare_id
        if artifact is None or not getattr(artifact, "path", None):
            raise FileNotFoundError(_artifact_not_found_message(artifact_id))
        artifact_path = Path(str(artifact.path))
        mime_type = str(getattr(artifact, "mime_type", "") or "").strip() or self._guess_path_mime_type(artifact_path)
        requested_ref = _requested_ref or normalized_ref
        if resolved_view == "canonical" and not self.is_image_mime_type(mime_type):
            # 磁盘治理（P0）：gzip artifact 走统一读端解压；延迟导入避免 g3ku↔main 模块级循环。
            if artifact_path.suffix == ".gz" or str(getattr(artifact, "content_encoding", "") or "").strip().lower() == "gzip":
                from main.storage.artifact_store import read_artifact_text

                text = read_artifact_text(artifact)
            else:
                text = artifact_path.read_text(encoding="utf-8") if artifact_path.exists() else ""
            next_ref = self._next_wrapper_ref_from_value(text)
            if next_ref:
                if next_ref == normalized_ref:
                    raise ValueError("content ref cycle detected")
                return self.open_target_descriptor(
                    ref=next_ref,
                    view=resolved_view,
                    _requested_ref=requested_ref,
                    _wrapper_ref=_wrapper_ref or normalized_ref,
                    _wrapper_depth=_wrapper_depth + 1,
                    _visited_refs=(*_visited_refs, normalized_ref),
                )
        return {
            "path": str(artifact_path),
            "requested_ref": requested_ref,
            "resolved_ref": normalized_ref,
            "wrapper_ref": _wrapper_ref,
            "wrapper_depth": _wrapper_depth,
            "display_name": str(getattr(artifact, "title", "") or artifact_path.name),
            "mime_type": mime_type,
            "source_kind": str(getattr(artifact, "kind", "") or "artifact"),
        }

    def is_image_target_payload(self, payload: dict[str, Any] | None) -> bool:
        data = dict(payload or {})
        handle = data.get("handle") if isinstance(data.get("handle"), dict) else {}
        mime_type = str(handle.get("mime_type") or data.get("mime_type") or "").strip()
        return self.is_image_mime_type(mime_type)

    def read(
        self,
        *,
        ref: str | None = None,
        path: str | None = None,
        view: str = "canonical",
    ) -> dict[str, Any]:
        text, handle = self._resolve(ref=ref, path=path, view=view)
        return {
            "ok": True,
            "ref": handle.ref,
            "requested_ref": handle.requested_ref,
            "resolved_ref": handle.resolved_ref or handle.ref,
            "wrapper_ref": handle.wrapper_ref,
            "wrapper_depth": handle.wrapper_depth,
            "handle": handle.to_dict(),
            "content": text,
        }

    def search(
        self,
        *,
        query: str,
        ref: str | None = None,
        path: str | None = None,
        view: str = "canonical",
        limit: int = DEFAULT_SEARCH_LIMIT,
        before: int = 2,
        after: int = 2,
    ) -> dict[str, Any]:
        needle = str(query or "").strip()
        if needle:
            streamed = self._search_streamed_target(
                ref=ref,
                path=path,
                view=view,
                needle=needle,
                limit=limit,
                before=before,
                after=after,
            )
            if streamed is not None:
                return streamed
        text, handle = self._resolve(ref=ref, path=path, view=view)
        if not needle:
            return {"ok": False, "error": "query is required"}
        if handle.content_display_replaced:
            # 二进制目标：展示文本是占位串，对它做文本搜索只会产生假阴性
            # （有效 PDF 里搜不到 %PDF 即由此而来）。改扫原始字节。
            return self._search_binary_target(query=needle, handle=handle, limit=limit)
        lines = text.splitlines()
        results: list[dict[str, Any]] = []
        max_hits = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
        before_count = max(0, min(int(before or 0), 10))
        after_count = max(0, min(int(after or 0), 10))
        try:
            pattern = re.compile(needle, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(needle), re.IGNORECASE)
        total_matches = 0
        for index, line in enumerate(lines):
            if not pattern.search(line):
                continue
            total_matches += 1
            if total_matches > max_hits:
                return _search_refine_payload(query=needle, cap=max_hits, ref=handle.ref, handle=handle)
            start = max(0, index - before_count)
            end = min(len(lines), index + after_count + 1)
            # preview 每行都带行号栏：只标命中行的话，上下文的 ±N 行仍要靠肉眼数，
            # 那正是"引用行号比真值偏 2"的来源。
            preview = "\n".join(
                _numbered_line(number, lines[number - 1])
                for number in range(start + 1, end + 1)
            ).strip()
            if len(preview) > SEARCH_PREVIEW_CHAR_LIMIT:
                preview = preview[:SEARCH_PREVIEW_CHAR_LIMIT].rstrip() + "…"
            results.append(
                {
                    "line": index + 1,
                    "preview": preview,
                }
            )
        return {
            "ok": True,
            "ref": handle.ref,
            "requested_ref": handle.requested_ref,
            "resolved_ref": handle.resolved_ref or handle.ref,
            "wrapper_ref": handle.wrapper_ref,
            "wrapper_depth": handle.wrapper_depth,
            "source_kind": handle.source_kind,
            "display_name": handle.display_name,
            "line_count": handle.line_count,
            "char_count": handle.char_count,
            "query": needle,
            "hits": results,
            "count": len(results),
            "overflow": False,
            "requires_refine": False,
            "cap": max_hits,
            "overflow_lower_bound": None,
            "message": "",
            "suggestions": [],
        }

    def _streamable_target_size(self, target: ResolvedTarget) -> int | None:
        """超过阈值的纯文本目标才进流式搜索；二进制/图片/gzip 不在此列。"""
        if target.is_gzip or not target.uri:
            return None
        if self.is_image_mime_type(target.mime_type):
            return None
        size_bytes = self._path_file_size(Path(target.uri))
        if not size_bytes:
            size_bytes = int(target.file_size_bytes or 0) or int(target.record_size_bytes or 0)
        if size_bytes <= self._rg_threshold_bytes:
            return None
        return size_bytes

    def _search_streamed_target(
        self,
        *,
        ref: str | None,
        path: str | None,
        view: str,
        needle: str,
        limit: int,
        before: int,
        after: int,
    ) -> dict[str, Any] | None:
        """rg 流式搜索；None 表示不适用，由调用方回退整读实现。"""
        target = self._resolve_target(ref=ref, path=path, view=view)
        size_bytes = self._streamable_target_size(target)
        if size_bytes is None:
            return None
        if size_bytes > self._rg_max_bytes:
            raise ValueError(
                RG_STREAM_SIZE_LIMIT_HINT.format(
                    target=target.uri,
                    size_bytes=size_bytes,
                    limit_bytes=self._rg_max_bytes,
                )
            )
        rg_binary = rg_backend.resolve_rg_binary(rg_path=self._rg_path)
        if not rg_binary:
            return None
        source = Path(target.uri)
        profile = rg_backend.preflight_text(source)
        if profile is None:
            return None
        max_hits = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
        before_count = max(0, min(int(before or 0), 10))
        after_count = max(0, min(int(after or 0), 10))
        try:
            raw = rg_backend.search_file(
                path=source,
                query=needle,
                limit=max_hits,
                before=before_count,
                after=after_count,
                rg_binary=rg_binary,
            )
        except (rg_backend.RgUnavailableError, rg_backend.RgNotApplicableError):
            return None
        if target.source_kind == "file_path":
            file_size_bytes: int | None = target.file_size_bytes
            mime_type = "text/plain"
        else:
            file_size_bytes = profile.content_size_bytes
            mime_type = target.mime_type
        handle = self._build_handle(
            ref=target.ref,
            artifact_id=target.artifact_id,
            uri=target.uri,
            source_kind=target.source_kind,
            display_name=target.display_name,
            mime_type=mime_type,
            origin_ref=target.origin_ref,
            invocation_text=target.invocation_text,
            text="",
            file_size_bytes=file_size_bytes,
            content_display_replaced=False,
            line_count=profile.line_count,
            char_count=profile.char_count,
        )
        handle = self._apply_handle_refs(
            handle,
            requested_ref=target.requested_ref,
            resolved_ref=target.resolved_ref,
            wrapper_ref=target.wrapper_ref,
            wrapper_depth=target.wrapper_depth,
        )
        if len(raw.hit_lines) > max_hits:
            return _search_refine_payload(query=needle, cap=max_hits, ref=handle.ref, handle=handle)
        line_text = dict(raw.line_text)
        hits: list[dict[str, Any]] = []
        for line_number in raw.hit_lines[:max_hits]:
            start = max(1, line_number - before_count)
            end = min(max(profile.line_count, line_number), line_number + after_count)
            preview = "\n".join(
                _numbered_line(number, self._stream_line_text(source, number, line_text))
                for number in range(start, end + 1)
            ).strip()
            if len(preview) > SEARCH_PREVIEW_CHAR_LIMIT:
                preview = preview[:SEARCH_PREVIEW_CHAR_LIMIT].rstrip() + "…"
            hits.append({"line": line_number, "preview": preview})
        return {
            "ok": True,
            "ref": handle.ref,
            "requested_ref": handle.requested_ref,
            "resolved_ref": handle.resolved_ref or handle.ref,
            "wrapper_ref": handle.wrapper_ref,
            "wrapper_depth": handle.wrapper_depth,
            "source_kind": handle.source_kind,
            "display_name": handle.display_name,
            "line_count": handle.line_count,
            "char_count": handle.char_count,
            "query": needle,
            "hits": hits,
            "count": len(hits),
            "overflow": False,
            "requires_refine": False,
            "cap": max_hits,
            "overflow_lower_bound": None,
            "message": "",
            "suggestions": [],
        }

    @staticmethod
    def _stream_line_text(source: Path, line_number: int, known: dict[int, str]) -> str:
        """上下文行兜底：rg 事件流没覆盖到的行按整读口径补读（罕见，代价可接受）。"""
        if line_number in known:
            return known[line_number]
        try:
            with source.open("r", encoding="utf-8") as handle:
                for index, line in enumerate(handle, start=1):
                    if index == line_number:
                        return line.rstrip("\r\n")
        except (OSError, UnicodeDecodeError):
            return ""
        return ""

    def _search_binary_target(self, *, query: str, handle: ContentHandle, limit: int) -> dict[str, Any]:
        """二进制目标的字节级搜索：命中回报字节偏移 + 上下文。

        行/字符语义对二进制不适用，因此 line_count/char_count 恒为 0、并带 byte_level 标记；
        真实体积始终由 size_bytes（磁盘字节数）给出。
        """
        max_hits = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
        payload: dict[str, Any] = {
            "ok": True,
            "ref": handle.ref,
            "requested_ref": handle.requested_ref,
            "resolved_ref": handle.resolved_ref or handle.ref,
            "wrapper_ref": handle.wrapper_ref,
            "wrapper_depth": handle.wrapper_depth,
            "source_kind": handle.source_kind,
            "display_name": handle.display_name,
            "mime_type": handle.mime_type,
            "binary": True,
            "byte_level": True,
            "size_bytes": int(handle.size_bytes or 0),
            "line_count": 0,
            "char_count": 0,
            "query": query,
            "hits": [],
            "count": 0,
            "overflow": False,
            "requires_refine": False,
            "cap": max_hits,
            "overflow_lower_bound": None,
            "message": "",
            "suggestions": [],
        }
        file_path = Path(str(handle.uri or ""))
        if not str(handle.uri or "").strip() or not file_path.is_file():
            payload["message"] = (
                "binary target has no readable file path; byte-level search unavailable "
                "(artifact-backed binaries must be inspected via their file path)"
            )
            return payload
        needle = query.encode("utf-8", errors="replace")
        if not needle:
            payload["ok"] = False
            payload["message"] = "query is required"
            return payload
        regex = re.compile(re.escape(needle), re.IGNORECASE)
        overlap = max(0, len(needle) - 1)
        hits: list[dict[str, Any]] = []
        scanned_bytes = 0
        carry = b""
        with file_path.open("rb") as fh:
            while True:
                chunk = fh.read(_BINARY_SEARCH_CHUNK_BYTES)
                if not chunk:
                    break
                window = carry + chunk
                # 窗口起点 = 已扫描字节数 - carry 长度（carry 是上一窗口的尾巴，不能重复计数）。
                window_start = scanned_bytes - len(carry)
                for match in regex.finditer(window):
                    # carry 段内已完整匹配过的命中不重复上报；跨边界命中（延伸到新块）保留。
                    if match.end() <= len(carry):
                        continue
                    hits.append(
                        {
                            "byte_offset": window_start + match.start(),
                            "preview": self._binary_search_context(window, match.start(), match.end()),
                        }
                    )
                    if len(hits) > max_hits:
                        payload["hits"] = hits[:max_hits]
                        payload["count"] = len(payload["hits"])
                        payload["overflow"] = True
                        payload["requires_refine"] = True
                        payload["overflow_lower_bound"] = max_hits + 1
                        payload["message"] = f"more than {max_hits} byte-level matches; refine the query"
                        return payload
                scanned_bytes += len(chunk)
                carry = window[-overlap:] if overlap else b""
        payload["hits"] = hits
        payload["count"] = len(hits)
        payload["scanned_bytes"] = scanned_bytes
        return payload

    @staticmethod
    def _binary_search_context(window: bytes, start: int, end: int) -> str:
        lo = max(0, start - _BINARY_SEARCH_CONTEXT_BYTES)
        hi = min(len(window), end + _BINARY_SEARCH_CONTEXT_BYTES)
        raw = window[lo:hi].decode("latin-1", errors="replace")
        return "".join(ch if 32 <= ord(ch) < 127 else "." for ch in raw)

    def _excerpt(self, *, ref: str | None = None, path: str | None = None, start_line: int, end_line: int | None = None, view: str = "canonical", char_cap: int | None = None) -> dict[str, Any]:
        text, handle = self._resolve(ref=ref, path=path, view=view)
        lines = text.splitlines()
        cap = int(char_cap or OPEN_EXCERPT_CHAR_LIMIT)
        return self._build_line_excerpt_payload(handle=handle, lines=lines, start=int(start_line or 1), end_line=end_line, cap=cap)

    def _build_line_excerpt_payload(self, *, handle: ContentHandle, lines: list[str], start: int, end_line: int | None, cap: int) -> dict[str, Any]:
        """行对齐取整：只回显完整行，绝不在行中途截断；首行即超限时走单行字符兜底。"""
        total_lines = len(lines)
        start = max(1, min(start, total_lines)) if total_lines else 1
        finish = total_lines if end_line is None else max(start, min(int(end_line), total_lines))
        if total_lines == 0 or finish < start:
            return self._open_payload(
                handle=handle, start_line=start, end_line=start, excerpt="", truncated=False,
                shown_chars=0, shown_lines=0, total_range_chars=0, remaining_chars=handle.char_count,
                remaining_lines=total_lines,
            )
        range_lines = lines[start - 1 : finish]
        total_range_chars = len("\n".join(range_lines))
        body_cap = max(cap - _OPEN_NOTICE_RESERVE, cap // 2)
        # 二进制/图片目标的正文是占位串，它的"第 N 行"没有文件语义（行数与字符数本来
        # 就是占位串的统计），不加行号栏。
        show_line_numbers = not handle.content_display_replaced
        gutter_budget = _numbered_gutter_budget(finish) if show_line_numbers else 0

        def _render(line_number: int, text: str) -> str:
            return _numbered_line(line_number, text) if show_line_numbers else text

        first = range_lines[0]
        # 单行巨型 / 首行超限兜底：对这一行按字符截断，提示改用 start_char 或 exec。
        if len(first) > body_cap:
            shown_chars = min(body_cap, len(first))
            remaining_chars = max(len(first) - shown_chars, 0)
            notice = self._open_truncation_notice(
                mode="single_line", shown_chars=shown_chars, shown_lines=1,
                remaining_chars=remaining_chars, remaining_lines=0, next_char=shown_chars + 1,
            )
            excerpt = _render(start, first[:shown_chars].rstrip()) + notice
            return self._open_payload(
                handle=handle, start_line=start, end_line=start, excerpt=excerpt, truncated=True,
                shown_chars=shown_chars, shown_lines=1, total_range_chars=total_range_chars,
                remaining_chars=remaining_chars, remaining_lines=0,
            )
        # 行对齐累加整行，直到再加一行会超出正文上限。上限按"真正发出去的行号栏 +
        # 正文"累加，正文口径（shown_chars/remaining_chars/total_range_chars）仍只数
        # 原文字符，内联闸门与截断提示的读数口径不变。
        rendered: list[str] = []
        char_total = 0
        sent_total = 0
        actual_end = start - 1
        for offset, line in enumerate(range_lines):
            line_number = start + offset
            add_body = len(line) + (1 if rendered else 0)
            add_sent = len(line) + gutter_budget + (1 if rendered else 0)
            if rendered and sent_total + add_sent > body_cap:
                break
            rendered.append(_render(line_number, line))
            char_total += add_body
            sent_total += add_sent
            actual_end = line_number
        truncated = actual_end < finish
        body = "\n".join(rendered)
        shown_lines = len(rendered)
        remaining_lines = finish - actual_end
        remaining_chars = max(total_range_chars - char_total, 0)
        excerpt = body
        if truncated:
            excerpt = body + self._open_truncation_notice(
                mode="line", shown_chars=char_total, shown_lines=shown_lines,
                remaining_chars=remaining_chars, remaining_lines=remaining_lines, next_line=actual_end + 1,
            )
        return self._open_payload(
            handle=handle, start_line=start, end_line=actual_end, excerpt=excerpt, truncated=truncated,
            shown_chars=char_total, shown_lines=shown_lines, total_range_chars=total_range_chars,
            remaining_chars=remaining_chars if truncated else 0,
            remaining_lines=remaining_lines if truncated else 0,
        )

    def _char_excerpt(self, *, ref: str | None = None, path: str | None = None, start_char: int, end_char: int, view: str = "canonical") -> dict[str, Any]:
        """字符寻址：绕过 splitlines 直接按字符切片，供单行/大块内容分页。"""
        text, handle = self._resolve(ref=ref, path=path, view=view)
        total_chars = len(text)
        sc = max(1, min(int(start_char or 1), max(total_chars, 1)))
        ec = max(sc, int(end_char or sc))
        cap = CHAR_MODE_OPEN_CHAR_LIMIT
        body_cap = max(cap - _OPEN_NOTICE_RESERVE, cap // 2)
        requested = text[sc - 1 : ec]
        start_line = text.count("\n", 0, sc - 1) + 1
        if len(requested) > body_cap:
            shown_content = requested[:body_cap]
            shown_chars = len(shown_content)
            end_line = start_line + shown_content.count("\n")
            next_char = sc + shown_chars
            remaining_chars = max(total_chars - (sc - 1 + shown_chars), 0)
            notice = self._open_truncation_notice(
                mode="char", shown_chars=shown_chars, shown_lines=shown_content.count("\n") + 1,
                remaining_chars=remaining_chars, remaining_lines=0, next_char=next_char,
            )
            excerpt = shown_content.rstrip() + notice
            return self._open_payload(
                handle=handle, start_line=start_line, end_line=end_line, excerpt=excerpt, truncated=True,
                shown_chars=shown_chars, shown_lines=shown_content.count("\n") + 1,
                total_range_chars=len(requested), remaining_chars=remaining_chars, remaining_lines=0,
                start_char=sc, end_char=sc + shown_chars - 1,
            )
        shown_content = requested
        shown_chars = len(shown_content)
        end_line = start_line + shown_content.count("\n")
        return self._open_payload(
            handle=handle, start_line=start_line, end_line=end_line, excerpt=shown_content, truncated=False,
            shown_chars=shown_chars, shown_lines=shown_content.count("\n") + 1 if shown_chars else 0,
            total_range_chars=len(requested), remaining_chars=0, remaining_lines=0,
            start_char=sc, end_char=ec,
        )

    @staticmethod
    def _open_truncation_notice(*, mode: str, shown_chars: int, shown_lines: int, remaining_chars: int, remaining_lines: int, next_line: int | None = None, next_char: int | None = None) -> str:
        if mode == "single_line":
            return (
                "\n\n[内容已截断] 本次仅显示前 "
                f"{shown_chars} 字符（单行超长内容，行参数无效），剩余 {remaining_chars} 字符未显示。"
                f"请改用 start_char/end_char 按字符分页（如 start_char={next_char}）；"
                "若是 MB 级单行文件，建议用 exec 定向提取（jq/grep/python），逐段分页不现实。"
            )
        if mode == "char":
            return (
                "\n\n[内容已截断] 本次仅显示前 "
                f"{shown_chars} 字符 / {shown_lines} 行，剩余 {remaining_chars} 字符未显示。"
                f"继续查看：设置 start_char={next_char} 起继续按字符分页。"
            )
        return (
            "\n\n[内容已截断] 本次仅显示前 "
            f"{shown_chars} 字符 / {shown_lines} 行，剩余 {remaining_chars} 字符 / {remaining_lines} 行未显示。"
            f"继续查看：多行内容用 start_line={next_line}（或更小区间）；需精确字符定位用 start_char/end_char。"
        )

    @staticmethod
    def _binary_target_metadata(handle: ContentHandle) -> dict[str, Any]:
        """二进制/图片目标的展示元数据：磁盘真实体积 + 占位说明。

        excerpt 是占位串而非文件内容，这些字段必须**早出现**（外部化预览只取载荷头部），
        否则读端拿不到真实体积，只能按占位串统计猜文件状态——2026-09-17 的
        「22 字符占位被当成 34 字节空壳」误判即由此而来。文本目标不附加任何字段（保持精简契约）。
        """
        if not handle.content_display_replaced:
            return {}
        return {
            "binary": True,
            "content_display_replaced": True,
            "mime_type": handle.mime_type,
            "size_bytes": int(handle.size_bytes or 0),
            "notice": (
                "Binary file: excerpt is a placeholder, not file content. "
                "size_bytes is the real on-disk size; line_count/char_count describe the placeholder only."
            ),
        }

    @staticmethod
    def _open_payload(*, handle: ContentHandle, start_line: int, end_line: int, excerpt: str, truncated: bool, shown_chars: int, shown_lines: int, total_range_chars: int, remaining_chars: int, remaining_lines: int, start_char: int | None = None, end_char: int | None = None) -> dict[str, Any]:
        """精简 open/head/tail 结果：去掉嵌套 handle/预览/内部字段，保留顶层 ref 家族。

        顶层 ref 家族（ref/requested_ref/resolved_ref/wrapper_ref/wrapper_depth）被外部化
        溯源、落库索引、只读去重等多处消费，必须保留；source_kind 提到顶层供
        react_loop `_is_ephemeral_tool_result` 读取；line_count/char_count 供模型分页规划。
        元数据不计入内容字符上限（内联闸门只量 excerpt）。

        例外：二进制/图片目标额外携带 binary/size_bytes/mime_type/notice（见
        `_binary_target_metadata`）——此时 excerpt 是占位串，缺了这些字段就会被读成文件内容。
        """
        payload: dict[str, Any] = {
            "ok": True,
            "ref": handle.ref,
            "requested_ref": handle.requested_ref,
            "resolved_ref": handle.resolved_ref or handle.ref,
            "wrapper_ref": handle.wrapper_ref,
            "wrapper_depth": handle.wrapper_depth,
            "source_kind": handle.source_kind,
            "display_name": handle.display_name,
            **ContentNavigationService._binary_target_metadata(handle),
            "line_count": handle.line_count,
            "char_count": handle.char_count,
            "start_line": start_line,
            "end_line": end_line,
            "excerpt": excerpt,
            "truncated": truncated,
            "excerpt_shown_chars": shown_chars,
            "excerpt_total_chars": total_range_chars,
            "excerpt_remaining_chars": remaining_chars,
            "excerpt_remaining_lines": remaining_lines,
        }
        if start_char is not None:
            payload["start_char"] = start_char
        if end_char is not None:
            payload["end_char"] = end_char
        return payload

    def _enforce_read_size_limit(self, target: Path, *, size_bytes: int | None = None) -> None:
        """整读前钉住内存上界：超限给可行动出路，不静默截断后假装读全。

        守卫对任何区间都生效——读端没有流式路径，`start_line/end_line` 再窄也是整份
        读进内存后切片，所以"只读一小段"绕不过它。出路是 exec 定向提取。
        gzip artifact 用记录里的原始字节数判（磁盘上是压缩后的体积，判它会漏）。
        """
        if not target.exists():
            return
        size = int(size_bytes or 0) or self._path_file_size(target)
        if size > CONTENT_READ_SIZE_LIMIT_BYTES:
            raise ValueError(
                CONTENT_SIZE_LIMIT_HINT.format(
                    target=target, size_bytes=size, limit_bytes=CONTENT_READ_SIZE_LIMIT_BYTES,
                )
            )

    def _read_text_for_content_display(self, file_path: Path) -> tuple[str, str, bool]:
        """Read file text for content display without crashing on binary files.

        Images and other non-UTF-8 binaries return a short placeholder plus the
        guessed mime type instead of raising ``UnicodeDecodeError``. Normal text
        files are read unchanged and keep the historical ``text/plain`` mime.

        第三个返回值标记「展示文本是占位串，不是文件内容」——调用方据此把
        ``content_display_replaced`` 写进 handle，让体积/行数不再被误读成文件事实
        （2026-09-17 验收误判「34 字节空壳」即源于把占位串统计当成文件大小）。
        """
        mime_type = self._guess_path_mime_type(file_path)
        if self.is_image_mime_type(mime_type):
            return f"[图片文件：{file_path.name}]", mime_type, True
        try:
            return file_path.read_text(encoding="utf-8"), "text/plain", False
        except UnicodeDecodeError:
            return f"[二进制文件：{file_path.name}]", mime_type, True

    def _resolve(
        self,
        *,
        ref: str | None = None,
        path: str | None = None,
        view: str = "canonical",
        _requested_ref: str = "",
        _wrapper_ref: str = "",
        _wrapper_depth: int = 0,
        _visited_refs: tuple[str, ...] = (),
    ) -> tuple[str, ContentHandle]:
        target = self._resolve_target(
            ref=ref,
            path=path,
            view=view,
            _requested_ref=_requested_ref,
            _wrapper_ref=_wrapper_ref,
            _wrapper_depth=_wrapper_depth,
            _visited_refs=_visited_refs,
        )
        text, mime_type, display_replaced, file_size_bytes = self._load_target_text(target)
        handle = self._build_handle(
            ref=target.ref,
            artifact_id=target.artifact_id,
            uri=target.uri,
            source_kind=target.source_kind,
            display_name=target.display_name,
            mime_type=mime_type,
            origin_ref=target.origin_ref,
            invocation_text=target.invocation_text,
            text=text,
            file_size_bytes=file_size_bytes,
            content_display_replaced=display_replaced,
        )
        return text, self._apply_handle_refs(
            handle,
            requested_ref=target.requested_ref,
            resolved_ref=target.resolved_ref,
            wrapper_ref=target.wrapper_ref,
            wrapper_depth=target.wrapper_depth,
        )

    def _resolve_target(
        self,
        *,
        ref: str | None = None,
        path: str | None = None,
        view: str = "canonical",
        _requested_ref: str = "",
        _wrapper_ref: str = "",
        _wrapper_depth: int = 0,
        _visited_refs: tuple[str, ...] = (),
    ) -> ResolvedTarget:
        """定位目标，不读正文；canonical wrapper 只读小信封。"""
        resolved_view = self._normalize_view(view)
        if path:
            file_path = self._resolve_workspace_path(path)
            if not file_path.exists():
                raise FileNotFoundError(f"path not found: {path}")
            if not file_path.is_file():
                raise ValueError(DIRECTORY_PATH_ERROR_HINT.format(target=path))
            try:
                ref_path = str(file_path.relative_to(self._workspace)).replace("\\", "/")
            except ValueError:
                ref_path = str(file_path)
            target_ref = f"path:{ref_path}"
            return ResolvedTarget(
                ref=target_ref,
                artifact_id="",
                uri=str(file_path),
                source_kind="file_path",
                display_name=file_path.name,
                mime_type=self._guess_path_mime_type(file_path),
                origin_ref="",
                invocation_text="",
                requested_ref=_requested_ref or target_ref,
                resolved_ref=target_ref,
                wrapper_ref=str(_wrapper_ref or "").strip(),
                wrapper_depth=max(0, int(_wrapper_depth or 0)),
                file_size_bytes=self._path_file_size(file_path),
            )

        normalized_ref = self._normalize_ref(ref)
        if normalized_ref.startswith("path:"):
            file_path = self._resolve_ref_workspace_path(normalized_ref[5:])
            if not file_path.exists():
                raise FileNotFoundError(f"path not found: {normalized_ref[5:]}")
            if not file_path.is_file():
                raise ValueError(DIRECTORY_PATH_ERROR_HINT.format(target=normalized_ref[5:]))
            try:
                ref_path = str(file_path.relative_to(self._workspace)).replace("\\", "/")
            except ValueError:
                ref_path = str(file_path)
            target_ref = f"path:{ref_path}"
            return ResolvedTarget(
                ref=target_ref,
                artifact_id="",
                uri=str(file_path),
                source_kind="file_path",
                display_name=file_path.name,
                mime_type=self._guess_path_mime_type(file_path),
                origin_ref="",
                invocation_text="",
                requested_ref=_requested_ref or normalized_ref,
                resolved_ref=target_ref,
                wrapper_ref=str(_wrapper_ref or "").strip(),
                wrapper_depth=max(0, int(_wrapper_depth or 0)),
                file_size_bytes=self._path_file_size(file_path),
            )
        if not normalized_ref.startswith("artifact:"):
            raise ValueError(
                f"unsupported content ref: {normalized_ref or '<empty>'}. "
                "Artifact content must be opened via an artifact: ref passed as `ref`; "
                "filesystem paths must be passed via the `path` parameter instead."
            )
        if normalized_ref in _visited_refs:
            raise ValueError("content ref cycle detected")
        if _wrapper_depth > _MAX_WRAPPER_DEPTH:
            raise ValueError(f"content ref wrapper depth exceeded: {_MAX_WRAPPER_DEPTH}")
        artifact_id = _artifact_id_from_ref(normalized_ref)
        artifact = self._lookup_artifact(artifact_id)
        if artifact is None:
            bare_id = normalized_ref.split(":", 1)[1]
            if bare_id != artifact_id:
                artifact = self._lookup_artifact(bare_id)
            if artifact is not None:
                artifact_id = bare_id
        if artifact is None or not getattr(artifact, "path", None):
            raise FileNotFoundError(_artifact_not_found_message(artifact_id))
        artifact_path = Path(str(artifact.path))
        is_gzip = (
            artifact_path.suffix == ".gz"
            or str(getattr(artifact, "content_encoding", "") or "").strip().lower() == "gzip"
        )
        requested_ref = _requested_ref or normalized_ref
        target = ResolvedTarget(
            ref=normalized_ref,
            artifact_id=artifact_id,
            uri=str(artifact_path),
            source_kind=str(getattr(artifact, "kind", "") or "artifact"),
            display_name=str(getattr(artifact, "title", "") or artifact_path.name),
            mime_type=str(getattr(artifact, "mime_type", "") or "text/plain"),
            origin_ref="",
            invocation_text="",
            requested_ref=requested_ref,
            resolved_ref=normalized_ref,
            wrapper_ref=str(_wrapper_ref or "").strip(),
            wrapper_depth=max(0, int(_wrapper_depth or 0)),
            is_gzip=is_gzip,
            artifact=artifact,
            record_size_bytes=int(getattr(artifact, "size_bytes", 0) or 0),
        )
        if resolved_view == "canonical":
            next_ref = self._wrapper_ref_for_target(target)
            if next_ref:
                if next_ref == normalized_ref:
                    raise ValueError("content ref cycle detected")
                return self._resolve_target(
                    ref=next_ref,
                    view=resolved_view,
                    _requested_ref=requested_ref,
                    _wrapper_ref=_wrapper_ref or normalized_ref,
                    _wrapper_depth=_wrapper_depth + 1,
                    _visited_refs=(*_visited_refs, normalized_ref),
                )
        return target

    def _wrapper_ref_for_target(self, target: ResolvedTarget) -> str:
        """canonical 视图下探测目标正文是否是外置信封；只读有界窗口。"""
        path = Path(target.uri)
        if target.is_gzip:
            # gzip 必须解压才能判断；守卫与整读口径一致（按记录里的原始字节数）。
            self._enforce_read_size_limit(path, size_bytes=int(target.record_size_bytes or 0))
            from main.storage.artifact_store import read_artifact_text

            text = read_artifact_text(target.artifact)
            target.preloaded_text = text
            return self._next_wrapper_ref_from_value(text)
        if not path.exists() or not path.is_file():
            return ""
        try:
            size = path.stat().st_size
            with path.open("rb") as raw_handle:
                peek = raw_handle.read(min(int(size), _WRAPPER_PEEK_BYTES)).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return ""
        return self._next_wrapper_ref_from_value(peek)

    def _load_target_text(self, target: ResolvedTarget) -> tuple[str, str, bool, int | None]:
        """整读口径的正文加载：(text, mime_type, display_replaced, file_size_bytes)。"""
        if target.preloaded_text is not None:
            return target.preloaded_text, target.mime_type, False, None
        path = Path(target.uri)
        if target.source_kind == "file_path":
            self._enforce_read_size_limit(path)
            text, mime_type, display_replaced = self._read_text_for_content_display(path)
            return text, mime_type, display_replaced, self._path_file_size(path)
        self._enforce_read_size_limit(path, size_bytes=int(target.record_size_bytes or 0))
        # 磁盘治理（P0）：gzip artifact 必须解压读取，否则会显示为 "[二进制文件]"；
        # 延迟导入避免 g3ku↔main 模块级循环。plain 路径保持原行为（含二进制占位符）。
        if target.is_gzip:
            from main.storage.artifact_store import read_artifact_text

            return read_artifact_text(target.artifact), target.mime_type, False, None
        if path.exists():
            text, _artifact_mime, display_replaced = self._read_text_for_content_display(path)
        else:
            text, display_replaced = "", False
        # 文本产物沿用「内容字节数」语义；只有展示被占位串替换（plain 存二进制）时才改用磁盘真实大小。
        file_size_bytes = self._path_file_size(path) if display_replaced else None
        return text, target.mime_type, display_replaced, file_size_bytes

    def _normalize_ref(self, ref: str | None) -> str:
        envelope = parse_content_envelope(ref)
        if envelope is not None:
            return str(envelope.ref or "")
        return str(ref or "").strip()

    @staticmethod
    def _normalize_view(view: str | None) -> str:
        normalized = str(view or "canonical").strip().lower()
        return normalized if normalized in {"canonical", "raw"} else "canonical"

    @staticmethod
    def _canonical_ref_from_value(value: Any) -> str:
        envelope = parse_content_envelope(value)
        if envelope is None:
            return ""
        return str(envelope.resolved_ref or getattr(envelope.handle, "resolved_ref", "") or envelope.ref or "").strip()

    @staticmethod
    def _next_wrapper_ref_from_value(value: Any) -> str:
        envelope = parse_content_envelope(value)
        if envelope is None:
            return ""
        return str(envelope.ref or getattr(envelope.handle, "ref", "") or "").strip()

    @classmethod
    def _resolved_ref_and_depth_from_value(cls, value: Any) -> tuple[str, int]:
        envelope = parse_content_envelope(value)
        if envelope is None:
            return _structured_resolved_ref_and_depth(value)
        resolved_ref = cls._canonical_ref_from_value(envelope)
        handle = envelope.handle
        if handle is not None:
            return resolved_ref, max(0, int(handle.wrapper_depth or 0))
        immediate_ref = str(envelope.ref or "").strip()
        nested_depth = 1 if resolved_ref and immediate_ref and resolved_ref != immediate_ref else 0
        return resolved_ref, nested_depth

    @staticmethod
    def _apply_handle_refs(
        handle: ContentHandle,
        *,
        requested_ref: str,
        resolved_ref: str,
        wrapper_ref: str,
        wrapper_depth: int,
    ) -> ContentHandle:
        handle.requested_ref = str(requested_ref or handle.ref or "").strip()
        handle.resolved_ref = str(resolved_ref or handle.ref or "").strip()
        handle.wrapper_ref = str(wrapper_ref or "").strip()
        handle.wrapper_depth = max(0, int(wrapper_depth or 0))
        return handle

    def _lookup_artifact(self, artifact_id: str) -> Any | None:
        lookup = self._artifact_lookup
        if lookup is None and self._artifact_store is not None and hasattr(self._artifact_store, "get_artifact"):
            lookup = self._artifact_store.get_artifact
        if lookup is None:
            return None
        if callable(lookup):
            return lookup(artifact_id)
        if hasattr(lookup, "get_artifact"):
            return lookup.get_artifact(artifact_id)
        return None

    def _persist_text(
        self,
        text: str,
        *,
        runtime: dict[str, Any] | None,
        display_name: str,
        source_kind: str,
        mime_type: str,
        origin_ref: str,
        invocation_text: str,
    ) -> ContentHandle:
        artifact = None
        if self._artifact_store is not None:
            create_singleton = getattr(self._artifact_store, "create_or_replace_singleton_text_artifact", None)
            # node_input 每回合都被 update_node_input 重写，必须单例：否则一个节点一晚上攒下
            # 上千份正文副本，DB 行数与磁盘文件都按回合数线性增长。
            singleton_kinds = {"task_runtime_messages", "task_execution_trace", "node_input", "node_output_entries"}
            if source_kind in singleton_kinds and callable(create_singleton):
                artifact = create_singleton(
                    task_id=_runtime_task_id(runtime),
                    node_id=_runtime_node_id(runtime),
                    kind=source_kind,
                    title=display_name,
                    content=text,
                    extension=".txt",
                    mime_type=mime_type,
                )
            elif hasattr(self._artifact_store, "create_text_artifact"):
                artifact = self._artifact_store.create_text_artifact(
                    task_id=_runtime_task_id(runtime),
                    node_id=_runtime_node_id(runtime),
                    kind=source_kind,
                    title=display_name,
                    content=text,
                    extension=".txt",
                    mime_type=mime_type,
                )
        ref = artifact_ref_from_id(getattr(artifact, "artifact_id", "")) if artifact is not None else ""
        uri = str(getattr(artifact, "path", "") or "")
        artifact_id = str(getattr(artifact, "artifact_id", "") or "")
        return self._build_handle(
            ref=ref,
            artifact_id=artifact_id,
            uri=uri,
            source_kind=source_kind,
            display_name=display_name,
            mime_type=mime_type,
            origin_ref=(origin_ref if origin_ref != ref else ""),
            invocation_text=invocation_text,
            text=text,
        )

    def _resolve_workspace_path(self, path: str, temp_root: Path | None = None) -> Path:
        raw = str(path or "").strip()
        if raw.startswith("artifact:"):
            raise ValueError(f"content ref must be passed via ref, not path: {path}")
        candidate = resolve_model_path(
            raw,
            workspace=self._workspace,
            temp_root=temp_root,
            data_root=model_data_root(),
        )
        resolved = candidate.resolve()
        roots = self._allowed_roots or current_read_roots()
        if roots:
            return enforce_roots(resolved, roots, label="path")
        if self._allowed_dir is not None:
            try:
                resolved.relative_to(self._allowed_dir)
            except ValueError as exc:
                if self._allowed_dir == self._workspace:
                    raise PermissionError(f"path outside workspace: {path}") from exc
                raise PermissionError(f"path outside allowed directory: {path}") from exc
        return resolved

    def _resolve_ref_workspace_path(self, path: str) -> Path:
        raw = str(path or "").strip()
        if raw.startswith("artifact:"):
            raise ValueError(f"content ref must be passed via ref, not path: {path}")
        candidate = Path(raw).expanduser()
        resolved = (self._workspace / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
        roots = self._allowed_roots or current_read_roots()
        if roots:
            return enforce_roots(resolved, roots, label="path")
        if self._allowed_dir is not None:
            try:
                resolved.relative_to(self._allowed_dir)
            except ValueError as exc:
                if self._allowed_dir == self._workspace:
                    raise PermissionError(f"path outside workspace: {path}") from exc
                raise PermissionError(f"path outside allowed directory: {path}") from exc
        return resolved

    def _canonical_summary_for_handle(self, handle: ContentHandle) -> str:
        resolved_ref = str(getattr(handle, "resolved_ref", "") or "").strip()
        current_ref = str(getattr(handle, "ref", "") or "").strip()
        if not resolved_ref or resolved_ref == current_ref:
            return ""
        try:
            payload = self.describe(ref=resolved_ref, view="canonical")
        except Exception:
            return ""
        return _compact_summary_text(str((payload or {}).get("summary") or "").strip())

    @staticmethod
    def _build_handle(
        *,
        ref: str,
        artifact_id: str,
        uri: str,
        source_kind: str,
        display_name: str,
        mime_type: str,
        origin_ref: str,
        invocation_text: str,
        text: str,
        file_size_bytes: int | None = None,
        content_display_replaced: bool = False,
        line_count: int | None = None,
        char_count: int | None = None,
    ) -> ContentHandle:
        encoded = text.encode("utf-8")
        return ContentHandle(
            ref=ref,
            artifact_id=artifact_id,
            uri=uri,
            source_kind=source_kind,
            display_name=display_name,
            mime_type=mime_type,
            origin_ref=origin_ref,
            # 文件路径目标以磁盘真实字节数为准（file_size_bytes）；文本产物回落到文本编码长度。
            # 二进制文件的 text 是占位串，绝不能拿它的长度当体积。
            size_bytes=int(file_size_bytes) if file_size_bytes else len(encoded),
            line_count=_line_count(text) if line_count is None else max(0, int(line_count)),
            char_count=len(text) if char_count is None else max(0, int(char_count)),
            content_display_replaced=bool(content_display_replaced),
            head_preview=_preview_text(text, lines=_HEAD_PREVIEW_LINES),
            tail_preview=_tail_preview_text(text, lines=_TAIL_PREVIEW_LINES),
            invocation_text=invocation_text,
        )
