"""Unit and physics validation tests for the H2Track V2 3D Filament Engine."""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pytest

from h2track_gas_sim.filament_engine import (
    SENSOR_PROFILES,
    FilamentConfig,
    FilamentEngine,
    OccupancyGridMap,
    OUWindConfig,
    OUWindField,
    SensorChannel,
    load_scene_map,
)
from h2track_gas_sim.gas_types import GasType, get_gas_behavior, get_gas_properties


def _walled_room_with_divider() -> OccupancyGridMap:
    """Create a 10x8m room with a solid dividing wall at x=0 leaving a top gap."""
    gmap = OccupancyGridMap.empty_room(10.0, 8.0, resolution=0.1, name="divider_test")
    # Put solid vertical divider from y=-3.8 to y=+1.5 at x=0 (col 50)
    r_top, c_mid = gmap.world_to_rc(0.0, 1.5)
    r_bot, _ = gmap.world_to_rc(0.0, -3.8)
    gmap.occupied[int(r_top) : int(r_bot) + 1, int(c_mid) - 1 : int(c_mid) + 2] = True
    return gmap


def test_ethanol_preset_is_sinking_and_h2_is_rising() -> None:
    h2 = get_gas_properties("H2")
    eth = get_gas_properties("ethanol")
    assert h2.density_ratio < 0.1
    assert h2.buoyancy_velocity > 0.3
    assert get_gas_behavior(GasType.HYDROGEN) == "rising"

    assert eth.density_ratio > 1.5
    assert eth.buoyancy_velocity < 0.0
    assert get_gas_behavior(GasType.ETHANOL) == "sinking"


def test_h2_rises_significantly_higher_than_ethanol() -> None:
    gmap = OccupancyGridMap.empty_room(10.0, 8.0, resolution=0.1)
    h2_engine = FilamentEngine(
        gmap,
        FilamentConfig(source_x=-2.0, source_y=0.0, source_z=0.5, gas_type="H2", enable_demo_robot=False, seed=7),
        OUWindConfig(mean_speed=0.4, mean_direction_deg=0.0, mode="steady"),
    )
    eth_engine = FilamentEngine(
        gmap,
        FilamentConfig(source_x=-2.0, source_y=0.0, source_z=0.5, gas_type="ETHANOL", enable_demo_robot=False, seed=7),
        OUWindConfig(mean_speed=0.4, mean_direction_deg=0.0, mode="steady"),
    )
    h2_engine.warmup(duration_sec=8.0, dt=0.1)
    eth_engine.warmup(duration_sec=8.0, dt=0.1)

    assert h2_engine.mean_filament_z > 1.4
    assert eth_engine.mean_filament_z < 0.5
    assert h2_engine.mean_filament_z > eth_engine.mean_filament_z + 1.0


def test_filaments_never_penetrate_walls() -> None:
    gmap = _walled_room_with_divider()
    engine = FilamentEngine(
        gmap,
        FilamentConfig(
            source_x=-1.0,
            source_y=-0.5,
            source_z=0.6,
            gas_type="H2",
            enable_demo_robot=False,
            seed=19,
        ),
        OUWindConfig(mean_speed=0.9, mean_direction_deg=0.0, mode="steady"),
    )
    engine.warmup(duration_sec=12.0, dt=0.1)
    assert engine.filament_count > 50
    occ_hits = gmap.is_occupied_world(engine._pos[:, 0], engine._pos[:, 1])
    assert not np.any(occ_hits), "Filaments must never occupy wall cells"


def test_wall_occludes_sensor_concentration_line_of_sight() -> None:
    gmap = _walled_room_with_divider()
    engine = FilamentEngine(
        gmap,
        FilamentConfig(source_x=-0.5, source_y=-1.0, source_z=0.6, gas_type="H2", enable_demo_robot=False, seed=3),
        OUWindConfig(mean_speed=0.0, mode="steady"),
    )
    engine.warmup(duration_sec=4.0, dt=0.1)
    same_side = engine.sample_concentration(-0.5, -1.0, 0.6, check_occlusion=True)
    other_side = engine.sample_concentration(0.5, -1.0, 0.6, check_occlusion=True)
    assert same_side > 1.0
    assert other_side == pytest.approx(0.0, abs=1e-6)


def test_sensor_profiles_show_realistic_lag_ordering() -> None:
    fast_opt = SensorChannel(SENSOR_PROFILES["optical_fast"], seed=1)
    ec = SensorChannel(SENSOR_PROFILES["fast_ec"], seed=1)
    mox = SensorChannel(SENSOR_PROFILES["slow_mox"], seed=1)

    for _ in range(10):  # 1.0 second step response to 100 ppm
        fast_opt.update(100.0, 0.1)
        ec.update(100.0, 0.1)
        mox.update(100.0, 0.1)

    assert fast_opt.reading > ec.reading > mox.reading
    assert fast_opt.reading > 85.0
    assert mox.reading < 25.0


def test_ou_wind_meanders_while_steady_is_constant() -> None:
    steady = OUWindField(OUWindConfig(mean_speed=0.6, mean_direction_deg=15.0, mode="steady"), seed=5)
    vecs_s = [steady.step(0.1) for _ in range(40)]
    assert np.allclose(vecs_s[0], vecs_s[-1])

    ou = OUWindField(OUWindConfig(mean_speed=0.6, mean_direction_deg=15.0, mode="meandering"), seed=5)
    dirs = [ou.step(0.1) for _ in range(80)]
    xs = [v[0] for v in dirs]
    assert np.std(xs) > 0.02


def test_loads_real_baseline_map_and_exports_snapshot() -> None:
    scenes_dir = Path(__file__).resolve().parents[2] / "h2track_bringup" / "scenes"
    gmap, meta = load_scene_map(scenes_dir, "baseline")
    assert gmap.name == "baseline"
    assert gmap.width == 200 and gmap.height == 200
    boxes = gmap.to_compact_wall_boxes(target_grid=60)
    assert len(boxes["boxes"]) > 10

    src = meta.get("gas_source", {})
    engine = FilamentEngine(
        gmap,
        FilamentConfig(source_x=float(src.get("x", -4.0)), source_y=float(src.get("y", 1.95))),
    )
    engine.warmup(duration_sec=5.0, dt=0.1)
    snap = engine.snapshot(slice_height=1.2)
    assert snap["stats"]["filament_count"] > 20
    assert len(snap["slice"]["values"]) == snap["slice"]["res"] ** 2
    assert "reading_low" in snap["robot"] and "reading_high" in snap["robot"]


def test_headless_throughput_exceeds_200_steps_per_sec() -> None:
    gmap = OccupancyGridMap.empty_room(10.0, 8.0, resolution=0.1)
    engine = FilamentEngine(
        gmap,
        FilamentConfig(gas_type="H2", enable_demo_robot=True, max_filaments=300, seed=11),
    )
    engine.warmup(duration_sec=5.0, dt=0.1)
    t0 = time.perf_counter()
    steps = 150
    for _ in range(steps):
        engine.step(0.05)
    elapsed = time.perf_counter() - t0
    rate = steps / max(elapsed, 1e-6)
    assert rate > 200.0, f"Expected >200 steps/sec, got {rate:.1f}"
