"""Workspace directory override shared by session storage and the web lease.

The runtime normally keeps sessions, the external outbox and the startup
lock under the *workspace* directory. That directory is independent from
``G3KU_DATA_DIR`` (database, temp area, process registries); pointing only
the data root at a temp directory leaves the workspace shared, which is how
a second instance ends up reading the real session store.

``G3KU_WORKSPACE_DIR`` makes the workspace explicit. It is intentionally a
separate switch instead of riding on the data root: existing installs keep
their layout, and the isolated-instance recipe becomes "workspace + data
root + port" instead of "data root only".
"""

from __future__ import annotations

import os
from pathlib import Path

WORKSPACE_DIR_ENV = "G3KU_WORKSPACE_DIR"


def env_workspace_dir() -> Path | None:
    """The workspace forced by ``G3KU_WORKSPACE_DIR``, or ``None``."""
    override = str(os.getenv(WORKSPACE_DIR_ENV, "") or "").strip()
    if not override:
        return None
    return Path(override).expanduser().resolve()
