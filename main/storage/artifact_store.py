from __future__ import annotations

import codecs
import errno
import gzip
import hashlib
import json
import time
from pathlib import Path
from uuid import uuid4

from main.ids import new_artifact_id
from main.models import TaskArtifactRecord
from main.protocol import now_iso
from main.storage.disk_guard import classify_write_error, disk_policies
from main.storage.fs_utils import remove_tree

# 改名盖过目标时唯一的瞬时失败形态是"目标正被一个没带 FILE_SHARE_DELETE 的句柄读着"
# （CPython 的 open() 就不带，跨进程同样挡）或只读属性；两者都是争用，不是节点坏了。
# 2026-10-16 实盘：node_input 单例每回合覆盖写同一文件，一份 1 MB 正文整份读走约
# 8-11 ms，改名落在这扇窗口里就返回 WinError 5，把已成功返回的模型回合作废成 error-pause。
_REPLACE_CONTENTION_WINERRORS = frozenset({5, 32})
_REPLACE_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EBUSY})
_REPLACE_ATTEMPTS = 4
_REPLACE_RETRY_SECONDS = 0.025
# 流式登记的单趟读块：内存占用与文件大小无关，只与这个块大小有关。
_FILE_STREAM_CHUNK_BYTES = 1024 * 1024


def _is_replace_contention(exc: BaseException) -> bool:
    winerror = getattr(exc, 'winerror', None)
    if winerror is not None:
        return int(winerror) in _REPLACE_CONTENTION_WINERRORS
    return getattr(exc, 'errno', None) in _REPLACE_CONTENTION_ERRNOS


def _replace_atomically(source: Path, target: Path) -> None:
    """原子替换，只对争用形态的错误重试；其余（含 ENOSPC 分类）原样上抛。

    重试睡在调用线程的任务锁里，最多多占 (attempts-1) * 25 ms，只在真撞读时发生。
    """
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            source.replace(target)
            return
        except OSError as exc:
            if not _is_replace_contention(exc):
                raise
            if attempt + 1 >= _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_RETRY_SECONDS)


def read_artifact_text(record: TaskArtifactRecord | None) -> str:
    """统一 artifact 读端：按 content_encoding/.gz 后缀解压；缺失或读失败返回 ''。

    rest.py / navigation.py / runtime_service.apply_patch_artifact 均须走本函数，
    否则 gzip artifact 会在读端显示为 "[二进制文件]" 或乱码。
    """
    if record is None:
        return ''
    raw_path = str(getattr(record, 'path', '') or '').strip()
    if not raw_path:
        return ''
    path = Path(raw_path)
    encoding = str(getattr(record, 'content_encoding', '') or '').strip().lower()
    if not encoding:
        encoding = 'gzip' if path.suffix == '.gz' else 'plain'
    if not path.exists() or not path.is_file():
        return ''
    try:
        if encoding == 'gzip':
            with gzip.open(path, 'rt', encoding='utf-8') as handle:
                return handle.read()
        return path.read_text(encoding='utf-8')
    except Exception:
        return ''


class TaskArtifactStore:
    def __init__(self, *, artifact_dir: Path | str, store):
        self._artifact_dir = Path(artifact_dir)
        self._artifact_dir.mkdir(parents=True, exist_ok=True)
        self._store = store
        # 存量空哈希行的哈希记忆：一行最多读一次正文，之后判等只比哈希
        self._artifact_hash_by_id: dict[str, str] = {}
        self._content_index: dict[tuple[str, str], TaskArtifactRecord] = {}
        # 退场时删不掉的旧文件（读端还开着）：下一次写再试，不留永久垃圾。
        self._pending_unlink: set[Path] = set()

    def _write_artifact_content(self, *, base_path: Path, text: str) -> tuple[Path, int, str]:
        """写入 artifact 内容；超阈值转 gzip（tmp + 原子 replace）。

        返回 (最终路径, 原始字节数, 'plain'|'gzip')。ENOSPC 不重试，
        直接抛分类后的 DiskFullError——写失败绝不返回指向不存在文件的记录。
        改名撞开着的读句柄由 ``_replace_atomically`` 重试到上限后再上抛。
        """
        payload_bytes = text.encode('utf-8')
        size = len(payload_bytes)
        threshold = int(disk_policies().artifact_gzip_threshold_bytes)
        path = base_path
        encoding = 'plain'
        if threshold > 0 and size > threshold:
            path = base_path.with_name(base_path.name + '.gz')
            encoding = 'gzip'
        tmp = path.with_name(path.name + '.tmp')
        try:
            if encoding == 'gzip':
                with gzip.open(tmp, 'wt', encoding='utf-8', compresslevel=6) as handle:
                    handle.write(text)
            else:
                tmp.write_text(text, encoding='utf-8')
            _replace_atomically(tmp, path)
        except OSError as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise classify_write_error(exc) from exc
        return path, size, encoding

    def create_text_artifact(
        self,
        *,
        task_id: str,
        node_id: str | None,
        kind: str,
        title: str,
        content: str,
        extension: str = '.md',
        mime_type: str = 'text/markdown',
    ) -> TaskArtifactRecord:
        content_hash = hashlib.sha256(str(content or '').encode('utf-8')).hexdigest()
        existing = self._find_existing_text_artifact(task_id=task_id, content=content, content_hash=content_hash)
        if existing is not None:
            self._content_index[(task_id, content_hash)] = existing
            return existing
        artifact_id, path = self._allocate_artifact_path(task_id=task_id, extension=extension)
        final_path, size_bytes, content_encoding = self._write_artifact_content(base_path=path, text=content)
        record = TaskArtifactRecord(
            artifact_id=artifact_id,
            task_id=task_id,
            node_id=node_id,
            kind=kind,
            title=title,
            path=str(final_path),
            mime_type=mime_type,
            preview_text=content[:400],
            created_at=now_iso(),
            size_bytes=size_bytes,
            content_encoding=content_encoding,
            content_hash=content_hash,
        )
        persisted = self._store.upsert_artifact(record)
        self._content_index[(task_id, content_hash)] = persisted
        self._note_disk_written(task_id, size_bytes)
        return persisted

    def create_text_artifact_from_file(
        self,
        *,
        task_id: str,
        node_id: str | None,
        kind: str,
        title: str,
        source_path: Path | str,
        source_encoding: str = 'utf-8',
        extension: str = '.txt',
        mime_type: str = 'text/plain',
    ) -> tuple[TaskArtifactRecord, int, int]:
        """把一份大文本文件流式登记成 artifact，返回 (record, line_count, char_count)。

        与 `create_text_artifact` 的分工：那条吃 str，适合工具当场凑出的正文；这条吃
        文件路径，适合 exec 这类"输出可能远大于内存预算"的来源——哈希、行数、字符数
        与 preview 在同一趟流式扫描里算出，全程不把整份内容读进内存。

        两处口径与 str 入口不同，都是有意的：
        - 去重只按 (content_hash, size_bytes) 比，并跳过没有哈希的存量行：不对大文件
          调 `_legacy_content_hash` 整读回算。
        - 强制 plain，不走 gzip 阈值。这类 artifact 的用途之一是让模型在 exec 里用
          rg / Select-String 直接搜全量；gzip 会堵死那条路（导航读端能解压，shell 搜不动）。

        行数按换行符计（`\\n` 计数 + 末尾非换行补一行），与 `str.splitlines()` 在
        `\\n` / `\\r\\n` 输出上一致；源文件按 `source_encoding` 增量解码后以 UTF-8 落盘。
        """
        source = Path(source_path)
        if not source.is_file():
            raise FileNotFoundError(f"source file not found: {source}")
        try:
            decoder_factory = codecs.getincrementaldecoder(source_encoding)
        except LookupError:
            decoder_factory = codecs.getincrementaldecoder('utf-8')
        decoder = decoder_factory(errors='replace')

        artifact_id, path = self._allocate_artifact_path(task_id=task_id, extension=extension)
        tmp = path.with_name(path.name + '.tmp')
        hasher = hashlib.sha256()
        size_bytes = 0
        char_count = 0
        line_count = 0
        preview = ''
        last_char = ''

        def consume(text: str) -> None:
            nonlocal size_bytes, char_count, line_count, preview, last_char
            if not text:
                return
            encoded = text.encode('utf-8')
            out.write(text)
            hasher.update(encoded)
            size_bytes += len(encoded)
            char_count += len(text)
            line_count += text.count('\n')
            if len(preview) < 400:
                preview = (preview + text)[:400]
            last_char = text[-1]

        try:
            with source.open('rb') as src, tmp.open('w', encoding='utf-8', newline='') as out:
                while True:
                    chunk = src.read(_FILE_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    consume(decoder.decode(chunk))
                consume(decoder.decode(b'', final=True))
            if char_count and last_char != '\n':
                line_count += 1
            content_hash = hasher.hexdigest()

            existing = self._find_existing_file_artifact(
                task_id=task_id, content_hash=content_hash, size_bytes=size_bytes,
            )
            if existing is not None:
                tmp.unlink(missing_ok=True)
                return existing, line_count, char_count

            _replace_atomically(tmp, path)
            record = TaskArtifactRecord(
                artifact_id=artifact_id,
                task_id=task_id,
                node_id=node_id,
                kind=kind,
                title=title,
                path=str(path),
                mime_type=mime_type,
                preview_text=preview,
                created_at=now_iso(),
                size_bytes=size_bytes,
                content_encoding='plain',
                content_hash=content_hash,
            )
            persisted = self._store.upsert_artifact(record)
            self._content_index[(task_id, content_hash)] = persisted
            self._note_disk_written(task_id, size_bytes)
            return persisted, line_count, char_count
        except OSError as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise classify_write_error(exc) from exc

    def _find_existing_file_artifact(
        self, *, task_id: str, content_hash: str, size_bytes: int,
    ) -> TaskArtifactRecord | None:
        """按 (哈希, 字节数) 查重，候选集由 SQL 侧筛；没有哈希的存量行直接跳过。

        不复用 `_find_existing_text_artifact`：那条会对缺哈希的行整读文件回算哈希，
        大文件上等于把流式登记省下的内存与耗时又付一遍。
        """
        cached = self._content_index.get((task_id, content_hash))
        if cached is not None and int(cached.size_bytes or 0) == size_bytes and self._artifact_is_readable(cached):
            return cached
        for row in self._store.find_artifact_dedupe_candidates(task_id, content_hash):
            recorded = str(row['content_hash'] or '').strip()
            if not recorded or recorded != content_hash:
                continue
            if int(row['size_bytes'] or 0) != size_bytes:
                continue
            artifact = self._store.get_artifact(str(row['artifact_id'] or '').strip())
            if artifact is None or not self._artifact_is_readable(artifact):
                continue
            self._content_index[(task_id, content_hash)] = artifact
            return artifact
        return None

    def create_json_artifact(
        self,
        *,
        task_id: str,
        node_id: str | None,
        kind: str,
        title: str,
        payload,
        extension: str = '.json',
        mime_type: str = 'application/json',
        preview_text: str = '',
    ) -> TaskArtifactRecord:
        artifact_id, path = self._allocate_artifact_path(task_id=task_id, extension=extension)
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        final_path, size_bytes, content_encoding = self._write_artifact_content(base_path=path, text=text)
        record = TaskArtifactRecord(
            artifact_id=artifact_id,
            task_id=task_id,
            node_id=node_id,
            kind=kind,
            title=title,
            path=str(final_path),
            mime_type=mime_type,
            preview_text=str(preview_text or title or '')[:400],
            created_at=now_iso(),
            size_bytes=size_bytes,
            content_encoding=content_encoding,
        )
        persisted = self._store.upsert_artifact(record)
        self._note_disk_written(task_id, size_bytes)
        return persisted

    def create_or_replace_singleton_text_artifact(
        self,
        *,
        task_id: str,
        node_id: str | None,
        kind: str,
        title: str,
        content: str,
        extension: str = '.md',
        mime_type: str = 'text/markdown',
    ) -> TaskArtifactRecord:
        normalized_task_id = str(task_id or '').strip()
        normalized_node_id = str(node_id or '').strip() or None
        normalized_kind = str(kind or '').strip()
        existing = self._find_singleton_text_artifact(
            task_id=normalized_task_id,
            node_id=normalized_node_id,
            kind=normalized_kind,
        )
        if existing is None:
            return self.create_text_artifact(
                task_id=normalized_task_id,
                node_id=normalized_node_id,
                kind=normalized_kind,
                title=title,
                content=content,
                extension=extension,
                mime_type=mime_type,
            )

        content_hash = hashlib.sha256(str(content or '').encode('utf-8')).hexdigest()
        if str(getattr(existing, 'content_hash', '') or '').strip() == content_hash and Path(existing.path).exists():
            # 正文一字未改就不重写：单份执行轨迹可达十几 MB，换名重写（gzip + 落盘 + 删旧文件）
            # 在事件循环上是秒级的，而 ref 与路径都不变。存量行没有哈希时照旧重写。
            return existing

        self._drain_pending_unlinks()
        previous_path = Path(existing.path)
        base_path = self._next_singleton_base_path(
            task_id=normalized_task_id,
            artifact_id=existing.artifact_id,
            previous_path=previous_path,
            extension=extension,
        )
        final_path, size_bytes, content_encoding = self._write_artifact_content(base_path=base_path, text=content)
        updated = existing.model_copy(
            update={
                'node_id': normalized_node_id,
                'kind': normalized_kind,
                'title': title,
                'path': str(final_path),
                'mime_type': mime_type,
                'preview_text': content[:400],
                'created_at': now_iso(),
                'size_bytes': size_bytes,
                'content_encoding': content_encoding,
                'content_hash': content_hash,
            }
        )
        persisted = self._store.upsert_artifact(updated)
        self._drop_content_index_entries(existing.artifact_id)
        self._content_index[(normalized_task_id, content_hash)] = persisted
        # singleton 覆盖写：按新旧 size 差值记账（旧行无 size_bytes 时按全量计）。
        previous_size = int(getattr(existing, 'size_bytes', 0) or 0)
        self._note_disk_written(normalized_task_id, size_bytes - previous_size)
        self._retire_path(previous_path)
        return persisted

    def _next_singleton_base_path(
        self,
        *,
        task_id: str,
        artifact_id: str,
        previous_path: Path,
        extension: str,
    ) -> Path:
        """单例重写的落点：每次换一个新文件名，artifact_id 不变。

        原地覆盖（tmp → replace 盖同一个名字）撞上任何正打开旧文件的读端就整笔失败，
        2026-12-07 实盘把它变成一次节点 error-pause；换名之后改名目标永远没有读者，
        旧文件由 `_retire_path` 在指针换过去之后退场。
        """
        suffix = previous_path.suffix
        if suffix == '.gz':
            suffix = ''
        if not suffix and extension:
            suffix = extension
        safe_artifact_id = artifact_id.replace(':', '_').replace('/', '_').replace('\\', '_')
        task_dir = self._task_dir(task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        return task_dir / f'{safe_artifact_id}-{uuid4().hex[:8]}{suffix}'

    def _retire_path(self, path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError:
            # 读端还开着旧文件（Windows 上删不掉）：记下来，下一次写再试。
            self._pending_unlink.add(path)

    def _drain_pending_unlinks(self) -> None:
        for path in list(self._pending_unlink):
            try:
                path.unlink()
            except FileNotFoundError:
                self._pending_unlink.discard(path)
            except OSError:
                continue
            else:
                self._pending_unlink.discard(path)

    def _note_disk_written(self, task_id: str, delta_bytes: int) -> None:
        """磁盘治理（P1）增量记账：失败静默（对账 loop 会以目录实测值纠偏）。"""
        delta = int(delta_bytes or 0)
        if not delta:
            return
        bump = getattr(self._store, 'bump_task_disk_usage', None)
        if not callable(bump):
            return
        try:
            bump(task_id, delta)
        except Exception:
            pass

    def _allocate_artifact_path(self, *, task_id: str, extension: str) -> tuple[str, Path]:
        artifact_id = new_artifact_id()
        safe_task_id = task_id.replace(':', '_').replace('/', '_').replace('\\', '_')
        task_dir = self._artifact_dir / safe_task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        safe_artifact_id = artifact_id.replace(':', '_').replace('/', '_').replace('\\', '_')
        path = task_dir / f'{safe_artifact_id}{extension}'
        return artifact_id, path

    def list_artifacts(self, task_id: str) -> list[TaskArtifactRecord]:
        return self._store.list_artifacts(task_id)

    def list_artifacts_for_node(self, task_id: str, node_id: str | None) -> list[TaskArtifactRecord]:
        return self._store.list_artifacts_for_node(task_id, node_id)

    def get_artifact(self, artifact_id: str) -> TaskArtifactRecord | None:
        return self._store.get_artifact(artifact_id)

    def delete_artifacts_for_task(self, task_id: str, artifacts: list[TaskArtifactRecord] | None = None) -> None:
        for artifact in artifacts or self.list_artifacts(task_id):
            path = Path(artifact.path) if artifact.path else None
            if path and path.exists():
                try:
                    path.unlink()
                except IsADirectoryError:
                    remove_tree(path)
                except FileNotFoundError:
                    pass
        remove_tree(self._task_dir(task_id))
        self._pending_unlink = {
            path for path in self._pending_unlink if path.parent != self._task_dir(task_id)
        }
        self._content_index = {
            key: value
            for key, value in self._content_index.items()
            if key[0] != task_id
        }

    def _task_dir(self, task_id: str) -> Path:
        safe_task_id = task_id.replace(':', '_').replace('/', '_').replace('\\', '_')
        return self._artifact_dir / safe_task_id

    def _find_existing_text_artifact(self, *, task_id: str, content: str, content_hash: str) -> TaskArtifactRecord | None:
        """按哈希判断"这份正文是否已存过"，候选集由 SQL 侧按哈希筛。

        旧写法把整任务 artifact 行全取回再在 Python 里比（实盘 8,563 行），而且遇到
        `content_hash` 为空的存量行会把那份文件整个读回来算哈希——984 行一次进程内首扫
        ≈ 2.2 s，落在长块榜上是 `fetchall:artifacts[from=_find_existing_text_artifact]`
        2,246.9 / 2,326.4 ms。现在比较下推到 SQL，只有"命中同一哈希"或"该行还没哈希"的行回来。
        没有哈希的行仍要读一次文件（保守判等，宁可多读也不能把同一份正文存成两件），
        它们由 `backfill_missing_content_hashes` 补上后这条路就只剩哈希比较。
        """
        cached = self._content_index.get((task_id, content_hash))
        if cached is not None and self._artifact_is_readable(cached):
            return cached
        size_bytes = len(str(content or '').encode('utf-8'))
        for row in self._store.find_artifact_dedupe_candidates(task_id, content_hash):
            recorded = str(row['content_hash'] or '').strip() or self._legacy_content_hash(row)
            if not recorded or recorded != content_hash:
                continue
            if int(row['size_bytes'] or 0) != size_bytes:
                continue
            artifact = self._store.get_artifact(str(row['artifact_id'] or '').strip())
            if artifact is None or not self._artifact_is_readable(artifact):
                continue
            self._content_index[(task_id, content_hash)] = artifact
            return artifact
        return None

    def backfill_missing_content_hashes(self, *, limit: int = 200, batches: int = 5) -> int:
        """给没有 `content_hash` 的存量 artifact 行补上哈希（一次性，幂等）。

        为什么要它：`_legacy_content_hash` 只把哈希记在进程内，**不回写库**，所以每次重启后的
        第一次正文查重都要把那些大文件再读一遍算一遍。补进 payload 之后，查重只剩 SQL 比较。
        每批取 `limit` 行、最多 `batches` 批，返回实际补上的行数（0 表示已无缺口）。
        """
        filled = 0
        for _ in range(max(1, int(batches or 1))):
            rows = self._store.list_artifacts_missing_content_hash(limit)
            if not rows:
                break
            progressed = False
            for row in rows:
                digest = self._legacy_content_hash(row)
                if not digest:
                    continue
                if self._store.set_artifact_content_hash(str(row['artifact_id'] or '').strip(), digest):
                    filled += 1
                    progressed = True
            if not progressed:
                break
        return filled

    def _legacy_content_hash(self, row) -> str:
        """给 `content_hash` 为空的存量行算一次哈希并记住：判等从此只看哈希。

        不回写库——这些行只读不改，进程内记一次就把复读成本清零。
        """
        artifact_id = str(row['artifact_id'] or '').strip()
        if not artifact_id:
            return ''
        known = self._artifact_hash_by_id.get(artifact_id)
        if known is not None:
            return known
        digest = ''
        path = Path(str(row['path'] or '').strip())
        if path.is_file():
            encoding = str(row['content_encoding'] or '').strip().lower() or ('gzip' if path.suffix == '.gz' else 'plain')
            try:
                if encoding == 'gzip':
                    with gzip.open(path, 'rt', encoding='utf-8') as handle:
                        text = handle.read()
                else:
                    text = path.read_text(encoding='utf-8')
                digest = hashlib.sha256(str(text or '').encode('utf-8')).hexdigest()
            except Exception:
                digest = ''
        self._artifact_hash_by_id[artifact_id] = digest
        return digest

    @staticmethod
    def _artifact_is_readable(artifact: TaskArtifactRecord) -> bool:
        path = Path(str(getattr(artifact, 'path', '') or '').strip())
        return bool(str(path)) and path.is_file()

    def _find_singleton_text_artifact(
        self,
        *,
        task_id: str,
        node_id: str | None,
        kind: str,
    ) -> TaskArtifactRecord | None:
        normalized_node_id = str(node_id or '').strip() or None
        normalized_kind = str(kind or '').strip()
        for artifact in self.list_artifacts_for_node(task_id, normalized_node_id):
            if str(getattr(artifact, 'kind', '') or '').strip() != normalized_kind:
                continue
            artifact_node_id = str(getattr(artifact, 'node_id', '') or '').strip() or None
            if artifact_node_id != normalized_node_id:
                continue
            return artifact
        return None

    def _drop_content_index_entries(self, artifact_id: str) -> None:
        normalized_artifact_id = str(artifact_id or '').strip()
        if not normalized_artifact_id:
            return
        self._content_index = {
            key: value
            for key, value in self._content_index.items()
            if str(getattr(value, 'artifact_id', '') or '').strip() != normalized_artifact_id
        }

