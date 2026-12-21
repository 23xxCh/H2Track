# H2Track Architecture

**H2Track** is a modular ROS 2 Humble workspace for autonomous hydrogen (H2) gas leak source localization and tracking in Gazebo Classic 11 with Nav2.

## Layered Package Architecture

```mermaid
flowchart TB
    Bringup["h2track_bringup<br/>Launch files, scenes, Gazebo worlds, RViz"]
    Desc["h2track_description<br/>Robot URDF/xacro"]
    Sim["h2track_sim<br/>Metapackage (bringup + description)"]
    Track["h2track_tracking<br/>Surge-Cast, Particle Filter, Fusion, Behavior Tree, Evaluation"]
    Gas["h2track_gas_sim<br/>Gaussian plume model, MOX sensor, optional GADEN adapters"]
    Web["h2track_web<br/>FastAPI console, WebSocket telemetry, Heatmap, LLM assistant, React UI"]
    Utils["h2track_utils<br/>Portable path resolution, Nav2 lifecycle, demo/regression tools"]
    Ifaces["h2track_interfaces<br/>Custom ROS 2 messages"]

    Sim --> Bringup
    Sim --> Desc
    Bringup --> Desc
    Bringup --> Gas
    Bringup --> Track
    Track --> Ifaces
    Track --> Utils
    Gas --> Ifaces
    Web --> Utils
```

## Package Responsibilities

| Package | Build Type | Responsibility |
|---|---|---|
| `h2track_interfaces` | `ament_cmake` | Custom ROS 2 messages (`FusionState`, `RobotState`, `RoleAssignment`, `SourceEstimate`, `WindEstimate`) |
| `h2track_utils` | `ament_python` | Portable workspace/scene path discovery, Nav2 lifecycle helpers, `demo_prep`, `demo_selfcheck`, `demo_regression` |
| `h2track_description` | `ament_cmake` | Differential-drive robot URDF/xacro description with LiDAR and gas sensor link |
| `h2track_gas_sim` | `ament_python` | Simplified Gaussian plume `gas_field_node`, MOX sensor model, wind model, optional GADEN & anemometer adapters |
| `h2track_tracking` | `ament_python` | Core tracking algorithms (Surge-Cast, Particle Filter, Wind Estimator, Fusion), `py_trees` Behavior Tree runner, ground-truth evaluation |
| `h2track_web` | `ament_python` | FastAPI backend (`demo_web_server`), WebSocket telemetry, SQLite run persistence, heatmap store, LLM control assistant, React frontend (`web_console/` → `static_console/`) |
| `h2track_bringup` | `ament_cmake` | Modular ROS 2 launch files (`bringup.launch.py`, `robot.launch.py`, `gas_simulation.launch.py`, `tracking.launch.py`, `demo.launch.py`), 6 scene packages, Gazebo worlds |
| `h2track_sim` | `ament_cmake` | Backward-compatible metapackage depending on `h2track_bringup` and `h2track_description` |

## Runtime Data Flow

```text
Gazebo Robot + LiDAR + Odom
        │
        ▼
  AMCL / SLAM + Nav2 Costmaps
        │
        ▼
/gas_concentration ──▶ Behavior Tree (py_trees)
                          ├── TrackerNode (Surge-Cast + Particle Filter + Fusion)
                          ├── CostmapGuardNode
                          └── Nav2ClientNode (NavigateToPose)
                                     │
                                     ▼
                     PATROL → SEEK_CONFIRM → SEEK_TRACK → SOURCE_FOUND
```

## Portability & Optional GADEN

- Workspace and scene paths are discovered dynamically via `H2TRACK_WORKSPACE`, `H2TRACK_BRINGUP_SHARE`, ROS 2 `ament_index_python`, or upward repository lookup—never hardcoded to a specific Linux username.
- `olfaction_msgs` (from external GADEN) is loaded lazily at runtime, allowing full build, test, and built-in plume simulation (`use_gaden:=false`) without installing GADEN.
