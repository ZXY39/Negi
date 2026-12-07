"""图片跨轮保留的台账与退休策略。

durable 历史仍是纯文本投影；像素由本模块在装配期按台账确定性重展开，注入到
一个**固定位置**的附录消息里。台账只前进：退过的图不自动复活，模型显式
`content_open` 是新 occurrence。退休四类触发（硬上限 / token 软预算 / 本地失效 /
压缩边界）汇入 `retire` 一个入口，批量退到目标以下，避免每来一张图重写一次前缀。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from g3ku.runtime import image_admission

RETAINED_IMAGES_MARKER = "_negi_retained_images"

CARRIER_TEXT = (
    "以下图片已附带在本次请求中，并在后续请求中持续保留，直到按上下文预算退休。"
    "请把后续任务需要的视觉细节（内容、位置、颜色、编号、尺寸关系）写进可见回复，不要只放在思考里。"
    "多张图片按附带顺序与各自路径对应，不要跨图混用结论。"
    "需要更细的像素内容时可再次 content_open 同一路径。"
)

DUPLICATE_OPEN_TEXT = (
    "这张图你之前打开过、仍保留在上下文里；本次重开把它的像素重新贴到这一跳请求的末尾，"
    "现在就在这条消息后面，可以直接看。若某一跳仍读不到，就在那跳之前再 content_open 一次同一路径。"
)

RETIRED_PLACEHOLDER_TEMPLATE = (
    "[图片已退休] {path} —— 原因：{reason}。"
    "不要凭记忆断言其内容；需要查看请用 content_open 打开该路径，或请用户重新提供。"
)

DEFAULT_MAX_COUNT = 20
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_TOKEN_RATIO = 0.05
DEFAULT_TARGET_RATIO = 0.025


@dataclass(frozen=True)
class RetireDecision:
    entry: dict[str, Any]
    reason: str


def _key(entry: dict[str, Any]) -> str:
    digest = str(entry.get("sha256") or "").strip().lower()
    if digest:
        return f"sha:{digest}"
    return "path:" + os.path.normcase(str(entry.get("path") or "").strip())


def _keys(entry: dict[str, Any]) -> set[str]:
    """一条台账条目可被哪些键命中。

    `retire` 会把准入算出的 sha256 回填进条目，之后 `_key` 就从 path 键翻成 sha 键；
    而 content_open 来的 occurrence 永远不带 sha。两者对不上，重开就永远匹配不到
    存量条目——重开因此不是"去重"而是又登记一条，`duplicates` 恒空。
    """
    keys: set[str] = set()
    digest = str(entry.get("sha256") or "").strip().lower()
    if digest:
        keys.add(f"sha:{digest}")
    path = os.path.normcase(str(entry.get("path") or "").strip())
    if path:
        keys.add(f"path:{path}")
    return keys


def normalize_ledger(raw: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in list(raw or []):
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        entry = {
            "path": path,
            "display_name": str(item.get("display_name") or "").strip() or os.path.basename(path),
            "mime_type": str(item.get("mime_type") or "").strip(),
            "sha256": str(item.get("sha256") or "").strip().lower(),
            "source": str(item.get("source") or "content_open").strip(),
            "added_turn": str(item.get("added_turn") or "").strip(),
            "retired_reason": str(item.get("retired_reason") or "").strip(),
        }
        key = _key(entry)
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    return entries


def record_occurrences(
    ledger: list[dict[str, Any]],
    occurrences: list[dict[str, Any]],
    *,
    turn_id: str,
    source: str,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """登记新图；返回 (新台账, 新增数, 已存在而被去重的条目)。"""
    entries = normalize_ledger(ledger)
    index: dict[str, dict[str, Any]] = {}
    for entry in entries:
        for key in _keys(entry):
            index.setdefault(key, entry)
    added = 0
    duplicates: list[dict[str, Any]] = []
    for raw in list(occurrences or []):
        if not isinstance(raw, dict):
            continue
        path = str(raw.get("path") or "").strip()
        if not path:
            continue
        candidate = {
            "path": path,
            "display_name": str(raw.get("display_name") or "").strip() or os.path.basename(path),
            "mime_type": str(raw.get("mime_type") or "").strip(),
            "sha256": str(raw.get("sha256") or "").strip().lower(),
            "source": source,
            "added_turn": str(turn_id or "").strip(),
            "retired_reason": "",
        }
        candidate_keys = _keys(candidate)
        existing = next((index[key] for key in candidate_keys if key in index), None)
        if existing is not None:
            existing_digest = str(existing.get("sha256") or "").strip().lower()
            candidate_digest = str(candidate.get("sha256") or "").strip().lower()
            # 候选没带 sha（content_open 永远不带）就按同一路径认作重开；带了且与存量
            # 不同才是"同一个路径换了内容"，那种情况要换一条新记录。
            same_content = not candidate_digest or candidate_digest == existing_digest
            if same_content and not existing.get("retired_reason"):
                duplicates.append(existing)
                continue
            # 退过的图被显式重开 = 新 occurrence：原地复活会破坏只前进语义，
            # 因此替换为一条新记录（位置仍在附录末尾）。
            entries = [item for item in entries if not (_keys(item) & candidate_keys)]
        entries.append(candidate)
        for key in candidate_keys:
            index[key] = candidate
        added += 1
    return entries, added, duplicates


def _image_tokens(entry: dict[str, Any], width: int, height: int) -> int:
    from main.runtime.send_token_preflight import _estimate_openai_default_image_tokens

    return int(
        _estimate_openai_default_image_tokens(width=width or None, height=height or None, detail=None)
    )


def retire(
    ledger: list[dict[str, Any]],
    *,
    current_turn: str = "",
    context_window_tokens: int = 0,
    max_count: int = DEFAULT_MAX_COUNT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    token_ratio: float = DEFAULT_TOKEN_RATIO,
    target_ratio: float = DEFAULT_TARGET_RATIO,
    compaction: bool = False,
    admit: Callable[..., Any] | None = None,
) -> tuple[list[dict[str, Any]], list[RetireDecision]]:
    """四类触发汇入一个入口；只前进、批量、先工具图后用户图。"""
    entries = normalize_ledger(ledger)
    admit_fn = admit or image_admission.admit_image
    decisions: list[RetireDecision] = []

    def _mark(entry: dict[str, Any], reason: str) -> None:
        entry["retired_reason"] = reason
        decisions.append(RetireDecision(entry=dict(entry), reason=reason))

    if compaction:
        for entry in entries:
            if not entry["retired_reason"]:
                _mark(entry, "compaction")
        return entries, decisions

    for entry in entries:
        if entry["retired_reason"]:
            continue
        result = admit_fn(
            entry["path"],
            display_name=entry["display_name"],
            mime_type=entry["mime_type"],
            expected_sha256=entry["sha256"],
        )
        if not result.ok:
            _mark(entry, result.reason_code or "invalid")
            continue
        entry["sha256"] = result.sha256 or entry["sha256"]
        entry["width"] = int(result.width or 0)
        entry["height"] = int(result.height or 0)
        entry["size_bytes"] = int(result.size_bytes or 0)

    live = [entry for entry in entries if not entry["retired_reason"]]

    def _is_user(entry: dict[str, Any]) -> bool:
        return str(entry.get("source") or "") == "upload"

    def _fifo_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(items, key=lambda entry: (_is_user(entry), entries.index(entry)))

    def _over_hard(items: list[dict[str, Any]]) -> bool:
        if len(items) > max_count:
            return True
        return sum(int(entry.get("size_bytes") or 0) for entry in items) > max_bytes

    guard = 0
    while live and _over_hard(live) and guard < len(entries) + 1:
        guard += 1
        victim = _fifo_order(live)[0]
        _mark(victim, "hard_limit")
        live = [entry for entry in live if not entry["retired_reason"]]

    if context_window_tokens > 0 and token_ratio > 0:
        trigger = int(context_window_tokens * token_ratio)
        target = int(context_window_tokens * max(0.0, target_ratio))

        def _tokens(items: list[dict[str, Any]]) -> int:
            return sum(
                _image_tokens(entry, int(entry.get("width") or 0), int(entry.get("height") or 0))
                for entry in items
            )

        if _tokens(live) > trigger:
            candidates = [entry for entry in _fifo_order(live) if entry.get("added_turn") != current_turn]
            for victim in candidates:
                if _tokens(live) <= target:
                    break
                _mark(victim, "budget")
                live = [entry for entry in live if not entry["retired_reason"]]

    return entries, decisions


def build_appendix_blocks(
    ledger: list[dict[str, Any]],
    *,
    admit: Callable[..., Any] | None = None,
    include_retired_placeholders: bool = True,
) -> list[dict[str, Any]]:
    """附录内容：载体文案 + 每张活图（句柄文本 + 图块）+ 退休占位。

    活图一律排在退休占位之前：占位文案本身在教模型"图不在你眼里、去重开"，
    堆在活图前面会把刚打开的图埋进几十条噪声里。
    """
    admit_fn = admit or image_admission.admit_image
    entries = normalize_ledger(ledger)
    blocks: list[dict[str, Any]] = [{"type": "text", "text": CARRIER_TEXT}]
    retired_blocks: list[dict[str, Any]] = []
    live_count = 0
    for entry in entries:
        path = entry["path"]
        if entry["retired_reason"]:
            if include_retired_placeholders:
                reason = image_admission.REASON_TEXTS.get(
                    entry["retired_reason"],
                    {
                        "budget": "按上下文图像预算退休",
                        "hard_limit": "按请求级硬上限退休",
                        "compaction": "上下文压缩后退休",
                    }.get(entry["retired_reason"], entry["retired_reason"]),
                )
                retired_blocks.append(
                    {
                        "type": "text",
                        "text": RETIRED_PLACEHOLDER_TEMPLATE.format(path=path, reason=reason),
                    }
                )
            continue
        result = admit_fn(
            path,
            display_name=entry["display_name"],
            mime_type=entry["mime_type"],
            expected_sha256=entry["sha256"],
        )
        if not result.ok:
            from g3ku.runtime.image_capability import build_image_invalid_text

            blocks.append(
                {
                    "type": "text",
                    "text": build_image_invalid_text(path=path, reason_text=result.reason_text),
                }
            )
            continue
        live_count += 1
        handle = f"- image: {entry['display_name']} (local path: {path})"
        if result.scaled:
            handle += f" [已缩放到 {result.width}×{result.height}]"
        blocks.append({"type": "text", "text": handle})
        blocks.append(
            {
                "type": "image_url",
                "image_url": {"url": image_admission.image_data_url(result)},
            }
        )
    blocks.extend(retired_blocks)
    return blocks if live_count or include_retired_placeholders else blocks


def appendix_message(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "role": "user",
        "content": list(blocks),
        "metadata": {RETAINED_IMAGES_MARKER: True},
    }


def is_appendix_message(message: Any) -> bool:
    if not isinstance(message, dict):
        return False
    metadata = message.get("metadata")
    if isinstance(metadata, dict) and bool(metadata.get(RETAINED_IMAGES_MARKER)):
        return True
    # provider 线上形状与基线不带 metadata：按载体文案首块识别，保证 durable 投影
    # 与 artifact 回灌两条路都能把附录剔掉（否则下一轮会与重展开的附录重复）。
    content = message.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and str(block.get("type") or "") == "text":
                return str(block.get("text") or "").startswith(CARRIER_TEXT)
    return False


def inject_appendix(
    messages: list[dict[str, Any]],
    blocks: list[dict[str, Any]],
    *,
    anchor: int | None,
) -> tuple[list[dict[str, Any]], int]:
    """把附录放在固定锚点；已有附录就地替换，保持前缀字节稳定。"""
    records = [dict(item) for item in list(messages or []) if isinstance(item, dict)]
    if not blocks:
        kept = [item for item in records if not is_appendix_message(item)]
        # 没有附录就没有锚点：返回 0 会让下一轮把附录插到 system 之前。
        return kept, None
    for index, item in enumerate(records):
        if is_appendix_message(item):
            records[index] = appendix_message(blocks)
            return records, index
    # 默认插在末条之前：动态契约尾块必须仍是最后一条；首位 system 不可被挤开。
    position = max(0, len(records) - 1) if anchor is None else max(0, min(int(anchor), len(records)))
    if records and str(records[0].get("role") or "").strip().lower() == "system":
        position = max(1, position)
    records.insert(position, appendix_message(blocks))
    return records, position


__all__ = [
    "CARRIER_TEXT",
    "DUPLICATE_OPEN_TEXT",
    "DEFAULT_MAX_COUNT",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TOKEN_RATIO",
    "DEFAULT_TARGET_RATIO",
    "RETAINED_IMAGES_MARKER",
    "RETIRED_PLACEHOLDER_TEMPLATE",
    "RetireDecision",
    "appendix_message",
    "build_appendix_blocks",
    "inject_appendix",
    "is_appendix_message",
    "normalize_ledger",
    "record_occurrences",
    "retire",
]
