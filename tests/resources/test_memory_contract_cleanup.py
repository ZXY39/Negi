from __future__ import annotations

from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import yaml
from typer.testing import CliRunner

from g3ku.utils.helpers import sync_workspace_templates


class _ConsoleStub:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def print(self, *args, **kwargs) -> None:
        _ = kwargs
        self.messages.append(" ".join(str(item) for item in args))


def test_sync_workspace_templates_no_longer_creates_memory_history_placeholder(tmp_path: Path) -> None:
    created = sync_workspace_templates(tmp_path, silent=True)

    assert "memory/MEMORY.md" in created
    assert "memory/HISTORY.md" not in created
    assert (tmp_path / "memory" / "MEMORY.md").exists()
    assert not (tmp_path / "memory" / "HISTORY.md").exists()


def test_status_reports_current_memory_runtime_contract_without_legacy_store_fields(
    monkeypatch,
    tmp_path: Path,
) -> None:
    commands = import_module("g3ku.cli.commands")
    config_path = tmp_path / ".g3ku" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("{}", encoding="utf-8")

    workspace = tmp_path
    memory_dir = workspace / "memory"
    notes_dir = memory_dir / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (memory_dir / "MEMORY.md").write_text("", encoding="utf-8")
    (memory_dir / "queue.jsonl").write_text("", encoding="utf-8")
    (memory_dir / "ops.jsonl").write_text("", encoding="utf-8")

    console = _ConsoleStub()
    monkeypatch.setattr(commands, "console", console)
    monkeypatch.setattr("g3ku.config.loader.get_config_path", lambda: config_path)
    monkeypatch.setattr(
        "g3ku.config.loader.load_config",
        lambda: SimpleNamespace(
            workspace_path=workspace,
            resolve_role_model_key=lambda role: f"{role}_model",
            get_role_model_routes=lambda scope: [SimpleNamespace(type="model", model_key=f"{scope}_model")],
            agents=SimpleNamespace(defaults=SimpleNamespace(runtime="langgraph")),
            providers=SimpleNamespace(),
        ),
    )
    monkeypatch.setattr(
        commands,
        "_load_memory_runtime_settings",
        lambda _config: SimpleNamespace(
            enabled=True,
            document=SimpleNamespace(memory_file="memory/MEMORY.md", notes_dir="memory/notes"),
            queue=SimpleNamespace(queue_file="memory/queue.jsonl", ops_file="memory/ops.jsonl"),
        ),
    )
    monkeypatch.setattr("g3ku.providers.registry.PROVIDERS", [])

    runner = CliRunner()
    result = runner.invoke(commands.app, ["status"])
    output = "\n".join(console.messages)

    assert result.exit_code == 0
    assert "Memory Notebook:" in output
    assert "Memory Notes Dir:" in output
    assert "Memory Queue:" in output
    assert "Memory Ops Log:" in output
    assert "Memory Mode:" not in output
    assert "Memory Store(SQLite):" not in output
    assert "Memory Store(Qdrant):" not in output
    assert "Memory Pending File:" not in output
    assert "Memory Audit File:" not in output


def test_memory_runtime_manifest_drops_legacy_transition_fields() -> None:
    manifest = yaml.safe_load((Path("tools") / "memory_runtime" / "resource.yaml").read_text(encoding="utf-8")) or {}
    settings = dict(manifest.get("settings") or {})

    assert "mode" not in settings
    assert "backend" not in settings
    assert "bootstrap_mode" not in settings
    assert "compat" not in settings


def test_memory_tools_config_no_longer_exposes_legacy_transition_fields() -> None:
    from g3ku.config.schema import MemoryToolsConfig

    payload = MemoryToolsConfig().model_dump(mode="python")

    assert "mode" not in payload
    assert "backend" not in payload
    assert "bootstrap_mode" not in payload
    assert "compat" not in payload
    assert "store" not in payload
    assert "retrieval" not in payload
    assert "embedding" not in payload
    assert "catalog_summary" not in payload


def test_capacity_and_dream_defaults_agree_in_schema_and_resource() -> None:
    """The shipped resource is the live anchor; the schema is only the missing-field default."""

    from g3ku.config.schema import MemoryToolsConfig

    cfg = MemoryToolsConfig()
    manifest = yaml.safe_load((Path("tools") / "memory_runtime" / "resource.yaml").read_text(encoding="utf-8")) or {}
    settings = dict(manifest.get("settings") or {})
    document = dict(settings.get("document") or {})
    dream = dict(settings.get("dream") or {})

    assert cfg.document.document_max_chars == 96000
    assert cfg.document.compress_trigger_chars == 80000
    assert cfg.document.compress_target_chars == 56000
    assert document["document_max_chars"] == 96000
    assert document["compress_trigger_chars"] == 80000
    assert document["compress_target_chars"] == 56000

    assert cfg.dream.trigger_changes == 100
    assert cfg.dream.min_interval_seconds == 43200
    assert cfg.dream.max_interval_seconds == 86400
    assert dream["trigger_changes"] == 100
    assert dream["min_interval_seconds"] == 43200
    assert dream["max_interval_seconds"] == 86400

    # The ladder and the dream cadence must stay ordered.
    assert 56000 < 80000 < 96000
    assert 43200 < 86400

    # Two-layer switch stays as it is: schema off, shipped resource on.
    assert cfg.dream.enabled is False
    assert dream["enabled"] is True


def test_runtime_fallbacks_no_longer_return_the_old_numbers() -> None:
    """A config object without the numeric fields must not fall back to the old capacity."""

    from g3ku.agent import memory_agent_runtime as module

    bare_document = SimpleNamespace()
    assert module._document_max_chars(bare_document) == 96000
    assert module._compress_trigger_chars(bare_document) == 80000
    assert module._compress_target_chars(bare_document) == 56000

    bare_dream = SimpleNamespace()
    assert module._dream_trigger_changes(bare_dream) == 100
    assert module._dream_min_interval_seconds(bare_dream) == 43200
    assert module._dream_max_interval_seconds(bare_dream) == 86400

    strategy = module.MemoryStrategyV2(
        SimpleNamespace(
            document=SimpleNamespace(),
            queue=SimpleNamespace(review_interval_turns=5),
        )
    )
    assert strategy._document_max_chars == 96000


def test_explicit_resource_values_win_over_the_defaults() -> None:
    from g3ku.agent import memory_agent_runtime as module

    document = SimpleNamespace(
        document_max_chars=20000,
        compress_trigger_chars=16000,
        compress_target_chars=13000,
    )
    assert module._document_max_chars(document) == 20000
    assert module._compress_trigger_chars(document) == 16000
    assert module._compress_target_chars(document) == 13000

    dream = SimpleNamespace(trigger_changes=2, min_interval_seconds=0, max_interval_seconds=0)
    assert module._dream_trigger_changes(dream) == 2
    assert module._dream_min_interval_seconds(dream) == 0
    # An explicit zero keeps the time-only fallback switched off.
    assert module._dream_max_interval_seconds(dream) == 0
