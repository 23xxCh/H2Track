"""Gas type definitions and physical properties for H2Track V2.

Supports multiple gas species for simulation and real-car validation:
- Hydrogen (H2): Extremely buoyant (0.069x air), rises fast and pools at ceiling
- Methane (CH4): Lighter than air (0.554x air), moderate rise
- Carbon Monoxide (CO): Near-neutral (0.967x air)
- Propane (C3H8): Heavier than air (1.52x air), sinks toward floor
- Ethanol (ETHANOL): Heavier than air (1.59x air), safe indoor real-car test surrogate
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class GasType(Enum):
    """Supported gas types."""

    HYDROGEN = "H2"
    METHANE = "CH4"
    CARBON_MONOXIDE = "CO"
    PROPANE = "C3H8"
    ETHANOL = "ETHANOL"
    CUSTOM = "CUSTOM"


@dataclass(frozen=True)
class GasProperties:
    """Physical and sensing properties of a gas species."""

    name: str
    molecular_weight: float
    density_ratio: float  # Relative to air (1.0)
    diffusion_coefficient: float  # cm^2/s in air
    typical_concentration_range: tuple[float, float]
    alarm_threshold: float  # ppm
    sensor_height: float  # Recommended primary sensor height (m)
    buoyancy_velocity: float = 0.0  # Steady vertical drift in m/s (+up, -down)
    lel_ppm: float = 40000.0  # Lower explosive limit in ppm
    display_name_zh: str = ""
    color_hex: str = "#38bdf8"


GAS_PROPERTIES: dict[GasType, GasProperties] = {
    GasType.HYDROGEN: GasProperties(
        name="Hydrogen",
        molecular_weight=2.016,
        density_ratio=0.069,
        diffusion_coefficient=0.61,
        typical_concentration_range=(0.0, 100.0),
        alarm_threshold=250.0,
        sensor_height=1.2,
        buoyancy_velocity=0.58,
        lel_ppm=40000.0,
        display_name_zh="氢气 (H2) · 强上升",
        color_hex="#38bdf8",
    ),
    GasType.ETHANOL: GasProperties(
        name="Ethanol",
        molecular_weight=46.07,
        density_ratio=1.59,
        diffusion_coefficient=0.115,
        typical_concentration_range=(0.0, 100.0),
        alarm_threshold=1000.0,
        sensor_height=0.3,
        buoyancy_velocity=-0.22,
        lel_ppm=33000.0,
        display_name_zh="酒精/乙醇 (C2H5OH) · 下沉实测",
        color_hex="#a78bfa",
    ),
    GasType.METHANE: GasProperties(
        name="Methane",
        molecular_weight=16.04,
        density_ratio=0.554,
        diffusion_coefficient=0.22,
        typical_concentration_range=(0.0, 100.0),
        alarm_threshold=5000.0,
        sensor_height=1.2,
        buoyancy_velocity=0.24,
        lel_ppm=50000.0,
        display_name_zh="甲烷 (CH4) · 中度上升",
        color_hex="#2dd4bf",
    ),
    GasType.CARBON_MONOXIDE: GasProperties(
        name="Carbon Monoxide",
        molecular_weight=28.01,
        density_ratio=0.967,
        diffusion_coefficient=0.21,
        typical_concentration_range=(0.0, 500.0),
        alarm_threshold=50.0,
        sensor_height=0.5,
        buoyancy_velocity=0.02,
        lel_ppm=125000.0,
        display_name_zh="一氧化碳 (CO) · 近中性",
        color_hex="#fbbf24",
    ),
    GasType.PROPANE: GasProperties(
        name="Propane",
        molecular_weight=44.10,
        density_ratio=1.52,
        diffusion_coefficient=0.11,
        typical_concentration_range=(0.0, 100.0),
        alarm_threshold=1000.0,
        sensor_height=0.3,
        buoyancy_velocity=-0.20,
        lel_ppm=21000.0,
        display_name_zh="丙烷 (C3H8) · 下沉",
        color_hex="#fb923c",
    ),
}


def parse_gas_type(name: str | GasType) -> GasType:
    """Parse a string or GasType enum cleanly, defaulting to HYDROGEN."""
    if isinstance(name, GasType):
        return name
    token = str(name).strip().upper()
    aliases = {
        "H2": GasType.HYDROGEN,
        "HYDROGEN": GasType.HYDROGEN,
        "ETHANOL": GasType.ETHANOL,
        "ALCOHOL": GasType.ETHANOL,
        "C2H5OH": GasType.ETHANOL,
        "CH4": GasType.METHANE,
        "METHANE": GasType.METHANE,
        "CO": GasType.CARBON_MONOXIDE,
        "C3H8": GasType.PROPANE,
        "PROPANE": GasType.PROPANE,
    }
    return aliases.get(token, GasType.HYDROGEN)


def get_gas_properties(gas_type: GasType | str) -> GasProperties:
    """Get properties for a gas type."""
    gt = parse_gas_type(gas_type)
    return GAS_PROPERTIES.get(gt, GAS_PROPERTIES[GasType.HYDROGEN])


def get_sensor_height(gas_type: GasType | str) -> float:
    """Get recommended sensor height (m) for a gas type."""
    return get_gas_properties(gas_type).sensor_height


def get_gas_behavior(gas_type: GasType | str) -> str:
    """Return 'rising', 'sinking', or 'neutral'."""
    props = get_gas_properties(gas_type)
    if props.density_ratio < 0.8:
        return "rising"
    if props.density_ratio > 1.2:
        return "sinking"
    return "neutral"
