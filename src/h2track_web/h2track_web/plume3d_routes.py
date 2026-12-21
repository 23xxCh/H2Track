"""FastAPI routes and WebSocket stream for the live 3D Digital Twin Studio.

Runs the full M2 closed loop server-side (ZERO inverse crime):
  FilamentEngine -> SensorLagCompensator -> BeliefParticleFilter
                 -> SourceSearchPlanner (Entrotaxis / PF-MAP / Surge-Cast)
                 -> BFS obstacle-aware robot steering.
"""

import asyncio
import json
import logging
import math
from pathlib import Path
from typing import Any

try:
    from fastapi import WebSocket, WebSocketDisconnect
except ImportError:  # pragma: no cover
    WebSocket = object  # type: ignore[misc,assignment]
    WebSocketDisconnect = Exception  # type: ignore[misc,assignment]

from .paths import get_workspace_root

logger = logging.getLogger(__name__)

_AVAILABLE_SCENES = ("baseline", "warehouse", "maze", "snake", "office", "benchmark")


def _find_scenes_dir() -> Path | None:
    try:
        from h2track_utils.paths import get_scenes_dir

        d = get_scenes_dir()
        if d is not None and d.is_dir():
            return d
    except Exception:
        pass
    candidate = get_workspace_root() / "src" / "h2track_bringup" / "scenes"
    return candidate if candidate.is_dir() else None


class PlumeStudioSession:
    """Owns a live FilamentEngine + M2 closed-loop active search session."""

    def __init__(self) -> None:
        from h2track_gas_sim.filament_engine import (
            SENSOR_PROFILES,
            FilamentConfig,
            FilamentEngine,
            OccupancyGridMap,
            OUWindConfig,
            load_scene_map,
        )
        from h2track_tracking.belief_filter import BeliefConfig, BeliefParticleFilter
        from h2track_tracking.entrotaxis import (
            PlannerConfig,
            SourceSearchPlanner,
            compute_next_waypoint,
        )
        from h2track_tracking.lag_compensator import LagCompensatorConfig, SensorLagCompensator

        self._load_scene_map = load_scene_map
        self._OccupancyGridMap = OccupancyGridMap
        self._FilamentConfig = FilamentConfig
        self._FilamentEngine = FilamentEngine
        self._OUWindConfig = OUWindConfig
        self._SENSOR_PROFILES = SENSOR_PROFILES
        self._BeliefConfig = BeliefConfig
        self._BeliefParticleFilter = BeliefParticleFilter
        self._PlannerConfig = PlannerConfig
        self._SourceSearchPlanner = SourceSearchPlanner
        self._compute_next_waypoint = compute_next_waypoint
        self._LagCompensatorConfig = LagCompensatorConfig
        self._SensorLagCompensator = SensorLagCompensator

        self.scene_name = "baseline"
        self.gas_type = "H2"
        self.sensor_profile = "fast_ec"
        self.wind_mode = "meandering"
        self.wind_speed = 0.55
        self.wind_direction_deg = -12.0
        self.slice_z = 1.20
        self.leak_scale = 1.0
        self.strategy = "entrotaxis"
        self.use_lag_comp = True
        self.paused = False
        self._tick_count = 0

        self.engine = self._build_engine(self.scene_name)
        self.belief = self._build_belief(self.engine.map)
        self.planner = self._build_planner(self.belief)
        sp = self._SENSOR_PROFILES[self.sensor_profile]
        self.lag_low = self._SensorLagCompensator(
            self._LagCompensatorConfig(tau_rise=sp.response_tau, tau_fall=sp.recovery_tau)
        )
        self.lag_high = self._SensorLagCompensator(
            self._LagCompensatorConfig(tau_rise=sp.response_tau, tau_fall=sp.recovery_tau)
        )
        self._last_decision = self.planner.decide(
            self.engine.robot_x, self.engine.robot_y, *self.engine.wind.vector, 0.0
        )
        self.wall_payload = self.engine.map.to_compact_wall_boxes(target_grid=84)
        self._lel_history: list[float] = []
        self._entropy_history: list[float] = []
        self._comp_history: list[float] = []
        self._stuck_anchor: tuple[float, float] = (self.engine.robot_x, self.engine.robot_y)
        self._stuck_ticks: int = 0

    def _build_engine(self, scene_name: str) -> Any:
        scenes_dir = _find_scenes_dir()
        if scenes_dir is not None and (scenes_dir / scene_name).is_dir():
            gmap, meta = self._load_scene_map(scenes_dir, scene_name)
        else:
            gmap, meta = self._OccupancyGridMap.empty_room(10.0, 8.0, name=scene_name), {}

        src = meta.get("gas_source", {}) if isinstance(meta, dict) else {}
        gf = meta.get("gas_field", {}) if isinstance(meta, dict) else {}
        sx = float(src.get("x", gmap.x_min + 1.5))
        sy = float(src.get("y", gmap.y_max - 1.8))
        sz = 0.65 if self.gas_type in ("H2", "CH4", "CO") else 0.35

        default_dir = self.wind_direction_deg
        if scene_name == "warehouse":
            default_dir = -140.0
        elif gf.get("wind_x") is not None or gf.get("wind_y") is not None:
            wx = float(gf.get("wind_x", 0.4))
            wy = float(gf.get("wind_y", 0.0))
            if math.hypot(wx, wy) > 1e-4:
                default_dir = math.degrees(math.atan2(wy, wx))
        self.wind_direction_deg = round(default_dir, 1)

        engine = self._FilamentEngine(
            gmap,
            self._FilamentConfig(
                source_x=sx,
                source_y=sy,
                source_z=sz,
                gas_type=self.gas_type,
                sensor_profile=self.sensor_profile,
                filament_mass=1.6 * self.leak_scale,
                # M2 planner drives the robot directly using BFS wall-aware steering!
                enable_demo_robot=False,
                seed=42,
            ),
            self._OUWindConfig(
                mean_speed=self.wind_speed,
                mean_direction_deg=self.wind_direction_deg,
                mode=self.wind_mode,
            ),
        )
        engine.warmup(duration_sec=11.0, dt=0.1)
        return engine

    def _build_belief(self, gmap: Any) -> Any:
        return self._BeliefParticleFilter(
            gmap.occupied,
            gmap.x_min,
            gmap.x_max,
            gmap.y_min,
            gmap.y_max,
            self._BeliefConfig(n_particles=320, grid_res=24, seed=2026),
        )

    def _build_planner(self, belief: Any) -> Any:
        return self._SourceSearchPlanner(belief, self._PlannerConfig(strategy=self.strategy))

    def _move_robot_to_start(self) -> None:
        self.engine.robot_x, self.engine.robot_y = self.engine.map.nearest_free_point(
            0.5 * (self.engine.map.x_min + self.engine.map.x_max) + 1.8,
            0.5 * (self.engine.map.y_min + self.engine.map.y_max) + 1.0,
            min_clearance=0.35,
        )

    def _reset_search_state(self) -> None:
        # Critical: purge stale sensor lag buffers & history so teleporting back to start
        # NEVER injects a phantom 60+ ppm ghost leak into the fresh Particle Filter!
        self.engine.sensor_low.reset()
        self.engine.sensor_high.reset()
        self.engine._history_t.clear()
        self.engine._history_low.clear()
        self.engine._history_high.clear()
        self.engine._history_raw_low.clear()
        self.engine._history_raw_high.clear()
        self.belief.reset()
        self.planner.reset()
        self.lag_low.reset()
        self.lag_high.reset()
        self.engine.robot_trail.clear()
        self._lel_history.clear()
        self._entropy_history.clear()
        self._comp_history.clear()
        self._stuck_anchor = (self.engine.robot_x, self.engine.robot_y)
        self._stuck_ticks = 0
        self._last_decision = self.planner.decide(
            self.engine.robot_x, self.engine.robot_y, *self.engine.wind.vector, 0.0
        )

    def _compute_safety(self, reading_ppm: float, lel_ppm: float) -> dict[str, Any]:
        scaled_ppm = reading_ppm * 120.0  # Calibrated: ~83 ppm -> 25% H2 LEL critical alarm
        lel_pct = max(0.0, min(100.0, (scaled_ppm / max(lel_ppm, 1.0)) * 100.0))
        if lel_pct >= 25.0:
            level, label = "CRITICAL", "危险告警 · ≥25% LEL"
        elif lel_pct >= 10.0:
            level, label = "WARNING", "注意预警 · ≥10% LEL"
        else:
            level, label = "NORMAL", "安全巡检 · NORMAL"
        return {"lel_pct": round(lel_pct, 1), "level": level, "label": label, "peak_ppm": round(reading_ppm, 2)}

    def _is_robot_clear(self, x: float, y: float, radius: float = 0.14) -> bool:
        gmap = self.engine.map
        if not (gmap.x_min + radius <= x <= gmap.x_max - radius and gmap.y_min + radius <= y <= gmap.y_max - radius):
            return False
        for ox, oy in ((0.0, 0.0), (radius, 0.0), (-radius, 0.0), (0.0, radius), (0.0, -radius)):
            if bool(gmap.is_occupied_world(x + ox, y + oy)):
                return False
        return True

    def _step_m2_robot(self, dt: float, wx: float, wy: float, obs_ppm: float, lel_pct: float) -> None:
        if self._tick_count % 6 == 0:
            self._last_decision = self.planner.decide(
                self.engine.robot_x, self.engine.robot_y, wx, wy, obs_ppm, lel_pct=lel_pct
            )
        dec = self._last_decision
        self.engine.robot_mode = dec.mode
        if dec.mode == "SOURCE_FOUND":
            self._stuck_ticks = 0
            return

        # Stuck detection: break out cleanly if corner-wedged for > 1.2 s
        self._stuck_ticks += 1
        if self._stuck_ticks >= 15:
            moved = math.hypot(
                self.engine.robot_x - self._stuck_anchor[0],
                self.engine.robot_y - self._stuck_anchor[1],
            )
            self._stuck_anchor = (self.engine.robot_x, self.engine.robot_y)
            self._stuck_ticks = 0
            if moved < 0.16:
                self.planner.notify_stuck(dec.target_x, dec.target_y)
                self._last_decision = self.planner.decide(
                    self.engine.robot_x, self.engine.robot_y, wx, wy, obs_ppm, lel_pct=lel_pct
                )
                dec = self._last_decision
                self.engine.robot_mode = dec.mode

        wx_pt, wy_pt = self._compute_next_waypoint(
            self.belief, self.engine.robot_x, self.engine.robot_y, dec.target_x, dec.target_y
        )
        dx = wx_pt - self.engine.robot_x
        dy = wy_pt - self.engine.robot_y
        dist = math.hypot(dx, dy)
        if dist > 0.05:
            desired = math.atan2(dy, dx)
            err = math.atan2(math.sin(desired - self.engine.robot_yaw), math.cos(desired - self.engine.robot_yaw))
            self.engine.robot_yaw += float(max(-3.6 * dt, min(3.6 * dt, err)))
            speed = 0.95 if dec.mode != "SAFETY_FLANK" else 0.72
            move_d = min(dist, speed * dt)
            # Try direct yaw heading, then goal heading, then sliding fan angles
            for ang in (
                self.engine.robot_yaw,
                desired,
                desired + 0.65,
                desired - 0.65,
                desired + 1.25,
                desired - 1.25,
                desired + 1.85,
                desired - 1.85,
            ):
                nx = self.engine.robot_x + math.cos(ang) * move_d
                ny = self.engine.robot_y + math.sin(ang) * move_d
                if self._is_robot_clear(nx, ny, radius=0.14):
                    self.engine.robot_x, self.engine.robot_y = nx, ny
                    self.engine.robot_yaw = ang
                    break
                if not bool(self.engine.map.is_occupied_world(nx, ny)):
                    self.engine.robot_x, self.engine.robot_y = nx, ny
                    self.engine.robot_yaw = ang
                    break

        tr = self.engine.robot_trail
        if not tr or math.hypot(self.engine.robot_x - tr[-1][0], self.engine.robot_y - tr[-1][1]) > 0.12:
            tr.append([round(self.engine.robot_x, 3), round(self.engine.robot_y, 3)])
            if len(tr) > 160:
                self.engine.robot_trail = tr[-160:]

    def meta(self) -> dict[str, Any]:
        from h2track_gas_sim.gas_types import GAS_PROPERTIES

        scenes_dir = _find_scenes_dir()
        scenes = [s for s in _AVAILABLE_SCENES if scenes_dir is None or (scenes_dir / s).is_dir()]
        gases = [
            {
                "key": gt.value,
                "label": gp.display_name_zh or gp.name,
                "density_ratio": gp.density_ratio,
                "buoyancy_velocity": gp.buoyancy_velocity,
                "color": gp.color_hex,
                "sensor_height": gp.sensor_height,
            }
            for gt, gp in GAS_PROPERTIES.items()
        ]
        sensors = [
            {"key": sp.key, "label": sp.label_zh, "tau_rise": sp.response_tau, "tau_fall": sp.recovery_tau}
            for sp in self._SENSOR_PROFILES.values()
        ]
        return {
            "scenes": scenes,
            "gases": gases,
            "sensors": sensors,
            "strategies": [
                {"key": "entrotaxis", "label": "Entrotaxis · 信息熵主动探索"},
                {"key": "pf_map", "label": "PF-MAP · 贪心后验追踪"},
                {"key": "surge_cast", "label": "Surge-Cast · 经典逆风基线"},
            ],
            "wind_modes": [
                {"key": "steady", "label": "稳态定常风"},
                {"key": "meandering", "label": "时变 OU 阵风"},
                {"key": "turbulent", "label": "弱风强乱流"},
            ],
            "current": {
                "scene": self.scene_name,
                "gas_type": self.gas_type,
                "sensor_profile": self.sensor_profile,
                "strategy": self.strategy,
                "use_lag_comp": self.use_lag_comp,
                "wind_mode": self.wind_mode,
                "wind_speed": self.wind_speed,
                "wind_direction_deg": self.wind_direction_deg,
                "slice_z": self.slice_z,
                "leak_scale": self.leak_scale,
                "paused": self.paused,
            },
            "map": self.wall_payload,
        }

    def apply_command(self, msg: dict[str, Any]) -> bool:
        cmd = str(msg.get("cmd", "")).strip()
        map_changed = False
        if cmd == "set_scene":
            scene = str(msg.get("scene", self.scene_name)).strip()
            if scene in _AVAILABLE_SCENES and scene != self.scene_name:
                self.scene_name = scene
                self.engine = self._build_engine(scene)
                self.belief = self._build_belief(self.engine.map)
                self.planner = self._build_planner(self.belief)
                self.wall_payload = self.engine.map.to_compact_wall_boxes(target_grid=84)
                self._reset_search_state()
                map_changed = True
        elif cmd == "set_gas":
            self.gas_type = str(msg.get("gas_type", self.gas_type))
            self._move_robot_to_start()
            self.engine.set_gas_type(self.gas_type)
            self.engine.reset_plume()
            self.engine.warmup(duration_sec=9.0, dt=0.1)
            self.slice_z = 1.20 if self.engine.gas_props.buoyancy_velocity >= 0 else 0.30
            self._reset_search_state()
        elif cmd == "set_strategy":
            st = str(msg.get("strategy", self.strategy))
            if st in ("entrotaxis", "pf_map", "surge_cast"):
                self.strategy = st
                self.planner.set_strategy(st)
                self._move_robot_to_start()
                self._reset_search_state()
        elif cmd == "set_lag_comp":
            self.use_lag_comp = bool(msg.get("enabled", True))
        elif cmd == "set_sensor":
            key = str(msg.get("sensor_profile", self.sensor_profile))
            if key in self._SENSOR_PROFILES:
                self.sensor_profile = key
                self.engine.set_sensor_profile(key)
                sp = self._SENSOR_PROFILES[key]
                self.lag_low.configure(tau_rise=sp.response_tau, tau_fall=sp.recovery_tau)
                self.lag_high.configure(tau_rise=sp.response_tau, tau_fall=sp.recovery_tau)
        elif cmd == "set_leak_scale":
            self.leak_scale = max(0.3, min(5.0, float(msg.get("scale", self.leak_scale))))
            self.engine.config.filament_mass = 1.6 * self.leak_scale
        elif cmd == "set_wind":
            prev_mode, prev_spd, prev_dir = self.wind_mode, self.wind_speed, self.wind_direction_deg
            if msg.get("mode") is not None:
                self.wind_mode = str(msg["mode"])
            if msg.get("speed") is not None:
                self.wind_speed = float(msg["speed"])
            if msg.get("direction_deg") is not None:
                self.wind_direction_deg = float(msg["direction_deg"])
            self.engine.wind.set_params(
                mode=self.wind_mode,
                mean_speed=self.wind_speed,
                mean_direction_deg=self.wind_direction_deg,
            )
            ang_diff = abs(((self.wind_direction_deg - prev_dir + 180.0) % 360.0) - 180.0)
            if self.wind_mode != prev_mode or ang_diff >= 25.0 or abs(self.wind_speed - prev_spd) >= 0.35:
                self.belief.soft_reset()
                self.planner.reset()
        elif cmd == "set_slice_z":
            self.slice_z = max(0.08, min(self.engine.map.ceiling_height - 0.1, float(msg.get("z", self.slice_z))))
        elif cmd == "set_source":
            x = float(msg.get("x", self.engine.config.source_x))
            y = float(msg.get("y", self.engine.config.source_y))
            self._move_robot_to_start()
            self.engine.set_source(x, y)
            self.engine.reset_plume()
            self.engine.warmup(duration_sec=4.0, dt=0.1)
            self._reset_search_state()
        elif cmd == "set_paused":
            self.paused = bool(msg.get("paused", False))
        elif cmd == "reset":
            self._move_robot_to_start()
            self.engine.reset_plume()
            self.engine.warmup(duration_sec=9.0, dt=0.1)
            self._reset_search_state()
        return map_changed

    def tick(self, dt: float = 0.08, *, include_slice: bool = True) -> dict[str, Any]:
        if not self.paused:
            self.engine.step(dt)
            self._tick_count += 1
            comp_low = self.lag_low.update(self.engine.sensor_low.reading, dt)
            comp_high = self.lag_high.update(self.engine.sensor_high.reading, dt)
            obs_low = comp_low if self.use_lag_comp else self.engine.sensor_low.reading
            obs_high = comp_high if self.use_lag_comp else self.engine.sensor_high.reading
            obs_peak = max(obs_low, obs_high)
            wx, wy = self.engine.wind.vector

            if self._tick_count % 2 == 0 and self._last_decision.mode != "SOURCE_FOUND":
                self.belief.update(self.engine.robot_x, self.engine.robot_y, obs_peak, wx, wy)

            safety = self._compute_safety(
                max(self.engine.sensor_low.reading, self.engine.sensor_high.reading),
                self.engine.gas_props.lel_ppm,
            )
            self._step_m2_robot(dt, wx, wy, obs_peak, safety["lel_pct"])
            self._comp_history.append(round(obs_high, 2))
            if len(self._comp_history) > 120:
                self._comp_history = self._comp_history[-120:]
        else:
            safety = self._compute_safety(
                max(self.engine.sensor_low.reading, self.engine.sensor_high.reading),
                self.engine.gas_props.lel_ppm,
            )

        snap = self.engine.snapshot(slice_height=self.slice_z, include_slice=include_slice)
        belief_snap = self.belief.snapshot(true_source=(self.engine.config.source_x, self.engine.config.source_y))
        if not self.paused:
            self._entropy_history.append(belief_snap["entropy_bits"])
            self._lel_history.append(safety["lel_pct"])
            if len(self._entropy_history) > 120:
                self._entropy_history = self._entropy_history[-120:]
                self._lel_history = self._lel_history[-120:]

        snap["safety"] = safety
        snap["belief"] = belief_snap
        snap["planner"] = self.planner.to_payload(self._last_decision)
        snap["use_lag_comp"] = self.use_lag_comp
        snap["history"]["entropy"] = self._entropy_history
        snap["history"]["lel"] = self._lel_history
        snap["history"]["comp_high"] = self._comp_history
        snap["leak_scale"] = round(self.leak_scale, 2)
        return snap


def _resolve_static_dir() -> Path | None:
    web_dir = Path(__file__).resolve().parent
    pkg_dir = web_dir.parent
    candidates = [pkg_dir / "static_console", web_dir / "static_console"]
    try:
        from ament_index_python.packages import get_package_share_directory

        candidates.append(Path(get_package_share_directory("h2track_web")) / "static_console")
    except Exception:
        pass
    for c in candidates:
        if c.is_dir():
            return c
    return None


def register_plume3d_routes(app: Any) -> None:
    """Attach /plume3d, /vendor static files, /api/plume3d/meta, and /ws/plume3d."""
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles

    static_dir = _resolve_static_dir()
    if static_dir is not None and (static_dir / "vendor").is_dir():
        app.mount("/vendor", StaticFiles(directory=str(static_dir / "vendor")), name="vendor")

    session_holder: dict[str, PlumeStudioSession] = {}

    def _get_session() -> PlumeStudioSession:
        if "s" not in session_holder:
            session_holder["s"] = PlumeStudioSession()
        return session_holder["s"]

    @app.get("/plume3d", response_class=HTMLResponse)
    def plume3d_page() -> Any:
        if static_dir is not None:
            p = static_dir / "plume3d.html"
            if p.is_file():
                return FileResponse(str(p), media_type="text/html")
        return HTMLResponse("<h1>plume3d.html not found</h1>", status_code=404)

    @app.get("/api/plume3d/meta")
    def plume3d_meta() -> Any:
        try:
            return JSONResponse(_get_session().meta())
        except Exception as exc:
            logger.exception("plume3d_meta failed")
            return JSONResponse({"error": str(exc)}, status_code=500)

    @app.websocket("/ws/plume3d")
    async def ws_plume3d(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            session = _get_session()
            await websocket.send_text(json.dumps({"type": "init", "meta": session.meta()}))
            frame = 0
            while True:
                try:
                    raw = await asyncio.wait_for(websocket.receive_text(), timeout=0.065)
                    msg = json.loads(raw)
                    changed = session.apply_command(msg)
                    if changed:
                        await websocket.send_text(json.dumps({"type": "init", "meta": session.meta()}))
                except asyncio.TimeoutError:
                    pass
                except ValueError:
                    pass

                include_slice = (frame % 2 == 0)
                snap = session.tick(0.08, include_slice=include_slice)
                await websocket.send_text(json.dumps({"type": "state", "data": snap}))
                frame += 1
        except WebSocketDisconnect:
            return
        except Exception:
            logger.debug("ws_plume3d closed", exc_info=True)
            return
