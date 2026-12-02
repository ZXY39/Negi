from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from g3ku.deployment import data_root as data_root_module
from g3ku.runtime import memory_sync_settings as settings


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv(data_root_module.DATA_DIR_ENV, str(tmp_path))
    data_root_module.reset_cache()
    settings.reset_memory_sync_settings()
    try:
        yield tmp_path
    finally:
        settings.reset_memory_sync_settings()
        data_root_module.reset_cache()


def _entry(*, chat_type="dm", trust="third_party_dm", external_key="qq:c2c:peer"):
    return SimpleNamespace(
        chat_type=chat_type,
        trust=trust,
        external_key=external_key,
        session_key="ext:bridge:session",
    )


def test_identity_default_matrix() -> None:
    assert settings.session_kind("web:local") == settings.KIND_LOCAL
    assert settings.default_local_sync("web:local") is True

    owner_dm = _entry(trust="owner")
    assert settings.session_kind("ext:bridge:session", entry=owner_dm) == settings.KIND_DM
    assert settings.default_local_sync("ext:bridge:session", entry=owner_dm) is True

    third_party = _entry(trust="third_party_dm")
    assert settings.default_local_sync("ext:bridge:session", entry=third_party) is False

    group = _entry(chat_type="group", trust="third_party_group", external_key="qq:group:g")
    assert settings.session_kind("ext:bridge:session", entry=group) == settings.KIND_GROUP
    assert settings.default_local_sync("ext:bridge:session", entry=group) is False


def test_unregistered_external_dm_is_fail_closed() -> None:
    assert settings.default_local_sync("ext:missing:session") is False


def test_explicit_override_survives_identity_change(tmp_path) -> None:
    key = "ext:bridge:session"
    settings.set_session_mode(key, settings.MODE_ENABLED)
    assert settings.effective_local_sync(key, entry=_entry(trust="third_party_dm")) is True
    assert settings.effective_local_sync(key, entry=_entry(trust="owner")) is True

    settings.set_session_mode(key, settings.MODE_DISABLED)
    assert settings.effective_local_sync(key, entry=_entry(trust="owner")) is False
    assert settings.effective_local_sync(key, entry=_entry(trust="third_party_dm")) is False


def test_inherit_follows_identity_and_removes_disk_override(tmp_path) -> None:
    key = "ext:bridge:session"
    settings.set_session_mode(key, settings.MODE_ENABLED)
    settings.set_session_mode(key, settings.MODE_INHERIT)

    assert settings.get_session_mode(key) == settings.MODE_INHERIT
    payload = json.loads((tmp_path / "memory" / "local-sync.json").read_text(encoding="utf-8"))
    assert payload["sessions"] == {}
    assert settings.effective_local_sync(key, entry=_entry(trust="third_party_dm")) is False


def test_overrides_reload_from_disk(tmp_path) -> None:
    key = "web:ceo-1"
    settings.set_session_mode(key, settings.MODE_DISABLED)
    settings.reset_memory_sync_settings()

    assert settings.get_session_mode(key) == settings.MODE_DISABLED
    assert settings.effective_local_sync(key) is False
    assert settings.list_overrides() == {key: settings.MODE_DISABLED}
    assert (tmp_path / "memory" / "local-sync.json").is_file()


def test_corrupt_store_falls_back_to_identity_defaults(tmp_path) -> None:
    path = tmp_path / "memory" / "local-sync.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    assert settings.get_session_mode("web:ceo-1") == settings.MODE_INHERIT
    assert settings.effective_local_sync("web:ceo-1") is True
    assert settings.effective_local_sync("ext:bridge:session", entry=_entry()) is False


def test_invalid_mode_and_empty_key_are_rejected() -> None:
    with pytest.raises(ValueError, match="local_sync_mode_invalid"):
        settings.set_session_mode("web:ceo-1", "sometimes")
    with pytest.raises(ValueError, match="session_key_required"):
        settings.set_session_mode("", settings.MODE_ENABLED)
