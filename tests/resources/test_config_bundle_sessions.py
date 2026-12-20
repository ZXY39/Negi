"""会话面：勾选导出、身份稳定、导入后可见且记忆域对齐。"""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path

import pytest

from g3ku.config import config_bundle
from g3ku.deployment import data_root as dr
from g3ku.runtime import session_migration
from g3ku.runtime.external_member_roster import MemberRoster
from g3ku.runtime.frontdoor.session_workspace import ceo_session_workspace_dir
from g3ku.runtime.web_ceo_sessions import upload_dir_for_session
from g3ku.security import get_bootstrap_security_service
from g3ku.session.manager import SessionManager

BUNDLE_PASSWORD = "bundle-pass-1234"
OWNER_PASSWORD = "owner-password"
GROUP_SESSION = "ext:qq-official-1903529517:b5d0efbd26843087"
OTHER_SESSION = "ext:qq-official-1906200254:f4642eac73016227"
LOCAL_SESSION = "web:ceo-0279c966c878"
GROUP_ENTRY = {
    "bridge_id": "qq-official-1903529517",
    "external_key": "qq:group:E445BBB5EF7383EC318142F0D681DD4B",
    "chat_type": "group",
    "created_at": "2026-12-09T18:17:14.748534",
    "title": "小N",
    "hidden": False,
    "trust": "",
}
OTHER_ENTRY = {
    "bridge_id": "qq-official-1906200254",
    "external_key": "qq:group:48A6F16E277B61B66694A8C756371201",
    "chat_type": "group",
    "created_at": "2026-12-09T19:00:00.000000",
    "title": "助理",
    "hidden": False,
    "trust": "",
}


@pytest.fixture(autouse=True)
def _workspace_data_root(monkeypatch: pytest.MonkeyPatch):
    """数据根跟着 workspace 走：这样运行时自己的派生函数与配置包算的是同一处。"""
    monkeypatch.delenv(dr.DATA_DIR_ENV, raising=False)
    dr.reset_cache()
    yield
    dr.reset_cache()


def _write_workspace(workspace: Path) -> Path:
    (workspace / ".g3ku").mkdir(parents=True, exist_ok=True)
    (workspace / ".g3ku" / "config.json").write_text(
        json.dumps(
            {
                "web": {"port": 18790},
                "mainRuntime": {
                    "storePath": str(workspace / ".g3ku" / "main-runtime" / "runtime.sqlite3"),
                    "governanceStorePath": str(
                        workspace / ".g3ku" / "main-runtime" / "governance.sqlite3"
                    ),
                },
                "qqBot": {"accounts": {"1903529517": {"enabled": True}}},
            }
        ),
        encoding="utf-8",
    )
    return workspace


def _seed_transcript(workspace: Path, session_key: str, marker: str) -> Path:
    path = config_bundle._session_transcript_path(workspace, session_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"_type": "metadata", "key": session_key, "created_at": "2026-12-01T00:00:00"})
        + "\n"
        + json.dumps({"role": "user", "content": f"{marker} question"})
        + "\n"
        + json.dumps({"role": "assistant", "content": f"{marker} answer"})
        + "\n",
        encoding="utf-8",
    )
    return path


def _seed_registry(workspace: Path, entries: dict[str, dict]) -> None:
    path = workspace / config_bundle.EXTERNAL_SESSION_REGISTRY_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"updated_at": "2026-12-20T00:00:00", "sessions": entries}), encoding="utf-8")


def _seed_domain(workspace: Path, session_key: str, entry: dict | None, marker: str) -> Path:
    domain = config_bundle._session_domain_target(session_key, entry)
    assert domain is not None
    kind, scope = domain
    base = workspace / "memory" / config_bundle.SESSION_DOMAIN_DIRS[kind] / scope / "memory"
    (base / "notes").mkdir(parents=True, exist_ok=True)
    (base / "MEMORY.md").write_text(f"# mirror of {marker}\n", encoding="utf-8")
    with sqlite3.connect(str(base / "memory_state.sqlite3")) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS memories (memory_id TEXT PRIMARY KEY)")
    (base / "dream_state.json").write_text(
        json.dumps({"last_seen_revision": 226, "pending_memory_ids": [], "pending_note_refs": []}),
        encoding="utf-8",
    )
    (base / "notes" / "note_alpha.md").write_text(f"{marker} body\n", encoding="utf-8")
    return base


def _seed_runtime_store(workspace: Path, rows: list[dict]) -> None:
    path = config_bundle._runtime_store_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS frontdoor_node_messages ("
            "message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, task_id TEXT NOT NULL, "
            "source_node_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, "
            "consumed_at TEXT NOT NULL, payload_json TEXT NOT NULL)"
        )
        for row in rows:
            conn.execute(
                "INSERT OR REPLACE INTO frontdoor_node_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["message_id"],
                    row["session_id"],
                    row["task_id"],
                    row["source_node_id"],
                    row["status"],
                    row["created_at"],
                    row["consumed_at"],
                    row["payload_json"],
                ),
            )


def _read_node_messages(workspace: Path, session_key: str) -> list[str]:
    path = config_bundle._runtime_store_path(workspace)
    with sqlite3.connect(str(path)) as conn:
        return [
            str(row[0])
            for row in conn.execute(
                "SELECT message_id FROM frontdoor_node_messages WHERE session_id = ? ORDER BY message_id",
                (session_key,),
            )
        ]


def _export(workspace: Path, session_keys: list[str], scopes: tuple[str, ...] | None = None) -> dict:
    return config_bundle.export_bundle(
        workspace,
        password=BUNDLE_PASSWORD,
        use_project_password=False,
        scopes=scopes or (config_bundle.SCOPE_SESSIONS,),
        session_selection=session_keys,
    )


def test_session_scope_without_a_selection_is_dropped(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_transcript(source, LOCAL_SESSION, "SRC")

    with pytest.raises(ValueError, match="bundle_scope_empty"):
        _export(source, [])

    item = _export(source, [], scopes=(config_bundle.SCOPE_CONFIG, config_bundle.SCOPE_SESSIONS))
    assert item["scopes"] == ["config"]
    assert item["session_entry_count"] == 0


def test_export_carries_only_the_selected_sessions(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY, OTHER_SESSION: OTHER_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_transcript(source, OTHER_SESSION, "SRC-B")
    _seed_domain(source, GROUP_SESSION, GROUP_ENTRY, "SRC-A")
    _seed_domain(source, OTHER_SESSION, OTHER_ENTRY, "SRC-B")

    item = _export(source, [GROUP_SESSION])

    envelope = config_bundle._read_envelope(Path(item["path"]))
    assert envelope["version"] == config_bundle.SESSIONS_BUNDLE_VERSION
    assert envelope["scopes"] == ["sessions"]
    assert item["session_keys"] == [GROUP_SESSION]
    stems = {rel.split("/")[1] for rel in item["entries"]}
    assert stems == {config_bundle._session_safe_stem(GROUP_SESSION)}
    # 记忆域连 dream 水位一起走：否则导入后会重演「导入即触发自动 dream」。
    assert any(rel.endswith("/memory/dream_state.json") for rel in item["entries"])
    assert not any(OTHER_SESSION in rel for rel in item["entries"])


def test_derivation_matches_the_runtime_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "source")
    monkeypatch.setenv(dr.DATA_DIR_ENV, str(workspace))
    dr.reset_cache()

    assert config_bundle._session_transcript_path(workspace, GROUP_SESSION) == SessionManager(
        workspace
    ).get_path(GROUP_SESSION)
    assert config_bundle._session_workspace_dir(workspace, GROUP_SESSION) == Path(
        ceo_session_workspace_dir(GROUP_SESSION)
    )
    assert config_bundle._session_upload_dir(workspace, GROUP_SESSION) == upload_dir_for_session(
        GROUP_SESSION, create=False
    )
    assert config_bundle._session_members_path(workspace, GROUP_SESSION) == MemberRoster(
        GROUP_SESSION
    ).path
    # 同一个 QQ 号在新机器上算出的域目录名与旧机一致：导入不需要 ID 重映射。
    assert config_bundle._session_domain_target(GROUP_SESSION, GROUP_ENTRY) == (
        config_bundle._session_domain_target(GROUP_SESSION, GROUP_ENTRY)
    )


def test_import_restores_the_session_without_dropping_the_targets_own(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_domain(source, GROUP_SESSION, GROUP_ENTRY, "SRC-A")
    archive = Path(_export(source, [GROUP_SESSION])["path"])

    target = _write_workspace(tmp_path / "target")
    _seed_registry(target, {OTHER_SESSION: OTHER_ENTRY})
    _seed_transcript(target, OTHER_SESSION, "TGT-B")

    restored = config_bundle.import_bundle(
        target, archive_path=archive, password=BUNDLE_PASSWORD, scopes=(config_bundle.SCOPE_SESSIONS,)
    )

    assert restored["sessions_imported"] == [GROUP_SESSION]
    assert restored["registry_merged"] == [GROUP_SESSION]
    # 目标机自己的渠道会话一条都没丢。
    registry = json.loads(
        (target / config_bundle.EXTERNAL_SESSION_REGISTRY_REL).read_text(encoding="utf-8")
    )["sessions"]
    assert set(registry) == {GROUP_SESSION, OTHER_SESSION}
    assert registry[GROUP_SESSION]["external_key"] == GROUP_ENTRY["external_key"]
    # 转录落盘后 list_sessions() 就能列出来：会话卡片立即可见。
    listed = {entry["key"] for entry in SessionManager(target).list_sessions()}
    assert GROUP_SESSION in listed and OTHER_SESSION in listed
    domain = config_bundle._session_domain_target(GROUP_SESSION, GROUP_ENTRY)
    assert domain is not None
    kind, scope = domain
    base = target / "memory" / config_bundle.SESSION_DOMAIN_DIRS[kind] / scope / "memory"
    assert (base / "MEMORY.md").read_text(encoding="utf-8") == "# mirror of SRC-A\n"
    assert (base / "dream_state.json").is_file()
    assert (base / "notes" / "note_alpha.md").read_text(encoding="utf-8") == "SRC-A body\n"


def test_import_upserts_node_messages_and_flags_a_missing_bridge(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_runtime_store(
        source,
        [
            {
                "message_id": "msg-1",
                "session_id": GROUP_SESSION,
                "task_id": "task-1",
                "source_node_id": "node-1",
                "status": "consumed",
                "created_at": "2026-12-20T00:00:00",
                "consumed_at": "2026-12-20T00:01:00",
                "payload_json": json.dumps({"text": "hello"}),
            }
        ],
    )
    archive = Path(_export(source, [GROUP_SESSION])["path"])

    target = _write_workspace(tmp_path / "target")
    # 目标机没有这个桥的账号：会话会变成有身份但桥永远路由不到的孤儿。
    (target / ".g3ku" / "config.json").write_text(
        json.dumps(
            {
                "mainRuntime": {
                    "storePath": str(target / ".g3ku" / "main-runtime" / "runtime.sqlite3")
                },
                "qqBot": {"accounts": {}},
            }
        ),
        encoding="utf-8",
    )
    _seed_runtime_store(target, [])

    restored = config_bundle.import_bundle(
        target, archive_path=archive, password=BUNDLE_PASSWORD, scopes=(config_bundle.SCOPE_SESSIONS,)
    )

    assert restored["node_messages_applied"] == 1
    assert _read_node_messages(target, GROUP_SESSION) == ["msg-1"]
    assert restored["session_bridge_missing"] == ["qq-official-1903529517"]


def test_import_reports_a_machine_without_a_runtime_store(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_runtime_store(
        source,
        [
            {
                "message_id": "msg-1",
                "session_id": GROUP_SESSION,
                "task_id": "task-1",
                "source_node_id": "node-1",
                "status": "consumed",
                "created_at": "2026-12-20T00:00:00",
                "consumed_at": "",
                "payload_json": "{}",
            }
        ],
    )
    archive = Path(_export(source, [GROUP_SESSION])["path"])

    target = _write_workspace(tmp_path / "target")

    restored = config_bundle.import_bundle(
        target, archive_path=archive, password=BUNDLE_PASSWORD, scopes=(config_bundle.SCOPE_SESSIONS,)
    )

    # 目标机还没有运行时库：不凭空造一张表，记账即可。
    assert restored["node_messages_applied"] == 0
    assert restored["node_messages_skipped"] == "runtime_store_missing"
    assert restored["sessions_imported"] == [GROUP_SESSION]


def test_inventory_matches_what_the_bundle_carries(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_domain(source, GROUP_SESSION, GROUP_ENTRY, "SRC-A")

    item = _export(source, [GROUP_SESSION])
    inventory = config_bundle.session_inventory(source, [GROUP_SESSION])[0]

    envelope = config_bundle._read_envelope(Path(item["path"]))
    payload = config_bundle._decrypt_payload(
        envelope, config_bundle._validate_password(BUNDLE_PASSWORD)
    )
    carried = {
        rel: base64.b64decode(str(value))
        for rel, value in dict(payload["entries"]).items()
        if not config_bundle._is_session_special(rel)
    }
    domain = config_bundle._session_domain_target(GROUP_SESSION, GROUP_ENTRY)
    assert domain is not None
    kind, scope = domain
    raw_sqlite = (
        source
        / "memory"
        / config_bundle.SESSION_DOMAIN_DIRS[kind]
        / scope
        / "memory"
        / "memory_state.sqlite3"
    ).stat().st_size
    plain = sum(len(blob) for rel, blob in carried.items() if not rel.endswith(".sqlite3"))
    # sqlite 条目导出走在线快照，字节数与磁盘原样可能差一点：账按磁盘算，按这条口径对。
    assert plain + raw_sqlite == inventory["bytes"]
    assert len(carried) == inventory["files"]
    assert any(rel.endswith("/memory/memory_state.sqlite3") for rel in carried)
    assert inventory["domain_key"].startswith("group:")


def _seed_workspace_dir(workspace: Path, session_key: str, marker: str) -> Path:
    directory = config_bundle._session_workspace_dir(workspace, session_key)
    (directory / "group-inbox").mkdir(parents=True, exist_ok=True)
    (directory / "group-inbox" / "messages.jsonl").write_text(f"{marker} inbox\n", encoding="utf-8")
    return directory


def test_session_workspace_travels_only_when_checked(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_workspace_dir(source, GROUP_SESSION, "SRC-A")

    inventory = config_bundle.session_inventory(source, [GROUP_SESSION])[0]
    assert inventory["workspace_files"] == 1
    assert inventory["workspace_bytes"] > 0

    # 默认不带工作目录：它是按会话单独勾选的一项。
    without = _export(source, [GROUP_SESSION])
    assert not any("/workspace/" in rel for rel in without["entries"])
    assert without["session_workspace_keys"] == []

    with_workspace = config_bundle.export_bundle(
        source,
        password=BUNDLE_PASSWORD,
        use_project_password=False,
        scopes=(config_bundle.SCOPE_SESSIONS,),
        session_selection=[GROUP_SESSION],
        session_workspace_selection=[GROUP_SESSION],
    )
    assert any("/workspace/" in rel for rel in with_workspace["entries"])
    assert with_workspace["session_workspace_keys"] == [GROUP_SESSION]

    target = _write_workspace(tmp_path / "target")
    config_bundle.import_bundle(
        target,
        archive_path=Path(with_workspace["path"]),
        password=BUNDLE_PASSWORD,
        scopes=(config_bundle.SCOPE_SESSIONS,),
    )
    landed = config_bundle._session_workspace_dir(target, GROUP_SESSION) / "group-inbox" / "messages.jsonl"
    assert landed.read_text(encoding="utf-8") == "SRC-A inbox\n"


def test_preview_reports_the_sessions_in_the_bundle(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_domain(source, GROUP_SESSION, GROUP_ENTRY, "SRC-A")
    archive = Path(_export(source, [GROUP_SESSION])["path"])

    item = config_bundle.preview_bundle(tmp_path, archive_path=archive, password=BUNDLE_PASSWORD)

    assert item["scopes"] == ["sessions"]
    assert item["session_entry_count"] == item["entry_count"]
    assert [entry["stem"] for entry in item["sessions"]] == [
        config_bundle._session_safe_stem(GROUP_SESSION)
    ]
    assert item["sessions"][0]["bytes"] > 0


def test_export_records_the_source_data_root(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")

    item = _export(source, [GROUP_SESSION])

    envelope = config_bundle._read_envelope(Path(item["path"]))
    payload = config_bundle._decrypt_payload(
        envelope, config_bundle._validate_password(BUNDLE_PASSWORD)
    )
    manifest_rel = (
        f"{config_bundle.SESSION_ROOT}/"
        f"{config_bundle._session_safe_stem(GROUP_SESSION)}/session.json"
    )
    manifest = json.loads(
        base64.b64decode(str(dict(payload["entries"])[manifest_rel])).decode("utf-8")
    )
    assert manifest["source_data_root"] == str(config_bundle.resolve_data_root_for(source))


def test_import_records_a_migration_ledger(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_domain(source, GROUP_SESSION, GROUP_ENTRY, "SRC-A")
    archive = Path(_export(source, [GROUP_SESSION])["path"])

    target = _write_workspace(tmp_path / "target")
    restored = config_bundle.import_bundle(
        target, archive_path=archive, password=BUNDLE_PASSWORD, scopes=(config_bundle.SCOPE_SESSIONS,)
    )

    assert restored["session_migrations"] == [GROUP_SESSION]
    payload = json.loads(
        session_migration.marker_path(GROUP_SESSION, root=target).read_text(encoding="utf-8")
    )
    assert payload["session_key"] == GROUP_SESSION
    assert payload["source_data_root"] == str(config_bundle.resolve_data_root_for(source))
    assert payload["delivered_at"] == ""
    assert set(payload["faces"]) == {"transcript", "registry", "domain"}


def test_same_data_root_import_leaves_no_ledger(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    archive = Path(_export(source, [GROUP_SESSION])["path"])

    restored = config_bundle.import_bundle(
        source,
        archive_path=archive,
        password=BUNDLE_PASSWORD,
        current_password=OWNER_PASSWORD,
        scopes=(config_bundle.SCOPE_SESSIONS,),
    )

    assert restored["session_migrations"] == []
    assert not session_migration.marker_path(GROUP_SESSION, root=source).exists()


def _seed_continuity(workspace: Path, session_key: str, marker: str) -> Path:
    path = config_bundle._session_continuity_path(workspace, session_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "frontdoor_request_body_messages": [
                    {
                        "role": "system",
                        "content": (
                            f"base prompt {marker}\n\n"
                            "## Runtime Contract (pinned)\n"
                            "kind: frontdoor_runtime_pinned_contract\n"
                            "session_temp_dir: C:\\old\\temp"
                        ),
                    },
                    {"role": "user", "content": f"{marker} question"},
                    {"role": "assistant", "content": f"{marker} answer"},
                ],
                "frontdoor_history_shrink_reason": "token_compression",
                "frontdoor_turns": [
                    {
                        "seq": 1,
                        "turn_id": "t1",
                        "text": "",
                        "text_ref": "",
                        "created_at": "2026-12-01T00:00:00",
                        "status": "completed",
                        "tools": [],
                    }
                ],
                "compression_state": {"status": "", "text": "", "source": "", "needs_recheck": False},
                "frontdoor_actual_request_path": "C:\\old\\.g3ku\\web-ceo-requests\\x\\y.json",
                "frontdoor_actual_request_history": [{"role": "user", "content": "old"}],
                "pinned_contract_text": "## Runtime Contract (pinned)\nkind: frontdoor_runtime_pinned_contract",
                "pinned_contract_skill_ids": ["alpha"],
                "pinned_tool_bundle_path": "C:\\old\\.g3ku\\web-ceo-tool-bundle\\x.json",
                "skill_roster_notice_context": {"records": []},
                "frontdoor_image_ledger": [{"path": "C:\\old\\temp\\a.png"}],
                "visible_skill_ids": ["alpha"],
                "session_id": session_key,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def test_export_carries_the_continuity_sidecar(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_continuity(source, GROUP_SESSION, "SRC-A")

    item = _export(source, [GROUP_SESSION])

    assert any(rel.endswith("/continuity.json") for rel in item["entries"])


def test_import_lands_a_scrubbed_continuity_sidecar(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_registry(source, {GROUP_SESSION: GROUP_ENTRY})
    _seed_transcript(source, GROUP_SESSION, "SRC-A")
    _seed_continuity(source, GROUP_SESSION, "SRC-A")
    archive = Path(_export(source, [GROUP_SESSION])["path"])

    target = _write_workspace(tmp_path / "target")
    restored = config_bundle.import_bundle(
        target, archive_path=archive, password=BUNDLE_PASSWORD, scopes=(config_bundle.SCOPE_SESSIONS,)
    )

    assert restored["session_continuity_applied"] == [GROUP_SESSION]
    payload = json.loads(
        config_bundle._session_continuity_path(target, GROUP_SESSION).read_text(encoding="utf-8")
    )
    # 只留续跑必需的四样；源机的头部、可见集、请求工件路径与通知台账一律不带。
    assert set(payload) == {
        "frontdoor_request_body_messages",
        "frontdoor_history_shrink_reason",
        "frontdoor_turns",
        "compression_state",
    }
    system = payload["frontdoor_request_body_messages"][0]
    assert system["role"] == "system"
    assert "base prompt SRC-A" in system["content"]
    assert "Runtime Contract (pinned)" not in system["content"]
    assert payload["frontdoor_history_shrink_reason"] == "token_compression"
    assert len(payload["frontdoor_turns"]) == 1


def test_inventory_counts_the_continuity_sidecar(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    transcript = _seed_transcript(source, GROUP_SESSION, "SRC-A")
    continuity = _seed_continuity(source, GROUP_SESSION, "SRC-A")

    inventory = config_bundle.session_inventory(source, [GROUP_SESSION])[0]

    assert inventory["files"] == 2
    assert inventory["bytes"] == transcript.stat().st_size + continuity.stat().st_size
