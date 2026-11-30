from __future__ import annotations

import json
from pathlib import Path

import g3ku.update_apply as runner


def _prime_runner(monkeypatch, *, upgraded=True, relaunch=False):
    monkeypatch.setattr(runner, "_resolve_port", lambda explicit: 18790)
    monkeypatch.setattr(runner, "_probe_self", lambda port: True)
    monkeypatch.setattr(runner, "_interpreter_healthy", lambda: True)
    monkeypatch.setattr(runner, "_preflight", lambda ref: (True, "", []))
    monkeypatch.setattr(runner, "_request_exit", lambda port, pause: "exit_accepted_200")
    monkeypatch.setattr(runner, "_wait_for_release", lambda port: True)
    monkeypatch.setattr(runner, "_run_upgrade", lambda ref: upgraded)
    monkeypatch.setattr(runner, "_conflict_extra", lambda since: None)
    monkeypatch.setattr(runner, "_pending_transaction", lambda: False)
    monkeypatch.setattr(runner, "_transaction_status", lambda: "verified")
    monkeypatch.setattr(runner, "_relaunch_web", lambda port: relaunch)
    monkeypatch.setattr(runner, "_log", lambda message: None)
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)


def test_relaunch_failure_schedules_detached_rollback(monkeypatch):
    _prime_runner(monkeypatch, upgraded=True, relaunch=False)
    scheduled = []
    monkeypatch.setattr(runner, "_schedule_rollback", lambda ref, port: scheduled.append((ref, port)) or True)
    records = []
    monkeypatch.setattr(runner, "_record", lambda *args, **kwargs: records.append((args, kwargs)))

    assert runner.run("v9.9.9", port=18790) == 1
    assert scheduled == [("v9.9.9", 18790)]
    assert records[-1][0][0] == "started"
    assert records[-1][1]["stage"] == "rolling_back"


def test_success_does_not_schedule_rollback(monkeypatch):
    _prime_runner(monkeypatch, upgraded=True, relaunch=True)
    scheduled = []
    monkeypatch.setattr(runner, "_schedule_rollback", lambda ref, port: scheduled.append((ref, port)) or True)
    monkeypatch.setattr(runner, "_record", lambda *args, **kwargs: None)

    assert runner.run("v9.9.9", port=18790) == 0
    assert scheduled == []


def test_failed_install_does_not_schedule_second_rollback(monkeypatch):
    _prime_runner(monkeypatch, upgraded=False, relaunch=True)
    scheduled = []
    monkeypatch.setattr(runner, "_schedule_rollback", lambda ref, port: scheduled.append((ref, port)) or True)
    monkeypatch.setattr(runner, "_record", lambda *args, **kwargs: None)

    assert runner.run("v9.9.9", port=18790) == 1
    assert scheduled == []


def test_failed_install_with_pending_transaction_schedules_rollback(monkeypatch):
    _prime_runner(monkeypatch, upgraded=False, relaunch=True)
    monkeypatch.setattr(runner, "_pending_transaction", lambda: True)
    scheduled = []
    monkeypatch.setattr(runner, "_schedule_rollback", lambda ref, port: scheduled.append((ref, port)) or True)
    monkeypatch.setattr(runner, "_record", lambda *args, **kwargs: None)

    assert runner.run("v9.9.9", port=18790) == 1
    assert scheduled == [("v9.9.9", 18790)]


def test_pending_transaction_rolls_back_even_if_service_answers(monkeypatch):
    _prime_runner(monkeypatch, upgraded=True, relaunch=True)
    monkeypatch.setattr(runner, "_transaction_status", lambda: "rollback_pending")
    scheduled = []
    monkeypatch.setattr(runner, "_schedule_rollback", lambda ref, port: scheduled.append((ref, port)) or True)
    monkeypatch.setattr(runner, "_record", lambda *args, **kwargs: None)

    assert runner.run("v9.9.9", port=18790) == 1
    assert scheduled == [("v9.9.9", 18790)]


def test_rollback_schedule_failure_is_not_reported_as_success(monkeypatch):
    _prime_runner(monkeypatch, upgraded=True, relaunch=False)
    monkeypatch.setattr(runner, "_schedule_rollback", lambda ref, port: False)
    records = []
    monkeypatch.setattr(runner, "_record", lambda *args, **kwargs: records.append((args, kwargs)))

    assert runner.run("v9.9.9", port=18790) == 1
    assert records[-1][0][0] == "relaunch_failed"
    assert records[-1][1]["stage"] == "relaunch_failed"


def test_transaction_status_reads_powershell_utf8_bom(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(runner, "PROJECT_ROOT", tmp_path)
    path = tmp_path / ".g3ku" / "update-transaction.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"status": "rebuilding"}), encoding="utf-8-sig")

    assert runner._transaction_status() == "rebuilding"
    assert runner._pending_transaction() is True
