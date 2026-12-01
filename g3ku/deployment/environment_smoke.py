from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REQUIRED_IMPORTS = ("click", "typer", "fastapi", "uvicorn", "aiosqlite", "pydantic")


def _no_window_flags() -> dict[str, int]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _run(name: str, argv: list[str], *, root: Path, timeout: float) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            argv,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            # The captured pipe keeps the console's code page, so a Chinese or
            # box-drawing line would fail to write before the gate reads it.
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            **_no_window_flags(),
        )
        output = (completed.stdout + completed.stderr).strip()
        return {
            "name": name,
            "ok": completed.returncode == 0,
            "exit_code": completed.returncode,
            "output": output[-4000:],
        }
    except subprocess.TimeoutExpired:
        return {"name": name, "ok": False, "exit_code": None, "output": f"timeout after {timeout:g}s"}
    except OSError as exc:
        return {"name": name, "ok": False, "exit_code": None, "output": str(exc)}


def verify_imports(
    python: Path | None = None,
    root: Path | None = None,
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    interpreter = str(python or Path(sys.executable))
    code = (
        "import importlib\n"
        f"mods = {REQUIRED_IMPORTS!r}\n"
        "for name in mods:\n"
        "    importlib.import_module(name)\n"
        "print('runtime imports ok')\n"
    )
    return _run(
        "imports",
        [interpreter, "-c", code],
        root=(root or Path.cwd()).resolve(),
        timeout=timeout,
    )


def verify_environment(
    root: Path,
    *,
    uv: str | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    root = root.resolve()
    gates = [
        _run(
            "interpreter",
            [sys.executable, "-c", "import encodings, sys; print(sys.version)"],
            root=root,
            timeout=timeout,
        )
    ]
    if uv:
        gates.append(
            _run(
                "uv-pip-check",
                [str(uv), "pip", "check", "--python", sys.executable],
                root=root,
                timeout=timeout,
            )
        )
    gates.append(verify_imports(root=root, timeout=timeout))
    gates.append(
        _run(
            "cli",
            [sys.executable, "-m", "g3ku", "--help"],
            root=root,
            timeout=timeout,
        )
    )
    gates.append(
        _run(
            "web-import",
            [sys.executable, "-c", "import main.protocol; import g3ku.web.main; print('web import ok')"],
            root=root,
            timeout=timeout,
        )
    )
    return {"ok": all(item["ok"] for item in gates), "gates": gates}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--uv")
    parser.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args(argv)
    report = verify_environment(Path(args.root), uv=args.uv, timeout=args.timeout)
    # The report echoes captured gate output, and the stream an installer hands us
    # keeps the console code page: one box-drawing glyph from `--help` would turn
    # the smoke's own exit into a UnicodeEncodeError instead of a verdict.
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
