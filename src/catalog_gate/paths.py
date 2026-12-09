"""Filesystem locations used by the package, each overridable by environment.

The package never assumes a workspace layout: a caller that wants the
catalogues next to its own runtime state sets ``CATALOG_GATE_STATE_DIR``; a
caller that keeps the TNS credentials somewhere else sets ``TNS_ENV_PATH``.
"""

from __future__ import annotations

import os
from pathlib import Path


def state_dir() -> Path:
    """Directory holding the catalogue and rate-limit SQLite files."""
    raw = os.environ.get("CATALOG_GATE_STATE_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.cwd() / "runtime" / "state"


def tns_env_path() -> Path:
    """``.env`` file that supplies ``TNS_API_KEY`` (never the key itself)."""
    raw = os.environ.get("TNS_ENV_PATH", "").strip()
    return Path(raw).expanduser() if raw else Path.cwd() / ".env"
