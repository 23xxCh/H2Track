# H2Track — 氢气泄漏源自主追踪仿真 | Hydrogen Gas Source Tracking Simulation

[![ROS 2 Humble](https://img.shields.io/badge/ROS%202-Humble-blue)](https://docs.ros.org/en/humble/)
[![Gazebo Classic 11](https://img.shields.io/badge/Gazebo-11-orange)](https://classic.gazebosim.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

H2Track is a modular **ROS 2 Humble + Gazebo Classic 11 + Nav2** simulation workspace for autonomous hydrogen ($\text{H}_2$) gas leak source localization. A mobile robot patrols a 3D environment, detects gas concentration plumes, and fuses **Surge-Cast** (wind-aware upwind + lateral casting) with a **Particle Filter** under a `py_trees` Behavior Tree to pinpoint the leak source.

- **Repository**: https://github.com/23xxCh/H2Track
- **Architecture**: See [ARCHITECTURE.md](./ARCHITECTURE.md)

---

## Key Features

- **Modular 8-Package ROS 2 Workspace**: Clean separation between messages (`h2track_interfaces`), tracking algorithms (`h2track_tracking`), gas physics (`h2track_gas_sim`), launch/scenes (`h2track_bringup` + `h2track_description`), utilities (`h2track_utils`), and web console (`h2track_web`).
- **Dual Gas Simulation Modes**:
  - **Built-in Gaussian Plume (`use_gaden:=false`)**: Runs out of the box with zero external GADEN dependency.
  - **Optional GADEN CFD Dispersion (`use_gaden:=true`)**: Realistic filament dispersion when `GADEN_WS` is configured.
- **Mission State Machine**: `PATROL → SEEK_CONFIRM → SEEK_TRACK → SOURCE_FOUND`.
- **6 Built-in Scenes**: `baseline`, `warehouse`, `maze`, `snake`, `office`, `benchmark`.
- **Real-Time Web Console**: FastAPI + WebSocket dashboard (`h2track_web`) with live telemetry, concentration heatmaps, run persistence, and optional LLM operator assistant.

---

## Quick Start (Ubuntu 22.04 / WSL2 + WSLg)

### 1. Prerequisites

```bash
sudo apt update && sudo apt install -y \
  ros-humble-desktop ros-humble-gazebo-ros-pkgs \
  ros-humble-navigation2 ros-humble-nav2-bringup ros-humble-nav2-simple-commander \
  ros-humble-slam-toolbox ros-humble-xacro ros-humble-tf-transformations \
  python3-colcon-common-extensions python3-pip

pip3 install --user -r requirements.txt
```

### 2. Build

```bash
source /opt/ros/humble/setup.bash
colcon build --symlink-install
```

### 3. Run Simulation

```bash
source /opt/ros/humble/setup.bash
source install/setup.bash

# Built-in simplified gas plume model (no GADEN required)
ros2 launch h2track_bringup bringup.launch.py scene:=baseline use_gaden:=false use_bt:=true

# Optional GADEN realistic gas simulation (requires GADEN_WS)
ros2 launch h2track_bringup bringup.launch.py scene:=warehouse use_gaden:=true use_bt:=true
```

> **WSL2 Note**: On Windows 11 with WSLg (`DISPLAY=:0`), Gazebo and RViz2 windows open directly on your Windows desktop.

### 4. Launch Web Console

```bash
source /opt/ros/humble/setup.bash
source install/setup.bash
ros2 run h2track_web demo_web_server --host 0.0.0.0 --port 18080
# Open http://localhost:18080 (or http://localhost:18080/dashboard)
```

### 5. Run Tests & Lint

```bash
source /opt/ros/humble/setup.bash
source install/setup.bash
pytest
ruff check src/h2track_tracking src/h2track_gas_sim src/h2track_web src/h2track_utils
```

---

## Standard Demo Rehearsal Flow

1. **Prep**: Clear stale processes
   ```bash
   ros2 run h2track_utils demo_prep --scene warehouse
   ```

2. **Launch**: Start the simulation
   ```bash
   ros2 launch h2track_bringup demo.launch.py
   ```

3. **Self-check**: Verify the stack (separate terminal)
   ```bash
   ros2 run h2track_utils demo_selfcheck --timeout 5.0
   ```

If any step fails, do not start the formal demo.

---

## 3D Digital Twin Studio & Active Search (M1-M2)

- **3D Obstacle-Aware Filament Engine (`h2track_gas_sim`)**: Pure-NumPy time-varying OU wind field, buoyant **H2** vs. dense floor-pooling **ETHANOL** (safe real-car indoor surrogate), and dual-height sensor models (`fast_ec` `ZE07-H2`, `slow_mox` `TGS2616`, `optical_fast`).
- **Offline WebGL Studio (`/plume3d`)**: Interactive industrial tank skid, piping, racks, ceiling exhaust fans, geodesic Particle Filter cloud, posterior heatmap, `%LEL` explosion-proof perimeter LEDs, and live algorithm switching (`Entrotaxis` / `PF-MAP` / `Surge-Cast` + `Lag Comp`).
- **Active Information-Theoretic Search (`h2track_tracking`)**: Geodesic `BeliefParticleFilter` (unknown source strength, flat adjacency-list Dijkstra `< 0.5 ms/query`), `SensorLagCompensator`, and `Entrotaxis` planner (`2.5-11.4 ms/step`, zero GPU/PyTorch dependency, RK3566-ready).

---

## Benchmark Results (M3 — 312 Trials, Post Loop-Fix)

Full tables, raw CSV datasets (`m3_trials.csv`, `m3_summary.csv`), all 4 figures, and engineering analysis: **[`docs/benchmark/RESULTS.md`](./docs/benchmark/RESULTS.md)**.

![Algorithm x Scene Comparison](./docs/benchmark/fig1_algorithm_comparison.png)

| Highlight | Measured Result |
|---|---|
| **Open Lab (`open_lab`, n=48)** | `entrotaxis` **93.8%** success, **1.26 m** error, **16.2 s** (vs `surge_cast` 75.0%, 26.4 s) |
| **Industrial Warehouse (`warehouse`, n=48)** | `entrotaxis` **62.5%** (**2.04 m**, **3.10 ms**) vs `surge_cast` 25.0% / `pf_map` 0.0% |
| **Walled Lab (`baseline`, n=48)** | `entrotaxis` **62.5%** (up from 25.0%, error halved **3.15 m -> 1.60 m**); `surge_cast` **87.5%** |
| **Slow MOS Lag Comp (`TGS2616`, n=24)** | **100.0%** success, time **14.7 s -> 9.4 s (-36.1%)**, path **13.0 m -> 8.3 m (-36.2%)** |
| **H2 Dual-Height Array (`C2`, n=24)** | Best accuracy (**1.03 m** error) and fastest (**17.0 s**, **10.5 m** path) at **87.5%** |
| **Geodesic Planning Latency** | Flat adjacency Dijkstra (`coarse=32, thresh=0.12`): all suites **3.10-12.55 ms/step** |

> Honest finding (`ETHANOL` C2 ablation): Fixed `hit_threshold=10 ppm` tuned for buoyant H2 saturates on dense floor-pooling ethanol (`60.2%` of room >10 ppm at `z=0.3 m`), capping ethanol success at `25.0%` — motivating gas-adaptive thresholding and per-channel likelihoods before real-car ethanol tests.

---

## Key ROS 2 Topics

| Topic | Type | Description |
|---|---|---|
| `/gas_concentration` | `std_msgs/Float32` | Normalized gas sensor concentration |
| `/robot_mode` | `std_msgs/String` | Current mission state (`PATROL`, `SEEK_CONFIRM`, `SEEK_TRACK`, `SOURCE_FOUND`) |
| `/source_found` | `std_msgs/Bool` | Leak source localization flag |
| `/estimated_source` | `geometry_msgs/PoseWithCovarianceStamped` | Particle filter source estimate with covariance |
| `/estimated_source_pose` | `geometry_msgs/PoseStamped` | Estimated leak source pose |
| `/particle_cloud` | `geometry_msgs/PoseArray` | Particle cloud for RViz2 visualization |
| `/estimated_wind` | `std_msgs/String` | Wind vector estimate (`wind_x,wind_y,confidence`) |
| `/fusion_state` | `std_msgs/String` | Algorithm fusion telemetry |

---

## License

MIT License
