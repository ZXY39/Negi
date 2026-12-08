from __future__ import annotations

from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, Field

from g3ku.config.schema import Base, MemoryToolsConfig
from g3ku.resources.manifest import load_manifest
from g3ku.resources.models import ToolResourceDescriptor

T = TypeVar("T", bound=BaseModel)


class ExecToolSettings(Base):
    # exec 的运行时长上限已并入统一工具 timeout 合同（调用参数 > 全局默认），
    # 不再保留工具级独立超时配置。
    path_append: str = ""
    restrict_to_workspace: bool = False
    # 破坏性命令黑名单默认开启；命中后走白名单豁免/操作者审批（exec_approvals）。
    enable_safety_guard: bool = True
    # 缺省执行档位：全权限。持久化记录（metadata.execution_mode）优先于这里，
    # 管理端显式切回 governed 的实例不受影响；认不出的脏值在 normalize 里仍落 governed。
    execution_mode: str = "full_access"


class FilesystemToolSettings(Base):
    restrict_to_workspace: bool = False
    edit_validation_enabled: bool = True
    edit_validation_timeout_seconds: int = 20
    edit_validation_rollback_on_failure: bool = True
    edit_validation_default_commands: list[str] = Field(default_factory=list)
    edit_validation_commands_by_ext: dict[str, list[str]] = Field(
        default_factory=lambda: {'.py': ['python -m py_compile {path}']}
    )
    write_validation_enabled: bool = True
    write_validation_timeout_seconds: int = 20
    write_validation_rollback_on_failure: bool = True
    write_validation_default_commands: list[str] = Field(default_factory=list)
    write_validation_commands_by_ext: dict[str, list[str]] = Field(
        default_factory=lambda: {'.py': ['python -m py_compile {path}']}
    )


class ContentToolSettings(Base):
    restrict_to_workspace: bool = False
    # 超过阈值的文本目标改由 ripgrep 流式搜索（大文件能力与速度）；不超过阈值的
    # 目标保持整读实现逐字节不变——进程启动成本高于省下的扫描时间。
    rg_search_threshold_bytes: int = 1 * 1024 * 1024
    rg_search_max_bytes: int = 256 * 1024 * 1024
    # 显式指定 rg 可执行文件（空 = PATH → 安装器落点 ~/.local/bin 自动探测）。
    rg_path: str = ""


class FilesystemStatToolSettings(Base):
    # 只读测量工具：默认允许测量 workspace 之外的目标（交付物常落在桌面/输出目录），
    # 需要收紧时置 true 把作用域限定在 workspace 内。
    restrict_to_workspace: bool = False


class MemoryRuntimeSettings(MemoryToolsConfig):
    pass


class SkillInstallerToolSettings(Base):
    download_timeout: int = 30
    git_timeout: int = 120
    auto_prefer: str = "git"


def raw_tool_settings_from_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    payload = (metadata or {}).get("settings") if isinstance(metadata, dict) else None
    return dict(payload or {}) if isinstance(payload, dict) else {}


def raw_timeout_policy_from_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """resource.yaml 顶层 `timeout_policy` 声明块（清单声明式 timeout 策略）。"""
    payload = (metadata or {}).get("timeout_policy") if isinstance(metadata, dict) else None
    return dict(payload or {}) if isinstance(payload, dict) else {}


def resolve_universal_timeout_flag(
    handler: Any,
    metadata: dict[str, Any] | None,
    *,
    handler_attr: str,
    policy_key: str,
) -> bool:
    """统一 timeout 标志解析：handler 类属性或清单 timeout_policy 任一为真即 True。

    OR 语义有方向性：清单只能追加豁免/自持/隐藏这类 opt-in 特殊行为，不能
    撤销 handler 已在代码层声明的合同（内置工具不受清单误配影响）。清单声明
    `self_enforced: true` 要求 handler 自行消费 `timeout` 入参并结构化收尾，
    否则该工具将处于无任何时限的状态。
    """
    if bool(getattr(handler, handler_attr, False)):
        return True
    return bool(raw_timeout_policy_from_metadata(metadata).get(policy_key, False))


def raw_recovery_policy_from_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """resource.yaml 顶层 `recovery_policy` 声明块（停机恢复车道档位）。"""
    payload = (metadata or {}).get("recovery_policy") if isinstance(metadata, dict) else None
    return dict(payload or {}) if isinstance(payload, dict) else {}


def resolve_recovery_rerun_safe(handler: Any, metadata: dict[str, Any] | None) -> bool:
    """可重放判定：handler 类属性或清单 `recovery_policy.rerun_safe` 任一为真即真。

    只有恢复车道读它，且 exec/shell 与 filesystem 写族在代码里先于该判定，
    清单声明无法把这两族的判档放轻。
    """
    if bool(getattr(handler, "rerun_safe", False)):
        return True
    return bool(raw_recovery_policy_from_metadata(metadata).get("rerun_safe", False))


def raw_tool_settings_from_descriptor(descriptor: ToolResourceDescriptor | None) -> dict[str, Any]:
    return raw_tool_settings_from_metadata(getattr(descriptor, "metadata", None))


def raw_tool_settings_from_runtime(runtime: Any) -> dict[str, Any]:
    payload = getattr(runtime, "tool_settings", None)
    return dict(payload or {}) if isinstance(payload, dict) else {}


def raw_tool_secrets_from_config(app_config: Any, tool_name: str) -> dict[str, Any]:
    secrets = getattr(app_config, "tool_secrets", None)
    if isinstance(secrets, dict):
        payload = secrets.get(str(tool_name or "").strip()) or {}
        return dict(payload or {}) if isinstance(payload, dict) else {}
    return {}


def raw_tool_secrets_from_runtime(runtime: Any) -> dict[str, Any]:
    payload = getattr(runtime, "tool_secrets", None)
    return dict(payload or {}) if isinstance(payload, dict) else {}


def validate_tool_settings(model_cls: type[T], payload: dict[str, Any] | None, *, tool_name: str) -> T:
    try:
        return model_cls.model_validate(dict(payload or {}))
    except Exception as exc:
        raise ValueError(f"invalid settings for tool '{tool_name}': {exc}") from exc


def runtime_tool_settings(runtime: Any, model_cls: type[T], *, tool_name: str | None = None) -> T:
    resolved_name = str(tool_name or getattr(getattr(runtime, "resource_descriptor", None), "name", "") or "tool").strip()
    return validate_tool_settings(model_cls, raw_tool_settings_from_runtime(runtime), tool_name=resolved_name)


def load_tool_settings_from_manifest(workspace: Path, tool_name: str, model_cls: type[T]) -> T:
    manifest_path = Path(workspace) / "tools" / str(tool_name or "").strip() / "resource.yaml"
    data = load_manifest(manifest_path)
    return validate_tool_settings(model_cls, raw_tool_settings_from_metadata(data), tool_name=tool_name)
