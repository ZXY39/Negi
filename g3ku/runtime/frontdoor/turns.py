from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from g3ku.runtime.frontdoor.tool_fields import tool_arguments_path, tool_display_purpose
from g3ku.runtime.tool_impulse import CONTRACT_DELIVERY_FIELD

FRONTDOOR_TURNS_MAX = 200

# 还开着（没有拿到终态帧）的状态。`background`/`background_running` 不在此列：
# 它们是交棒给后台作业后的正常在途态，终态由作业自己回写。
TOOL_OPEN_STATUSES = ("running", "queued")
# 兜底落终态时写进 `finish_reason` 的取值。留它不是为了好看：排查「哪类工具不回写」
# 时，这一格就是唯一能把兜底行与真实终态区分开的证据。
TOOL_INTERRUPTED_FINISH_REASON = "no_terminal_frame"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def _normalized_tool(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    tool_call_id = str(raw.get("tool_call_id") or "").strip()
    tool_name = str(raw.get("tool_name") or "").strip()
    if not tool_call_id and not tool_name:
        return None
    return {
        "tool_call_id": tool_call_id,
        "tool_name": tool_name or "tool",
        "status": str(raw.get("status") or "").strip(),
        "arguments_text": str(raw.get("arguments_text") or ""),
        "arguments_ref": str(raw.get("arguments_ref") or ""),
        "output_text": str(raw.get("output_text") or ""),
        "output_ref": str(raw.get("output_ref") or ""),
        "started_at": str(raw.get("started_at") or ""),
        "finished_at": str(raw.get("finished_at") or ""),
        "finish_reason": str(raw.get("finish_reason") or ""),
        "elapsed_seconds": (
            float(raw.get("elapsed_seconds"))
            if isinstance(raw.get("elapsed_seconds"), (int, float))
            else None
        ),
        **(
            {CONTRACT_DELIVERY_FIELD: str(raw.get(CONTRACT_DELIVERY_FIELD) or "").strip()}
            if str(raw.get(CONTRACT_DELIVERY_FIELD) or "").strip()
            else {}
        ),
        # chip 标题的两格取数来源（见 `frontdoor/tool_fields.py`）。只在非空时带：旧数据
        # 没这两个键，前端会退回解析 `arguments_text`。
        **({"arguments_path": str(raw.get("arguments_path") or "").strip()} if str(raw.get("arguments_path") or "").strip() else {}),
        **({"tool_purpose": str(raw.get("tool_purpose") or "").strip()} if str(raw.get("tool_purpose") or "").strip() else {}),
    }


def normalize_frontdoor_turns(raw: Any) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for item in list(raw or []):
        if not isinstance(item, dict):
            continue
        seq = int(item.get("seq") or 0)
        if seq <= 0:
            continue
        tools = [
            tool
            for tool in (_normalized_tool(candidate) for candidate in list(item.get("tools") or []))
            if tool is not None
        ]
        turns.append(
            {
                "seq": seq,
                "turn_id": str(item.get("turn_id") or "").strip(),
                "text": str(item.get("text") or ""),
                "text_ref": str(item.get("text_ref") or ""),
                "created_at": str(item.get("created_at") or ""),
                "status": str(item.get("status") or ""),
                "tools": tools,
            }
        )
    turns.sort(key=lambda turn: int(turn.get("seq") or 0))
    return turns[-FRONTDOOR_TURNS_MAX:]


def coerce_turn_seq(value: Any) -> int:
    """把帧上的轮号收成「合法就是正整数，否则 0」。

    三处必须同一判据：发帧侧（`_ceo_support.tool_start`）、两条序列化（web 的
    `ceo.agent.tool` 与心跳那条）。0 表示「这一帧没有轮号」——前端据此退回单条带，
    所以 0 / 负数 / 字符串 / 布尔都不能当号带出去。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if value > 0 else 0


def next_frontdoor_turn_seq(turns: Any) -> int:
    """下一轮的账本序号：`max(已有 seq, default=0) + 1`（空账本从 1 起）。

    工具阶段发帧时要带轮号，落账那一跳才写台账：两边必须是同一条口径，否则前端按
    帧上的号分好的条带，会在账本接手时对不上行。裁剪到 200 条不影响它——留着的一定是
    最新的那几条，最大 seq 仍在。
    """
    normalized = normalize_frontdoor_turns(turns)
    return max((int(turn.get("seq") or 0) for turn in normalized), default=0) + 1


def append_frontdoor_turn(
    turns: Any,
    *,
    turn_id: str,
    text: str,
    text_ref: str = "",
    tools: list[dict[str, Any]] | None = None,
    created_at: str = "",
) -> list[dict[str, Any]]:
    normalized = normalize_frontdoor_turns(turns)
    # 台账里的跳正文也会被拼进出站回复（表情轮那段前缀），所以同一条定稿规则要在这里
    # 再走一次：留在台账里的随机标记等于在投递侧再掷一次骰子。
    from g3ku.stickers import settle_reply_sticker_markers

    text = settle_reply_sticker_markers(str(text or ""))
    tool_payload = [
        tool for tool in (_normalized_tool(candidate) for candidate in list(tools or [])) if tool is not None
    ]
    tool_ids = {str(tool.get("tool_call_id") or "").strip() for tool in tool_payload if tool.get("tool_call_id")}
    for index, existing in enumerate(normalized):
        if (
            tool_ids
            and str(existing.get("turn_id") or "").strip() == str(turn_id or "").strip()
            and tool_ids
            == {str(tool.get("tool_call_id") or "").strip() for tool in list(existing.get("tools") or []) if tool.get("tool_call_id")}
        ):
            normalized[index] = {
                **existing,
                "text": str(text or existing.get("text") or ""),
                "text_ref": str(text_ref or existing.get("text_ref") or ""),
                "tools": tool_payload,
            }
            return normalize_frontdoor_turns(normalized)
    seq = next_frontdoor_turn_seq(normalized)
    normalized.append(
        {
            "seq": seq,
            "turn_id": str(turn_id or "").strip(),
            "text": str(text or ""),
            "text_ref": str(text_ref or ""),
            "created_at": str(created_at or _now_iso()),
            "status": "completed",
            "tools": tool_payload,
        }
    )
    return normalize_frontdoor_turns(normalized)


def _derived_elapsed_seconds(started_at: str, finished_at: str) -> float | None:
    if not started_at or not finished_at:
        return None
    try:
        delta = datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)
    except ValueError:
        return None
    return max(0.0, delta.total_seconds())


def _arguments_mapping(arguments: Any) -> dict[str, Any]:
    """入参可能是 dict（标准路），也可能是被序列化过的 JSON 字符串（回放/摘要档）。

    取不回来就返回空 dict：标题退回泛称，而不是让整条落账失败。
    """
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        text = arguments.strip()
        if text[:1] in {"{", "["}:
            try:
                parsed = json.loads(text)
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}
    return {}


def build_frontdoor_turn_tools(
    tool_call_payloads: Any,
    tool_results: Any,
) -> list[dict[str, Any]]:
    results = list(tool_results or [])
    tools: list[dict[str, Any]] = []
    for index, payload in enumerate(list(tool_call_payloads or [])):
        if not isinstance(payload, dict):
            continue
        result = dict(results[index]) if index < len(results) and isinstance(results[index], dict) else {}
        arguments = payload.get("arguments")
        if isinstance(arguments, (dict, list)):
            arguments_text = json.dumps(arguments, ensure_ascii=False, indent=2)
        else:
            arguments_text = str(arguments or "")
        tool_name = str(payload.get("name") or payload.get("tool_name") or "tool").strip() or "tool"
        # 标题数据从入参现算，不让它依赖「`arguments_text` 必须是完整 JSON」：任何一层
        # 把入参投影/截断掉，标题也不会跟着退成泛称。
        arguments_object = _arguments_mapping(arguments)
        arguments_path = tool_arguments_path(arguments_object)
        tool_purpose = tool_display_purpose(tool_name, arguments_object)
        # 咽喉点兜底：任何车道漏带计时都给"落账时刻"锚点——前端的头部秒数会回退到
        # "本轮最早工具开始时间"，空串会让整轮退成 `--`。已收尾的行没有终点时用
        # 起点补零宽（不然前端"耗时"徽章会拿 now-started 无限增长）；后台工具
        # （还没 finished_at）保持 open-ended，不给假终点。
        status = str(result.get("status") or "success").strip() or "success"
        open_ended = status in {"background", "background_running", "running"}
        started_at = str(result.get("started_at") or "") or _now_iso()
        finished_at = str(result.get("finished_at") or "")
        if not finished_at and not open_ended:
            finished_at = started_at
        elapsed_seconds = _derived_elapsed_seconds(started_at, finished_at)
        tools.append(
            {
                "tool_call_id": str(payload.get("id") or payload.get("tool_call_id") or "").strip(),
                "tool_name": tool_name,
                "status": str(result.get("status") or "success").strip() or "success",
                "arguments_text": arguments_text,
                "arguments_ref": "",
                "output_text": str(result.get("result_text") or ""),
                "output_ref": str(result.get("output_ref") or ""),
                "started_at": started_at,
                "finished_at": finished_at,
                "elapsed_seconds": elapsed_seconds,
                # 直接调用交付的标记要跟着进账本：会话轨道按它把这一行画成「已加载工具 X」，
                # 少了它刷新后就只有工具名，读起来像目标工具真的跑了一次。
                **(
                    {CONTRACT_DELIVERY_FIELD: str(result.get(CONTRACT_DELIVERY_FIELD) or "").strip()}
                    if str(result.get(CONTRACT_DELIVERY_FIELD) or "").strip()
                    else {}
                ),
                # 标题数据（扩展名 / exec 的一句动机）随行落账：账本 chip 与实时条带
                # 共用同一份取数，刷新或切回会话后标题不退回泛称。
                **({"arguments_path": arguments_path} if arguments_path else {}),
                **({"tool_purpose": tool_purpose} if tool_purpose else {}),
            }
        )
    return tools


def frontdoor_turns_for_turn(turns: Any, turn_id: str) -> list[dict[str, Any]]:
    normalized_turn_id = str(turn_id or "").strip()
    if not normalized_turn_id:
        return []
    return [
        turn
        for turn in normalize_frontdoor_turns(turns)
        if str(turn.get("turn_id") or "").strip() == normalized_turn_id
    ]


def find_frontdoor_turn_tool(turns: Any, tool_call_id: str) -> dict[str, Any] | None:
    normalized_call_id = str(tool_call_id or "").strip()
    if not normalized_call_id:
        return None
    for turn in normalize_frontdoor_turns(turns):
        for tool in list(turn.get("tools") or []):
            if str(tool.get("tool_call_id") or "").strip() == normalized_call_id:
                return dict(tool)
    return None


def interrupt_open_tools(
    tools: Any,
    *,
    finished_at: str = "",
    reason: str = TOOL_INTERRUPTED_FINISH_REASON,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把仍停在 `running`/`queued` 的工具落成 `interrupted`，其余行原样保留。

    收尾兜底只做一件事：不给任何一行留下"永远在跑"。返回的第二项是被兜底的那些行，
    供调用侧打日志定位「哪类工具不回写终态」（实盘是网络/外部安装类）。
    """
    normalized: list[dict[str, Any]] = []
    settled: list[dict[str, Any]] = []
    target_finished_at = str(finished_at or "").strip() or _now_iso()
    for raw in list(tools or []):
        tool = _normalized_tool(raw)
        if tool is None:
            continue
        if str(tool.get("status") or "").strip().lower() in TOOL_OPEN_STATUSES:
            tool["status"] = "interrupted"
            if not tool.get("finished_at"):
                tool["finished_at"] = target_finished_at
            tool["finish_reason"] = str(reason or TOOL_INTERRUPTED_FINISH_REASON)
            settled.append(dict(tool))
        normalized.append(tool)
    return normalized, settled


def interrupt_open_tools_in_turns(
    turns: Any,
    *,
    turn_id: str = "",
    finished_at: str = "",
    reason: str = TOOL_INTERRUPTED_FINISH_REASON,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按回合收尾同一件事：只兜底指定回合（`turn_id` 为空时兜底账本里所有回合）。"""
    normalized = normalize_frontdoor_turns(turns)
    wanted = str(turn_id or "").strip()
    settled: list[dict[str, Any]] = []
    for turn in normalized:
        if wanted and str(turn.get("turn_id") or "").strip() != wanted:
            continue
        tools, turn_settled = interrupt_open_tools(
            turn.get("tools"),
            finished_at=finished_at,
            reason=reason,
        )
        turn["tools"] = tools
        settled.extend(turn_settled)
    return normalized, settled


def apply_frontdoor_turn_tool_terminal(
    turns: Any,
    *,
    tool_call_id: str,
    status: str,
    finished_at: str = "",
    elapsed_seconds: Any = None,
    output_text: str = "",
) -> list[dict[str, Any]]:
    """把后台作业的终态盖回账本里同一次调用的那一行。

    交棒那一跳写下去的是 open-ended 的 `background`；节点车道由
    `record_node_tool_job_terminal` 覆盖同一 tool_call，会话车道没有等价物，不补这一跳
    那一行会永远停在 `background`。只覆盖仍在飞的状态，真实终态行不动。
    """
    normalized = normalize_frontdoor_turns(turns)
    normalized_call_id = str(tool_call_id or "").strip()
    if not normalized_call_id:
        return normalized
    for turn in normalized:
        for tool in list(turn.get("tools") or []):
            if str(tool.get("tool_call_id") or "").strip() != normalized_call_id:
                continue
            if str(tool.get("status") or "").strip().lower() not in {
                "background",
                "background_running",
                "running",
            }:
                continue
            tool["status"] = str(status or "").strip() or "success"
            if finished_at:
                tool["finished_at"] = str(finished_at)
            if isinstance(elapsed_seconds, (int, float)) and not isinstance(elapsed_seconds, bool):
                tool["elapsed_seconds"] = float(elapsed_seconds)
            if output_text:
                tool["output_text"] = str(output_text)
    return normalized


__all__ = [
    "FRONTDOOR_TURNS_MAX",
    "TOOL_INTERRUPTED_FINISH_REASON",
    "TOOL_OPEN_STATUSES",
    "append_frontdoor_turn",
    "apply_frontdoor_turn_tool_terminal",
    "build_frontdoor_turn_tools",
    "coerce_turn_seq",
    "find_frontdoor_turn_tool",
    "frontdoor_turns_for_turn",
    "interrupt_open_tools",
    "interrupt_open_tools_in_turns",
    "next_frontdoor_turn_seq",
    "normalize_frontdoor_turns",
]
