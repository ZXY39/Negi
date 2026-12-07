"""Standalone verifier for "re-open re-appends pixels at the tail" (no pytest on this box).

Runs the real frontdoor + node retention functions with a stubbed runtime config:
  A 附录排序：活图句柄与图块排在全部退休占位之前
  B 前门道：content_open 首开与重开都在本跳末尾贴一份；载体只活这一跳、不进 durable
  C 前门道：重开用 DUPLICATE_OPEN_TEXT 载体
  D 节点道：同一行为
  E 工具回执：summary 不再说 "pending / attached to multimodal requests"
"""

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from g3ku.config.schema import ManagedModelConfig  # noqa: E402
from g3ku.content.tool import ContentTool  # noqa: E402
from g3ku.runtime import image_admission, image_retention  # noqa: E402
from g3ku.runtime.frontdoor import _ceo_runtime_ops as ceo_runtime_ops  # noqa: E402
from g3ku.runtime.frontdoor import ceo_runner  # noqa: E402

results: list[tuple[bool, str, str]] = []


def check(name, value, expected=None, *, predicate=None):
    if predicate is not None:
        ok = bool(predicate(value))
    elif expected is None:
        ok = bool(value)
    else:
        ok = value == expected
    results.append((bool(ok), name, "" if ok else f"got={value!r} expected={expected!r}"))


def make_model(*, key, name, multimodal):
    return ManagedModelConfig(
        key=key,
        llm_config_id="rec",
        name=name,
        provider_model=f"openai:{key}",
        api_key="",
        image_multimodal_enabled=multimodal,
    )


CFG = SimpleNamespace(
    get_managed_model=lambda key: MODELS.get(str(key or "").strip()),
    models=SimpleNamespace(
        catalog=[],
        roles=SimpleNamespace(ceo=[], execution=[], inspection=[], memory=[]),
    ),
    image_retention=None,
)
MODELS: dict[str, ManagedModelConfig] = {}

ceo_runtime_ops.get_runtime_config = lambda force=False: (CFG, 1, False)


def image_blocks(message):
    content = message.get("content")
    if not isinstance(content, list):
        return 0
    return sum(
        1
        for block in content
        if isinstance(block, dict) and str(block.get("type") or "") in {"image_url", "input_image"}
    )


def text_of(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block.get("text") or "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def open_payload(path: Path) -> dict:
    tool = ContentTool(workspace=ROOT)
    return tool._image_open_success_payload(
        descriptor={
            "path": str(path),
            "requested_ref": f"path:{path.name}",
            "resolved_ref": f"path:{path.name}",
            "mime_type": "image/png",
            "display_name": path.name,
        },
        target="path",
    )


def main() -> int:
    tmp = ROOT / "work" / "_verify_reopen_tail_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    live = tmp / "live.png"
    Image.new("RGB", (60, 60), (10, 120, 200)).save(live, format="PNG")
    image_admission.clear_admission_cache()

    mm = make_model(key="mm", name="mm", multimodal=True)
    MODELS["mm"] = mm
    CFG.models.catalog = [mm]

    # ---- A 附录排序：活图排在退休占位之前
    ledger = [
        {
            "path": "D:/retired-a.png",
            "display_name": "retired-a.png",
            "mime_type": "image/png",
            "sha256": "",
            "source": "content_open",
            "added_turn": "t1",
            "retired_reason": "compaction",
        },
        {
            "path": str(live),
            "display_name": live.name,
            "mime_type": "image/png",
            "sha256": "",
            "source": "content_open",
            "added_turn": "t2",
            "retired_reason": "",
        },
    ]
    blocks = image_retention.build_appendix_blocks(ledger)
    kinds = [str(block.get("type") or "") for block in blocks]
    texts = [str(block.get("text") or "") for block in blocks]
    first_retired = next((i for i, t in enumerate(texts) if t.startswith("[图片已退休]")), len(blocks))
    first_image = next((i for i, k in enumerate(kinds) if k == "image_url"), len(blocks))
    check("A1 活图块排在全部退休占位之前", first_image < first_retired, True)

    # ---- B/C 前门道
    runner = ceo_runner.CeoFrontDoorRunner(
        loop=SimpleNamespace(app_config=CFG, main_task_service=None, workspace=str(ROOT), temp_dir="")
    )
    session = SimpleNamespace(
        _frontdoor_image_ledger=[],
        _frontdoor_image_anchor=None,
        _frontdoor_image_last_shrink_reason="",
        _frontdoor_token_compression_applied_turn=False,
    )
    request_messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "历史"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "content_open", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "content_open", "content": "{}"},
    ]
    state = {"user_input": {"metadata": {}}, "frontdoor_history_shrink_reason": ""}

    live_messages, durable, debug = runner._apply_image_retention_to_live_request(
        request_messages=request_messages,
        payloads=[open_payload(live)],
        state=state,
        session=session,
        model_refs=["mm"],
        commit=True,
    )
    check("B1 首开这一跳末尾带图", image_blocks(live_messages[-1]), 1)
    check("B2 尾部载体读数落盘", debug.get("tail_overlay_images"), 1)
    check("B3 durable 不含图块", any(image_blocks(m) for m in durable), False)
    check(
        "B4 durable 不留载体文案",
        any("附在这条消息后面" in text_of(m) for m in durable),
        False,
    )
    check("B5 台账登记了这一张", len(session._frontdoor_image_ledger), 1)

    # 重开：同一张图再来一次
    live_messages2, durable2, debug2 = runner._apply_image_retention_to_live_request(
        request_messages=request_messages,
        payloads=[open_payload(live)],
        state=state,
        session=session,
        model_refs=["mm"],
        commit=True,
    )
    check("B6 重开这一跳末尾仍带图", image_blocks(live_messages2[-1]), 1)
    check("B7 重开被认成重复", debug2.get("duplicate_opens"), 1)
    check("B8 台账没有因此多一条", len(session._frontdoor_image_ledger), 1)
    check(
        "C1 重开载体是 DUPLICATE_OPEN_TEXT",
        image_retention.DUPLICATE_OPEN_TEXT in text_of(live_messages2[-1]),
        True,
    )

    # ---- D 节点道
    from main.runtime import react_loop as rl

    rl.get_runtime_config = lambda force=False: (CFG, 1, False)
    node_loop = object.__new__(rl.ReActToolLoop)

    def _update_node_metadata(node_id, mutate):
        node.metadata = mutate(dict(node.metadata or {}))

    node_loop._log_service = SimpleNamespace(update_node_metadata=_update_node_metadata)
    node = SimpleNamespace(node_id="node:1", metadata={})
    node_messages, node_durable = None, None
    node_live = node_loop._apply_node_image_retention(
        request_messages=request_messages,
        payloads=[open_payload(live)],
        node=node,
        image_multimodal_enabled=True,
        context_window_tokens=800000,
        compaction=False,
    )
    check("D1 节点道首开这一跳末尾带图", image_blocks(node_live[-1]), 1)
    node_live2 = node_loop._apply_node_image_retention(
        request_messages=request_messages,
        payloads=[open_payload(live)],
        node=node,
        image_multimodal_enabled=True,
        context_window_tokens=800000,
        compaction=False,
    )
    check("D2 节点道重开这一跳末尾仍带图", image_blocks(node_live2[-1]), 1)
    check(
        "D3 节点道重开载体是 DUPLICATE_OPEN_TEXT",
        image_retention.DUPLICATE_OPEN_TEXT in text_of(node_live2[-1]),
        True,
    )

    # ---- E 工具回执
    payload = open_payload(live)
    summary = str(payload.get("summary") or "")
    check("E1 回执不再说 attached to multimodal requests", "attached to multimodal requests" in summary, False)
    check("E2 回执写明下一跳末尾", "appended at the end of that request" in summary, True)
    check("E3 回执给出重开动作", "content_open on the same path again" in summary, True)
    check("E4 机器闸门字段仍在", payload.get("multimodal_open_pending"), True)

    failed = [item for item in results if not item[0]]
    for ok, name, detail in results:
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  {detail}"))
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
