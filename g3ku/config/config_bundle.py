"""口令加密的配置包。配置、记忆、人设、表情包、资源、产出与会话可独立选择。

记忆按原域恢复。会话携带与任务共用的私有记忆及尚未归并的旧任务记忆，隔离设置按会话键合并。
任务记录、运行队列和日志留在原部署。导出要求进程已解锁，带配置时包里含主密钥。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import zlib
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from cryptography.fernet import InvalidToken

from g3ku import __version__
from g3ku.agent.markdown_memory import note_file_name
from g3ku.agent.persona import (
    PERSONA_NOTE_REF,
    PERSONA_PHOTO_DIR_NAME,
    PERSONA_PHOTO_SUFFIXES,
)
from g3ku.deployment.data_root import resolve_data_root_for
from g3ku.resources.tool_settings import MemoryRuntimeSettings, load_tool_settings_from_manifest
from g3ku.runtime import memory_sync_settings
from g3ku.runtime.memory_scope_router import (
    DM_MEMORY_DIRNAME,
    GROUP_MEMORY_DIRNAME,
    SESSION_MEMORY_DIRNAME,
    TASK_MEMORY_DIRNAME,
    _task_domain_key,
    group_scope_name_ok,
)
from g3ku.security import (
    PASSWORD_KDF,
    derive_password_key,
    fernet_from_key,
    get_bootstrap_security_service,
    unwrap_master_key,
)
from g3ku.stickers.admin import admin_segment_ok
from g3ku.stickers.catalog import (
    IMAGE_SUFFIXES,
    MANIFEST_NAME,
    STICKERS_DIRNAME,
    is_builtin_pack,
)
from g3ku.stickers.registry import REGISTRY_NAME

BUNDLE_KIND = "g3ku-config-bundle"
BUNDLE_VERSION = 9
# v2 只有配置面，v3 增加记忆面，v4 增加人设面，v5 增加表情包面；旧文件都继续认，
# 不能因为我们多加了面就失效。v6 起载荷在 Fernet 前经 zlib 压缩：条目的 base64 文本
# 自带 1/3 冗余，压缩把信封从 2.4 倍素材体积拉回约 1.4 倍。压缩与否只由外层版本决定，
# 旧版本包按原样解，不做猜测。v7 增加资源面与产出面：只有勾了新面才抬到 v7，
# 旧面组合仍写 v6，旧读方对新面的拒绝因此发生在版本闸而不是条目闸。
CONFIG_ONLY_BUNDLE_VERSION = 2
MEMORY_BUNDLE_VERSION = 3
PERSONA_BUNDLE_VERSION = 4
STICKERS_BUNDLE_VERSION = 5
COMPRESSED_BUNDLE_VERSION = 6
SCOPES_BUNDLE_VERSION = 7
LEGACY_SESSIONS_BUNDLE_VERSION = 8
# 隔离开关影响导入后的读写权限。含新记忆条目的包要求读端能恢复开关。
SESSIONS_BUNDLE_VERSION = BUNDLE_VERSION
SUPPORTED_BUNDLE_VERSIONS = (
    CONFIG_ONLY_BUNDLE_VERSION,
    MEMORY_BUNDLE_VERSION,
    PERSONA_BUNDLE_VERSION,
    STICKERS_BUNDLE_VERSION,
    COMPRESSED_BUNDLE_VERSION,
    SCOPES_BUNDLE_VERSION,
    LEGACY_SESSIONS_BUNDLE_VERSION,
    SESSIONS_BUNDLE_VERSION,
)
BUNDLE_EXTENSION = ".g3kucb"
# v6 是「明文头 + 原始令牌」的二进制信封：头里只有元数据，令牌是 Fernet 的
# bytes，不再 base64 进 JSON。信封再套一层 base64 就是最后一个 4/3。
BUNDLE_MAGIC = b"G3KU-CONFIG-BUNDLE\n"
BUNDLE_HEADER_LIMIT = 4 * 1024 * 1024
_ENVELOPE_TOKEN_KEY = "_token"
BUNDLE_OUTPUT_DIR = ".g3ku/config-bundles"
IMPORT_BACKUP_DIR = ".g3ku/config-bundle-imports"
KEY_SOURCE_PROJECT_PASSWORD = "project_password"
KEY_SOURCE_BUNDLE_PASSWORD = "bundle_password"

SCOPE_CONFIG = "config"
SCOPE_MEMORY = "memory"
SCOPE_PERSONA = "persona"
SCOPE_STICKERS = "stickers"
SCOPE_RESOURCES = "resources"
SCOPE_OUTPUT = "output"
SCOPE_SESSIONS = "sessions"
BUNDLE_SCOPES = (
    SCOPE_CONFIG,
    SCOPE_MEMORY,
    SCOPE_PERSONA,
    SCOPE_STICKERS,
    SCOPE_RESOURCES,
    SCOPE_OUTPUT,
    SCOPE_SESSIONS,
)
V6_BUNDLE_SCOPES = (SCOPE_CONFIG, SCOPE_MEMORY, SCOPE_PERSONA, SCOPE_STICKERS)
V4_BUNDLE_SCOPES = (SCOPE_CONFIG, SCOPE_MEMORY, SCOPE_PERSONA)
V3_BUNDLE_SCOPES = (SCOPE_CONFIG, SCOPE_MEMORY)
V7_BUNDLE_SCOPES = (
    SCOPE_CONFIG,
    SCOPE_MEMORY,
    SCOPE_PERSONA,
    SCOPE_STICKERS,
    SCOPE_RESOURCES,
    SCOPE_OUTPUT,
)

CONFIG_FILENAME = ".g3ku/config.json"
SECRET_REALMS_DIR = ".g3ku/secret-realms"
LLM_CONFIG_DIR = ".g3ku/llm-config"

# 治理库与资源状态是目标机按「自己装了什么资源」重算出来的派生状态：进包只会带来指向
# 不存在资源的行，导入也不许写它们——数据根因此完全不受导入影响。旧包里的这两类条目
# 导入时直接丢弃并记账，不复活工作区里那份没人读的副本。
_RETIRED_CONFIG_KEYS = frozenset({".g3ku/resources.state.json"})
_RETIRED_CONFIG_PREFIXES = (".g3ku/main-runtime/",)
# 权限策略走一条合并条目，不走整库覆盖：全局治理开关随配置面走，每个资源的策略字段
# 只跟被勾选的技能/工具走。
GOVERNANCE_POLICY_KEY = ".g3ku/governance-policy.json"
POLICY_META_KEYS = (
    "ceo_frontdoor_regulatory_mode_enabled",
    "ceo_frontdoor_tool_review_whitelist",
)
GOVERNANCE_STORE_DEFAULT_REL = ".g3ku/main-runtime/governance.sqlite3"

# 记忆面锚在运行时自己的 workspace 上，落点按 memory_runtime 清单跟随配置改写；
# 包内只用下面这套逻辑名，导入时再映射回目标机自己算出来的路径。
MEMORY_DIR_ROOT = "memory"
MEMORY_MIRROR_KEY = "memory/MEMORY.md"
MEMORY_STATE_DB_KEY = "memory/memory_state.sqlite3"
MEMORY_NOTES_KEY = "memory/notes"
MEMORY_INDEX_KEY = "memory/index"
MEMORY_SYNC_KEY = "memory/local-sync.json"
MEMORY_DREAM_KEY = "memory/dream_state.json"
SESSION_DOMAIN_DIRS = {
    "group": GROUP_MEMORY_DIRNAME,
    "dm": DM_MEMORY_DIRNAME,
    "session": SESSION_MEMORY_DIRNAME,
    "task": TASK_MEMORY_DIRNAME,
}
ISOLATED_MEMORY_ROOTS = tuple(f"memory/{name}" for name in SESSION_DOMAIN_DIRS.values())
TASK_ORIGIN_NAME = "task_origin.json"
SESSION_DOMAIN_FILES = ("MEMORY.md", "memory_state.sqlite3", "dream_state.json")
ISOLATED_MEMORY_NOTE_DIRS = ("notes", "index")
MEMORY_TOOL_NAME = "memory_runtime"
MEMORY_NOTE_SUFFIXES = {".md"}

# 人设面用独立逻辑根：人设 note 与记忆正文同目录，靠前缀把它从记忆面里摘出来。
PERSONA_DIR_ROOT = "persona"
PERSONA_NOTE_KEY = f"{PERSONA_DIR_ROOT}/{note_file_name(PERSONA_NOTE_REF)}"
PERSONA_PHOTOS_KEY = f"{PERSONA_DIR_ROOT}/{PERSONA_PHOTO_DIR_NAME}"

# 信封锁的是源部署的登录口令，auto-unlock.key 是 bearer credential：两者都不进包，
# 主密钥改由包内 payload 携带，导入时按包口令重新包裹。
EXCLUDED_NAMES = {"master.key", "auto-unlock.key"}
SQLITE_SUFFIXES = {".sqlite3", ".db"}
COMPANION_SUFFIXES = {".wal", ".shm"}

# 表情包面锚在 workspace 根，与 catalog.stickers_root() 同一落点；包内逻辑名就是
# `<pack>/<file>` 这层相对路径，导入时按本机 workspace 重新拼。
STICKERS_DIR_ROOT = STICKERS_DIRNAME
STICKER_PACK_FILES = frozenset({MANIFEST_NAME, REGISTRY_NAME})

CONFIG_BUNDLE_ROOT = ".g3ku"
# 资源面：勾选的技能/工具目录整棵带走，内置与自建一视同仁（与表情包面相反）；
# 落点锚在数据根（活资源承载目录），目录名跟随配置 resources.skills_dir/tools_dir。
RESOURCES_DIR_ROOT = "resources"
RESOURCES_SKILLS_ROOT = f"{RESOURCES_DIR_ROOT}/skills"
RESOURCES_TOOLS_ROOT = f"{RESOURCES_DIR_ROOT}/tools"
RESOURCE_KINDS = ("skills", "tools")
# 产出面：数据根下 `output/` 整棵树，导入整面替换。
OUTPUT_DIR_ROOT = "output"
# 会话面：按会话分组收转录、渠道注册表条目、对应记忆域、群成员映射、会话工作目录、
# 附件与节点投递行。逻辑键以 `sessions/` 为根，记忆域因此不会与记忆面的前缀撞车。
SESSION_ROOT = "sessions"
BUNDLE_ROOTS = (
    CONFIG_BUNDLE_ROOT,
    MEMORY_DIR_ROOT,
    PERSONA_DIR_ROOT,
    STICKERS_DIR_ROOT,
    RESOURCES_DIR_ROOT,
    OUTPUT_DIR_ROOT,
    SESSION_ROOT,
)

# 进度上报：phase ∈ collect/compress/decrypt/decompress/backup/apply/done，
# total=0 表示该阶段总量未知（只报已完成数）。
ProgressReport = Callable[[str, int, int], None]


class BundleCancelledError(Exception):
    """操作员取消了包任务。

    只在不会留下半成品的安全点抛出：导出在收集/压缩/落盘之前，导入在备份之后、
    开始改动目标文件之前；一旦进入写入阶段就不再看取消信号，任务要么完成要么失败回滚。
    """


def _noop_progress(phase: str, done: int, total: int) -> None:
    pass


def _noop_cancel() -> None:
    pass


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


def _key_for(password: str, salt: bytes) -> str:
    return derive_password_key(
        password,
        salt=salt,
        n=int(PASSWORD_KDF["n"]),
        r=int(PASSWORD_KDF["r"]),
        p=int(PASSWORD_KDF["p"]),
    )


def _raw_config(workspace: Path) -> dict[str, Any]:
    try:
        data = json.loads((workspace / CONFIG_FILENAME).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name)
    return value if isinstance(value, dict) else {}


def _path_field(section: dict[str, Any], *names: str, default: str) -> str:
    # 落盘配置走 camelCase 别名，直读 JSON 时两种拼法都要认。
    for name in names:
        text = str(section.get(name) or "").strip()
        if text:
            return text
    return default


def bundle_paths(workspace: Path) -> list[str]:
    """配置面包裹哪些相对路径：结构配置、密钥覆盖层与 provider 记录。

    治理库与资源状态不在其中：它们是目标机自己的派生状态，导入一个字节都不该写。
    """
    return sorted({CONFIG_FILENAME, SECRET_REALMS_DIR, LLM_CONFIG_DIR})


def _governance_store_path(root: Path) -> Path:
    """这台机器的活治理库落点：相对值挂数据根，与运行时同源。"""
    raw = _raw_config(root)
    section = _section(raw, "mainRuntime") or _section(raw, "main_runtime")
    rel = _path_field(
        section,
        "governance_store_path",
        "governanceStorePath",
        default=GOVERNANCE_STORE_DEFAULT_REL,
    )
    path = Path(rel).expanduser()
    if path.is_absolute():
        return Path(os.path.normpath(str(path)))
    return resolve_data_root_for(root) / path


def _is_retired_config_entry(rel: str) -> bool:
    text = str(rel or "").replace("\\", "/")
    return text in _RETIRED_CONFIG_KEYS or text.startswith(_RETIRED_CONFIG_PREFIXES)


def _collect_governance_policy(
    root: Path, *, selection: dict[str, list[str]], with_resources: bool
) -> str | None:
    """策略条目：全局治理开关随配置面走，每资源策略字段只跟被勾选的技能/工具走。

    只读打开活治理库（数据根那份），因此导出不会在本机留下新库或改写它。
    """
    path = _governance_store_path(root)
    if not path.is_file():
        return None
    from main.governance.resource_registry import PERMISSION_DERIVED_TOOL_IDS

    policy: dict[str, Any] = {"meta": {}, "skills": {}, "tools": {}}
    wanted_skills = {str(item or "").strip() for item in list(selection.get("skills") or [])}
    wanted_tools = {str(item or "").strip() for item in list(selection.get("tools") or [])}
    try:
        with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as conn:
            for key, value in conn.execute("SELECT key, value FROM governance_meta"):
                if str(key) in POLICY_META_KEYS:
                    policy["meta"][str(key)] = str(value)
            if with_resources:
                for (payload_json,) in conn.execute("SELECT payload_json FROM skill_resources"):
                    row = _policy_row(payload_json, "skill_id")
                    if row is None or row["id"] not in wanted_skills:
                        continue
                    policy["skills"][row["id"]] = {
                        "enabled": bool(row["payload"].get("enabled", True)),
                        "allowed_roles": list(row["payload"].get("allowed_roles") or []),
                        "editable_files": list(row["payload"].get("editable_files") or []),
                        "risk_level": str(row["payload"].get("risk_level") or "medium"),
                    }
                for (payload_json,) in conn.execute("SELECT payload_json FROM tools"):
                    row = _policy_row(payload_json, "tool_id")
                    if row is None or row["id"] not in wanted_tools:
                        continue
                    entry: dict[str, Any] = {"enabled": bool(row["payload"].get("enabled", True))}
                    # 权限派生工具的角色不是可编辑维度：导入也会被下一次刷新覆盖，不搬。
                    if row["id"] not in PERMISSION_DERIVED_TOOL_IDS:
                        entry["allowed_roles"] = list(row["payload"].get("allowed_roles") or [])
                    policy["tools"][row["id"]] = entry
    except sqlite3.Error:
        return None
    if not policy["meta"] and not policy["skills"] and not policy["tools"]:
        return None
    return base64.b64encode(json.dumps(policy, ensure_ascii=False).encode("utf-8")).decode("ascii")


def _policy_row(payload_json: Any, id_field: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(str(payload_json or "{}"))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    resource_id = str(payload.get(id_field) or "").strip()
    if not resource_id:
        return None
    return {"id": resource_id, "payload": payload}


def _apply_governance_policy(path: Path, encoded: str) -> dict[str, Any]:
    """把策略条目合并进目标机的活治理库：勾选即覆盖，没勾的一律不动。"""
    from main.governance.resource_registry import PERMISSION_DERIVED_TOOL_IDS
    from main.governance.store import GovernanceStore

    result: dict[str, Any] = {
        "policy_applied": {"meta": [], "skills": [], "tools": []},
        "policy_overridden": {"meta": [], "skills": [], "tools": []},
        "policy_skipped": {"meta": [], "skills": [], "tools": []},
    }
    try:
        payload = json.loads(base64.b64decode(str(encoded or "")).decode("utf-8"))
    except (ValueError, TypeError):
        result["policy_error"] = "policy_entry_unreadable"
        return result
    if not isinstance(payload, dict):
        result["policy_error"] = "policy_entry_unreadable"
        return result

    store = GovernanceStore(path)
    try:
        tools = {record.tool_id: record for record in store.list_tools()}
        skills = {record.skill_id: record for record in store.list_skill_resources()}
        stamp = datetime.now(UTC).isoformat()
        for key, value in dict(payload.get("meta") or {}).items():
            if str(key) not in POLICY_META_KEYS:
                continue
            text = str(value)
            if str(key) == "ceo_frontdoor_tool_review_whitelist":
                # 免审名单按目标机真的有的工具过滤；一台工具还没落地的机器不写这个键，
                # 否则空名单会被读成「操作员主动清空」。
                if not tools:
                    result["policy_skipped"]["meta"].append(str(key))
                    continue
                try:
                    wanted = json.loads(text)
                except ValueError:
                    result["policy_skipped"]["meta"].append(str(key))
                    continue
                kept = [item for item in list(wanted or []) if str(item) in tools]
                text = json.dumps(kept, ensure_ascii=False)
            if store.get_meta(str(key)) == text:
                result["policy_applied"]["meta"].append(str(key))
                continue
            if store.get_meta(str(key)) is not None:
                result["policy_overridden"]["meta"].append(str(key))
            store.set_meta(str(key), text)
            result["policy_applied"]["meta"].append(str(key))
        for skill_id, fields in dict(payload.get("skills") or {}).items():
            record = skills.get(str(skill_id))
            if record is None:
                result["policy_skipped"]["skills"].append(str(skill_id))
                continue
            update = _policy_update(record, fields, id_field="skill_id")
            if update is None:
                result["policy_applied"]["skills"].append(str(skill_id))
                continue
            if _policy_changes(record, fields):
                result["policy_overridden"]["skills"].append(str(skill_id))
            store.upsert_skill_resource(record.model_copy(update=update), updated_at=stamp)
            result["policy_applied"]["skills"].append(str(skill_id))
        for tool_id, fields in dict(payload.get("tools") or {}).items():
            record = tools.get(str(tool_id))
            if record is None:
                result["policy_skipped"]["tools"].append(str(tool_id))
                continue
            if str(tool_id) in PERMISSION_DERIVED_TOOL_IDS:
                fields = {key: value for key, value in dict(fields).items() if key != "allowed_roles"}
            update = _policy_update(record, fields, id_field="tool_id")
            if update is None:
                result["policy_applied"]["tools"].append(str(tool_id))
                continue
            if _policy_changes(record, fields):
                result["policy_overridden"]["tools"].append(str(tool_id))
            store.upsert_tool(record.model_copy(update=update), updated_at=stamp)
            result["policy_applied"]["tools"].append(str(tool_id))
    finally:
        store.close()
    return result


def _policy_update(record: Any, fields: Any, *, id_field: str) -> dict[str, Any] | None:
    """只覆盖策略字段；没带来任何策略字段时返回 None（目标机原样保留）。"""
    source = dict(fields or {})
    update: dict[str, Any] = {}
    if "enabled" in source:
        update["enabled"] = bool(source["enabled"])
    if "allowed_roles" in source:
        update["allowed_roles"] = [str(item) for item in list(source["allowed_roles"] or [])]
    if id_field == "skill_id":
        if "editable_files" in source:
            update["editable_files"] = [str(item) for item in list(source["editable_files"] or [])]
        if "risk_level" in source:
            update["risk_level"] = str(source["risk_level"])
    return update or None


def _policy_changes(record: Any, fields: Any) -> bool:
    source = dict(fields or {})
    for key, value in source.items():
        if getattr(record, key, None) != value:
            return True
    return False


# ---- 会话面 ----

EXTERNAL_SESSION_REGISTRY_REL = ".g3ku/external-sessions/registry.json"
EXTERNAL_MEMBERS_DIR = "external-sessions/members"
SESSION_WORKSPACE_DIR = "session-workspaces"
SESSION_UPLOAD_DIR = ".g3ku/web-ceo-uploads"
SESSION_CONTINUITY_DIR = ".g3ku/web-ceo-continuity"
RUNTIME_STORE_DEFAULT_REL = ".g3ku/main-runtime/runtime.sqlite3"
SESSION_SPECIAL_NAMES = ("session.json", "registry.json", "node_messages.jsonl", "continuity.json")
_NODE_MESSAGE_COLUMNS = (
    "message_id",
    "session_id",
    "task_id",
    "source_node_id",
    "status",
    "created_at",
    "consumed_at",
    "payload_json",
)


def _encode_json(payload: Any) -> str:
    return base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")


def _session_safe_stem(session_key: Any) -> str:
    from g3ku.runtime.session_migration import session_migration_stem

    return session_migration_stem(session_key)


def _session_transcript_path(root: Path, session_key: Any) -> Path:
    return _workspace_anchor(root) / SESSION_ROOT / f"{_session_safe_stem(session_key)}.jsonl"


def _session_upload_dir(root: Path, session_key: Any) -> Path:
    return resolve_data_root_for(root) / SESSION_UPLOAD_DIR / (
        _session_safe_stem(session_key) or "web_shared"
    )


def _session_workspace_dir(root: Path, session_key: Any) -> Path:
    raw = str(session_key or "").strip()
    safe = _session_safe_stem(raw).strip("._")[:80] or "shared"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8] if raw else "00000000"
    return resolve_data_root_for(root) / SESSION_WORKSPACE_DIR / f"{safe}-{digest}"


def _session_members_path(root: Path, session_key: Any) -> Path:
    from g3ku.runtime.external_member_roster import _safe_session

    return (
        resolve_data_root_for(root)
        / EXTERNAL_MEMBERS_DIR
        / f"{_safe_session(str(session_key or ''))}.json"
    )


def _session_continuity_path(root: Path, session_key: Any) -> Path:
    """前门续跑基线的侧车落点（数据根下 `.g3ku/web-ceo-continuity/<stem>.json`）。"""
    return (
        resolve_data_root_for(root)
        / SESSION_CONTINUITY_DIR
        / f"{_session_safe_stem(session_key)}.json"
    )


def _runtime_store_path(root: Path) -> Path:
    raw = _raw_config(root)
    section = _section(raw, "mainRuntime") or _section(raw, "main_runtime")
    rel = _path_field(section, "store_path", "storePath", default=RUNTIME_STORE_DEFAULT_REL)
    path = Path(rel).expanduser()
    if path.is_absolute():
        return Path(os.path.normpath(str(path)))
    return resolve_data_root_for(root) / path


def _read_external_registry(root: Path) -> dict[str, dict[str, Any]]:
    path = _workspace_anchor(root) / EXTERNAL_SESSION_REGISTRY_REL
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(sessions, dict):
        return {}
    return {str(key): dict(value) for key, value in sessions.items() if isinstance(value, dict)}


def _session_domain_target(session_key: Any, registry_entry: Any) -> tuple[str, str] | None:
    """会话 → (域类型, 域目录名)。渠道会话按注册表条目的 bridge_id + external_key 派生，
    与记忆路由同源，所以同一个 QQ 号在新机器上算出的域目录与旧机一致。"""
    from g3ku.runtime.memory_scope_router import _dm_key, _group_key, _session_domain_key
    from g3ku.runtime.session_trust import TRUST_OWNER, is_multi_party_chat, normalize_trust

    entry = dict(registry_entry or {})
    bridge_id = str(entry.get("bridge_id") or "").strip()
    external_key = str(entry.get("external_key") or "").strip()
    if bridge_id and external_key:
        raw = f"{bridge_id}:{external_key}"
        kind = (
            "group"
            if is_multi_party_chat(
                chat_type=str(entry.get("chat_type") or ""), external_key=external_key
            )
            else "dm"
        )
        if kind == "dm" and normalize_trust(entry.get("trust")) == TRUST_OWNER:
            kind, scope = "session", _session_domain_key(session_key)
        else:
            scope = _group_key(raw) if kind == "group" else _dm_key(raw)
    else:
        kind, scope = "session", _session_domain_key(session_key)
    if not group_scope_name_ok(scope):
        return None
    return kind, scope


def _read_frontdoor_node_messages(root: Path, session_key: str) -> list[dict[str, Any]]:
    path = _runtime_store_path(root)
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as conn:
            rows = conn.execute(
                f"SELECT {', '.join(_NODE_MESSAGE_COLUMNS)} FROM frontdoor_node_messages "
                "WHERE session_id = ? ORDER BY created_at ASC, message_id ASC",
                (str(session_key),),
            ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(zip(_NODE_MESSAGE_COLUMNS, row)) for row in rows]


def _memory_sync_path(root: Path) -> Path:
    return resolve_data_root_for(root) / MEMORY_SYNC_KEY


def _task_memory_owners(
    root: Path, *, workspace: Path | None = None, strict: bool = True
) -> dict[str, str]:
    """Map persisted task domains to their session, including domains imported without task rows."""
    base = (workspace or _workspace_anchor(root)) / MEMORY_DIR_ROOT / TASK_MEMORY_DIRNAME
    if not base.is_dir() or base.is_symlink():
        return {}
    scopes = {
        child.name for child in base.iterdir()
        if child.is_dir() and not child.is_symlink() and group_scope_name_ok(child.name)
    }
    owners: dict[str, str] = {}
    path = _runtime_store_path(root)
    if scopes and path.is_file():
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone():
                for task_id, key in conn.execute("SELECT task_id, session_id FROM tasks"):
                    scope = _task_domain_key(task_id)
                    if scope in scopes and key:
                        owners[scope] = str(key)
    for scope in scopes:
        marker = base / scope / MEMORY_DIR_ROOT / TASK_ORIGIN_NAME
        if not marker.is_file() or marker.is_symlink() or marker.parent.is_symlink():
            continue
        try:
            origin = json.loads(marker.read_text(encoding="utf-8"))
            key = origin.get("session_key") if isinstance(origin, dict) else None
            if not isinstance(key, str) or not key.strip() or owners.get(scope, key) != key:
                raise ValueError("invalid or conflicting task owner")
            owners[scope] = key.strip()
        except (OSError, ValueError) as exc:
            # An ambiguous owner must never get rewritten as a valid-looking export.
            if strict:
                raise ValueError("bundle_memory_unreadable") from exc
            owners.pop(scope, None)
    return owners


def _domain_path(land: dict[str, Path], directory: Path, name: str) -> Path:
    """Use the runtime manifest relative to each domain's own workspace."""
    logical = f"{MEMORY_DIR_ROOT}/{name}"
    workspace = land[MEMORY_STATE_DB_KEY].parent.parent
    source = land.get(logical, workspace / logical)
    if not source.is_relative_to(workspace):
        raise ValueError(f"memory path outside domain: {logical}")
    relative = source.relative_to(workspace)
    if ".." in relative.parts:
        raise ValueError(f"memory path outside domain: {logical}")
    return directory / relative


def _private_memory_files(
    land: dict[str, Path], directory: Path, owner: str = "", domain: tuple[str, str] | None = None,
) -> dict[str, Path | bytes]:
    """The same allowlist drives memory export, selected sessions and picker totals."""
    if not directory.is_dir() or directory.is_symlink() or directory.parent.is_symlink():
        return {}
    files: dict[str, Path | bytes] = {}
    for name in SESSION_DOMAIN_FILES:
        path = _domain_path(land, directory, name)
        if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(directory.resolve()):
            files[name] = path
    for dirname in ISOLATED_MEMORY_NOTE_DIRS:
        notes = _domain_path(land, directory, dirname)
        if not notes.is_dir() or notes.is_symlink() or not notes.resolve().is_relative_to(directory.resolve()):
            continue
        for path in sorted(notes.iterdir()):
            if path.is_file() and not path.is_symlink() and path.suffix in MEMORY_NOTE_SUFFIXES:
                files[f"{dirname}/{path.name}"] = path
    if owner and files:
        origin = {"session_key": owner}
        marker = directory / MEMORY_DIR_ROOT / TASK_ORIGIN_NAME
        if marker.is_file() and not marker.is_symlink() and not marker.parent.is_symlink():
            # Retain the original channel scope on re-export before registry restoration.
            stored = json.loads(marker.read_text(encoding="utf-8"))
            if stored.get("session_key") != owner:
                raise ValueError("bundle_memory_unreadable")
            kind, scope = stored.get("domain_kind"), stored.get("domain_scope")
            if kind in ("group", "dm") and group_scope_name_ok(scope):
                domain = (kind, scope)
        if domain:
            origin.update(domain_kind=domain[0], domain_scope=domain[1])
        files[TASK_ORIGIN_NAME] = json.dumps(origin, ensure_ascii=False).encode("utf-8")
    return files


def _session_memory_files(
    land: dict[str, Path], domain: tuple[str, str] | None, task_scopes: Sequence[str],
    session_key: str,
) -> dict[str, Path | bytes]:
    files: dict[str, Path | bytes] = {}
    domains = [domain] if domain else []
    domains.extend(("task", scope) for scope in task_scopes)
    for kind, scope in domains:
        directory = land[MEMORY_STATE_DB_KEY].parent / SESSION_DOMAIN_DIRS[kind] / scope
        owner = session_key if kind == "task" else ""
        for name, source in _private_memory_files(land, directory, owner, domain).items():
            files[f"domain/{kind}/{scope}/memory/{name}"] = source
    return files


def _tasks_by_session(owners: dict[str, str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for scope, key in sorted(owners.items()):
        result.setdefault(key, []).append(scope)
    return result


def _encode_memory_file(source: Path | bytes) -> str:
    """Never export a partial memory domain when a snapshot or a note cannot be read."""
    if isinstance(source, bytes):
        return base64.b64encode(source).decode("ascii")
    try:
        return _encode_file(source)
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("bundle_memory_unreadable") from exc


def _shared_memory_key(rel: str) -> str:
    """Only a private domain file can be shared between the two scopes."""
    parts = PurePosixPath(rel).parts
    if (
        len(parts) not in (7, 8)
        or parts[0] != SESSION_ROOT
        or parts[2] != "domain"
        or parts[3] not in SESSION_DOMAIN_DIRS
        or parts[5] != "memory"
        or not group_scope_name_ok(parts[4])
    ):
        raise ValueError(f"invalid shared memory entry: {rel}")
    return "/".join((MEMORY_DIR_ROOT, SESSION_DOMAIN_DIRS[parts[3]], parts[4], *parts[6:]))


def _collect_session_entries(
    root: Path, session_keys: Sequence[str], workspace_keys: Sequence[str] | None = None,
    *, modes: dict[str, str] | None = None, task_owners: dict[str, str] | None = None,
    memory_entries: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """按会话分组收：转录、渠道注册表条目、对应记忆域（含 dream 水位）、群成员映射、
    附件与节点投递行。会话工作目录是唯一按会话单独勾选的一项：它装着群收件箱这类
    运行时产物，体积常常远大于会话本身。"""
    entries: dict[str, str] = {}
    skipped: list[str] = []
    registry = _read_external_registry(root)
    if modes is None:
        modes = memory_sync_settings.read_session_modes(_memory_sync_path(root))
    land = _memory_landing_paths(root)
    tasks = _tasks_by_session(task_owners if task_owners is not None else _task_memory_owners(root))
    wanted_workspaces = {str(item or "").strip() for item in list(workspace_keys or [])}
    for raw_key in list(session_keys or []):
        session_key = str(raw_key or "").strip()
        stem = _session_safe_stem(session_key)
        if not session_key or not stem:
            continue
        prefix = f"{SESSION_ROOT}/{stem}"
        entry = registry.get(session_key)
        domain = _session_domain_target(session_key, entry)
        entries[f"{prefix}/session.json"] = _encode_json(
            {
                "session_key": session_key,
                "memory_sync_mode": modes.get(session_key, memory_sync_settings.MODE_INHERIT),
                "domain_kind": domain[0] if domain else "",
                "domain_scope": domain[1] if domain else "",
                # 导入侧靠这一行知道历史里的地址是哪个项目写的：正文不改写，只提示。
                "source_data_root": str(resolve_data_root_for(root)),
            }
        )
        transcript = _session_transcript_path(root, session_key)
        if transcript.is_file():
            _encode_or_skip(transcript, f"{prefix}/transcript.jsonl", entries, skipped)
        if entry is not None:
            entries[f"{prefix}/registry.json"] = _encode_json(
                {"session_key": session_key, "entry": entry}
            )
        files = _session_memory_files(land, domain, tasks.get(session_key, []), session_key)
        for name, source in files.items():
            rel = f"{prefix}/{name}"
            shared = (memory_entries or {}).get(_shared_memory_key(rel))
            if shared is not None:
                entries[rel] = shared
            else:
                entries[rel] = _encode_memory_file(source)
        members = _session_members_path(root, session_key)
        if members.is_file():
            _encode_or_skip(members, f"{prefix}/members.json", entries, skipped)
        # 续跑基线：没有它，目标机首跳只能拿整份转录当历史，长会话会直接把上下文顶爆。
        continuity = _session_continuity_path(root, session_key)
        if continuity.is_file():
            _encode_or_skip(continuity, f"{prefix}/continuity.json", entries, skipped)
        sources: list[tuple[Path, str]] = [(_session_upload_dir(root, session_key), "uploads")]
        if session_key in wanted_workspaces:
            sources.append((_session_workspace_dir(root, session_key), "workspace"))
        for source_dir, sub in sources:
            if not source_dir.is_dir():
                continue
            for child in _iter_tree_files(source_dir):
                rel = f"{prefix}/{sub}/{child.relative_to(source_dir).as_posix()}"
                _encode_or_skip(child, rel, entries, skipped)
        rows = _read_frontdoor_node_messages(root, session_key)
        if rows:
            blob = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
            entries[f"{prefix}/node_messages.jsonl"] = base64.b64encode(
                blob.encode("utf-8")
            ).decode("ascii")
    return entries, skipped


def session_inventory(root: Path, session_keys: Sequence[str]) -> list[dict[str, Any]]:
    """勾选前的大小账：每个会话会往包里加多少字节。

    与 `_collect_session_entries` 走同一套落点派生，导出面板据此显示增量体积。
    会话工作目录单独计（`workspace_files` / `workspace_bytes`）：它按会话勾选，
    不进 `bytes` 这一档。sqlite 条目按磁盘原样计，导出时走在线快照，实际字节可能略差一点。
    """
    registry = _read_external_registry(root)
    land = _memory_landing_paths(root)
    tasks = _tasks_by_session(_task_memory_owners(root))
    items: list[dict[str, Any]] = []
    for raw_key in list(session_keys or []):
        session_key = str(raw_key or "").strip()
        if not session_key:
            continue
        entry = registry.get(session_key)
        files = 0
        total = 0
        workspace_files = 0
        workspace_bytes = 0
        transcript = _session_transcript_path(root, session_key)
        if transcript.is_file():
            files += 1
            total += transcript.stat().st_size
        domain = _session_domain_target(session_key, entry)
        domain_files = _session_memory_files(land, domain, tasks.get(session_key, []), session_key)
        files += len(domain_files)
        for source in domain_files.values():
            total += len(source) if isinstance(source, bytes) else source.stat().st_size
        members = _session_members_path(root, session_key)
        if members.is_file():
            files += 1
            total += members.stat().st_size
        continuity = _session_continuity_path(root, session_key)
        if continuity.is_file():
            files += 1
            total += continuity.stat().st_size
        for directory, is_workspace in (
            (_session_workspace_dir(root, session_key), True),
            (_session_upload_dir(root, session_key), False),
        ):
            if not directory.is_dir():
                continue
            for child in _iter_tree_files(directory):
                if is_workspace:
                    workspace_files += 1
                    workspace_bytes += child.stat().st_size
                else:
                    files += 1
                    total += child.stat().st_size
        rows = _read_frontdoor_node_messages(root, session_key)
        if rows:
            blob = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
            files += 1
            total += len(blob.encode("utf-8"))
        items.append(
            {
                "session_key": session_key,
                "files": files,
                "bytes": total,
                "has_transcript": transcript.is_file(),
                "has_registry": entry is not None,
                "domain_key": f"{domain[0]}:{domain[1]}" if domain else "",
                "workspace_files": workspace_files,
                "workspace_bytes": workspace_bytes,
            }
        )
    return items


def _is_session_special(rel: str) -> bool:
    parts = PurePosixPath(str(rel or "").replace("\\", "/")).parts
    return len(parts) == 3 and parts[0] == SESSION_ROOT and parts[2] in SESSION_SPECIAL_NAMES


def _read_session_manifests(entries: dict[str, str], rels: Sequence[str]) -> dict[str, dict[str, Any]]:
    manifests: dict[str, dict[str, Any]] = {}
    for rel in rels:
        parts = PurePosixPath(str(rel or "").replace("\\", "/")).parts
        if len(parts) != 3 or parts[0] != SESSION_ROOT or parts[2] != "session.json":
            continue
        try:
            payload = json.loads(base64.b64decode(str(entries.get(rel) or "")).decode("utf-8"))
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict) and str(payload.get("session_key") or "").strip():
            manifests[parts[1]] = payload
    return manifests


def _import_memory_modes(
    entries: dict[str, str], rels: list[str], manifests: dict[str, dict[str, Any]],
) -> dict[str, str]:
    """A session carries one mode. Memory carries the set of known source session keys."""
    modes: dict[str, str] = {}
    if MEMORY_SYNC_KEY in rels:
        payload = json.loads(base64.b64decode(entries[MEMORY_SYNC_KEY], validate=True))
        if not isinstance(payload, dict) or not isinstance(payload.get("sessions"), dict):
            raise ValueError("invalid memory local-sync settings")
        modes.update(payload["sessions"])
    for stem, manifest in manifests.items():
        if "memory_sync_mode" not in manifest:
            continue  # A legacy bundle gives no instruction about target permissions.
        key = manifest["session_key"]
        mode = manifest["memory_sync_mode"]
        if (
            not isinstance(key, str)
            or _session_safe_stem(key) != stem
            or (key in modes and modes[key] != mode)
        ):
            raise ValueError("inconsistent memory local-sync settings")
        modes[key] = mode
    for key, mode in modes.items():
        if not key or key.strip() != key or not isinstance(mode, str) or mode not in memory_sync_settings.MODES:
            raise ValueError("invalid memory local-sync mode")
    return modes


def _safe_session_join(base: Path, parts: Sequence[str], rel: str) -> Path:
    for part in parts:
        if part in {"", ".", ".."} or "/" in part or "\\" in part or ":" in part:
            raise ValueError(f"unsafe session bundle path rejected: {rel}")
    return base.joinpath(*parts)


def _session_entry_target(
    root: Path, rel: str, manifests: dict[str, dict[str, Any]], memory_land: dict[str, Path],
) -> Path:
    parts = PurePosixPath(str(rel).replace("\\", "/")).parts
    if len(parts) < 2 or parts[0] != SESSION_ROOT:
        raise ValueError(f"unsupported session bundle path: {rel}")
    session_key = str((manifests.get(parts[1]) or {}).get("session_key") or "")
    if len(parts) < 3:
        raise ValueError(f"unsupported session bundle path: {rel}")
    sub = parts[2]
    if sub == "transcript.jsonl":
        return _session_transcript_path(root, session_key)
    if sub == "domain":
        key = _shared_memory_key(rel)
        logical_root = f"{MEMORY_DIR_ROOT}/{SESSION_DOMAIN_DIRS[parts[3]]}"
        return _isolated_memory_entry_target(memory_land, key, logical_root)
    if sub == "members.json":
        return _session_members_path(root, session_key)
    if sub == "workspace":
        return _safe_session_join(_session_workspace_dir(root, session_key), parts[3:], rel)
    if sub == "uploads":
        return _safe_session_join(_session_upload_dir(root, session_key), parts[3:], rel)
    raise ValueError(f"unsupported session bundle path: {rel}")


def _merge_external_registry(root: Path, updates: dict[str, dict[str, Any]]) -> list[str]:
    """按 session_key 覆盖同名条目，目标机自己的其它渠道会话一条都不丢。"""
    path = _workspace_anchor(root) / EXTERNAL_SESSION_REGISTRY_REL
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    merged = (
        {str(key): dict(value) for key, value in sessions.items() if isinstance(value, dict)}
        if isinstance(sessions, dict)
        else {}
    )
    for session_key, entry in updates.items():
        merged[session_key] = dict(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(
            {"updated_at": datetime.now().isoformat(), "sessions": merged},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    temp_path.replace(path)
    return sorted(updates)


def _upsert_frontdoor_node_messages(root: Path, rows: list[dict[str, Any]]) -> tuple[int, str]:
    path = _runtime_store_path(root)
    if not path.is_file():
        return 0, "runtime_store_missing"
    try:
        with closing(sqlite3.connect(str(path))) as conn:
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='frontdoor_node_messages'"
            ).fetchone()
            if table is None:
                return 0, "frontdoor_node_messages_missing"
            applied = 0
            with conn:
                for row in rows:
                    conn.execute(
                        "INSERT INTO frontdoor_node_messages "
                        f"({', '.join(_NODE_MESSAGE_COLUMNS)}) "
                        f"VALUES ({', '.join('?' for _ in _NODE_MESSAGE_COLUMNS)}) "
                        "ON CONFLICT(message_id) DO UPDATE SET "
                        + ", ".join(f"{column} = excluded.{column}" for column in _NODE_MESSAGE_COLUMNS[1:]),
                        tuple(str(row.get(column) or "") for column in _NODE_MESSAGE_COLUMNS),
                    )
                    applied += 1
    except sqlite3.Error as exc:
        return 0, f"{type(exc).__name__}"
    return applied, ""


def _missing_bridges(root: Path, bridge_ids: set[str]) -> list[str]:
    """导入后的配置里没有这个桥：会话会变成有身份但桥永远路由不到的孤儿。"""
    wanted = {str(item or "").strip() for item in bridge_ids if str(item or "").strip()}
    if not wanted:
        return []
    raw = _raw_config(root)
    section = raw.get("qqBot") if isinstance(raw.get("qqBot"), dict) else {}
    accounts = dict(section.get("accounts") or {})
    known = {f"qq-official-{app_id}" for app_id in accounts}
    return sorted(item for item in wanted if item.startswith("qq-official-") and item not in known)


def _apply_session_specials(
    root: Path,
    entries: dict[str, str],
    rels: Sequence[str],
    manifests: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "sessions_imported": [],
        "registry_merged": [],
        "node_messages_applied": 0,
        "node_messages_skipped": "",
        "session_bridge_missing": [],
        "session_continuity_applied": [],
    }
    registry_updates: dict[str, dict[str, Any]] = {}
    continuity_updates: dict[str, dict[str, Any]] = {}
    node_rows: list[dict[str, Any]] = []
    session_keys: set[str] = set()
    for rel in rels:
        parts = PurePosixPath(str(rel or "").replace("\\", "/")).parts
        if len(parts) != 3 or parts[0] != SESSION_ROOT:
            continue
        session_key = str((manifests.get(parts[1]) or {}).get("session_key") or "")
        if session_key:
            session_keys.add(session_key)
        if parts[2] == "registry.json" and session_key:
            try:
                payload = json.loads(base64.b64decode(str(entries.get(rel) or "")).decode("utf-8"))
            except (ValueError, TypeError):
                continue
            entry = payload.get("entry") if isinstance(payload, dict) else None
            if isinstance(entry, dict):
                registry_updates[session_key] = entry
        elif parts[2] == "continuity.json" and session_key:
            try:
                payload = json.loads(base64.b64decode(str(entries.get(rel) or "")).decode("utf-8"))
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict):
                continuity_updates[session_key] = payload
        elif parts[2] == "node_messages.jsonl":
            try:
                blob = base64.b64decode(str(entries.get(rel) or "")).decode("utf-8")
            except (ValueError, TypeError):
                continue
            for line in blob.splitlines():
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    node_rows.append(row)
    if registry_updates:
        result["registry_merged"] = _merge_external_registry(root, registry_updates)
        result["session_bridge_missing"] = _missing_bridges(
            root, {str(entry.get("bridge_id") or "") for entry in registry_updates.values()}
        )
    if node_rows:
        applied, reason = _upsert_frontdoor_node_messages(root, node_rows)
        result["node_messages_applied"] = applied
        result["node_messages_skipped"] = reason
    for session_key, payload in continuity_updates.items():
        _write_session_continuity(root, session_key, payload)
    result["session_continuity_applied"] = sorted(continuity_updates)
    result["sessions_imported"] = sorted(session_keys)
    return result


_CONTINUITY_CARRIED_KEYS = (
    "frontdoor_request_body_messages",
    "frontdoor_history_shrink_reason",
    "frontdoor_turns",
    "compression_state",
)


def _scrub_session_continuity(payload: dict[str, Any]) -> dict[str, Any]:
    """只留续跑真正要的四样：压缩后的基线、收缩理由、回合台账与压缩态。

    钉住头部、技能/工具可见集、请求工件路径、图片台账与通知台账都是**源机**的运行时
    事实——头部里写着源机的临时目录、路径锚、在跑进程与可交流会话，搬过来就是一份假合同。
    全部丢掉，并从基线首条 system 里摘掉钉住块，让目标机第一跳按自己的可见集重渲头部。
    """
    from g3ku.runtime.frontdoor.tool_contract import split_pinned_contract_from_system_text

    scrubbed = {key: payload[key] for key in _CONTINUITY_CARRIED_KEYS if key in payload}
    messages: list[dict[str, Any]] = []
    for index, item in enumerate(list(scrubbed.get("frontdoor_request_body_messages") or [])):
        if not isinstance(item, dict):
            continue
        record = dict(item)
        if index == 0 and str(record.get("role") or "").strip().lower() == "system":
            base, _pinned = split_pinned_contract_from_system_text(record.get("content"))
            record["content"] = base
        messages.append(record)
    scrubbed["frontdoor_request_body_messages"] = messages
    return scrubbed


def _write_session_continuity(root: Path, session_key: str, payload: dict[str, Any]) -> Path:
    path = _session_continuity_path(root, session_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(_scrub_session_continuity(payload), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp_path.replace(path)
    return path


def _same_path(left: str, right: Path) -> bool:
    try:
        return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(
            os.path.normpath(str(right))
        )
    except (OSError, ValueError):
        return False


def _record_session_migrations(
    root: Path, rels: Sequence[str], manifests: dict[str, dict[str, Any]]
) -> list[str]:
    """导入后给每个会话留一条迁移台账：通知车道下一跳按它投一次新地址提示。

    历史正文里的绝对路径是原样搬运的，导入不改写；这里只记账"这个会话来自别的项目"，
    由会话道在下一跳把新地址交给模型自查。同一个数据根来回导不算迁移，不留台账。
    """
    from g3ku.runtime.session_migration import record_migration

    faces_by_stem: dict[str, set[str]] = {}
    keys_by_stem: dict[str, str] = {}
    for rel in rels:
        parts = PurePosixPath(str(rel or "").replace("\\", "/")).parts
        if len(parts) < 3 or parts[0] != SESSION_ROOT:
            continue
        session_key = str((manifests.get(parts[1]) or {}).get("session_key") or "").strip()
        if not session_key:
            continue
        keys_by_stem[parts[1]] = session_key
        faces = faces_by_stem.setdefault(parts[1], set())
        sub = parts[2]
        if sub == "transcript.jsonl":
            faces.add("transcript")
        elif sub == "registry.json":
            faces.add("registry")
        elif sub == "node_messages.jsonl":
            faces.add("node_messages")
        elif sub == "members.json":
            faces.add("members")
        elif sub == "continuity.json":
            faces.add("continuity")
        elif sub in {"domain", "uploads", "workspace"}:
            faces.add(sub)

    target_root = resolve_data_root_for(root)
    recorded: list[str] = []
    for stem, session_key in sorted(keys_by_stem.items()):
        manifest = manifests.get(stem) or {}
        source_root = str(manifest.get("source_data_root") or "").strip()
        if source_root and _same_path(source_root, target_root):
            continue
        kind = str(manifest.get("domain_kind") or "").strip()
        scope = str(manifest.get("domain_scope") or "").strip()
        domain_dir = ""
        if kind in SESSION_DOMAIN_DIRS and scope:
            domain_dir = str(
                _workspace_anchor(root) / "memory" / SESSION_DOMAIN_DIRS[kind] / scope / "memory"
            )
        record_migration(
            root,
            session_key,
            source_data_root=source_root,
            faces=sorted(faces_by_stem.get(stem) or ()),
            domain_dir=domain_dir,
        )
        recorded.append(session_key)
    return sorted(recorded)


def _relative_to(workspace: Path, path: Path) -> str:
    return path.resolve().relative_to(workspace.resolve()).as_posix()


def _workspace_anchor(root: Path) -> Path:
    """记忆与工具清单一律锚在 `agents.defaults.workspace`，不是包根的 cwd。

    `g3ku/web/launcher.py` 启动时 chdir 到项目根，默认情况下两者重合；操作员改过这一项
    时只有这个锚点能指到记忆真正在的目录，否则会导出一份空记忆而不是报错。
    """
    raw = str(_section(_section(_raw_config(root), "agents"), "defaults").get("workspace") or "").strip()
    if not raw:
        return root
    path = Path(raw).expanduser()
    return Path(os.path.normpath(str(path if path.is_absolute() else root / path)))


def _memory_landing_paths(root: Path) -> dict[str, Path]:
    """目标机的全局路径也决定私有域各自工作区内的相对布局。"""
    anchor = _workspace_anchor(root)
    memory_file = MEMORY_MIRROR_KEY
    notes_dir = MEMORY_NOTES_KEY
    dream_state = MEMORY_DREAM_KEY
    try:
        # 清单缺失或读不动都回默认值：导入要能在还没走完解锁/种子流程的新设备上跑。
        settings = load_tool_settings_from_manifest(anchor, MEMORY_TOOL_NAME, MemoryRuntimeSettings)
        memory_file = str(settings.document.memory_file or "").strip() or memory_file
        notes_dir = str(settings.document.notes_dir or "").strip() or notes_dir
        dream_state = str(settings.dream.state_file or "").strip() or dream_state
    except Exception:
        pass
    return {
        MEMORY_MIRROR_KEY: anchor / memory_file,
        MEMORY_STATE_DB_KEY: anchor / MEMORY_STATE_DB_KEY,
        MEMORY_NOTES_KEY: anchor / notes_dir,
        MEMORY_INDEX_KEY: anchor / MEMORY_INDEX_KEY,
        MEMORY_DREAM_KEY: anchor / dream_state,
    }


def _persona_landing_paths(
    root: Path, memory_land: dict[str, Path] | None = None
) -> dict[str, Path]:
    """人设面在这台机器上的两个落点：保留 note 跟随记忆清单，照片固定在 workspace 根。"""
    land = memory_land if memory_land is not None else _memory_landing_paths(root)
    return {
        PERSONA_NOTE_KEY: land[MEMORY_NOTES_KEY] / note_file_name(PERSONA_NOTE_REF),
        PERSONA_PHOTOS_KEY: _workspace_anchor(root) / PERSONA_PHOTO_DIR_NAME,
    }


def _stickers_landing_paths(root: Path) -> dict[str, Path]:
    """表情包面在这台机器上的落点：`<workspace>/stickers` 整棵树。"""
    return {STICKERS_DIR_ROOT: _workspace_anchor(root) / STICKERS_DIR_ROOT}


def _resources_landing_paths(root: Path) -> dict[str, Path]:
    """资源面落点：活资源目录锚在数据根，目录名跟随本机配置（与资源管理器同源）。"""
    anchor = resolve_data_root_for(root)
    section = _section(_raw_config(root), "resources")
    skills_dir = _path_field(section, "skills_dir", "skillsDir", default="skills")
    tools_dir = _path_field(section, "tools_dir", "toolsDir", default="tools")
    return {
        RESOURCES_SKILLS_ROOT: anchor / skills_dir,
        RESOURCES_TOOLS_ROOT: anchor / tools_dir,
    }


def _output_landing_paths(root: Path) -> dict[str, Path]:
    """产出面落点：数据根下 `output/`，与 data_work_path('output') 同一锚点。"""
    return {OUTPUT_DIR_ROOT: resolve_data_root_for(root) / OUTPUT_DIR_ROOT}


def _clean_resource_selection(selection: Any) -> dict[str, list[str]]:
    raw = selection if isinstance(selection, dict) else {}
    cleaned: dict[str, list[str]] = {}
    for kind in RESOURCE_KINDS:
        ids: list[str] = []
        for value in raw.get(kind) or []:
            text = str(value or "").strip()
            if not text:
                continue
            if not admin_segment_ok(text):
                raise ValueError(f"unsafe resource id rejected: {text}")
            if text not in ids:
                ids.append(text)
        cleaned[kind] = ids
    return cleaned


def _entry_scope(rel: str) -> str:
    text = str(rel or "").strip().replace("\\", "/")
    if text.startswith(f"{CONFIG_BUNDLE_ROOT}/"):
        return SCOPE_CONFIG
    if text.startswith(f"{MEMORY_DIR_ROOT}/"):
        return SCOPE_MEMORY
    if text.startswith(f"{PERSONA_DIR_ROOT}/"):
        return SCOPE_PERSONA
    if text.startswith(f"{STICKERS_DIR_ROOT}/"):
        return SCOPE_STICKERS
    if text.startswith(f"{RESOURCES_DIR_ROOT}/"):
        return SCOPE_RESOURCES
    if text.startswith(f"{OUTPUT_DIR_ROOT}/"):
        return SCOPE_OUTPUT
    if text.startswith(f"{SESSION_ROOT}/"):
        return SCOPE_SESSIONS
    return ""


def _validate_scopes(
    scopes: Sequence[str] | None, *, allowed: Sequence[str] = BUNDLE_SCOPES
) -> tuple[str, ...]:
    cleaned = {str(scope or "").strip().lower() for scope in (scopes or ())}
    cleaned.discard("")
    unknown = sorted(cleaned - set(allowed))
    if unknown:
        raise ValueError(f"unknown bundle scope: {unknown[0]}")
    if not cleaned:
        raise ValueError("bundle_scope_empty")
    return tuple(scope for scope in allowed if scope in cleaned)


def _envelope_scopes(envelope: dict[str, Any]) -> tuple[str, ...]:
    version = int(envelope.get("version") or 0)
    if version < MEMORY_BUNDLE_VERSION:
        return (SCOPE_CONFIG,)
    if version < PERSONA_BUNDLE_VERSION:
        allowed = V3_BUNDLE_SCOPES
    elif version < STICKERS_BUNDLE_VERSION:
        allowed = V4_BUNDLE_SCOPES
    elif version < SCOPES_BUNDLE_VERSION:
        allowed = V6_BUNDLE_SCOPES
    elif version < LEGACY_SESSIONS_BUNDLE_VERSION:
        allowed = V7_BUNDLE_SCOPES
    else:
        allowed = BUNDLE_SCOPES
    return _validate_scopes(envelope.get("scopes"), allowed=allowed)


def _count_by_scope(rels: Sequence[str], scope: str) -> int:
    return sum(1 for rel in rels if _entry_scope(rel) == scope)


def _collect_config_entries(workspace: Path, skipped: list[str]) -> dict[str, str]:
    entries: dict[str, str] = {}
    for path in _iter_source_files(workspace):
        _encode_or_skip(path, _relative_to(workspace, path), entries, skipped)
    return entries


def _all_memory_modes(root: Path, overrides: dict[str, str], owners: dict[str, str]) -> dict[str, str]:
    """An inherited source mode clears a stale target override only for a known source session."""
    from g3ku.session.manager import SessionManager

    keys = set(_read_external_registry(root)) | set(owners.values())
    workspace = _workspace_anchor(root)
    if (workspace / SESSION_ROOT).is_dir():
        keys.update(row["key"] for row in SessionManager(workspace).list_sessions() if row.get("key"))
    return dict.fromkeys(sorted(keys), memory_sync_settings.MODE_INHERIT) | overrides


def _collect_memory_entries(
    root: Path, *, modes: dict[str, str] | None = None,
    task_owners: dict[str, str] | None = None,
) -> dict[str, str]:
    land = _memory_landing_paths(root)
    persona_note_name = note_file_name(PERSONA_NOTE_REF)
    entries: dict[str, str] = {}
    for key in (MEMORY_MIRROR_KEY, MEMORY_STATE_DB_KEY):
        path = land[key]
        if path.is_file():
            entries[key] = _encode_memory_file(path)
    for key in (MEMORY_NOTES_KEY, MEMORY_INDEX_KEY):
        directory = land[key]
        if not directory.is_dir():
            continue
        for child in sorted(directory.iterdir()):
            # 人设 note 只随人设面走；`.bak.<stamp>` 是漂移取证，不是记忆。
            if child.name == persona_note_name:
                continue
            if child.is_file() and child.suffix in MEMORY_NOTE_SUFFIXES:
                entries[f"{key}/{child.name}"] = _encode_memory_file(child)
    if task_owners is None:
        task_owners = _task_memory_owners(root)
    registry = _read_external_registry(root) if task_owners else {}
    for kind, dirname in SESSION_DOMAIN_DIRS.items():
        logical_root = f"{MEMORY_DIR_ROOT}/{dirname}"
        base = land[MEMORY_STATE_DB_KEY].parent / dirname
        if not base.is_dir() or base.is_symlink():
            continue
        for directory in sorted(base.iterdir()):
            if not group_scope_name_ok(directory.name):
                continue
            owner = task_owners.get(directory.name, "") if kind == "task" else ""
            domain = _session_domain_target(owner, registry.get(owner)) if owner else None
            files = _private_memory_files(land, directory, owner, domain)
            for name, source in files.items():
                entries[f"{logical_root}/{directory.name}/{name}"] = _encode_memory_file(source)
    if modes is None:
        modes = memory_sync_settings.read_session_modes(_memory_sync_path(root))
    # A session can be isolated before the first memory is ever written.
    if not modes and not any(rel.endswith("/memory_state.sqlite3") for rel in entries):
        raise ValueError("bundle_memory_store_missing")
    all_modes = _all_memory_modes(root, modes, task_owners)
    if all_modes:
        entries[MEMORY_SYNC_KEY] = _encode_json({"version": 1, "sessions": all_modes})
    return entries


def _collect_persona_entries(root: Path, skipped: list[str]) -> dict[str, str]:
    land = _persona_landing_paths(root)
    entries: dict[str, str] = {}
    note = land[PERSONA_NOTE_KEY]
    if note.is_file():
        _encode_or_skip(note, PERSONA_NOTE_KEY, entries, skipped)
    photos = land[PERSONA_PHOTOS_KEY]
    if photos.is_dir():
        for child in sorted(photos.iterdir()):
            if child.is_file() and child.suffix.lower() in PERSONA_PHOTO_SUFFIXES:
                _encode_or_skip(child, f"{PERSONA_PHOTOS_KEY}/{child.name}", entries, skipped)
    if not entries:
        # 勾了人设却没有任何内容：导出会得到一个"看起来带了人设"的空面，导入方
        # 还会按整包替换清掉目标机的人设，宁可在这里拒绝。
        raise ValueError("bundle_persona_empty")
    return entries


def _collect_sticker_entries(
    root: Path, progress: ProgressReport = _noop_progress, skipped: list[str] | None = None
) -> dict[str, str]:
    """表情包面：操作员的包目录整棵带走，只认 manifest/registry 与分类图片。

    目录里可能有编辑器残留、缩略图缓存之类不属于表情包树的文件；入口与出口都按
    同一份白名单收，保证「导出的包一定导得回去」。

    预置包随仓库分发、由升级维护，不进包：它在目标机上有自己的版本，带上旧版本
    反而会整包覆盖回新装设备。
    """
    base = _stickers_landing_paths(root)[STICKERS_DIR_ROOT]
    entries: dict[str, str] = {}
    skipped = skipped if skipped is not None else []
    builtin_skipped = 0
    if base.is_dir():
        for pack_dir in sorted(base.iterdir(), key=lambda item: item.name):
            if not pack_dir.is_dir() or pack_dir.is_symlink() or not admin_segment_ok(pack_dir.name):
                continue
            if is_builtin_pack(pack_dir.name):
                builtin_skipped += 1
                continue
            for child in sorted(pack_dir.iterdir(), key=lambda item: item.name):
                if child.is_file() and not child.is_symlink() and child.name in STICKER_PACK_FILES:
                    _encode_or_skip(
                        child, f"{STICKERS_DIR_ROOT}/{pack_dir.name}/{child.name}", entries, skipped
                    )
                    progress("collect", len(entries), 0)
                elif child.is_dir() and not child.is_symlink() and admin_segment_ok(child.name):
                    for image in sorted(child.iterdir(), key=lambda item: item.name):
                        if image.is_file() and not image.is_symlink() and image.suffix.lower() in IMAGE_SUFFIXES:
                            _encode_or_skip(
                                image,
                                f"{STICKERS_DIR_ROOT}/{pack_dir.name}/{child.name}/{image.name}",
                                entries,
                                skipped,
                            )
                            progress("collect", len(entries), 0)
    if not entries:
        # 勾了表情包却没有可导出的包：导出会得到一个"看起来带了表情包"的空面，
        # 导入方还会按整面替换动到目标机的包，宁可在这里拒绝。
        if builtin_skipped:
            raise ValueError("bundle_stickers_only_builtin")
        raise ValueError("bundle_stickers_empty")
    return entries


def _collect_resource_entries(
    root: Path, selection: dict[str, list[str]], progress: ProgressReport, skipped: list[str]
) -> dict[str, str]:
    """资源面：只收勾选的技能/工具目录，整棵带走（含内置）；杂项与锁文件按配置面同一份排除名单。"""
    land = _resources_landing_paths(root)
    entries: dict[str, str] = {}
    for kind in RESOURCE_KINDS:
        root_key = f"{RESOURCES_DIR_ROOT}/{kind}"
        base = land[root_key]
        for resource_id in selection.get(kind) or []:
            directory = base / resource_id
            if not directory.is_dir() or directory.is_symlink():
                continue
            for child in _iter_tree_files(directory):
                if child.name in EXCLUDED_NAMES or child.suffix in COMPANION_SUFFIXES:
                    continue
                rel = f"{root_key}/{resource_id}/{child.relative_to(directory).as_posix()}"
                _encode_or_skip(child, rel, entries, skipped)
                progress("collect", len(entries), 0)
    if not entries:
        raise ValueError("bundle_resources_empty")
    return entries


def _collect_output_entries(
    root: Path, progress: ProgressReport, skipped: list[str]
) -> dict[str, str]:
    """产出面：数据根下 `output/` 整棵树；导入方按整面替换理解它。"""
    base = _output_landing_paths(root)[OUTPUT_DIR_ROOT]
    entries: dict[str, str] = {}
    if base.is_dir():
        for child in _iter_tree_files(base):
            if child.name in EXCLUDED_NAMES or child.suffix in COMPANION_SUFFIXES:
                continue
            rel = f"{OUTPUT_DIR_ROOT}/{child.relative_to(base).as_posix()}"
            _encode_or_skip(child, rel, entries, skipped)
            progress("collect", len(entries), 0)
    if not entries:
        raise ValueError("bundle_output_empty")
    return entries


def _collect_entries(
    workspace: Path,
    scopes: tuple[str, ...],
    *,
    resource_selection: dict[str, list[str]] | None = None,
    progress: ProgressReport = _noop_progress,
    skipped: list[str] | None = None,
    modes: dict[str, str] | None = None,
    task_owners: dict[str, str] | None = None,
) -> dict[str, str]:
    skipped = skipped if skipped is not None else []
    entries: dict[str, str] = {}
    if SCOPE_CONFIG in scopes:
        entries.update(_collect_config_entries(workspace, skipped))
        progress("collect", len(entries), 0)
    if SCOPE_MEMORY in scopes:
        entries.update(_collect_memory_entries(workspace, modes=modes, task_owners=task_owners))
        progress("collect", len(entries), 0)
    if SCOPE_PERSONA in scopes:
        entries.update(_collect_persona_entries(workspace, skipped))
        progress("collect", len(entries), 0)
    if SCOPE_STICKERS in scopes:
        entries.update(_collect_sticker_entries(workspace, progress, skipped))
        progress("collect", len(entries), 0)
    if SCOPE_RESOURCES in scopes:
        entries.update(
            _collect_resource_entries(
                workspace, _clean_resource_selection(resource_selection), progress, skipped
            )
        )
    if SCOPE_OUTPUT in scopes:
        entries.update(_collect_output_entries(workspace, progress, skipped))
    return entries


def _iter_tree_files(base: Path) -> list[Path]:
    """遍历一棵活树的可读文件；遍历途中目录消失/不可读只丢那一块，不拖垮整面。"""
    try:
        return [item for item in sorted(base.rglob("*")) if item.is_file() and not item.is_symlink()]
    except OSError:
        return []


def _iter_source_files(workspace: Path) -> list[Path]:
    files: list[Path] = []
    for rel in bundle_paths(workspace):
        root = workspace / rel
        if root.is_dir():
            try:
                files.extend(
                    child
                    for child in sorted(root.rglob("*"))
                    if child.is_file() and child.name not in EXCLUDED_NAMES
                    and child.suffix not in COMPANION_SUFFIXES
                )
            except OSError:
                # 活树在遍历途中被改写：只丢这一块，逐文件读取失败另有跳过账。
                continue
        elif root.is_file():
            files.append(root)
    return files


def _snapshot_sqlite(source: Path) -> bytes:
    # sqlite3 的 with conn 只提交事务、不关连接，句柄留着会让 Windows 删不掉临时目录。
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / source.name
        with (
            closing(sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)) as read_conn,
            closing(sqlite3.connect(target)) as write_conn,
        ):
            read_conn.backup(write_conn)
        return target.read_bytes()


def _restore_sqlite(blob: bytes, target: Path) -> None:
    """写回正被其他连接持有的库文件要用在线 backup，替换文件会撞上残留 -wal。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / target.name
        source.write_bytes(blob)
        with (
            closing(sqlite3.connect(source)) as read_conn,
            closing(sqlite3.connect(target)) as write_conn,
        ):
            read_conn.backup(write_conn)


def _encode_file(path: Path) -> str:
    blob = _snapshot_sqlite(path) if path.suffix in SQLITE_SUFFIXES else path.read_bytes()
    return base64.b64encode(blob).decode("ascii")


def _encode_or_skip(path: Path, rel: str, entries: dict[str, str], skipped: list[str]) -> None:
    """单个文件读不出来（正在被写、被独占、读取途中消失）就跳过并记账，不拖垮整次导出。"""
    try:
        entries[rel] = _encode_file(path)
    except (OSError, sqlite3.Error):
        skipped.append(rel)


def _pack_payload(
    raw: bytes, *, level: int = 1, progress: ProgressReport | None = None
) -> bytes:
    """v6 载荷压缩：默认 level 1 已吃掉 base64 的结构性冗余（约 23%），再抬档只省 1–2%、
    却多花十几秒，所以默认低档 + 高 memLevel 换速度。产出面（output）可能是几百 MB 的
    文档与素材，体积比耗时更值钱，该面随包时改用 level 9；解压与档位无关。"""
    compressor = zlib.compressobj(level=level, memLevel=9)
    if progress is None:
        return compressor.compress(raw) + compressor.flush()
    chunks: list[bytes] = []
    total = len(raw)
    step = 4 * 1024 * 1024
    for start in range(0, total, step):
        chunks.append(compressor.compress(raw[start:start + step]))
        progress("compress", min(start + step, total), total)
    chunks.append(compressor.flush())
    return b"".join(chunks)


def _unpack_payload(blob: bytes, *, progress: ProgressReport | None = None) -> bytes:
    if progress is None:
        return zlib.decompress(blob)
    decompressor = zlib.decompressobj()
    chunks: list[bytes] = []
    total = len(blob)
    step = 4 * 1024 * 1024
    for start in range(0, total, step):
        chunks.append(decompressor.decompress(blob[start:start + step]))
        progress("decompress", min(start + step, total), total)
    chunks.append(decompressor.flush())
    return b"".join(chunks)


def _validate_password(password: str) -> str:
    text = str(password or "")
    if not text:
        raise ValueError("password is required")
    return text


def export_bundle(
    workspace: Path | None = None,
    *,
    password: str = "",
    use_project_password: bool = True,
    scopes: Sequence[str] | None = None,
    resource_selection: dict[str, Any] | None = None,
    session_selection: Sequence[str] | None = None,
    session_workspace_selection: Sequence[str] | None = None,
    progress: ProgressReport | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Pack the selected面 into one encrypted file.

    `scopes` decides what travels: 配置面 carries the wiring plus the master key,
    记忆面 carries the memory store, its notes and the resident mirror, 人设面
    carries the reserved persona note plus `my_image/`, 表情包面 carries the
    pack tree under `<workspace>/stickers`, 资源面 carries the checked skill/tool
    directories (builtins included) named by `resource_selection`, and 产出面
    carries the whole `output/` tree under the data root. With
    `use_project_password` the bundle key is the live master key and the
    password envelope travels inside the bundle, so the operator types nothing
    here and unlocks the import with their normal project password. The
    envelope is not secret material — it only turns a plaintext password into
    that key — so shipping it keeps the bundle protected by the password.

    `cancel_check` is read at every progress step and right before the file is
    written; raising from it aborts without leaving a partial bundle.
    """
    base_report = progress or _noop_progress
    check = cancel_check or _noop_cancel
    check()

    def report(phase: str, done: int, total: int) -> None:
        check()
        base_report(phase, done, total)
    clean_scopes = _validate_scopes(scopes if scopes is not None else (SCOPE_CONFIG,))
    session_keys = [
        str(item or "").strip() for item in list(session_selection or []) if str(item or "").strip()
    ]
    session_workspace_keys = [
        str(item or "").strip()
        for item in list(session_workspace_selection or [])
        if str(item or "").strip() in set(session_keys)
    ]
    if SCOPE_SESSIONS in clean_scopes and not session_keys:
        # 勾了会话面却一个会话都没选：按没勾处理，不往包里写一个空面。
        clean_scopes = tuple(scope for scope in clean_scopes if scope != SCOPE_SESSIONS)
        if not clean_scopes:
            raise ValueError("bundle_scope_empty")
    root = (workspace or Path.cwd()).resolve()
    service = get_bootstrap_security_service(root)
    master_key = service.active_master_key()
    if not master_key:
        raise ValueError("project is locked")

    salt = b""
    unlock_envelope: dict[str, Any] | None = None
    if use_project_password:
        unlock_envelope = service.master_key_envelope()
        if unlock_envelope is None:
            raise ValueError("project unlock password is not configured")
        bundle_key = master_key
        key_source = KEY_SOURCE_PROJECT_PASSWORD
    else:
        salt = os.urandom(16)
        bundle_key = _key_for(_validate_password(password), salt)
        key_source = KEY_SOURCE_BUNDLE_PASSWORD

    selection = (
        _clean_resource_selection(resource_selection)
        if SCOPE_RESOURCES in clean_scopes
        else {kind: [] for kind in RESOURCE_KINDS}
    )
    check()
    stamp = _stamp()
    created_at = _now_iso()
    skipped: list[str] = []
    modes = {}
    task_owners = {}
    if SCOPE_MEMORY in clean_scopes or SCOPE_SESSIONS in clean_scopes:
        modes = memory_sync_settings.read_session_modes(_memory_sync_path(root))
        task_owners = _task_memory_owners(root)
    entries = _collect_entries(
        root, clean_scopes, resource_selection=selection, progress=report, skipped=skipped,
        modes=modes, task_owners=task_owners,
    )
    if SCOPE_CONFIG in clean_scopes:
        policy = _collect_governance_policy(
            root, selection=selection, with_resources=SCOPE_RESOURCES in clean_scopes
        )
        if policy is not None:
            entries[GOVERNANCE_POLICY_KEY] = policy
    if SCOPE_SESSIONS in clean_scopes:
        session_entries, session_skipped = _collect_session_entries(
            root, session_keys, session_workspace_keys,
            modes=modes, task_owners=task_owners, memory_entries=entries,
        )
        entries.update(session_entries)
        skipped.extend(session_skipped)
    payload: dict[str, Any] = {
        "created_at": created_at,
        "workspace_label": root.name,
        "entries": entries,
    }
    if SCOPE_MEMORY in clean_scopes and SCOPE_SESSIONS in clean_scopes:
        # 两面都可以单独导入。同一个域在包内只保存一份快照，展开时由域名反推唯一来源。
        shared = [
            rel for rel in session_entries
            if PurePosixPath(rel).parts[2] == "domain" and _shared_memory_key(rel) in entries
        ]
        if shared:
            payload["shared_memory_entries"] = shared
            payload["entries"] = entries.copy()
            for rel in shared:
                del payload["entries"][rel]
    if SCOPE_CONFIG in clean_scopes:
        # 只带记忆或人设的包不必再拷一份主密钥：那面根本不动密钥，少一份副本就少一个泄漏面。
        payload["master_key"] = master_key
    report("compress", 0, 0)
    token = fernet_from_key(bundle_key).encrypt(
        _pack_payload(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            level=9 if SCOPE_OUTPUT in clean_scopes else 1,
            progress=report,
        )
    )
    version = COMPRESSED_BUNDLE_VERSION
    if SCOPE_RESOURCES in clean_scopes or SCOPE_OUTPUT in clean_scopes:
        version = SCOPES_BUNDLE_VERSION
    if SCOPE_SESSIONS in clean_scopes or MEMORY_SYNC_KEY in entries or any(
        rel.startswith(("memory/sessions/", "memory/tasks/"))
        or (rel.startswith("memory/") and rel.endswith("/dream_state.json"))
        for rel in entries
    ):
        version = SESSIONS_BUNDLE_VERSION
    envelope = {
        "kind": BUNDLE_KIND,
        "version": version,
        # 格式版本决定能不能读，程序版本只用于对照：跨设备排障时"两端构建不一致"
        # 是最常见的原因，光靠 version 字段查不出来。
        "app_version": __version__,
        "created_at": created_at,
        "workspace_label": payload["workspace_label"],
        "scopes": list(clean_scopes),
        "key_source": key_source,
        "kdf": {} if use_project_password else dict(PASSWORD_KDF),
        "salt_b64": base64.b64encode(salt).decode("ascii") if salt else "",
        "unlock_envelope": unlock_envelope,
    }
    if SCOPE_RESOURCES in clean_scopes:
        envelope["resource_selection"] = selection

    output_dir = root / BUNDLE_OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{BUNDLE_KIND}-{stamp}{BUNDLE_EXTENSION}"
    path = output_dir / filename
    check()
    _write_bundle_file(path, envelope, token)
    os.chmod(path, 0o600)

    base_report("done", len(entries), len(entries))
    return {
        "path": str(path),
        "filename": filename,
        "created_at": created_at,
        "app_version": __version__,
        "workspace_label": payload["workspace_label"],
        "key_source": key_source,
        "scopes": list(clean_scopes),
        "entries": sorted(entries),
        "entry_count": len(entries),
        "config_entry_count": _count_by_scope(entries, SCOPE_CONFIG),
        "memory_entry_count": _count_by_scope(entries, SCOPE_MEMORY),
        "persona_entry_count": _count_by_scope(entries, SCOPE_PERSONA),
        "sticker_entry_count": _count_by_scope(entries, SCOPE_STICKERS),
        "resource_entry_count": _count_by_scope(entries, SCOPE_RESOURCES),
        "output_entry_count": _count_by_scope(entries, SCOPE_OUTPUT),
        "session_entry_count": _count_by_scope(entries, SCOPE_SESSIONS),
        "session_keys": list(session_keys),
        "session_workspace_keys": list(session_workspace_keys),
        "resource_selection": selection,
        # 导出途中正在变化/被独占的文件：跳过并记账，整次导出不因此失败。
        "skipped": sorted(skipped),
        "skipped_entry_count": len(skipped),
        "bytes": path.stat().st_size,
    }


def _write_bundle_file(path: Path, header: dict[str, Any], token: bytes) -> None:
    """v6 落盘：magic + 头长度 + 明文头 JSON + 原始令牌（不 base64）。"""
    header_bytes = json.dumps(header, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(header_bytes) > BUNDLE_HEADER_LIMIT:
        raise ValueError("config bundle header too large")
    # 逐段写：令牌本身已是几百 MB，再拼成一个完整 bytes 只是多一份峰值内存。
    with path.open("wb") as handle:
        handle.write(BUNDLE_MAGIC)
        handle.write(len(header_bytes).to_bytes(8, "big"))
        handle.write(header_bytes)
        handle.write(token)


def _read_envelope(archive_path: Path) -> dict[str, Any]:
    """读外层：v6 二进制头 + 原始令牌；v2–v5 是纯 JSON 文本。

    令牌挂在返回字典的 `_token` 键上，只在本进程里用，不写回。
    """
    path = Path(archive_path)
    try:
        with path.open("rb") as handle:
            prefix = handle.read(len(BUNDLE_MAGIC))
            if prefix == BUNDLE_MAGIC:
                size_bytes = handle.read(8)
                if len(size_bytes) != 8:
                    raise ValueError("invalid config bundle header")
                header_size = int.from_bytes(size_bytes, "big")
                if header_size <= 0 or header_size > BUNDLE_HEADER_LIMIT:
                    raise ValueError("invalid config bundle header")
                header_bytes = handle.read(header_size)
                if len(header_bytes) != header_size:
                    raise ValueError("invalid config bundle header")
                envelope = json.loads(header_bytes.decode("utf-8"))
                if not isinstance(envelope, dict):
                    raise ValueError("invalid config bundle header")
                token = handle.read()
                if not token:
                    raise ValueError("invalid config bundle envelope")
                envelope[_ENVELOPE_TOKEN_KEY] = token
            else:
                handle.seek(0)
                envelope = json.loads(handle.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("not a config bundle file") from exc
    if not isinstance(envelope, dict) or envelope.get("kind") != BUNDLE_KIND:
        raise ValueError("not a config bundle file")
    if int(envelope.get("version") or 0) not in SUPPORTED_BUNDLE_VERSIONS:
        raise ValueError("unsupported config bundle version")
    return envelope


def _decrypt_payload(
    envelope: dict[str, Any], password: str, *, progress: ProgressReport | None = None
) -> dict[str, Any]:
    token = envelope.get(_ENVELOPE_TOKEN_KEY)
    if token is None:
        payload_b64 = str(envelope.get("payload_b64") or "").strip()
        if not payload_b64:
            raise ValueError("invalid config bundle envelope")
        token = base64.b64decode(payload_b64)
    elif not isinstance(token, (bytes, bytearray)) or not token:
        raise ValueError("invalid config bundle envelope")
    if str(envelope.get("key_source") or "") == KEY_SOURCE_PROJECT_PASSWORD:
        unlock_envelope = envelope.get("unlock_envelope")
        if not isinstance(unlock_envelope, dict):
            raise ValueError("invalid config bundle envelope")
        bundle_key = unwrap_master_key(unlock_envelope, password)
    else:
        salt_b64 = str(envelope.get("salt_b64") or "").strip()
        if not salt_b64:
            raise ValueError("invalid config bundle envelope")
        bundle_key = _key_for(password, base64.b64decode(salt_b64))
    try:
        if progress is not None:
            progress("decrypt", 0, 0)
        decrypted = fernet_from_key(bundle_key).decrypt(token)
        if int(envelope.get("version") or 0) >= COMPRESSED_BUNDLE_VERSION:
            decrypted = _unpack_payload(decrypted, progress=progress)
        payload = json.loads(decrypted.decode("utf-8"))
    except InvalidToken as exc:
        raise ValueError("invalid password") from exc
    except (zlib.error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid config bundle payload") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid config bundle payload")
    shared = payload.get("shared_memory_entries", [])
    if not isinstance(shared, list):
        raise ValueError("invalid config bundle shared memory entries")
    if shared and not {SCOPE_MEMORY, SCOPE_SESSIONS}.issubset(_envelope_scopes(envelope)):
        raise ValueError("invalid config bundle shared memory scopes")
    for rel in shared:
        entries = payload.get("entries")
        if not isinstance(entries, dict) or not isinstance(rel, str):
            raise ValueError("invalid shared memory entry")
        source = _shared_memory_key(rel)
        if source not in entries or rel in entries:
            raise ValueError(f"invalid shared memory entry: {rel}")
        entries[rel] = entries[source]
    return payload


def _safe_relative_path(rel: str) -> PurePosixPath:
    text = str(rel or "").replace("\\", "/").strip()
    parts = PurePosixPath(text).parts
    if not parts or parts[0] not in BUNDLE_ROOTS:
        raise ValueError(f"bundle entry outside package roots rejected: {text}")
    if text.startswith("/") or ".." in parts or ":" in parts[0]:
        raise ValueError(f"unsafe bundle path rejected: {text}")
    return PurePosixPath(*parts)


def _isolated_memory_entry_target(land: dict[str, Path], rel: str, logical_root: str) -> Path:
    """隔离记忆逻辑名 → 本机落点；只认固定布局，scope 与文件名都必须安全。"""
    parts = PurePosixPath(rel).parts
    expected_prefix = PurePosixPath(logical_root).parts
    if len(parts) < len(expected_prefix) + 2 or tuple(parts[: len(expected_prefix)]) != expected_prefix:
        raise ValueError(f"unsupported isolated memory bundle path: {rel}")
    scope = parts[len(expected_prefix)]
    if not group_scope_name_ok(scope):
        raise ValueError(f"unsafe isolated memory bundle path rejected: {rel}")
    rest = parts[len(expected_prefix) + 1 :]
    directory = land[MEMORY_STATE_DB_KEY].parent / expected_prefix[1] / scope
    if len(rest) == 1 and (
        rest[0] in SESSION_DOMAIN_FILES
        or (logical_root == f"memory/{TASK_MEMORY_DIRNAME}" and rest[0] == TASK_ORIGIN_NAME)
    ):
        target = _domain_path(land, directory, rest[0])
    elif (
        len(rest) == 2
        and rest[0] in ISOLATED_MEMORY_NOTE_DIRS
        and PurePosixPath(rest[1]).suffix in MEMORY_NOTE_SUFFIXES
    ):
        target = _safe_session_join(_domain_path(land, directory, rest[0]), rest[1:], rel)
    else:
        raise ValueError(f"unsupported isolated memory bundle path: {rel}")
    if directory.is_symlink() or directory.parent.is_symlink() or not target.resolve().is_relative_to(directory.resolve()):
        raise ValueError(f"unsafe isolated memory bundle path rejected: {rel}")
    return target


def _memory_entry_target(land: dict[str, Path], rel: str) -> Path:
    """包内逻辑名 → 这台机器的落点；路径由本机清单算，所以不跟包里的字节走。"""
    for logical_root in ISOLATED_MEMORY_ROOTS:
        if rel.startswith(f"{logical_root}/"):
            return _isolated_memory_entry_target(land, rel, logical_root)
    for key, base in land.items():
        if key == MEMORY_DREAM_KEY:
            continue
        if rel == key:
            if key in (MEMORY_NOTES_KEY, MEMORY_INDEX_KEY):
                raise ValueError(f"memory bundle entry must name a file: {rel}")
            return base
        prefix = f"{key}/"
        if rel.startswith(prefix):
            name = rel[len(prefix):]
            if "/" in name or "\\" in name or ":" in name or name in {"", ".", ".."}:
                raise ValueError(f"unsafe memory bundle path rejected: {rel}")
            return base / name
    raise ValueError(f"unsupported memory bundle path: {rel}")


def _persona_entry_target(land: dict[str, Path], rel: str) -> Path:
    """人设面的逻辑名 → 本机落点；note 走记忆清单，照片固定回 workspace 根。"""
    if rel == PERSONA_NOTE_KEY:
        return land[PERSONA_NOTE_KEY]
    prefix = f"{PERSONA_PHOTOS_KEY}/"
    if rel.startswith(prefix):
        name = rel[len(prefix):]
        if "/" in name or "\\" in name or ":" in name or name in {"", ".", ".."}:
            raise ValueError(f"unsafe persona bundle path rejected: {rel}")
        if PurePosixPath(name).suffix.lower() not in PERSONA_PHOTO_SUFFIXES:
            raise ValueError(f"unsupported persona bundle path: {rel}")
        return land[PERSONA_PHOTOS_KEY] / name
    raise ValueError(f"unsupported persona bundle path: {rel}")


def _stickers_entry_target(land: dict[str, Path], rel: str) -> Path:
    """表情包面的逻辑名 → 本机落点；只认包边车与分类图片两种形状。"""
    base = land[STICKERS_DIR_ROOT]
    parts = PurePosixPath(rel).parts
    if len(parts) < 3 or parts[0] != STICKERS_DIR_ROOT:
        raise ValueError(f"unsupported sticker bundle path: {rel}")
    pack = parts[1]
    rest = parts[2:]
    if not admin_segment_ok(pack):
        raise ValueError(f"unsafe sticker bundle path rejected: {rel}")
    if len(rest) == 1 and rest[0] in STICKER_PACK_FILES:
        return base / pack / rest[0]
    if (
        len(rest) == 2
        and admin_segment_ok(rest[0])
        and PurePosixPath(rest[1]).suffix.lower() in IMAGE_SUFFIXES
    ):
        return base / pack / rest[0] / rest[1]
    raise ValueError(f"unsupported sticker bundle path: {rel}")


def _resources_entry_target(land: dict[str, Path], rel: str) -> Path:
    """资源面逻辑名 → 本机落点：`resources/<skills|tools>/<id>/<相对路径>`。"""
    parts = PurePosixPath(rel).parts
    if (
        len(parts) < 4
        or parts[0] != RESOURCES_DIR_ROOT
        or parts[1] not in RESOURCE_KINDS
    ):
        raise ValueError(f"unsupported resource bundle path: {rel}")
    resource_id = parts[2]
    if not admin_segment_ok(resource_id):
        raise ValueError(f"unsafe resource bundle path rejected: {rel}")
    rest = parts[3:]
    if any(":" in part or part in {"", ".", ".."} for part in rest):
        raise ValueError(f"unsafe resource bundle path rejected: {rel}")
    return land[f"{RESOURCES_DIR_ROOT}/{parts[1]}"].joinpath(resource_id, *rest)


def _output_entry_target(land: dict[str, Path], rel: str) -> Path:
    """产出面逻辑名 → 本机落点：`output/<相对路径>`，整面替换。"""
    parts = PurePosixPath(rel).parts
    if len(parts) < 2 or parts[0] != OUTPUT_DIR_ROOT:
        raise ValueError(f"unsupported output bundle path: {rel}")
    rest = parts[1:]
    if any(":" in part or part in {"", ".", ".."} for part in rest):
        raise ValueError(f"unsafe output bundle path rejected: {rel}")
    return land[OUTPUT_DIR_ROOT].joinpath(*rest)


def _entry_targets(
    root: Path, rels: list[str], *, session_manifests: dict[str, dict[str, Any]] | None = None
) -> dict[str, Path]:
    memory_land = _memory_landing_paths(root)
    persona_land = _persona_landing_paths(root, memory_land)
    stickers_land = _stickers_landing_paths(root)
    resources_land = _resources_landing_paths(root)
    output_land = _output_landing_paths(root)
    manifests = session_manifests or {}
    targets: dict[str, Path] = {}
    for rel in rels:
        pure = _safe_relative_path(rel)
        scope = _entry_scope(str(pure))
        if scope == SCOPE_MEMORY:
            target = _memory_entry_target(memory_land, str(pure))
        elif scope == SCOPE_PERSONA:
            target = _persona_entry_target(persona_land, str(pure))
        elif scope == SCOPE_STICKERS:
            target = _stickers_entry_target(stickers_land, str(pure))
        elif scope == SCOPE_RESOURCES:
            target = _resources_entry_target(resources_land, str(pure))
        elif scope == SCOPE_OUTPUT:
            target = _output_entry_target(output_land, str(pure))
        elif scope == SCOPE_SESSIONS:
            target = _session_entry_target(root, str(pure), manifests, memory_land)
        else:
            target = root.joinpath(*pure.parts)
        targets[str(pure)] = target
    return targets


def _preflight(payload: dict[str, Any], scopes: tuple[str, ...]) -> tuple[str, list[str]]:
    entries = payload.get("entries")
    if not isinstance(entries, dict) or not entries:
        raise ValueError("bundle carries no files")
    targets = {str(key): _safe_relative_path(str(key)) for key in entries}
    # 声明只有一面、条目却写着另一面：这种包要么是手工改过，要么版本对不上，整包拒。
    foreign = [key for key in targets if _entry_scope(key) not in scopes]
    if foreign:
        raise ValueError(f"bundle entry does not match its declared scopes: {foreign[0]}")
    rels = sorted(str(pure) for pure in targets.values())
    master_key = str(payload.get("master_key") or "").strip()
    if SCOPE_CONFIG not in scopes:
        # 只导入记忆或人设时一个密钥都不动，包里有没有主密钥因此与落盘无关。
        return master_key, rels
    if not master_key:
        raise ValueError("bundle carries no master key")
    overlay = entries.get(f"{SECRET_REALMS_DIR}/default.enc")
    if overlay:
        # 先证伪：钥匙打不开覆盖层就整包拒绝，避免装出一个只读空视图的部署。
        try:
            fernet_from_key(master_key).decrypt(base64.b64decode(str(overlay)))
        except InvalidToken as exc:
            raise ValueError("bundle master key cannot decrypt its secret overlay") from exc
    return master_key, rels


def _backup_targets(targets: dict[str, Path], backup_root: Path) -> list[str]:
    backed_up: list[str] = []
    for rel, source in targets.items():
        if not source.exists():
            continue
        destination = backup_root / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(source, destination)
        backed_up.append(rel)
    return backed_up


def _restore_backup(backup_root: Path, targets: dict[str, Path], backed_up: list[str]) -> None:
    for rel in backed_up:
        source = backup_root / rel
        target = targets[rel]
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            # 目录只用于人设照片面：回滚要连导入新建的照片一起清掉，不能只覆盖旧文件。
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(source, target)
        else:
            shutil.copy2(source, target)


def _preserve_local_web_binding(
    entries: dict[str, str], root: Path, *, bound_port: int = 0
) -> dict[str, Any]:
    """包里的 `web` 段不覆盖本机正在用的绑定。

    导入是「把另一台机器的配置整体搬过来」，但 `web.host` / `web.port` 是本机的运行事实、
    不是可搬运的配置内容：包里带着 18790 落到一个已经绑在 18791 的实例上，下次启动就会去
    抢另一台实例的端口（同机两套部署是常态，端口撞了就是「启动不了」）。所以 host/port 一律
    保留本机现值——优先用本进程实际绑定的端口，其次用导入前 config.json 里的值；其余键照常
    由包覆盖。本机还没有自己的绑定时（新装设备）保持包里的值。

    返回被保留的绑定（空 dict 表示没动过）；调用方把它写进导入回执，界面与日志才说得清。
    """
    rel = CONFIG_FILENAME
    encoded = entries.get(rel)
    if not encoded:
        return {}
    local_web = _section(_raw_config(root), "web")
    local_host = str(local_web.get("host") or "").strip()
    try:
        local_port = int(bound_port or 0) or int(local_web.get("port") or 0)
    except (TypeError, ValueError):
        local_port = int(bound_port or 0)
    if not local_host and not local_port:
        return {}
    try:
        bundled = json.loads(base64.b64decode(str(encoded)))
    except Exception:
        return {}
    if not isinstance(bundled, dict):
        return {}
    merged = dict(bundled)
    bundled_web = merged.get("web")
    web = dict(bundled_web) if isinstance(bundled_web, dict) else {}
    if local_host:
        web["host"] = local_host
    if local_port:
        web["port"] = local_port
    merged["web"] = web
    entries[rel] = base64.b64encode(
        json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("ascii")
    return {"host": str(web.get("host") or ""), "port": int(web.get("port") or 0)}


def _write_entries(
    entries: dict[str, str], targets: dict[str, Path], *, progress: ProgressReport | None = None
) -> None:
    total = len(targets)
    for index, (rel, target) in enumerate(targets.items(), start=1):
        blob = base64.b64decode(str(entries[rel]))
        if PurePosixPath(rel).suffix in SQLITE_SUFFIXES:
            _restore_sqlite(blob, target)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
            os.chmod(target, 0o600)
        if progress is not None:
            progress("apply", index, total)


def _persona_backup_sources(root: Path) -> dict[str, Path]:
    """人设面替换前要整份留底：note 可能被删，照片目录会删掉包外文件。"""
    land = _persona_landing_paths(root)
    sources: dict[str, Path] = {}
    note = land[PERSONA_NOTE_KEY]
    if note.is_file():
        sources[PERSONA_NOTE_KEY] = note
    photos = land[PERSONA_PHOTOS_KEY]
    if photos.is_dir():
        sources[PERSONA_PHOTOS_KEY] = photos
    return sources


def _clean_persona_face(land: dict[str, Path], entries: dict[str, str]) -> None:
    """人设面按包内集合整体替换：描述与照片都不保留包外旧值。"""
    note = land[PERSONA_NOTE_KEY]
    if PERSONA_NOTE_KEY not in entries:
        note.unlink(missing_ok=True)
    photos = land[PERSONA_PHOTOS_KEY]
    if not photos.is_dir():
        return
    # Windows 上写入 `me.png` 会覆盖已有的 `ME.PNG`，目录项仍保留原大小写；
    # 按本机路径语义比较，否则刚写进去的照片会被当成"包外旧图"删掉。
    keep = {
        os.path.normcase(rel[len(PERSONA_PHOTOS_KEY) + 1:])
        for rel in entries
        if rel.startswith(f"{PERSONA_PHOTOS_KEY}/")
    }
    for child in photos.iterdir():
        if not child.is_file():
            continue
        if child.suffix.lower() not in PERSONA_PHOTO_SUFFIXES:
            continue
        if os.path.normcase(child.name) not in keep:
            child.unlink(missing_ok=True)


def _stickers_backup_sources(root: Path) -> dict[str, Path]:
    """表情包面替换前给操作员数据留底：预置包原地保留，不需要备份。"""
    base = _stickers_landing_paths(root)[STICKERS_DIR_ROOT]
    if not base.is_dir():
        return {}
    sources: dict[str, Path] = {}
    for child in base.iterdir():
        if child.is_dir() and not child.is_symlink() and is_builtin_pack(child.name):
            continue
        sources[f"{STICKERS_DIR_ROOT}/{child.name}"] = child
    return sources


def _apply_sticker_scope(root: Path) -> None:
    """清掉操作员包再写入包内容：表情包面按包内集合整体替换。

    预置包随仓库分发，不属于导入范围：原地保留，包内同名条目在导入前已被摘掉。
    """
    base = _stickers_landing_paths(root)[STICKERS_DIR_ROOT]
    if not base.is_dir():
        return
    for child in base.iterdir():
        if child.is_dir() and not child.is_symlink() and is_builtin_pack(child.name):
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
            continue
        try:
            child.unlink()
        except OSError:
            continue


def _resource_dir_prefixes(rels: Sequence[str]) -> list[str]:
    return sorted(
        {
            "/".join(PurePosixPath(rel).parts[:3])
            for rel in rels
            if _entry_scope(rel) == SCOPE_RESOURCES
        }
    )


def _resources_backup_sources(root: Path, rels: Sequence[str]) -> dict[str, Path]:
    """资源面按勾选的资源目录逐个替换：只给包里出现的资源目录留底，其余不动。"""
    land = _resources_landing_paths(root)
    sources: dict[str, Path] = {}
    for prefix in _resource_dir_prefixes(rels):
        parts = PurePosixPath(prefix).parts
        directory = land[f"{parts[0]}/{parts[1]}"] / parts[2]
        if directory.is_dir():
            sources[prefix] = directory
    return sources


def _apply_resources_scope(root: Path, rels: Sequence[str]) -> None:
    """清掉包里出现的资源目录再写入：目录级替换，包外资源一概不碰。"""
    land = _resources_landing_paths(root)
    for prefix in _resource_dir_prefixes(rels):
        parts = PurePosixPath(prefix).parts
        directory = land[f"{parts[0]}/{parts[1]}"] / parts[2]
        if directory.is_dir() and not directory.is_symlink():
            shutil.rmtree(directory, ignore_errors=True)


def _output_backup_sources(root: Path) -> dict[str, Path]:
    """产出面整面替换：整棵 output 目录先留底。"""
    base = _output_landing_paths(root)[OUTPUT_DIR_ROOT]
    if not base.is_dir():
        return {}
    return {OUTPUT_DIR_ROOT: base}


def _apply_output_scope(root: Path) -> None:
    """清掉 output 目录内容再写入包内容：产出面按包内集合整体替换。"""
    base = _output_landing_paths(root)[OUTPUT_DIR_ROOT]
    if not base.is_dir():
        return
    for child in base.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
            continue
        try:
            child.unlink()
        except OSError:
            continue


def preview_bundle(
    workspace: Path | None = None,
    *,
    archive_path: Path | str,
    password: str,
) -> dict[str, Any]:
    """只解密、不落盘：给操作员看包里有什么，并为资源面列出可勾选的技能/工具。"""
    envelope = _read_envelope(Path(archive_path))
    payload = _decrypt_payload(envelope, _validate_password(password))
    bundle_scopes = _envelope_scopes(envelope)
    _preflight(payload, bundle_scopes)
    entries = payload["entries"]
    inventory: dict[str, dict[str, dict[str, int]]] = {
        "skills": {},
        "tools": {},
    }
    for rel in entries:
        if _entry_scope(rel) != SCOPE_RESOURCES:
            continue
        parts = PurePosixPath(rel).parts
        if len(parts) < 4 or parts[1] not in RESOURCE_KINDS:
            continue
        bucket = inventory[parts[1]].setdefault(parts[2], {"files": 0, "bytes": 0})
        bucket["files"] += 1
        # base64 文本长度反推原始字节（约 3/4），预览不值得为此解码整包。
        bucket["bytes"] += len(str(entries[rel])) * 3 // 4
    selection = envelope.get("resource_selection")
    session_inventory: dict[str, dict[str, int]] = {}
    for rel in entries:
        if _entry_scope(rel) != SCOPE_SESSIONS:
            continue
        parts = PurePosixPath(rel).parts
        if len(parts) < 2:
            continue
        bucket = session_inventory.setdefault(parts[1], {"files": 0, "bytes": 0})
        bucket["files"] += 1
        bucket["bytes"] += len(str(entries[rel])) * 3 // 4
    return {
        "scopes": list(bundle_scopes),
        "entry_count": len(entries),
        "policy_entry_count": 1 if GOVERNANCE_POLICY_KEY in entries else 0,
        "config_entry_count": _count_by_scope(entries, SCOPE_CONFIG),
        "memory_entry_count": _count_by_scope(entries, SCOPE_MEMORY),
        "persona_entry_count": _count_by_scope(entries, SCOPE_PERSONA),
        "sticker_entry_count": _count_by_scope(entries, SCOPE_STICKERS),
        "resource_entry_count": _count_by_scope(entries, SCOPE_RESOURCES),
        "output_entry_count": _count_by_scope(entries, SCOPE_OUTPUT),
        "session_entry_count": _count_by_scope(entries, SCOPE_SESSIONS),
        "sessions": [
            {"stem": stem, "files": info["files"], "bytes": info["bytes"]}
            for stem, info in sorted(session_inventory.items())
        ],
        "resources": {
            kind: [
                {"id": res_id, "files": info["files"], "bytes": info["bytes"]}
                for res_id, info in sorted(inventory[kind].items())
            ]
            for kind in RESOURCE_KINDS
        },
        "resource_selection": (
            _clean_resource_selection(selection) if isinstance(selection, dict) else {kind: [] for kind in RESOURCE_KINDS}
        ),
        "created_at": str(payload.get("created_at") or ""),
        "workspace_label": str(payload.get("workspace_label") or ""),
        "source_app_version": str(envelope.get("app_version") or ""),
    }


def import_bundle(
    workspace: Path | None = None,
    *,
    archive_path: Path | str,
    password: str,
    current_password: str = "",
    scopes: Sequence[str] | None = None,
    progress: ProgressReport | None = None,
    cancel_check: Callable[[], None] | None = None,
    resource_selection: dict[str, Any] | None = None,
    bound_port: int = 0,
) -> dict[str, Any]:
    base_report = progress or _noop_progress
    check = cancel_check or _noop_cancel
    check()

    def report(phase: str, done: int, total: int) -> None:
        check()
        base_report(phase, done, total)

    clean_scopes = _validate_scopes(scopes if scopes is not None else (SCOPE_CONFIG,))
    root = (workspace or Path.cwd()).resolve()
    # 策略落点按目标机**导入前**自己的配置解析：包里的配置写进来之后再解析，一个带着
    # 外部绝对路径的配置就会把合并写到别人的库上。
    governance_target_path = _governance_store_path(root)
    security = get_bootstrap_security_service(root)
    # 本机已经有解锁口令时，导入先用它证身份，再用它重裹包里的新主密钥：
    # 「导入不改项目口令」是合同，而不是操作员要自己记住的副作用。
    # 没有口令（新装设备）才沿用包口令——那时包口令就是这台机器的第一个口令。
    # 只带记忆或人设同样过这道证明：往这台机写知识/人设必须由知道本机口令的人发起。
    kept_password = ""
    if security.has_installed_envelope():
        clean_current = str(current_password or "")
        if not clean_current:
            raise ValueError("bundle_current_password_required")
        if not security.unwrap_with_password(clean_current):
            raise ValueError("bundle_current_password_invalid")
        kept_password = clean_current
    envelope = _read_envelope(Path(archive_path))
    payload = _decrypt_payload(envelope, _validate_password(password), progress=report)
    bundle_scopes = _envelope_scopes(envelope)
    missing = [scope for scope in clean_scopes if scope not in bundle_scopes]
    if missing:
        # 勾了包里不存在的一面：宁可报错，也不能装出一个操作员以为"记忆已经带上"的空状态。
        raise ValueError(f"bundle_scope_not_in_package:{missing[0]}")
    master_key, declared_rels = _preflight(payload, bundle_scopes)
    all_entries = payload["entries"]
    applied_rels = [rel for rel in declared_rels if _entry_scope(rel) in clean_scopes]
    # 预置包不属于表情包面：旧版本导出的同名条目整段摘掉，落盘阶段保留目标机自己
    # 的那一份，让升级维护的预置内容不被旧包覆盖。
    builtin_skipped: list[str] = []
    if SCOPE_STICKERS in clean_scopes:
        kept: list[str] = []
        for rel in applied_rels:
            parts = PurePosixPath(rel).parts
            if _entry_scope(rel) == SCOPE_STICKERS and is_builtin_pack(parts[1]):
                if parts[1] not in builtin_skipped:
                    builtin_skipped.append(parts[1])
                continue
            kept.append(rel)
        applied_rels = kept
    # 只剩预置条目的包：整面不动，否则会清掉目标机的自建包却写不进任何东西。
    sticker_apply = SCOPE_STICKERS in clean_scopes and any(
        _entry_scope(rel) == SCOPE_STICKERS for rel in applied_rels
    )
    # 资源面：先按预览勾选过滤，再跳过目标机已有的同名项（保持本机版本，绝不覆盖）。
    resource_imported: list[str] = []
    resource_skipped_existing: list[str] = []
    if SCOPE_RESOURCES in clean_scopes:
        wanted: dict[str, list[str]] | None = None
        if resource_selection is not None:
            wanted = _clean_resource_selection(resource_selection)
            if not wanted["skills"] and not wanted["tools"]:
                raise ValueError("bundle_resources_empty")
        groups: dict[str, list[str]] = {}
        others: list[str] = []
        for rel in applied_rels:
            if _entry_scope(rel) != SCOPE_RESOURCES:
                others.append(rel)
                continue
            parts = PurePosixPath(rel).parts
            groups.setdefault(f"{parts[1]}/{parts[2]}", []).append(rel)
        land = _resources_landing_paths(root)
        kept_rels = list(others)
        for key in sorted(groups):
            kind, res_id = key.split("/", 1)
            if wanted is not None and res_id not in wanted.get(kind, []):
                continue
            directory = land[f"{RESOURCES_DIR_ROOT}/{kind}"] / res_id
            if directory.exists():
                resource_skipped_existing.append(key)
                continue
            kept_rels.extend(groups[key])
            resource_imported.append(key)
        applied_rels = kept_rels
    # 旧包里的治理库与资源状态不再落盘：它们是目标机自己的派生状态。
    config_skipped = [rel for rel in applied_rels if _is_retired_config_entry(rel)]
    session_special_rels = [rel for rel in applied_rels if _is_session_special(rel)]
    session_manifests = _read_session_manifests(all_entries, session_special_rels)
    if SCOPE_SESSIONS in clean_scopes and int(envelope["version"]) >= SESSIONS_BUNDLE_VERSION:
        # 缺少开关时按默认权限恢复，可能使隔离的会话重新取得全局访问权。
        session_stems = {
            PurePosixPath(rel).parts[1] for rel in applied_rels
            if rel.startswith(f"{SESSION_ROOT}/")
        }
        if any("memory_sync_mode" not in session_manifests.get(stem, {}) for stem in session_stems):
            raise ValueError("config bundle missing session memory mode")
    modes = _import_memory_modes(all_entries, applied_rels, session_manifests)
    sync_path = _memory_sync_path(root)
    shared = set(payload.get("shared_memory_entries", ())) if SCOPE_MEMORY in clean_scopes else set()
    file_rels = [
        rel
        for rel in applied_rels
        if not _is_retired_config_entry(rel)
        and rel not in (GOVERNANCE_POLICY_KEY, MEMORY_SYNC_KEY)
        and rel not in shared
        and not _is_session_special(rel)
    ]
    entries = {rel: all_entries[rel] for rel in file_rels}
    # 端口/host 是本机运行事实：导入不改已经在跑的那个绑定（否则下次启动去抢另一台的端口）。
    web_binding_kept: dict[str, Any] = {}
    if SCOPE_CONFIG in clean_scopes:
        web_binding_kept = _preserve_local_web_binding(entries, root, bound_port=bound_port)
    persona_land = _persona_landing_paths(root)
    targets = _entry_targets(root, file_rels, session_manifests=session_manifests)
    resources_apply = SCOPE_RESOURCES in clean_scopes
    output_apply = SCOPE_OUTPUT in clean_scopes

    backup_root = root / IMPORT_BACKUP_DIR / _stamp()
    backup_root.mkdir(parents=True, exist_ok=True)
    # 人设、表情包、资源与产出按集合替换：旧目录先整份留底；
    # 其余面仍只备份会被覆盖的文件。
    backup_sources = {
        rel: source
        for rel, source in targets.items()
        if _entry_scope(rel) not in {SCOPE_PERSONA, SCOPE_STICKERS, SCOPE_RESOURCES, SCOPE_OUTPUT}
    }
    if modes:
        backup_sources[MEMORY_SYNC_KEY] = sync_path
    if SCOPE_PERSONA in clean_scopes:
        backup_sources.update(_persona_backup_sources(root))
    if sticker_apply:
        backup_sources.update(_stickers_backup_sources(root))
    if resources_apply:
        backup_sources.update(_resources_backup_sources(root, applied_rels))
    if output_apply:
        backup_sources.update(_output_backup_sources(root))
    report("backup", 0, len(backup_sources))
    backed_up = _backup_targets(backup_sources, backup_root)
    # 备份之后、动目标文件之前是最后一个安全取消点：过此点写入必须跑完，失败才走回滚。
    check()
    status: dict[str, Any] | None = None
    try:
        if sticker_apply:
            _apply_sticker_scope(root)
        if resources_apply:
            _apply_resources_scope(root, applied_rels)
        if output_apply:
            _apply_output_scope(root)
        _write_entries(entries, targets, progress=base_report)
        if modes:
            memory_sync_settings.restore_session_modes(sync_path, modes)
        if SCOPE_PERSONA in clean_scopes:
            _clean_persona_face(persona_land, entries)
        if SCOPE_CONFIG in clean_scopes:
            status = security.install_master_key(
                master_key=master_key,
                password=kept_password or str(password),
            )
    except Exception:
        _restore_backup(backup_root, backup_sources, backed_up)
        # 新建的私有库和权限文件没有旧副本，回滚时一并移除。
        for rel in backup_sources.keys() - set(backed_up):
            if _entry_scope(rel) == SCOPE_MEMORY or (
                _entry_scope(rel) == SCOPE_SESSIONS and PurePosixPath(rel).parts[2] == "domain"
            ):
                backup_sources[rel].unlink(missing_ok=True)
        raise
    if MEMORY_SYNC_KEY in applied_rels:
        targets[MEMORY_SYNC_KEY] = sync_path
    # 策略是往活治理库里合并，不是覆盖文件：文件已经落盘，合并失败只记账不回滚整包。
    policy_result: dict[str, Any] = {}
    if GOVERNANCE_POLICY_KEY in applied_rels:
        try:
            policy_result = _apply_governance_policy(
                governance_target_path, all_entries[GOVERNANCE_POLICY_KEY]
            )
        except Exception as exc:  # noqa: BLE001
            policy_result = {"policy_error": f"{type(exc).__name__}: {exc}"}
    session_result: dict[str, Any] = {}
    if session_special_rels:
        try:
            session_result = _apply_session_specials(
                root, all_entries, session_special_rels, session_manifests
            )
        except Exception as exc:  # noqa: BLE001
            session_result = {"sessions_error": f"{type(exc).__name__}: {exc}"}
    session_migrations: list[str] = []
    if SCOPE_SESSIONS in clean_scopes:
        try:
            session_migrations = _record_session_migrations(root, applied_rels, session_manifests)
        except Exception as exc:  # noqa: BLE001
            session_result["session_migrations_error"] = f"{type(exc).__name__}: {exc}"
    base_report("done", len(targets), len(targets))
    return {
        "entries": sorted(targets),
        "entry_count": len(targets),
        "scopes": list(clean_scopes),
        "config_entry_count": _count_by_scope(targets, SCOPE_CONFIG),
        "memory_entry_count": _count_by_scope(targets, SCOPE_MEMORY),
        "persona_entry_count": _count_by_scope(targets, SCOPE_PERSONA),
        "sticker_entry_count": _count_by_scope(targets, SCOPE_STICKERS),
        "resource_entry_count": _count_by_scope(targets, SCOPE_RESOURCES),
        "output_entry_count": _count_by_scope(targets, SCOPE_OUTPUT),
        "sticker_scope_applied": sticker_apply,
        "sticker_builtin_skipped": sorted(builtin_skipped),
        "resource_imported": sorted(resource_imported),
        "resource_skipped_existing": sorted(resource_skipped_existing),
        "backup_dir": str(backup_root),
        "created_at": str(payload.get("created_at") or ""),
        "workspace_label": str(payload.get("workspace_label") or ""),
        "source_app_version": str(envelope.get("app_version") or ""),
        "local_app_version": __version__,
        "key_source": str(envelope.get("key_source") or ""),
        # 没带配置面的包碰不到钥匙，"解锁口令保持不变"对它同样成立，界面照这句念。
        "password_kept": bool(kept_password) or SCOPE_CONFIG not in clean_scopes,
        # 空 dict = 包里的 web 段原样落地（新装设备没有本机绑定可保留）。
        "web_binding_kept": web_binding_kept,
        "status": status,
        "config_skipped": sorted(config_skipped),
        "session_migrations": session_migrations,
        **policy_result,
        **session_result,
    }


__all__ = [
    "BUNDLE_EXTENSION",
    "BUNDLE_KIND",
    "BUNDLE_SCOPES",
    "IMPORT_BACKUP_DIR",
    "KEY_SOURCE_BUNDLE_PASSWORD",
    "KEY_SOURCE_PROJECT_PASSWORD",
    "SCOPE_CONFIG",
    "SCOPE_MEMORY",
    "SCOPE_PERSONA",
    "SCOPE_STICKERS",
    "bundle_paths",
    "export_bundle",
    "import_bundle",
]
