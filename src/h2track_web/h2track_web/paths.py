"""Path resolution for h2track_web package.

Delegates to h2track_utils.paths when installed, with a self-contained dynamic
fallback so h2track_web unit tests remain runnable standalone.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def _discover_workspace_root() -> Path:
    for start in (Path(__file__).resolve().parent, Path.cwd().resolve()):
        for candidate in (start, *start.parents):
            if (candidate / "src" / "h2track_bringup").is_dir():
                return candidate
    return Path.cwd().resolve()


def get_workspace_root() -> Path:
    """Get workspace root from H2TRACK_WORKSPACE or dynamic repo discovery."""
    env_path = os.environ.get("H2TRACK_WORKSPACE")
    if env_path:
        return Path(env_path).resolve()
    try:
        from h2track_utils.paths import get_workspace_root as _utils_root
        return _utils_root()
    except ImportError:
        return _discover_workspace_root()


def get_h2track_bringup_share_path() -> Path | None:
    """Get h2track_bringup share directory path using ament index or workspace fallback."""
    env_path = os.environ.get("H2TRACK_BRINGUP_SHARE")
    if env_path:
        return Path(env_path).resolve()

    try:
        from ament_index_python.packages import get_package_share_directory

        return Path(get_package_share_directory("h2track_bringup"))
    except Exception:
        pass

    ws_root = get_workspace_root()
    for candidate in (
        ws_root / "install" / "h2track_bringup" / "share" / "h2track_bringup",
        ws_root / "src" / "h2track_bringup",
    ):
        if candidate.exists():
            return candidate

    return None


def get_h2track_sim_share_path() -> Path | None:
    """Alias for get_h2track_bringup_share_path()."""
    return get_h2track_bringup_share_path()
