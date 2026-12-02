"""Memory CLI shell bindings for the converged architecture."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import typer

import g3ku.agent.memory_agent_runtime as memory_agent_runtime
import g3ku.config.loader as config_loader
from g3ku.resources.tool_settings import MemoryRuntimeSettings, load_tool_settings_from_manifest


def build_memory_app(console) -> typer.Typer:
    app = typer.Typer(help="Manage memory")

    def _load_settings():
        config = config_loader.load_config()
        try:
            mem_cfg = load_tool_settings_from_manifest(config.workspace_path, 'memory_runtime', MemoryRuntimeSettings)
        except Exception as exc:
            console.print(f"[red]Invalid memory runtime settings:[/red] {exc}")
            raise typer.Exit(1) from exc
        return config, mem_cfg

    def _load_runtime_manager(*, read_only_init: bool = False, scope: str = ""):
        config, mem_cfg = _load_settings()
        workspace = config.workspace_path
        scope_key = str(scope or "").strip()
        manager_kwargs: dict[str, object] = {}
        if scope_key:
            workspace_root = Path(workspace)
            group_dir = workspace_root / "memory" / "groups" / scope_key
            dm_dir = workspace_root / "memory" / "dms" / scope_key
            scope_kind = (
                "dm"
                if dm_dir.exists() or (not group_dir.exists() and scope_key.startswith("dm-"))
                else "group"
            )
            workspace = workspace_root / "memory" / ("dms" if scope_kind == "dm" else "groups") / scope_key
            manager_kwargs = {
                "scope_label": scope_key,
                "scope_kind": scope_kind,
                "persona_enabled": False,
            }
        if read_only_init:
            try:
                manager = memory_agent_runtime.MemoryManager(
                    workspace,
                    mem_cfg,
                    read_only_init=True,
                    **manager_kwargs,
                )
            except TypeError as exc:
                # Keep doctor/dry-run compatibility with older two-arg stubs used in CLI tests.
                if "read_only_init" not in str(exc):
                    raise
                manager = memory_agent_runtime.MemoryManager(workspace, mem_cfg, **manager_kwargs)
        else:
            manager = memory_agent_runtime.MemoryManager(workspace, mem_cfg, **manager_kwargs)
        return config, mem_cfg, manager

    def _isolated_scope_names(config) -> list[str]:
        names: list[str] = []
        for dirname in ("groups", "dms"):
            base = Path(config.workspace_path) / "memory" / dirname
            if not base.is_dir():
                continue
            names.extend(
                child.name
                for child in base.iterdir()
                if child.is_dir() and not child.is_symlink()
            )
        return sorted(names)

    _scope_option = typer.Option('', '--scope', help='Memory scope: empty = local, otherwise a group/DM scope key')

    def _disabled() -> None:
        console.print('[yellow]Memory is disabled in tools/memory_runtime/resource.yaml -> settings.enabled[/yellow]')

    def _print_doctor_report(report: dict[str, object]) -> None:
        console.print("Memory doctor report:")
        if bool(report.get("memory_document_valid")):
            console.print("- MEMORY.md: valid")
        else:
            console.print(f"- MEMORY.md: invalid ({report.get('memory_document_error') or 'unknown error'})")

        missing_note_refs = list(report.get("missing_note_refs") or [])
        if missing_note_refs:
            console.print(f"- Missing note refs: {', '.join(str(item) for item in missing_note_refs)}")
        else:
            console.print("- Missing note refs: none")

        orphan_notes = list(report.get("orphan_notes") or [])
        if orphan_notes:
            console.print(f"- Orphan notes: {', '.join(str(item) for item in orphan_notes)}")
        else:
            console.print("- Orphan notes: none")

        broken_categories = list(report.get("broken_category_links") or [])
        if broken_categories:
            console.print(
                f"- Retired memories pointing at missing category notes: "
                f"{', '.join(str(item) for item in broken_categories)}"
            )

        dangling_mentions = report.get("dangling_note_mentions")
        if isinstance(dangling_mentions, dict) and dangling_mentions:
            console.print("- Dangling note mentions (named in prose, no file answers):")
            for mention_ref, mention_sources in list(dangling_mentions.items())[:5]:
                sources = "+".join(str(item) for item in mention_sources or [])
                console.print(f"  {mention_ref} ({sources})")
            if len(dangling_mentions) > 5:
                console.print(f"  ... plus {len(dangling_mentions) - 5} more")

        note_meta_stale = list(report.get("note_meta_stale") or [])
        if note_meta_stale:
            console.print("- Stale note metadata:")
            for item in note_meta_stale[:5]:
                console.print(f"  {item.get('ref') or '(unknown)'} ({item.get('kind') or 'unknown'})")

        note_section_meta_stale = list(report.get("note_section_meta_stale") or [])
        if note_section_meta_stale:
            console.print("- Stale note section metadata:")
            for item in note_section_meta_stale[:8]:
                console.print(
                    f"  {item.get('note_key') or '(unknown)'}:{item.get('section_id') or '(unknown)'} "
                    f"({item.get('reason') or 'unknown'})"
                )

        queue_parse_errors = list(report.get("queue_parse_errors") or [])
        if queue_parse_errors:
            console.print(f"- Queue parse errors: {len(queue_parse_errors)} issue(s) in queue.jsonl")
            for item in queue_parse_errors[:3]:
                line_no = item.get("line")
                error_text = str(item.get("error") or "unknown parse error").strip()
                console.print(f"  queue.jsonl line {line_no}: {error_text}")
            if len(queue_parse_errors) > 3:
                console.print(f"  ... plus {len(queue_parse_errors) - 3} more parse issue(s)")
        else:
            console.print("- Queue parse errors: none")

        stuck_head = report.get("stuck_processing_head")
        if isinstance(stuck_head, dict):
            request_id = str(stuck_head.get("request_id") or "").strip() or "(unknown)"
            age_seconds = stuck_head.get("age_seconds")
            age_text = f"{age_seconds}s" if age_seconds is not None else "unknown age"
            console.print(f"- Stuck processing head: {request_id} ({age_text})")
        else:
            console.print("- Stuck processing head: none")

    @app.command('current')
    def memory_current(scope: str = _scope_option):
        _config, mem_cfg, manager = _load_runtime_manager(scope=scope)
        if not mem_cfg.enabled:
            _disabled()
            return
        try:
            console.print(manager.snapshot_text())
        finally:
            manager.close()

    @app.command('uncompress')
    def memory_uncompress(
        memory_id: str = typer.Argument(..., help='An 8-character memory id (6 in older rows) to put back at full length'),
        all_compressed: bool = typer.Option(False, '--all', help='Warm every downgraded row back up'),
        scope: str = _scope_option,
    ):
        """回暖：把被容量压缩降级的记忆恢复成全文常驻（只有操作员能做，机器不自己做）。

        回暖往常驻块加回字符，顶到硬顶会被整笔拒绝并回滚，报告里的三个读数就是这次
        操作吃掉的余量。
        """
        _config, mem_cfg, manager = _load_runtime_manager(scope=scope)
        if not mem_cfg.enabled:
            _disabled()
            raise typer.Exit(1)
        try:
            targets = [str(memory_id or "").strip()]
            if all_compressed:
                targets = [
                    str(row.get("memory_id") or "").strip()
                    for row in manager._memory_repo.list_memories()
                    if bool(row.get("is_compressed"))
                ]
            results = []
            for target in targets:
                if not target:
                    continue
                try:
                    results.append(asyncio.run(manager.uncompress_current_memory(target)))
                except Exception as exc:
                    results.append({"memory_id": target, "error": str(exc or exc.__class__.__name__).strip()})
        finally:
            manager.close()
        console.print_json(json.dumps(results, ensure_ascii=False))

    @app.command('reformat')
    def memory_reformat(scope: str = _scope_option):
        """把长期记忆的存储形状一次性对齐当前格式（幂等，可重复跑）。

        常驻块按行渲染 `YYMMDD:正文`，所以重绘就是格式更新；先折叠掉正文跨行的存量行
        （只并空白，不改字、不删内容），否则那一行渲染不出来。跑在重启之后、压测之前。
        """
        _config, mem_cfg, manager = _load_runtime_manager(scope=scope)
        if not mem_cfg.enabled:
            _disabled()
            raise typer.Exit(1)
        try:
            report = manager.reformat_store()
        finally:
            manager.close()
        console.print_json(json.dumps(report, ensure_ascii=False))

    @app.command('queue')
    def memory_queue(
        limit: int = typer.Option(20, '--limit', '-n', help='Maximum rows'),
        scope: str = _scope_option,
    ):
        _config, mem_cfg, manager = _load_runtime_manager(scope=scope)
        if not mem_cfg.enabled:
            _disabled()
            return
        try:
            rows = asyncio.run(manager.list_queue(limit=limit))
        finally:
            manager.close()
        console.print_json(json.dumps(rows, ensure_ascii=False))

    @app.command('flush')
    def memory_flush_once(scope: str = _scope_option):
        _config, mem_cfg, manager = _load_runtime_manager(scope=scope)
        if not mem_cfg.enabled:
            _disabled()
            raise typer.Exit(1)
        try:
            report = asyncio.run(manager.run_due_batch_once())
        finally:
            manager.close()
        console.print_json(json.dumps(report, ensure_ascii=False))

    @app.command('dream')
    def memory_dream(
        once: bool = typer.Option(False, '--once', help='Force one full-library dream sweep and consume it once'),
        scope: str = _scope_option,
    ):
        """Force one full-library memory-organization sweep through the normal preview/confirm path."""
        if not once:
            console.print('[yellow]Use --once to run one full dream sweep.[/yellow]')
            raise typer.Exit(2)
        _config, mem_cfg, manager = _load_runtime_manager(scope=scope)
        if not mem_cfg.enabled:
            _disabled()
            raise typer.Exit(1)
        try:
            report = asyncio.run(manager.run_due_batch_once(force_dream=True))
        finally:
            manager.close()
        output = dict(report)
        if str(output.get('op') or '').strip().lower() == 'dream':
            output.setdefault('dream_mode', 'full')
            output.setdefault('dream_scope_key', 'full')
        console.print_json(json.dumps(output, ensure_ascii=False))

    @app.command('doctor')
    def memory_doctor(
        now_iso: str = typer.Option('', '--now-iso', help='Override the current timestamp for deterministic checks'),
        stuck_after_seconds: int = typer.Option(
            300,
            '--stuck-after-seconds',
            min=0,
            help='Report a processing queue head as stuck after this many seconds',
        ),
        scope: str = _scope_option,
    ):
        """默认扫描本地记忆与全部群/DM 记忆；`--scope` 只查一个域。"""
        base_config, mem_cfg = _load_settings()
        if not mem_cfg.enabled:
            _disabled()
            raise typer.Exit(1)
        scope_key = str(scope or "").strip()
        names = [scope_key] if scope_key else ["", *_isolated_scope_names(base_config)]
        all_ok = True
        for name in names:
            _config, _mem_cfg, manager = _load_runtime_manager(read_only_init=True, scope=name)
            try:
                report = manager.doctor_report(
                    now_iso=(now_iso or "").strip() or None,
                    stuck_after_seconds=stuck_after_seconds,
                )
            finally:
                manager.close()
            console.print(f"[bold]Scope: {'local' if not name else name}[/bold]")
            _print_doctor_report(report)
            all_ok = all_ok and bool(report.get('ok'))
        if not all_ok:
            raise typer.Exit(1)

    @app.command('reconcile-notes')
    def memory_reconcile_notes(
        delete_orphans: bool = typer.Option(
            False,
            '--delete-orphans',
            help='Delete note files that are no longer referenced by MEMORY.md',
        ),
        scope: str = _scope_option,
    ):
        _config, mem_cfg, manager = _load_runtime_manager(scope=scope)
        if not mem_cfg.enabled:
            _disabled()
            raise typer.Exit(1)
        try:
            report = manager.reconcile_notes(delete_orphans=delete_orphans)
        finally:
            manager.close()
        console.print(
            f"Reconciled notes: created {int(report.get('created_missing_count', 0) or 0)} missing notes; "
            f"deleted {int(report.get('deleted_orphan_count', 0) or 0)} orphan notes."
        )
        if not delete_orphans and list(report.get('orphan_notes_detected') or []):
            console.print("Orphan notes were only reported. Re-run with --delete-orphans to remove them.")

    @app.command('import-legacy')
    def memory_import_legacy(
        legacy_path: Path = typer.Argument(..., help='Path to a JSONL or JSON legacy export'),
        apply: bool = typer.Option(
            False,
            '--apply',
            help='Write MEMORY.md and note files. Without this flag the command is dry-run only.',
        ),
    ):
        _config, mem_cfg, manager = _load_runtime_manager(read_only_init=not apply)
        if not mem_cfg.enabled:
            _disabled()
            raise typer.Exit(1)
        try:
            report = manager.import_legacy(legacy_path, apply=apply)
        except Exception as exc:
            console.print(f"[red]import-legacy failed:[/red] {exc}")
            raise typer.Exit(1) from exc
        finally:
            manager.close()
        if apply:
            console.print(
                f"Applied legacy import from {report['legacy_path']}: "
                f"{report['entry_count']} entries, {report['note_ref_count']} note refs."
            )
        else:
            console.print(
                f"Dry-run legacy import from {report['legacy_path']}: "
                f"would import {report['entry_count']} entries and {report['note_ref_count']} note refs."
            )

    @app.command('cleanup-legacy')
    def memory_cleanup_legacy(
        apply: bool = typer.Option(
            False,
            '--apply',
            help='Delete legacy memory artifacts. Without this flag the command is dry-run only.',
        ),
    ):
        _config, mem_cfg, manager = _load_runtime_manager(read_only_init=not apply)
        if not mem_cfg.enabled:
            _disabled()
            raise typer.Exit(1)
        try:
            report = manager.legacy_cleanup_report(apply=apply)
        except Exception as exc:
            console.print(f"[red]cleanup-legacy failed:[/red] {exc}")
            raise typer.Exit(1) from exc
        finally:
            manager.close()

        existing = list(report.get("existing_paths") or [])
        if apply:
            console.print(
                f"Applied legacy cleanup: deleted {len(list(report.get('deleted_paths') or []))} path(s)."
            )
        else:
            console.print(
                f"Dry-run legacy cleanup: found {len(existing)} legacy path(s) to review before deletion."
            )
        if existing:
            console.print("Legacy paths:")
            for item in existing:
                console.print(f"- {item}")
        else:
            console.print("Legacy paths: none")

    return app


__all__ = ['build_memory_app']
