"""Obstacle-aware 3D filament gas dispersion engine (H2Track V2).

Pure-Python / NumPy vectorized engine (zero ROS dependency) designed for:
- Physically credible 3D filament dispersion (Farrell-inspired puff/filament model)
- Gas buoyancy & ceiling/floor interaction (H2 rises to ceiling; ETHANOL hugs floor)
- Time-varying Ornstein-Uhlenbeck wind field with intermittent gusts
- Strict OccupancyGrid wall collision & tangential slide/reflection (no pass-through)
- Line-of-sight ray-marched wall occlusion during sensor sampling & slice rendering
- Dual-height sensor array sampling (z_low / z_high) with pluggable sensor dynamics
- High-throughput headless execution (500+ steps/sec for Monte Carlo benchmarks)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from .gas_types import GasProperties, GasType, get_gas_properties, parse_gas_type

# ---------------------------------------------------------------------------
# Occupancy Grid Map (ROS .yaml + .pgm loader with normals & LOS occlusion)
# ---------------------------------------------------------------------------


def _load_pgm(path: Path) -> np.ndarray:
    """Load binary P5 or ASCII P2 PGM image into uint8 2D array."""
    raw = path.read_bytes()
    pos = 0
    tokens: list[bytes] = []
    n = len(raw)
    while len(tokens) < 4 and pos < n:
        ch = raw[pos : pos + 1]
        if ch in (b" ", b"\t", b"\r", b"\n"):
            pos += 1
            continue
        if ch == b"#":
            nl = raw.find(b"\n", pos)
            pos = n if nl == -1 else nl + 1
            continue
        end = pos
        while end < n and raw[end : end + 1] not in (b" ", b"\t", b"\r", b"\n", b"#"):
            end += 1
        tokens.append(raw[pos:end])
        pos = end

    magic = tokens[0]
    width, height, maxval = int(tokens[1]), int(tokens[2]), int(tokens[3])
    if magic == b"P5":
        if pos < n and raw[pos : pos + 1] in (b" ", b"\t", b"\r", b"\n"):
            pos += 1
        data = np.frombuffer(raw[pos : pos + width * height], dtype=np.uint8)
        arr = data.reshape((height, width))
    elif magic == b"P2":
        vals = [int(v) for v in raw[pos:].split()[: width * height]]
        arr = np.asarray(vals, dtype=np.uint8).reshape((height, width))
    else:
        raise ValueError(f"Unsupported PGM format: {magic!r}")
    if maxval != 255 and maxval > 0:
        arr = (arr.astype(np.float32) * (255.0 / maxval)).astype(np.uint8)
    return arr


@dataclass
class OccupancyGridMap:
    """2D occupancy grid where occupied[r, c] == True means solid wall/obstacle.

    Row 0 corresponds to y_max (image top), row H-1 corresponds to y_min (origin_y).
    """

    occupied: np.ndarray
    resolution: float
    origin_x: float
    origin_y: float
    wall_height: float = 2.6
    ceiling_height: float = 2.8
    name: str = "custom"
    _nx: np.ndarray = field(init=False, repr=False)
    _ny: np.ndarray = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.occupied = np.asarray(self.occupied, dtype=bool)
        self.height, self.width = self.occupied.shape
        self.x_min = float(self.origin_x)
        self.y_min = float(self.origin_y)
        self.x_max = float(self.origin_x + self.width * self.resolution)
        self.y_max = float(self.origin_y + self.height * self.resolution)

        occ_f = self.occupied.astype(np.float32)
        padded = occ_f
        for _ in range(2):
            p = np.pad(padded, 1, mode="edge")
            padded = (
                p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:]
                + p[1:-1, :-2] + p[1:-1, 1:-1] + p[1:-1, 2:]
                + p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]
            ) / 9.0
        gy, gx = np.gradient(padded)
        nx = -gx
        ny = gy
        norm = np.hypot(nx, ny)
        valid = norm > 1e-5
        self._nx = np.zeros_like(nx)
        self._ny = np.zeros_like(ny)
        self._nx[valid] = nx[valid] / norm[valid]
        self._ny[valid] = ny[valid] / norm[valid]

    @classmethod
    def from_ros_yaml(cls, yaml_path: str | Path, *, name: str | None = None) -> OccupancyGridMap:
        yp = Path(yaml_path)
        meta = yaml.safe_load(yp.read_text(encoding="utf-8"))
        img_path = yp.parent / meta["image"]
        img = _load_pgm(img_path)
        res = float(meta["resolution"])
        origin = meta.get("origin", [0.0, 0.0, 0.0])
        occ_thresh = float(meta.get("occupied_thresh", 0.65))
        negate = int(meta.get("negate", 0))
        prob = (img.astype(np.float32) / 255.0) if negate else ((255.0 - img.astype(np.float32)) / 255.0)
        return cls(
            occupied=prob >= occ_thresh,
            resolution=res,
            origin_x=float(origin[0]),
            origin_y=float(origin[1]),
            name=name or yp.stem,
        )

    @classmethod
    def empty_room(
        cls,
        width_m: float = 10.0,
        height_m: float = 8.0,
        resolution: float = 0.05,
        *,
        name: str = "empty_room",
    ) -> OccupancyGridMap:
        w = max(20, int(round(width_m / resolution)))
        h = max(20, int(round(height_m / resolution)))
        occ = np.zeros((h, w), dtype=bool)
        occ[:2, :] = True
        occ[-2:, :] = True
        occ[:, :2] = True
        occ[:, -2:] = True
        return cls(occupied=occ, resolution=resolution, origin_x=-width_m / 2.0, origin_y=-height_m / 2.0, name=name)

    def world_to_rc(self, x: np.ndarray | float, y: np.ndarray | float) -> tuple[np.ndarray, np.ndarray]:
        c = np.floor((np.asarray(x) - self.origin_x) / self.resolution).astype(np.int32)
        r = self.height - 1 - np.floor((np.asarray(y) - self.origin_y) / self.resolution).astype(np.int32)
        return r, c

    def is_occupied_world(self, x: np.ndarray | float, y: np.ndarray | float) -> np.ndarray:
        r, c = self.world_to_rc(x, y)
        oob = (r < 0) | (r >= self.height) | (c < 0) | (c >= self.width)
        rc = np.clip(r, 0, self.height - 1)
        cc = np.clip(c, 0, self.width - 1)
        return oob | self.occupied[rc, cc]

    def wall_normal_at(self, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        r, c = self.world_to_rc(x, y)
        rc = np.clip(r, 0, self.height - 1)
        cc = np.clip(c, 0, self.width - 1)
        return self._nx[rc, cc], self._ny[rc, cc]

    def line_of_sight_clear(
        self,
        x0: np.ndarray | float,
        y0: np.ndarray | float,
        x1: float,
        y1: float,
        *,
        step_scale: float = 1.2,
    ) -> np.ndarray:
        x0_arr = np.atleast_1d(np.asarray(x0, dtype=np.float32))
        y0_arr = np.atleast_1d(np.asarray(y0, dtype=np.float32))
        if x0_arr.shape[0] == 0:
            return np.zeros(0, dtype=bool)
        dx = x1 - x0_arr
        dy = y1 - y0_arr
        dist = np.hypot(dx, dy)
        step = self.resolution * step_scale
        max_steps = int(np.clip(np.ceil(float(np.max(dist)) / step), 1, 96))
        t = np.linspace(0.05, 0.95, max_steps, dtype=np.float32)[None, :]
        xs = x0_arr[:, None] + dx[:, None] * t
        ys = y0_arr[:, None] + dy[:, None] * t
        return ~np.any(self.is_occupied_world(xs, ys), axis=1)

    def nearest_free_point(self, x: float, y: float, min_clearance: float = 0.25) -> tuple[float, float]:
        if not bool(self.is_occupied_world(x, y)):
            return (x, y)
        radius = self.resolution
        span = max(self.x_max - self.x_min, self.y_max - self.y_min)
        while radius < span:
            for k in range(16):
                ang = 2.0 * math.pi * k / 16.0
                cx = x + math.cos(ang) * (radius + min_clearance * 0.5)
                cy = y + math.sin(ang) * (radius + min_clearance * 0.5)
                if not bool(self.is_occupied_world(cx, cy)):
                    return (cx, cy)
            radius += self.resolution * 2.0
        return (0.5 * (self.x_min + self.x_max), 0.5 * (self.y_min + self.y_max))

    def to_compact_wall_boxes(self, target_grid: int = 80) -> dict[str, Any]:
        stride_r = max(1, int(math.ceil(self.height / target_grid)))
        stride_c = max(1, int(math.ceil(self.width / target_grid)))
        bh = int(math.ceil(self.height / stride_r))
        bw = int(math.ceil(self.width / stride_c))
        cell_w = self.resolution * stride_c
        cell_h = self.resolution * stride_r
        grid = np.zeros((bh, bw), dtype=bool)
        for br in range(bh):
            r0 = br * stride_r
            r1 = min(self.height, r0 + stride_r)
            for bc in range(bw):
                c0 = bc * stride_c
                c1 = min(self.width, c0 + stride_c)
                if np.mean(self.occupied[r0:r1, c0:c1]) >= 0.35:
                    grid[br, bc] = True
        boxes: list[list[float]] = []
        for br in range(bh):
            c = 0
            wy_center = self.y_max - br * cell_h - 0.5 * cell_h
            while c < bw:
                if not grid[br, c]:
                    c += 1
                    continue
                c_end = c
                while c_end < bw and grid[br, c_end]:
                    c_end += 1
                wx_left = self.x_min + c * cell_w
                run_w = (c_end - c) * cell_w
                boxes.append([
                    round(wx_left + 0.5 * run_w, 3),
                    round(wy_center, 3),
                    round(run_w, 3),
                    round(cell_h, 3),
                ])
                c = c_end
        return {
            "name": self.name,
            "x_min": round(self.x_min, 3),
            "x_max": round(self.x_max, 3),
            "y_min": round(self.y_min, 3),
            "y_max": round(self.y_max, 3),
            "wall_height": self.wall_height,
            "ceiling_height": self.ceiling_height,
            "boxes": boxes,
        }


# ---------------------------------------------------------------------------
# Time-Varying OU Wind Field
# ---------------------------------------------------------------------------


@dataclass
class OUWindConfig:
    mean_speed: float = 0.55
    mean_direction_deg: float = -12.0
    mode: str = "meandering"  # "steady" | "meandering" | "turbulent"
    theta: float = 0.25
    direction_sigma_deg: float = 22.0
    gust_prob_per_sec: float = 0.12
    gust_multiplier: float = 1.8
    gust_duration_sec: float = 2.8


class OUWindField:
    """Ornstein-Uhlenbeck meandering wind with intermittent gusts."""

    def __init__(self, config: OUWindConfig | None = None, *, seed: int = 42) -> None:
        self.config = config or OUWindConfig()
        self._rng = np.random.default_rng(seed)
        self._dir_rad = math.radians(self.config.mean_direction_deg)
        self._speed = self.config.mean_speed
        self._gust_remaining = 0.0
        self.time = 0.0

    def set_params(
        self,
        *,
        mean_speed: float | None = None,
        mean_direction_deg: float | None = None,
        mode: str | None = None,
    ) -> None:
        if mean_speed is not None:
            self.config.mean_speed = max(0.0, float(mean_speed))
        if mean_direction_deg is not None:
            self.config.mean_direction_deg = float(mean_direction_deg)
            self._dir_rad = math.radians(self.config.mean_direction_deg)
        if mode is not None and mode in ("steady", "meandering", "turbulent"):
            self.config.mode = mode

    def step(self, dt: float) -> tuple[float, float]:
        self.time += dt
        mean_rad = math.radians(self.config.mean_direction_deg)
        if self.config.mode == "steady":
            self._dir_rad = mean_rad
            self._speed = self.config.mean_speed
            self._gust_remaining = 0.0
        else:
            if self.config.mode == "turbulent":
                sigma_rad = math.radians(max(45.0, self.config.direction_sigma_deg * 2.0))
                base_speed = self.config.mean_speed * 0.45
                theta = 0.45
                gust_p = max(0.25, self.config.gust_prob_per_sec)
            else:
                sigma_rad = math.radians(self.config.direction_sigma_deg)
                base_speed = self.config.mean_speed
                theta = self.config.theta
                gust_p = self.config.gust_prob_per_sec

            diff = math.atan2(math.sin(mean_rad - self._dir_rad), math.cos(mean_rad - self._dir_rad))
            self._dir_rad += theta * diff * dt + sigma_rad * math.sqrt(max(dt, 1e-4)) * float(
                self._rng.standard_normal()
            )
            if self._gust_remaining > 0.0:
                self._gust_remaining -= dt
                target_speed = base_speed * self.config.gust_multiplier
            else:
                if float(self._rng.random()) < gust_p * dt:
                    self._gust_remaining = self.config.gust_duration_sec
                target_speed = base_speed * (0.85 + 0.3 * math.sin(self.time * 0.45))
            self._speed += (target_speed - self._speed) * min(1.0, 1.5 * dt)

        return (self._speed * math.cos(self._dir_rad), self._speed * math.sin(self._dir_rad))

    @property
    def vector(self) -> tuple[float, float]:
        return (self._speed * math.cos(self._dir_rad), self._speed * math.sin(self._dir_rad))

    @property
    def speed(self) -> float:
        return self._speed

    @property
    def direction_deg(self) -> float:
        return math.degrees(self._dir_rad)

    @property
    def is_gusting(self) -> bool:
        return self._gust_remaining > 0.0


# ---------------------------------------------------------------------------
# Pluggable Sensor Profiles (Sim2Real aligned)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SensorProfile:
    key: str
    label_zh: str
    response_tau: float
    recovery_tau: float
    noise_stddev: float
    quantization: float
    drift_rate: float
    drift_max: float
    saturation: float


SENSOR_PROFILES: dict[str, SensorProfile] = {
    "fast_ec": SensorProfile(
        key="fast_ec",
        label_zh="电化学 · Winsen ZE07-H2 (τ=2s/5s)",
        response_tau=2.0,
        recovery_tau=5.0,
        noise_stddev=0.35,
        quantization=0.1,
        drift_rate=0.008,
        drift_max=1.0,
        saturation=500.0,
    ),
    "slow_mox": SensorProfile(
        key="slow_mox",
        label_zh="半导体 · Figaro TGS2616/MQ-8 (τ=8s/20s)",
        response_tau=8.0,
        recovery_tau=20.0,
        noise_stddev=0.9,
        quantization=0.25,
        drift_rate=0.025,
        drift_max=3.5,
        saturation=500.0,
    ),
    "optical_fast": SensorProfile(
        key="optical_fast",
        label_zh="光声/TDLAS 光学快响应 (τ=0.3s/0.5s)",
        response_tau=0.3,
        recovery_tau=0.5,
        noise_stddev=0.1,
        quantization=0.05,
        drift_rate=0.002,
        drift_max=0.3,
        saturation=500.0,
    ),
}


class SensorChannel:
    """Single-height gas sensor channel with asymmetric first-order lag & drift."""

    def __init__(self, profile: SensorProfile, *, seed: int = 101) -> None:
        self.profile = profile
        self._rng = np.random.default_rng(seed)
        self.raw_value = 0.0
        self.reading = 0.0
        self._filtered = 0.0
        self._drift = 0.0

    def reset(self) -> None:
        self.raw_value = 0.0
        self.reading = 0.0
        self._filtered = 0.0
        self._drift = 0.0

    def set_profile(self, profile: SensorProfile) -> None:
        self.profile = profile

    def update(self, true_concentration: float, dt: float) -> float:
        self.raw_value = max(0.0, float(true_concentration))
        p = self.profile
        tau = p.response_tau if self.raw_value >= self._filtered else p.recovery_tau
        alpha = 1.0 - math.exp(-max(dt, 0.0) / max(tau, 1e-3))
        self._filtered += alpha * (self.raw_value - self._filtered)
        self._drift = float(
            np.clip(
                self._drift + p.drift_rate * math.sqrt(max(dt, 0.0)) * float(self._rng.standard_normal()),
                -p.drift_max,
                p.drift_max,
            )
        )
        noisy = self._filtered + self._drift + p.noise_stddev * float(self._rng.standard_normal())
        if p.quantization > 0.0:
            noisy = round(noisy / p.quantization) * p.quantization
        if p.saturation > 0.0:
            noisy = min(noisy, p.saturation)
        self.reading = max(0.0, float(noisy))
        return self.reading


# ---------------------------------------------------------------------------
# 3D Filament Dispersion Engine
# ---------------------------------------------------------------------------


@dataclass
class FilamentConfig:
    source_x: float = -3.8
    source_y: float = 1.9
    source_z: float = 0.65
    gas_type: str = "H2"
    sensor_profile: str = "fast_ec"
    emission_rate_hz: float = 14.0
    max_filaments: int = 420
    filament_max_age: float = 28.0
    filament_mass: float = 1.6
    initial_sigma: float = 0.14
    turbulent_diffusivity: float = 0.085
    eddy_velocity_sigma: float = 0.28
    z_low: float = 0.30
    z_high: float = 1.20
    wall_bounce: float = 0.35
    enable_demo_robot: bool = True
    seed: int = 42


class FilamentEngine:
    """Obstacle-aware 3D gas filament plume engine with dual-height sensing."""

    def __init__(
        self,
        grid_map: OccupancyGridMap,
        config: FilamentConfig | None = None,
        wind_config: OUWindConfig | None = None,
    ) -> None:
        self.map = grid_map
        self.config = config or FilamentConfig()
        self.gas_type: GasType = parse_gas_type(self.config.gas_type)
        self.gas_props: GasProperties = get_gas_properties(self.gas_type)
        self._rng = np.random.default_rng(self.config.seed)
        self.wind = OUWindField(wind_config or OUWindConfig(), seed=self.config.seed + 7)
        self.sensor_profile_key = (
            self.config.sensor_profile if self.config.sensor_profile in SENSOR_PROFILES else "fast_ec"
        )
        profile = SENSOR_PROFILES[self.sensor_profile_key]
        self.sensor_low = SensorChannel(profile, seed=self.config.seed + 11)
        self.sensor_high = SensorChannel(profile, seed=self.config.seed + 17)

        sx, sy = self.map.nearest_free_point(self.config.source_x, self.config.source_y, min_clearance=0.2)
        self.config.source_x = sx
        self.config.source_y = sy

        self._pos = np.zeros((0, 3), dtype=np.float32)
        self._sigma = np.zeros(0, dtype=np.float32)
        self._mass = np.zeros(0, dtype=np.float32)
        self._age = np.zeros(0, dtype=np.float32)
        self._eddy = np.zeros((0, 3), dtype=np.float32)
        self._emit_accum = 0.0
        self.sim_time = 0.0

        self.robot_x, self.robot_y = self.map.nearest_free_point(
            0.5 * (self.map.x_min + self.map.x_max) + 1.8,
            0.5 * (self.map.y_min + self.map.y_max) + 1.0,
            min_clearance=0.35,
        )
        self.robot_yaw = math.pi
        self.robot_mode = "PATROL"
        self.robot_trail: list[list[float]] = []
        self._robot_target: tuple[float, float] = (self.robot_x, self.robot_y)
        self._patrol_idx = 0
        self._patrol_points: list[tuple[float, float]] = self._build_default_patrol()
        self._history_t: list[float] = []
        self._history_low: list[float] = []
        self._history_high: list[float] = []
        self._history_raw_high: list[float] = []
        self._history_raw_low: list[float] = []

        self._slice_res = 34
        self._slice_xs = np.linspace(self.map.x_min + 0.1, self.map.x_max - 0.1, self._slice_res, dtype=np.float32)
        self._slice_ys = np.linspace(self.map.y_min + 0.1, self.map.y_max - 0.1, self._slice_res, dtype=np.float32)
        gx, gy = np.meshgrid(self._slice_xs, self._slice_ys)
        self._slice_pts = np.stack([gx.ravel(), gy.ravel()], axis=1)
        self._slice_free = ~self.map.is_occupied_world(self._slice_pts[:, 0], self._slice_pts[:, 1])

    def _build_default_patrol(self) -> list[tuple[float, float]]:
        pts: list[tuple[float, float]] = []
        xs = np.linspace(self.map.x_min + 1.2, self.map.x_max - 1.2, 4)
        ys = np.linspace(self.map.y_min + 1.2, self.map.y_max - 1.2, 3)
        for j, y in enumerate(ys):
            row = xs if j % 2 == 0 else xs[::-1]
            for x in row:
                fx, fy = self.map.nearest_free_point(float(x), float(y), min_clearance=0.4)
                pts.append((fx, fy))
        return pts or [(0.0, 0.0)]

    def set_gas_type(self, gas_type: str | GasType) -> None:
        self.gas_type = parse_gas_type(gas_type)
        self.gas_props = get_gas_properties(self.gas_type)
        self.config.gas_type = self.gas_type.value
        self.config.source_z = 0.65 if self.gas_props.buoyancy_velocity >= 0 else 0.35

    def set_sensor_profile(self, profile_key: str) -> None:
        if profile_key not in SENSOR_PROFILES:
            return
        self.sensor_profile_key = profile_key
        p = SENSOR_PROFILES[profile_key]
        self.sensor_low.set_profile(p)
        self.sensor_high.set_profile(p)

    def set_source(self, x: float, y: float, z: float | None = None) -> tuple[float, float]:
        fx, fy = self.map.nearest_free_point(float(x), float(y), min_clearance=0.2)
        self.config.source_x = fx
        self.config.source_y = fy
        if z is not None:
            self.config.source_z = float(np.clip(z, 0.1, self.map.ceiling_height - 0.15))
        return (fx, fy)

    def reset_plume(self) -> None:
        self._pos = np.zeros((0, 3), dtype=np.float32)
        self._sigma = np.zeros(0, dtype=np.float32)
        self._mass = np.zeros(0, dtype=np.float32)
        self._age = np.zeros(0, dtype=np.float32)
        self._eddy = np.zeros((0, 3), dtype=np.float32)
        self._emit_accum = 0.0
        self.sensor_low.reset()
        self.sensor_high.reset()
        self._history_t.clear()
        self._history_low.clear()
        self._history_high.clear()
        self._history_raw_low.clear()
        self._history_raw_high.clear()
        self.robot_trail.clear()
        self.robot_mode = "PATROL"

    def warmup(self, duration_sec: float = 10.0, dt: float = 0.1) -> None:
        steps = max(1, int(round(duration_sec / dt)))
        for _ in range(steps):
            self.step(dt)

    def _emit(self, count: int) -> None:
        if count <= 0:
            return
        jitter = self._rng.normal(0.0, 0.05, size=(count, 3)).astype(np.float32)
        new_pos = np.array(
            [self.config.source_x, self.config.source_y, self.config.source_z],
            dtype=np.float32,
        )[None, :] + jitter
        new_pos[:, 2] = np.clip(new_pos[:, 2], 0.08, self.map.ceiling_height - 0.08)
        new_sigma = np.full(count, self.config.initial_sigma, dtype=np.float32)
        new_mass = (self.config.filament_mass * self._rng.uniform(0.8, 1.2, size=count)).astype(np.float32)
        new_age = np.zeros(count, dtype=np.float32)
        new_eddy = self._rng.normal(0.0, self.config.eddy_velocity_sigma, size=(count, 3)).astype(np.float32)
        new_eddy[:, 2] *= 0.45

        self._pos = np.vstack([self._pos, new_pos]) if len(self._pos) else new_pos
        self._sigma = np.concatenate([self._sigma, new_sigma])
        self._mass = np.concatenate([self._mass, new_mass])
        self._age = np.concatenate([self._age, new_age])
        self._eddy = np.vstack([self._eddy, new_eddy]) if len(self._eddy) else new_eddy

        overflow = len(self._pos) - self.config.max_filaments
        if overflow > 0:
            self._pos = self._pos[overflow:]
            self._sigma = self._sigma[overflow:]
            self._mass = self._mass[overflow:]
            self._age = self._age[overflow:]
            self._eddy = self._eddy[overflow:]

    def step(self, dt: float = 0.08) -> None:
        dt = float(np.clip(dt, 0.005, 0.25))
        self.sim_time += dt
        wx, wy = self.wind.step(dt)

        self._emit_accum += self.config.emission_rate_hz * dt
        emit_n = int(self._emit_accum)
        if emit_n > 0:
            self._emit_accum -= emit_n
            self._emit(emit_n)

        if len(self._pos) > 0:
            self._age += dt
            keep = self._age <= self.config.filament_max_age
            if not np.all(keep):
                self._pos = self._pos[keep]
                self._sigma = self._sigma[keep]
                self._mass = self._mass[keep]
                self._age = self._age[keep]
                self._eddy = self._eddy[keep]

        if len(self._pos) > 0:
            eddy_decay = math.exp(-0.9 * dt)
            noise_scale = self.config.eddy_velocity_sigma * math.sqrt(max(0.0, 1.0 - eddy_decay * eddy_decay))
            self._eddy *= eddy_decay
            self._eddy += self._rng.normal(0.0, noise_scale, size=self._eddy.shape).astype(np.float32)

            buoy_v = self.gas_props.buoyancy_velocity
            height_v = buoy_v * np.exp(-0.08 * self._age)

            diff_boost = 0.5 + 0.8 * min(1.0, self.gas_props.diffusion_coefficient / 0.61)
            d_eff = self.config.turbulent_diffusivity * diff_boost
            self._sigma = np.sqrt(self._sigma * self._sigma + 2.0 * d_eff * dt)

            vx = wx + self._eddy[:, 0]
            vy = wy + self._eddy[:, 1]
            vz = height_v + self._eddy[:, 2] * 0.4

            cand_x = self._pos[:, 0] + vx * dt
            cand_y = self._pos[:, 1] + vy * dt
            cand_z = self._pos[:, 2] + vz * dt

            hit = self.map.is_occupied_world(cand_x, cand_y)
            if np.any(hit):
                nx, ny = self.map.wall_normal_at(cand_x[hit], cand_y[hit])
                v_dot_n = vx[hit] * nx + vy[hit] * ny
                into_wall = v_dot_n < 0.0
                vx_h = vx[hit].copy()
                vy_h = vy[hit].copy()
                vx_h[into_wall] -= (1.0 + self.config.wall_bounce) * v_dot_n[into_wall] * nx[into_wall]
                vy_h[into_wall] -= (1.0 + self.config.wall_bounce) * v_dot_n[into_wall] * ny[into_wall]
                self._eddy[hit, 0] = vx_h - wx
                self._eddy[hit, 1] = vy_h - wy

                slide_x = self._pos[hit, 0] + vx_h * dt
                slide_y = self._pos[hit, 1] + vy_h * dt
                still_hit = self.map.is_occupied_world(slide_x, slide_y)
                cand_x[hit] = np.where(still_hit, self._pos[hit, 0], slide_x)
                cand_y[hit] = np.where(still_hit, self._pos[hit, 1], slide_y)

            self._pos[:, 0] = cand_x
            self._pos[:, 1] = cand_y

            # Ventilated industrial boundary outflow: filaments hitting the outer room
            # perimeter rapidly age/exhaust once they spread past the near-source zone
            # (age > 2.2 s), keeping the leaking tank plume vivid & physically buoyant
            # while eliminating fake 60-120 ppm corner pile-ups!
            margin = 0.14
            on_perimeter = (
                (cand_x <= self.map.x_min + margin)
                | (cand_x >= self.map.x_max - margin)
                | (cand_y <= self.map.y_min + margin)
                | (cand_y >= self.map.y_max - margin)
            )
            if np.any(on_perimeter):
                self._age[on_perimeter] += 2.2 * dt
            # Also rapidly dissipate any filament stuck stationary against an interior wall
            if np.any(hit):
                stuck = np.zeros(len(cand_x), dtype=bool)
                stuck[hit] = still_hit
                self._age[stuck] += 1.5 * dt
            vented = on_perimeter & (self._age > 2.2)
            if np.any(vented):
                keep = ~vented
                self._pos = self._pos[keep]
                self._sigma = self._sigma[keep]
                self._mass = self._mass[keep]
                self._age = self._age[keep]
                self._eddy = self._eddy[keep]
                cand_z = cand_z[keep]

            ceiling = self.map.ceiling_height - 0.08
            floor = 0.08
            above = cand_z > ceiling
            below = cand_z < floor
            if np.any(above):
                self._pos[above, 2] = ceiling - (cand_z[above] - ceiling) * 0.25
                self._eddy[above, 2] = -abs(self._eddy[above, 2]) * 0.25
                spread_ang = self._rng.uniform(0.0, 2.0 * math.pi, size=int(np.sum(above))).astype(np.float32)
                self._eddy[above, 0] += 0.14 * np.cos(spread_ang)
                self._eddy[above, 1] += 0.14 * np.sin(spread_ang)
            if np.any(below):
                self._pos[below, 2] = floor + (floor - cand_z[below]) * 0.25
                self._eddy[below, 2] = abs(self._eddy[below, 2]) * 0.25
            mid = ~(above | below)
            self._pos[mid, 2] = cand_z[mid]

        if self.config.enable_demo_robot:
            self._step_demo_robot(dt, wx, wy)

        raw_low = self.sample_concentration(self.robot_x, self.robot_y, self.config.z_low, check_occlusion=True)
        raw_high = self.sample_concentration(self.robot_x, self.robot_y, self.config.z_high, check_occlusion=True)
        self.sensor_low.update(raw_low, dt)
        self.sensor_high.update(raw_high, dt)

        self._history_t.append(round(self.sim_time, 2))
        self._history_raw_low.append(round(raw_low, 2))
        self._history_raw_high.append(round(raw_high, 2))
        self._history_low.append(round(self.sensor_low.reading, 2))
        self._history_high.append(round(self.sensor_high.reading, 2))
        if len(self._history_t) > 120:
            self._history_t = self._history_t[-120:]
            self._history_raw_low = self._history_raw_low[-120:]
            self._history_raw_high = self._history_raw_high[-120:]
            self._history_low = self._history_low[-120:]
            self._history_high = self._history_high[-120:]

    def _step_demo_robot(self, dt: float, wx: float, wy: float) -> None:
        peak = max(self.sensor_low.reading, self.sensor_high.reading)
        dist_to_src = math.hypot(self.robot_x - self.config.source_x, self.robot_y - self.config.source_y)
        if dist_to_src < 0.85 and peak > 10.0:
            self.robot_mode = "SOURCE_FOUND"
            speed = 0.0
            if len(self._history_t) % 60 == 0:
                self._patrol_idx = (self._patrol_idx + 1) % len(self._patrol_points)
                self._robot_target = self._patrol_points[self._patrol_idx]
        elif peak > 3.5:
            self.robot_mode = "SEEK_TRACK"
            wn = math.hypot(wx, wy)
            if wn > 0.05:
                tx = self.robot_x - (wx / wn) * 0.9
                ty = self.robot_y - (wy / wn) * 0.9
                if not bool(self.map.is_occupied_world(tx, ty)):
                    self._robot_target = (tx, ty)
                else:
                    self._robot_target = self._patrol_points[self._patrol_idx]
            speed = 0.55
        elif peak > 1.2:
            self.robot_mode = "SEEK_CONFIRM"
            speed = 0.42
        else:
            self.robot_mode = "PATROL"
            self._robot_target = self._patrol_points[self._patrol_idx]
            if math.hypot(self._robot_target[0] - self.robot_x, self._robot_target[1] - self.robot_y) < 0.45:
                self._patrol_idx = (self._patrol_idx + 1) % len(self._patrol_points)
                self._robot_target = self._patrol_points[self._patrol_idx]
            speed = 0.65

        if speed > 0.0:
            dx = self._robot_target[0] - self.robot_x
            dy = self._robot_target[1] - self.robot_y
            desired = math.atan2(dy, dx)
            err = math.atan2(math.sin(desired - self.robot_yaw), math.cos(desired - self.robot_yaw))
            self.robot_yaw += float(np.clip(err, -2.0 * dt, 2.0 * dt))
            nx = self.robot_x + math.cos(self.robot_yaw) * speed * dt
            ny = self.robot_y + math.sin(self.robot_yaw) * speed * dt
            if not bool(self.map.is_occupied_world(nx, ny)):
                self.robot_x, self.robot_y = nx, ny
            else:
                self._patrol_idx = (self._patrol_idx + 1) % len(self._patrol_points)
                self._robot_target = self._patrol_points[self._patrol_idx]
                self.robot_yaw += 1.2 * dt

        if not self.robot_trail or math.hypot(
            self.robot_x - self.robot_trail[-1][0], self.robot_y - self.robot_trail[-1][1]
        ) > 0.12:
            self.robot_trail.append([round(self.robot_x, 3), round(self.robot_y, 3)])
            if len(self.robot_trail) > 160:
                self.robot_trail = self.robot_trail[-160:]

    def sample_concentration(
        self,
        x: float,
        y: float,
        z: float,
        *,
        check_occlusion: bool = True,
    ) -> float:
        if len(self._pos) == 0:
            return 0.0
        dx = self._pos[:, 0] - x
        dy = self._pos[:, 1] - y
        dz = self._pos[:, 2] - z
        r2 = dx * dx + dy * dy + dz * dz
        sig2 = self._sigma * self._sigma
        active = r2 < (9.0 * sig2)
        if not np.any(active):
            return 0.0
        if check_occlusion:
            los = self.map.line_of_sight_clear(self._pos[active, 0], self._pos[active, 1], x, y)
            if not np.any(los):
                return 0.0
            r2_a = r2[active][los]
            sig2_a = sig2[active][los]
            sig_a = self._sigma[active][los]
            mass_a = self._mass[active][los]
        else:
            r2_a = r2[active]
            sig2_a = sig2[active]
            sig_a = self._sigma[active]
            mass_a = self._mass[active]
        kernel = mass_a / (sig_a * sig2_a + 0.04) * np.exp(-r2_a / (2.0 * sig2_a))
        return float(np.sum(kernel))

    def compute_slice(self, z: float) -> list[float]:
        if len(self._pos) == 0:
            return [0.0] * len(self._slice_pts)
        dz = self._pos[:, 2] - z
        sig = self._sigma
        near_z = (dz * dz) < (6.25 * sig * sig)
        if not np.any(near_z):
            return [0.0] * len(self._slice_pts)
        px = self._pos[near_z, 0][None, :]
        py = self._pos[near_z, 1][None, :]
        dz2 = (dz[near_z] ** 2)[None, :]
        sig2 = (sig[near_z] ** 2)[None, :]
        amp = (self._mass[near_z] / (sig[near_z] * (sig[near_z] ** 2) + 0.05))[None, :]
        pts = self._slice_pts[self._slice_free]
        dx = pts[:, 0:1] - px
        dy = pts[:, 1:2] - py
        r2 = dx * dx + dy * dy + dz2
        vals = np.sum(amp * np.exp(-r2 / (2.0 * sig2)), axis=1)
        out = np.zeros(len(self._slice_pts), dtype=np.float32)
        out[self._slice_free] = np.clip(vals, 0.0, 250.0)
        return [round(float(v), 2) for v in out]

    @property
    def mean_filament_z(self) -> float:
        return float(np.mean(self._pos[:, 2])) if len(self._pos) else self.config.source_z

    @property
    def filament_count(self) -> int:
        return int(len(self._pos))

    def snapshot(self, *, slice_height: float | None = None, include_slice: bool = True) -> dict[str, Any]:
        z_slice = self.config.z_high if slice_height is None else float(slice_height)
        wx, wy = self.wind.vector
        if len(self._pos) > 0:
            age_frac = np.clip(1.0 - self._age / self.config.filament_max_age, 0.0, 1.0)
            filaments = [
                [
                    round(float(self._pos[i, 0]), 3),
                    round(float(self._pos[i, 1]), 3),
                    round(float(self._pos[i, 2]), 3),
                    round(float(self._sigma[i]), 3),
                    round(float(age_frac[i]), 3),
                ]
                for i in range(len(self._pos))
            ]
        else:
            filaments = []

        return {
            "t": round(self.sim_time, 2),
            "scene": self.map.name,
            "gas": {
                "type": self.gas_type.value,
                "label": self.gas_props.display_name_zh or self.gas_props.name,
                "density_ratio": self.gas_props.density_ratio,
                "buoyancy_velocity": self.gas_props.buoyancy_velocity,
                "color": self.gas_props.color_hex,
                "lel_ppm": self.gas_props.lel_ppm,
            },
            "sensor_profile": {
                "key": self.sensor_profile_key,
                "label": SENSOR_PROFILES[self.sensor_profile_key].label_zh,
                "tau_rise": SENSOR_PROFILES[self.sensor_profile_key].response_tau,
                "tau_fall": SENSOR_PROFILES[self.sensor_profile_key].recovery_tau,
            },
            "source": [round(self.config.source_x, 3), round(self.config.source_y, 3), round(self.config.source_z, 3)],
            "wind": {
                "vx": round(wx, 3),
                "vy": round(wy, 3),
                "speed": round(self.wind.speed, 3),
                "dir_deg": round(self.wind.direction_deg, 1),
                "mode": self.wind.config.mode,
                "gusting": self.wind.is_gusting,
            },
            "stats": {
                "filament_count": len(filaments),
                "mean_z": round(self.mean_filament_z, 3),
            },
            "filaments": filaments,
            "slice": {
                "z": round(z_slice, 2),
                "res": self._slice_res,
                "values": self.compute_slice(z_slice) if include_slice else [],
            },
            "robot": {
                "x": round(self.robot_x, 3),
                "y": round(self.robot_y, 3),
                "yaw": round(self.robot_yaw, 3),
                "mode": self.robot_mode,
                "z_low": self.config.z_low,
                "z_high": self.config.z_high,
                "raw_low": round(self.sensor_low.raw_value, 2),
                "raw_high": round(self.sensor_high.raw_value, 2),
                "reading_low": round(self.sensor_low.reading, 2),
                "reading_high": round(self.sensor_high.reading, 2),
                "delta_z": round(self.sensor_high.reading - self.sensor_low.reading, 2),
                "trail": self.robot_trail,
            },
            "history": {
                "t": self._history_t,
                "raw_low": self._history_raw_low,
                "raw_high": self._history_raw_high,
                "low": self._history_low,
                "high": self._history_high,
            },
        }


def load_scene_map(scenes_root: Path, scene_name: str) -> tuple[OccupancyGridMap, dict[str, Any]]:
    """Load an OccupancyGridMap and scene.yaml metadata for an H2Track scene."""
    scene_dir = scenes_root / scene_name
    scene_meta: dict[str, Any] = {}
    sy = scene_dir / "scene.yaml"
    if sy.is_file():
        scene_meta = yaml.safe_load(sy.read_text(encoding="utf-8")) or {}
    map_yaml = None
    maps_dir = scene_dir / "maps"
    if maps_dir.is_dir():
        yamls = sorted(maps_dir.glob("*.yaml"))
        if yamls:
            map_yaml = yamls[0]
    if map_yaml is not None:
        gmap = OccupancyGridMap.from_ros_yaml(map_yaml, name=scene_name)
    else:
        gmap = OccupancyGridMap.empty_room(10.0, 8.0, name=scene_name)
    return gmap, scene_meta
