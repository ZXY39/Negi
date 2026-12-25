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
    monkeypatch.setattr("g3ku.security.bootstrap.verify_unlock_password", lambda value: value == "test-secret")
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

    assert items["web:ceo-1"]["default_enabled"] is True
    assert set(items) == {
        "web:ceo-1",
        "ext:bridge:dm-third",
        "ext:bridge:dm-owner",
        "ext:bridge:group",
    }
    assert "internal:hidden" not in items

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
        "web:ceo-1",
        "ext:bridge:dm-third",
        "ext:bridge:dm-owner",
        "ext:bridge:group",
    ]
    assert items[0]["title"] == "本地最新标题"
    assert items[0]["preview_text"] == "本地最新回复"
    assert items[1]["title"] == "私聊最新标题"
    assert items[1]["preview_text"] == "私聊最新回复"
    assert items[1]["updated_at"] == "2026-12-02T12:00:00+08:00"
    assert items[3]["preview_text"] == "群最新回复"


def test_local_sync_batch_save_persists_audits_and_returns_effective_state(tmp_path) -> None:
    body = asyncio.run(
        admin_rest.update_memory_local_sync_sessions(
            payload={
                "unlock_password": "test-secret",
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
                "unlock_password": "test-secret",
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
            payload={"unlock_password": "test-secret", "items": [{"session_key": "ext:bridge:dm-owner", "mode": "enabled"}]}
        )
    )
    assert len(recorded) == 1
    assert "re-enabled global memory for this session" in recorded[0]["action"]

    # 同样的值再存一次：生效结果没变，不重复通知。
    recorded.clear()
    asyncio.run(
        admin_rest.update_memory_local_sync_sessions(
            payload={"unlock_password": "test-secret", "items": [{"session_key": "ext:bridge:dm-owner", "mode": "enabled"}]}
        )
    )
    assert recorded == []


def test_local_sync_batch_rejects_unknown_and_invalid_without_partial_write() -> None:
    # 未创建的 web: 键不能注入授权清单。
    with pytest.raises(HTTPException) as unknown:
        asyncio.run(
            admin_rest.update_memory_local_sync_sessions(
                payload={
                    "items": [
                        {"session_key": "ext:bridge:dm-owner", "mode": "disabled"},
                        {"session_key": "web:unknown", "mode": "enabled"},
                    ]
                }
            )
        )
    assert unknown.value.detail["code"] == "local_sync_session_unknown"
    assert memory_sync_settings.get_session_mode("ext:bridge:dm-owner") == memory_sync_settings.MODE_INHERIT

    with pytest.raises(HTTPException) as invalid:
        asyncio.run(
            admin_rest.update_memory_local_sync_sessions(
                payload={"unlock_password": "test-secret", "items": [{"session_key": "ext:bridge:dm-owner", "mode": "sometimes"}]}
            )
        )
    assert invalid.value.detail["code"] == "local_sync_mode_invalid"
    assert memory_sync_settings.get_session_mode("ext:bridge:dm-owner") == memory_sync_settings.MODE_INHERIT


@pytest.mark.parametrize("password", ["", "wrong"])
@pytest.mark.parametrize("mode", ["disabled", "inherit"])
async def test_local_isolation_change_requires_password(password, mode, tmp_path):
    key = "web:ceo-1"
    initial = "disabled" if mode == "inherit" else "inherit"
    memory_sync_settings.set_session_mode(key, initial)
    with pytest.raises(HTTPException) as error:
        await admin_rest.update_memory_local_sync_sessions(
            {"items": [{"session_key": key, "mode": mode}], "unlock_password": password}
        )
    assert error.value.detail["code"] == ("unlock_password_invalid" if password else "unlock_password_required")
    assert memory_sync_settings.get_session_mode(key) == initial
    assert not (tmp_path / "workspace/memory/admin_audit.jsonl").exists()


async def test_local_toggle_uses_same_settings_and_never_logs_password(tmp_path):
    key = "web:ceo-1"
    for mode, enabled in (("disabled", False), ("inherit", True)):
        await admin_rest.update_memory_local_sync_sessions({
            "items": [{"session_key": key, "mode": mode}], "unlock_password": "test-secret",
        })
        rows = (await admin_rest.get_memory_local_sync_sessions(session_key=key))["items"]
        assert len(rows) == 1
        assert rows[0]["session_kind"] == "local"
        assert rows[0]["effective_enabled"] is enabled
        assert memory_sync_settings.effective_local_sync(key) is enabled
    audit = (tmp_path / "workspace/memory/admin_audit.jsonl").read_text(encoding="utf8")
    assert "test-secret" not in audit and "unlock_password" not in audit


def test_draft_password_precedes_session_creation_and_isolation_precedes_publication(monkeypatch):
    from g3ku.runtime.api import ceo_sessions

    created = []
    store = SimpleNamespace(set_active_session_id=lambda key: None)
    monkeypatch.setattr(ceo_sessions, "_sessions", lambda: (None, _Sessions(), None, store))
    monkeypatch.setattr(ceo_sessions, "_build_catalog", lambda *args, **kwargs: {})
    monkeypatch.setattr(ceo_sessions, "store_ceo_catalog_cache", lambda *args: None)
    monkeypatch.setattr(ceo_sessions, "_publish_ceo_sessions_snapshot", lambda *args, **kwargs: None)

    def create(manager, *, session_id, title):
        assert memory_sync_settings.is_global_memory_isolated(session_id)
        created.append(session_id)
        return SimpleNamespace(key=session_id)

    monkeypatch.setattr(ceo_sessions, "create_web_ceo_session", create)
    payload = {"isolate_memory": True, "unlock_password": "wrong"}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ceo_sessions.create_ceo_session(payload))
    assert exc.value.status_code == 403
    assert not created
    payload["unlock_password"] = "test-secret"
    result = asyncio.run(ceo_sessions.create_ceo_session(payload))
    assert created == [result["active_session_id"]]
    assert not memory_sync_settings.is_global_memory_isolated("web:shared")
