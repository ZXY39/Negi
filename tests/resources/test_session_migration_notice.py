"""会话迁移台账与一次性提示：投一次、销账后不重投、沙箱档措辞。"""

from __future__ import annotations

from pathlib import Path

import pytest

from g3ku.deployment import data_root as dr
from g3ku.runtime import session_migration as sm
from g3ku.runtime import skill_roster_notice as notice

SESSION_KEY = "web:ceo-migration-test"


@pytest.fixture(autouse=True)
def _data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(dr.DATA_DIR_ENV, str(tmp_path))
    dr.reset_cache()
    notice.clear_skill_roster_notice_stores()
    yield tmp_path
    dr.reset_cache()


def test_pending_marker_renders_the_new_addresses(_data_root: Path) -> None:
    sm.record_migration(
        _data_root,
        SESSION_KEY,
        source_data_root="D:\\old-project",
        faces=["transcript", "uploads"],
        domain_dir=str(_data_root / "memory" / "groups" / "g1" / "memory"),
    )

    marker = sm.pending_migration(SESSION_KEY)

    assert marker is not None
    text = sm.render_notice(SESSION_KEY, marker)
    assert "旧项目数据根：D:\\old-project" in text
    assert f"数据根：{_data_root}" in text
    assert "会话工作目录：" in text and "session-workspaces" in text
    assert "附件上传目录：" in text and "web-ceo-uploads" in text
    assert "会话临时目录：" in text
    assert "本次随包搬来的内容：会话转录、附件" in text
    assert "锚 token" in text


def test_notice_is_delivered_once_and_survives_a_compaction_reset(_data_root: Path) -> None:
    sm.record_migration(_data_root, SESSION_KEY, source_data_root="D:\\old", faces=["transcript"])
    scope = notice.session_scope_key(SESSION_KEY)
    marker = sm.pending_migration(SESSION_KEY)
    assert marker is not None

    message, _delivered, _bundle = notice.deliver_notice_and_bundle(
        scope,
        [],
        now="2026-12-20T10:00:00",
        migration_text=sm.render_notice(SESSION_KEY, marker),
    )

    assert message is not None
    body = str(message["content"])
    assert body.startswith(notice.RUNTIME_NOTICE_MARKER)
    assert notice.SESSION_MIGRATION_NOTICE_HEADING in body
    assert "D:\\old" in body
    assert sm.mark_delivered(SESSION_KEY) is True
    assert sm.pending_migration(SESSION_KEY) is None

    notice.reset_memory_cursor(scope)
    notice.reset_persona_cursor(scope)
    second, _delivered_again, _bundle_again = notice.deliver_notice_and_bundle(
        scope, [], now="2026-12-20T10:05:00"
    )
    assert second is None


def test_without_a_marker_nothing_is_announced(_data_root: Path) -> None:
    assert sm.pending_migration(SESSION_KEY) is None
    message, _delivered, _bundle = notice.deliver_notice_and_bundle(
        notice.session_scope_key(SESSION_KEY), [], now="2026-12-20T10:00:00"
    )
    assert message is None


def test_a_second_import_rearms_the_notice(_data_root: Path) -> None:
    sm.record_migration(_data_root, SESSION_KEY, faces=["transcript"])
    assert sm.mark_delivered(SESSION_KEY) is True
    assert sm.pending_migration(SESSION_KEY) is None

    sm.record_migration(
        _data_root, SESSION_KEY, source_data_root="E:\\other", faces=["transcript", "uploads"]
    )

    marker = sm.pending_migration(SESSION_KEY)
    assert marker is not None
    assert marker["delivered_at"] == ""
    assert marker["source_data_root"] == "E:\\other"


def test_a_marker_of_another_session_is_not_announced(_data_root: Path) -> None:
    sm.record_migration(_data_root, SESSION_KEY, faces=["transcript"])
    path = sm.marker_path(SESSION_KEY)
    payload = path.read_text(encoding="utf-8").replace(SESSION_KEY, "web:ceo-other")
    path.write_text(payload, encoding="utf-8")

    assert sm.pending_migration(SESSION_KEY) is None


def test_jailed_tier_says_host_paths_are_unreachable(
    _data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from g3ku.sandbox import policy as sandbox_policy

    class _Policy:
        tier = sandbox_policy.TIER_JAILED

    monkeypatch.setattr(sandbox_policy, "session_policy", lambda *args, **kwargs: _Policy())
    sm.record_migration(_data_root, SESSION_KEY, faces=["transcript"])

    text = sm.render_notice(SESSION_KEY, sm.pending_migration(SESSION_KEY) or {})

    assert "/workspace" in text
    assert "数据根在沙箱内也不可达" in text
    assert "当前是宿主执行面" not in text


def test_host_tier_points_at_the_new_addresses(_data_root: Path) -> None:
    sm.record_migration(_data_root, SESSION_KEY, faces=["transcript"])

    text = sm.render_notice(SESSION_KEY, sm.pending_migration(SESSION_KEY) or {})

    assert "当前是宿主执行面" in text
    assert "数据根在沙箱内也不可达" not in text
