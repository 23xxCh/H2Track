# CLAUDE.md

Guidance for coding agents working in the **H2Track** ROS 2 Humble workspace.

## Build & Test Commands

```bash
# Build all 8 ROS 2 packages
source /opt/ros/humble/setup.bash
colcon build --symlink-install

# Run full pytest suite across all packages
source /opt/ros/humble/setup.bash && source install/setup.bash
pytest

# Lint Python packages
ruff check src/h2track_tracking src/h2track_gas_sim src/h2track_web src/h2track_utils
```

## Workspace Layout

- `src/h2track_interfaces`: Custom ROS 2 `.msg` definitions (`ament_cmake`)
- `src/h2track_utils`: Portable path discovery (`paths.py`), Nav2 lifecycle helpers, `demo_prep`, `demo_selfcheck`, `demo_regression`
- `src/h2track_description`: Robot URDF/xacro (`ament_cmake`)
- `src/h2track_gas_sim`: Plume field node, MOX sensor model, wind model, optional GADEN/anemometer adapters (`olfaction_msgs` is optional at runtime)
- `src/h2track_tracking`: Surge-Cast tracker, Particle Filter, Fusion, `py_trees` BT runner, ground-truth evaluation
- `src/h2track_web`: FastAPI backend, WebSocket server, SQLite persistence, heatmap store, LLM assistant, React console source (`web_console/`) & built bundle (`static_console/`)
- `src/h2track_bringup`: Launch files, 6 scenes (`scenes/<name>/scene.yaml`), Gazebo worlds, RViz config
- `src/h2track_sim`: Compatibility metapackage

## Key Conventions

- Never hardcode user-specific paths (e.g., `/home/user/...`); always use `h2track_utils.paths.get_workspace_root()` or `H2TRACK_WORKSPACE` / `GADEN_WS` environment variables.
- Keep `olfaction_msgs` imports guarded so builds and tests succeed without GADEN installed.
- Never commit secrets, SSH keys, `.coverage`, `artifacts/`, or build outputs.
