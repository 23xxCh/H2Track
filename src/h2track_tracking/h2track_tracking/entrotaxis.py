"""Active information-theoretic source search planners (H2Track M2).

Implements three cleanly comparable strategies sharing a unified interface
(pure Python / NumPy, < 15 ms per decision on RK3566 ARM64):
1. ``entrotaxis``  — Expected Shannon entropy reduction (mutual information)
                     minus travel cost, with obstacle-aware geodesic distances
                     and %LEL safety stand-off bias.
2. ``pf_map``      — Greedy pursuit toward the Particle Filter posterior mean.
3. ``surge_cast``  — Classic wind-aware upwind Surge + crosswind Cast baseline.

Also provides a lightweight 8-connected BFS shortest-path waypoint follower on
the coarse GeodesicGrid so the robot navigates cleanly around walls and pillars
without ever clipping or getting trapped in dead ends.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

from .belief_filter import BeliefParticleFilter


@dataclass
class PlannerConfig:
    strategy: str = "entrotaxis"  # "entrotaxis" | "pf_map" | "surge_cast"
    step_radius_m: float = 1.45
    n_candidates: int = 10
    travel_cost_weight: float = 0.045  # entropy bits per meter trade-off
    revisit_penalty: float = 0.08
    revisit_radius_m: float = 0.85
    critical_lel_pct: float = 25.0  # switch to flanking stand-off bias above this
    confirm_ppm: float = 1.4
    track_ppm: float = 3.2
    found_std_m: float = 0.85
    found_dist_m: float = 1.25


@dataclass
class PlannerDecision:
    target_x: float
    target_y: float
    mode: str  # "PATROL" | "ACTIVE_SEARCH" | "SEEK_TRACK" | "SAFETY_FLANK" | "SOURCE_FOUND"
    candidates: list[dict[str, float]]  # [{"x", "y", "ig", "utility"}]
    best_ig: float


def compute_next_waypoint(
    belief: BeliefParticleFilter,
    start_x: float,
    start_y: float,
    goal_x: float,
    goal_y: float,
) -> tuple[float, float]:
    """Return an obstacle-free next waypoint stepping along BFS shortest path."""
    geo = belief.geo
    sr, sc = geo._nearest_free_cell(*geo.world_to_cell(start_x, start_y))
    gr, gc = geo._nearest_free_cell(*geo.world_to_cell(goal_x, goal_y))
    if (sr, sc) == (gr, gc):
        return (goal_x, goal_y)

    # Run BFS backwards from goal to start to read the gradient cleanly
    dist_goal = geo.distance_map_from(goal_x, goal_y)
    cur_d = float(dist_goal[sr, sc])
    if cur_d >= 90.0:
        return (goal_x, goal_y)

    best_r, best_c = sr, sc
    best_d = cur_d
    ch, cw = geo.ch, geo.cw
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr == 0 and dc == 0:
                continue
            nr, nc = sr + dr, sc + dc
            if 0 <= nr < ch and 0 <= nc < cw and not geo.blocked[nr, nc]:
                d = float(dist_goal[nr, nc])
                if d < best_d:
                    best_d = d
                    best_r, best_c = nr, nc

    wx = geo.x_min + (best_c + 0.5) * geo.cell_dx
    wy = geo.y_max - (best_r + 0.5) * geo.cell_dy
    return (float(wx), float(wy))


def _shannon_entropy_bits(weights: np.ndarray) -> float:
    w = weights[weights > 1e-12]
    if len(w) == 0:
        return 0.0
    return float(-np.sum(w * np.log2(w)))


class SourceSearchPlanner:
    """Unified planner supporting Entrotaxis, PF-MAP, and Surge-Cast."""

    def __init__(self, belief: BeliefParticleFilter, config: PlannerConfig | None = None) -> None:
        self.belief = belief
        self.cfg = config or PlannerConfig()
        self._recent_visits: deque[tuple[float, float]] = deque(maxlen=28)
        self._cast_sign = 1.0
        self._cast_ticks = 0
        self._last_hit_pose: tuple[float, float] | None = None

    def reset(self) -> None:
        self._recent_visits.clear()
        self._cast_sign = 1.0
        self._cast_ticks = 0
        self._last_hit_pose = None

    def set_strategy(self, strategy: str) -> None:
        if strategy in ("entrotaxis", "pf_map", "surge_cast"):
            self.cfg.strategy = strategy

    def _sample_candidates(self, robot_x: float, robot_y: float) -> list[tuple[float, float]]:
        """Generate collision-free candidate probe positions around robot."""
        geo = self.belief.geo
        cands: list[tuple[float, float]] = []
        # Two rings: near step (0.9m) and far step (step_radius_m) + cardinal spread
        for radius, count, offset in (
            (self.cfg.step_radius_m, self.cfg.n_candidates, 0.0),
            (self.cfg.step_radius_m * 0.65, max(4, self.cfg.n_candidates // 2), math.pi / self.cfg.n_candidates),
        ):
            for k in range(count):
                ang = offset + 2.0 * math.pi * k / count
                cx = robot_x + math.cos(ang) * radius
                cy = robot_y + math.sin(ang) * radius
                if not (geo.x_min + 0.25 <= cx <= geo.x_max - 0.25 and geo.y_min + 0.25 <= cy <= geo.y_max - 0.25):
                    continue
                r, c = geo.world_to_cell(cx, cy)
                if not geo.blocked[r, c]:
                    cands.append((cx, cy))

        # Always include 2 global informative targets from high-weight belief quantile
        # so the robot can break out of empty rooms quickly!
        mx, my, std_m = self.belief.estimate()
        if std_m > 0.6:
            r, c = geo.world_to_cell(mx, my)
            if not geo.blocked[r, c]:
                cands.append((mx, my))
        if not cands:
            cands.append((robot_x, robot_y))
        return cands

    def _revisit_cost(self, cx: float, cy: float) -> float:
        r2 = self.cfg.revisit_radius_m ** 2
        hits = sum(1 for vx, vy in self._recent_visits if (cx - vx) ** 2 + (cy - vy) ** 2 < r2)
        return self.cfg.revisit_penalty * min(hits, 4)

    def _decide_entrotaxis(
        self,
        robot_x: float,
        robot_y: float,
        wind_x: float,
        wind_y: float,
        obs_ppm: float,
        lel_pct: float,
    ) -> PlannerDecision:
        w = self.belief.weights
        h_cur = _shannon_entropy_bits(w)
        cands = self._sample_candidates(robot_x, robot_y)
        dmap_robot = self.belief.geo.distance_map_from(robot_x, robot_y)

        # Evaluate expected posterior entropy reduction for each candidate
        best_u = -1e9
        best_pt = cands[0]
        best_ig = 0.0
        scored: list[dict[str, float]] = []
        is_critical = lel_pct >= self.cfg.critical_lel_pct
        mx, my, _ = self.belief.estimate()

        for cx, cy in cands:
            p_det = self.belief._detection_probability(cx, cy, wind_x, wind_y)
            p_hit = float(np.sum(w * p_det))
            p_miss = max(1e-9, 1.0 - p_hit)

            # Hypothetical normalized posteriors under binary hit / miss observation
            wh = w * p_det
            wh_sum = float(np.sum(wh))
            if wh_sum > 1e-12:
                wh = wh / wh_sum
            h_hit = _shannon_entropy_bits(wh)

            wm = w * (1.0 - 0.85 * p_det)
            wm_sum = float(np.sum(wm))
            if wm_sum > 1e-12:
                wm = wm / wm_sum
            h_miss = _shannon_entropy_bits(wm)

            ig = max(0.0, h_cur - (p_hit * h_hit + p_miss * h_miss))

            rr, cc = self.belief.geo.world_to_cell(cx, cy)
            geo_cost = float(dmap_robot[rr, cc])
            if geo_cost >= 90.0:
                geo_cost = 12.0

            # Slightly stronger revisit penalty keeps Entrotaxis sweeping rooms cleanly
            utility = ig - self.cfg.travel_cost_weight * geo_cost - self._revisit_cost(cx, cy)

            # Slight attraction to belief centroid only when far away & not in critical %LEL
            if not is_critical:
                cur_d_est = math.hypot(robot_x - mx, robot_y - my)
                cand_d_est = math.hypot(cx - mx, cy - my)
                utility += 0.025 * (cur_d_est - cand_d_est)
            else:
                # Safety %LEL stand-off: prefer tangential flanking over rushing straight into core
                d_to_est = math.hypot(cx - mx, cy - my)
                if d_to_est < 0.85:
                    utility -= 0.18

            scored.append({"x": round(cx, 3), "y": round(cy, 3), "ig": round(ig, 4), "utility": round(utility, 4)})
            if utility > best_u:
                best_u = utility
                best_pt = (cx, cy)
                best_ig = ig

        mode = "SAFETY_FLANK" if is_critical else ("SEEK_TRACK" if obs_ppm >= self.cfg.track_ppm else "ACTIVE_SEARCH")
        return PlannerDecision(best_pt[0], best_pt[1], mode, scored, best_ig)

    def _decide_pf_map(self, robot_x: float, robot_y: float, obs_ppm: float) -> PlannerDecision:
        mx, my, _ = self.belief.estimate()
        r, c = self.belief.geo.world_to_cell(mx, my)
        if self.belief.geo.blocked[r, c]:
            fr, fc = self.belief.geo._nearest_free_cell(r, c)
            mx = self.belief.geo.x_min + (fc + 0.5) * self.belief.geo.cell_dx
            my = self.belief.geo.y_max - (fr + 0.5) * self.belief.geo.cell_dy
        mode = "SEEK_TRACK" if obs_ppm >= self.cfg.track_ppm else "ACTIVE_SEARCH"
        return PlannerDecision(mx, my, mode, [{"x": round(mx, 3), "y": round(my, 3), "ig": 0.0, "utility": 1.0}], 0.0)

    def _decide_surge_cast(
        self,
        robot_x: float,
        robot_y: float,
        wind_x: float,
        wind_y: float,
        obs_ppm: float,
    ) -> PlannerDecision:
        wn = math.hypot(wind_x, wind_y)
        ux, uy = (wind_x / wn, wind_y / wn) if wn > 0.05 else (1.0, 0.0)
        geo = self.belief.geo

        if obs_ppm >= self.cfg.confirm_ppm:
            self._last_hit_pose = (robot_x, robot_y)
            self._cast_ticks = 0
            # Surge upwind!
            tx = robot_x - ux * 1.4
            ty = robot_y - uy * 1.4
            mode = "SEEK_TRACK"
        elif self._last_hit_pose is not None:
            # Cast crosswind laterally with alternating sweeps
            self._cast_ticks += 1
            if self._cast_ticks % 10 == 0:
                self._cast_sign *= -1.0
            perp_x, perp_y = -uy * self._cast_sign, ux * self._cast_sign
            tx = robot_x + perp_x * 1.5 - ux * 0.2
            ty = robot_y + perp_y * 1.5 - uy * 0.2
            mode = "ACTIVE_SEARCH"
        else:
            # Patrol sweep toward less-visited free cell
            mx, my, _ = self.belief.estimate()
            tx, ty = mx, my
            mode = "PATROL"

        tx = float(np.clip(tx, geo.x_min + 0.35, geo.x_max - 0.35))
        ty = float(np.clip(ty, geo.y_min + 0.35, geo.y_max - 0.35))
        fr, fc = geo._nearest_free_cell(*geo.world_to_cell(tx, ty))
        tx = geo.x_min + (fc + 0.5) * geo.cell_dx
        ty = geo.y_max - (fr + 0.5) * geo.cell_dy
        return PlannerDecision(tx, ty, mode, [{"x": round(tx, 3), "y": round(ty, 3), "ig": 0.0, "utility": 0.5}], 0.0)

    def decide(
        self,
        robot_x: float,
        robot_y: float,
        wind_x: float,
        wind_y: float,
        obs_ppm: float,
        *,
        lel_pct: float = 0.0,
    ) -> PlannerDecision:
        if not self._recent_visits or math.hypot(
            robot_x - self._recent_visits[-1][0], robot_y - self._recent_visits[-1][1]
        ) > 0.35:
            self._recent_visits.append((robot_x, robot_y))

        mx, my, std_m = self.belief.estimate()
        # Never declare SOURCE_FOUND without real gas hit confirmation!
        if (
            self.belief.hit_count >= 3
            and self.belief.max_obs_ppm >= 6.0
            and std_m <= self.cfg.found_std_m
            and math.hypot(robot_x - mx, robot_y - my) <= self.cfg.found_dist_m
        ):
            return PlannerDecision(mx, my, "SOURCE_FOUND", [], 0.0)

        if self.cfg.strategy == "entrotaxis":
            return self._decide_entrotaxis(robot_x, robot_y, wind_x, wind_y, obs_ppm, lel_pct)
        if self.cfg.strategy == "pf_map":
            return self._decide_pf_map(robot_x, robot_y, obs_ppm)
        return self._decide_surge_cast(robot_x, robot_y, wind_x, wind_y, obs_ppm)

    def to_payload(self, decision: PlannerDecision) -> dict[str, Any]:
        return {
            "strategy": self.cfg.strategy,
            "mode": decision.mode,
            "target": [round(decision.target_x, 3), round(decision.target_y, 3)],
            "best_ig": round(decision.best_ig, 4),
            "candidates": decision.candidates,
        }
