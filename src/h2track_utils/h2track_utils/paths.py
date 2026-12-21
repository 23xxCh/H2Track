"""Configurable paths for the H2Track workspace.

Provides portable path resolution supporting:
- Environment variable overrides (H2TRACK_WORKSPACE, H2TRACK_BRINGUP_SHARE, GADEN_WS)
- ROS 2 ament index discovery for installed packages
- Dynamic upward repository detection without hardcoded user paths
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def _discover_workspace_root() -> Path:
    """Walk upward from source file or cwd to find the H2Track workspace root."""
    for start in (Path(__file__).resolve().parent, Path.cwd().resolve()):
        for candidate in (start, *start.parents):
            if (candidate / "src" / "h2track_bringup").is_dir():
                return candidate
    return Path.cwd().resolve()


def get_workspace_root() -> Path:
    """Get workspace root from H2TRACK_WORKSPACE or dynamic discovery."""
    env_path = os.environ.get("H2TRACK_WORKSPACE")
    if env_path:
        return Path(env_path).resolve()
    return _discover_workspace_root()


def get_h2track_bringup_share_path() -> Path | None:
    """Get h2track_bringup share directory path using ament index or workspace fallback."""
    env_path = os.environ.get("H2TRACK_BRINGUP_SHARE")
    if env_path:
        return Path(env_path).resolve()

    try:
        from ament_index_python.packages import get_package_share_directory

        return Path(get_package_share_directory("h2track_bringup"))
    except (ImportError, FileNotFoundError, OSError, Exception) as e:
        logger.debug(f"h2track_bringup not in ament index: {e}")

    ws_root = get_workspace_root()
    for candidate in (
        ws_root / "install" / "h2track_bringup" / "share" / "h2track_bringup",
        ws_root / "src" / "h2track_bringup",
    ):
        if candidate.exists():
            return candidate

    return None


def get_h2track_sim_share_path() -> Path | None:
    """Backward-compatible alias for get_h2track_bringup_share_path()."""
    return get_h2track_bringup_share_path()


def get_gaden_workspace() -> Path:
    """Get optional GADEN workspace path (from GADEN_WS or ~/gaden_ws)."""
    env_path = os.environ.get("GADEN_WS")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return Path.home() / "gaden_ws"


def get_scenes_dir() -> Path | None:
    """Return scenes directory from h2track_bringup share or source tree."""
    share = get_h2track_bringup_share_path()
    if share is not None:
        scenes = share / "scenes"
        if scenes.is_dir():
            return scenes
    src_scenes = get_workspace_root() / "src" / "h2track_bringup" / "scenes"
    return src_scenes if src_scenes.is_dir() else None


def get_default_scene_config_path(scene: str = "baseline") -> Path | None:
    """Return path to scene.yaml for the requested scene."""
    scenes_dir = get_scenes_dir()
    if scenes_dir is None:
        return None
    cfg = scenes_dir / scene / "scene.yaml"
    return cfg if cfg.is_file() else None
