"""配置包的权限策略面：策略随勾选的资源走，数据根里的派生状态不进包也不被写。"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from g3ku.config import config_bundle
from g3ku.deployment import data_root as dr
from g3ku.security import get_bootstrap_security_service
from main.governance.models import SkillResourceRecord, ToolRecord
from main.governance.store import GovernanceStore

BUNDLE_PASSWORD = "bundle-pass-1234"
OWNER_PASSWORD = "owner-password"
MODE_KEY = "ceo_frontdoor_regulatory_mode_enabled"
WHITELIST_KEY = "ceo_frontdoor_tool_review_whitelist"


@pytest.fixture(autouse=True)
def _no_env_data_root(monkeypatch: pytest.MonkeyPatch):
    """conftest 把 G3KU_DATA_DIR 钉在用例 tmp；这里要验的是「落点跟着各自的 workspace 走」。"""
    monkeypatch.delenv(dr.DATA_DIR_ENV, raising=False)
    dr.reset_cache()
    yield
    dr.reset_cache()


def _governance_path(workspace: Path) -> Path:
    return workspace / ".g3ku" / "main-runtime" / "governance.sqlite3"


def _write_workspace(workspace: Path, *, port: int) -> Path:
    (workspace / ".g3ku").mkdir(parents=True, exist_ok=True)
    # 绝对路径写死：源机与目标机各自的活治理库不能靠数据根回退撞到同一份。
    (workspace / ".g3ku" / "config.json").write_text(
        json.dumps(
            {
                "web": {"port": port},
                "mainRuntime": {"governanceStorePath": str(_governance_path(workspace))},
            }
        ),
        encoding="utf-8",
    )
    return workspace


def _seed_resource(workspace: Path, kind: str, resource_id: str) -> Path:
    directory = workspace / kind / resource_id
    (directory / "scripts").mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md" if kind == "skills" else directory / "resource.yaml").write_text(
        f"{resource_id} main\n", encoding="utf-8"
    )
    (directory / "scripts" / "run.py").write_text(f"# {resource_id}\n", encoding="utf-8")
    return directory


def _seed_governance(
    workspace: Path,
    *,
    mode: str = "",
    whitelist: list[str] | None = None,
    skills: dict[str, dict] | None = None,
    tools: dict[str, dict] | None = None,
) -> None:
    store = GovernanceStore(_governance_path(workspace))
    try:
        if mode:
            store.set_meta(MODE_KEY, mode)
        if whitelist is not None:
            store.set_meta(WHITELIST_KEY, json.dumps(whitelist))
        for skill_id, fields in dict(skills or {}).items():
            store.upsert_skill_resource(
                SkillResourceRecord(
                    skill_id=skill_id,
                    display_name=skill_id,
                    description="seeded",
                    source_path=str(workspace / "skills" / skill_id),
                    skill_doc_path=str(workspace / "skills" / skill_id / "SKILL.md"),
                    **fields,
                ),
                updated_at="2026-12-20T00:00:00+08:00",
            )
        for tool_id, fields in dict(tools or {}).items():
            store.upsert_tool(
                ToolRecord(
                    tool_id=tool_id,
                    display_name=tool_id,
                    description="seeded",
                    source_path=str(workspace / "tools" / tool_id),
                    **fields,
                ),
                updated_at="2026-12-20T00:00:00+08:00",
            )
    finally:
        store.close()


def _read_record(workspace: Path, table: str, id_field: str, resource_id: str) -> dict:
    store = GovernanceStore(_governance_path(workspace))
    try:
        rows = (
            store.list_skill_resources() if table == "skills" else store.list_tools()
        )
        for record in rows:
            if str(getattr(record, id_field)) == resource_id:
                return record.model_dump()
    finally:
        store.close()
    raise AssertionError(f"{table} row {resource_id} not found")


def _read_meta(workspace: Path, key: str) -> str | None:
    store = GovernanceStore(_governance_path(workspace))
    try:
        return store.get_meta(key)
    finally:
        store.close()


def _export(workspace: Path, scopes: tuple[str, ...], **kwargs) -> dict:
    return config_bundle.export_bundle(
        workspace,
        password=BUNDLE_PASSWORD,
        use_project_password=False,
        scopes=scopes,
        **kwargs,
    )


def _decode_policy(encoded: str) -> dict:
    return json.loads(base64.b64decode(encoded).decode("utf-8"))


def test_retired_config_entries_are_recognised() -> None:
    assert config_bundle._is_retired_config_entry(".g3ku/resources.state.json")
    assert config_bundle._is_retired_config_entry(".g3ku/main-runtime/governance.sqlite3")
    assert config_bundle._is_retired_config_entry(".g3ku/main-runtime/runtime.sqlite3")
    assert not config_bundle._is_retired_config_entry(".g3ku/config.json")
    assert not config_bundle._is_retired_config_entry(".g3ku/llm-config/index.json")


def test_export_leaves_governance_and_resource_state_out_of_the_bundle(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source", port=18790)
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_governance(source, mode="true")
    (source / ".g3ku" / "resources.state.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")
    governance_before = _governance_path(source).read_bytes()
    state_before = (source / ".g3ku" / "resources.state.json").read_bytes()

    item = _export(source, (config_bundle.SCOPE_CONFIG,))

    assert not any(rel.startswith(".g3ku/main-runtime/") for rel in item["entries"])
    assert ".g3ku/resources.state.json" not in item["entries"]
    assert config_bundle.GOVERNANCE_POLICY_KEY in item["entries"]
    # 导出只读打开活治理库：既不搬走也不改写它。
    assert _governance_path(source).read_bytes() == governance_before
    assert (source / ".g3ku" / "resources.state.json").read_bytes() == state_before


def test_policy_entry_follows_the_resource_selection(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source", port=18790)
    _seed_governance(
        source,
        mode="true",
        whitelist=["tool_a"],
        skills={
            "skill_a": {"enabled": False, "allowed_roles": ["ceo"], "risk_level": "high"},
            "skill_b": {"enabled": True, "allowed_roles": ["execution"]},
        },
        tools={
            "tool_a": {"enabled": False, "allowed_roles": ["inspection"]},
            "tool_b": {"enabled": True, "allowed_roles": ["ceo"]},
            "memory_update": {"enabled": True, "allowed_roles": ["ceo"]},
        },
    )

    encoded = config_bundle._collect_governance_policy(
        source,
        selection={"skills": ["skill_a"], "tools": ["tool_a", "memory_update"]},
        with_resources=True,
    )

    policy = _decode_policy(encoded)
    assert policy["meta"] == {MODE_KEY: "true", WHITELIST_KEY: json.dumps(["tool_a"])}
    assert set(policy["skills"]) == {"skill_a"}
    assert policy["skills"]["skill_a"]["enabled"] is False
    assert policy["skills"]["skill_a"]["allowed_roles"] == ["ceo"]
    assert policy["skills"]["skill_a"]["risk_level"] == "high"
    assert set(policy["tools"]) == {"tool_a", "memory_update"}
    # 权限派生工具的角色不是可编辑维度：搬过去也会被下一次刷新覆盖。
    assert "allowed_roles" not in policy["tools"]["memory_update"]
    assert policy["tools"]["tool_a"]["allowed_roles"] == ["inspection"]


def test_policy_entry_is_absent_without_a_governance_store(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source", port=18790)

    assert (
        config_bundle._collect_governance_policy(
            source, selection={"skills": [], "tools": []}, with_resources=False
        )
        is None
    )


def test_import_overrides_the_targets_policy_for_checked_resources(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source", port=18790)
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    for kind, resource_id in (("skills", "skill_a"), ("tools", "tool_a")):
        _seed_resource(source, kind, resource_id)
    _seed_governance(
        source,
        mode="true",
        whitelist=["tool_a"],
        skills={"skill_a": {"enabled": False, "allowed_roles": ["ceo"]}},
        tools={"tool_a": {"enabled": False, "allowed_roles": ["inspection"]}},
    )

    archive = Path(
        _export(
            source,
            (config_bundle.SCOPE_CONFIG, config_bundle.SCOPE_RESOURCES),
            resource_selection={"skills": ["skill_a"], "tools": ["tool_a"]},
        )["path"]
    )

    target = _write_workspace(tmp_path / "target", port=19001)
    _seed_resource(target, "skills", "skill_a")
    _seed_resource(target, "tools", "tool_a")
    _seed_governance(
        target,
        mode="false",
        whitelist=["tool_a"],
        skills={"skill_a": {"enabled": True, "allowed_roles": ["execution"]}},
        tools={"tool_a": {"enabled": True, "allowed_roles": ["ceo"]}},
    )
    target_state = (target / ".g3ku" / "resources.state.json")
    target_state.write_text(json.dumps({"skills": {"skill_a": {"enabled": True}}}), encoding="utf-8")
    state_before = target_state.read_bytes()

    restored = config_bundle.import_bundle(
        target,
        archive_path=archive,
        password=BUNDLE_PASSWORD,
        scopes=(config_bundle.SCOPE_CONFIG, config_bundle.SCOPE_RESOURCES),
    )

    assert _read_meta(target, MODE_KEY) == "true"
    assert _read_record(target, "skills", "skill_id", "skill_a")["enabled"] is False
    assert _read_record(target, "skills", "skill_id", "skill_a")["allowed_roles"] == ["ceo"]
    assert _read_record(target, "tools", "tool_id", "tool_a")["enabled"] is False
    assert _read_record(target, "tools", "tool_id", "tool_a")["allowed_roles"] == ["inspection"]
    assert restored["policy_overridden"]["meta"] == [MODE_KEY]
    assert restored["policy_overridden"]["skills"] == ["skill_a"]
    assert restored["policy_overridden"]["tools"] == ["tool_a"]
    # 目标机自己的资源状态一个字节都不动：数据根不受导入影响。
    assert target_state.read_bytes() == state_before


def test_import_keeps_the_targets_policy_for_unchecked_resources(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source", port=18790)
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_resource(source, "skills", "skill_a")
    _seed_governance(
        source,
        mode="true",
        skills={
            "skill_a": {"enabled": False, "allowed_roles": ["ceo"]},
            "skill_b": {"enabled": False, "allowed_roles": ["ceo"]},
        },
    )
    archive = Path(
        _export(
            source,
            (config_bundle.SCOPE_CONFIG, config_bundle.SCOPE_RESOURCES),
            resource_selection={"skills": ["skill_a"]},
        )["path"]
    )

    target = _write_workspace(tmp_path / "target", port=19001)
    _seed_resource(target, "skills", "skill_a")
    _seed_resource(target, "skills", "skill_b")
    _seed_governance(
        target,
        mode="false",
        skills={
            "skill_a": {"enabled": True, "allowed_roles": ["execution"]},
            "skill_b": {"enabled": True, "allowed_roles": ["inspection"]},
        },
    )

    restored = config_bundle.import_bundle(
        target,
        archive_path=archive,
        password=BUNDLE_PASSWORD,
        scopes=(config_bundle.SCOPE_CONFIG, config_bundle.SCOPE_RESOURCES),
    )

    # 没勾的技能连策略条目都没有：目标机保持自己的值。
    assert _read_record(target, "skills", "skill_id", "skill_b")["enabled"] is True
    assert _read_record(target, "skills", "skill_id", "skill_b")["allowed_roles"] == ["inspection"]
    assert restored["policy_applied"]["skills"] == ["skill_a"]


def test_import_skips_policy_rows_the_target_does_not_have(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source", port=18790)
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    for resource_id in ("skill_a", "skill_b"):
        _seed_resource(source, "skills", resource_id)
    _seed_governance(
        source,
        mode="true",
        skills={
            "skill_a": {"enabled": False, "allowed_roles": ["ceo"]},
            "skill_b": {"enabled": False, "allowed_roles": ["ceo"]},
        },
    )
    archive = Path(
        _export(
            source,
            (config_bundle.SCOPE_CONFIG, config_bundle.SCOPE_RESOURCES),
            resource_selection={"skills": ["skill_a", "skill_b"]},
        )["path"]
    )

    target = _write_workspace(tmp_path / "target", port=19001)
    _seed_resource(target, "skills", "skill_a")
    _seed_governance(target, mode="false", skills={"skill_a": {"enabled": True}})

    restored = config_bundle.import_bundle(
        target,
        archive_path=archive,
        password=BUNDLE_PASSWORD,
        scopes=(config_bundle.SCOPE_CONFIG, config_bundle.SCOPE_RESOURCES),
    )

    assert restored["policy_applied"]["skills"] == ["skill_a"]
    assert restored["policy_skipped"]["skills"] == ["skill_b"]
    assert _read_meta(target, MODE_KEY) == "true"


def test_import_never_writes_a_review_whitelist_onto_a_machine_without_tools(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source", port=18790)
    get_bootstrap_security_service(source).setup_initial_realm(password=OWNER_PASSWORD)
    _seed_governance(source, mode="true", whitelist=["tool_a"], tools={"tool_a": {"enabled": True}})
    archive = Path(_export(source, (config_bundle.SCOPE_CONFIG,))["path"])

    target = _write_workspace(tmp_path / "target", port=19001)

    restored = config_bundle.import_bundle(
        target, archive_path=archive, password=BUNDLE_PASSWORD, scopes=(config_bundle.SCOPE_CONFIG,)
    )

    # 目标机一个工具都没有：写空名单会被读成「操作员主动清空」，所以这个键整体不写。
    assert restored["policy_skipped"]["meta"] == [WHITELIST_KEY]
    assert _read_meta(target, WHITELIST_KEY) is None
    assert _read_meta(target, MODE_KEY) == "true"
