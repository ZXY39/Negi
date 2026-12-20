"""「最近生成的包」读的是包旁边的侧车，不是包本身。

包要口令才读得开，所以"里面有什么"只有导出那一刻记得；没有侧车的存量包只能答时间与体积。
"""

from __future__ import annotations

import os

from fastapi import FastAPI
from fastapi.testclient import TestClient

import main.api.bootstrap_rest as bootstrap_rest


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(bootstrap_rest.router)
    return TestClient(app)


def _bundle(output_dir, name: str, *, size: int = 8, mtime: float | None = None):
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / name
    path.write_bytes(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_recent_lists_recorded_and_legacy_bundles_newest_first(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output_dir = tmp_path / ".g3ku" / "config-bundles"
    legacy = _bundle(output_dir, "g3ku-config-bundle-20260101-000000.g3kucb", size=16, mtime=1700000000)
    recorded = _bundle(output_dir, "g3ku-config-bundle-20261220-150942.g3kucb", size=32)
    bootstrap_rest._write_bundle_sidecar(
        output_dir,
        {
            "filename": recorded.name,
            "entry_count": 2989,
            "config_entry_count": 32,
            "memory_entry_count": 506,
            "persona_entry_count": 3,
            "resource_entry_count": 2448,
        },
        1797779430.31,
    )

    response = _client().get("/bootstrap/config-bundle/recent")

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["filename"] for item in items] == [recorded.name, legacy.name]
    head = items[0]
    assert head["recorded"] is True
    assert head["finished_at"] == 1797779430.31
    assert head["bytes"] == 32
    assert head["entry_count"] == 2989
    assert head["memory_entry_count"] == 506
    assert head["session_entry_count"] == 0
    # 存量包：时间退回文件自己的落盘时间，内容面一个数都没有。
    tail = items[1]
    assert tail["recorded"] is False
    assert tail["entry_count"] == 0
    assert tail["finished_at"] == 1700000000


def test_recent_falls_back_to_mtime_when_the_sidecar_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output_dir = tmp_path / ".g3ku" / "config-bundles"
    path = _bundle(output_dir, "g3ku-config-bundle-20260101-000000.g3kucb", mtime=1700000000)
    bootstrap_rest._bundle_sidecar_path(output_dir, path.name).write_text("{not json", encoding="utf-8")

    items = _client().get("/bootstrap/config-bundle/recent").json()["items"]

    assert len(items) == 1
    assert items[0]["recorded"] is False
    assert items[0]["finished_at"] == 1700000000


def test_recent_is_empty_without_an_output_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert _client().get("/bootstrap/config-bundle/recent").json()["items"] == []


def test_delete_removes_the_bundle_and_its_sidecar(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output_dir = tmp_path / ".g3ku" / "config-bundles"
    path = _bundle(output_dir, "g3ku-config-bundle-20260101-000000.g3kucb")
    bootstrap_rest._write_bundle_sidecar(output_dir, {"filename": path.name, "entry_count": 3}, 1700000000)

    response = _client().post("/bootstrap/config-bundle/delete", json={"filename": path.name})

    assert response.status_code == 200
    assert not path.exists()
    assert not bootstrap_rest._bundle_sidecar_path(output_dir, path.name).exists()
    assert _client().get("/bootstrap/config-bundle/recent").json()["items"] == []


def test_delete_rejects_a_filename_outside_the_whitelist(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / "config.json"
    outside.write_text("{}", encoding="utf-8")

    response = _client().post("/bootstrap/config-bundle/delete", json={"filename": "../config.json"})

    assert response.status_code == 400
    assert outside.exists()


def test_delete_answers_404_for_a_missing_bundle(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".g3ku" / "config-bundles").mkdir(parents=True)

    response = _client().post(
        "/bootstrap/config-bundle/delete", json={"filename": "g3ku-config-bundle-20260101-000000.g3kucb"}
    )

    assert response.status_code == 404


def test_delete_refuses_while_a_bundle_job_runs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output_dir = tmp_path / ".g3ku" / "config-bundles"
    path = _bundle(output_dir, "g3ku-config-bundle-20260101-000000.g3kucb")
    bootstrap_rest._begin_bundle_job("export")
    try:
        response = _client().post("/bootstrap/config-bundle/delete", json={"filename": path.name})
    finally:
        bootstrap_rest._end_bundle_job()

    assert response.status_code == 409
    assert path.exists()
