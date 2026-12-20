"""Session management for conversation history."""

import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from g3ku.utils.helpers import ensure_dir, safe_filename

# Tail window read by `list_sessions` to pick up an incrementally appended
# metadata row without parsing the whole transcript file.
_METADATA_TAIL_WINDOW_BYTES = 512 * 1024


class _TrackingList(list):
    """List that records edits requiring a full-file rewrite.

    Plain appends and extends are append-compatible with the JSONL store.
    Any structural edit (insert, pop, replace, delete, clear, reorder) makes
    the next save rewrite the whole file so the on-disk history stays exact.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.structural_edit = False

    def _mark_edit(self) -> None:
        self.structural_edit = True

    def append(self, item: Any) -> None:
        super().append(item)

    def extend(self, items: Any) -> None:
        super().extend(items)

    def insert(self, index: int, item: Any) -> None:
        self._mark_edit()
        return super().insert(index, item)

    def pop(self, index: int = -1) -> Any:
        self._mark_edit()
        return super().pop(index)

    def remove(self, value: Any) -> None:
        self._mark_edit()
        return super().remove(value)

    def __setitem__(self, key: Any, value: Any) -> None:
        self._mark_edit()
        return super().__setitem__(key, value)

    def __delitem__(self, key: Any) -> None:
        self._mark_edit()
        return super().__delitem__(key)

    def clear(self) -> None:
        self._mark_edit()
        return super().clear()

    def sort(self, *args: Any, **kwargs: Any) -> None:
        self._mark_edit()
        return super().sort(*args, **kwargs)

    def reverse(self) -> None:
        self._mark_edit()
        return super().reverse()

    def __iadd__(self, other: Any) -> "_TrackingList":
        self._mark_edit()
        result = super().__iadd__(other)
        self.structural_edit = True
        return result


@dataclass
class Session:
    """
    A conversation session.

    Stores messages in JSONL format for easy reading and persistence.

    Messages are append-only and persisted directly as transcript history.
    """

    key: str  # channel:chat_id
    messages: _TrackingList = field(default_factory=_TrackingList)
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    metadata: dict[str, Any] = field(default_factory=dict)
    last_user_turn_at: str | None = None
    commit_turn_counter: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.messages, _TrackingList):
            self.messages = _TrackingList(self.messages)

    def add_message(self, role: str, content: str, **kwargs: Any) -> None:
        """Add a message to the session."""
        msg = {
            "role": role,
            "content": content,
            "timestamp": datetime.now().isoformat(),
            **kwargs
        }
        self.messages.append(msg)
        if role == "user":
            self.last_user_turn_at = msg["timestamp"]
            self.commit_turn_counter += 1
        self.updated_at = datetime.now()

    def get_history(self, max_messages: int = 500) -> list[dict[str, Any]]:
        """Return recent transcript messages for LLM input, aligned to a user turn."""
        sliced = self.messages[-max_messages:]

        # Drop leading non-user messages to avoid orphaned tool_result blocks
        for i, m in enumerate(sliced):
            if m.get("role") == "user":
                sliced = sliced[i:]
                break

        out: list[dict[str, Any]] = []
        for m in sliced:
            entry: dict[str, Any] = {"role": m["role"], "content": m.get("content", "")}
            for k in ("tool_calls", "tool_call_id", "name"):
                if k in m:
                    entry[k] = m[k]
            out.append(entry)
        return out

    def get_history_messages(self, max_messages: int = 500):
        """Return history normalized into AgentMessage objects."""
        from g3ku.runtime.message_adapter import dicts_to_agent_messages

        return dicts_to_agent_messages(self.get_history(max_messages=max_messages))

    def clear(self) -> None:
        """Clear all messages and reset session to initial state."""
        # Replacing the whole list is a structural edit even though the new
        # list itself only ever receives appends afterwards.
        messages = _TrackingList()
        messages.structural_edit = True
        self.messages = messages
        self.last_user_turn_at = None
        self.commit_turn_counter = 0
        self.updated_at = datetime.now()


class SessionManager:
    """
    Manages conversation sessions.

    Sessions are stored as JSONL files in the sessions directory.
    """

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.sessions_dir = ensure_dir(self.workspace / "sessions")
        self._cache: dict[str, Session] = {}
        self._file_states: dict[str, dict[str, Any]] = {}
        # 目录构建等工作线程也会走 get_or_create：加载路径按 key 加锁，避免同一
        # 会话被并发加载成两个分叉对象（一个丢更新）。锁按 key 分开而不是一把全局锁，
        # 否则 4 个 worker 的不同会话仍会串行（8 并发握手实测严格线性）。
        self._load_locks: dict[str, threading.Lock] = {}
        self._load_locks_guard = threading.Lock()

    def _get_session_path(self, key: str) -> Path:
        """Get the file path for a session."""
        safe_key = safe_filename(key.replace(":", "_"))
        return self.sessions_dir / f"{safe_key}.jsonl"

    def get_path(self, key: str) -> Path:
        """Get the persistent path for a session."""
        return self._get_session_path(key)

    def has_transcript(self, key: str) -> bool:
        """Whether this session key ever persisted a transcript row.

        注册表条目与转录文件是两个轴：桥一注册就有线上条目（`get_or_create` 不落盘），
        所以「有身份」不等于「有历史」。渠道会话的清除语义只删历史、留身份，退役后的
        行在目录里就看就是这个读数为假。
        """
        return self._get_session_path(key).exists()

    def get_or_create(self, key: str) -> Session:
        """
        Get an existing session or create a new one.

        Args:
            key: Session key (usually channel:chat_id).

        Returns:
            The session.
        """
        if key in self._cache:
            return self._cache[key]

        with self._load_lock_for(key):
            # double-check：另一线程可能刚加载完同一会话。
            if key in self._cache:
                return self._cache[key]
            session = self._load(key)
            if session is None:
                session = Session(key=key)
            self._cache[key] = session
            return session

    def _load_lock_for(self, key: str) -> threading.Lock:
        """按会话 key 取锁；不同 key 的加载互不阻塞。"""
        normalized = str(key or "")
        with self._load_locks_guard:
            lock = self._load_locks.get(normalized)
            if lock is None:
                lock = threading.Lock()
                self._load_locks[normalized] = lock
            return lock

    def _load(self, key: str) -> Session | None:
        """Load a session from disk."""
        path = self._get_session_path(key)
        if not path.exists():
            return None

        try:
            messages = _TrackingList()
            metadata = {}
            created_at = None
            last_user_turn_at: str | None = None
            commit_turn_counter = 0

            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue

                    data = json.loads(line)

                    if data.get("_type") == "metadata":
                        metadata = data.get("metadata", {})
                        created_at = datetime.fromisoformat(data["created_at"]) if data.get("created_at") else None
                        last_user_turn_at = data.get("last_user_turn_at")
                        commit_turn_counter = int(data.get("commit_turn_counter", 0) or 0)
                    else:
                        messages.append(data)

            session = Session(
                key=key,
                messages=messages,
                created_at=created_at or datetime.now(),
                metadata=metadata,
                last_user_turn_at=last_user_turn_at,
                commit_turn_counter=commit_turn_counter,
            )
            path_size = path.stat().st_size if path.exists() else 0
            self._file_states[key] = {
                "record_count": len(session.messages),
                "size": path_size,
            }
            return session
        except Exception as e:
            logger.warning("Failed to load session {}: {}", key, e)
            return None

    def _metadata_line(self, session: Session) -> dict[str, Any]:
        return {
            "_type": "metadata",
            "key": session.key,
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "metadata": session.metadata,
            "last_user_turn_at": session.last_user_turn_at,
            "commit_turn_counter": session.commit_turn_counter,
        }

    def _append_save(
        self,
        path: Path,
        session: Session,
        *,
        start_index: int,
    ) -> None:
        with open(path, "a", encoding="utf-8") as f:
            for msg in session.messages[start_index:]:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
            f.write(json.dumps(self._metadata_line(session), ensure_ascii=False) + "\n")

    def save(self, session: Session) -> None:
        """Save a session to disk."""
        path = self._get_session_path(session.key)
        tracked = self._file_states.get(session.key)
        messages = session.messages
        appendable = (
            tracked is not None
            and path.exists()
            and isinstance(messages, _TrackingList)
            and not messages.structural_edit
            and len(messages) >= int(tracked.get("record_count") or 0)
            and path.stat().st_size == int(tracked.get("size") or -1)
        )
        if appendable:
            self._append_save(path, session, start_index=int(tracked.get("record_count") or 0))
            self._file_states[session.key] = {
                "record_count": len(messages),
                "size": path.stat().st_size,
            }
            self._cache[session.key] = session
            return

        # 全量重写走原子替换：先写同目录临时文件再 os.replace，进程崩溃/
        # 断电不会留下截断的会话历史。临时文件必须与目标同目录，保证
        # replace 在同一文件系统上；无跟踪状态的实例（如管理台 standalone
        # 回退）每次保存都走该路径，原子替换同时消除多实例交错写风险。
        temp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex[:12]}.tmp")
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                f.write(json.dumps(self._metadata_line(session), ensure_ascii=False) + "\n")
                for msg in session.messages:
                    f.write(json.dumps(msg, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, path)
        except BaseException:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        if isinstance(messages, _TrackingList):
            messages.structural_edit = False
        self._file_states[session.key] = {
            "record_count": len(messages),
            "size": path.stat().st_size,
        }
        self._cache[session.key] = session

    def invalidate(self, key: str) -> None:
        """Remove a session from the in-memory cache."""
        self._cache.pop(key, None)
        self._file_states.pop(key, None)

    def delete(self, key: str) -> bool:
        """Delete a session from disk and cache."""
        path = self._get_session_path(key)
        self.invalidate(key)
        self._file_states.pop(key, None)
        if not path.exists():
            return False
        path.unlink()
        return True

    @staticmethod
    def _metadata_entry(line: str, path: Path) -> dict[str, Any] | None:
        """Parse one JSONL line into a listing entry when it is a metadata row."""
        text = (line or "").strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except Exception:
            return None
        if not isinstance(data, dict) or data.get("_type") != "metadata":
            return None
        metadata = data.get("metadata")
        title = str(metadata.get("title") or "").strip() if isinstance(metadata, dict) else ""
        return {
            "key": data.get("key") or path.stem.replace("_", ":", 1),
            "title": title,
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "path": str(path),
        }

    def _session_list_entry(self, path: Path) -> dict[str, Any] | None:
        """Build the session listing entry without reading the whole transcript.

        Incremental saves append a fresh metadata row, so the last metadata row
        is authoritative for `updated_at` / `commit_turn_counter`, while the
        first row still provides the original `created_at`. Only the head and a
        bounded tail window are read.
        """
        with open(path, "rb") as f:
            head = f.readline(_METADATA_TAIL_WINDOW_BYTES).decode("utf-8", errors="ignore")
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - _METADATA_TAIL_WINDOW_BYTES))
            tail = f.read().decode("utf-8", errors="ignore")
        head_entry = self._metadata_entry(head, path)
        tail_lines = [item for item in tail.split("\n") if item.strip()]
        tail_entry = self._metadata_entry(tail_lines[-1] if tail_lines else "", path)
        if tail_entry and head_entry:
            tail_entry["created_at"] = tail_entry.get("created_at") or head_entry.get("created_at")
            tail_entry["title"] = tail_entry.get("title") or head_entry.get("title")
        return tail_entry or head_entry

    def list_sessions(self) -> list[dict[str, Any]]:
        """
        List all sessions.

        Returns:
            List of session info dicts.
        """
        entries: list[dict[str, Any]] = []

        for path in self.sessions_dir.glob("*.jsonl"):
            try:
                entry = self._session_list_entry(path)
            except Exception:
                entry = None
            if entry:
                entries.append(entry)

        # 导入来的转录可能没有 updated_at：两个 None 撞在一起会让整份会话列表抛错。
        return sorted(entries, key=lambda x: str(x.get("updated_at") or ""), reverse=True)

    def keys_with_pending_user_rows(self) -> list[str]:
        """有界尾窗粗筛：返回转录尾部留着 pending 用户行的会话键。

        pending 用户行就是排队队列的 durable 记录（见
        `RuntimeAgentSession._rehydrate_queued_follow_ups`）。启动时把每个会话都构造出来
        问一遍"你有没有排队消息"太贵（本仓库实测 51 个会话 / 73MB，构造还要各读自己的
        continuity sidecar），所以沿用 `_session_list_entry` 那套"只读头一行 + 有界尾窗"。

        这是粗筛：误报的代价只是多构造一个会话（队列为空时派发直接返回），漏报只可能
        发生在 pending 行正好落在尾窗里被截断的那一行上，该会话下次被打开时仍会接回。"""
        return self.keys_with_user_rows_in_states("pending")

    def keys_with_pending_or_interrupted_user_rows(self) -> list[str]:
        """启动恢复用粗筛：尾部同时接受 pending 与 interrupted 用户行。"""
        return self.keys_with_user_rows_in_states("pending", "interrupted")

    def keys_with_user_rows_in_states(self, *states: str) -> list[str]:
        normalized_states = {
            str(state or "").strip().lower()
            for state in states
            if str(state or "").strip()
        }
        if not normalized_states:
            return []
        keys: list[str] = []
        for path in sorted(self.sessions_dir.glob("*.jsonl")):
            try:
                with open(path, "rb") as handle:
                    head = handle.readline(_METADATA_TAIL_WINDOW_BYTES).decode("utf-8", errors="ignore")
                    handle.seek(0, os.SEEK_END)
                    size = handle.tell()
                    handle.seek(max(0, size - _METADATA_TAIL_WINDOW_BYTES))
                    tail = handle.read().decode("utf-8", errors="ignore")
            except Exception:
                continue
            key = str((self._metadata_entry(head, path) or {}).get("key") or "").strip()
            if not key or key in keys:
                continue
            if not self._tail_has_user_row_in_states(tail, normalized_states):
                continue
            keys.append(key)
        return keys

    @staticmethod
    def _tail_has_user_row_in_states(tail: str, states: set[str]) -> bool:
        for line in tail.split("\n")[1:]:
            text = line.strip()
            if not text or not any(f'"{state}"' in text for state in states):
                continue
            try:
                data = json.loads(text)
            except Exception:
                continue
            if not isinstance(data, dict) or data.get("role") != "user":
                continue
            metadata = data.get("metadata") or {}
            if not isinstance(metadata, dict):
                continue
            if str(metadata.get("_transcript_state") or "").strip().lower() in states:
                return True
        return False

