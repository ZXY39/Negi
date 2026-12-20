"""起不来时重拉：先回收旧运行时、退避重试，失败再报——别把实例留在没人接管的状态。

旧进程"服务已关、进程未退"的那几秒里工作区租约还在它手上，新进程只会被判
"已在运行"并以 exit code 2 结束；单轮放弃会把端口留在没人接管的状态。
"""

from __future__ import annotations

import importlib.util
import os
import pathlib

import pytest

REPO_ROOT = pathlib.Path(os.path.dirname(os.path.abspath(__file__))).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("negi_bootstrap", REPO_ROOT / "negi_bootstrap.py")
bs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bs)


class FakeChild:
    def __init__(self, code: int) -> None:
        self.returncode = code

    def wait(self) -> int:
        return self.returncode


class FakeClock:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def monotonic(self) -> float:
        return 0.0


def _install_launch(monkeypatch, *, ready, codes, reap_report, failures):
    spawned: list[FakeChild] = []

    def spawn(args, *, hidden, console_log_stream):
        child = FakeChild(codes[min(len(spawned), len(codes) - 1)])
        spawned.append(child)
        return child

    clock = FakeClock()
    monkeypatch.setattr(bs, "time", clock)
    monkeypatch.setattr(bs, "_open_runtime_console_log_stream", lambda: None)
    monkeypatch.setattr(bs, "_spawn_web_runtime", spawn)
    monkeypatch.setattr(bs, "_wait_for_web_ready", lambda child, port: ready.pop(0))
    monkeypatch.setattr(bs, "reap_existing_runtime_processes", lambda port, print_lines=None: reap_report)
    monkeypatch.setattr(bs, "_print_reap_lines", lambda lines: None)
    monkeypatch.setattr(bs, "_runtime_processes_gone", lambda *, timeout, poll=0.5: True)
    monkeypatch.setattr(bs, "_print_web_ready_banner", lambda port: None)
    monkeypatch.setattr(bs, "_print_web_start_failure", lambda code: failures.append(code))
    return spawned, clock


def test_launch_web_retries_after_a_start_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    failures: list[int] = []
    spawned, clock = _install_launch(
        monkeypatch,
        ready=[False, True],
        codes=[2, 0],
        reap_report={"remaining": []},
        failures=failures,
    )

    code = bs._launch_web(["web"], port=18790, open_browser=False, hidden=False)

    assert code == 0
    assert len(spawned) == 2
    assert failures == []
    assert clock.sleeps == [bs.START_RETRY_BACKOFF_SECONDS[0]]


def test_launch_web_reports_after_the_retries_are_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    failures: list[int] = []
    spawned, clock = _install_launch(
        monkeypatch,
        ready=[False, False, False, False],
        codes=[2, 2, 2, 2],
        reap_report={"remaining": []},
        failures=failures,
    )

    code = bs._launch_web(["web"], port=18790, open_browser=False, hidden=False)

    assert code == 2
    assert len(spawned) == len(bs.START_RETRY_BACKOFF_SECONDS) + 1
    assert failures == [2]
    assert clock.sleeps == list(bs.START_RETRY_BACKOFF_SECONDS)


def test_launch_web_does_not_retry_a_clean_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    failures: list[int] = []
    spawned, clock = _install_launch(
        monkeypatch,
        ready=[False],
        codes=[0],
        reap_report={"remaining": []},
        failures=failures,
    )

    code = bs._launch_web(["web"], port=18790, open_browser=False, hidden=False)

    assert code == 0
    assert len(spawned) == 1
    assert failures == [0]
    assert clock.sleeps == []


def test_reap_until_clear_retries_until_the_old_runtime_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    reports = [{"remaining": [4242]}, {"remaining": []}]
    calls: list[int] = []

    def reap(port, print_lines=None):
        calls.append(port)
        return reports[min(len(calls) - 1, len(reports) - 1)]

    clock = FakeClock()
    monkeypatch.setattr(bs, "time", clock)
    monkeypatch.setattr(bs, "reap_existing_runtime_processes", reap)
    monkeypatch.setattr(bs, "_print_reap_lines", lambda lines: None)
    monkeypatch.setattr(bs, "_wait_port_quiet", lambda port, **kwargs: True)

    assert bs._reap_until_clear(18790) is True
    assert len(calls) == 2
    assert clock.sleeps == [bs.START_RETRY_BACKOFF_SECONDS[0]]


def test_reap_until_clear_gives_up_after_every_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(bs, "time", clock)
    monkeypatch.setattr(
        bs, "reap_existing_runtime_processes", lambda port, print_lines=None: {"remaining": [1]}
    )
    monkeypatch.setattr(bs, "_print_reap_lines", lambda lines: None)
    monkeypatch.setattr(bs, "_wait_port_quiet", lambda port, **kwargs: True)

    assert bs._reap_until_clear(18790) is False
    assert clock.sleeps == list(bs.START_RETRY_BACKOFF_SECONDS)
