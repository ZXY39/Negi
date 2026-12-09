from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

import g3ku.agent.tools.shell as shell_module
from g3ku.agent.tools.shell import ExecTool
from g3ku.content import ContentNavigationService, parse_content_envelope
from g3ku.content.navigation import INLINE_CHAR_LIMIT
from g3ku.utils import subprocess_text as subprocess_text_module
from main.storage.artifact_store import TaskArtifactStore
from main.storage.sqlite_store import SQLiteTaskStore


class _ChunkedStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, _n: int = -1) -> bytes:
        if not self._chunks:
            return b''
        return self._chunks.pop(0)


class _StreamingStubProcess:
    def __init__(
        self,
        *,
        stdout_chunks: list[bytes] | None = None,
        stderr_chunks: list[bytes] | None = None,
        returncode: int = 0,
    ) -> None:
        self.returncode = returncode
        self.stdout = _ChunkedStream(list(stdout_chunks or []))
        self.stderr = _ChunkedStream(list(stderr_chunks or []))

    async def communicate(self):
        raise MemoryError('communicate should not be used for large exec output')

    async def wait(self):
        return self.returncode

    def kill(self):
        return None


def test_windows_shell_argv_uses_powershell(monkeypatch, tmp_path) -> None:
    system_root = tmp_path / 'Windows'
    powershell_exe = system_root / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
    powershell_exe.parent.mkdir(parents=True, exist_ok=True)
    powershell_exe.write_text('', encoding='utf-8')
    monkeypatch.setenv('SystemRoot', str(system_root))

    argv = ExecTool._windows_shell_argv('pwd')

    assert argv[0] == str(powershell_exe)
    assert argv[-1].endswith('; pwd')


def test_windows_shell_argv_defaults_file_reads_to_utf8() -> None:
    # 裸 `Get-Content` 在 PS 5.1 上按系统 ANSI 代码页读，UTF-8 无 BOM 的中文文档
    # 会在读取阶段变成乱码；前置的默认值必须挂在同一条 -Command 上。
    argv = ExecTool._windows_shell_argv('Get-Content docs\\a.md')

    command = argv[-1]
    assert "$PSDefaultParameterValues['Get-Content:Encoding'] = 'utf8'" in command
    assert "$PSDefaultParameterValues['Select-String:Encoding'] = 'utf8'" in command
    assert command.endswith('; Get-Content docs\\a.md')


@pytest.mark.asyncio
async def test_exec_tool_runs_pwd_on_windows() -> None:
    if os.name != 'nt':
        pytest.skip('Windows-only regression test')

    tool = ExecTool()
    payload = json.loads(await tool.execute(command='pwd', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'success'
    assert payload['exit_code'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        'Get-Process python | Stop-Process -Force',
        'taskkill /F /IM python.exe',
        'Get-Process python | Spps -Force',
        'python -c "import os; os.killpg(123, 9)"',
        'pkill -f g3ku',
        'python -c "import os; os.kill(123, 9)"',
    ],
)
async def test_exec_tool_blocks_host_process_termination_even_in_full_access(command: str) -> None:
    tool = ExecTool(execution_mode_default='full_access')
    payload = json.loads(await tool.execute(command=command, __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'error'
    assert payload['exit_code'] is None
    assert 'host-process termination' in payload['error']


def test_exec_tool_host_process_safety_allows_read_only_process_inspection() -> None:
    tool = ExecTool()

    assert tool._enforce_host_process_safety('Get-Process python | Select-Object Id,Path') is None
    assert tool._enforce_host_process_safety('Get-Process | Where-Object {$_.Name -like "python*"}') is None


@pytest.mark.parametrize(
    "command",
    [
        'Get-Help Stop-Process',
        'Get-Command taskkill',
        'Select-String -Pattern "Stop-Process" app.log',
        'Get-Content .\\taskkill.log',
        'Write-Output "please kill it"',
        'grep kill app.log',
        'Get-Process | Where-Object {$_.Name -eq "taskkill"}',
        '# Stop-Process -Name python',
        'Stop-Process -Name explorer -Force',
        'taskkill /F /IM explorer.exe',
        'Stop-Process -Id 999999',
        'kill -0 12345',
        'Stop-Process -Name explorer -WhatIf',
        'taskkill /?',
        'Get-Process explorer | Format-Table | Out-String ; taskkill /F /IM explorer.exe',
    ],
)
def test_exec_tool_host_guard_allows_non_negi_and_inert(command: str) -> None:
    tool = ExecTool()

    assert tool._enforce_host_process_safety(command) is None


@pytest.mark.parametrize(
    "command",
    [
        'Get-Process python | Stop-Process -Force',
        'taskkill /F /IM python.exe',
        'Stop-Process -Name python',
        'Stop-Process -Id (Get-Process python).Id',
        'taskkill /F /IM *',
        'powershell -Command "Get-Process python | Stop-Process"',
        'iex "Stop-Process -Name python"',
        'xargs kill',
        'Get-Process python | % { $_.Kill() }',
        'pkill -f g3ku',
        'Stop-Process -Id 0',
        'kill -9 -1',
        f'Stop-Process -Id {os.getpid()}',
    ],
)
def test_exec_tool_host_guard_blocks_negi_or_ambiguous(command: str) -> None:
    tool = ExecTool()

    assert tool._enforce_host_process_safety(command) is not None


@pytest.mark.asyncio
async def test_exec_tool_safety_guard_enabled_by_default() -> None:
    # governed 档下默认开启破坏性命令黑名单：命中且无审批服务时直接拒绝（保持旧错误文本）。
    tool = ExecTool(execution_mode_default='governed')
    payload = json.loads(await tool.execute(command='echo shutdown', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'error'
    assert payload['exit_code'] is None
    assert 'dangerous pattern detected' in payload['error'].lower()


@pytest.mark.asyncio
async def test_exec_tool_safety_guard_can_be_explicitly_disabled() -> None:
    tool = ExecTool(enable_safety_guard=False)
    payload = json.loads(await tool.execute(command='echo shutdown', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'success'
    assert payload['exit_code'] == 0
    assert 'shutdown' in payload['head_preview'].lower()
    assert 'command' not in payload
    assert 'stdout_ref' not in payload
    assert 'stderr_ref' not in payload


@pytest.mark.asyncio
async def test_exec_tool_can_explicitly_enable_safety_guard() -> None:
    tool = ExecTool(enable_safety_guard=True, execution_mode_default='governed')
    payload = json.loads(await tool.execute(command='echo shutdown', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'error'
    assert payload['exit_code'] is None
    assert 'dangerous pattern detected' in payload['error'].lower()


def test_exec_tool_builds_subprocess_env_with_project_python(monkeypatch) -> None:
    fake_payload = {
        'project_python': r'C:\Python314\python.exe',
        'project_python_dir': r'C:\Python314',
        'project_scripts_dir': r'C:\Python314\Scripts',
        'project_path_entries': [r'C:\Python314', r'C:\Python314\Scripts'],
        'project_virtual_env': r'C:\Python314',
        'project_python_hint': r"& 'C:\Python314\python.exe'",
        'shell_family': 'powershell',
        'process_cwd': r'D:\projects\G3KU',
        'workspace_root': r'D:\projects\G3KU',
    }
    monkeypatch.setattr(shell_module, 'resolve_project_environment', lambda **kwargs: dict(fake_payload))
    monkeypatch.setenv('PATH', r'C:\Windows\System32')
    tool = ExecTool(path_append=r'D:\extra\bin')

    env = tool._build_subprocess_env(runtime={'session_key': 'web:shared'}, cwd=r'D:\projects\G3KU')

    assert env['PROJECT_PYTHON'] == fake_payload['project_python']
    assert env['PROJECT_PYTHON_HINT'] == fake_payload['project_python_hint']
    assert env['PROJECT_SCRIPTS_DIR'] == fake_payload['project_scripts_dir']
    assert env['G3KU_PROJECT_PYTHON'] == fake_payload['project_python']
    assert env['VIRTUAL_ENV'] == fake_payload['project_virtual_env']
    assert env['G3KU_TMP_DIR'].endswith('temp')
    assert env['G3KU_EXTERNAL_TOOLS_DIR'].endswith('externaltools')
    assert env['PATH'].split(os.pathsep)[:4] == [
        r'C:\Python314',
        r'C:\Python314\Scripts',
        r'D:\extra\bin',
        r'C:\Windows\System32',
    ]


def test_exec_tool_builds_subprocess_env_with_managed_temp_and_externaltools(tmp_path) -> None:
    tool = ExecTool(workspace_root=str(tmp_path))

    env = tool._build_subprocess_env(
        runtime={'session_key': 'web:shared', 'temp_dir': str(tmp_path / 'legacy-temp')},
        cwd=str(tmp_path),
    )

    assert env['G3KU_TMP_DIR'] == str(tmp_path / 'temp')
    assert env['G3KU_TEMP_DIR'] == str(tmp_path / 'temp')
    assert env['G3KU_EXTERNAL_TOOLS_DIR'] == str(tmp_path / 'externaltools')
    assert env['G3KU_RUNTIME_TEMP_DIR'] == str(tmp_path / 'legacy-temp')
    assert env['TMP'] == str(tmp_path / 'temp')
    assert env['TEMP'] == str(tmp_path / 'temp')
    assert (tmp_path / 'temp').is_dir()
    assert (tmp_path / 'externaltools').is_dir()


def test_exec_tool_builds_subprocess_env_sets_pythonioencoding_on_windows(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)
    tool = ExecTool(workspace_root=str(tmp_path))

    env = tool._build_subprocess_env(runtime={'session_key': 'web:shared'}, cwd=str(tmp_path))

    assert env['PYTHONIOENCODING'] == 'utf-8'


def test_exec_tool_uses_task_temp_dir_for_default_cwd_and_env(tmp_path) -> None:
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    task_temp_dir = workspace / 'temp' / 'tasks' / 'task_abc'
    tool = ExecTool(workspace_root=str(workspace))

    cwd = tool._resolve_cwd(None, runtime={'task_temp_dir': str(task_temp_dir)})
    env = tool._build_subprocess_env(
        runtime={'session_key': 'web:shared', 'task_temp_dir': str(task_temp_dir)},
        cwd=str(task_temp_dir),
    )

    assert cwd == str(task_temp_dir)
    assert env['G3KU_TMP_DIR'] == str(task_temp_dir)
    assert env['G3KU_TEMP_DIR'] == str(task_temp_dir)
    assert env['G3KU_RUNTIME_TEMP_DIR'] == str(task_temp_dir)
    assert env['TMP'] == str(task_temp_dir)
    assert env['TEMP'] == str(task_temp_dir)
    assert env['TMPDIR'] == str(task_temp_dir)
    assert task_temp_dir.is_dir()


def test_exec_tool_resolves_anchor_tokens_in_working_dir(tmp_path) -> None:
    """锚点写法的可用面由解析器决定：filesystem 道展开，exec 也必须展开——同一个参数名
    不允许在两条车道有两种含义。"""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    task_temp_dir = workspace / 'temp' / 'tasks' / 'task_abc'
    tool = ExecTool(workspace_root=str(workspace))
    runtime = {'task_temp_dir': str(task_temp_dir)}

    assert tool._resolve_cwd('{workspace}', runtime=runtime) == str(workspace)
    assert tool._resolve_cwd('{temp}', runtime=runtime) == str(task_temp_dir)
    assert tool._resolve_cwd('{temp}/sub', runtime=runtime) == str(task_temp_dir / 'sub')


@pytest.mark.asyncio
async def test_exec_tool_reports_unavailable_anchor_token(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setattr(shell_module, 'model_data_root', lambda: None)
    tool = ExecTool(workspace_root=str(workspace))

    payload = json.loads(await tool.execute(command='echo hi', working_dir='{data}'))

    assert payload['status'] == 'error'
    assert '{data} is not available' in payload['error']


def test_exec_tool_policy_errors_reference_task_temp_dir(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    task_temp_dir = workspace / 'temp' / 'tasks' / 'task_abc'
    monkeypatch.setattr(ExecTool, '_system_temp_roots', staticmethod(lambda: [tmp_path / 'system-temp']))
    tool = ExecTool(workspace_root=str(workspace))

    error = tool._enforce_command_path_policy(
        command='Invoke-WebRequest https://example.com -OutFile "$env:TEMP\\demo.txt"',
        cwd=str(task_temp_dir),
        runtime={'task_temp_dir': str(task_temp_dir)},
    )

    assert error is not None
    assert str(task_temp_dir) in error


def test_exec_tool_blocks_downloads_outside_managed_dirs(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setattr(ExecTool, '_system_temp_roots', staticmethod(lambda: [tmp_path / 'system-temp']))
    tool = ExecTool(workspace_root=str(workspace))

    error = tool._enforce_command_path_policy(
        command='curl -L https://example.com/tool.zip -o tool.zip',
        cwd=str(workspace),
    )

    assert error is not None
    assert str(tool._temp_root()) in error
    assert str(workspace / 'externaltools') in error


def test_exec_tool_allows_downloads_when_target_is_temp(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setattr(ExecTool, '_system_temp_roots', staticmethod(lambda: [tmp_path / 'system-temp']))
    tool = ExecTool(workspace_root=str(workspace))

    error = tool._enforce_command_path_policy(
        command=r'curl -L https://example.com/tool.zip -o .\temp\tool.zip',
        cwd=str(workspace),
    )

    assert error is None


def test_exec_tool_blocks_install_payloads_under_tools_directory(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setattr(ExecTool, '_system_temp_roots', staticmethod(lambda: [tmp_path / 'system-temp']))
    tool = ExecTool(workspace_root=str(workspace))

    error = tool._enforce_command_path_policy(
        command=r'git clone https://example.com/demo.git .\tools\demo',
        cwd=str(workspace),
    )

    assert error is not None
    assert 'registration-only' in error.lower()


def test_exec_tool_blocks_global_tool_install_commands(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setattr(ExecTool, '_system_temp_roots', staticmethod(lambda: [tmp_path / 'system-temp']))
    tool = ExecTool(workspace_root=str(workspace))

    error = tool._enforce_command_path_policy(
        command='winget install Git.Git',
        cwd=str(workspace),
    )

    assert error is not None
    assert 'global tool installs are blocked' in error.lower()


def test_exec_tool_readonly_error_uses_expanded_guidance_template() -> None:
    error = ExecTool._readonly_error("$checks = @('a'); $result = foreach ($c in $checks) { $c }")

    assert error.startswith('Error: exec is a read-only tool. The command was blocked.')
    assert 'Detected syntax that may lead to non-read-only behavior' in error
    assert 'If this is a read-only operation, rewrite it as a single pipeline expression' in error
    assert 'avoid intermediate variables or use a different tool' in error
    assert '`filesystem_write`, `filesystem_edit`, `filesystem_delete`, or `filesystem_propose_patch`' in error


@pytest.mark.parametrize(
    'command',
    [
        'Get-Content notes.txt\nremove-item notes.txt',
        'ls\r\nrm -rf build',
        'cat a\n  mkdir new-dir',
        'echo one\n\techo two\nadd-content log.txt -value x',
    ],
)
def test_exec_tool_readonly_gate_treats_newline_as_statement_start(command: str) -> None:
    assert ExecTool()._enforce_read_only_command(command) is not None


@pytest.mark.asyncio
async def test_exec_tool_blocks_newline_separated_mutation_without_spawning(
    tmp_path,
    monkeypatch,
) -> None:
    calls: list[list] = []

    async def _fake_create_subprocess_exec(*args, **kwargs):
        calls.append(list(args))
        raise AssertionError('subprocess must not start')

    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)
    tool = ExecTool(workspace_root=str(tmp_path), execution_mode_default='governed')

    payload = json.loads(
        await tool.execute(
            command='Get-Content notes.txt\nremove-item notes.txt',
            __g3ku_runtime={'session_key': 'web:shared'},
        )
    )

    assert payload['status'] == 'error'
    assert 'read-only tool' in payload['error']
    assert calls == []


@pytest.mark.asyncio
async def test_exec_tool_makes_python_available_from_project_environment_on_windows(monkeypatch) -> None:
    if os.name != 'nt':
        pytest.skip('Windows-only regression test')

    tool = ExecTool()
    monkeypatch.setenv('PATH', '')
    payload = json.loads(
        await tool.execute(
            command='python -c "import sys; print(sys.executable)"',
            __g3ku_runtime={'session_key': 'web:shared'},
        )
    )

    assert payload['status'] == 'success'
    assert payload['exit_code'] == 0


@pytest.mark.asyncio
async def test_exec_tool_defaults_to_full_access_and_skips_guarded_commands(monkeypatch) -> None:
    """没有持久化记录、也没有显式设置时，exec 走全权限默认档，exec 侧护栏不生效。"""

    class _StubProcess:
        returncode = 0

        async def communicate(self):
            return (b'ok\n', b'')

        async def wait(self):
            return 0

        def kill(self):
            return None

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StubProcess()

    tool = ExecTool()

    assert tool._resolve_execution_mode() == 'full_access'

    monkeypatch.setattr(tool, '_enforce_read_only_command', lambda command: 'blocked by governed mode')
    monkeypatch.setattr(tool, '_enforce_command_path_policy', lambda command, cwd, runtime=None: 'blocked by path policy')
    monkeypatch.setattr(tool, '_guard_command', lambda command, cwd: 'blocked by safety guard')
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)

    payload = json.loads(await tool.execute(command='echo ok', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'success'
    assert payload['exit_code'] == 0


@pytest.mark.asyncio
async def test_exec_tool_explicit_governed_mode_still_blocks_guarded_commands(monkeypatch) -> None:
    """显式声明 governed（配置或管理端回切）时，exec 侧护栏照旧生效。"""

    tool = ExecTool(execution_mode_default='governed')

    assert tool._resolve_execution_mode() == 'governed'

    monkeypatch.setattr(tool, '_enforce_read_only_command', lambda command: 'blocked by governed mode')
    monkeypatch.setattr(tool, '_enforce_command_path_policy', lambda command, cwd, runtime=None: None)
    monkeypatch.setattr(tool, '_guard_command', lambda command, cwd: None)

    payload = json.loads(await tool.execute(command='echo ok', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'error'
    assert payload['error'] == 'blocked by governed mode'


@pytest.mark.asyncio
async def test_exec_tool_full_access_mode_skips_exec_guardrails(monkeypatch) -> None:
    class _StubProcess:
        returncode = 0

        async def communicate(self):
            return (b'ok\n', b'')

        async def wait(self):
            return 0

        def kill(self):
            return None

    class _Service:
        def get_tool(self, tool_id: str):
            if tool_id != 'exec':
                return None
            return type(
                'ToolRecord',
                (),
                {
                    'tool_id': 'exec',
                    'metadata': {'execution_mode': 'full_access'},
                },
            )()

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StubProcess()

    tool = ExecTool(main_task_service=_Service())

    monkeypatch.setattr(tool, '_enforce_read_only_command', lambda command: 'blocked by governed mode')
    monkeypatch.setattr(tool, '_enforce_command_path_policy', lambda command, cwd, runtime=None: 'blocked by path policy')
    monkeypatch.setattr(tool, '_guard_command', lambda command, cwd: 'blocked by safety guard')
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)

    payload = json.loads(await tool.execute(command='echo ok', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'success'
    assert payload['exit_code'] == 0
    assert payload['head_preview'].strip() == 'ok'


@pytest.mark.asyncio
async def test_exec_tool_windows_decodes_legacy_codepage_output(monkeypatch, tmp_path) -> None:
    class _StubProcess:
        returncode = 1

        async def communicate(self):
            return (b'', '站点经验\n'.encode('gbk'))

        async def wait(self):
            return 1

        def kill(self):
            return None

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StubProcess()

    tool = ExecTool(workspace_root=str(tmp_path))

    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)
    # 同 test_subprocess_text_tool_integration：GBK 字节 + 钉住读它的码页，用例不能跟着
    # 跑它的机器 locale 变结论。
    monkeypatch.setattr(subprocess_text_module, '_oem_encoding', lambda: 'cp936')

    payload = json.loads(await tool.execute(command='python -c "pass"', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'error'
    assert '站点经验' in payload['head_preview']


@pytest.mark.asyncio
async def test_exec_tool_delivers_output_within_budget_whole(monkeypatch, tmp_path) -> None:
    """额度内整篇给：旧形态把同一段正文在 head 与 tail 各发一遍，中间行反而拿不到。"""
    lines = [f'line-{i:03d}' for i in range(10)]
    stdout_text = '\n'.join(lines) + '\n'

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StreamingStubProcess(stdout_chunks=[stdout_text.encode('utf-8')], returncode=0)

    tool = ExecTool(workspace_root=str(tmp_path))

    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)

    rendered = await tool.execute(command='echo ok', __g3ku_runtime={'session_key': 'web:shared'})
    payload = json.loads(rendered)

    assert payload['status'] == 'success'
    assert payload['head_preview'] == stdout_text.strip()
    assert payload['tail_preview'] == ''
    assert payload['output_truncated'] is False
    assert 'output_ref' not in payload
    # 额度必须落在通用外置闸门之下，否则整篇交付会被信封换成 800 字符预览。
    assert len(rendered) <= INLINE_CHAR_LIMIT


@pytest.mark.asyncio
async def test_exec_tool_over_budget_output_is_recoverable_via_envelope(monkeypatch, tmp_path) -> None:
    """超限正文不在 exec 里切：整篇留在载荷里，由统一信封外置并给回 ref，中段仍可取回。

    这条从车道进口喂：工具载荷先过 `externalize_for_message(source_kind="tool_result:exec")`，
    那才是模型真正看到的那一份。
    """
    lines = [f'line-{i:05d}' for i in range(2000)]
    stdout_text = '\n'.join(lines) + '\n'
    assert len(stdout_text) > shell_module._EXEC_INLINE_CHAR_LIMIT

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StreamingStubProcess(stdout_chunks=[stdout_text.encode('utf-8')], returncode=0)

    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    artifact_store = TaskArtifactStore(artifact_dir=tmp_path / 'artifacts', store=store)
    content_store = ContentNavigationService(
        workspace=tmp_path,
        artifact_store=artifact_store,
        artifact_lookup=artifact_store,
    )
    tool = ExecTool(workspace_root=str(tmp_path), content_store=content_store)

    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)

    try:
        rendered = await tool.execute(
            command='echo ok',
            __g3ku_runtime={'session_key': 'web:shared', 'task_id': 'task:exec-size', 'node_id': 'node:exec-size'},
        )
        payload = json.loads(rendered)
        assert payload['status'] == 'success'
        assert payload['output_truncated'] is True
        # exec 自己不再切割：正文整篇留在载荷里，切割与外置归统一信封。
        assert 'line-01999' in payload['head_preview']

        message_content = content_store.externalize_for_message(
            rendered,
            runtime={'task_id': 'task:exec-size', 'node_id': 'node:exec-size'},
            display_name='tool:exec',
            source_kind='tool_result:exec',
            compact=True,
            delivery_metadata={'tool_status': 'success', 'invocation_text': 'exec(echo ok)'},
        )
        envelope = parse_content_envelope(message_content)
        assert envelope is not None, '超限载荷必须被外置成信封'
        assert f'content_open(ref="{envelope.ref}")' in envelope.summary
        opened = content_store.open(ref=envelope.ref, start_line=1, end_line=2000)
        assert 'line-01000' in str(opened.get('excerpt') or '')
    finally:
        store.close()


@pytest.mark.asyncio
async def test_exec_tool_streaming_reader_keeps_output_bounded(monkeypatch, tmp_path) -> None:
    stdout_chunks = [
        b'first-line\n',
        b'middle-line\n' * 10000,
        b'last-line\n',
    ]

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StreamingStubProcess(stdout_chunks=stdout_chunks, returncode=0)

    tool = ExecTool(workspace_root=str(tmp_path))

    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)

    payload = json.loads(await tool.execute(command='echo ok', __g3ku_runtime={'session_key': 'web:shared'}))

    assert payload['status'] == 'success'
    # 捕获环之外的正文不再被切成 head/tail：头环与尾环拼成一份正文整体交付，
    # 中段确实未保留时由标记说出来。
    assert payload['head_preview'].startswith('first-line')
    assert 'last-line' in payload['head_preview']
    assert '中段未保留' in payload['head_preview']
    assert payload['tail_preview'] == ''
    assert payload['stdout_truncated'] is True
    assert payload['output_truncated'] is True
    assert payload['stdout_captured_bytes'] > 0


def test_exec_tool_model_description_is_mode_invariant() -> None:
    """`tools[]` 是钉住整表，exec 说明不承载 mode/授权：权威只在运行时合同。"""

    def _tool(mode: str) -> ExecTool:
        class _Service:
            def get_tool(self, tool_id: str):
                if tool_id != 'exec':
                    return None
                return type(
                    'ToolRecord',
                    (),
                    {
                        'tool_id': 'exec',
                        'metadata': {'execution_mode': mode},
                    },
                )()

        return ExecTool(main_task_service=_Service())

    governed = _tool('governed')
    full_access = _tool('full_access')

    assert governed.model_description == full_access.model_description
    description = governed.model_description
    # 模型可见描述只有一份来源：`tools/exec/resource.yaml` 的 description。类里另写一句
    # （此前那句带 `exec_runtime_policy`）在单源化后被忽略并记 drift，所以这里比对清单原文，
    # 而不是钉类文本；权威仍然在头部合同段 `exec_runtime_policy`，不在 `tools[]` 的说明里。
    manifest_description = next(
        line.split(':', 1)[1].strip()
        for line in (
            Path(__file__).resolve().parents[2] / 'tools' / 'exec' / 'resource.yaml'
        ).read_text(encoding='utf-8').splitlines()
        if line.startswith('description:')
    )
    assert description == manifest_description
    assert 'exec_runtime_policy' not in description
    for forbidden in (
        'full_access',
        'governed',
        'allowed_roles',
        'without exec-side guardrails',
        'with exec-side guardrails',
    ):
        assert forbidden not in description
    # 切模式的行为仍然生效，只是不再由 `tools[]` 的说明文字承载。
    assert governed._resolve_execution_mode() == 'governed'
    assert full_access._resolve_execution_mode() == 'full_access'


@pytest.mark.asyncio
async def test_exec_tool_bounds_post_exit_drain_and_kills_lingering_tree(monkeypatch, tmp_path) -> None:
    """② 进程已退出但孙进程吊住输出管道：排空必须有界、到点杀树、返回部分输出 + 提示。"""

    class _HangAfterFirstStream:
        def __init__(self, first: bytes) -> None:
            self._first = first
            self._sent = False

        async def read(self, _n: int = -1) -> bytes:
            if not self._sent:
                self._sent = True
                return self._first
            # 模拟孙进程持有管道写端、迟迟不到 EOF；被 cancel 时抛 CancelledError 由 _capture_stream 兜住。
            await asyncio.sleep(3600)
            return b''

    class _StubProcess:
        returncode = 0

        def __init__(self) -> None:
            self.stdout = _HangAfterFirstStream(b'partial-output\n')
            self.stderr = _ChunkedStream([])

        async def communicate(self):
            raise MemoryError('communicate should not be used here')

        async def wait(self):
            return 0

        def kill(self):
            return None

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StubProcess()

    killed: list[object] = []
    monkeypatch.setattr(shell_module, 'kill_process_tree', lambda proc: killed.append(proc))
    monkeypatch.setattr(shell_module, '_POST_EXIT_DRAIN_GRACE_SECONDS', 0.1)
    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)

    tool = ExecTool(workspace_root=str(tmp_path))
    started = time.monotonic()
    payload = json.loads(
        await tool.execute(command='start-background-driver', __g3ku_runtime={'session_key': 'web:shared'})
    )
    elapsed = time.monotonic() - started

    # 排空有界：不再无限吊住（grace 0.1s + 收尾开销）
    assert elapsed < 3.0
    # 到点杀掉残留进程树释放管道
    assert killed, 'drain timeout must kill the lingering process tree'
    # 已抢救的部分输出仍在
    assert 'partial-output' in (payload.get('head_preview', '') + payload.get('tail_preview', ''))
    # 反应式指引：告诉模型要常驻就 detach + 重定向到文件
    notes = ' '.join(payload.get('notes') or [])
    assert 'detach' in notes or '后台' in notes


@pytest.mark.asyncio
async def test_exec_tool_timeout_reports_swept_process_tree(monkeypatch, tmp_path) -> None:
    """超时整树终止时，工具结果要写明被一起收走的分离后代，并导流到 background。"""
    from g3ku.utils.process_tree import ProcessTreeKillResult

    class _TimeoutStubProcess:
        returncode = None
        pid = 4321

        def __init__(self) -> None:
            self.stdout = _ChunkedStream([])
            self.stderr = _ChunkedStream([])
            self.killed = asyncio.Event()

        async def communicate(self):
            raise MemoryError('communicate should not be used here')

        async def wait(self):
            await self.killed.wait()
            return -9

        def kill(self):
            self.returncode = -9
            self.killed.set()

    process = _TimeoutStubProcess()

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return process

    def _fake_kill_checked(proc):
        proc.kill()
        return ProcessTreeKillResult(
            initiated=True,
            terminated=True,
            descendant_total=2,
            descendants=[
                {'pid': 777, 'name': 'python.exe', 'create_time': 1.0},
                {'pid': 888, 'name': 'msedge.exe', 'create_time': 2.0},
            ],
        )

    monkeypatch.setattr(shell_module, 'kill_process_tree_checked', _fake_kill_checked)
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)
    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)

    tool = ExecTool(workspace_root=str(tmp_path))
    payload = json.loads(
        await tool.execute(
            command='python detach_probe.py',
            timeout_seconds=0.05,
            __g3ku_runtime={'session_key': 'web:shared'},
        )
    )

    notes = ' '.join(payload.get('notes') or [])
    assert payload['status'] == 'error'
    assert 'pid=777' in notes and 'python.exe' in notes
    assert 'pid=888' in notes
    assert 'background: true' in notes


def test_swept_process_tree_note_reports_leftovers() -> None:
    from g3ku.utils.process_tree import ProcessTreeKillResult

    note = ExecTool._swept_process_tree_note(
        ProcessTreeKillResult(descendant_leftovers=[99])
    )
    assert 'pid=99' in note
    assert '未确认退出' in note
    assert ExecTool._swept_process_tree_note(ProcessTreeKillResult()) == ''


def test_detached_spawn_note_matches_hand_rolled_patterns() -> None:
    for command in (
        'python -c "subprocess.Popen(x, creationflags=DETACHED_PROCESS)"',
        'Start-Process -FilePath msedge.exe',
        'nohup python watcher.py > out.log 2>&1 &',
        'setsid ./run.sh',
        'schtasks /create /tn watcher /tr "python watcher.py" /sc minute',
    ):
        assert ExecTool._detached_spawn_note(command), command
    assert ExecTool._detached_spawn_note('echo hello') == ''
    assert ExecTool._detached_spawn_note('schtasks /query /tn watcher') == ''


@pytest.mark.asyncio
async def test_exec_tool_guides_detached_spawn_toward_background(tmp_path) -> None:
    tool = ExecTool(workspace_root=str(tmp_path))
    payload = json.loads(
        await tool.execute(
            command='echo Start-Process',
            __g3ku_runtime={'session_key': 'web:shared'},
        )
    )
    notes = ' '.join(payload.get('notes') or [])
    assert 'background: true' in notes


@pytest.mark.asyncio
async def test_exec_tool_plain_command_has_no_detach_guidance(tmp_path) -> None:
    tool = ExecTool(workspace_root=str(tmp_path))
    payload = json.loads(
        await tool.execute(
            command='echo hello',
            __g3ku_runtime={'session_key': 'web:shared'},
        )
    )
    notes = ' '.join(payload.get('notes') or [])
    assert 'background: true' not in notes


@pytest.mark.asyncio
async def test_exec_tool_appends_guidance_on_python_inline_syntax_error(monkeypatch, tmp_path) -> None:
    """(b) `python -c` 引号/转义失败 → 工具结果就地追加「先落 .py 再跑」纠正指引。"""

    class _StubProcess:
        returncode = 1

        def __init__(self) -> None:
            self.stdout = _ChunkedStream([])
            self.stderr = _ChunkedStream([b'  File "<string>", line 1\n    print(\nSyntaxError: invalid syntax\n'])

        async def communicate(self):
            raise MemoryError('communicate should not be used here')

        async def wait(self):
            return 1

        def kill(self):
            return None

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StubProcess()

    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)

    tool = ExecTool(workspace_root=str(tmp_path))
    payload = json.loads(
        await tool.execute(command='python -c "print("', __g3ku_runtime={'session_key': 'web:shared'})
    )

    assert payload['status'] == 'error'
    notes = ' '.join(payload.get('notes') or [])
    assert 'filesystem_write' in notes or '.py' in notes


@pytest.mark.asyncio
async def test_exec_tool_no_python_guidance_when_not_inline_syntax(monkeypatch, tmp_path) -> None:
    """非 `python -c`、或 stderr 无 SyntaxError 时不应误加纠正指引（防噪音）。"""

    class _StubProcess:
        returncode = 1

        def __init__(self) -> None:
            self.stdout = _ChunkedStream([])
            self.stderr = _ChunkedStream([b'command not found\n'])

        async def communicate(self):
            raise MemoryError('communicate should not be used here')

        async def wait(self):
            return 1

        def kill(self):
            return None

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _StubProcess()

    monkeypatch.setattr(shell_module.os, 'name', 'nt', raising=False)
    monkeypatch.setattr(shell_module.asyncio, 'create_subprocess_exec', _fake_create_subprocess_exec)

    tool = ExecTool(workspace_root=str(tmp_path))
    payload = json.loads(
        await tool.execute(command='git status', __g3ku_runtime={'session_key': 'web:shared'})
    )

    assert payload['status'] == 'error'
    assert 'notes' not in payload or not any('filesystem_write' in n for n in payload.get('notes') or [])
