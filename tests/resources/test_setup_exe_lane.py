r"""packaging\setup-run.ps1 decides what Negi-Setup.exe asks install.ps1 to do.

The exe is the adoption channel for devices that already run Negi, so the two
decisions it owns - which folder this device's Negi lives in, and whether this is
an upgrade - are pinned here by running the real script against a stub installer.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SETUP_RUN = REPO_ROOT / "packaging" / "setup-run.ps1"
ISS = REPO_ROOT / "packaging" / "negi.iss"
BUILD_SETUP = REPO_ROOT / "packaging" / "build-setup.ps1"
POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"

STUB_INSTALLER = """
param(
    [string]$Dir,
    [switch]$Upgrade,
    [switch]$NoUninstallEntry,
    [switch]$NoStart,
    [string]$Kit
)
$payload = [ordered]@{
    dir = $Dir
    upgrade = $Upgrade.IsPresent
    no_uninstall_entry = $NoUninstallEntry.IsPresent
    no_start = $NoStart.IsPresent
    kit = $Kit
}
$payload | ConvertTo-Json | Set-Content -LiteralPath $env:NEGI_STUB_OUT -Encoding ascii
exit 3
"""


def _stage(tmp_path: Path) -> tuple[Path, Path, Path]:
    stage = tmp_path / "stage"
    stage.mkdir()
    shutil.copyfile(SETUP_RUN, stage / "setup-run.ps1")
    (stage / "install.ps1").write_text(STUB_INSTALLER, encoding="ascii")
    local = tmp_path / "localappdata"
    (local / "Negi").mkdir(parents=True)
    return stage, local, stage / "setup-run.ps1"


def _run(script: Path, local: Path, out: Path, arguments: list[str]) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "LOCALAPPDATA": str(local), "NEGI_STUB_OUT": str(out)}
    return subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )


def _bound(out: Path) -> dict[str, object]:
    assert out.exists(), "install.ps1 was never called"
    return json.loads(out.read_text(encoding="utf-8"))


def test_existing_checkout_is_upgraded_not_reinstalled(tmp_path: Path) -> None:
    stage, local, script = _stage(tmp_path)
    root = tmp_path / "chosen"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    out = tmp_path / "bound.json"

    result = _run(script, local, out, ["-Dir", str(root), "-Quiet"])

    assert result.returncode == 3, result.stdout + result.stderr
    bound = _bound(out)
    assert bound["dir"] == str(root)
    # Without -Upgrade, install.ps1 leaves the code alone but still rewrites the
    # shortcuts and the stub, so the device reports a successful install while its
    # entry points still launch the old tree.
    assert bound["upgrade"] is True


def test_recorded_root_wins_over_the_wizard_default(tmp_path: Path) -> None:
    stage, local, script = _stage(tmp_path)
    elsewhere = tmp_path / "installed elsewhere"
    elsewhere.mkdir()
    (elsewhere / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (local / "Negi" / "install-root.json").write_text(
        json.dumps({"version": "v2.5.0", "root": str(elsewhere)}), encoding="utf-8"
    )
    untouched = tmp_path / "wizard default"
    untouched.mkdir()
    out = tmp_path / "bound.json"

    _run(script, local, out, ["-Dir", str(untouched), "-Quiet", "-NoUninstallEntry"])

    bound = _bound(out)
    assert bound["dir"] == str(elsewhere)
    assert bound["upgrade"] is True
    assert bound["no_uninstall_entry"] is True


def test_pointer_without_code_under_it_stays_a_fresh_install(tmp_path: Path) -> None:
    # A kept-data uninstall leaves the pointer behind and the code gone; the next
    # install is meant to be a fresh one, not an upgrade of a missing tree.
    stage, local, script = _stage(tmp_path)
    gone = tmp_path / "removed code"
    (local / "Negi" / "install-root.json").write_text(
        json.dumps({"root": str(gone)}), encoding="utf-8"
    )
    target = tmp_path / "fresh"
    target.mkdir()
    out = tmp_path / "bound.json"

    _run(script, local, out, ["-Dir", str(target), "-Quiet"])

    bound = _bound(out)
    assert bound["dir"] == str(target)
    assert bound["upgrade"] is False


def test_kit_is_forwarded_and_nothing_is_auto_discovered(tmp_path: Path) -> None:
    # The wizard unpacks one kit and names it; this script only hands the path on.
    stage, local, script = _stage(tmp_path)
    kit = stage / "negi-kit.zip"
    kit.write_bytes(b"PK\x03\x04")
    out = tmp_path / "bound.json"

    _run(script, local, out, ["-Dir", str(tmp_path / "fresh"), "-Quiet", "-Kit", str(kit)])

    bound = _bound(out)
    assert bound["kit"] == str(kit)

    # An older payload file lying next to the script must not be picked up: a second
    # implicit payload is exactly how an exe stops being offline without anyone noticing.
    (stage / "negi-source.zip").write_bytes(b"PK\x03\x04")
    (stage / "uv.exe").write_bytes(b"MZ")
    out2 = tmp_path / "bound2.json"
    _run(script, local, out2, ["-Dir", str(tmp_path / "fresh"), "-Quiet"])
    assert _bound(out2)["kit"] == ""


def test_setup_never_starts_the_server_inside_the_install_step(tmp_path: Path) -> None:
    # install.ps1 ends by running the web server in the foreground, and a [Run] entry
    # waits for that process to exit: without -NoStart the wizard never reports success
    # and its own postinstall launch entry never runs (measured on the 2.9.0 build -
    # the install sat on "negi_bootstrap.py web" until it was killed).
    stage, local, script = _stage(tmp_path)
    out = tmp_path / "bound.json"

    _run(script, local, out, ["-Dir", str(tmp_path / "fresh"), "-Quiet"])

    assert _bound(out)["no_start"] is True


def test_setup_keeps_a_log_a_user_can_send_back(tmp_path: Path) -> None:
    stage, local, script = _stage(tmp_path)
    out = tmp_path / "bound.json"

    _run(script, local, out, ["-Dir", str(tmp_path / "fresh"), "-Quiet"])

    log = local / "Negi" / "logs" / "setup.log"
    assert log.exists()
    assert "setup start" in log.read_text(encoding="utf-8-sig")


def test_release_gates_exe_upload_on_upgrade_and_rollback_smoke() -> None:
    text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    gate = "Verify previous-version upgrade and failure rollback"
    upload = "Attach the installer to the release"
    assert gate in text
    assert "Upload upgrade smoke logs" in text
    assert "if: failure()" in text
    assert text.index(gate) < text.index(upload)


def test_inno_install_uses_checked_exec_not_run_entry() -> None:
    text = ISS.read_text(encoding="utf-8")
    assert "[Run]" not in text
    assert "CurStepChanged" in text
    assert "ewWaitUntilTerminated" in text
    assert "RaiseException" in text
    assert "start --no-supervise" in text
    assert "previous service launch" in text


def test_wizard_never_hands_redirection_guard_to_its_children() -> None:
    """Inno 6.7.0-6.7.3 let every child process inherit Setup's RedirectionGuard.

    `install.ps1` is such a child and runs uv, which refuses to inspect an interpreter
    behind a junction created by a non-elevated process - including the minor-version
    alias uv itself writes under %APPDATA%\\uv\\python, which is what an online bootstrap
    records in `pyvenv.cfg home`. An upgrade then dies with "os error 448: the path
    contains an untrusted mount point" on a venv that works in every terminal. The
    directive is behind ISPP because compilers before 6.7.0 do not know it, and the
    comment has to keep saying why the line exists - it reads like belt-and-braces.
    """
    text = ISS.read_text(encoding="utf-8")
    setup = text[text.index("[Setup]"):text.index("[Files]")]
    assert "#if VER >= EncodeVer(6,7,0)" in setup
    assert "RedirectionGuard=no" in setup
    assert "os error 448" in text
    assert "6.7.4" in text


def test_rollback_report_separates_restore_from_restart() -> None:
    """Restoring the transaction and restarting the old version are two facts.

    Merged into one Boolean, a healthy rollback whose restart failed was reported as
    "回滚也失败" while the code, `.venv` and `.runtime` were all back in place - the
    operator then reinstalls a device that only needed its service started. Both failure
    branches share one summary function so the install step and the launch check cannot
    describe the same pair of results differently.
    """
    text = ISS.read_text(encoding="utf-8")
    assert "function RollbackLatestTransaction: Boolean" not in text
    assert "RollbackRestored" in text
    assert "RollbackServiceStarted" in text
    assert "Result := Started and (Code = 0)" not in text
    for phrase in ("已回滚旧版，旧服务已恢复运行", "已回滚旧版，但旧服务未能启动", "回滚也失败"):
        assert phrase in text, phrase
    assert text.count("RollbackSummary") == 3  # one declaration, two failure branches
    # 静默模式仍以 4 收场，日志把两个结果分开记下来
    assert "restored=" in text
    assert "service=" in text


def _inno_engine_version(lines: list[str], tmp_path: Path) -> str:
    """Run the shipped parser over the banner ISCC prints. The compiler's own exe carries
    no version resource - measured, FileVersion reads 0.0.0 - so this line is the only
    place the engine version exists."""
    build = BUILD_SETUP.read_text(encoding="utf-8")
    start = build.index("function Get-InnoEngineVersion {")
    body = build[start:build.index("\n}\n", start) + 3]
    script = tmp_path / "engine.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\nSet-StrictMode -Version Latest\n"
        + body
        + "\n$lines = @(\n" + "".join(f"    '{line}'\n" for line in lines) + ")\n"
        + "$v = Get-InnoEngineVersion -Lines $lines\n"
        + "if ($v) { Write-Output ($v -join '.') } else { Write-Output 'none' }\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def test_build_reports_the_inno_compiler_it_compiled_with(tmp_path: Path) -> None:
    build = BUILD_SETUP.read_text(encoding="utf-8")
    assert "Compiler engine version: Inno Setup" in build
    assert "RedirectionGuard=no" in build
    assert "6.7.4" in build
    assert "[build] warning:" in build

    banner = [
        "Inno Setup 6 Command-Line Compiler",
        "Compiler engine version: Inno Setup 6.7.1",
        "   Reading file: C:\\Program Files (x86)\\Inno Setup 6\\ISPPBuiltins.iss",
        "Successful compile (22.750 sec).",
    ]
    assert _inno_engine_version(banner, tmp_path) == "6.7.1"
    # An unparsable banner must skip the advisory, never invent a version.
    assert _inno_engine_version(["Inno Setup 6 Command-Line Compiler"], tmp_path) == "none"


def test_inno_silent_failures_exit_nonzero() -> None:
    # Under /SILENT and /VERYSILENT the exception dialog is suppressed and answered
    # OK, so Setup runs to the end and exits 0 even when the install failed; the
    # failure branch has to end through ExitProcess instead.
    text = (REPO_ROOT / "packaging" / "negi.iss").read_text(encoding="utf-8")
    assert "ExitProcess@kernel32.dll" in text
    assert "ExitProcess(4)" in text
    assert text.index("if WizardSilent then") < text.index("ExitProcess(4)")


def test_runtime_reaper_uses_the_environment_interpreter_first() -> None:
    # The reaper runs `import negi_bootstrap`, so the kit runtime (a bare
    # interpreter without the environment's packages) cannot serve it.
    text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    start = text.index("function Resolve-BootstrapPython")
    candidates = text[start:text.index("$onPath", start)]
    assert candidates.index(".venv\\Scripts\\python.exe") < candidates.index(".runtime\\negi-python")


def test_inno_launch_task_is_explicit() -> None:
    text = (REPO_ROOT / "packaging" / "negi.iss").read_text(encoding="utf-8")
    assert "[Tasks]" in text
    assert 'Name: "launch"' in text
    assert "WizardIsTaskSelected('launch')" in text


def test_setup_log_captures_stdout_stderr_and_exit_code(tmp_path: Path) -> None:
    stage, local, script = _stage(tmp_path)
    (stage / "install.ps1").write_text(
        "param([string]$Dir, [switch]$Upgrade, [switch]$NoUninstallEntry, "
        "[switch]$NoStart, [string]$Kit)\n"
        "Write-Output 'install stdout'\n"
        "[Console]::Error.WriteLine('install stderr')\n"
        "exit 2\n",
        encoding="utf-8",
    )

    result = _run(script, local, tmp_path / "unused.json", ["-Dir", str(tmp_path / "root"), "-Quiet"])

    log = (local / "Negi" / "logs" / "setup.log").read_text(encoding="utf-8-sig")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "install stdout" in log
    assert "install stderr" in log
    assert "installer exit code: 2" in log


def test_setup_repairs_a_module_path_poisoned_by_powershell_7(tmp_path: Path) -> None:
    # Started from a PowerShell 7 prompt, the exe hands Windows PowerShell 5.1 a
    # PSModulePath whose first entry holds PS7's Core-only Microsoft.PowerShell.Utility.
    # 5.1 imports that copy, fails, and auto-loaded cmdlets such as Get-FileHash are
    # then reported as unknown mid-install (measured on the 1.12.1 release gate).
    stage, local, script = _stage(tmp_path)
    (stage / "install.ps1").write_text(
        "param([string]$Dir, [switch]$Upgrade, [switch]$NoUninstallEntry, "
        "[switch]$NoStart, [string]$Kit)\n"
        "$ok = [bool](Get-Command Get-FileHash -ErrorAction SilentlyContinue)\n"
        "Set-Content -LiteralPath $env:NEGI_STUB_OUT -Value $ok -Encoding ascii\n"
        "exit 3\n",
        encoding="utf-8",
    )
    shadow = tmp_path / "ps7" / "Microsoft.PowerShell.Utility"
    shadow.mkdir(parents=True)
    (shadow / "Microsoft.PowerShell.Utility.psd1").write_text(
        "@{\n"
        "    RootModule = 'Microsoft.PowerShell.Utility.dll'\n"
        "    ModuleVersion = '7.0.0'\n"
        "    CompatiblePSEditions = @('Core')\n"
        "    PowerShellVersion = '7.0'\n"
        "    CmdletsToExport = @('Get-FileHash')\n"
        "}\n",
        encoding="utf-8",
    )
    out = tmp_path / "probe.txt"
    env = {
        **os.environ,
        "LOCALAPPDATA": str(local),
        "NEGI_STUB_OUT": str(out),
        "PSModulePath": str(shadow.parent),
    }
    subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
         "-Dir", str(tmp_path / "fresh"), "-Quiet"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )

    assert out.read_text(encoding="utf-8").strip().lower() == "true"


def test_install_repairs_the_same_module_path_at_its_own_entry() -> None:
    # The update lane runs install.ps1 as a child of the web runtime, whose environment
    # can carry the same poisoning when the service was started from a pwsh session.
    text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "$PSVersionTable.PSEdition -eq 'Desktop'" in text
    assert "GetEnvironmentVariable('PSModulePath', 'Machine')" in text


def test_relative_answer_resolves_against_the_caller_cwd(tmp_path: Path) -> None:
    stage, local, script = _stage(tmp_path)
    (tmp_path / "rel-target").mkdir()
    out = tmp_path / "bound.json"
    env = {**os.environ, "LOCALAPPDATA": str(local), "NEGI_STUB_OUT": str(out)}
    subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Dir",
            "rel-target",
            "-Quiet",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )

    assert _bound(out)["dir"] == str(tmp_path / "rel-target")
