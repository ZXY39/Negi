"""资源面与产出面（v7）、包任务进度账本、数据目录更改/打开/重启端点。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from g3ku.config import config_bundle
from g3ku.deployment import data_root as dr
from g3ku.security import get_bootstrap_security_service
from main.api import bootstrap_rest

BUNDLE_PASSWORD = "bundle-pass-1234"
OWNER_PASSWORD = "owner-password"


@pytest.fixture(autouse=True)
def _no_env_data_root(monkeypatch: pytest.MonkeyPatch):
    """conftest 把 G3KU_DATA_DIR 钉到用例 tmp；这里要验的是「锚跟着 workspace 走」。"""
    monkeypatch.delenv(dr.DATA_DIR_ENV, raising=False)
    dr.reset_cache()
    yield
    dr.reset_cache()


def _write_workspace(workspace: Path) -> Path:
    (workspace / ".g3ku").mkdir(parents=True, exist_ok=True)
    (workspace / ".g3ku" / "config.json").write_text(
        json.dumps({"web": {"port": 19999}}), encoding="utf-8"
    )
    get_bootstrap_security_service(workspace).setup_initial_realm(password=OWNER_PASSWORD)
    return workspace


def _seed_resource(workspace: Path, kind: str, resource_id: str, marker: str) -> Path:
    directory = workspace / kind / resource_id
    (directory / "scripts").mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md" if kind == "skills" else directory / "resource.yaml").write_text(
        f"{marker} main\n", encoding="utf-8"
    )
    (directory / "scripts" / "run.py").write_text(f"# {marker}\n", encoding="utf-8")
    return directory


def _seed_output(workspace: Path, marker: str) -> Path:
    base = workspace / "output"
    (base / "reports").mkdir(parents=True, exist_ok=True)
    (base / "reports" / "a.md").write_text(f"{marker} report\n", encoding="utf-8")
    (base / "b.txt").write_text(f"{marker} plain\n", encoding="utf-8")
    return base


def _export(workspace: Path, scopes: tuple[str, ...], **kwargs) -> dict:
    return config_bundle.export_bundle(
        workspace,
        password=BUNDLE_PASSWORD,
        use_project_password=False,
        scopes=scopes,
        **kwargs,
    )


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(bootstrap_rest.router, prefix="/api")
    return TestClient(app)


# ---- 资源面 ----


def test_resources_scope_carries_only_checked_dirs_including_builtin(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "skills", "skill_a", "SRC-A")
    _seed_resource(source, "skills", "builtin_skill", "SRC-BUILTIN")
    _seed_resource(source, "tools", "tool_a", "SRC-TOOL")
    _seed_resource(source, "tools", "tool_unchecked", "SRC-UNSELECTED")

    item = _export(
        source,
        (config_bundle.SCOPE_RESOURCES,),
        resource_selection={"skills": ["skill_a", "builtin_skill"], "tools": ["tool_a"]},
    )
    archive = Path(item["path"])
    envelope = config_bundle._read_envelope(archive)

    assert envelope["version"] == config_bundle.SCOPES_BUNDLE_VERSION
    assert envelope["scopes"] == ["resources"]
    assert envelope["resource_selection"] == {
        "skills": ["skill_a", "builtin_skill"],
        "tools": ["tool_a"],
    }
    entries = set(item["entries"])
    assert "resources/skills/skill_a/SKILL.md" in entries
    assert "resources/skills/builtin_skill/SKILL.md" in entries
    assert "resources/tools/tool_a/scripts/run.py" in entries
    assert not any(rel.startswith("resources/tools/tool_unchecked/") for rel in entries)
    assert item["resource_entry_count"] == len(entries)
    assert item["config_entry_count"] == 0


def test_resources_scope_without_selection_is_refused(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "skills", "skill_a", "SRC")

    with pytest.raises(ValueError, match="bundle_resources_empty"):
        _export(source, (config_bundle.SCOPE_RESOURCES,), resource_selection={"skills": []})
    assert not (source / config_bundle.BUNDLE_OUTPUT_DIR).exists()


def test_resources_selection_rejects_unsafe_ids(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    with pytest.raises(ValueError, match="unsafe resource id rejected"):
        _export(
            source,
            (config_bundle.SCOPE_RESOURCES,),
            resource_selection={"skills": ["../evil"]},
        )


def test_resources_import_skips_same_name_and_imports_new_dirs(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "skills", "skill_a", "SRC")
    _seed_resource(source, "tools", "tool_a", "SRC")
    archive = Path(
        _export(
            source,
            (config_bundle.SCOPE_RESOURCES,),
            resource_selection={"skills": ["skill_a"], "tools": ["tool_a"]},
        )["path"]
    )

    target = _write_workspace(tmp_path / "target")
    _seed_resource(target, "skills", "skill_a", "TGT-OLD")
    (target / "skills" / "skill_a" / "stale.md").write_text("stale", encoding="utf-8")
    _seed_resource(target, "skills", "skill_local_only", "TGT-LOCAL")

    item = config_bundle.import_bundle(
        target,
        archive_path=archive,
        password=BUNDLE_PASSWORD,
        current_password=OWNER_PASSWORD,
        scopes=(config_bundle.SCOPE_RESOURCES,),
    )

    # 同名技能整目录跳过：本机版本（含包外旧文件）原样保留并被记账。
    assert item["resource_skipped_existing"] == ["skills/skill_a"]
    assert (target / "skills" / "skill_a" / "SKILL.md").read_text(encoding="utf-8") == "TGT-OLD main\n"
    assert (target / "skills" / "skill_a" / "stale.md").read_text(encoding="utf-8") == "stale"
    # 新目录正常导入并计数。
    assert item["resource_imported"] == ["tools/tool_a"]
    assert (target / "tools" / "tool_a" / "scripts" / "run.py").read_text(encoding="utf-8") == "# SRC\n"
    assert item["resource_entry_count"] == 2
    # 没进包的本机资源一概不碰。
    assert (target / "skills" / "skill_local_only" / "SKILL.md").read_text(encoding="utf-8") == "TGT-LOCAL main\n"
    # 跳过的同名资源不进备份（它根本没被改动），新导入的目录也不在备份里。
    backup = Path(item["backup_dir"])
    assert not (backup / "resources").exists()


def test_resources_follow_the_targets_own_data_root_pointer(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "tools", "tool_a", "SRC")
    archive = Path(
        _export(
            source,
            (config_bundle.SCOPE_RESOURCES,),
            resource_selection={"tools": ["tool_a"]},
        )["path"]
    )

    target = _write_workspace(tmp_path / "target")
    data_root = tmp_path / "target-data"
    data_root.mkdir()
    (target / ".g3ku" / "data-root.json").write_text(
        json.dumps({"version": 1, "data_dir": str(data_root)}), encoding="utf-8"
    )

    config_bundle.import_bundle(
        target,
        archive_path=archive,
        password=BUNDLE_PASSWORD,
        current_password=OWNER_PASSWORD,
        scopes=(config_bundle.SCOPE_RESOURCES,),
    )

    assert (data_root / "tools" / "tool_a" / "resource.yaml").read_text(encoding="utf-8") == "SRC main\n"
    assert not (target / "tools").exists()


def test_resources_export_follows_the_source_data_root_pointer(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    data_root = tmp_path / "source-data"
    _seed_resource(data_root, "skills", "skill_a", "SRC")
    (source / ".g3ku" / "data-root.json").write_text(
        json.dumps({"version": 1, "data_dir": str(data_root)}), encoding="utf-8"
    )

    item = _export(
        source,
        (config_bundle.SCOPE_RESOURCES,),
        resource_selection={"skills": ["skill_a"]},
    )
    assert "resources/skills/skill_a/SKILL.md" in item["entries"]


def test_v6_bundle_cannot_claim_the_resources_scope(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    archive = Path(_export(source, (config_bundle.SCOPE_CONFIG,))["path"])
    envelope = config_bundle._read_envelope(archive)
    token = envelope.pop(config_bundle._ENVELOPE_TOKEN_KEY)
    assert envelope["version"] == config_bundle.COMPRESSED_BUNDLE_VERSION
    envelope["scopes"] = ["resources"]
    forged = archive.with_name("forged-v6-resources.g3kucb")
    config_bundle._write_bundle_file(forged, envelope, token)

    target = _write_workspace(tmp_path / "target")
    with pytest.raises(ValueError, match="unknown bundle scope"):
        config_bundle.import_bundle(
            target,
            archive_path=forged,
            password=BUNDLE_PASSWORD,
            current_password=OWNER_PASSWORD,
            scopes=(config_bundle.SCOPE_RESOURCES,),
        )


# ---- 产出面 ----


def test_output_scope_carries_the_whole_tree(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_output(source, "SRC")

    item = _export(source, (config_bundle.SCOPE_OUTPUT,))
    envelope = config_bundle._read_envelope(Path(item["path"]))

    assert envelope["version"] == config_bundle.SCOPES_BUNDLE_VERSION
    assert set(item["entries"]) == {"output/reports/a.md", "output/b.txt"}
    assert item["output_entry_count"] == 2


def test_output_scope_empty_is_refused(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    with pytest.raises(ValueError, match="bundle_output_empty"):
        _export(source, (config_bundle.SCOPE_OUTPUT,))
    assert not (source / config_bundle.BUNDLE_OUTPUT_DIR).exists()


def test_output_import_replaces_the_face_and_backs_up_the_old_tree(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_output(source, "SRC")
    archive = Path(_export(source, (config_bundle.SCOPE_OUTPUT,))["path"])

    target = _write_workspace(tmp_path / "target")
    base = _seed_output(target, "TGT")
    (base / "old-only.txt").write_text("old", encoding="utf-8")

    item = config_bundle.import_bundle(
        target,
        archive_path=archive,
        password=BUNDLE_PASSWORD,
        current_password=OWNER_PASSWORD,
        scopes=(config_bundle.SCOPE_OUTPUT,),
    )

    assert item["output_entry_count"] == 2
    assert (target / "output" / "b.txt").read_text(encoding="utf-8") == "SRC plain\n"
    assert not (target / "output" / "old-only.txt").exists()
    backup = Path(item["backup_dir"])
    assert (backup / "output" / "old-only.txt").read_text(encoding="utf-8") == "old"
    assert (backup / "output" / "b.txt").read_text(encoding="utf-8") == "TGT plain\n"


def test_output_scope_uses_high_compression(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_output(source, "SRC")
    levels: list[int] = []
    original = config_bundle._pack_payload

    def _spy(raw: bytes, *, level: int = 1, progress=None) -> bytes:
        levels.append(level)
        return original(raw, level=level, progress=progress)

    monkeypatch.setattr(config_bundle, "_pack_payload", _spy)
    _export(source, (config_bundle.SCOPE_OUTPUT,))
    _export(source, (config_bundle.SCOPE_CONFIG,))
    assert levels == [9, 1]


# ---- 进度 ----


def test_export_and_import_report_progress_phases(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_output(source, "SRC")
    export_phases: list[str] = []
    item = _export(
        source,
        (config_bundle.SCOPE_OUTPUT,),
        progress=lambda phase, done, total: export_phases.append(phase),
    )
    assert {"collect", "compress", "done"} <= set(export_phases)

    target = _write_workspace(tmp_path / "target")
    import_phases: list[str] = []
    config_bundle.import_bundle(
        target,
        archive_path=Path(item["path"]),
        password=BUNDLE_PASSWORD,
        current_password=OWNER_PASSWORD,
        scopes=(config_bundle.SCOPE_OUTPUT,),
        progress=lambda phase, done, total: import_phases.append(phase),
    )
    assert {"decrypt", "decompress", "apply", "done"} <= set(import_phases)


def test_progress_endpoint_and_single_flight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "source")
    monkeypatch.chdir(workspace)
    client = _client()

    idle = client.get("/api/bootstrap/config-bundle/progress")
    assert idle.status_code == 200
    assert idle.json()["item"]["active"] is False

    bootstrap_rest._begin_bundle_job("export")
    try:
        busy = client.post("/api/bootstrap/config-bundle/export", json={})
        assert busy.status_code == 409
        assert busy.json()["detail"] == "bundle_busy"
        snapshot = client.get("/api/bootstrap/config-bundle/progress").json()["item"]
        assert snapshot["active"] is True
        assert snapshot["op"] == "export"
    finally:
        bootstrap_rest._end_bundle_job()

    assert client.get("/api/bootstrap/config-bundle/progress").json()["item"]["active"] is False


# ---- 取消 ----


def test_export_cancel_before_write_leaves_no_bundle(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_output(source, "SRC")
    state = {"cancel": False}

    def progress(phase: str, done: int, total: int) -> None:
        if phase == "collect":
            state["cancel"] = True

    def cancel_check() -> None:
        if state["cancel"]:
            raise config_bundle.BundleCancelledError("bundle_cancelled")

    with pytest.raises(config_bundle.BundleCancelledError, match="bundle_cancelled"):
        _export(
            source,
            (config_bundle.SCOPE_OUTPUT,),
            progress=progress,
            cancel_check=cancel_check,
        )
    assert not (source / config_bundle.BUNDLE_OUTPUT_DIR).exists()


def test_import_cancel_before_apply_leaves_target_untouched(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_output(source, "SRC")
    archive = Path(_export(source, (config_bundle.SCOPE_OUTPUT,))["path"])

    target = _write_workspace(tmp_path / "target")
    _seed_output(target, "TGT")
    state = {"cancel": False}

    def cancel_check() -> None:
        if state["cancel"]:
            raise config_bundle.BundleCancelledError("bundle_cancelled")

    with pytest.raises(config_bundle.BundleCancelledError, match="bundle_cancelled"):
        config_bundle.import_bundle(
            target,
            archive_path=archive,
            password=BUNDLE_PASSWORD,
            current_password=OWNER_PASSWORD,
            scopes=(config_bundle.SCOPE_OUTPUT,),
            progress=lambda phase, done, total: state.__setitem__("cancel", True),
            cancel_check=cancel_check,
        )

    assert (target / "output" / "b.txt").read_text(encoding="utf-8") == "TGT plain\n"


def test_cancel_endpoint_requires_a_running_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "source")
    monkeypatch.chdir(workspace)
    client = _client()

    idle = client.post("/api/bootstrap/config-bundle/cancel")
    assert idle.status_code == 409
    assert idle.json()["detail"]["code"] == "bundle_no_job"

    bootstrap_rest._begin_bundle_job("import")
    try:
        requested = client.post("/api/bootstrap/config-bundle/cancel")
        assert requested.status_code == 200
        assert requested.json()["item"] == {"requested": True, "op": "import"}
        assert bootstrap_rest._bundle_cancel.is_set()
    finally:
        bootstrap_rest._end_bundle_job()
    assert not bootstrap_rest._bundle_cancel.is_set()


# ---- 路由：新面 ----


def test_export_route_resources_and_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "source")
    _seed_resource(workspace, "skills", "skill_a", "SRC")
    _seed_output(workspace, "SRC")
    monkeypatch.chdir(workspace)

    exported = _client().post(
        "/api/bootstrap/config-bundle/export",
        json={
            "password": BUNDLE_PASSWORD,
            "use_project_password": False,
            "include_config": False,
            "include_resources": True,
            "include_output": True,
            "resource_selection": {"skills": ["skill_a"], "tools": []},
        },
    )
    assert exported.status_code == 200, exported.text
    item = exported.json()["item"]
    assert item["scopes"] == ["resources", "output"]
    assert item["resource_entry_count"] == 2
    assert item["output_entry_count"] == 2


def test_import_route_new_scopes_and_no_auto_restart_under_test_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_output(source, "SRC")
    archive = Path(_export(source, (config_bundle.SCOPE_OUTPUT,))["path"])

    target = _write_workspace(tmp_path / "target")
    monkeypatch.chdir(target)
    with archive.open("rb") as handle:
        imported = _client().post(
            "/api/bootstrap/config-bundle/import",
            data={
                "password": BUNDLE_PASSWORD,
                "current_password": OWNER_PASSWORD,
                "include_config": "false",
                "include_output": "true",
            },
            files={"file": ("bundle.g3kucb", handle, "application/octet-stream")},
        )
    assert imported.status_code == 200, imported.text
    item = imported.json()["item"]
    assert item["output_entry_count"] == 2
    assert item["restart_required"] is True
    # TestClient 没有可关停的 server：自动重启必须退回人工，而不是踢起真执行体。
    assert item["restarting"] is False
    assert (target / "output" / "b.txt").read_text(encoding="utf-8") == "SRC plain\n"
    # 刷新恢复：账本留下这次导入的终态（含 restarting 与 finished_at）。
    last_result = _client().get("/api/bootstrap/config-bundle/progress").json()["item"]["last_result"]
    assert last_result["ok"] is True
    assert last_result["op"] == "import"
    assert last_result["restarting"] is False
    assert last_result["finished_at"] == item["finished_at"]


# ---- 数据目录端点 ----


def test_data_root_change_writes_pointer_and_pins_the_live_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _write_workspace(tmp_path / "install")
    monkeypatch.chdir(workspace)
    new_root = tmp_path / "data"

    response = _client().post("/api/bootstrap/data-root", json={"data_dir": str(new_root)})

    assert response.status_code == 200, response.text
    item = response.json()["item"]
    assert item["data_root"] == str(new_root)
    assert item["restart_required"] is True
    assert item["active_root"] == str(workspace)
    assert json.loads((workspace / ".g3ku" / "data-root.json").read_text(encoding="utf-8"))["data_dir"] == str(new_root)
    # 活进程钉在旧根：重启前新写入不混居。
    assert dr.data_root() == workspace


def test_data_root_change_requires_unlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "install")
    get_bootstrap_security_service(workspace).lock()
    monkeypatch.chdir(workspace)

    response = _client().post("/api/bootstrap/data-root", json={"data_dir": str(tmp_path / "data")})
    assert response.status_code == 423


def test_data_root_change_refuses_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "install")
    monkeypatch.chdir(workspace)
    monkeypatch.setenv(dr.DATA_DIR_ENV, str(tmp_path / "env-root"))
    dr.reset_cache()

    response = _client().post("/api/bootstrap/data-root", json={"data_dir": str(tmp_path / "data")})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "data_root_env_override"
    assert not (workspace / ".g3ku" / "data-root.json").exists()


def test_data_root_change_rejects_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "install")
    monkeypatch.chdir(workspace)

    response = _client().post("/api/bootstrap/data-root", json={"data_dir": "relative/dir"})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "data_root_relative"


def test_open_data_dir_opens_the_resolved_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "install")
    monkeypatch.chdir(workspace)
    opened: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(path), raising=False)

    response = _client().post("/api/bootstrap/open-data-dir")

    assert response.status_code == 200
    assert opened == [str(workspace)]


def test_pick_data_dir_available_when_unlocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "install")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(bootstrap_rest, "dir_picker_available", lambda: True)
    monkeypatch.setattr(bootstrap_rest, "_ask_directory", lambda: str(tmp_path / "picked"))

    response = _client().post("/api/bootstrap/pick-data-dir")

    assert response.status_code == 200
    assert response.json()["item"]["path"] == str(tmp_path / "picked")


# ---- 重启端点 ----


def test_restart_spawns_the_bootstrap_supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "install")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(bootstrap_rest, "can_request_server_shutdown", lambda: True)
    monkeypatch.setattr(bootstrap_rest, "_restart_spawned_at", 0.0)
    from types import SimpleNamespace

    monkeypatch.setattr(
        bootstrap_rest, "load_config", lambda: SimpleNamespace(web=SimpleNamespace(port=19999))
    )
    from g3ku import update_apply

    monkeypatch.setattr(update_apply, "apply_in_flight", lambda *a, **k: None)
    spawned: list[tuple] = []
    monkeypatch.setattr(
        update_apply, "_spawn_detached", lambda *args, **kwargs: spawned.append((args, kwargs))
    )

    response = _client().post("/api/bootstrap/restart")

    assert response.status_code == 200, response.text
    assert response.json()["item"]["restarting"] is True
    assert len(spawned) == 1
    args = spawned[0][0]
    assert args[0].endswith("negi_bootstrap.py")
    assert "web" in args and "--supervise" in args
    assert "--port" in args
    assert args[args.index("--port") + 1] == "19999"

    again = _client().post("/api/bootstrap/restart")
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "restart_in_flight"


def test_restart_refused_in_reload_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _write_workspace(tmp_path / "install")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(bootstrap_rest, "can_request_server_shutdown", lambda: False)

    response = _client().post("/api/bootstrap/restart")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "exit_unavailable_in_reload"


def test_export_skips_files_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """导出途中被独占/正在变化的文件只跳过并记账，不拖垮整次导出。"""
    source = _write_workspace(tmp_path / "source")
    _seed_output(source, "SRC")
    original = config_bundle._encode_file

    def _flaky(path: Path) -> str:
        if path.name == "a.md":
            raise OSError("sharing violation")
        return original(path)

    monkeypatch.setattr(config_bundle, "_encode_file", _flaky)

    item = _export(source, (config_bundle.SCOPE_OUTPUT,))

    assert "output/reports/a.md" not in item["entries"]
    assert "output/b.txt" in item["entries"]
    assert item["skipped"] == ["output/reports/a.md"]
    assert item["skipped_entry_count"] == 1
    assert Path(item["path"]).is_file()


def test_export_route_records_last_result_for_refresh_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _write_workspace(tmp_path / "source")
    monkeypatch.chdir(workspace)
    client = _client()

    exported = client.post(
        "/api/bootstrap/config-bundle/export",
        json={"password": BUNDLE_PASSWORD, "use_project_password": False},
    )
    assert exported.status_code == 200, exported.text
    item = exported.json()["item"]
    assert item["finished_at"] > 0

    snapshot = client.get("/api/bootstrap/config-bundle/progress").json()["item"]
    assert snapshot["active"] is False
    result = snapshot["last_result"]
    assert result["ok"] is True
    assert result["op"] == "export"
    assert result["filename"] == item["filename"]
    assert result["finished_at"] == item["finished_at"]

    bootstrap_rest._begin_bundle_job("import")
    try:
        assert "last_result" not in client.get("/api/bootstrap/config-bundle/progress").json()["item"]
    finally:
        bootstrap_rest._end_bundle_job()


# ---- 预览 / 逐项选择 / 同名跳过 ----


def test_preview_reports_resource_inventory_without_writing(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "skills", "skill_a", "SRC")
    _seed_resource(source, "tools", "tool_a", "SRC")
    archive = Path(
        _export(
            source,
            (config_bundle.SCOPE_RESOURCES,),
            resource_selection={"skills": ["skill_a"], "tools": ["tool_a"]},
        )["path"]
    )

    target = tmp_path / "preview-target"
    preview = config_bundle.preview_bundle(
        target, archive_path=archive, password=BUNDLE_PASSWORD
    )

    assert preview["scopes"] == ["resources"]
    assert [item["id"] for item in preview["resources"]["skills"]] == ["skill_a"]
    assert [item["id"] for item in preview["resources"]["tools"]] == ["tool_a"]
    assert preview["resources"]["skills"][0]["files"] == 2
    assert preview["resources"]["skills"][0]["bytes"] > 0
    assert preview["resource_selection"] == {"skills": ["skill_a"], "tools": ["tool_a"]}
    assert not (target / "skills").exists()
    assert not (target / "tools").exists()


def test_preview_rejects_wrong_password(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "skills", "skill_a", "SRC")
    archive = Path(
        _export(source, (config_bundle.SCOPE_RESOURCES,), resource_selection={"skills": ["skill_a"], "tools": []})["path"]
    )
    with pytest.raises(ValueError, match="invalid password"):
        config_bundle.preview_bundle(tmp_path / "nope", archive_path=archive, password="wrong")


def test_import_honors_preview_selection(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "skills", "skill_a", "SRC")
    _seed_resource(source, "tools", "tool_a", "SRC")
    archive = Path(
        _export(
            source,
            (config_bundle.SCOPE_RESOURCES,),
            resource_selection={"skills": ["skill_a"], "tools": ["tool_a"]},
        )["path"]
    )

    target = _write_workspace(tmp_path / "target")
    item = config_bundle.import_bundle(
        target,
        archive_path=archive,
        password=BUNDLE_PASSWORD,
        current_password=OWNER_PASSWORD,
        scopes=(config_bundle.SCOPE_RESOURCES,),
        resource_selection={"skills": ["skill_a"], "tools": []},
    )

    assert item["resource_imported"] == ["skills/skill_a"]
    assert (target / "skills" / "skill_a" / "SKILL.md").exists()
    assert not (target / "tools" / "tool_a").exists()


def test_import_refuses_an_empty_preview_selection(tmp_path: Path) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "skills", "skill_a", "SRC")
    archive = Path(
        _export(source, (config_bundle.SCOPE_RESOURCES,), resource_selection={"skills": ["skill_a"], "tools": []})["path"]
    )
    target = _write_workspace(tmp_path / "target")

    with pytest.raises(ValueError, match="bundle_resources_empty"):
        config_bundle.import_bundle(
            target,
            archive_path=archive,
            password=BUNDLE_PASSWORD,
            current_password=OWNER_PASSWORD,
            scopes=(config_bundle.SCOPE_RESOURCES,),
            resource_selection={"skills": [], "tools": []},
        )


def test_preview_and_selection_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _write_workspace(tmp_path / "source")
    _seed_resource(source, "skills", "skill_a", "SRC")
    _seed_resource(source, "tools", "tool_a", "SRC")
    archive = Path(
        _export(
            source,
            (config_bundle.SCOPE_RESOURCES,),
            resource_selection={"skills": ["skill_a"], "tools": ["tool_a"]},
        )["path"]
    )

    target = _write_workspace(tmp_path / "target")
    monkeypatch.chdir(target)
    client = _client()

    with archive.open("rb") as handle:
        preview = client.post(
            "/api/bootstrap/config-bundle/preview",
            data={"password": BUNDLE_PASSWORD},
            files={"file": ("bundle.g3kucb", handle, "application/octet-stream")},
        )
    assert preview.status_code == 200, preview.text
    item = preview.json()["item"]
    assert [entry["id"] for entry in item["resources"]["skills"]] == ["skill_a"]
    assert not (target / "skills").exists()

    with archive.open("rb") as handle:
        wrong = client.post(
            "/api/bootstrap/config-bundle/preview",
            data={"password": "wrong-bundle-pass"},
            files={"file": ("bundle.g3kucb", handle, "application/octet-stream")},
        )
    assert wrong.status_code == 400
    assert wrong.json()["detail"] == "bundle_password_invalid"

    with archive.open("rb") as handle:
        imported = client.post(
            "/api/bootstrap/config-bundle/import",
            data={
                "password": BUNDLE_PASSWORD,
                "current_password": OWNER_PASSWORD,
                "include_config": "false",
                "include_resources": "true",
                "resource_selection": '{"skills":["skill_a"],"tools":[]}',
            },
            files={"file": ("bundle.g3kucb", handle, "application/octet-stream")},
        )
    assert imported.status_code == 200, imported.text
    imported_item = imported.json()["item"]
    assert imported_item["resource_imported"] == ["skills/skill_a"]
    assert (target / "skills" / "skill_a" / "SKILL.md").exists()
    assert not (target / "tools" / "tool_a").exists()
