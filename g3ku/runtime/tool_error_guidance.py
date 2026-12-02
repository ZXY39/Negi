from __future__ import annotations

import difflib
import json
from pathlib import Path
from typing import Any

from g3ku.runtime.tool_result_status import structured_tool_result_payload

PARAMETER_ERROR_GUIDANCE_TEMPLATE = (
    '请先调用 load_tool_context(tool_id="{tool_name}") 查看该工具的详细说明、参数契约和示例后，再重新使用该工具。'
)

# 契约块已在当次请求视图里的工具不能再被引导去 load：同版本重复读取会被守卫拒绝
# （节点道与前门共用同一条在场判据），指针于是指向一条必死调用。这种情形改为给出
# toolskill 文件路径，让模型用 content_open 定点读需要的那一段。
PARAMETER_SKILL_REOPEN_GUIDANCE_TEMPLATE = (
    '该工具的说明已在本轮上下文中，重复 load_tool_context 会被拒绝。'
    '请改用 content_open(path="{path}") 查看参数契约与示例后再重新提交。'
)

# 没有可加载契约文档的工具（如内部控制工具：无资源 descriptor / toolskill）不能
# 走 load_tool_context——调用必然被运行时合同闸门拒绝。这类工具的参数错误必须自带
# 契约：只提醒"核对必填项、类型与取值结构"而不把契约贴出来，模型没有可核对的材料，
# 下一次提交大概率撞同一堵墙。回贴以下方 schema 渲染；渲染不出来才退回这句泛化提醒。
PARAMETER_RECHECK_GUIDANCE_TEMPLATE = (
    '该工具没有可加载的扩展说明。请仔细核对该工具的入参（参数名、必填项、类型与取值结构）后重新提交。'
)

_PARAMETER_CONTRACT_PREFIX = '该工具没有可加载的扩展说明，参数契约如下（必填项及其类型与取值结构）：'
_PARAMETER_CONTRACT_OPTIONAL_PREFIX = '。可选：'
# 契约文本随每条参数错误进上下文，必须有界；控制工具的 schema 很小，超限即视为
# 渲染不适用于该工具，退回泛化提醒而不是截断出一份自相矛盾的契约。
_PARAMETER_CONTRACT_MAX_CHARS = 800
_UNRECOGNIZED_KEYS_PREFIX = '本次提交中该工具不接受这些参数名：'
_UNRECOGNIZED_KEYS_SUFFIX = '；它们不会进入该工具，请改用上方契约里的参数名。'
_UNRECOGNIZED_KEYS_MAX = 5
# 提交里一个参数都没有时，"缺全部必填字段"有两种可能：模型真发了空对象，或参数
# JSON 在解析处失败被静默降级成 {}（`_normalize_tool_call_arguments` 与
# 前门的 `_model_response_payload_dict` 都这么做）。两者无法从结果区分，所以把第二种可能明说，
# 别让模型逐字段去补一个根本没收到的参数串。
_EMPTY_SUBMISSION_NOTE = (
    '本次调用未携带任何参数：如果你确实写了参数内容，说明参数 JSON 没有被成功解析，'
    '请压缩内容后按下方结构重新提交。'
)
_AVAILABILITY_CALLABLE_PREFIX = '当前可直接调用的工具：'
_AVAILABILITY_CANDIDATE_PREFIX = '本轮其他候选工具（排名选中，可加载）：'
_AVAILABILITY_NAME_MAX = 20
_NOT_HYDRATED_NOTE = (
    '「{name}」的契约说明不在本轮上下文里：直接调用会先把说明返回给你（那一跳不执行），'
    '也可以先 load_tool_context(tool_id="{name}") 取回说明再调用。'
)
# 常驻内置可能有 toolskill（exec / content_open / filesystem_*），只是调用不再依赖它在场；
# 文案不得宣称"没有可加载的 toolskill"，否则模型需要细节时也不会再去读。
_NO_LOAD_NEEDED_NOTE = '「{name}」是常驻内置工具，无需加载说明即可直接调用。'

# 待修复 ≠ 收回权限：名字进 `denied_tools` 是 repair 状态的派生结果（实时授权读拿不到它），
# 说成"角色无权限"模型就去查 RBAC，而真正超限的那份文本它一次也没看见。原因由装载路径记进
# `reason`——上一条 `description_too_long` 的载体点名就是靠它把模型送到可改的那一行。
# 新增的模型可见文案一律英文；"下一次装载会重新放行"由
# `tests/resources/test_description_budget.py::test_shortening_a_rejected_tool_makes_it_available` 钉。
_REPAIR_REQUIRED_NOTE = (
    '`{name}` is registered but its resource is in repair_required state: the last load rejected it, so '
    'this turn declares the name while execution stays closed. This is not a permission change: retrying '
    'the call, renaming it, or changing roles will not open it. Fix what the recorded reason points at, '
    'and the next resource reload re-opens the name. Recorded reason: {reason}'
)

# 合成实例的常驻工具（`silent` / `time` / `schedule_wake`）：没有 resource.yaml，所以既不在
# registry 也不在两份 `*_FIXED_BUILTIN_TOOL_NAMES` 里。名字正本在
# `main/runtime/tool_names.SYNTHETIC_RESIDENT_TOOL_NAMES`；本模块是两条车道共用的叶子，不
# import 它，等价性由 tests 钉住。
_SYNTHETIC_RESIDENT_TOOL_NAMES = ("silent", "time", "schedule_wake", "mention_member")


def tool_supports_context_load(tool: Any) -> bool:
    """工具是否具备 load_tool_context 可加载的资源契约。

    资源工具实例（ManifestBackedTool / EmbeddedMCPTool / RepairRequiredTool）
    携带 `_descriptor`，其参数契约/工具说明可经 load_tool_context 加载；纯内部
    工具（如 spawn_child_nodes 等运行时注入的控制工具）没有
    资源条目，加载必然失败。
    """
    return tool is not None and getattr(tool, "_descriptor", None) is not None


def _availability_name_list(names: Any) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw_name in list(names or []):
        name = str(raw_name or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        ordered.append(name)
    return ordered


def format_name_group(prefix: str, names: Any, *, limit: int = _AVAILABILITY_NAME_MAX) -> str:
    """Render one capped `前缀：a、b、c 等 N 个` group, or '' when there is nothing to list.

    公开给同一条修复道上的其他错误文本（`load_*` 的门禁拒绝等）复用，避免各处
    自己拼名单、各自定上限。
    """
    ordered = _availability_name_list(names)
    if not ordered:
        return ""
    shown = ordered[:limit]
    tail = f" 等 {len(ordered)} 个" if len(ordered) > limit else ""
    return prefix + "、".join(shown) + tail


def _format_availability_group(prefix: str, names: list[str]) -> str:
    return format_name_group(prefix, names)


def format_repair_notice_row(label: str, reason: Any) -> str:
    """`[RUNTIME_NOTICE]` 待修复一节里的一行：标签 + 装载记录的原因。

    两条车道（前门 / 节点）共用这一份形状，工具行与 skill 行也共用：skill 那一档过去只印
    名字，原因就落在名字之外——模型看得见"这个 skill 待修复"却不知道卡在哪一条，只能猜。
    `reason` 由装载路径记进 payload，这里只照抄，不从正文再算一遍。
    """
    label_text = str(label or '').strip()
    if not label_text:
        return ''
    cleaned = str(reason or '').strip()
    return f'{label_text} ({cleaned})' if cleaned else label_text


def _repair_required_reason_map(repair_required_reasons: Any) -> dict[str, str]:
    """`{tool_id: reason}`，容忍空、重复名与缺原因的那一条。

    原因由资源装载路径记录（描述超预算、handler 装载失败……），拒绝回执只照抄，
    不替运行时猜原因——猜成"权限"就是把模型送去查 RBAC 的那条路。
    """
    reasons: dict[str, str] = {}
    if isinstance(repair_required_reasons, dict):
        rows = [(str(key or '').strip(), str(value or '')) for key, value in repair_required_reasons.items()]
    else:
        rows = [(str(item or '').strip(), '') for item in list(repair_required_reasons or [])]
    for name, raw_reason in rows:
        if not name or name in reasons:
            continue
        reasons[name] = raw_reason.strip() or 'no reason recorded on the resource'
    return reasons


def availability_hint(
    *,
    requested: str,
    callable_names: Any = None,
    candidate_names: Any = None,
    denied_names: Any = None,
    declared_names: Any = None,
    repair_required_reasons: Any = None,
) -> str:
    """名称被拒时说明"什么能用"：候选未水化、纯未知名、待修复、已收回权限四者的修法不同，必须分开讲。

    `declared_names` 是钉住的 `tools[]` 名单（可加载面）。它比候选集宽：钉住清单里没进本轮
    callable 的名字照样能按名 load，所以"声明里有、callable 里没有"一律先给 load 指引，不落到
    "未知名字"那一档——否则模型会以为这个能力不存在。

    `repair_required_reasons` 优先于"无权限"那一档：待修复的名字照样会进 `declared_denied_tool_names`
    （实时授权读拿不到它），可那一次拒绝并没有发生权限收回，把派生结果说成收回，模型就会去查角色。
    """
    name = str(requested or "").strip()
    callable_list = _availability_name_list(callable_names)
    candidate_list = _availability_name_list(candidate_names)
    declared_list = _availability_name_list(declared_names)
    denied_list = _availability_name_list(denied_names)
    reasons = _repair_required_reason_map(repair_required_reasons)
    parts: list[str] = []
    if name and name in reasons:
        parts.append(_REPAIR_REQUIRED_NOTE.format(name=name, reason=reasons[name]))
    elif name and name in set(denied_list):
        # 名字仍在 tools[] 里（钉住的声明不随权限收回摘名），模型看得见参数表，
        # 但执行准入已经关掉——不说清就会变成反复重试或换个名字再试。
        # 这一支早退，所以后面那两份名单根本不会出现在回执里：过去文案写"请改用下面
        # 「当前可直接调用的工具」名单里的工具"，指的是一个不存在的下文。
        return (
            f"`{name}` 的参数表仍在本次 tools[] 声明里，但你当前角色已无权限调用它，"
            "重试或改名都不会放行"
        )
    loadable_names = set(candidate_list) | set(declared_list)
    if name and name in loadable_names and name not in reasons:
        parts.append(_NOT_HYDRATED_NOTE.format(name=name))
    group = _format_availability_group(_AVAILABILITY_CALLABLE_PREFIX, callable_list)
    if group:
        parts.append(group)
    unseen_candidates = [item for item in candidate_list if item not in set(callable_list)]
    group = _format_availability_group(_AVAILABILITY_CANDIDATE_PREFIX, unseen_candidates)
    if group:
        parts.append(group)
    return "；".join(parts)


def no_load_needed_hint(*, requested: str, actor_role: str = "") -> str:
    """常驻内置工具被送去 load_tool_context 时，先回答"它不用加载"再列候选。"""
    name = str(requested or "").strip()
    if not name:
        return ""
    try:
        from g3ku.runtime.tool_visibility import fixed_builtin_tool_name_set_for_actor_role

        builtin_names = fixed_builtin_tool_name_set_for_actor_role(str(actor_role or "").strip())
    except Exception:
        return ""
    # 合成实例的常驻工具（时钟、自设唤醒）既不在 registry 也不在两份 fixed builtin 名单里，
    # 照名字取实例永远取不到，所以"不用加载"这句必须也覆盖它们——否则模型收到的是
    # "运行时未暴露该工具"，只能换个名字再撞一次。名字正本在
    # `main/runtime/tool_names.SYNTHETIC_RESIDENT_TOOL_NAMES`；这里不 import（本模块是两条
    # 车道共用的叶子），等价性由 `tests/resources/test_reuse_args_surface.py` 钉住。
    if name in _SYNTHETIC_RESIDENT_TOOL_NAMES:
        builtin_names = set(builtin_names) | set(_SYNTHETIC_RESIDENT_TOOL_NAMES)
    return _NO_LOAD_NEEDED_NOTE.format(name=name) if name in builtin_names else ""


def _base_type_label(schema: dict[str, Any]) -> str:
    raw_types = schema.get("type")
    candidates = (
        [raw_types]
        if isinstance(raw_types, str)
        else [item for item in (raw_types or []) if isinstance(item, str)]
    )
    names = [str(item).strip() for item in candidates if str(item or "").strip()]
    label = "|".join(names) if names else "any"
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        label += "(" + "|".join(str(item) for item in enum[:8]) + ")"
    min_length = schema.get("minLength")
    if isinstance(min_length, int) and not isinstance(min_length, bool) and min_length > 0:
        label += "(非空)" if min_length == 1 else f"(len>={min_length})"
    minimum = schema.get("minimum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
        label += f"(>={minimum})"
    return label


def _typed_name_list(properties: dict[str, Any], names: list[str]) -> str:
    """`a=string,b=integer(>=1)`：可选字段也必须带类型。

    被 `X should be integer` 拒收的提交，下一轮收到的契约里如果只列字段名，模型没有
    可核对的材料，只能猜——`start_line` 那类就是这么反复的。
    """
    parts: list[str] = []
    for name in names:
        spec = properties.get(name)
        # 可选字段也走完整标签：`evidence=array` 会让模型把对象数组当成字符串数组，
        # 与必填字段那一路渲染出的 `array<object{…}>` 自相矛盾。
        parts.append(f"{name}={_contract_type_label(spec)}" if isinstance(spec, dict) else str(name))
    return ",".join(parts)


def _object_shape_suffix(schema: dict[str, Any]) -> str:
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return "<object>"
    required = [str(item).strip() for item in (schema.get("required") or []) if str(item or "").strip()]
    parts = [
        f"{name}={_base_type_label(properties[name])}"
        for name in required
        if isinstance(properties.get(name), dict)
    ]
    optional = [name for name in properties if name not in set(required)]
    body = ""
    if parts:
        body += "必填:" + ",".join(parts)
    if optional:
        body += (";" if body else "") + "可选:" + _typed_name_list(properties, [str(name) for name in optional])
    return f"<object{{{body}}}>"


def _contract_type_label(schema: dict[str, Any]) -> str:
    label = _base_type_label(schema)
    if "array" not in label:
        return label
    items_schema = schema.get("items")
    if not isinstance(items_schema, dict):
        return label
    if str(items_schema.get("type") or "").strip().lower() == "object":
        return label + _object_shape_suffix(items_schema)
    return label.replace("array", f"array<{_base_type_label(items_schema)}>", 1)


def _render_parameter_contract(tool: Any) -> str:
    """Render the authoritative parameter contract, or '' when not renderable.

    以 `Tool.parameters` 为准（`validate_params` 拒收时用的就是它），而不是可能被
    裁剪过的 model-visible `model_parameters`——模型要过的是校验面。
    """
    try:
        schema = getattr(tool, "parameters", None)
        if not isinstance(schema, dict):
            return ""
        properties = schema.get("properties")
        if not isinstance(properties, dict) or not properties:
            return ""
        required = [str(item).strip() for item in (schema.get("required") or []) if str(item or "").strip()]
        if not required:
            return ""
        chunks: list[str] = []
        for name in required:
            spec = properties.get(name)
            chunks.append(f"{name}={_contract_type_label(spec) if isinstance(spec, dict) else 'any'}")
        text = _PARAMETER_CONTRACT_PREFIX + "、".join(chunks)
        optional = [str(name) for name in properties if str(name) not in set(required)]
        if optional:
            text += _PARAMETER_CONTRACT_OPTIONAL_PREFIX + _typed_name_list(properties, optional)
        if len(text) > _PARAMETER_CONTRACT_MAX_CHARS:
            return ""
        return text
    except Exception:
        return ""


def _schema_properties(tool: Any) -> dict[str, Any]:
    try:
        schema = getattr(tool, "parameters", None)
        if not isinstance(schema, dict):
            return {}
        properties = schema.get("properties")
        return properties if isinstance(properties, dict) else {}
    except Exception:
        return {}


def _render_unrecognized_keys_hint(tool: Any, arguments: Any) -> str:
    """Name the parameters the schema does not define, with near-miss suggestions.

    校验器只遍历 schema 认识的键、多余键静默放过，所以键名拼错的表象是
    "missing required X" 而不是"你把 X 拼错了"：模型看不出因果，只能整段重写。
    本提示不改变校验结论（这些键今天同样被忽略），只补因果。
    """
    properties = _schema_properties(tool)
    if not properties or not isinstance(arguments, dict):
        return ""
    known = [str(name) for name in properties]
    unknown = [str(name) for name in arguments if str(name).strip() and str(name) not in properties]
    if not unknown:
        return ""
    parts: list[str] = []
    for name in unknown[:_UNRECOGNIZED_KEYS_MAX]:
        near = difflib.get_close_matches(name, known, n=1, cutoff=0.6)
        parts.append(f"{name}→{near[0]}?" if near else name)
    if len(unknown) > _UNRECOGNIZED_KEYS_MAX:
        parts.append(f"等 {len(unknown)} 个")
    return _UNRECOGNIZED_KEYS_PREFIX + "、".join(parts) + _UNRECOGNIZED_KEYS_SUFFIX


def _toolskill_path(tool: Any) -> str:
    try:
        path = getattr(getattr(tool, "_descriptor", None), "toolskills_main_path", None)
        if path is None:
            return ""
        text = str(path).strip()
        if not text:
            return ""
        return text if Path(text).exists() else ""
    except Exception:
        return ""


def _contract_present_in_context(tool_name: str, runtime_context: Any) -> bool:
    """契约块在这一跳是否已在模型眼前——判据只有一份，读跳起点算好的那份视图。

    工具可见的 `__g3ku_runtime` 里这颗键已被 `tool_facing_runtime_context` 剥掉，所以这里
    拿到的是循环级 runtime_context；旁路调用（没算过在场视图）按不在场处理，走 load 指引。
    """
    if not isinstance(runtime_context, dict):
        return False
    presence = runtime_context.get("tool_contract_presence")
    if not isinstance(presence, dict):
        return False
    return str(tool_name or "").strip() in presence


def _parameter_repair_pointer(tool_name: str, *, tool: Any, runtime_context: Any) -> str:
    """说明文档指针两分支：契约已在上下文 → 别再 load（会被重复读守卫拒）；否则 → load。"""
    normalized_tool_name = str(tool_name or "").strip()
    path = _toolskill_path(tool) if tool is not None else ""
    if path and _contract_present_in_context(normalized_tool_name, runtime_context):
        return PARAMETER_SKILL_REOPEN_GUIDANCE_TEMPLATE.format(path=path)
    return PARAMETER_ERROR_GUIDANCE_TEMPLATE.format(tool_name=normalized_tool_name)


def parameter_error_guidance(
    tool_name: str,
    *,
    tool: Any | None = None,
    arguments: Any = None,
    runtime_context: Any = None,
) -> str:
    """Compose the repair material for a tool parameter error.

    顺序固定为「本次错在哪」在前、「去哪儿看契约」在后：前者解释这一跳为什么失败，
    后者只是取材料的路径；只有指针而没有前者时，模型知道自己要重读却不知该改什么。
    """
    normalized_tool_name = str(tool_name or "").strip()
    hint = _render_unrecognized_keys_hint(tool, arguments) if tool is not None else ""
    if not normalized_tool_name:
        return hint
    if tool is not None and not tool_supports_context_load(tool):
        body = _render_parameter_contract(tool) or PARAMETER_RECHECK_GUIDANCE_TEMPLATE
        # 「按下方结构」只有在契约真被内联到下面时才成立，故不挂到指针分支上。
        if body is not PARAMETER_RECHECK_GUIDANCE_TEMPLATE and isinstance(arguments, dict) and not arguments:
            hint = "\n".join([item for item in (_EMPTY_SUBMISSION_NOTE, hint) if item])
    else:
        body = _parameter_repair_pointer(normalized_tool_name, tool=tool, runtime_context=runtime_context)
    guidance = "\n".join([item for item in (hint, body) if item])
    return guidance or body


def append_parameter_error_guidance(
    message: str,
    *,
    tool_name: str,
    tool: Any | None = None,
    arguments: Any = None,
    runtime_context: Any = None,
) -> str:
    text = str(message or "").strip()
    guidance = parameter_error_guidance(
        tool_name,
        tool=tool,
        arguments=arguments,
        runtime_context=runtime_context,
    )
    if not guidance:
        return text
    if guidance in text:
        return text
    if not text:
        return guidance
    return f"{text}\n{guidance}"


def is_parameter_like_tool_exception(exc: BaseException | None) -> bool:
    return isinstance(exc, (TypeError, ValueError))


def append_parameter_error_guidance_to_result(
    result: Any,
    *,
    tool_name: str,
    tool: Any | None = None,
    arguments: Any = None,
    runtime_context: Any = None,
) -> Any:
    """Structured parameter-error results keep their JSON shape; guidance joins `error`.

    文本车道可以整段追加，结构化车道的成败判定要重新解析顶层 JSON（`ok: false`）——
    把引导拼在 JSON 后面会让这份回执从"错误"读成"成功"。`parameter_error` 在引导
    消费后摘掉：同一次调用重复经过执行道时不再叠加第二份（两条道生成的指针分支可能
    不同）。异常回执原样透传，本助手只处理带声明字段的结构化结果。
    """
    try:
        payload = structured_tool_result_payload(result)
        if not isinstance(payload, dict) or payload.get("parameter_error") is not True:
            return result
        guidance = parameter_error_guidance(
            tool_name,
            tool=tool,
            arguments=arguments,
            runtime_context=runtime_context,
        )
        if not guidance:
            return result
        payload.pop("parameter_error", None)
        error_text = str(payload.get("error") or "").strip()
        if guidance not in error_text:
            payload["error"] = f"{error_text}\n{guidance}" if error_text else guidance
        return json.dumps(payload, ensure_ascii=False)
    except Exception:
        return result


__all__ = [
    "PARAMETER_ERROR_GUIDANCE_TEMPLATE",
    "PARAMETER_RECHECK_GUIDANCE_TEMPLATE",
    "PARAMETER_SKILL_REOPEN_GUIDANCE_TEMPLATE",
    "append_parameter_error_guidance",
    "append_parameter_error_guidance_to_result",
    "availability_hint",
    "format_name_group",
    "format_repair_notice_row",
    "is_parameter_like_tool_exception",
    "no_load_needed_hint",
    "parameter_error_guidance",
    "tool_supports_context_load",
]
