"""会话迁移台账与一次性提示。

配置包把会话从别的项目搬过来时，历史正文里的绝对路径与 URL 是原样搬运的：导入只
重新推导文件落点，不改写内容。这里在导入那一刻给每个会话留一条台账，由前门通知
车道在下一跳投一次「本会话已迁移」提示，把新地址交给模型自查。

台账是数据根下的独立目录，不进任何一面的导出范围；销账写在同一个文件里，所以
压缩跳重置通知游标也不会把同一条提示重投一遍。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from g3ku.deployment.data_root import data_root, resolve_data_root_for
from g3ku.utils.helpers import safe_filename

SESSION_MIGRATION_DIR = "session-migrations"

_FACE_LABELS = {
    "transcript": "会话转录",
    "registry": "渠道身份",
    "domain": "记忆域",
    "members": "群成员映射",
    "uploads": "附件",
    "workspace": "会话工作目录",
    "node_messages": "节点投递记录",
    "continuity": "续跑基线",
}


def session_migration_stem(session_key: Any) -> str:
    """台账文件名与配置包会话条目的 stem 同一个口径，避免两边各算各的。"""
    return safe_filename(str(session_key or "").replace(":", "_"))


def marker_path(session_key: Any, *, root: Path | None = None) -> Path:
    base = resolve_data_root_for(root) if root is not None else data_root()
    return base / SESSION_MIGRATION_DIR / f"{session_migration_stem(session_key)}.json"


def _read(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp_path, path)


def record_migration(
    root: Path,
    session_key: Any,
    *,
    source_data_root: str = "",
    faces: Any = (),
    domain_dir: str = "",
    imported_at: str = "",
) -> Path:
    """导入侧写台账；同会话重复导入按新一次覆盖，重新武装提示。"""
    key = str(session_key or "").strip()
    payload = {
        "session_key": key,
        "source_data_root": str(source_data_root or "").strip(),
        "faces": sorted({str(item or "").strip() for item in list(faces or []) if str(item or "").strip()}),
        "domain_dir": str(domain_dir or "").strip(),
        "imported_at": str(imported_at or "").strip() or datetime.now().isoformat(),
        "delivered_at": "",
    }
    path = marker_path(key, root=root)
    _write(path, payload)
    return path


def pending_migration(session_key: Any) -> dict[str, Any] | None:
    """运行时读：未销账的台账；已投过或读不动都当没有。"""
    key = str(session_key or "").strip()
    if not key:
        return None
    path = marker_path(key)
    if not path.is_file():
        return None
    payload = _read(path)
    if not payload or str(payload.get("delivered_at") or "").strip():
        return None
    if str(payload.get("session_key") or "").strip() != key:
        return None
    return payload


def mark_delivered(session_key: Any, *, delivered_at: str = "") -> bool:
    """通知行真投出去之后才销账：只构建没装配上的那一跳，下一跳重投同一条。"""
    key = str(session_key or "").strip()
    path = marker_path(key)
    payload = _read(path) if key and path.is_file() else None
    if not payload:
        return False
    payload["delivered_at"] = str(delivered_at or "").strip() or datetime.now().isoformat()
    _write(path, payload)
    return True


def _face_summary(faces: Any) -> str:
    names = [
        _FACE_LABELS.get(str(item or "").strip(), str(item or "").strip())
        for item in list(faces or [])
        if str(item or "").strip()
    ]
    return "、".join(names)


def render_notice(session_key: Any, marker: dict[str, Any]) -> str:
    """按**此刻**的推导渲染新地址：数据根之后再搬，提示也不会说错。"""
    from g3ku.runtime.frontdoor.session_temp_dir import ceo_session_temp_dir
    from g3ku.runtime.frontdoor.session_workspace import ceo_session_workspace_dir
    from g3ku.runtime.web_ceo_sessions import upload_dir_for_session
    from g3ku.sandbox.policy import TIER_JAILED, session_policy

    key = str(session_key or "").strip()
    imported_at = str(marker.get("imported_at") or "").strip()
    source_root = str(marker.get("source_data_root") or "").strip()
    faces = _face_summary(marker.get("faces"))
    domain_dir = str(marker.get("domain_dir") or "").strip()

    lines = [
        f"本会话的历史是从另一个项目导入的（导入时间 {imported_at or '未记录'}）。"
        "历史正文里的绝对路径与 URL 是原样搬运的，没有做任何改写。",
        "- 引用历史里的文件、附件或产物之前，先确认它在当前项目里真的存在；"
        "找不到就按下面的新地址重新定位或重新生成，不要假装读到过。",
        "- 历史里的附件注记（`local path: …`）与 `attachments[].path` 仍指向旧项目；"
        "本次随包搬来的附件在下面的上传目录里。",
    ]
    if faces:
        lines.append(f"- 本次随包搬来的内容：{faces}。")
    if "continuity" in {str(item or "").strip() for item in list(marker.get("faces") or [])}:
        lines.append(
            "- 续跑基线里外置成 `artifact:` 的工具结果属于源机产物，没有随包搬来；"
            "需要时按新地址重新取或重新生成。"
        )
    lines.append(
        f"- 旧项目数据根：{source_root}" if source_root else "- 旧项目数据根：未记录（包由旧版本导出）。"
    )
    lines.append("本项目当前地址：")
    lines.append(f"- 数据根：{data_root()}")
    lines.append(f"- 会话工作目录：{ceo_session_workspace_dir(key)}")
    lines.append(f"- 会话临时目录：{ceo_session_temp_dir(key)}")
    lines.append(f"- 附件上传目录：{upload_dir_for_session(key, create=False)}")
    lines.append("- 交付默认落点：`{data}/output/`（以合同里的 `path_anchor_rule` 为准）。")
    if domain_dir:
        lines.append(f"- 记忆域（导入时落点）：{domain_dir}")
    lines.append("路径请优先写锚 token（`{workspace}` / `{data}` / `{temp}`），不要把旧项目的字面绝对路径当成现状。")
    if str(getattr(session_policy(key), "tier", "") or "").strip() == TIER_JAILED:
        lines.append(
            "当前是沙盒模式：沙箱内只认 `/workspace`、`/shared`、`/tmp`；"
            "历史里的宿主绝对路径（例如 `C:\\…`）在里面不可达，数据根在沙箱内也不可达。"
        )
    else:
        lines.append("当前是宿主执行面：历史里的宿主绝对路径若指向旧项目会读不到，按上面的新地址重新定位。")
    return "\n".join(lines)


__all__ = [
    "SESSION_MIGRATION_DIR",
    "marker_path",
    "mark_delivered",
    "pending_migration",
    "record_migration",
    "render_notice",
    "session_migration_stem",
]
