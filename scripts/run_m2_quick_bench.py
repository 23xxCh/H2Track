"""Quick headless M2 benchmark: Entrotaxis vs PF-MAP vs Surge-Cast (zero ROS deps)."""

from __future__ import annotations

import math
import statistics
import time
from pathlib import Path

from h2track_gas_sim.filament_engine import (
    SENSOR_PROFILES,
    FilamentConfig,
    FilamentEngine,
    OUWindConfig,
    load_scene_map,
)
from h2track_tracking.belief_filter import BeliefConfig, BeliefParticleFilter
from h2track_tracking.entrotaxis import PlannerConfig, SourceSearchPlanner, compute_next_waypoint
from h2track_tracking.lag_compensator import LagCompensatorConfig, SensorLagCompensator


def run_trial(scene: str, strategy: str, sensor_key: str, use_lag_comp: bool, seed: int) -> dict:
    scenes_dir = Path(__file__).resolve().parents[1] / "src" / "h2track_bringup" / "scenes"
    gmap, meta = load_scene_map(scenes_dir, scene)
    src = meta.get("gas_source", {})
    sx, sy = float(src.get("x", -3.8)), float(src.get("y", 1.9))

    eng = FilamentEngine(
        gmap,
        FilamentConfig(
            source_x=sx,
            source_y=sy,
            gas_type="H2",
            sensor_profile=sensor_key,
            enable_demo_robot=False,
            seed=seed,
        ),
        OUWindConfig(mean_speed=0.55, mean_direction_deg=-12.0, mode="meandering"),
    )
    eng.warmup(8.0, 0.1)
    pf = BeliefParticleFilter(gmap.occupied, gmap.x_min, gmap.x_max, gmap.y_min, gmap.y_max, BeliefConfig(seed=seed))
    planner = SourceSearchPlanner(pf, PlannerConfig(strategy=strategy))
    sp = SENSOR_PROFILES[sensor_key]
    lag_l = SensorLagCompensator(LagCompensatorConfig(tau_rise=sp.response_tau, tau_fall=sp.recovery_tau))
    lag_h = SensorLagCompensator(LagCompensatorConfig(tau_rise=sp.response_tau, tau_fall=sp.recovery_tau))

    dt = 0.15
    max_steps = 320  # 48 simulated seconds
    dist_traveled = 0.0
    t_plan_ms = []
    dec = planner.decide(eng.robot_x, eng.robot_y, *eng.wind.vector, 0.0)
    success = False

    for step in range(max_steps):
        eng.step(dt)
        cl = lag_l.update(eng.sensor_low.reading, dt)
        ch = lag_h.update(eng.sensor_high.reading, dt)
        obs = max(cl, ch) if use_lag_comp else max(eng.sensor_low.reading, eng.sensor_high.reading)
        wx, wy = eng.wind.vector
        pf.update(eng.robot_x, eng.robot_y, obs, wx, wy)

        if step % 3 == 0:
            t0 = time.perf_counter()
            dec = planner.decide(eng.robot_x, eng.robot_y, wx, wy, obs)
            t_plan_ms.append((time.perf_counter() - t0) * 1000.0)

        mx, my, std_m = pf.estimate()
        err_est = math.hypot(mx - sx, my - sy)
        if err_est < 1.25 and (dec.mode == "SOURCE_FOUND" or std_m < 1.1):
            success = True
            break

        wx_pt, wy_pt = compute_next_waypoint(pf, eng.robot_x, eng.robot_y, dec.target_x, dec.target_y)
        dx, dy = wx_pt - eng.robot_x, wy_pt - eng.robot_y
        d = math.hypot(dx, dy)
        if d > 0.05:
            mv = min(d, 0.85 * dt)
            nx, ny = eng.robot_x + dx / d * mv, eng.robot_y + dy / d * mv
            if not bool(gmap.is_occupied_world(nx, ny)):
                eng.robot_x, eng.robot_y = nx, ny
                dist_traveled += mv

    mx, my, _ = pf.estimate()
    _, h_end = pf.posterior_grid()
    return {
        "success": success,
        "err": math.hypot(mx - sx, my - sy),
        "entropy": h_end,
        "time_s": (step + 1) * dt,
        "dist_m": dist_traveled,
        "plan_ms": statistics.mean(t_plan_ms) if t_plan_ms else 0.0,
    }


def main() -> None:
    print("Strategy       | LagComp | Sensor   | Success | AvgErr(m) | Entropy(b) | Time(s) | Plan(ms)")
    print("-" * 88)
    for strat, lag, sensor in [
        ("surge_cast", False, "fast_ec"),
        ("pf_map", False, "fast_ec"),
        ("entrotaxis", False, "fast_ec"),
        ("entrotaxis", True, "fast_ec"),
        ("entrotaxis", False, "slow_mox"),
        ("entrotaxis", True, "slow_mox"),
    ]:
        rows = [run_trial("baseline", strat, sensor, lag, seed=10 + i) for i in range(6)]
        sr = 100.0 * sum(r["success"] for r in rows) / len(rows)
        print(
            f"{strat:14s} | {str(lag):7s} | {sensor:8s} | {sr:6.1f}% | "
            f"{statistics.mean(r['err'] for r in rows):9.2f} | "
            f"{statistics.mean(r['entropy'] for r in rows):10.2f} | "
            f"{statistics.mean(r['time_s'] for r in rows):7.1f} | "
            f"{statistics.mean(r['plan_ms'] for r in rows):8.2f}"
        )


if __name__ == "__main__":
    main()
