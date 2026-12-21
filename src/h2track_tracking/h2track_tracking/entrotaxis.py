"""Active information-theoretic source search planners (H2Track M2/M3.1).

Implements three cleanly comparable strategies sharing a unified interface
(pure Python / NumPy, < 15 ms per decision on RK3566 ARM64):
1. ``entrotaxis``  — Global coverage/frontier sweep when no plume has been hit
                     yet (eliminates aimless orbiting in clean air), transitioning
                     smoothly into expected Shannon entropy reduction (mutual
                     information) minus travel cost with %LEL safety stand-off
                     once gas is detected.
2. ``pf_map``      — Greedy pursuit toward the Particle Filter posterior mean.
3. ``surge_cast``  — Classic wind-aware upwind Surge + crosswind Cast baseline
                     (with the same unvisited-sector patrol sweep before first hit).

Also provides a lightweight 8-connected Dijkstra gradient waypoint follower on
the conservative coarse GeodesicGrid so the robot navigates cleanly around walls
and racks without clipping corners or stalling in dead ends.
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
    revisit_penalty: float = 0.12
    revisit_radius_m: float = 0.90
    critical_lel_pct: float = 25.0  # switch to flanking stand-off bias above this
    confirm_ppm: float = 6.0  # aligned with BeliefConfig.hit_threshold (10.0 ppm)
    track_ppm: float = 10.0
    found_std_m: float = 0.72
    found_dist_m: float = 1.35
    found_min_hits: int = 10
    found_min_peak_ppm: float = 25.0
    sweep_after_miss_ticks: int = 28  # re-enter peak-return/sweep if plume lost


@dataclass
class PlannerDecision:
    target_x: float
    target_y: float
    mode: str  # "PATROL" | "ACTIVE_SEARCH" | "SEEK_TRACK" | "SAFETY_FLANK" | "SOURCE_FOUND"
    candidates: list[dict[str, float]]  # [{"x", "y", "ig", "utility"}]
    best_ig: float


def _cell_center(geo: Any, r: int, c: int) -> tuple[float, float]:
    wx = geo.x_min + (c + 0.5) * geo.cell_dx
    wy = geo.y_max - (r + 0.5) * geo.cell_dy
    return (float(wx), float(wy))


def compute_next_waypoint(
    belief: BeliefParticleFilter,
    start_x: float,
    start_y: float,
    goal_x: float,
    goal_y: float,
) -> tuple[float, float]:
    """Return an obstacle-free next waypoint stepping along geodesic shortest path."""
    geo = belief.geo
    sr, sc = geo._nearest_free_cell(*geo.world_to_cell(start_x, start_y))
    gr, gc = geo._nearest_free_cell(*geo.world_to_cell(goal_x, goal_y))
    if (sr, sc) == (gr, gc):
        return (goal_x, goal_y)

    dist_goal = geo.distance_map_from(goal_x, goal_y)
    cur_d = float(dist_goal[sr, sc])
    if cur_d >= 90.0:
        return _cell_center(geo, gr, gc)

    best_r, best_c = sr, sc
    best_d = cur_d
    ch, cw = geo.ch, geo.cw
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr == 0 and dc == 0:
                continue
            nr, nc = sr + dr, sc + dc
            if 0 <= nr < ch and 0 <= nc < cw and not geo.blocked[nr, nc]:
                # Prevent corner-cutting through diagonal adjacent walls
                if dr != 0 and dc != 0 and (geo.blocked[sr + dr, sc] or geo.blocked[sr, sc + dc]):
                    continue
                d = float(dist_goal[nr, nc])
                if d < best_d:
                    best_d = d
                    best_r, best_c = nr, nc

    return _cell_center(geo, best_r, best_c)


def _shannon_entropy_bits(weights: np.ndarray) -> float:
    w = weights[weights > 1e-12]
    if len(w) == 0:
        return 0.0
    return float(-np.sum(w * np.log2(w)))


class SourceSearchPlanner:
    """Unified planner supporting Entrotaxis (+ global sweep), PF-MAP, and Surge-Cast."""

    def __init__(self, belief: BeliefParticleFilter, config: PlannerConfig | None = None) -> None:
        self.belief = belief
        self.cfg = config or PlannerConfig()
        self._recent_visits: deque[tuple[float, float]] = deque(maxlen=48)
        self._visit_grid = np.zeros((belief.geo.ch, belief.geo.cw), dtype=np.float32)
        self._blacklist: dict[tuple[int, int], int] = {}
        self._cast_sign = 1.0
        self._cast_ticks = 0
        self._last_hit_pose: tuple[float, float] | None = None
        self._steps_since_hit = 0
        self._steps_since_hot = 0
        self._peak_checked_pose: tuple[float, float] | None = None
        self._active_target: tuple[float, float] | None = None
        self._active_target_age = 0
        self._locked_source: tuple[float, float] | None = None
        self._tick = 0

    def reset(self) -> None:
        self._recent_visits.clear()
        self._visit_grid.fill(0.0)
        self._blacklist.clear()
        self._cast_sign = 1.0
        self._cast_ticks = 0
        self._last_hit_pose = None
        self._steps_since_hit = 0
        self._steps_since_hot = 0
        self._peak_checked_pose: tuple[float, float] | None = None
        self._active_target = None
        self._active_target_age = 0
        self._locked_source = None
        self._tick = 0

    def set_strategy(self, strategy: str) -> None:
        if strategy in ("entrotaxis", "pf_map", "surge_cast"):
            self.cfg.strategy = strategy
            self._active_target = None
            self._active_target_age = 0

    def notify_stuck(self, target_x: float, target_y: float) -> None:
        """Blacklist a temporarily unreachable target and force immediate replanning."""
        geo = self.belief.geo
        r, c = geo.world_to_cell(target_x, target_y)
        self._blacklist[(r, c)] = self._tick + 40
        self._active_target = None
        self._active_target_age = 0
        self._cast_sign *= -1.0

    def _is_blacklisted(self, r: int, c: int) -> bool:
        exp = self._blacklist.get((r, c))
        if exp is None:
            return False
        if self._tick >= exp:
            del self._blacklist[(r, c)]
            return False
        return True

    def _mark_visited(self, robot_x: float, robot_y: float) -> None:
        """Mark cells inside the robot's ~1.0 m sensing footprint as swept."""
        geo = self.belief.geo
        rr, cc = geo.world_to_cell(robot_x, robot_y)
        rad_r = max(1, int(round(0.95 / max(geo.cell_dy, 0.05))))
        rad_c = max(1, int(round(0.95 / max(geo.cell_dx, 0.05))))
        r0, r1 = max(0, rr - rad_r), min(geo.ch, rr + rad_r + 1)
        c0, c1 = max(0, cc - rad_c), min(geo.cw, cc + rad_c + 1)
        self._visit_grid[r0:r1, c0:c1] += 1.0

    def _sample_candidates(self, robot_x: float, robot_y: float) -> list[tuple[float, float]]:
        """Generate collision-free candidate probe positions around robot."""
        geo = self.belief.geo
        cands: list[tuple[float, float]] = []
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
                if not geo.blocked[r, c] and not self._is_blacklisted(r, c):
                    cands.append((cx, cy))

        mx, my, std_m = self.belief.estimate()
        if std_m > 0.6:
            r, c = geo.world_to_cell(mx, my)
            if not geo.blocked[r, c] and not self._is_blacklisted(r, c):
                cands.append((mx, my))
        if not cands:
            cands.append((robot_x, robot_y))
        return cands

    def _select_sweep_target(
        self,
        robot_x: float,
        robot_y: float,
        wind_x: float,
        wind_y: float,
    ) -> tuple[float, float]:
        """Pick an informative unvisited reachable cell for systematic plume acquisition.

        Zero-cheat global coverage: never accesses true leak location; prefers large
        unswept corridors/sectors with mild crosswind sweep bias to slice plumes quickly.
        """
        geo = self.belief.geo
        if self._active_target is not None:
            tx, ty = self._active_target
            tr, tc = geo.world_to_cell(tx, ty)
            if (
                math.hypot(robot_x - tx, robot_y - ty) > 0.85
                and not geo.blocked[tr, tc]
                and not self._is_blacklisted(tr, tc)
                and self._active_target_age < 26
            ):
                self._active_target_age += 1
                return self._active_target

        dmap = geo.distance_map_from(robot_x, robot_y)
        min_visit = float(np.min(self._visit_grid[~geo.blocked])) if np.any(~geo.blocked) else 0.0
        # If nearly everything was swept once, reset visit map to begin a fresh pass
        if min_visit >= 1.0:
            self._visit_grid *= 0.25

        wn = math.hypot(wind_x, wind_y)
        px_wind, py_wind = (-wind_y / wn, wind_x / wn) if wn > 0.25 else (0.0, 0.0)
        # Estimate recent travel direction for smooth forward momentum (prevents circling/reversing)
        hx, hy = 0.0, 0.0
        if len(self._recent_visits) >= 2:
            vx = robot_x - self._recent_visits[-2][0]
            vy = robot_y - self._recent_visits[-2][1]
            vn = math.hypot(vx, vy)
            if vn > 0.05:
                hx, hy = vx / vn, vy / vn
        ch, cw = geo.ch, geo.cw
        # Stride 2 for O(250) RK3566-instant scanning
        best_score = -1e9
        best_pt: tuple[float, float] | None = None
        for r in range(0, ch, 2):
            for c in range(0, cw, 2):
                if geo.blocked[r, c] or self._is_blacklisted(r, c):
                    continue
                gd = float(dmap[r, c])
                if gd >= 85.0 or gd < 1.15:
                    continue
                r0, r1 = max(0, r - 2), min(ch, r + 3)
                c0, c1 = max(0, c - 2), min(cw, c + 3)
                patch_free = ~geo.blocked[r0:r1, c0:c1]
                if not np.any(patch_free):
                    continue
                local_unvisited = float(np.mean(self._visit_grid[r0:r1, c0:c1][patch_free] < 0.5))
                cell_unvisited = 1.0 if self._visit_grid[r, c] < 0.5 else 0.0
                wx, wy = _cell_center(geo, r, c)
                dx, dy = wx - robot_x, wy - robot_y
                dn = math.hypot(dx, dy) + 1e-6
                # Smooth forward momentum + mild crosswind bias; monotonic nearest-frontier cost
                crosswind_bonus = 0.16 * abs((dx * px_wind + dy * py_wind) / dn) if wn > 0.25 else 0.0
                fwd_bonus = 0.28 * ((dx * hx + dy * hy) / dn) if (hx != 0.0 or hy != 0.0) else 0.0
                dist_penalty = 0.12 * gd
                score = 1.4 * cell_unvisited + 1.05 * local_unvisited + crosswind_bonus + fwd_bonus - dist_penalty
                if score > best_score:
                    best_score = score
                    best_pt = (wx, wy)

        if best_pt is None:
            mx, my, _ = self.belief.estimate()
            fr, fc = geo._nearest_free_cell(*geo.world_to_cell(mx, my))
            best_pt = _cell_center(geo, fr, fc)

        self._active_target = best_pt
        self._active_target_age = 0
        return best_pt

    def _revisit_cost(self, cx: float, cy: float) -> float:
        r2 = self.cfg.revisit_radius_m ** 2
        hits = sum(1 for vx, vy in self._recent_visits if (cx - vx) ** 2 + (cy - vy) ** 2 < r2)
        return self.cfg.revisit_penalty * min(hits, 5)

    def _decide_entrotaxis(
        self,
        robot_x: float,
        robot_y: float,
        wind_x: float,
        wind_y: float,
        obs_ppm: float,
        lel_pct: float,
    ) -> PlannerDecision:
        is_critical = lel_pct >= self.cfg.critical_lel_pct
        peak = self.belief.max_obs_ppm
        hot_thresh = max(self.cfg.track_ppm, 0.45 * peak)
        is_hot = obs_ppm >= hot_thresh

        # Peak-Return + Upwind-Surge: if the robot smelled strong gas (>18 ppm) but drifted
        # into a weak tail (<40% peak), STOP wandering downwind and climb upwind from peak!
        bp = self.belief.best_obs_pose
        already_checked = (
            bp is not None
            and self._peak_checked_pose is not None
            and math.hypot(bp[0] - self._peak_checked_pose[0], bp[1] - self._peak_checked_pose[1]) < 0.6
        )
        if (
            not is_critical
            and bp is not None
            and peak >= 18.0
            and not is_hot
            and not already_checked
            and self._steps_since_hot >= 6
        ):
            bx, by = bp
            wn = math.hypot(wind_x, wind_y)
            ux, uy = (wind_x / wn, wind_y / wn) if wn > 0.1 else (0.0, 0.0)
            geo = self.belief.geo
            tx = float(np.clip(bx - ux * 1.15, geo.x_min + 0.35, geo.x_max - 0.35))
            ty = float(np.clip(by - uy * 1.15, geo.y_min + 0.35, geo.y_max - 0.35))
            if math.hypot(robot_x - tx, robot_y - ty) < 0.85:
                # Mark this peak-upwind point checked once so we NEVER ping-pong back to it!
                self._peak_checked_pose = bp
                tx, ty = self._select_sweep_target(robot_x, robot_y, wind_x, wind_y)
                return PlannerDecision(tx, ty, "PATROL", [{"x": round(tx, 3), "y": round(ty, 3), "ig": 0.0, "utility": 0.5}], 0.0)
            fr, fc = geo._nearest_free_cell(*geo.world_to_cell(tx, ty))
            tx, ty = _cell_center(geo, fr, fc)
            return PlannerDecision(
                tx,
                ty,
                "SEEK_TRACK",
                [{"x": round(tx, 3), "y": round(ty, 3), "ig": 0.0, "utility": 0.9}],
                0.0,
            )

        has_recent_plume = (
            obs_ppm >= self.cfg.confirm_ppm
            or (self.belief.hit_count > 0 and self._steps_since_hit < self.cfg.sweep_after_miss_ticks)
        )

        # Phase 1: Systematic global coverage sweep when blind; if we already saw gas
        # and the posterior has narrowed (std_m < 2.8 m), go verify the PF estimate
        # directly instead of wandering off to unrelated corners!
        if not has_recent_plume and not is_critical:
            mx, my, std_m = self.belief.estimate()
            bp = self.belief.best_obs_pose
            # Prefer verifying the hottest observation point if posterior is moderately narrowed
            # and closer/more reliable than a stale room-center mean (stops backtracking!).
            if self.belief.hit_count > 0 and std_m < 3.0:
                tx_raw, ty_raw = (mx, my) if std_m < 1.8 else (bp if bp is not None else (mx, my))
                if math.hypot(robot_x - tx_raw, robot_y - ty_raw) > 0.9:
                    geo = self.belief.geo
                    fr, fc = geo._nearest_free_cell(*geo.world_to_cell(tx_raw, ty_raw))
                    tx, ty = _cell_center(geo, fr, fc)
                    return PlannerDecision(
                        tx,
                        ty,
                        "SEEK_TRACK",
                        [{"x": round(tx, 3), "y": round(ty, 3), "ig": 0.0, "utility": 0.85}],
                        0.0,
                    )
            tx, ty = self._select_sweep_target(robot_x, robot_y, wind_x, wind_y)
            return PlannerDecision(
                tx,
                ty,
                "PATROL",
                [{"x": round(tx, 3), "y": round(ty, 3), "ig": 0.0, "utility": 0.5}],
                0.0,
            )

        # Phase 2: Information-theoretic Entrotaxis active source localization
        self._active_target = None
        w = self.belief.weights
        h_cur = _shannon_entropy_bits(w)
        cands = self._sample_candidates(robot_x, robot_y)
        dmap_robot = self.belief.geo.distance_map_from(robot_x, robot_y)

        wn = math.hypot(wind_x, wind_y)
        ux, uy = (wind_x / wn, wind_y / wn) if wn > 0.1 else (0.0, 0.0)
        best_u = -1e9
        best_pt = cands[0]
        best_ig = 0.0
        scored: list[dict[str, float]] = []
        mx, my, _ = self.belief.estimate()

        for cx, cy in cands:
            p_det = self.belief._detection_probability(cx, cy, wind_x, wind_y)
            p_hit = float(np.sum(w * p_det))
            p_miss = max(1e-9, 1.0 - p_hit)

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

            fwd_u = 0.0
            if len(self._recent_visits) >= 2:
                hx_r = robot_x - self._recent_visits[-2][0]
                hy_r = robot_y - self._recent_visits[-2][1]
                hn = math.hypot(hx_r, hy_r)
                if hn > 0.05:
                    dn = math.hypot(cx - robot_x, cy - robot_y) + 1e-6
                    fwd_u = 0.028 * (((cx - robot_x) * hx_r + (cy - robot_y) * hy_r) / (hn * dn))
            utility = ig - self.cfg.travel_cost_weight * geo_cost - self._revisit_cost(cx, cy) + fwd_u

            if not is_critical:
                anchor = (mx, my) if self.belief.hit_count >= 5 else (self.belief.best_obs_pose or (mx, my))
                cur_d_est = math.hypot(robot_x - anchor[0], robot_y - anchor[1])
                cand_d_est = math.hypot(cx - anchor[0], cy - anchor[1])
                utility += 0.045 * (cur_d_est - cand_d_est)
                # Physics prior: on a hot plume hit, bias strongly upwind (never dive downwind!)
                if obs_ppm >= self.cfg.confirm_ppm and wn > 0.1:
                    dx, dy = cx - robot_x, cy - robot_y
                    dn = math.hypot(dx, dy) + 1e-6
                    upwind_dot = -(dx * ux + dy * uy) / dn
                    w_up = 0.095 if is_hot else 0.045
                    utility += w_up * upwind_dot
            else:
                # Safety %LEL stand-off: flank around the core instead of entering >=25% LEL
                if math.hypot(cx - mx, cy - my) < 0.85:
                    utility -= 0.18

            scored.append({"x": round(cx, 3), "y": round(cy, 3), "ig": round(ig, 4), "utility": round(utility, 4)})
            if utility > best_u:
                best_u = utility
                best_pt = (cx, cy)
                best_ig = ig

        is_tracking = obs_ppm >= self.cfg.track_ppm and self.belief.hit_count >= 1
        mode = "SAFETY_FLANK" if is_critical else ("SEEK_TRACK" if is_tracking else "ACTIVE_SEARCH")
        return PlannerDecision(best_pt[0], best_pt[1], mode, scored, best_ig)

    def _decide_pf_map(self, robot_x: float, robot_y: float, obs_ppm: float) -> PlannerDecision:
        mx, my, _ = self.belief.estimate()
        r, c = self.belief.geo.world_to_cell(mx, my)
        if self.belief.geo.blocked[r, c]:
            fr, fc = self.belief.geo._nearest_free_cell(r, c)
            mx, my = _cell_center(self.belief.geo, fr, fc)
        is_tracking = obs_ppm >= self.cfg.track_ppm and self.belief.hit_count >= 1
        mode = "SEEK_TRACK" if is_tracking else ("ACTIVE_SEARCH" if self.belief.hit_count > 0 else "PATROL")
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
            self._active_target = None
            tx = robot_x - ux * 1.4
            ty = robot_y - uy * 1.4
            mode = "SEEK_TRACK" if obs_ppm >= self.cfg.track_ppm else "ACTIVE_SEARCH"
        elif self._last_hit_pose is not None and self._steps_since_hit < 22:
            self._cast_ticks += 1
            if self._cast_ticks % 8 == 0:
                self._cast_sign *= -1.0
            perp_x, perp_y = -uy * self._cast_sign, ux * self._cast_sign
            tx = robot_x + perp_x * 1.6 - ux * 0.25
            ty = robot_y + perp_y * 1.6 - uy * 0.25
            mode = "ACTIVE_SEARCH"
        else:
            tx, ty = self._select_sweep_target(robot_x, robot_y, wind_x, wind_y)
            mode = "PATROL"

        tx = float(np.clip(tx, geo.x_min + 0.35, geo.x_max - 0.35))
        ty = float(np.clip(ty, geo.y_min + 0.35, geo.y_max - 0.35))
        fr, fc = geo._nearest_free_cell(*geo.world_to_cell(tx, ty))
        tx, ty = _cell_center(geo, fr, fc)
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
        self._tick += 1
        self._mark_visited(robot_x, robot_y)
        if not self._recent_visits or math.hypot(
            robot_x - self._recent_visits[-1][0], robot_y - self._recent_visits[-1][1]
        ) > 0.35:
            self._recent_visits.append((robot_x, robot_y))

        peak = self.belief.max_obs_ppm
        if obs_ppm >= self.cfg.confirm_ppm:
            self._steps_since_hit = 0
        else:
            self._steps_since_hit += 1

        if obs_ppm >= max(self.cfg.track_ppm, 0.45 * peak):
            self._steps_since_hot = 0
            self._peak_checked_pose = None
        else:
            self._steps_since_hot += 1

        if self._locked_source is not None:
            return PlannerDecision(self._locked_source[0], self._locked_source[1], "SOURCE_FOUND", [], 0.0)

        mx, my, std_m = self.belief.estimate()
        bp = self.belief.best_obs_pose
        consistent_with_peak = bp is not None and math.hypot(mx - bp[0], my - bp[1]) <= 1.8
        currently_hot = obs_ppm >= max(15.0, 0.45 * peak)
        # Strict source confirmation: must be actively smelling hot gas right at the converged belief!
        dist_ok = math.hypot(robot_x - mx, robot_y - my) <= (1.85 if lel_pct >= self.cfg.critical_lel_pct else self.cfg.found_dist_m)
        if (
            self.belief.hit_count >= self.cfg.found_min_hits
            and peak >= self.cfg.found_min_peak_ppm
            and std_m <= self.cfg.found_std_m
            and dist_ok
            and consistent_with_peak
            and currently_hot
        ):
            self._locked_source = (mx, my)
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
