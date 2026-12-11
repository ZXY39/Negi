"""一颗工具调用的「路径」与「一句话动机」：三条车道共用同一份抽取口径。

同一跳工具有两条渲染车道：实时帧（`tool_start` 的 `event_data`）与账本 chip（`turn.turns`
里的 `tools[]`）。标题要靠这两个字段才能说人话（`打开 MD 文件`、exec 的 purpose），
所以它们必须从同一段判据里出来——两边各写一份，就是「同一颗 chip 两份标题」的来源。

纯函数、无依赖：`_ceo_support`（发帧侧）与 `turns.py`（账本侧）都 import 这里。
`turns` 不能被 `_ceo_support` 反向导入（后者已经 import 前者），所以判据必须落在
一个谁都不依赖的小模块里。
"""

from __future__ import annotations

from typing import Any, Mapping


def tool_arguments_path(arguments: Mapping[str, Any] | None) -> str:
    """实时行只带一个文件路径：标题/图标够用，完整参数点开时按需回取。

    只认 path / paths 的第一个字符串；复制/移动的 operations=[{source,
    destination}] 下钻一层取 source（缺了取 destination），别的工具没有这些键
    就返回空，不把整份参数塞进 tool_start 帧。
    """
    payload: Mapping[str, Any] = arguments if isinstance(arguments, Mapping) else {}
    for key in ("path", "paths"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    return item.strip()
    operations = payload.get("operations")
    if isinstance(operations, list):
        for operation in operations:
            if isinstance(operation, str) and operation.strip():
                return operation.strip()
            if not isinstance(operation, dict):
                continue
            for key in ("source", "destination"):
                value = operation.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return ""


def tool_display_purpose(tool_name: str, arguments: Mapping[str, Any] | None) -> str:
    """exec 的 purpose 原样外发：前端带 purpose 时把这一跳的标题画成这一句动机。

    实时帧的 `arguments_text` 是 `_tool_invocation_hint` 那条截断串（前 3 个键、
    值砍到 48 字），purpose 排在后面或写得长一点就不在里面了，所以单独带一个字段。
    """
    if str(tool_name or "").strip() != "exec":
        return ""
    payload: Mapping[str, Any] = arguments if isinstance(arguments, Mapping) else {}
    return " ".join(str(payload.get("purpose") or "").split())
