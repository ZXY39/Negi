"""The offline lane reuses a `.venv` only when its base interpreter is the kit runtime.

`uv pip install --python .venv\\Scripts\\python.exe` has to inspect the interpreter, and
that means traversing whatever `pyvenv.cfg` records as `home`. An online bootstrap leaves
`home = %APPDATA%\\uv\\python\\cpython-3.12-windows-x86_64-none` - a junction uv created as
an unprivileged process, spelled out to a concrete patch release. A child process that
inherited Setup's RedirectionGuard (Inno 6.7.0-6.7.3) cannot traverse it, so the wizard's
upgrade failed with "os error 448" on a venv that answered every command in a terminal,
while the same release installed cleanly from a fresh venv built on `.runtime\\negi-python`.

These cases run the shipped `Install-OfflineEnvironment` against a fake kit and a fake uv,
so what is asserted is what the function does to a venv, not what its comment claims.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_PS1 = REPO_ROOT / "install.ps1"
POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"

pytestmark = pytest.mark.skipif(
    os.name != "nt" or not POWERSHELL.exists(),
    reason="install.ps1 is the Windows installer; the function is run by Windows PowerShell",
)

HARNESS = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

# The stubs stand in for everything the function reaches outside its own body: a uv that
# only records the command line, an environment builder that never runs, and a venv
# python that need not exist. What stays real is the decision itself.
$global:Steps = New-Object System.Collections.Generic.List[string]
$global:Commands = New-Object System.Collections.Generic.List[string]
function Write-Step { param([string]$Message) $global:Steps.Add($Message) }
function Write-Error { param([string]$Message) throw $Message }
function Clear-LongPathTree {
    param([string]$Path)
    if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Recurse -Force }
}
function Get-UvCommand { return $env:NEGI_FAKE_UV }
function Install-BundledUv { param([string]$Path) return $null }
function Invoke-Checked {
    param([string[]]$Command, [string]$Where)
    $global:Commands.Add((@($Command) -join ' '))
}
function Get-VenvPython { param([string]$Root) return (Join-Path $Root '.venv\Scripts\python.exe') }
"""


def _function_text(name: str) -> str:
    """The shipped function, verbatim. install.ps1 closes every function with `}` in
    column 0, which is where the slice ends."""
    lines = INSTALL_PS1.read_text(encoding="utf-8").splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(f"function {name} {{")), None)
    assert start is not None, f"function {name} is gone from install.ps1"
    for i in range(start + 1, len(lines)):
        if lines[i] == "}":
            return "\n".join(lines[start:i + 1])
    raise AssertionError(f"unterminated {name} in install.ps1")


def _kit(root: Path, interpreter: bool = True) -> tuple[Path, Path]:
    """A kit in the shape `Resolve-OfflineKit` hands over, and an install root with a venv
    already in it (the caller decides what `pyvenv.cfg` says)."""
    kit = root / "kit"
    (kit / "runtime").mkdir(parents=True)
    (kit / "runtime" / "python.exe").write_bytes(b"MZ")
    (kit / "wheels").mkdir()
    (kit / "requirements.kit.txt").write_text("reader==2.0\n", encoding="ascii")
    install_root = root / "installed"
    (install_root / ".venv" / "Scripts").mkdir(parents=True)
    if interpreter:
        (install_root / ".venv" / "Scripts" / "python.exe").write_bytes(b"MZ")
    # A file only a surviving venv can have: the removal is what these cases read.
    (install_root / ".venv" / "installed-package.txt").write_text("keep-me", encoding="ascii")
    return kit, install_root


def _run(tmp_path: Path, home: str | None, interpreter: bool = True) -> tuple[list[str], list[str], Path]:
    kit, install_root = _kit(tmp_path, interpreter)
    if home is not None:
        (install_root / ".venv" / "pyvenv.cfg").write_text(
            f"home = {home}\nimplementation = CPython\nversion_info = 3.12\n", encoding="utf-8"
        )
    script = tmp_path / "run.ps1"
    script.write_text(
        HARNESS
        + _function_text("Install-OfflineEnvironment")
        + "\n"
        + f"$kit = [pscustomobject]@{{ Python = '{kit / 'runtime' / 'python.exe'}'; Uv = '{kit / 'uv.exe'}'; "
        + f"Wheels = '{kit / 'wheels'}'; Requirements = '{kit / 'requirements.kit.txt'}'; Version = '9.9.9' }}\n"
        + f"Install-OfflineEnvironment -Kit $kit -Root '{install_root}'\n"
        + "@{ steps = $global:Steps; commands = $global:Commands } | ConvertTo-Json -Depth 4"
        + f" | Set-Content -LiteralPath '{tmp_path / 'result.json'}' -Encoding utf8\n",
        encoding="utf-8",
    )
    fake_uv = tmp_path / "uv.exe"
    fake_uv.write_bytes(b"MZ")
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "NEGI_FAKE_UV": str(fake_uv)},
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads((tmp_path / "result.json").read_text(encoding="utf-8-sig"))
    return payload["steps"], payload["commands"], install_root


def test_a_venv_based_on_the_uv_alias_is_rebuilt_from_the_kit(tmp_path: Path) -> None:
    steps, commands, root = _run(
        tmp_path, r"C:\Users\someone\AppData\Roaming\uv\python\cpython-3.12-windows-x86_64-none"
    )

    assert not (root / ".venv" / "installed-package.txt").exists(), "the venv was reused"
    venv_command = next((c for c in commands if " venv " in c), None)
    assert venv_command is not None, commands
    assert str(root / ".runtime" / "negi-python" / "python.exe") in venv_command
    assert "cpython-3.12-windows" not in venv_command
    assert any("rebuilding .venv" in s for s in steps), steps
    # The rebuild is a rebuild, not an early exit: the wheels still go in afterwards.
    assert sum(1 for c in commands if " pip install " in c) == 2, commands


@pytest.mark.parametrize("missing_cfg", [True, False])
def test_a_venv_without_a_readable_base_is_rebuilt(tmp_path: Path, missing_cfg: bool) -> None:
    # The state a poisoned bootstrap leaves behind: a venv with no interpreter base of its
    # own. Reusing it makes `uv pip install` fail on a version the kit has no wheels for.
    _steps, commands, root = _run(tmp_path, None if missing_cfg else "")

    assert not (root / ".venv" / "installed-package.txt").exists()
    assert any(" venv " in c for c in commands), commands


def test_a_venv_on_the_kit_runtime_is_reused_untouched(tmp_path: Path) -> None:
    root = tmp_path / "installed"
    steps, commands, install_root = _run(tmp_path, str(root / ".runtime" / "negi-python"))

    assert (install_root / ".venv" / "installed-package.txt").exists(), "a match still rebuilt the venv"
    assert not any(" venv " in c for c in commands), commands
    assert not any("rebuilding .venv" in s for s in steps), steps
    assert sum(1 for c in commands if " pip install " in c) == 2, commands


def test_a_venv_whose_interpreter_is_gone_is_rebuilt(tmp_path: Path) -> None:
    # The base can read correctly while the interpreter itself was deleted: uv pip install
    # would then be handed a path that does not exist. The rebuild is the same one.
    root = tmp_path / "installed"
    steps, commands, install_root = _run(
        tmp_path, str(root / ".runtime" / "negi-python"), interpreter=False
    )

    assert not (install_root / ".venv" / "installed-package.txt").exists()
    assert any(" venv " in c for c in commands), commands
    assert any("rebuilding .venv" in s for s in steps), steps


def test_the_base_match_ignores_case_and_a_trailing_separator(tmp_path: Path) -> None:
    # Windows paths compare case-insensitively, and a `home` written with a trailing
    # separator is the same directory - neither may cost a rebuild on every upgrade.
    steps, commands, root = _run(tmp_path, str(tmp_path / "installed" / ".RUNTIME" / "Negi-Python") + "\\")

    assert (root / ".venv" / "installed-package.txt").exists(), "a case-only difference forced a rebuild"
    assert not any(" venv " in c for c in commands), commands
    assert not any("rebuilding .venv" in s for s in steps), steps
