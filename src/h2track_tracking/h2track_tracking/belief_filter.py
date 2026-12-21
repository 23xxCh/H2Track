"""Obstacle-aware Bayesian Particle Filter with unknown source strength.

Eliminates the "inverse crime" found in naive gas trackers:
- Never accesses the simulator's true filament positions or source mass/strength.
- Uses map-aware geodesic distance (BFS on a downsampled occupancy grid) so
  posterior belief wraps around walls and corridors instead of leaking through.
- Uses a soft binary/graded detection likelihood tailored to intermittent plumes.
- Estimates Shannon entropy (bits) of the posterior belief for active search
  (Entrotaxis / Infotaxis) and exposes (x_est, y_est, std_m) + particle cloud.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass
class BeliefConfig:
    n_particles: int = 320
    hit_threshold: float = 10.0  # ppm threshold for plume hit (robust to 0.5–5x unknown leak scale)
    hit_softness: float = 7.0  # logistic temperature (ppm)
    plume_length_m: float = 5.5  # characteristic downwind reach
    plume_half_width_m: float = 1.4  # lateral spread scale
    detection_floor: float = 0.04  # false-positive hit rate far from source
    detection_peak: float = 0.92  # detection probability near source downwind
    resample_ess_ratio: float = 0.55
    roughen_sigma_m: float = 0.14
    grid_res: int = 24  # posterior probability heatmap resolution
    seed: int = 2026


class GeodesicGrid:
    """Fast BFS geodesic distance solver on a coarse occupancy grid (RK3566-friendly)."""

    def __init__(
        self,
        occupied: np.ndarray,
        x_min: float,
        x_max: float,
        y_min: float,
        y_max: float,
        *,
        coarse_size: int = 32,
    ) -> None:
        self.x_min = float(x_min)
        self.x_max = float(x_max)
        self.y_min = float(y_min)
        self.y_max = float(y_max)
        h, w = occupied.shape
        sr = max(1, int(math.ceil(h / coarse_size)))
        sc = max(1, int(math.ceil(w / coarse_size)))
        ch = int(math.ceil(h / sr))
        cw = int(math.ceil(w / sc))
        self.ch, self.cw = ch, cw
        self.cell_dx = (self.x_max - self.x_min) / cw
        self.cell_dy = (self.y_max - self.y_min) / ch
        self.cell_step = 0.5 * (self.cell_dx + self.cell_dy)

        self.blocked = np.zeros((ch, cw), dtype=bool)
        for r in range(ch):
            r0, r1 = r * sr, min(h, (r + 1) * sr)
            for c in range(cw):
                c0, c1 = c * sc, min(w, (c + 1) * sc)
                if np.mean(occupied[r0:r1, c0:c1]) >= 0.12:
                    self.blocked[r, c] = True

        self._dist_cache: dict[tuple[int, int], np.ndarray] = {}
        self._blocked_flat: list[bool] = self.blocked.ravel().tolist()
        orth = self.cell_step
        diag = self.cell_step * 1.4142135623730951
        cw = self.cw
        self._adj: list[list[tuple[int, float]]] = [[] for _ in range(self.ch * cw)]
        blocked_flat = self._blocked_flat
        for r in range(self.ch):
            base = r * cw
            for c in range(cw):
                u = base + c
                if blocked_flat[u]:
                    continue
                adj_u = self._adj[u]
                for dr, dc, step in (
                    (-1, 0, orth), (1, 0, orth), (0, -1, orth), (0, 1, orth),
                    (-1, -1, diag), (-1, 1, diag), (1, -1, diag), (1, 1, diag),
                ):
                    nr, nc = r + dr, c + dc
                    if 0 <= nr < self.ch and 0 <= nc < cw:
                        v = nr * cw + nc
                        if not blocked_flat[v]:
                            adj_u.append((v, step))

    def world_to_cell(self, x: float, y: float) -> tuple[int, int]:
        c = int(np.clip(math.floor((x - self.x_min) / self.cell_dx), 0, self.cw - 1))
        r = int(np.clip(self.ch - 1 - math.floor((y - self.y_min) / self.cell_dy), 0, self.ch - 1))
        return r, c

    def _nearest_free_cell(self, r: int, c: int) -> tuple[int, int]:
        if not self.blocked[r, c]:
            return r, c
        best = (r, c)
        best_d = 1e9
        for rr in range(self.ch):
            for cc in range(self.cw):
                if not self.blocked[rr, cc]:
                    d = (rr - r) ** 2 + (cc - c) ** 2
                    if d < best_d:
                        best_d = d
                        best = (rr, cc)
        return best

    def distance_map_from(self, x: float, y: float) -> np.ndarray:
        """Compute geodesic distance (m) from (x, y) to every cell using 8-connected Dijkstra."""
        r0, c0 = self._nearest_free_cell(*self.world_to_cell(x, y))
        key = (r0, c0)
        if key in self._dist_cache:
            return self._dist_cache[key]

        n_cells = self.ch * self.cw
        flat_dist = [99.0] * n_cells
        start = r0 * self.cw + c0
        flat_dist[start] = 0.0
        pq: list[tuple[float, int]] = [(0.0, start)]
        adj = self._adj
        heappop = heapq.heappop
        heappush = heapq.heappush
        while pq:
            d_cur, u = heappop(pq)
            if d_cur > flat_dist[u]:
                continue
            for v, step in adj[u]:
                nd = d_cur + step
                if nd < flat_dist[v]:
                    flat_dist[v] = nd
                    heappush(pq, (nd, v))
        dist = np.asarray(flat_dist, dtype=np.float32).reshape(self.ch, self.cw)

        if len(self._dist_cache) > 512:
            self._dist_cache.clear()
        self._dist_cache[key] = dist
        return dist

    def sample_distances(self, origin_x: float, origin_y: float, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
        dmap = self.distance_map_from(origin_x, origin_y)
        cs = np.clip(np.floor((xs - self.x_min) / self.cell_dx).astype(np.int32), 0, self.cw - 1)
        rs = np.clip(self.ch - 1 - np.floor((ys - self.y_min) / self.cell_dy).astype(np.int32), 0, self.ch - 1)
        return dmap[rs, cs]


class BeliefParticleFilter:
    """Obstacle-aware unknown-strength PF for gas leak source localization."""

    def __init__(
        self,
        occupied: np.ndarray,
        x_min: float,
        x_max: float,
        y_min: float,
        y_max: float,
        config: BeliefConfig | None = None,
    ) -> None:
        self.cfg = config or BeliefConfig()
        self.occupied = np.asarray(occupied, dtype=bool)
        self.x_min, self.x_max = float(x_min), float(x_max)
        self.y_min, self.y_max = float(y_min), float(y_max)
        self._rng = np.random.default_rng(self.cfg.seed)
        self.geo = GeodesicGrid(self.occupied, self.x_min, self.x_max, self.y_min, self.y_max, coarse_size=32)

        self._free_rc = np.argwhere(~self.geo.blocked)
        if len(self._free_rc) == 0:
            self._free_rc = np.array([[self.geo.ch // 2, self.geo.cw // 2]], dtype=np.int32)

        self.particles = np.zeros((self.cfg.n_particles, 2), dtype=np.float32)
        self.weights = np.full(self.cfg.n_particles, 1.0 / self.cfg.n_particles, dtype=np.float64)
        self.max_obs_ppm = 0.0
        self.best_obs_pose: tuple[float, float] | None = None
        self.hit_count = 0
        self._last_update_pose: tuple[float, float] | None = None
        self._empty_at_est_count = 0
        self.reset()

    def reset(self) -> None:
        idx = self._rng.integers(0, len(self._free_rc), size=self.cfg.n_particles)
        rc = self._free_rc[idx]
        jx = self._rng.uniform(0.15, 0.85, size=self.cfg.n_particles)
        jy = self._rng.uniform(0.15, 0.85, size=self.cfg.n_particles)
        xs = self.x_min + (rc[:, 1] + jx) * self.geo.cell_dx
        ys = self.y_max - (rc[:, 0] + jy) * self.geo.cell_dy
        self.particles = np.stack([xs, ys], axis=1).astype(np.float32)
        self.weights = np.full(self.cfg.n_particles, 1.0 / self.cfg.n_particles, dtype=np.float64)
        self.max_obs_ppm = 0.0
        self.best_obs_pose = None
        self.hit_count = 0
        self._last_update_pose = None
        self._empty_at_est_count = 0

    def soft_reset(self) -> None:
        """Softly flatten belief after major wind shift while preserving best gas memory."""
        self.weights = np.full(self.cfg.n_particles, 1.0 / self.cfg.n_particles, dtype=np.float64)
        self._empty_at_est_count = 0
        self._last_update_pose = None
        self.reset()

    def _detection_probability(
        self,
        robot_x: float,
        robot_y: float,
        wind_x: float,
        wind_y: float,
    ) -> np.ndarray:
        """Probability of observing gas hit at robot pose given each particle as leak source."""
        px = self.particles[:, 0]
        py = self.particles[:, 1]
        geo_d = self.geo.sample_distances(robot_x, robot_y, px, py)

        dx = robot_x - px
        dy = robot_y - py
        wn = math.hypot(wind_x, wind_y)
        if wn > 0.08:
            ux, uy = wind_x / wn, wind_y / wn
            along = dx * ux + dy * uy
            euclid2 = dx * dx + dy * dy
            cross2 = np.maximum(0.0, euclid2 - along * along)
            sigma_lat = self.cfg.plume_half_width_m * (0.55 + 0.20 * np.maximum(0.0, along))
            lat_term = np.exp(-cross2 / (2.0 * sigma_lat * sigma_lat))
            # Soft upwind cutoff tolerates wall-bouncing / turbulent eddy blow-back
            downwind_mask = np.where(along >= -0.35, 1.0, np.exp(-((along + 0.35) ** 2) / 1.4))
            # Flat-top wind-scaled downwind reach prevents collapsing the leak onto
            # the robot's current downwind spot when smelling strong gas 3-6 m downstream!
            reach_scale = 5.5 + 2.0 * min(wn, 2.0)
            reach_term = np.exp(-np.maximum(0.0, geo_d - 2.4) / reach_scale)
            euclid = np.sqrt(euclid2) + 1e-4
            detour_ratio = geo_d / euclid
            occlusion_term = np.where(detour_ratio > 1.55, np.exp(-1.5 * (detour_ratio - 1.55)), 1.0)
            p_raw = reach_term * lat_term * downwind_mask * occlusion_term
        else:
            p_raw = np.exp(-geo_d / 3.8)

        return np.clip(
            self.cfg.detection_floor + (self.cfg.detection_peak - self.cfg.detection_floor) * p_raw,
            0.01,
            0.98,
        )

    def update(
        self,
        robot_x: float,
        robot_y: float,
        observed_ppm: float,
        wind_x: float,
        wind_y: float,
        *,
        min_move_m: float = 0.22,
    ) -> None:
        """Bayesian weight update from a spatially independent sensor measurement."""
        obs = max(0.0, float(observed_ppm))
        if obs > self.max_obs_ppm:
            self.max_obs_ppm = obs
            if obs >= self.cfg.hit_threshold:
                self.best_obs_pose = (float(robot_x), float(robot_y))
        elif self.best_obs_pose is None and obs >= self.cfg.hit_threshold:
            self.best_obs_pose = (float(robot_x), float(robot_y))

        # Relative adaptive threshold: once the robot has seen a strong peak (e.g. 60 ppm),
        # a weak 10 ppm tail far downwind must NOT collapse particles onto the tail!
        eff_thresh = max(self.cfg.hit_threshold, 0.30 * self.max_obs_ppm)
        is_strong_hit = obs >= eff_thresh
        if obs >= self.cfg.hit_threshold:
            self.hit_count += 1

        # Anti-false-collapse guard: if standing right on the collapsed estimate with weak gas,
        # reject that spot and re-seed particles upwind of the true hottest observation!
        if self.hit_count >= 4 and self.max_obs_ppm >= 15.0:
            mx, my, std_m = self.estimate()
            if math.hypot(robot_x - mx, robot_y - my) < 1.15 and std_m < 1.2 and obs < 0.35 * self.max_obs_ppm:
                self._empty_at_est_count += 1
                if self._empty_at_est_count >= 5:
                    self._reseed_upwind_of_peak(wind_x, wind_y)
                    self._empty_at_est_count = 0
                    return
            elif obs >= 0.45 * self.max_obs_ppm:
                self._empty_at_est_count = 0

        # Mild spatial-decorrelation update: only skip identical stationary miss reads
        if self._last_update_pose is not None and not is_strong_hit:
            dx = robot_x - self._last_update_pose[0]
            dy = robot_y - self._last_update_pose[1]
            if dx * dx + dy * dy < min_move_m * min_move_m:
                return
        self._last_update_pose = (robot_x, robot_y)

        soft = max(self.cfg.hit_softness, 0.14 * self.max_obs_ppm)
        z = float(np.clip((obs - eff_thresh) / max(0.1, soft), -20.0, 20.0))
        hit_prob = 1.0 / (1.0 + math.exp(-z))

        p_det = self._detection_probability(robot_x, robot_y, wind_x, wind_y)
        lik = hit_prob * p_det + (1.0 - hit_prob) * (1.0 - 0.78 * p_det)
        # Strong peaks near best_obs tighten sharply; weak misses stay gentle
        if obs >= 0.65 * max(self.max_obs_ppm, 1.0) and obs >= 25.0:
            power = 0.72
        elif hit_prob > 0.5:
            power = 0.45
        else:
            power = 0.22
        lik = np.power(np.clip(lik, 2e-3, 1.0), power)

        # Range-tightening on very intense hits (>=50 ppm or near peak) + upwind bias
        wn = math.hypot(wind_x, wind_y)
        if is_strong_hit and obs >= 45.0:
            geo_d = self.geo.sample_distances(robot_x, robot_y, self.particles[:, 0], self.particles[:, 1])
            lik *= np.exp(-np.maximum(0.0, geo_d - 1.2) / 2.2)
        if wn > 0.15 and is_strong_hit and obs >= 20.0:
            ux, uy = wind_x / wn, wind_y / wn
            along = (robot_x - self.particles[:, 0]) * ux + (robot_y - self.particles[:, 1]) * uy
            lik *= np.where(along >= -0.2, 1.0 + 0.40 * np.exp(-((along - 1.2) ** 2) / 3.8), 0.72)

        self.weights *= lik
        w_sum = float(np.sum(self.weights))
        if w_sum <= 1e-12 or not math.isfinite(w_sum):
            self.reset()
            return
        self.weights /= w_sum

        ess = 1.0 / float(np.sum(self.weights * self.weights))
        if ess < self.cfg.n_particles * self.cfg.resample_ess_ratio:
            self._systematic_resample(wind_x, wind_y)

    def _reseed_upwind_of_peak(self, wind_x: float, wind_y: float) -> None:
        """Recover from false collapse by spreading belief upwind of best_obs_pose."""
        if self.best_obs_pose is None:
            self.reset()
            return
        bx, by = self.best_obs_pose
        n = self.cfg.n_particles
        n_glob = n // 3
        n_up = n - n_glob
        wn = math.hypot(wind_x, wind_y)
        ux, uy = (wind_x / wn, wind_y / wn) if wn > 0.1 else (1.0, 0.0)
        pts = np.zeros((n, 2), dtype=np.float32)
        for i in range(n_up):
            # Sample cone upwind of peak hit: 0..5.5 m upstream, +/- 1.8 m crosswind
            dist_up = float(self._rng.uniform(0.0, 5.5))
            lat = float(self._rng.normal(0.0, 1.05))
            px = float(np.clip(bx - ux * dist_up - uy * lat, self.x_min + 0.25, self.x_max - 0.25))
            py = float(np.clip(by - uy * dist_up + ux * lat, self.y_min + 0.25, self.y_max - 0.25))
            r, c = self.geo.world_to_cell(px, py)
            if self.geo.blocked[r, c]:
                fr, fc = self.geo._nearest_free_cell(r, c)
                px = self.x_min + (fc + 0.5) * self.geo.cell_dx
                py = self.y_max - (fr + 0.5) * self.geo.cell_dy
            pts[i] = (px, py)
        r_idx = self._rng.integers(0, len(self._free_rc), size=n_glob)
        rc = self._free_rc[r_idx]
        ex = self.x_min + (rc[:, 1] + self._rng.uniform(0.15, 0.85, size=n_glob)) * self.geo.cell_dx
        ey = self.y_max - (rc[:, 0] + self._rng.uniform(0.15, 0.85, size=n_glob)) * self.geo.cell_dy
        pts[n_up:] = np.stack([ex, ey], axis=1).astype(np.float32)
        self.particles = pts
        self.weights = np.full(n, 1.0 / n, dtype=np.float64)

    def _systematic_resample(self, wind_x: float = 0.0, wind_y: float = 0.0) -> None:
        n = self.cfg.n_particles
        # Stronger global exploration fraction when no strong hit has been seen yet
        n_rand = max(1, int(n * (0.02 if self.max_obs_ppm >= 45.0 else (0.04 if self.hit_count >= 3 else 0.16))))
        n_keep = n - n_rand
        positions = (np.arange(n_keep) + float(self._rng.random())) / n_keep
        cdf = np.cumsum(self.weights)
        idx = np.clip(np.searchsorted(cdf, positions), 0, n - 1)
        resampled = self.particles[idx].copy()
        noise = self._rng.normal(0.0, self.cfg.roughen_sigma_m, size=resampled.shape).astype(np.float32)
        resampled += noise

        # Re-project any particle pushed into a wall back to a valid position
        for i in range(n_keep):
            r, c = self.geo.world_to_cell(float(resampled[i, 0]), float(resampled[i, 1]))
            if self.geo.blocked[r, c]:
                resampled[i] = self.particles[idx[i]]

        # Inject exploratory particles: half global, half upwind of best observed gas peak
        n_up = (n_rand // 2) if self.best_obs_pose is not None else 0
        n_glob = n_rand - n_up
        r_idx = self._rng.integers(0, len(self._free_rc), size=n_glob)
        rc = self._free_rc[r_idx]
        ex = self.x_min + (rc[:, 1] + self._rng.uniform(0.15, 0.85, size=n_glob)) * self.geo.cell_dx
        ey = self.y_max - (rc[:, 0] + self._rng.uniform(0.15, 0.85, size=n_glob)) * self.geo.cell_dy
        glob_pts = np.stack([ex, ey], axis=1).astype(np.float32)
        if n_up > 0 and self.best_obs_pose is not None:
            bx, by = self.best_obs_pose
            wn = math.hypot(wind_x, wind_y)
            ux, uy = (wind_x / wn, wind_y / wn) if wn > 0.1 else (1.0, 0.0)
            up_pts = np.zeros((n_up, 2), dtype=np.float32)
            for i in range(n_up):
                max_du = 2.6 if self.max_obs_ppm >= 45.0 else 4.8
                du = float(self._rng.uniform(0.0, max_du))
                lat = float(self._rng.normal(0.0, 0.75 if self.max_obs_ppm >= 45.0 else 1.0))
                px = float(np.clip(bx - ux * du - uy * lat, self.x_min + 0.25, self.x_max - 0.25))
                py = float(np.clip(by - uy * du + ux * lat, self.y_min + 0.25, self.y_max - 0.25))
                rr, cc = self.geo.world_to_cell(px, py)
                if self.geo.blocked[rr, cc]:
                    fr, fc = self.geo._nearest_free_cell(rr, cc)
                    px = self.x_min + (fc + 0.5) * self.geo.cell_dx
                    py = self.y_max - (fr + 0.5) * self.geo.cell_dy
                up_pts[i] = (px, py)
            explorers = np.vstack([glob_pts, up_pts])
        else:
            explorers = glob_pts

        self.particles = np.vstack([resampled, explorers])
        self.weights = np.full(n, 1.0 / n, dtype=np.float64)

    def estimate(self) -> tuple[float, float, float]:
        """Return weighted mean (x, y, std_m)."""
        mx = float(np.sum(self.weights * self.particles[:, 0]))
        my = float(np.sum(self.weights * self.particles[:, 1]))
        vx = float(np.sum(self.weights * (self.particles[:, 0] - mx) ** 2))
        vy = float(np.sum(self.weights * (self.particles[:, 1] - my) ** 2))
        return mx, my, math.sqrt(max(0.0, vx + vy))

    def posterior_grid(self) -> tuple[np.ndarray, float]:
        """Compute normalized (grid_res x grid_res) posterior probability & Shannon entropy (bits)."""
        res = self.cfg.grid_res
        hist, _, _ = np.histogram2d(
            self.particles[:, 1],  # row (y)
            self.particles[:, 0],  # col (x)
            bins=res,
            range=[[self.y_min, self.y_max], [self.x_min, self.x_max]],
            weights=self.weights,
        )
        # Mild smoothing for clean heatmap rendering (row 0 = y_min)
        p = np.pad(hist.astype(np.float32), 1, mode="constant")
        smooth = (
            p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:]
            + p[1:-1, :-2] + 4.0 * p[1:-1, 1:-1] + p[1:-1, 2:]
            + p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]
        ) / 12.0
        total = float(np.sum(smooth))
        if total > 1e-12:
            prob = smooth / total
        else:
            prob = np.full((res, res), 1.0 / (res * res), dtype=np.float32)
        nz = prob[prob > 1e-10]
        entropy_bits = float(-np.sum(nz * np.log2(nz)))
        return prob, entropy_bits

    def snapshot(self, *, true_source: tuple[float, float] | None = None) -> dict[str, Any]:
        mx, my, std_m = self.estimate()
        grid, entropy = self.posterior_grid()
        max_p = float(np.max(grid)) if grid.size else 1.0
        norm_grid = (grid / max_p) if max_p > 1e-9 else grid
        w_max = float(np.max(self.weights)) if len(self.weights) else 1.0
        # Subsample up to 220 particles for compact WebSocket frames
        step = max(1, len(self.particles) // 220)
        pts = [
            [
                round(float(self.particles[i, 0]), 3),
                round(float(self.particles[i, 1]), 3),
                round(float(self.weights[i] / max(w_max, 1e-9)), 3),
            ]
            for i in range(0, len(self.particles), step)
        ]
        err = None
        if true_source is not None:
            err = round(math.hypot(mx - true_source[0], my - true_source[1]), 3)
        return {
            "particles": pts,
            "estimate": {"x": round(mx, 3), "y": round(my, 3), "std": round(std_m, 3), "err": err},
            "entropy_bits": round(entropy, 2),
            "max_entropy_bits": round(math.log2(self.cfg.grid_res * self.cfg.grid_res), 2),
            "grid_res": int(self.cfg.grid_res),
            "grid": [round(float(v), 3) for v in norm_grid.ravel()],
        }
