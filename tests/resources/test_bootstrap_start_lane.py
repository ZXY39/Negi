import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import negi_bootstrap

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeChild:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.wait_calls = 0

    def poll(self):
        return self.returncode

    def wait(self):
        self.wait_calls += 1
        return self.returncode or 0


def _patch_env(monkeypatch, config=None):
    monkeypatch.setattr(negi_bootstrap, 'os', SimpleNamespace(
        name=os.name, environ={}, chdir=lambda _path: None
    ))
    monkeypatch.setattr(negi_bootstrap, '_ensure_venv', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_ensure_project_installed', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_rotate_runtime_console_log', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: dict(config or {}))
    # 委托修复读的是真实 marker 与真实外部解释器；main() 的车道测试不测它，隔离掉。
    monkeypatch.setattr(negi_bootstrap, '_delegate_env_repair', lambda args: None)


def test_uv_probe_falls_back_to_the_installer_locations(monkeypatch, tmp_path) -> None:
    # astral 安装器把 uv 写进 ~/.local/bin 再追加用户 PATH，而 PATH 变更对已经开着的终端
    # 不可见；只认 which 会让新装设备的首启停在「No usable package installer」。
    # 兜底候选必须与 install.ps1 / install.sh 的 Get-UvCommand 一致。
    fake_home = tmp_path / "home"
    expected = fake_home / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    expected.parent.mkdir(parents=True)
    expected.write_text("")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    assert negi_bootstrap._uv_executable() == str(expected)

    # 两处都没有才是真的没有：仍回 None，让终止横幅照原样说清缺什么。
    missing = tmp_path / "empty"
    monkeypatch.setenv("HOME", str(missing))
    monkeypatch.setenv("USERPROFILE", str(missing))
    assert negi_bootstrap._uv_executable() is None


def test_port_override_reads_all_three_shapes() -> None:
    assert negi_bootstrap._port_override(['web', '--port', '9000']) == 9000
    assert negi_bootstrap._port_override(['web', '-p', '9001']) == 9001
    assert negi_bootstrap._port_override(['web', '--port=9002']) == 9002
    assert negi_bootstrap._port_override(['web']) is None
    assert negi_bootstrap._port_override(['web', '--port', 'abc']) is None


def test_web_bind_port_prefers_the_port_being_forwarded(monkeypatch) -> None:
    # 探针盯的必须是子进程真正要绑的端口：只看 config 会让非默认端口在
    # 服务正常的情况下报「启动失败」。
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {'web': {'port': 18790}})
    assert negi_bootstrap._web_bind_port(9000) == 9000
    assert negi_bootstrap._web_bind_port() == 18790
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {})
    assert negi_bootstrap._web_bind_port() == negi_bootstrap.DEFAULT_WEB_PORT


def test_hidden_flag_is_consumed_not_forwarded() -> None:
    args, hidden = negi_bootstrap._take_hidden_flag(['--hidden', '--port', '9000'])
    assert hidden is True
    assert args == ['--port', '9000']


def test_start_opens_browser_without_spawning_when_ready(monkeypatch) -> None:
    opened = []
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {'web': {'port': 18790}})
    monkeypatch.setattr(negi_bootstrap, '_probe_web_ready', lambda port: True)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda url: opened.append(url) or True)

    def _no_spawn(*_args, **_kwargs):
        raise AssertionError('must not start a second server while one already answers')

    monkeypatch.setattr(negi_bootstrap, '_spawn_web_runtime', _no_spawn)

    assert negi_bootstrap._run_start([]) == 0
    assert opened == ['http://127.0.0.1:18790/']


def test_start_binds_the_url_to_loopback_even_when_config_binds_all(monkeypatch) -> None:
    opened = []
    monkeypatch.setattr(
        negi_bootstrap, '_load_bootstrap_config', lambda: {'web': {'host': '0.0.0.0', 'port': 18790}}
    )
    monkeypatch.setattr(negi_bootstrap, '_probe_web_ready', lambda port: True)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda url: opened.append(url) or True)

    assert negi_bootstrap._run_start([]) == 0
    assert opened == ['http://127.0.0.1:18790/']


def test_cold_start_detaches_so_the_window_can_close(monkeypatch) -> None:
    # 他要求的语义：敲 `negi` 起的服务不依附这个终端，关掉窗口项目照跑。web 子进程
    # 始终是脱离态（hidden=True）；start 默认还带监督（见下两条），关窗口杀的是监督
    # 进程、子进程照跑。
    spawned = {}
    opened = []
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {})
    monkeypatch.setattr(negi_bootstrap, '_probe_web_ready', lambda port: False)
    monkeypatch.setattr(negi_bootstrap, '_open_runtime_console_log_stream', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda url: opened.append(url) or True)
    monkeypatch.setattr(negi_bootstrap, '_wait_for_web_ready', lambda child, port: True)

    def _capture(args, *, hidden, console_log_stream):
        spawned['args'] = list(args)
        spawned['hidden'] = hidden
        return _FakeChild()

    monkeypatch.setattr(negi_bootstrap, '_spawn_web_runtime', _capture)

    assert negi_bootstrap._run_start(['--port', '9555']) == 0
    assert spawned['args'] == ['web', '--port', '9555']
    assert spawned['hidden'] is True
    assert opened == ['http://127.0.0.1:9555/']


def _patch_cold_start(monkeypatch, child):
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {})
    monkeypatch.setattr(negi_bootstrap, '_probe_web_ready', lambda port: False)
    monkeypatch.setattr(negi_bootstrap, '_open_runtime_console_log_stream', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda _url: True)
    monkeypatch.setattr(negi_bootstrap, '_wait_for_web_ready', lambda child, port: True)
    monkeypatch.setattr(negi_bootstrap, '_spawn_web_runtime', lambda args, **kwargs: child)


def test_start_supervises_the_child_by_default(monkeypatch) -> None:
    # 图标/自启/手敲 start 默认带崩溃重生：监督循环会 wait 子进程（假子进程退 0 即收工）。
    child = _FakeChild(returncode=0)
    _patch_cold_start(monkeypatch, child)

    assert negi_bootstrap._run_start(['--port', '9557']) == 0
    assert child.wait_calls >= 1, "default start must supervise (wait on the child), not fire-and-forget"


def test_no_supervise_flag_restores_fire_and_forget(monkeypatch) -> None:
    child = _FakeChild(returncode=0)
    _patch_cold_start(monkeypatch, child)

    assert negi_bootstrap._run_start(['--no-supervise', '--port', '9558']) == 0
    assert child.wait_calls == 0, "--no-supervise detaches without waiting on the child"


def test_no_browser_flag_starts_the_server_without_touching_a_browser(monkeypatch) -> None:
    """登录自启登记跑的就是这一格：起服务，但不替操作员开一个页签。"""
    spawned = {}
    opened = []
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {})
    monkeypatch.setattr(negi_bootstrap, '_probe_web_ready', lambda port: False)
    monkeypatch.setattr(negi_bootstrap, '_open_runtime_console_log_stream', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda url: opened.append(url) or True)
    monkeypatch.setattr(negi_bootstrap, '_wait_for_web_ready', lambda child, port: True)

    def _capture(args, *, hidden, console_log_stream):
        spawned['args'] = list(args)
        return _FakeChild()

    monkeypatch.setattr(negi_bootstrap, '_spawn_web_runtime', _capture)

    assert negi_bootstrap._run_start(['--no-browser']) == 0
    assert spawned['args'] == ['web']
    assert opened == []


def test_no_browser_flag_also_holds_when_a_server_already_answers(monkeypatch) -> None:
    opened = []
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {'web': {'port': 18790}})
    monkeypatch.setattr(negi_bootstrap, '_probe_web_ready', lambda port: True)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda url: opened.append(url) or True)

    assert negi_bootstrap._run_start(['--no-browser']) == 0
    assert opened == []


def test_start_still_consumes_the_hidden_flag_of_older_shortcuts(monkeypatch) -> None:
    spawned = {}
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {})
    monkeypatch.setattr(negi_bootstrap, '_probe_web_ready', lambda port: False)
    monkeypatch.setattr(negi_bootstrap, '_open_runtime_console_log_stream', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda _url: True)
    monkeypatch.setattr(negi_bootstrap, '_wait_for_web_ready', lambda child, port: True)
    monkeypatch.setattr(
        negi_bootstrap,
        '_spawn_web_runtime',
        lambda args, **kwargs: (spawned.update(args=list(args)), _FakeChild())[1],
    )

    assert negi_bootstrap._run_start(['--hidden', '--port', '9556']) == 0
    assert '--hidden' not in spawned['args']
    assert spawned['args'] == ['web', '--port', '9556']


def test_hidden_start_returns_without_waiting_for_the_server(monkeypatch) -> None:
    child = _FakeChild()
    monkeypatch.setattr(negi_bootstrap, '_open_runtime_console_log_stream', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_spawn_web_runtime', lambda *_a, **_k: child)
    monkeypatch.setattr(negi_bootstrap, '_wait_for_web_ready', lambda _child, _port: True)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda _url: True)

    assert negi_bootstrap._launch_web(['web'], port=9000, open_browser=True, hidden=True) == 0
    assert child.wait_calls == 0


def test_foreground_start_waits_for_the_server_to_exit(monkeypatch) -> None:
    child = _FakeChild(returncode=3)
    monkeypatch.setattr(negi_bootstrap, '_open_runtime_console_log_stream', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_spawn_web_runtime', lambda *_a, **_k: child)
    monkeypatch.setattr(negi_bootstrap, '_wait_for_web_ready', lambda _child, _port: True)

    assert negi_bootstrap._launch_web(['web'], port=9000, open_browser=False, hidden=False) == 3
    assert child.wait_calls == 1


def test_failed_start_reports_the_failure_and_opens_nothing(monkeypatch) -> None:
    opened = []
    monkeypatch.setattr(negi_bootstrap, '_open_runtime_console_log_stream', lambda: None)
    monkeypatch.setattr(negi_bootstrap, '_spawn_web_runtime', lambda *_a, **_k: _FakeChild(returncode=1))
    monkeypatch.setattr(negi_bootstrap, '_wait_for_web_ready', lambda _child, _port: False)
    monkeypatch.setattr(negi_bootstrap, '_open_browser', lambda url: opened.append(url) or True)

    assert negi_bootstrap._launch_web(['web'], port=9000, open_browser=True, hidden=False) == 1
    assert opened == []


def test_spawned_child_keeps_the_cmdline_shape_the_reaper_matches(monkeypatch) -> None:
    captured = {}

    class _Popen:
        def __init__(self, argv, **kwargs):
            captured['argv'] = list(argv)
            captured['kwargs'] = kwargs

    monkeypatch.setattr(negi_bootstrap.subprocess, 'Popen', _Popen)

    negi_bootstrap._spawn_web_runtime(['web', '--port', '9000'], hidden=True, console_log_stream=None)

    assert captured['argv'][1:4] == ['-m', 'g3ku', 'web']
    if os.name == 'nt':
        # 后台化必须用 CREATE_NO_WINDOW，不能是 DETACHED_PROCESS：venv 的 python.exe
        # 是重定向器（实测启动 PID != 运行 PID），真解释器是它的子进程。父进程完全没有
        # 控制台时，Windows 会给那个子进程新建一个可见控制台——而它就是服务本身，
        # 用户关掉"多出来的黑窗"等于杀掉 Negi。
        flags = captured['kwargs']['creationflags']
        assert flags == subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        assert not flags & subprocess.DETACHED_PROCESS
    else:
        assert captured['kwargs']['start_new_session'] is True


def test_main_defaults_to_the_start_lane(monkeypatch) -> None:
    routed = []
    _patch_env(monkeypatch)
    monkeypatch.setattr(negi_bootstrap, '_run_start', lambda extra: routed.append(extra) or 0)

    assert negi_bootstrap.main([]) == 0
    assert routed == [[]]


def test_main_routes_web_with_its_own_port_and_no_browser(monkeypatch) -> None:
    seen = {}
    _patch_env(monkeypatch)

    def _capture(web_args, *, port, open_browser, hidden, supervise=False):
        seen.update(args=list(web_args), port=port, open_browser=open_browser, hidden=hidden, supervise=supervise)
        return 0

    monkeypatch.setattr(negi_bootstrap, '_launch_web', _capture)
    monkeypatch.setattr(negi_bootstrap, 'reap_existing_runtime_processes', lambda port, **_k: {'remaining': []})
    monkeypatch.setattr(negi_bootstrap, '_wait_port_quiet', lambda port, **_k: True)

    assert negi_bootstrap.main(['web', '--port', '9123']) == 0
    assert seen == {
        'args': ['web', '--port', '9123'],
        'port': 9123,
        'open_browser': False,
        'hidden': False,
        'supervise': False,
    }


def test_main_passes_other_commands_straight_through(monkeypatch) -> None:
    calls = []
    _patch_env(monkeypatch)

    def _run(command, **kwargs):
        calls.append((list(command), kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(negi_bootstrap.subprocess, 'run', _run)

    assert negi_bootstrap.main(['status']) == 0
    assert calls[0][0][1:3] == ['-m', 'g3ku']
    assert calls[0][0][3:] == ['status']


def _call_spans(source: str, needle: str) -> list[str]:
    """Each occurrence of `needle` up to its matching close paren."""
    spans = []
    start = source.find(needle)
    while start != -1:
        depth = 0
        index = start + len(needle) - 1
        while index < len(source):
            char = source[index]
            if char == '(':
                depth += 1
            elif char == ')':
                depth -= 1
                if depth == 0:
                    break
            index += 1
        spans.append(source[start:index + 1])
        start = source.find(needle, index + 1)
    return spans


def test_probe_children_are_quiet_and_the_command_handoff_is_not(monkeypatch) -> None:
    # 探测子进程（版本/依赖检查、uv sync）不许自己开控制台：图标那条的宿主是
    # pythonw，没有可继承的控制台，每个探测都会弹一个黑窗。
    # 但把命令交给 `-m g3ku ...` 那一处必须反过来：实测带上 CREATE_NO_WINDOW 后
    # 子进程拿不到终端句柄，`negi status` / `--version` 会一个字都不输出。
    source = (REPO_ROOT / 'negi_bootstrap.py').read_text(encoding='utf-8')
    spans = _call_spans(source, 'subprocess.run(')
    assert spans, 'expected probe calls in negi_bootstrap.py'
    handoffs = [span for span in spans if '"-m", "g3ku", *args' in span]
    probes = [span for span in spans if '"-m", "g3ku", *args' not in span]
    assert len(handoffs) == 1, handoffs
    assert all('_no_window_flags()' in span for span in probes), probes
    assert '_no_window_flags()' not in handoffs[0]

    captured = {}

    def _fake_run(command, **kwargs):
        captured['kwargs'] = kwargs
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(negi_bootstrap.subprocess, 'run', _fake_run)
    monkeypatch.setattr(negi_bootstrap, '_delegate_env_repair', lambda args: None)
    negi_bootstrap.main(['status'])
    assert 'creationflags' not in captured['kwargs']


def test_probe_helpers_pass_the_flag_at_runtime(monkeypatch) -> None:
    captured = {}

    def _fake_run(command, **kwargs):
        captured['kwargs'] = kwargs
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(negi_bootstrap.subprocess, 'run', _fake_run)
    negi_bootstrap._is_runnable_python(REPO_ROOT / 'negi_bootstrap.py')
    if os.name == 'nt':
        assert captured['kwargs'].get('creationflags') == negi_bootstrap.subprocess.CREATE_NO_WINDOW
    else:
        assert 'creationflags' not in captured['kwargs']


def test_web_bind_default_is_loopback_and_the_container_lane_stays_explicit() -> None:
    """出厂默认只绑回环：管理面没有鉴权依赖，`0.0.0.0` 等于把删任务/改密钥开放给整网段。

    容器车道要对外是它自己显式传 `--host 0.0.0.0`，不靠默认值——所以这个默认改动
    必须同时被钉住"容器那侧仍然显式对外"，否则下次读到默认值的人会以为漏了什么。
    """
    from pathlib import Path

    from g3ku.config.schema import WebConfig

    assert WebConfig().host == "127.0.0.1"
    assert WebConfig().port == 18790

    repo_root = Path(__file__).resolve().parents[2]
    entrypoint = (repo_root / "docker" / "web-entrypoint.sh").read_text(encoding="utf-8")
    assert "--host 0.0.0.0" in entrypoint


# ---------------------------------------------------------------------------
# 入口脚本与旧实例回收：回收从 `start-negi.ps1` 搬进解释器之后，三条入口（.cmd / .ps1 /
# `negi web`）共用同一份语义。.ps1 可能在执行前就被整份拒掉（实测：带低完整性标签的未签名
# 脚本，即使策略是 RemoteSigned 也报 UnauthorizedAccess），那时只有不依赖 PowerShell 的这条道
# 还能起。


def test_entry_switches_are_translated_in_one_place(monkeypatch) -> None:
    monkeypatch.setattr(negi_bootstrap, 'os', SimpleNamespace(
        name=os.name, environ={'G3KU_PROMPT_TRACE': '1', 'G3KU_WEB_KEEP_WORKER': '1'}, chdir=lambda _p: None
    ))

    args, want_browser, wants_help = negi_bootstrap._apply_web_entry_flags([
        '-BindHost', '0.0.0.0', '-Port', '9123', '-OpenBrowser', '-PromptLog', '-KeepWorker', '-Reload',
    ])

    assert wants_help is False
    assert want_browser is True
    # 交给 `python -m g3ku web` 的必须是 CLI 形状；PowerShell 形状只活在入口脚本那一段。
    assert args == ['--host', '0.0.0.0', '--port', '9123', '--reload']
    assert negi_bootstrap.os.environ['G3KU_PROMPT_TRACE'] == '1'
    assert negi_bootstrap.os.environ['G3KU_WEB_KEEP_WORKER'] == '1'

    # 没给开关时两个变量要被清掉：子进程继承的是这一份环境，留着就是"这次没要求却还在记提示词"。
    plain_args, plain_browser, _ = negi_bootstrap._apply_web_entry_flags(['--port', '9124'])
    assert plain_args == ['--port', '9124']
    assert plain_browser is False
    assert 'G3KU_PROMPT_TRACE' not in negi_bootstrap.os.environ
    assert 'G3KU_WEB_KEEP_WORKER' not in negi_bootstrap.os.environ


def test_entry_help_prints_usage_without_touching_the_port(monkeypatch) -> None:
    _patch_env(monkeypatch)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError('help must not reap instances or bind anything')

    monkeypatch.setattr(negi_bootstrap, 'reap_existing_runtime_processes', _forbidden)
    monkeypatch.setattr(negi_bootstrap, '_launch_web', _forbidden)

    assert negi_bootstrap.main(['web', '-Help']) == 0


def test_port_override_prefers_the_last_occurrence() -> None:
    # `start-negi.cmd` 把默认端口写在前面、操作员的追在后面；取第一次会让回收与就绪探测
    # 盯着默认端口，而服务实际绑在自定义端口上，看着就像"起不来"。
    assert negi_bootstrap._port_override(['web', '--port', '18790', '--port', '9555']) == 9555


def test_reaper_matches_all_three_shapes_but_only_this_checkout() -> None:
    root = str(negi_bootstrap.PROJECT_ROOT)
    assert negi_bootstrap._runtime_cmdline_is_managed(f'{root}\\.venv\\Scripts\\python.exe -m g3ku web', root=root)
    assert negi_bootstrap._runtime_cmdline_is_managed(f'{root}/.venv/bin/python -m g3ku worker', root=root)
    assert negi_bootstrap._runtime_cmdline_is_managed(f'{root}/.venv/bin/python negi_bootstrap.py web', root=root)
    # 形状对但别的安装：不收，否则一台机器两个 checkout 会互相杀。
    assert not negi_bootstrap._runtime_cmdline_is_managed(
        'C:\\other\\Negi\\.venv\\bin\\python -m g3ku web', root=root
    )
    assert not negi_bootstrap._runtime_cmdline_is_managed(f'{root}\\.venv\\Scripts\\python.exe -m g3ku status', root=root)


def test_reap_stops_the_old_instance_gracefully_without_killing(monkeypatch) -> None:
    states = [[11, 12], [], [], []]
    calls = []
    monkeypatch.setattr(negi_bootstrap, '_managed_runtime_processes', lambda: list(states.pop(0) if states else []))
    monkeypatch.setattr(negi_bootstrap, '_request_runtime_exit', lambda port, **_k: calls.append(port) or True)

    def _no_kill(pid):
        raise AssertionError(f'graceful exit worked; must not force-kill pid {pid}')

    monkeypatch.setattr(negi_bootstrap, '_terminate_runtime_process', _no_kill)

    lines: list[str] = []
    report = negi_bootstrap.reap_existing_runtime_processes(18790, graceful_timeout=0.2, print_lines=lines)

    assert calls == [18790]
    assert report['found'] == [11, 12]
    assert report['graceful'] is True
    assert report['remaining'] == []
    assert any('Restarting existing Negi' in line for line in lines)


def test_reap_force_kills_only_the_pids_it_asked_to_stop(monkeypatch) -> None:
    # 快照之后新出现的 PID 不动手：那是别人家的（或刚被拉起的）进程，只收拾"我让它退而它没退"的。
    killed = []
    states = [[21, 22], [21, 22, 30], [30], [30]]
    monkeypatch.setattr(negi_bootstrap, '_managed_runtime_processes', lambda: list(states.pop(0) if states else []))
    monkeypatch.setattr(negi_bootstrap, '_request_runtime_exit', lambda port, **_k: False)
    monkeypatch.setattr(negi_bootstrap, '_terminate_runtime_process', lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(negi_bootstrap.time, 'sleep', lambda _s: None)

    lines: list[str] = []
    report = negi_bootstrap.reap_existing_runtime_processes(18790, graceful_timeout=0.0, print_lines=lines)

    assert sorted(killed) == [21, 22]
    assert report['graceful'] is False
    assert report['remaining'] == [30]


def test_reaper_never_targets_the_launcher_ancestor_chain(monkeypatch) -> None:
    # Windows venv redirector -> venv interpreter -> delegated interpreter is three
    # matching Python processes. Protecting only self and direct parent leaves the
    # redirector in the kill list, and taskkill /T then kills the reaper itself.
    monkeypatch.setattr(negi_bootstrap.os, 'getpid', lambda: 100)
    monkeypatch.setattr(negi_bootstrap.os, 'getppid', lambda: 200)
    root = str(negi_bootstrap.PROJECT_ROOT)
    line_end = "\r\n" if os.name == 'nt' else "\n"
    rows = [(100, 200), (200, 300), (300, 999), (400, 888)]
    stdout = ''.join(
        f'{pid} {ppid} python.exe {root}/.venv/Scripts/python.exe {root}/negi_bootstrap.py web' + line_end
        for pid, ppid in rows
    )
    monkeypatch.setattr(
        negi_bootstrap,
        '_run_capture',
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, stdout, ''),
    )
    assert negi_bootstrap._managed_runtime_processes() == [400]

    killed = []
    monkeypatch.setattr(negi_bootstrap, '_request_runtime_exit', lambda _port, **_k: False)
    monkeypatch.setattr(
        negi_bootstrap, '_terminate_runtime_process', lambda pid: killed.append(pid) or True
    )
    monkeypatch.setattr(negi_bootstrap.time, 'sleep', lambda _s: None)

    lines = []
    report = negi_bootstrap.reap_existing_runtime_processes(18790, graceful_timeout=0.0, print_lines=lines)

    assert report['found'] == [400]
    assert killed == [400]
    assert any('candidates=[400]' in line and 'protected=[100, 200, 300, 999]' in line and 'targets=[400]' in line for line in lines)


def test_terminate_refuses_a_protected_ancestor(monkeypatch) -> None:
    monkeypatch.setattr(negi_bootstrap.os, 'getpid', lambda: 100)
    monkeypatch.setattr(negi_bootstrap.os, 'getppid', lambda: 200)
    root = str(negi_bootstrap.PROJECT_ROOT)
    line_end = "\r\n" if os.name == 'nt' else "\n"
    rows = [(100, 200), (200, 300), (300, 999)]
    stdout = ''.join(
        f'{pid} {ppid} python.exe {root}/.venv/Scripts/python.exe {root}/negi_bootstrap.py web' + line_end
        for pid, ppid in rows
    )
    calls = []

    def fake_capture(argv, **_kwargs):
        calls.append(argv)
        if argv[0] == 'taskkill':
            return subprocess.CompletedProcess(argv, 0, '', '')
        return subprocess.CompletedProcess(argv, 0, stdout, '')

    monkeypatch.setattr(negi_bootstrap, '_run_capture', fake_capture)
    monkeypatch.setattr(negi_bootstrap.os, 'kill', lambda *_args: None)

    assert negi_bootstrap._terminate_runtime_process(300) is False
    assert not any(call[0] == 'taskkill' for call in calls)


def test_reap_asks_the_old_port_when_the_operator_changed_the_target_port(monkeypatch) -> None:
    # 回收按 checkout 收、不按端口收：这次换 `-Port 18800` 时旧实例还听在 18790 上。
    # 只打新端口等于没发请求，回收会退化成强杀——那是异常中断，正是优雅退出要避免的形状。
    asked = []
    states = [[11], []]
    monkeypatch.setattr(negi_bootstrap, '_managed_runtime_processes', lambda: list(states.pop(0) if states else []))
    monkeypatch.setattr(negi_bootstrap, '_recorded_runtime_port', lambda: 0)
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {'web': {'port': 18790}})
    monkeypatch.setattr(
        negi_bootstrap, '_request_runtime_exit', lambda port, **_k: asked.append(port) or port == 18790
    )

    def _no_kill(pid):
        raise AssertionError(f'graceful exit worked; must not force-kill pid {pid}')

    monkeypatch.setattr(negi_bootstrap, '_terminate_runtime_process', _no_kill)
    monkeypatch.setattr(negi_bootstrap.time, 'sleep', lambda _s: None)

    report = negi_bootstrap.reap_existing_runtime_processes(18800, graceful_timeout=0.1)

    assert asked == [18800, 18790]
    assert report['graceful'] is True


def test_reap_reads_the_port_the_old_instance_recorded(monkeypatch, tmp_path) -> None:
    # 旧实例启动时会把含端口的回调地址写进 `.g3ku/internal-callback.json`（worker 回传终态用）。
    # 配置还是 18790、旧实例却在 18800 上时，这是唯一能拿到旧端口的读数。
    (tmp_path / '.g3ku').mkdir()
    (tmp_path / '.g3ku' / 'internal-callback.json').write_text(
        json.dumps({'url': 'http://127.0.0.1:18800/api/internal/task-terminal', 'token': 't'}),
        encoding='utf-8',
    )
    monkeypatch.setattr(negi_bootstrap, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(negi_bootstrap, '_load_bootstrap_config', lambda: {'web': {'port': 18790}})

    assert negi_bootstrap._runtime_exit_ports(18790) == [18790, 18800]


def test_reap_does_not_report_a_pid_that_vanished_during_the_kill(monkeypatch) -> None:
    # `taskkill /T` 收父进程时子进程已经跟着走了，排在后面的子 PID 再杀一次会报
    # "找不到进程"；只有**杀完仍活着**才算失败，否则每次重启都刷一行假故障。
    lines: list[str] = []
    states = [[21], [21], []]
    monkeypatch.setattr(negi_bootstrap, '_managed_runtime_processes', lambda: list(states.pop(0) if states else []))
    monkeypatch.setattr(negi_bootstrap, '_request_runtime_exit', lambda _port, **_k: False)
    monkeypatch.setattr(negi_bootstrap, '_terminate_runtime_process', lambda _pid: False)
    monkeypatch.setattr(negi_bootstrap, '_process_exists', lambda _pid: False)
    monkeypatch.setattr(negi_bootstrap.time, 'sleep', lambda _s: None)

    report = negi_bootstrap.reap_existing_runtime_processes(18790, graceful_timeout=0.0, print_lines=lines)

    assert report['forced'] == [21]
    assert report['remaining'] == []
    assert not any('Failed to stop' in line for line in lines)


def test_main_refuses_to_start_when_a_second_instance_would_fight_the_port(monkeypatch) -> None:
    _patch_env(monkeypatch)
    monkeypatch.setattr(
        negi_bootstrap,
        '_launch_web',
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('must not spawn while the port is held')),
    )
    monkeypatch.setattr(
        negi_bootstrap, 'reap_existing_runtime_processes', lambda port, **_k: {'found': [5], 'remaining': [5]}
    )

    assert negi_bootstrap.main(['web']) == 1


def test_the_cmd_entry_recovers_before_python_and_launches_without_the_ps1() -> None:
    """入口契约：未完成事务在 Python 之前处理，启动交接不经 start-negi.ps1。

    `.ps1` 可能在执行前就被整份拒掉（实测：带低完整性标签的未签名脚本，即使策略是
    RemoteSigned 也报 `UnauthorizedAccess`），所以"双击/命令行起不来"必须有第二条道；
    第二条道同时得先收事务，否则旧实例占着端口与新锁，起得来的那个反而是在坏状态上跑。
    """
    cmd = (REPO_ROOT / 'start-negi.cmd').read_text(encoding='utf-8')
    ps1 = (REPO_ROOT / 'start-negi.ps1').read_text(encoding='utf-8')

    # The recovery gate runs first, inline through powershell -Command.
    assert cmd.index('update-transaction.json') < cmd.index('negi_bootstrap.py')
    assert 'rollback_script' in cmd
    assert '-file' not in cmd.lower()
    # The launch handoff stays the direct bootstrap call.
    assert 'negi_bootstrap.py' in cmd and ' web ' in cmd
    for gone in ('Stop-NegiManagedPythonProcesses', 'Assert-StartPreconditions', 'Get-NegiManagedPythonProcesses'):
        assert gone not in ps1, gone
    # 回收只剩解释器一处。
    assert 'reap_existing_runtime_processes' in (REPO_ROOT / 'negi_bootstrap.py').read_text(encoding='utf-8')


def test_uv_sync_keeps_dev_extras_when_present(monkeypatch, tmp_path):
    """不带 --extra dev 的 sync 会把开发机上装好的 pytest/ruff 裁掉。

    实机后果：`uv sync --frozen --extra dev` 装好后跑一次 `negi`，下一轮就
    `No module named pytest`，而 AGENTS.md 要求改码前后跑 lint 与 pytest。
    """
    calls = []
    monkeypatch.setattr(negi_bootstrap, '_marker_matches_current', lambda: False)
    deps = {'ok': False}
    monkeypatch.setattr(negi_bootstrap, '_venv_has_runtime_deps', lambda: deps['ok'])
    monkeypatch.setattr(negi_bootstrap, '_uv_executable', lambda: 'uv')
    monkeypatch.setattr(negi_bootstrap, '_pyproject_fingerprint', lambda: 'fp')
    monkeypatch.setattr(negi_bootstrap, 'BOOTSTRAP_MARKER', tmp_path / 'marker')

    def _fake_run(argv, **kw):
        calls.append(list(argv))
        # The post-sync verification must see a repaired environment, or the lane
        # forces a clean reinstall and then refuses to write the marker.
        deps['ok'] = True

    monkeypatch.setattr(negi_bootstrap, '_run', _fake_run)

    monkeypatch.setattr(negi_bootstrap, '_python_has_module', lambda python, module: module == 'pytest')
    negi_bootstrap._ensure_project_installed()
    assert calls == [['uv', 'sync', '--frozen', '--extra', 'dev']]

    # 装机形态（venv 里没有 pytest）保持原样，不多带 extras。
    calls.clear()
    deps['ok'] = False
    monkeypatch.setattr(negi_bootstrap, '_python_has_module', lambda python, module: False)
    negi_bootstrap._ensure_project_installed()
    assert calls == [['uv', 'sync', '--frozen']]


def test_exit_request_skips_a_port_owned_by_another_checkout(monkeypatch) -> None:
    """默认端口回退不能打到同机另一份 checkout 上。

    2026-12-11 实测：C:\\Negi 重启时自己那台 18791 回了 409，回收按候选端口继续试，
    最后回退到 DEFAULT_WEB_PORT=18790，把同机 G3KU-Agent 的实例优雅关掉了。
    对方 `/api/bootstrap/status` 报的 workspace 不是本 checkout 时，绝不能发退出请求。
    """
    monkeypatch.setattr(
        negi_bootstrap, '_runtime_workspace_on_port', lambda _port: r'C:\other\G3KU-Agent'
    )

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("must not ask another checkout's runtime to exit")

    monkeypatch.setattr(negi_bootstrap.urllib.request, 'urlopen', _forbidden)

    assert negi_bootstrap._request_runtime_exit(18790) is False


def test_exit_request_still_asks_this_checkout(monkeypatch) -> None:
    """本 checkout 的实例照旧发退出请求；`C:\\Negi` 与 `C:/Negi` 这种写法差异不算别人家。"""
    seen = {}

    class _Response:
        status = 200

        def read(self) -> bytes:
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def _fake_urlopen(request, timeout=None):  # noqa: ARG001 - 只关心请求地址
        seen['url'] = getattr(request, 'full_url', str(request))
        return _Response()

    monkeypatch.setattr(
        negi_bootstrap,
        '_runtime_workspace_on_port',
        lambda _port: str(negi_bootstrap.PROJECT_ROOT).replace('\\', '/'),
    )
    monkeypatch.setattr(negi_bootstrap.urllib.request, 'urlopen', _fake_urlopen)

    assert negi_bootstrap._request_runtime_exit(18791) is True
    assert seen['url'].endswith('/api/bootstrap/exit')


def test_exit_request_keeps_old_behavior_when_identity_is_unknown(monkeypatch) -> None:
    """对方不报身份（老版本、或根本不是 Negi）时照发：否则老实例只能退化成强杀。"""
    called = []

    class _Response:
        status = 200

        def read(self) -> bytes:
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def _fake_urlopen(request, timeout=None):  # noqa: ARG001
        called.append(getattr(request, 'full_url', str(request)))
        return _Response()

    monkeypatch.setattr(negi_bootstrap, '_runtime_workspace_on_port', lambda _port: '')
    monkeypatch.setattr(negi_bootstrap.urllib.request, 'urlopen', _fake_urlopen)

    assert negi_bootstrap._request_runtime_exit(18790) is True
    assert called and called[0].endswith('/api/bootstrap/exit')
