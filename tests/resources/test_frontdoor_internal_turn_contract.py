"""内部车道只剩 cron；心跳事件改由 `[RUNTIME_NOTICE]` 的一节随请求体注入。

复核结论落成断言：

1. **车道切换不重印**：`_frontdoor_bundle_recommit_boundary` 只看压缩 / 手动压缩标记，
   内部轮（现在只有 `cron_internal`）不是重印理由——外部轮钉住的 `tools[]` 与 skill
   全量名单跨车道共享，一次车道切换不得顶掉身后前缀。
2. **收窄落在执行侧**：内部轮 state 里的 `provider_tool_names` 保持冻结声明面不动，而
   `_frontdoor_dispatch_tool_names`（派发/准入的名字源）按当轮治理可见集收窄——
   "看得见但调不动"是内部轮的预期形态，不是 bug。
3. **skill 同理**：头部名单冻结（看得见），`load_skill_context_v2` 每次调用按治理实时
   可见集裁决（调不动 → 三态回执），不读内部轮继承下来的 `rbac_visible_skill_ids` 快照。
4. **心跳不再是一条车道**：`heartbeat_internal` 已从 state 模型、种子行、契约继承分支与
   回归守卫里整体删除；事件经 `g3ku/heartbeat/notice_bridge` 交给独立的事件束行（不并进
   头部派生通知），装配成功后才销账。
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from g3ku.heartbeat import notice_bridge
from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps
from g3ku.runtime.frontdoor.state_models import (
    CeoPersistentState,
    initial_persistent_state,
)
from g3ku.runtime.frontdoor.tool_contract import (
    clear_pinned_contract_stores,
    skill_roster_epoch_for,
)
from g3ku.runtime.session_agent import (
    PENDING_PROVIDER_BUNDLE_RECOMMIT_ATTR,
)
from g3ku.runtime.skill_roster_notice import (
    build_notice_message,
    clear_skill_roster_notice_stores,
    deliver_for_scope,
    deliver_notice_and_bundle,
    normalize_skill_roster_notice_context,
    notice_context_for,
    session_scope_key,
)
from main.runtime import mid_insert
from main.service.runtime_service import MainRuntimeService


@pytest.fixture(autouse=True)
def _isolate_process_stores():
    clear_pinned_contract_stores()
    clear_skill_roster_notice_stores()
    notice_bridge.clear()
    yield
    clear_pinned_contract_stores()
    clear_skill_roster_notice_stores()
    notice_bridge.clear()


def _ops() -> CeoFrontDoorRuntimeOps:
    return CeoFrontDoorRuntimeOps(loop=SimpleNamespace())


# -- 1. 车道切换不是重印理由 ------------------------------------------------


def test_lane_switch_is_not_a_recommit_boundary() -> None:
    """cron 内部轮不是重印理由：epoch 不动，冻结的头部与 tools[] 继续复用。

    心跳唤醒回合是普通回合（没有任何内部标记），它与 cron 内部轮都不该被当成边界。
    """
    ops = _ops()
    session = SimpleNamespace()
    session_key = "web:shared"
    epoch_before = skill_roster_epoch_for(session, session_key=session_key)

    for lane_flags in ({}, {"cron_internal": True}):
        state = {"session_key": session_key, **lane_flags}
        assert ops._frontdoor_bundle_recommit_boundary(session=session, state=state) is False
        assert skill_roster_epoch_for(session, session_key=session_key) == epoch_before

    # 对照：压缩挂的待重印标记仍然成立，且与 epoch 同源递增
    setattr(session, PENDING_PROVIDER_BUNDLE_RECOMMIT_ATTR, True)
    assert ops._frontdoor_bundle_recommit_boundary(
        session=session, state={"session_key": session_key, "cron_internal": True}
    ) is True
    assert skill_roster_epoch_for(session, session_key=session_key) == epoch_before + 1
    # 标记是一次性的：同回合再问不再重印
    assert ops._frontdoor_bundle_recommit_boundary(
        session=session, state={"session_key": session_key, "cron_internal": True}
    ) is False


# -- 2. 声明面冻结、派发面按治理可见集收窄 ----------------------------------


def _internal_turn_state() -> dict:
    return {
        "session_key": "web:shared",
        "cron_internal": True,
        # 声明面：外部轮钉住的那份，跨车道原样继承
        "provider_tool_names": ["exec", "web_fetch", "filesystem_write", "filesystem_stat"],
        "tool_names": ["exec", "web_fetch", "filesystem_write", "filesystem_stat"],
        # 治理可见集：当轮只授权了这三个（web_fetch 被收回）
        "rbac_visible_tool_names": ["exec", "filesystem_write", "filesystem_stat"],
        "hydrated_tool_names": [],
        "messages": [],
    }


def test_internal_turn_keeps_frozen_declaration_and_narrows_dispatch() -> None:
    """内部轮：声明面冻结，派发面按治理可见集收窄（看得见但调不动）。"""
    ops = _ops()
    state = _internal_turn_state()
    frozen_declaration = list(state["provider_tool_names"])

    dispatch = ops._frontdoor_dispatch_tool_names(state)

    assert dispatch == ["exec", "filesystem_write", "filesystem_stat"]
    assert "web_fetch" not in dispatch
    # 声明面一个名字没少：tools[] 的字节不因这一跳的权限收窄而变
    assert state["provider_tool_names"] == frozen_declaration


def test_internal_turn_keeps_fixed_builtin_tools_callable() -> None:
    """内部轮继承固定内置集合：不需要任何前置动作就能收尾或静默。"""
    ops = _ops()
    state = _internal_turn_state()

    callable_names = ops._frontdoor_callable_tool_names_for_state(state)

    assert "silent" in callable_names


def test_stale_compression_reason_is_not_a_recommit_boundary() -> None:
    """跨轮残留的 `token_compression` 不再被当重印判据，也不递增 skill roster epoch。

    实盘（10-19 18:21:28 / 18:22:08 / 18:24:21 / 18:24:29）：一条会话压缩过一次之后，
    连续四个用户轮每轮都按当轮 RBAC 改 `tools[]` 名册。判据读的是会话级持久值
    `_frontdoor_history_shrink_reason`，而它没有消费点——一次压缩把"只有边界能改名册"
    稀释成了"每轮都能改"。现在重印只认消耗式标记。
    """
    ops = _ops()
    session = SimpleNamespace()
    session_key = "web:shared"
    setattr(session, "_frontdoor_history_shrink_reason", "token_compression")
    epoch_before = skill_roster_epoch_for(session, session_key=session_key)
    state = {"session_key": session_key}

    assert ops._frontdoor_bundle_recommit_boundary(session=session, state=state) is False
    assert skill_roster_epoch_for(session, session_key=session_key) == epoch_before

    frozen = CeoFrontDoorRuntimeOps._refresh_frontdoor_provider_tool_bundle(
        prior_provider_tool_names=["exec", "web_fetch"],
        desired_provider_tool_names=["exec"],
        prior_history_shrink_reason="token_compression",
        recommit_boundary=False,
    )
    # 权限收窄只关执行准入：名字继续带参数表，等真正的重印边界一次性吸收
    assert frozen["provider_tool_names"] == ["exec", "web_fetch"]
    assert frozen["provider_tool_bundle_mode"] == "pinned_frozen"

    recommit = CeoFrontDoorRuntimeOps._refresh_frontdoor_provider_tool_bundle(
        prior_provider_tool_names=["exec", "web_fetch"],
        desired_provider_tool_names=["exec"],
        prior_history_shrink_reason="token_compression",
        recommit_boundary=True,
    )
    assert recommit["provider_tool_names"] == ["exec"]
    assert recommit["provider_tool_bundle_mode"] == "pinned_recommitted"


def test_inline_compression_raises_the_one_shot_recommit_marker() -> None:
    """内联压缩挂的是一次性标记，被下一跳消费后就没了——重印只发生一次。"""
    ops = _ops()
    session = SimpleNamespace()
    session_key = "web:shared"
    state = {"session_key": session_key}
    setattr(session, PENDING_PROVIDER_BUNDLE_RECOMMIT_ATTR, True)

    assert ops._frontdoor_bundle_recommit_boundary(session=session, state=state) is True
    assert bool(getattr(session, PENDING_PROVIDER_BUNDLE_RECOMMIT_ATTR, False)) is False
    assert ops._frontdoor_bundle_recommit_boundary(session=session, state=state) is False


# -- 3. skill 读按治理实时可见集裁决 ----------------------------------------


def test_internal_turn_skill_read_is_narrowed_by_live_governed_set() -> None:
    """头部名单冻结（看得见），load 按治理实时可见集裁决（调不动 → skill_not_permitted）。"""
    record = SimpleNamespace(skill_id="frozen-in-head", skill_doc_path="", display_name="Frozen")
    registry = SimpleNamespace(get_skill_resource=lambda skill_id: record)
    stub = SimpleNamespace(
        # 内部轮继承的 rbac_visible_skill_ids 里还有它，但治理实时可见集已经没有了
        list_contract_visible_skill_resources=lambda *, actor_role, session_id: [],
        resource_registry=registry,
    )

    payload = MainRuntimeService.load_skill_context_v2(
        stub,
        actor_role="ceo",
        session_id="web:shared",
        skill_id="frozen-in-head",
    )

    assert payload["ok"] is False
    assert payload["error"] == "skill_not_permitted"


# -- 4. 心跳内部车道已整条删除 ----------------------------------------------


def test_heartbeat_internal_lane_is_gone_from_the_state_model() -> None:
    assert "heartbeat_internal" not in CeoPersistentState.__annotations__
    assert "heartbeat_internal" not in initial_persistent_state(user_input={"content": "x", "metadata": {}})
    # cron 车道原样保留
    assert "cron_internal" in CeoPersistentState.__annotations__


def test_heartbeat_metadata_seeds_no_hidden_internal_prompt_rows() -> None:
    """心跳规则行 / 事件束不再落盘，也不再顶替当前用户内容。"""
    seed_messages = CeoFrontDoorRuntimeOps._internal_prompt_seed_messages(
        metadata={
            "heartbeat_internal": True,
            "heartbeat_stable_rules_text": "This is a background heartbeat.",
            "heartbeat_event_bundle_text": "[SESSION EVENTS]\n后台任务已完成。",
        }
    )
    assert seed_messages == []


def test_cron_metadata_still_seeds_its_internal_prompt_rows() -> None:
    """对照臂：cron 内部轮照旧落规则行与事件束行（心跳那条种子行已整体删除）。"""
    seed_messages = CeoFrontDoorRuntimeOps._internal_prompt_seed_messages(
        metadata={
            "cron_internal": True,
            "cron_job_id": "job-1",
            "cron_reminder_text": "把日报发出去",
        }
    )
    assert [str(item.get("role") or "") for item in seed_messages] == ["user", "user"]
    assert "你接收到了之前你定时的任务" in str(seed_messages[0].get("content") or "")
    assert str(seed_messages[0]["metadata"].get("internal_prompt_kind")) == "cron_rule"
    assert "把日报发出去" in str(seed_messages[1].get("content") or "")
    assert str(seed_messages[1]["metadata"].get("internal_prompt_kind")) == "cron_event_bundle"


def test_regression_guard_only_guards_cron() -> None:
    """回归守卫改名并只认 cron：心跳标记不再让普通回合被误判成"内部只剩标记"。"""
    signature = inspect.signature(CeoFrontDoorRuntimeOps._looks_like_internal_only_regression)
    assert "heartbeat_internal" not in signature.parameters
    assert signature.parameters["cron_internal"].default is inspect.Parameter.empty

    heartbeat_candidate = [
        {"role": "user", "content": "This is a background heartbeat.\n\n## EVENT BUNDLE"},
        {"role": "user", "content": "[SESSION EVENTS]\n后台任务已完成。"},
    ]
    reference = [
        {"role": "user", "content": "用户上一轮的真实提问，写得足够长以便让候选更短时被判为回退。"},
        {"role": "assistant", "content": "上一轮的完整回答正文，同样足够长。"},
        *heartbeat_candidate,
    ]
    # 唤醒回合不是内部轮：即使候选里带心跳标记、也比参考短，也不判回退。
    assert (
        CeoFrontDoorRuntimeOps._looks_like_internal_only_regression(
            candidate_messages=heartbeat_candidate,
            reference_messages=reference,
            shrink_reason="",
            cron_internal=False,
        )
        is False
    )


# -- 5. 心跳事件经通知节注入，装配成功后才销账 ------------------------------


def _heartbeat_payload(text: str = "[SESSION EVENTS]\n后台任务已完成。", key: str = "task:1") -> dict:
    return {"text": text, "keys": [key], "events": [SimpleNamespace(event_id="e1", dedupe_key=key)]}


def _notice_ops() -> CeoFrontDoorRuntimeOps:
    ops = object.__new__(CeoFrontDoorRuntimeOps)
    ops._loop = SimpleNamespace()
    ops._frontdoor_contract_notice_sections = lambda *_args, **_kwargs: {}
    return ops


def test_pending_heartbeat_events_become_their_own_row_and_are_then_consumed() -> None:
    """每跳问一次桥：事件束单独成行，装配出来之后才销账。"""
    session_key = "web:heartbeat-notice"
    consumed: list[tuple[str, dict]] = []
    payload = _heartbeat_payload()
    notice_bridge.register(
        pending_reader=lambda key: payload if key == session_key else None,
        consumed_sink=lambda key, item: consumed.append((key, item)),
    )
    ops = _notice_ops()
    base = [{"role": "user", "content": "用户这一轮的问题"}]

    assembled = ops._apply_frontdoor_skill_roster_notice(base, session_key=session_key)

    notices = [
        item for item in assembled if str(item.get("content") or "").startswith("[RUNTIME_NOTICE]")
    ]
    assert len(notices) == 1
    body = str(notices[0]["content"])
    assert "[SESSION EVENTS]" in body
    assert "后台任务已完成。" in body
    assert body.endswith("后台任务已完成。")
    # 独立家族：压缩跳剥掉头部派生通知后重印，这一行必须留在正文里。
    assert mid_insert.classify_message(notices[0]) == mid_insert.KIND_HEARTBEAT_EVENT_BUNDLE
    assert consumed == [(session_key, payload)]
    # 去重键随连续性侧车落盘，下一跳不会再投第二次。
    delivered = notice_context_for(session_scope_key(session_key)).get("heartbeat_event_keys_delivered")
    assert list(delivered or []) == ["task:1"]


def test_event_bundle_row_survives_the_compression_strip() -> None:
    """压缩跳剥的是头部派生通知；事件束是本轮被叫醒的原因，必须留在正文里。"""
    ops = _notice_ops()
    notice_row = {"role": "user", "content": "[RUNTIME_NOTICE]\n\n### QQ 身份\n你在 QQ 的昵称是「助理」。"}
    bundle_row = {
        "role": "user",
        "content": "[RUNTIME_NOTICE]\n\n[SESSION EVENTS]\n## EVENT BUNDLE\n后台任务已完成。",
    }

    stripped = ops._reset_frontdoor_runtime_notice_after_compaction(
        [notice_row, bundle_row],
        session_key="web:heartbeat-notice-compaction",
        compression_stage_id="turn:t1:comp",
    )

    assert stripped == [bundle_row]


def test_events_are_not_consumed_when_nothing_is_assembled() -> None:
    """没有可投的事件 ⇒ 通知不装配、也不销账（销账只发生在正文进请求体之后）。"""
    session_key = "web:heartbeat-notice-empty"
    consumed: list[tuple[str, dict]] = []
    notice_bridge.register(
        pending_reader=lambda _key: None,
        consumed_sink=lambda key, item: consumed.append((key, item)),
    )
    ops = _notice_ops()
    base = [{"role": "user", "content": "用户这一轮的问题"}]

    assert ops._apply_frontdoor_skill_roster_notice(base, session_key=session_key) == base
    assert consumed == []


def test_event_bundle_is_not_a_section_of_the_notice() -> None:
    """事件束不再并进通知：通知只带状态各节，事件束是紧随其后的独立一行。"""
    message = build_notice_message([], memory_text="### memory delta")
    assert message is not None
    body = str(message["content"])
    assert body.startswith("[RUNTIME_NOTICE]")
    assert "[SESSION EVENTS]" not in body


def test_heartbeat_events_alone_are_enough_to_deliver_a_bundle_row() -> None:
    """只有心跳事件、没有别的新增项时也必须投一行，否则事件进不了请求体。"""
    clear_skill_roster_notice_stores()
    scope = "session:web:heartbeat-only"

    message, delivered, bundle = deliver_notice_and_bundle(
        scope,
        [],
        now="2026-12-13T00:00:00+08:00",
        heartbeat_events=_heartbeat_payload(key="task:2"),
    )

    assert delivered == []
    assert message is None
    assert bundle is not None
    assert "后台任务已完成。" in str(bundle["content"])
    assert list(notice_context_for(scope).get("heartbeat_event_keys_delivered") or []) == ["task:2"]


def test_delivered_event_keys_are_bounded_and_deduped_in_the_sidecar() -> None:
    normalized = normalize_skill_roster_notice_context(
        {"heartbeat_event_keys_delivered": ["a", " ", "a", "b", 3]}
    )
    assert normalized["heartbeat_event_keys_delivered"] == ["a", "b", "3"]

    clear_skill_roster_notice_stores()
    scope = "session:web:heartbeat-bounded"
    for index in range(300):
        deliver_for_scope(
            scope,
            [],
            now="2026-12-13T00:00:00+08:00",
            heartbeat_events=_heartbeat_payload(key=f"task:{index}"),
        )
    delivered = list(notice_context_for(scope).get("heartbeat_event_keys_delivered") or [])
    assert len(delivered) == 256
    assert delivered[0] == "task:44"
    assert delivered[-1] == "task:299"
