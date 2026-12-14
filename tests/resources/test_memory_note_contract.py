from __future__ import annotations

from pathlib import Path

import yaml

from g3ku.agent.tools.memory_note import MemoryNoteTool
from g3ku.runtime.frontdoor._ceo_runtime_ops import _provider_visible_tool_contract

_ROOT = Path(__file__).resolve().parents[2]


def test_memory_note_description_carries_handle_shape_and_invention_ban() -> None:
    tool = MemoryNoteTool(manager=object())

    description, _schema = _provider_visible_tool_contract(tool)

    assert "after `note:`" in description
    assert "Never invent" in description
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in description)


def test_memory_note_manifest_description_matches_the_model_surface() -> None:
    manifest = yaml.safe_load(
        (_ROOT / "tools/memory_note/resource.yaml").read_text(encoding="utf-8")
    )
    tool = MemoryNoteTool(manager=object())

    assert " ".join(str(manifest["description"]).split()) == " ".join(tool.description.split())
