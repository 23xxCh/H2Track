"""Regularized inverse first-order sensor lag compensator (Sim2Real ready).

Real MOX / electrochemical H2 sensors (e.g., TGS2616, MQ-8, ZE07-H2) behave
approximately like asymmetric first-order lags:
    tau * d(c_meas)/dt + c_meas = c_true

Inverting directly amplifies ADC quantization noise. This compensator applies
exponential smoothing to the finite difference derivative, uses asymmetric
rise/fall time constants, clamps output spikes, and gracefully degrades to
pass-through for ultra-fast optical sensors (tau < 0.5 s).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class LagCompensatorConfig:
    tau_rise: float = 2.0  # seconds (sensor adsorption / rise)
    tau_fall: float = 5.0  # seconds (sensor desorption / recovery)
    deriv_alpha: float = 0.25  # smoothing factor for dC/dt [0, 1]
    gain: float = 0.85  # partial inversion factor (<1 improves noise robustness)
    max_boost_ppm: float = 120.0  # cap derivative correction amplitude
    max_output_ppm: float = 500.0  # sensor physical saturation limit


class SensorLagCompensator:
    """Real-time asymmetric lag compensator for gas concentration streams."""

    def __init__(self, config: LagCompensatorConfig | None = None) -> None:
        self.cfg = config or LagCompensatorConfig()
        self._prev_raw: float | None = None
        self._smooth_deriv = 0.0
        self.last_output = 0.0

    def reset(self) -> None:
        self._prev_raw = None
        self._smooth_deriv = 0.0
        self.last_output = 0.0

    def configure(self, *, tau_rise: float, tau_fall: float) -> None:
        self.cfg.tau_rise = max(0.0, float(tau_rise))
        self.cfg.tau_fall = max(0.0, float(tau_fall))

    def update(self, measured_ppm: float, dt: float) -> float:
        c = max(0.0, float(measured_ppm))
        if self._prev_raw is None or dt <= 1e-4:
            self._prev_raw = c
            self._smooth_deriv = 0.0
            self.last_output = c
            return c

        raw_deriv = (c - self._prev_raw) / dt
        self._prev_raw = c
        a = max(0.01, min(1.0, self.cfg.deriv_alpha))
        self._smooth_deriv = (1.0 - a) * self._smooth_deriv + a * raw_deriv

        # Use shorter tau when rising, longer tau when falling (physical desorption lag)
        tau = self.cfg.tau_rise if self._smooth_deriv >= 0.0 else self.cfg.tau_fall
        # Skip compensation for ultra-fast optical sensors
        if tau < 0.5:
            self.last_output = min(self.cfg.max_output_ppm, c)
            return self.last_output

        correction = self.cfg.gain * tau * self._smooth_deriv
        if correction > 0.0:
            # Suppress single-frame noise amplification near baseline (e.g. 0.4->1.9 ppm jitter)
            # while preserving full acceleration on real plume ramps.
            rel_cap = max(1.5, 1.5 * c)
            correction = min(correction, rel_cap)
        correction = max(-self.cfg.max_boost_ppm, min(self.cfg.max_boost_ppm, correction))
        est = max(0.0, min(self.cfg.max_output_ppm, c + correction))
        self.last_output = est
        return est
