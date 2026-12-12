"""单例 artifact 覆盖写：换名落盘 + 争用重试（2026-10-16 / 2026-12-07 实盘：WinError 5 把已成功返回的模型回合作废成 error-pause）。

用例从车道进口喂：一律走 `create_or_replace_singleton_text_artifact`（`node_input`
每回合重写的真实入口），只把 `Path.replace` 换成"前几次抛争用错误"的桩。

契约：
1) 重写**不再原地覆盖**——新正文落一个新文件名，改名目标永远不是读端可能正打开的旧文件。
2) 记录换指针之后旧文件才退场；读端还开着旧文件时删不掉，留给下一次写再试。
3) 争用重试档位不变：最多 4 次、间隔 25 ms；放弃时旧正文原样还在、不留 `.tmp`。
"""

from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from main.storage import artifact_store as artifact_store_module
from main.storage.artifact_store import TaskArtifactStore, read_artifact_text
from main.storage.disk_guard import DiskPolicies, configure_disk_policies
from main.storage.sqlite_store import SQLiteTaskStore

CONTENTION_MESSAGE = 'another process is using the file'


def _contention(winerror: int) -> PermissionError:
    exc = PermissionError(errno.EACCES, CONTENTION_MESSAGE)
    exc.winerror = winerror
    return exc


@pytest.fixture()
def policies_guard():
    previous = artifact_store_module.disk_policies()
    yield
    configure_disk_policies(previous)


@pytest.fixture()
def sleeps(monkeypatch):
    """只换 `artifact_store` 自己那份 `time` 名字绑定，不动标准库。

    打在 `time.sleep` 上，作用域就是整个进程：任何在跑的线程睡一次都会被记进同一个列表，
    两条断言就此凭空失败；而 `while …: time.sleep(x)` 那种按节拍轮询的收尾循环失去 sleep
    就等于空转。CI 上一次整片作业卡满 300 秒被看门狗砍掉，卡的位置是 pytest 在给这条
    断言排版读数的那一步。
    """
    recorded: list[float] = []
    monkeypatch.setattr(
        artifact_store_module,
        'time',
        SimpleNamespace(sleep=lambda seconds: recorded.append(seconds)),
    )
    return recorded


def test_sleeps_fixture_leaves_the_process_clock_alone(sleeps):
    """别的车道睡觉不许被记进来：这条记录只归 `artifact_store` 的重试跳。

    钉住上面那个夹具的边界——它一旦改回 patch 标准库，这里立刻红。
    """
    import time as stdlib_time

    stdlib_time.sleep(0)
    assert sleeps == []


def _flaky_replace(monkeypatch, failures: list[Exception]):
    """让改名前 len(failures) 次抛给定异常，之后按真实语义改名。"""
    calls: list[Path] = []
    original = Path.replace

    def _replace(self: Path, target: Path) -> Path:
        calls.append(target)
        if len(calls) <= len(failures):
            raise failures[len(calls) - 1]
        return original(self, target)

    monkeypatch.setattr(Path, 'replace', _replace)
    return calls


def _singleton_store(tmp_path):
    configure_disk_policies(DiskPolicies(artifact_gzip_threshold_bytes=1024 * 1024))
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    artifacts = TaskArtifactStore(artifact_dir=tmp_path / 'artifacts', store=store)
    return store, artifacts


def _write_singleton(artifacts, content: str):
    return artifacts.create_or_replace_singleton_text_artifact(
        task_id='task:t1',
        node_id='node:n1',
        kind='node_input',
        title='node-input:node:n1',
        content=content,
        extension='.txt',
    )


def _task_files(artifacts) -> list[Path]:
    return sorted(path.name for path in artifacts._task_dir('task:t1').iterdir())


def test_identical_content_is_not_rewritten(tmp_path, policies_guard):
    """正文一字未改就不重写：ref 与路径都不动，旧文件也不退场。"""
    store, artifacts = _singleton_store(tmp_path)
    try:
        first = _write_singleton(artifacts, 'same')
        second = _write_singleton(artifacts, 'same')

        assert second.artifact_id == first.artifact_id
        assert Path(second.path) == Path(first.path)
        assert read_artifact_text(second) == 'same'
        assert _task_files(artifacts) == [Path(first.path).name]

        changed = _write_singleton(artifacts, 'other')
        assert Path(changed.path) != Path(first.path)
        assert read_artifact_text(changed) == 'other'
    finally:
        store.close()


def test_legacy_row_without_a_hash_is_still_rewritten(tmp_path, policies_guard):
    """存量行没有哈希时保守重写：不能凭"没哈希"就当成内容相同。"""
    store, artifacts = _singleton_store(tmp_path)
    try:
        first = _write_singleton(artifacts, 'same')
        store.upsert_artifact(first.model_copy(update={'content_hash': ''}))

        second = _write_singleton(artifacts, 'same')

        assert Path(second.path) != Path(first.path)
        assert read_artifact_text(second) == 'same'
    finally:
        store.close()


def test_rewrite_lands_on_a_new_file_and_retires_the_previous_one(tmp_path, policies_guard):
    """改名目标永远不是旧文件：读端正开着旧文件也拦不住这一笔。"""
    store, artifacts = _singleton_store(tmp_path)
    try:
        first = _write_singleton(artifacts, 'first')
        second = _write_singleton(artifacts, 'second')

        assert second.artifact_id == first.artifact_id
        assert Path(second.path) != Path(first.path)
        assert read_artifact_text(second) == 'second'
        assert not Path(first.path).exists()
        assert _task_files(artifacts) == [Path(second.path).name]
    finally:
        store.close()


def test_reader_contention_retries_then_lands(tmp_path, policies_guard, sleeps, monkeypatch):
    store, artifacts = _singleton_store(tmp_path)
    try:
        first = _write_singleton(artifacts, 'first')
        calls = _flaky_replace(
            monkeypatch,
            [_contention(5), _contention(32)],
        )

        second = _write_singleton(artifacts, 'second')

        assert len(calls) == 3
        assert all(target != Path(first.path) for target in calls)
        assert sleeps == [0.025, 0.025]
        assert second.artifact_id == first.artifact_id
        assert read_artifact_text(second) == 'second'
        assert not Path(f'{second.path}.tmp').exists()
        assert not Path(first.path).exists()
    finally:
        store.close()


def test_contention_gives_up_after_four_attempts_and_clears_tmp(tmp_path, policies_guard, sleeps, monkeypatch):
    store, artifacts = _singleton_store(tmp_path)
    try:
        first = _write_singleton(artifacts, 'first')
        calls = _flaky_replace(monkeypatch, [_contention(5)] * 4)

        with pytest.raises(PermissionError):
            _write_singleton(artifacts, 'second')

        # 档位是定稿数字：改名最多试 4 次、间隔 25 ms
        assert len(calls) == 4
        assert sleeps == [0.025, 0.025, 0.025]
        # 放弃后旧正文必须原样还在、指针不动，且不残留 .tmp（否则下一回合仍撞同一份脏文件）
        assert read_artifact_text(artifacts.get_artifact(first.artifact_id)) == 'first'
        assert str(artifacts.get_artifact(first.artifact_id).path) == str(first.path)
        assert not any(name.endswith('.tmp') for name in _task_files(artifacts))
    finally:
        store.close()


def test_non_contention_error_is_not_retried(tmp_path, policies_guard, sleeps, monkeypatch):
    store, artifacts = _singleton_store(tmp_path)
    try:
        first = _write_singleton(artifacts, 'first')
        refused = PermissionError(errno.EACCES, 'access denied by acl')
        refused.winerror = 1312  # ERROR_INVALID_SERVER_STATE：不是争用，重试也不会好
        calls = _flaky_replace(monkeypatch, [refused])

        with pytest.raises(PermissionError):
            _write_singleton(artifacts, 'second')

        assert len(calls) == 1
        assert sleeps == []
        assert read_artifact_text(first) == 'first'  # 非争用失败同样不能碰坏旧正文
    finally:
        store.close()


def test_locked_previous_file_does_not_fail_the_write_and_is_retired_later(tmp_path, policies_guard, monkeypatch):
    """旧文件被读端开着（Windows 上删不掉）不许把这一笔写带崩。"""
    store, artifacts = _singleton_store(tmp_path)
    try:
        first = _write_singleton(artifacts, 'first')
        original_unlink = Path.unlink
        locked: set[str] = set()

        def _unlink(self: Path, *args, **kwargs):
            if str(self) in locked:
                raise PermissionError(errno.EACCES, CONTENTION_MESSAGE)
            return original_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, 'unlink', _unlink)
        locked.add(str(first.path))

        second = _write_singleton(artifacts, 'second')

        assert read_artifact_text(second) == 'second'
        assert Path(first.path).exists()  # 读端还开着，这一拍删不掉

        locked.clear()
        third = _write_singleton(artifacts, 'third')

        assert read_artifact_text(third) == 'third'
        assert not Path(first.path).exists()  # 下一次写把欠着的旧文件清掉
        assert not Path(second.path).exists()
        assert _task_files(artifacts) == [Path(third.path).name]
    finally:
        store.close()
