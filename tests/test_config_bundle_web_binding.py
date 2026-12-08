"""配置包导入不许改掉本机正在用的 web 绑定。

回归的现象：把一台机器的配置打成包、导进同机的第二实例（用 `--port 18791` 起着的），
包里的 `web.port=18790` 会把目标机的配置覆盖回 18790 —— 之后不带 `--port` 启动就与另一台
实例抢同一个端口，表现是「启动不了」（同机两套部署是常态，`.g3ku/config.json` 里那个号
本来就是另一台的）。

判据：`web.host` / `web.port` 属于本机运行事实，导入保留本机现值（优先本进程实际绑定的
端口，其次导入前 config.json 的值）；新装设备没有本机绑定时才让包里的值落地。
"""

from __future__ import annotations

import base64
import json

from g3ku.config.config_bundle import CONFIG_FILENAME, _preserve_local_web_binding


def _encoded(config: dict) -> str:
    return base64.b64encode(json.dumps(config).encode("utf-8")).decode("ascii")


def _decoded(blob: str) -> dict:
    return json.loads(base64.b64decode(blob))


def _workspace(tmp_path, web: dict | None):
    root = tmp_path / "ws"
    (root / ".g3ku").mkdir(parents=True, exist_ok=True)
    config: dict = {"models": {"primary": "kept-from-bundle"}}
    if web is not None:
        config["web"] = web
    (root / CONFIG_FILENAME).write_text(json.dumps(config), encoding="utf-8")
    return root


def test_bundle_web_section_does_not_override_local_binding(tmp_path):
    root = _workspace(tmp_path, {"host": "127.0.0.1", "port": 18791})
    entries = {CONFIG_FILENAME: _encoded({
        "web": {"host": "0.0.0.0", "port": 18790},
        "models": {"primary": "from-bundle"},
        "toolSecrets": {"k": "v"},
    })}

    kept = _preserve_local_web_binding(entries, root)

    assert kept == {"host": "127.0.0.1", "port": 18791}
    merged = _decoded(entries[CONFIG_FILENAME])
    assert merged["web"] == {"host": "127.0.0.1", "port": 18791}
    # 其余键仍然由包覆盖：这条只讲 web 段，不扩大成「什么都不导入」。
    assert merged["models"] == {"primary": "from-bundle"}
    assert merged["toolSecrets"] == {"k": "v"}


def test_running_port_wins_over_stale_config(tmp_path):
    """本机 config 还是老值、但进程已经绑在别处：以实际绑定的那个为准。"""
    root = _workspace(tmp_path, {"host": "127.0.0.1", "port": 18790})
    entries = {CONFIG_FILENAME: _encoded({"web": {"host": "0.0.0.0", "port": 18790}})}

    kept = _preserve_local_web_binding(entries, root, bound_port=18791)

    assert kept["port"] == 18791
    assert _decoded(entries[CONFIG_FILENAME])["web"]["port"] == 18791


def test_negative_control_fresh_install_keeps_bundle_value(tmp_path):
    """新装设备没有本机绑定：包里的值必须原样落地，不能被"保留"逻辑吃掉。"""
    root = _workspace(tmp_path, None)
    entries = {CONFIG_FILENAME: _encoded({"web": {"host": "0.0.0.0", "port": 18790}})}

    kept = _preserve_local_web_binding(entries, root)

    assert kept == {}
    assert _decoded(entries[CONFIG_FILENAME])["web"] == {"host": "0.0.0.0", "port": 18790}


def test_negative_control_without_web_entry_is_noop(tmp_path):
    """包里没有 config.json（只导入别的面）：不碰 entries。"""
    root = _workspace(tmp_path, {"host": "127.0.0.1", "port": 18791})
    entries = {"memory/MEMORY.md": "Zm9v"}

    assert _preserve_local_web_binding(entries, root) == {}
    assert entries == {"memory/MEMORY.md": "Zm9v"}


def test_negative_control_raw_bundle_value_before_and_after(tmp_path):
    """改前/改后对照：同一份 entries，未处理时是包里的 18790，处理后才是 18791。

    这正是这个修复要防的那一幕：不做保留，包里的号就原样落地。
    """
    root = _workspace(tmp_path, {"host": "127.0.0.1", "port": 18791})
    entries = {CONFIG_FILENAME: _encoded({"web": {"host": "0.0.0.0", "port": 18790}})}
    before = _decoded(entries[CONFIG_FILENAME])["web"]["port"]
    assert before == 18790

    _preserve_local_web_binding(entries, root)

    after = _decoded(entries[CONFIG_FILENAME])["web"]["port"]
    assert (before, after) == (18790, 18791)


def test_wiring_import_and_endpoint():
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    bundle = (repo / "g3ku" / "config" / "config_bundle.py").read_text(encoding="utf-8")
    endpoint = (repo / "main" / "api" / "bootstrap_rest.py").read_text(encoding="utf-8")
    assert "_preserve_local_web_binding(entries, root, bound_port=bound_port)" in bundle
    assert '"web_binding_kept": web_binding_kept,' in bundle
    assert "bound_port=bound_port," in endpoint
    assert "from g3ku.web.launcher import active_web_port" in endpoint
