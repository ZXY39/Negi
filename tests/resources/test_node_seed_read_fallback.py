"""种子读取：导航读不出来时按 artifact 行直读，并把"哪种读不出来"带进状态。

种子是上一份真实发出去的请求，它能不能用不该由内容导航的读限/包装层决定；
读不出来时状态带详情，采纳来源标签把它带出去，排障不必再猜。
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace

from main.runtime.node_runner import NodeRunner
from main.runtime.react_loop import ReActToolLoop


class _Store:
    def __init__(self, records: dict[str, object]) -> None:
        self._records = records

    def get_artifact(self, artifact_id: str):
        return self._records.get(artifact_id)


def _runner(records: dict[str, object]):
    return SimpleNamespace(_store=_Store(records))


def _record(path: Path, encoding: str = "plain"):
    return SimpleNamespace(path=str(path), content_encoding=encoding)


def test_direct_read_returns_the_artifact_body(tmp_path: Path) -> None:
    path = tmp_path / "artifact_1.json"
    path.write_text(json.dumps({"request_messages": [{"role": "system", "content": "sys"}]}), encoding="utf-8")

    text, detail = NodeRunner._read_seed_artifact_directly(
        _runner({"artifact:1": _record(path)}), "artifact:1"
    )

    assert detail == "direct"
    assert json.loads(text)["request_messages"]


def test_direct_read_handles_gzip(tmp_path: Path) -> None:
    path = tmp_path / "artifact_2.json.gz"
    path.write_bytes(
        gzip.compress(json.dumps({"request_messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"))
    )

    text, detail = NodeRunner._read_seed_artifact_directly(
        _runner({"artifact:2": _record(path, encoding="gzip")}), "artifact:2"
    )

    assert detail == "direct"
    assert json.loads(text)["request_messages"][0]["content"] == "hi"


def test_direct_read_names_a_missing_row() -> None:
    text, detail = NodeRunner._read_seed_artifact_directly(_runner({}), "artifact:404")

    assert text == ""
    assert detail == "row_missing"


def test_direct_read_names_a_missing_file(tmp_path: Path) -> None:
    text, detail = NodeRunner._read_seed_artifact_directly(
        _runner({"artifact:3": _record(tmp_path / "gone.json")}), "artifact:3"
    )

    assert text == ""
    assert detail == "file_missing"


def test_direct_read_rejects_a_non_artifact_ref() -> None:
    text, detail = NodeRunner._read_seed_artifact_directly(_runner({}), "path:some/file.json")

    assert text == ""
    assert detail == "ref_not_artifact"


def test_seed_read_falls_back_to_the_direct_read(tmp_path: Path) -> None:
    path = tmp_path / "artifact_4.json"
    path.write_text(
        json.dumps({"artifact_persistence_mode": "full", "request_messages": [{"role": "system", "content": "sys"}]}),
        encoding="utf-8",
    )
    runner = SimpleNamespace(
        _store=_Store({"artifact:4": _record(path)}),
        _log_service=SimpleNamespace(
            read_runtime_frame=lambda task_id, node_id: {},
            resolve_content_ref=lambda ref: "",
        ),
        _request_messages_from_payload=NodeRunner._request_messages_from_payload,
        _provider_input_messages_from_payload=NodeRunner._provider_input_messages_from_payload,
    )
    runner._read_seed_artifact_directly = (
        lambda ref: NodeRunner._read_seed_artifact_directly(runner, ref)
    )
    node = SimpleNamespace(node_id="node:1", metadata={"latest_runtime_actual_request_ref": "artifact:4"})
    task = SimpleNamespace(task_id="task:1")

    messages, state = NodeRunner._latest_actual_request_seed_messages(runner, task=task, node=node)

    assert state == "ok:direct"
    assert messages == [{"role": "system", "content": "sys"}]


def test_fallback_source_carries_the_detail() -> None:
    assert (
        ReActToolLoop._fallback_source_from_state("unreadable:row_missing")
        == "fallback_seed_unreadable:row_missing"
    )
    assert ReActToolLoop._fallback_source_from_state("unreadable") == "fallback_seed_unreadable"
    assert ReActToolLoop._fallback_source_from_state("no_artifact") == "fallback_no_artifact"
