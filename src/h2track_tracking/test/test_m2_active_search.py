"""Unit & performance tests for M2 lag compensator, Entrotaxis planner, and BFS steering."""

from __future__ import annotations

import math
import time

import numpy as np

from h2track_tracking.belief_filter import BeliefConfig, BeliefParticleFilter
from h2track_tracking.entrotaxis import PlannerConfig, SourceSearchPlanner, compute_next_waypoint
from h2track_tracking.lag_compensator import LagCompensatorConfig, SensorLagCompensator


def _walled_room() -> np.ndarray:
    occ = np.zeros((40, 40), dtype=bool)
    occ[:1, :] = occ[-1:, :] = occ[:, :1] = occ[:, -1:] = True
    occ[12:39, 19:21] = True  # vertical wall with gap at top
    return occ


def test_lag_compensator_accelerates_rising_step_and_passes_optical() -> None:
    comp = SensorLagCompensator(LagCompensatorConfig(tau_rise=8.0, tau_fall=20.0, gain=0.8))
    # Simulated slow MOX ramp (first-order lag toward 100 ppm)
    c_meas = 0.0
    dt = 0.2
    raw_series, comp_series = [], []
    for _ in range(15):
        c_meas += (1.0 - math.exp(-dt / 8.0)) * (100.0 - c_meas)
        raw_series.append(c_meas)
        comp_series.append(comp.update(c_meas, dt))
    assert comp_series[-1] > raw_series[-1] + 20.0

    # Optical fast sensor (tau < 0.5) should pass through cleanly
    opt = SensorLagCompensator(LagCompensatorConfig(tau_rise=0.3, tau_fall=0.5))
    assert opt.update(42.0, 0.1) == 42.0
    assert abs(opt.update(55.0, 0.1) - 55.0) < 1e-6


def test_entrotaxis_produces_positive_ig_and_respects_rk3566_budget() -> None:
    occ = _walled_room()
    pf = BeliefParticleFilter(occ, -5.0, 5.0, -5.0, 5.0, BeliefConfig(n_particles=300, seed=1))
    planner = SourceSearchPlanner(pf, PlannerConfig(strategy="entrotaxis", n_candidates=10))

    t0 = time.perf_counter()
    dec = planner.decide(-2.5, 0.5, 0.5, 0.0, 8.0, lel_pct=5.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(dec.candidates) >= 6
    assert dec.best_ig >= 0.0
    assert elapsed_ms < 50.0, f"Entrotaxis step too slow for RK3566: {elapsed_ms:.1f}ms"


def test_entrotaxis_switches_to_safety_flank_at_critical_lel() -> None:
    occ = np.zeros((30, 30), dtype=bool)
    occ[:1, :] = occ[-1:, :] = occ[:, :1] = occ[:, -1:] = True
    pf = BeliefParticleFilter(occ, -5.0, 5.0, -5.0, 5.0, BeliefConfig(n_particles=200, seed=2))
    planner = SourceSearchPlanner(pf, PlannerConfig(strategy="entrotaxis", critical_lel_pct=25.0))
    dec = planner.decide(0.0, 0.0, 0.4, 0.0, 120.0, lel_pct=45.0)
    assert dec.mode == "SAFETY_FLANK"


def test_bfs_waypoint_routes_around_dividing_wall() -> None:
    occ = _walled_room()
    pf = BeliefParticleFilter(occ, -5.0, 5.0, -5.0, 5.0, BeliefConfig(n_particles=100))
    # Robot at (-1.5, -2.0), goal at (1.5, -2.0) across the wall; first step must head NORTH (+y) toward gap!
    wx, wy = compute_next_waypoint(pf, -1.5, -2.0, 1.5, -2.0)
    assert wy > -2.0, f"Expected BFS detour northward around wall, got ({wx:.2f}, {wy:.2f})"


def test_thin_wall_blocked_in_geodesic_grid() -> None:
    # A 1-pixel vertical wall inside a 200x200 fine grid must NOT be erased by coarse downsampling.
    occ = np.zeros((200, 200), dtype=bool)
    occ[40:180, 99:101] = True
    pf = BeliefParticleFilter(occ, -5.0, 5.0, -5.0, 5.0, BeliefConfig(n_particles=120, seed=3))
    r_mid, c_mid = pf.geo.world_to_cell(0.0, 0.0)
    assert pf.geo.blocked[r_mid, c_mid], "Thin wall must remain blocked in coarse GeodesicGrid"


def test_global_sweep_patrols_clean_air_and_honest_mode() -> None:
    occ = np.zeros((40, 40), dtype=bool)
    occ[:1, :] = occ[-1:, :] = occ[:, :1] = occ[:, -1:] = True
    pf = BeliefParticleFilter(occ, -5.0, 5.0, -5.0, 5.0, BeliefConfig(n_particles=200, seed=4))
    planner = SourceSearchPlanner(pf, PlannerConfig(strategy="entrotaxis"))
    dec = planner.decide(0.0, 0.0, 0.8, 0.0, 0.5, lel_pct=0.1)
    assert dec.mode == "PATROL"
    assert math.hypot(dec.target_x, dec.target_y) >= 1.2


def test_lag_compensator_suppresses_low_ppm_noise_spike() -> None:
    comp = SensorLagCompensator(LagCompensatorConfig(tau_rise=2.0, tau_fall=5.0, gain=0.85))
    comp.update(0.4, 0.08)
    out = comp.update(1.9, 0.08)
    assert out < 6.0, f"Low-ppm noise spike blew up to {out:.2f} ppm"
