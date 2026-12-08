"""Configuration loading utilities."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import UTC, datetime
from importlib.resources import files as resource_files
from pathlib import Path
from typing import Any
from uuid import uuid4

from g3ku.config.schema import DEFAULT_ROLE_MAX_CONCURRENCY, DEFAULT_ROLE_MAX_ITERATIONS, Config
from g3ku.llm_config.migration import migrate_raw_config_if_needed
from g3ku.security.bootstrap import (
    apply_config_secret_entries,
    extract_config_secret_entries,
    get_bootstrap_security_service,
    strip_config_secret_entries,
)


def _project_config_path() -> Path:
    return Path.cwd() / ".g3ku" / "config.json"


def _project_example_config_path() -> Path:
    return Path.cwd() / ".g3ku" / "config.example.json"


def get_config_path() -> Path:
    """Get the project-local configuration file path."""
    return _project_config_path()


def get_example_config_path() -> Path:
    """Get the project-local example configuration file path."""
    return _project_example_config_path()


def get_data_dir() -> Path:
    """Get the g3ku data directory."""
    from g3ku.utils.helpers import get_data_path

    return get_data_path()


def _bundled_example_config_text() -> tuple[str, str] | None:
    try:
        resource = resource_files("g3ku") / "templates" / "config.example.json"
    except Exception:
        return None
    if not resource.is_file():
        return None
    return resource.read_text(encoding="utf-8"), "bundled:g3ku/templates/config.example.json"


def _read_example_config_text(example_path: Path | None = None) -> tuple[str, str]:
    if example_path is not None:
        path = Path(example_path)
        try:
            return path.read_text(encoding="utf-8"), str(path)
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"Required config example file not found: {path}. "
                f"Create {get_example_config_path()} or restore the bundled config example."
            ) from exc

    project_example = get_example_config_path()
    if project_example.exists():
        return project_example.read_text(encoding="utf-8"), str(project_example)

    bundled = _bundled_example_config_text()
    if bundled is not None:
        return bundled

    raise FileNotFoundError(
        "Required config example file not found. "
        f"Checked project-local path {project_example} and bundled template g3ku/templates/config.example.json."
    )


def _load_json_text(raw: str, source: str) -> dict[str, Any]:
    if not raw.strip():
        raise ValueError(f"Required config file is empty: {source}. Populate {get_config_path()} before starting g3ku.")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Failed to parse JSON config from {source}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Config root must be a JSON object: {source}")
    return data


def ensure_startup_config_ready(config_path: Path | None = None) -> bool:
    """Apply safe first-start bootstrap tweaks before loading runtime config.

    If the project config file does not exist, create a strict workspace-local
    config with no managed models configured yet. This keeps freshly cloned
    environments blank until the user adds their own model bindings.
    """
    path = Path(config_path) if config_path is not None else get_config_path()
    if not path.exists():
        blank_config = Config()
        save_config(blank_config, path)
        from loguru import logger

        logger.info(
            "Config bootstrapped with an empty model catalog: {}. "
            "Add your own model bindings before using LLM features.",
            path,
        )
        return True
    return False


def _load_json_file(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Required config file not found: {path}. Create {get_config_path()} before starting g3ku."
        ) from exc

    return _load_json_text(raw, str(path))


def _path_exists(data: dict[str, Any], path: tuple[str, ...]) -> bool:
    current: Any = data
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return False
        current = current[key]
    return True


def _leaf_paths(value: Any, prefix: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    if isinstance(value, dict):
        out: list[tuple[str, ...]] = []
        for key, child in value.items():
            out.extend(_leaf_paths(child, prefix + (key,)))
        return out
    return [prefix]


def _provider_payload(cfg: Config, provider_name: str) -> dict[str, object]:
    provider_cfg = getattr(cfg.providers, provider_name)
    return {
        "apiKey": provider_cfg.api_key,
        "apiBase": provider_cfg.api_base,
        "extraHeaders": provider_cfg.extra_headers,
    }


_LEGACY_MODEL_PAYLOAD_FIELDS = (
    "providerModel",
    "provider_model",
    "apiKey",
    "api_key",
    "apiBase",
    "api_base",
    "extraHeaders",
    "extra_headers",
    "maxTokens",
    "max_tokens",
    "temperature",
    "reasoningEffort",
    "reasoning_effort",
)


def _ensure_no_removed_model_fields(raw_data: dict[str, Any]) -> None:
    legacy_paths = (
        ("agents", "defaults", "model"),
        ("agents", "multiAgent", "orchestratorModel"),
        ("agents", "multi_agent", "orchestrator_model"),
    )
    hits = [".".join(path) for path in legacy_paths if _path_exists(raw_data, path)]
    if hits:
        preview = ", ".join(hits)
        raise ValueError(
            "Current config only supports models.catalog + models.roles + orchestrator_model_key. "
            f"Remove legacy fields from {get_config_path()}: {preview}"
        )


def _ensure_no_removed_role_scopes(raw_data: dict[str, Any]) -> None:
    models = raw_data.get("models") if isinstance(raw_data.get("models"), dict) else None
    roles = models.get("roles") if isinstance(models, dict) else None
    if isinstance(roles, dict) and "agent" in roles:
        raise ValueError(
            "models.roles.agent has been removed. "
            f"Move its model chain to models.roles.ceo in {get_config_path()} and delete models.roles.agent."
        )


def _ensure_no_removed_tools_config(raw_data: dict[str, Any]) -> None:
    if "tools" not in raw_data:
        return
    raise ValueError(
        "config.tools has been removed. Move non-secret tool settings into tools/*/resource.yaml settings, "
        "and move secrets into top-level toolSecrets in .g3ku/config.json."
    )


def _ensure_no_removed_channel_config(raw_data: dict[str, Any]) -> None:
    channels = raw_data.get("channels")
    if not isinstance(channels, dict):
        return
    legacy_keys = sorted(str(key) for key in channels.keys())
    raise ValueError(
        "Legacy channels config has been removed. "
        "Built-in IM channels were replaced by the External Agent API "
        "(docs/architecture/external-agent-api.md) with standalone bridge processes; "
        f"remove channels.* from {get_config_path()}. Found: {', '.join(legacy_keys)}"
    )


def _migrate_removed_china_bridge_config(raw_data: dict[str, Any]) -> bool:
    """Strip the retired ``chinaBridge`` section from legacy configs.

    The China channel subsystem was removed; the root config schema forbids
    extra fields, so the section must be pruned before validation. Returning
    ``True`` lets ``load_config`` re-save the pruned config once.
    """
    changed = False
    for key in ("chinaBridge", "china_bridge"):
        if key in raw_data:
            raw_data.pop(key)
            changed = True
    return changed


def _migrate_legacy_qq_bot_account(raw_data: dict[str, Any]) -> bool:
    """把旧的单账号 ``qqBot`` 形状折进 ``qqBot.accounts``。

    必须在密钥覆盖层贴回**之后**调用：早于它时 ``appSecret`` 还是磁盘上的空占位，折出来
    的账号没有密钥，而保存时 ``clear_updates`` 会清掉旧覆盖层键 ⇒ 密钥当场丢失。
    """
    qq_bot = raw_data.get("qqBot")
    if not isinstance(qq_bot, dict):
        return False
    legacy_app_id = str(qq_bot.get("appId") or qq_bot.get("app_id") or "").strip()
    legacy_keys = ("appId", "app_id", "appSecret", "app_secret", "sandbox")
    if not legacy_app_id and not any(key in qq_bot for key in legacy_keys):
        return False
    accounts = qq_bot.get("accounts")
    folded = dict(accounts) if isinstance(accounts, dict) else {}
    if legacy_app_id and all(legacy_app_id != str(key) for key in folded):
        folded[legacy_app_id] = {
            "appSecret": str(qq_bot.get("appSecret") or qq_bot.get("app_secret") or ""),
            "sandbox": bool(qq_bot.get("sandbox", False)),
            "enabled": True,
            "label": "",
        }
    qq_bot["accounts"] = folded
    for stale in legacy_keys:
        qq_bot.pop(stale, None)
    return True


def _migrate_legacy_gateway_config(raw_data: dict[str, Any]) -> bool:
    gateway = raw_data.get("gateway")
    if not isinstance(gateway, dict):
        return False

    web = raw_data.get("web")
    if not isinstance(web, dict):
        web = {}
        raw_data["web"] = web

    changed = False
    host = gateway.get("host")
    if host is not None and not str(web.get("host") or "").strip():
        web["host"] = host
        changed = True

    port = gateway.get("port")
    if port is not None and web.get("port") in {None, ""}:
        web["port"] = port
        changed = True

    raw_data.pop("gateway", None)
    return True or changed


def _ensure_no_removed_gateway_config(raw_data: dict[str, Any]) -> None:
    gateway = raw_data.get("gateway")
    if not isinstance(gateway, dict):
        return
    raise ValueError(
        "Legacy gateway config has been removed. "
        f"Move gateway.host/gateway.port to web.host/web.port in {get_config_path()} and delete gateway."
    )


def _ensure_supported_llm_records(workspace: Path) -> None:
    """Fail fast when remaining llm-config records use removed protocols."""
    from g3ku.llm_config.enums import ProtocolAdapter
    from g3ku.llm_config.facade import LLMConfigFacade

    # 从枚举派生，新增协议车道时不会漏（硬编码白名单曾在 anthropic 接入时拒绝存量记录）。
    supported_adapters = {adapter.value for adapter in ProtocolAdapter}
    supported_list = ", ".join(sorted(supported_adapters))
    try:
        facade = LLMConfigFacade(workspace)
        summaries = facade.repository.list_summaries()
    except Exception:
        return
    for summary in summaries:
        try:
            record = facade.repository.get(summary.config_id)
            adapter = str(record.protocol_adapter.value)
        except Exception as exc:
            raise ValueError(
                "Unsupported llm-config record left by an older install.\n"
                f"Original record: config_id={summary.config_id!r}, "
                f"provider={summary.provider_id!r}, model={summary.default_model!r}\n"
                f"Supported protocol adapters: {supported_list}.\n"
                "Example fix: delete this record and recreate it from a current provider template "
                "for the same endpoint."
            ) from exc
        if adapter not in supported_adapters:
            raise ValueError(
                "Unsupported protocol adapter in llm-config record.\n"
                f"Original record: config_id={summary.config_id!r}, protocol_adapter={adapter!r}\n"
                f"Supported protocol adapters: {supported_list}.\n"
                "Example fix: recreate this record from a current provider template."
            )


def _referenced_provider_names(cfg: Config) -> list[str]:
    names: set[str] = set()

    for item in list(cfg.models.catalog or []):
        provider_model = str(getattr(item, "provider_model", "") or "").strip()
        if not provider_model and str(getattr(item, "llm_config_id", "") or "").strip():
            try:
                from g3ku.llm_config.facade import LLMConfigFacade

                provider_model = str(
                    LLMConfigFacade(cfg.workspace_path).get_binding(cfg, item.key).get("provider_model") or ""
                ).strip()
            except Exception:
                provider_model = ""
        if not provider_model:
            continue
        provider_name, _ = cfg.parse_provider_model(provider_model)
        names.add(provider_name)

    for provider_name, payload in cfg.providers.model_dump().items():
        if isinstance(payload, dict) and any(value not in (None, "", {}, []) for value in payload.values()):
            names.add(str(provider_name))

    return sorted(names)


def _raw_uses_inline_model_payload(raw_data: dict[str, Any]) -> bool:
    models = raw_data.get("models") if isinstance(raw_data.get("models"), dict) else None
    catalog = (models or {}).get("catalog")
    if not isinstance(catalog, list):
        return False
    for item in catalog:
        if isinstance(item, dict) and any(field_name in item for field_name in _LEGACY_MODEL_PAYLOAD_FIELDS):
            return True
    return False


def _binding_auth_mode(provider_id: str) -> str:
    return "api_key"


def _normalize_inline_model_bindings(cfg: Config) -> bool:
    pending_items = [item for item in cfg.models.catalog if not str(item.llm_config_id or "").strip()]
    if not pending_items:
        return False

    from g3ku.llm_config.facade import LLMConfigFacade
    from g3ku.llm_config.models import ProviderConfigDraft

    facade = LLMConfigFacade(cfg.workspace_path)
    changed = False
    for item in pending_items:
        provider_id, model_id = cfg.parse_provider_model(str(item.provider_model or "").strip())
        provider_cfg = getattr(cfg.providers, provider_id, None)
        draft = ProviderConfigDraft(
            provider_id=provider_id,
            capability="chat",
            auth_mode=_binding_auth_mode(provider_id),
            api_key=str(
                item.api_key
                or (provider_cfg.api_key if provider_cfg is not None else "")
                or ""
            ).strip(),
            base_url=str(
                item.api_base
                or (provider_cfg.api_base if provider_cfg is not None else "")
                or ""
            ).strip(),
            default_model=model_id,
            parameters={
                **(
                    {"temperature": float(item.temperature)}
                    if item.temperature is not None
                    else {}
                ),
                **(
                    {"max_tokens": int(item.max_tokens)}
                    if item.max_tokens is not None
                    else {}
                ),
                **(
                    {"reasoning_effort": str(item.reasoning_effort).strip()}
                    if item.reasoning_effort is not None and str(item.reasoning_effort).strip()
                    else {}
                ),
                **(
                    {"context_window_tokens": int(item.context_window_tokens)}
                    if getattr(item, "context_window_tokens", None) is not None
                    else {}
                ),
                **(
                    {"request_timeout_seconds": float(item.request_timeout_seconds)}
                    if getattr(item, "request_timeout_seconds", None) is not None
                    else {}
                ),
            },
            extra_headers=dict(
                item.extra_headers
                or (provider_cfg.extra_headers if provider_cfg is not None else {})
                or {}
            ),
            extra_options={},
        )
        validation = facade.config_service.validate_draft(draft)
        if not validation.valid or validation.normalized_preview is None:
            raise ValueError(f"Failed to normalize model binding for {item.key}")
        record = validation.normalized_preview.model_copy(
            update={
                "config_id": uuid4().hex,
                "created_at": datetime.now(UTC),
                "updated_at": datetime.now(UTC),
            }
        )
        facade._persist_record(record)
        item.llm_config_id = record.config_id
        changed = True
    return changed


def _role_route_payload(entries: list[Any]) -> list[Any]:
    """链的落盘形状：全是 direct model 时保持旧的字符串数组，避免出现无意义的 config
    diff；一旦出现 group entry，整条链改写成 route 对象数组（读侧两种形状都吃）。"""
    items = list(entries or [])
    if all(str(getattr(item, "type", "") or "").strip() == "model" for item in items):
        return [str(getattr(item, "model_key", "") or "").strip() for item in items if getattr(item, "model_key", None)]
    payload: list[dict[str, object]] = []
    for item in items:
        entry_type = str(getattr(item, "type", "") or "model").strip() or "model"
        row: dict[str, object] = {"type": entry_type}
        model_key = str(getattr(item, "model_key", "") or "").strip()
        group_key = str(getattr(item, "group_key", "") or "").strip()
        if model_key:
            row["modelKey"] = model_key
        if group_key:
            row["groupKey"] = group_key
        payload.append(row)
    return payload


def _load_balance_groups_payload(cfg: Config) -> dict[str, dict[str, object]]:
    groups = getattr(cfg.models, "load_balance_groups", None) or {}
    payload: dict[str, dict[str, object]] = {}
    for group_key, group in groups.items():
        payload[str(group_key)] = {
            "enabled": bool(getattr(group, "enabled", True)),
            "maxRetryRounds": int(getattr(group, "max_retry_rounds", 1) or 1),
            "modelKeys": [str(key or "").strip() for key in list(getattr(group, "model_keys", []) or []) if str(key or "").strip()],
        }
    return payload


def _managed_models_payload(cfg: Config) -> tuple[list[dict[str, object]], dict[str, list[Any]]]:
    catalog = []
    for item in cfg.models.catalog:
        payload: dict[str, object] = {
            "key": item.key,
            "llmConfigId": item.llm_config_id,
            "enabled": item.enabled,
            "retryOn": list(item.retry_on or []),
            "retryCount": int(getattr(item, "retry_count", 0) or 0),
            "description": item.description,
            "name": str(getattr(item, "name", "") or ""),
            "imageMultimodalEnabled": bool(getattr(item, "image_multimodal_enabled", False)),
        }
        if getattr(item, "context_window_tokens", None) is not None:
            payload["contextWindowTokens"] = int(getattr(item, "context_window_tokens", 0) or 0)
        if getattr(item, "request_timeout_seconds", None) is not None:
            payload["requestTimeoutSeconds"] = float(getattr(item, "request_timeout_seconds", 0) or 0)
        if getattr(item, "single_api_key_max_concurrency", None) is not None:
            payload["singleApiKeyMaxConcurrency"] = item.single_api_key_max_concurrency
        if getattr(item, "quota_pool_key", None):
            # 只在显式声明时落盘：不给没配的存量配置造出一个 null 字段。
            payload["quotaPoolKey"] = str(item.quota_pool_key)
        if not bool(getattr(item, "reasoning_context_enabled", True)):
            # 默认开，所以只有被操作员关掉的那一行才写；不写就等于下次保存把它静默
            # 抹回 true，而拒收历史带思考位的网关会整链 400。
            payload["reasoningContextEnabled"] = False
        catalog.append(payload)
    routes = {
        "ceo": _role_route_payload(cfg.models.roles.ceo),
        "execution": _role_route_payload(cfg.models.roles.execution),
        "inspection": _role_route_payload(cfg.models.roles.inspection),
        "memory": _role_route_payload(cfg.models.roles.memory),
    }
    return catalog, routes


def _tuned_block(model: Any) -> dict[str, Any]:
    """只保留与 schema 默认值不同的字段。

    `save_config` 用 `_runtime_config_payload` 整体重写 config.json（不是增量合并），
    所以没进这份白名单的旋钮会在任何一次保存后被抹回默认值。可选段按"调过才落盘"
    写入：没调过的节不产生噪声，调过的必须活着回来。
    """
    payload = model.model_dump(by_alias=True)
    defaults = type(model)().model_dump(by_alias=True)
    return {key: value for key, value in payload.items() if value != defaults.get(key)}


def _runtime_config_payload(cfg: Config) -> dict[str, object]:
    catalog, routes = _managed_models_payload(cfg)
    groups = _load_balance_groups_payload(cfg)
    providers = {
        provider_name: _provider_payload(cfg, provider_name)
        for provider_name in _referenced_provider_names(cfg)
    }

    models_payload: dict[str, object] = {
        "catalog": catalog,
        "roles": routes,
    }
    # 空组不落盘：存量 config.json 没有该键时读侧回落到 {}，不产生无意义 diff。
    if groups:
        models_payload["loadBalanceGroups"] = groups

    payload: dict[str, Any] = {
        "agents": {
            "defaults": {
                "workspace": cfg.agents.defaults.workspace,
                "maxTokens": cfg.agents.defaults.max_tokens,
                "temperature": cfg.agents.defaults.temperature,
                "maxToolIterations": cfg.agents.defaults.max_tool_iterations,
                "memoryWindow": cfg.agents.defaults.memory_window,
                "reasoningEffort": cfg.agents.defaults.reasoning_effort,
            },
            "roleIterations": {
                "ceo": cfg.get_role_max_iterations("ceo"),
                "execution": cfg.get_role_max_iterations("execution"),
                "inspection": cfg.get_role_max_iterations("inspection"),
                "memory": cfg.get_role_max_iterations("memory"),
            },
            "roleConcurrency": {
                "ceo": cfg.get_role_max_concurrency("ceo"),
                "execution": cfg.get_role_max_concurrency("execution"),
                "inspection": cfg.get_role_max_concurrency("inspection"),
                "memory": cfg.get_role_max_concurrency("memory"),
            },
            "multiAgent": {
                "orchestratorModelKey": cfg.agents.multi_agent.orchestrator_model_key,
            },
        },
        "models": models_payload,
        "providers": providers,
        "web": {
            "host": cfg.web.host,
            "port": cfg.web.port,
        },
        "toolSecrets": {
            str(name): dict(payload or {})
            for name, payload in dict(cfg.tool_secrets or {}).items()
        },
        "resources": {
            "enabled": cfg.resources.enabled,
            "skillsDir": cfg.resources.skills_dir,
            "toolsDir": cfg.resources.tools_dir,
            "manifestName": cfg.resources.manifest_name,
            "reload": {
                "enabled": cfg.resources.reload.enabled,
                "pollIntervalMs": cfg.resources.reload.poll_interval_ms,
                "debounceMs": cfg.resources.reload.debounce_ms,
                "lazyReloadOnAccess": cfg.resources.reload.lazy_reload_on_access,
                "keepLastGoodVersion": cfg.resources.reload.keep_last_good_version,
            },
            "locks": {
                "lockDir": cfg.resources.locks.lock_dir,
                "logicalDeleteGuard": cfg.resources.locks.logical_delete_guard,
                "windowsFsLock": cfg.resources.locks.windows_fs_lock,
            },
            "statePath": cfg.resources.state_path,
        },
        "mainRuntime": {
            "enabled": cfg.main_runtime.enabled,
            "storePath": cfg.main_runtime.store_path,
            "filesBaseDir": cfg.main_runtime.files_base_dir,
            "artifactDir": cfg.main_runtime.artifact_dir,
            "governanceStorePath": cfg.main_runtime.governance_store_path,
            "defaultMaxDepth": cfg.main_runtime.default_max_depth,
            "hardMaxDepth": cfg.main_runtime.hard_max_depth,
            "nodeDispatchConcurrency": {
                "execution": cfg.get_node_dispatch_concurrency("execution"),
                "inspection": cfg.get_node_dispatch_concurrency("inspection"),
            },
            "modelRouteLoadBalanceEnabled": bool(
                getattr(cfg.main_runtime, "model_route_load_balance_enabled", True)
            ),
        },
        "externalApi": {
            "enabled": cfg.external_api.enabled,
            "eventBufferSize": cfg.external_api.event_buffer_size,
            "tokens": {
                str(token_id): {
                    "token": entry.token,
                    "label": entry.label,
                    "enabled": entry.enabled,
                    "crossSession": entry.cross_session,
                    "trustedSenders": list(entry.trusted_senders or []),
                }
                for token_id, entry in (cfg.external_api.tokens or {}).items()
            },
        },
        "qqBot": {
            "enabled": cfg.qq_bot.enabled,
            "groupScanMinMinutes": float(getattr(cfg.qq_bot, "group_scan_min_minutes", 2.0) or 0.0),
            "groupScanMaxMinutes": float(getattr(cfg.qq_bot, "group_scan_max_minutes", 5.0) or 0.0),
            "groupHistoryRetentionDays": int(getattr(cfg.qq_bot, "group_history_retention_days", 30) or 30),
            "groupConsumedRetentionDays": int(getattr(cfg.qq_bot, "group_consumed_retention_days", 7) or 7),
            "groupHistoryMaxGb": float(getattr(cfg.qq_bot, "group_history_max_gb", 2.0) or 2.0),
            "accounts": {
                str(app_id): {
                    "appSecret": entry.app_secret,
                    "sandbox": entry.sandbox,
                    "enabled": entry.enabled,
                    "label": entry.label,
                    "ownerOpenids": list(entry.owner_openids or []),
                }
                for app_id, entry in (cfg.qq_bot.accounts or {}).items()
                if str(app_id or "").strip()
            },
        },
        "cron": {},
        "stt": {
            "enabled": cfg.stt.enabled,
            "model": cfg.stt.model,
            "language": cfg.stt.language,
            "threads": cfg.stt.threads,
            "maxAudioSeconds": cfg.stt.max_audio_seconds,
            "minRmsDbfs": cfg.stt.min_rms_dbfs,
            "timeoutSeconds": cfg.stt.timeout_seconds,
            "simplifyChinese": cfg.stt.simplify_chinese,
            "modelDir": cfg.stt.model_dir,
            "binaryPath": cfg.stt.binary_path,
            "binaryReleaseTag": cfg.stt.binary_release_tag,
            "binarySha256": cfg.stt.binary_sha256,
            "binaryDownloadBaseUrl": cfg.stt.binary_download_base_url,
            "modelDownloadBaseUrl": cfg.stt.model_download_base_url,
        },
    }

    # 可选段按"调过才落盘"写入：save_config 是整写而非合并，白名单外的旋钮会在
    # 任意一次保存后被抹回 schema 默认，而 runtime_service / shells.web 每轮加载
    # 都会读这些值。
    node_parallelism = _tuned_block(cfg.agents.node_parallelism)
    if node_parallelism:
        payload["agents"]["nodeParallelism"] = node_parallelism
    timeout_default = type(cfg.agents).model_fields["tool_default_timeout_seconds"].default
    if cfg.agents.tool_default_timeout_seconds != timeout_default:
        payload["agents"]["toolDefaultTimeoutSeconds"] = cfg.agents.tool_default_timeout_seconds
    background_default = type(cfg.agents).model_fields["tool_auto_background_seconds"].default
    if cfg.agents.tool_auto_background_seconds != background_default:
        payload["agents"]["toolAutoBackgroundSeconds"] = cfg.agents.tool_auto_background_seconds
    max_nodes_default = type(cfg.main_runtime).model_fields["max_task_nodes"].default
    if cfg.main_runtime.max_task_nodes != max_nodes_default:
        payload["mainRuntime"]["maxTaskNodes"] = cfg.main_runtime.max_task_nodes
    for block_key, block in (
        ("eventHistory", _tuned_block(cfg.main_runtime.event_history)),
        ("diskGuard", _tuned_block(cfg.main_runtime.disk_guard)),
        ("duplicatePrecheck", _tuned_block(cfg.main_runtime.duplicate_precheck)),
    ):
        if block:
            payload["mainRuntime"][block_key] = block
    update_check = _tuned_block(cfg.update_check)
    if update_check:
        payload["updateCheck"] = update_check
    # 表情包发送预算是可选旋钮：默认 1 时不落盘，调过才写。
    stickers = _tuned_block(cfg.stickers)
    if stickers:
        payload["stickers"] = stickers
    return payload


def _ensure_runtime_fields_explicit(raw_data: dict[str, Any], cfg: Config) -> None:
    middlewares = ((raw_data.get("agents") or {}).get("defaults") or {}).get("middlewares")
    if middlewares is not None:
        raise ValueError(
            "agents.defaults.middlewares is not allowed in project config. "
            "Remove runtime middlewares from .g3ku/config.json; negi web does not use them."
        )

    payload = _runtime_config_payload(cfg)
    exempt_prefixes = {
        ("providers",),
        ("mainRuntime",),
        ("externalApi",),
        ("qqBot",),
        ("cron",),
        # 可选能力段：没配就是不用，取值回落到 schema 默认。
        ("stt",),
        # 表情包预算是可选旋钮：存量 config.json 没有该节也必须能加载。
        ("stickers",),
        # 调过才落盘的可选旋钮：来源可能是 G3KU_* 环境变量而非配置文件，
        # 因此不能反过来要求 config.json 显式带这些键。
        ("agents", "nodeParallelism"),
        ("agents", "toolDefaultTimeoutSeconds"),
        ("agents", "toolAutoBackgroundSeconds"),
        ("updateCheck",),
        # 负载均衡组是可选段：存量 config.json 没有该节也必须能加载，成员预算等
        # 缺省值由 `ModelLoadBalanceGroup` 承担。
        ("models", "loadBalanceGroups"),
    }
    missing = [
        ".".join(path)
        for path in _leaf_paths(payload)
        if path
        and not any(path[: len(prefix)] == prefix for prefix in exempt_prefixes)
        and not _path_exists(raw_data, path)
    ]
    if missing:
        preview = ", ".join(missing[:12])
        suffix = "" if len(missing) <= 12 else f" ... (+{len(missing) - 12} more)"
        raise ValueError(
            "Config is missing explicit runtime fields. "
            f"Populate these paths in {get_config_path()}: {preview}{suffix}"
        )


def _ensure_role_limit_defaults(
    raw_data: dict[str, Any],
    *,
    camel_key: str,
    snake_key: str,
    defaults: dict[str, int | None],
) -> bool:
    agents = raw_data.get("agents")
    if not isinstance(agents, dict):
        return False
    current = agents.get(camel_key)
    fallback = current if isinstance(current, dict) else agents.get(snake_key)
    fallback_payload = fallback if isinstance(fallback, dict) else {}
    next_payload: dict[str, int | None] = {}
    for scope, default in defaults.items():
        value = fallback_payload.get(scope, default)
        if value is None or (isinstance(value, str) and not value.strip()):
            next_payload[scope] = default
            continue
        try:
            normalized = int(value)
        except (TypeError, ValueError):
            normalized = default
        next_payload[scope] = normalized if normalized is not None and normalized >= 0 else default
    if current == next_payload:
        return False
    agents[camel_key] = next_payload
    return True


def _ensure_role_iterations_defaults(raw_data: dict[str, Any]) -> bool:
    return _ensure_role_limit_defaults(
        raw_data,
        camel_key="roleIterations",
        snake_key="role_iterations",
        defaults=DEFAULT_ROLE_MAX_ITERATIONS,
    )


def _ensure_role_concurrency_defaults(raw_data: dict[str, Any]) -> bool:
    return _ensure_role_limit_defaults(
        raw_data,
        camel_key="roleConcurrency",
        snake_key="role_concurrency",
        defaults=DEFAULT_ROLE_MAX_CONCURRENCY,
    )


def _ensure_model_role_defaults(raw_data: dict[str, Any]) -> bool:
    models = raw_data.get("models")
    if not isinstance(models, dict):
        return False
    roles = models.get("roles")
    if not isinstance(roles, dict):
        return False
    if "memory" in roles:
        return False
    roles["memory"] = []
    return True


def _migrate_removed_ceo_frontdoor_implementation(raw_data: dict[str, Any]) -> bool:
    agents = raw_data.get("agents")
    if not isinstance(agents, dict):
        return False
    changed = False
    for key in ("ceoFrontdoorImplementation", "ceo_frontdoor_implementation"):
        if key not in agents:
            continue
        value = str(agents.get(key) or "").strip().lower()
        if value == "legacy":
            raise ValueError(
                "agents.ceoFrontdoorImplementation='legacy' is no longer supported. "
                "The legacy CEO runner has been removed; delete this field and use the canonical CeoFrontDoorRunner."
            )
        agents.pop(key, None)
        changed = True
    return changed


def _dedupe_duplicate_model_catalog_keys(raw_data: dict[str, Any]) -> bool:
    models = raw_data.get("models")
    if not isinstance(models, dict):
        return False
    catalog = models.get("catalog")
    if not isinstance(catalog, list):
        return False

    deduped: list[Any] = []
    seen_keys: set[str] = set()
    changed = False
    for item in catalog:
        if not isinstance(item, dict):
            deduped.append(item)
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            deduped.append(item)
            continue
        if key in seen_keys:
            changed = True
            continue
        seen_keys.add(key)
        deduped.append(item)
    if changed:
        models["catalog"] = deduped
    return changed


def build_project_config_from_example(example_path: Path | None = None) -> Config:
    """Build a strict project config from a project-local or bundled example file."""
    raw, source = _read_example_config_text(example_path)
    return Config.model_validate(_migrate_config(_load_json_text(raw, source)))


def _sync_catalog_parameters_from_records(cfg: Config) -> list[tuple[str, str, object, object]]:
    """把模型目录里从 llm-config 记录镜像过来的参数对回记录那本；记录才是操作员填的那一本。

    目录项里的 `contextWindowTokens` 与 `requestTimeoutSeconds` 都只是副本。走模型编辑那条道
    （`facade.update_binding`）时两份会一起写回；只写记录的那条道（`PUT /llm/configs/{config_id}`
    → `update_config_record`）碰不到副本，于是留下分叉：派单读副本、发送压缩读记录，落在两个数
    中间的那段体量既不触发压缩也没有成员塞得下，请求就把共享回合队列的队头独占成只剩它自己
    （task:d07d706989b4 那次整机停摆 110 分钟、零错误行）。所以每次加载都按记录重算副本——
    它是缓存，不是第二处真值。

    记录读不到、或记录里那一项没有值时保留副本：让一个不可用的记录存储把已配好的模型全打成
    "窗口未知"，比一份陈旧的副本更糟。
    """
    from loguru import logger

    diverged: list[tuple[str, str, object, object]] = []
    try:
        from g3ku.llm_config.facade import LLMConfigFacade

        facade = LLMConfigFacade(cfg.workspace_path)
    except Exception:
        return diverged
    for item in list(cfg.models.catalog or []):
        config_id = str(getattr(item, "llm_config_id", "") or "").strip()
        if not config_id:
            continue
        try:
            record = facade.repository.get(config_id)
            parameters = dict(getattr(record, "parameters", None) or {})
        except Exception:
            continue
        for field, caster in (("context_window_tokens", int), ("request_timeout_seconds", float)):
            try:
                resolved = caster(parameters.get(field) or 0)
            except (TypeError, ValueError):
                continue
            if resolved <= 0:
                continue
            try:
                current = caster(getattr(item, field, None) or 0)
            except (TypeError, ValueError):
                current = 0
            if current == resolved:
                continue
            diverged.append((str(getattr(item, "key", "") or ""), field, current, resolved))
            setattr(item, field, resolved)
    if diverged:
        items = [
            {"model_key": key, "field": field, "catalog": before, "record": after}
            for key, field, before, after in diverged[:10]
        ]
        # 审计事件是直接写文件的落点：`load_config` 跑在 loguru 的文件 sink 挂上之前，
        # 只在 WARN 里点名，操作员与日志审计页两头都读不到（2026-10-12 实测过这种落空）。
        try:
            from g3ku.audit_events import emit_audit_event

            emit_audit_event(
                "config",
                "warning",
                "model_catalog_parameter_resynced",
                f"{len(diverged)} model catalog parameter copy(ies) re-synced from llm-config records",
                detail={"items": items, "total": len(diverged)},
            )
        except Exception:
            pass
        logger.warning(
            "Model catalog copies of llm-config parameters were stale and were re-synced: {}{}",
            "; ".join(f"{key}.{field}: catalog={before} record={after}" for key, field, before, after in diverged[:10]),
            "" if len(diverged) <= 10 else f" (+{len(diverged) - 10} more)",
        )
    return diverged


def load_config(config_path: Path | None = None) -> Config:
    """Load configuration from the project-local config file."""
    expected_path = get_config_path().resolve()
    path = Path(config_path).resolve() if config_path is not None else expected_path
    if path != expected_path:
        raise ValueError(f"Config must be loaded from {expected_path}, got {path}")
    raw_data = _load_json_file(expected_path)
    changed = _migrate_legacy_gateway_config(raw_data)
    changed = _dedupe_duplicate_model_catalog_keys(raw_data) or changed
    _ensure_no_removed_model_fields(raw_data)
    _ensure_no_removed_role_scopes(raw_data)
    _ensure_no_removed_tools_config(raw_data)
    _ensure_no_removed_channel_config(raw_data)
    _ensure_no_removed_gateway_config(raw_data)
    changed = _migrate_removed_china_bridge_config(raw_data) or changed
    migrated_llm, llm_changed = migrate_raw_config_if_needed(deepcopy(raw_data), workspace=Path.cwd())
    if llm_changed:
        raw_data = migrated_llm
    changed = changed or llm_changed
    _ensure_supported_llm_records(Path.cwd())
    changed = _ensure_role_iterations_defaults(raw_data) or changed
    changed = _ensure_role_concurrency_defaults(raw_data) or changed
    changed = _ensure_model_role_defaults(raw_data) or changed
    changed = _migrate_removed_ceo_frontdoor_implementation(raw_data) or changed
    security = get_bootstrap_security_service(Path.cwd())
    with_overlay = apply_config_secret_entries(deepcopy(raw_data), security.current_overlay())
    # 覆盖层已贴回，appSecret 此刻才是真值：qqBot 折叠必须发生在这一行之后。
    changed = _migrate_legacy_qq_bot_account(with_overlay) or changed
    migrated = _migrate_config(with_overlay)
    cfg = Config.model_validate(migrated)
    _ensure_runtime_fields_explicit(migrated, cfg)
    # 窗口与请求超时这类"界面上只填一次、系统里存两本"的参数，每次加载都按记录重算副本。
    if _sync_catalog_parameters_from_records(cfg):
        changed = True
    if changed or _raw_uses_inline_model_payload(raw_data):
        save_config(cfg, expected_path)
    return cfg


def save_config(config: Config, config_path: Path | None = None) -> None:
    """Save configuration to file."""
    path = config_path or get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    _normalize_inline_model_bindings(config)
    data = _runtime_config_payload(config)
    security = get_bootstrap_security_service(Path.cwd())
    secret_entries = extract_config_secret_entries(data)
    if security.is_unlocked():
        clear_updates = {
            key: None
            for key in security.current_overlay().keys()
            if str(key or "").startswith("config.")
        }
        clear_updates.update(secret_entries)
        security.set_overlay_values(clear_updates)
    data = strip_config_secret_entries(data)

    # 原子写：先写同目录临时文件再 os.replace，避免进程崩溃/断电留下半截
    # JSON 配置（临时文件必须与目标同目录，保证 replace 在同一文件系统上）。
    temp_path = path.with_name(f"{path.name}.{uuid4().hex[:12]}.tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _migrate_config(data: dict[str, Any]) -> dict[str, Any]:
    """Migrate old config formats to current."""
    data.pop("subagent", None)

    agents = data.get("agents")
    if isinstance(agents, dict):
        defaults = agents.get("defaults")
        if isinstance(defaults, dict):
            workspace = str(defaults.get("workspace", "") or "").strip()
            if workspace in {"~/.g3ku/workspace", str((Path.home() / ".g3ku" / "workspace"))}:
                defaults["workspace"] = "."
        multi_agent = agents.get("multiAgent")
        if isinstance(multi_agent, dict):
            agents.setdefault("multi_agent", multi_agent)
        multi_agent = agents.get("multi_agent")
        if isinstance(multi_agent, dict):
            for camel, snake in (
                ("entryMode", "entry_mode"),
                ("directFastPath", "direct_fast_path"),
                ("maxParallelWorkers", "max_parallel_workers"),
                ("blackboardDir", "blackboard_dir"),
                ("defaultPattern", "default_pattern"),
                ("interruptMode", "interrupt_mode"),
            ):
                if camel in multi_agent and snake not in multi_agent:
                    multi_agent[snake] = multi_agent.pop(camel)

    main_runtime = data.get("mainRuntime")
    if isinstance(main_runtime, dict) and "main_runtime" not in data:
        data["main_runtime"] = main_runtime
    data.pop("mainRuntime", None)

    # The China channel subsystem has been removed; drop any leftover section.
    # This also neutralizes orphan overlay entries that re-inject the section
    # during apply (they are pruned permanently on the next unlocked save).
    data.pop("chinaBridge", None)
    data.pop("china_bridge", None)

    # 空闲刷新段整体退役：运行层没有任何判据读它，存量文件里的这一节直接丢弃。
    # 顶层 `extra="forbid"`，不剥这一节会让旧 config.json 当场加载失败。
    data.pop("contextRefresh", None)
    data.pop("context_refresh", None)
    return data
