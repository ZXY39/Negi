from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import g3ku.runtime.external_sessions as external_sessions
from g3ku.deployment import data_root as data_root_module
from g3ku.runtime import memory_sync_settings
from main.api import admin_rest


class _Sessions:
    def list_sessions(self):
        return [
            {"key": "web:ceo-1", "title": "本地一"},
            {"key": "internal:hidden", "title": "内部"},
        ]


class _Registry:
    def get_by_session_key(self, session_key):
        return next(
            (entry for entry in self.list_entries() if entry.session_key == session_key),
            None,
        )

    def list_entries(self):
        return [
            SimpleNamespace(
                session_key="ext:bridge:dm-third",
                bridge_id="bridge",
                external_key="qq:c2c:third",
                chat_type="dm",
                trust="third_party_dm",
                title="外部联系人",
                hidden=False,
            ),
            SimpleNamespace(
                session_key="ext:bridge:dm-owner",
                bridge_id="bridge",
                external_key="qq:c2c:owner",
                chat_type="dm",
                trust="owner",
                title="操作员私聊",
                hidden=False,
            ),
            SimpleNamespace(
                session_key="ext:bridge:group",
                bridge_id="bridge",
                external_key="qq:group:g1",
                chat_type="group",
                trust="third_party_group",
                title="测试群",
                hidden=True,
            ),
        ]


@pytest.fixture(autouse=True)
def _isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv(data_root_module.DATA_DIR_ENV, str(tmp_path / "data"))
    data_root_module.reset_cache()
    memory_sync_settings.reset_memory_sync_settings()
    fake_registry = _Registry()
    monkeypatch.setattr(
        external_sessions,
        "get_external_session_registry",
        lambda *args, **kwargs: fake_registry,
    )
    fake_agent = SimpleNamespace(
        sessions=_Sessions(),
        memory_manager=SimpleNamespace(workspace=tmp_path / "workspace"),
    )
    monkeypatch.setattr(admin_rest, "get_agent", lambda: fake_agent)
    try:
        yield tmp_path
    finally:
        memory_sync_settings.reset_memory_sync_settings()
        data_root_module.reset_cache()


def test_local_sync_catalog_defaults_and_hidden_rows(monkeypatch) -> None:
    body = asyncio.run(admin_rest.get_memory_local_sync_sessions())
    items = {item["session_key"]: item for item in body["items"]}

    # 本地会话永远读本地记忆，没有可隔离的面：清单只列外部会话。
    assert set(items) == {
        "ext:bridge:dm-third",
        "ext:bridge:dm-owner",
        "ext:bridge:group",
    }
    assert "web:ceo-1" not in items

    assert items["ext:bridge:dm-third"]["identity_label"] == "第三方私聊"
    assert items["ext:bridge:dm-third"]["default_enabled"] is False
    assert items["ext:bridge:dm-third"]["effective_enabled"] is False

    assert items["ext:bridge:dm-owner"]["identity_label"] == "操作员私聊"
    assert items["ext:bridge:dm-owner"]["default_enabled"] is True

    assert items["ext:bridge:group"]["identity_label"] == "群会话"
    assert items["ext:bridge:group"]["default_enabled"] is False
    assert items["ext:bridge:group"]["hidden"] is True


def test_local_sync_catalog_uses_recent_preview_and_activity_order(monkeypatch) -> None:
    async def _fake_previews(session_manager):
        return {
            "web:ceo-1": {
                "title": "本地最新标题",
                "preview_text": "本地最新回复",
                "updated_at": "2026-12-02T10:00:00+08:00",
            },
            "ext:bridge:dm-third": {
                "title": "私聊最新标题",
                "preview_text": "私聊最新回复",
                "updated_at": "2026-12-02T12:00:00+08:00",
            },
            "ext:bridge:dm-owner": {
                "title": "操作员私聊标题",
                "preview_text": "操作员最新回复",
                "updated_at": "2026-12-02T11:00:00+08:00",
            },
            "ext:bridge:group": {
                "title": "群最新标题",
                "preview_text": "群最新回复",
                "updated_at": "2026-12-02T09:00:00+08:00",
            },
        }

    monkeypatch.setattr(admin_rest, "_memory_local_sync_preview_map", _fake_previews)
    body = asyncio.run(admin_rest.get_memory_local_sync_sessions())
    items = body["items"]
    assert [item["session_key"] for item in items] == [
        "ext:bridge:dm-third",
        "ext:bridge:dm-owner",
        "ext:bridge:group",
    ]
    assert items[0]["title"] == "私聊最新标题"
    assert items[0]["preview_text"] == "私聊最新回复"
    assert items[0]["updated_at"] == "2026-12-02T12:00:00+08:00"
    assert items[2]["preview_text"] == "群最新回复"


def test_local_sync_batch_save_persists_audits_and_returns_effective_state(tmp_path) -> None:
    body = asyncio.run(
        admin_rest.update_memory_local_sync_sessions(
            payload={
                "items": [
                    {"session_key": "ext:bridge:dm-owner", "mode": "disabled"},
                    {"session_key": "ext:bridge:dm-third", "mode": "enabled"},
                    {"session_key": "ext:bridge:group", "mode": "inherit"},
                ]
            }
        )
    )
    items = {item["session_key"]: item for item in body["items"]}
    assert body["changed"] == 2
    assert body["audit_logged"] is True
    assert items["ext:bridge:dm-owner"]["effective_enabled"] is False
    assert items["ext:bridge:dm-owner"]["customized"] is True
    assert items["ext:bridge:dm-third"]["effective_enabled"] is True
    assert items["ext:bridge:dm-third"]["override_enabled"] is True
    assert items["ext:bridge:group"]["customized"] is False

    memory_sync_settings.reset_memory_sync_settings()
    assert memory_sync_settings.get_session_mode("ext:bridge:dm-owner") == memory_sync_settings.MODE_DISABLED
    assert (
        memory_sync_settings.effective_local_sync(
            "ext:bridge:dm-owner",
            entry=_Registry().list_entries()[1],
        )
        is False
    )
    assert (
        memory_sync_settings.effective_local_sync(
            "ext:bridge:dm-third",
            entry=_Registry().list_entries()[0],
        )
        is True
    )

    workspace = tmp_path / "workspace"
    audit_lines = (workspace / "memory" / "admin_audit.jsonl").read_text(encoding="utf-8").splitlines()
    record = json.loads(audit_lines[-1])
    assert record["action"] == "local_memory_sync_update"
    assert record["changed"] == 2
    assert "content" not in json.dumps(record)


def test_isolation_switch_records_one_passive_notice_per_real_change(monkeypatch) -> None:
    recorded: list[dict] = []

    def _record(**kwargs):
        recorded.append(dict(kwargs))

    monkeypatch.setattr(admin_rest, "_record_console_action", _record)

    asyncio.run(
        admin_rest.update_memory_local_sync_sessions(
            payload={
                "items": [
                    # owner DM 默认不隔离 -> 隔离：真切换，发一条。
                    {"session_key": "ext:bridge:dm-owner", "mode": "disabled"},
                    # 群默认已隔离 -> inherit：生效结果没变，不发通知。
                    {"session_key": "ext:bridge:group", "mode": "inherit"},
                ]
            }
        )
    )

    assert len(recorded) == 1
    entry = recorded[0]
    assert entry["category"] == "memory_scope"
    assert entry["audience"] == "all"
    assert entry["scope"] == "session:ext:bridge:dm-owner"
    assert "isolated this session from global memory" in entry["action"]
    assert "every memory change lands in this session's private memory" in entry["action"]

    # 反方向再切回来：解除隔离也发一条，措辞说回全局可读可写。
    recorded.clear()
    asyncio.run(
        admin_rest.update_memory_local_sync_sessions(
            payload={"items": [{"session_key": "ext:bridge:dm-owner", "mode": "enabled"}]}
        )
    )
    assert len(recorded) == 1
    assert "re-enabled global memory for this session" in recorded[0]["action"]

    # 同样的值再存一次：生效结果没变，不重复通知。
    recorded.clear()
    asyncio.run(
        admin_rest.update_memory_local_sync_sessions(
            payload={"items": [{"session_key": "ext:bridge:dm-owner", "mode": "enabled"}]}
        )
    )
    assert recorded == []


def test_local_sync_batch_rejects_unknown_and_invalid_without_partial_write() -> None:
    # 本地会话不在清单里，按未知会话拒绝：非外部会话无法设置隔离。
    with pytest.raises(HTTPException) as unknown:
        asyncio.run(
            admin_rest.update_memory_local_sync_sessions(
                payload={
                    "items": [
                        {"session_key": "ext:bridge:dm-owner", "mode": "disabled"},
                        {"session_key": "web:ceo-1", "mode": "enabled"},
                    ]
                }
            )
        )
    assert unknown.value.detail["code"] == "local_sync_session_unknown"
    assert memory_sync_settings.get_session_mode("ext:bridge:dm-owner") == memory_sync_settings.MODE_INHERIT

    with pytest.raises(HTTPException) as invalid:
        asyncio.run(
            admin_rest.update_memory_local_sync_sessions(
                payload={"items": [{"session_key": "ext:bridge:dm-owner", "mode": "sometimes"}]}
            )
        )
    assert invalid.value.detail["code"] == "local_sync_mode_invalid"
    assert memory_sync_settings.get_session_mode("ext:bridge:dm-owner") == memory_sync_settings.MODE_INHERIT
