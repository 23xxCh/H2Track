"""Tests for geodesic unknown-strength BeliefParticleFilter."""

from __future__ import annotations

import math

import numpy as np

from h2track_tracking.belief_filter import BeliefConfig, BeliefParticleFilter, GeodesicGrid


def _room_with_wall() -> np.ndarray:
    occ = np.zeros((40, 40), dtype=bool)
    occ[:1, :] = occ[-1:, :] = occ[:, :1] = occ[:, -1:] = True
    # Vertical dividing wall leaving a gap at top (rows 0..8)
    occ[8:, 19:21] = True
    return occ


def test_geodesic_distance_respects_walls() -> None:
    occ = _room_with_wall()
    geo = GeodesicGrid(occ, -5.0, 5.0, -5.0, 5.0, coarse_size=20)
    # Direct distance across wall at y=-2 is 2.0m, geodesic must detour over the top!
    d = float(geo.sample_distances(-1.0, -2.0, np.array([1.0]), np.array([-2.0]))[0])
    assert d > 6.5, f"Expected wall detour > 6.5m, got {d:.2f}m"


def test_belief_filter_converges_and_lowers_entropy() -> None:
    occ = np.zeros((40, 40), dtype=bool)
    occ[:1, :] = occ[-1:, :] = occ[:, :1] = occ[:, -1:] = True
    pf = BeliefParticleFilter(occ, -5.0, 5.0, -5.0, 5.0, BeliefConfig(n_particles=300, seed=7))
    _, h_init = pf.posterior_grid()

    true_src = (-2.0, 1.0)
    # Feed realistic downwind hits and upwind misses (wind blowing +X)
    obs = [
        (-1.0, 1.0, 18.0),
        (0.0, 1.0, 12.0),
        (-3.5, 1.0, 0.0),
        (-2.0, 3.0, 0.0),
        (-2.0, -1.5, 0.0),
        (-1.2, 0.8, 22.0),
        (-1.6, 1.0, 28.0),
    ]
    for _ in range(3):
        for rx, ry, ppm in obs:
            pf.update(rx, ry, ppm, 0.6, 0.0)

    mx, my, std_m = pf.estimate()
    _, h_end = pf.posterior_grid()
    err = math.hypot(mx - true_src[0], my - true_src[1])
    assert h_end < h_init - 0.8
    assert err < 2.2, f"Expected localization error < 2.2m, got {err:.2f}m"
    assert std_m < 3.0


def test_belief_snapshot_schema() -> None:
    occ = np.zeros((20, 20), dtype=bool)
    pf = BeliefParticleFilter(occ, -5.0, 5.0, -5.0, 5.0, BeliefConfig(n_particles=120, grid_res=16))
    snap = pf.snapshot(true_source=(-1.0, 2.0))
    assert len(snap["particles"]) > 0
    assert len(snap["grid"]) == 16 * 16
    assert snap["estimate"]["err"] is not None
    assert snap["entropy_bits"] > 0
