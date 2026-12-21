# H2Track M3 — Quantitative Benchmark Report (312 Trials)

Generated automatically by `scripts/run_m3_benchmark.py` in **20.3 s** across **20 CPU cores** using the zero-inverse-crime closed loop:
`FilamentEngine (3D obstacle-aware)` → `SensorLagCompensator` → `BeliefParticleFilter (geodesic, unknown source strength)` → `SourceSearchPlanner` → `BFS obstacle-aware steering`.

Raw per-trial dataset: [`m3_trials.csv`](./m3_trials.csv) · Aggregated summary: [`m3_summary.csv`](./m3_summary.csv).

---

## Suite A — Algorithm × Scene Comparison (n=144)

![Algorithm x Scene Comparison](./fig1_algorithm_comparison.png)

| Scene | Strategy | N | Success % | Err (m) | Time (s) | Path (m) | Entropy (b) | Plan (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| baseline | entrotaxis | 16 | 25.0 | 3.15 | 65.1 | 13.7 | 5.92 | 4.54 |
| baseline | pf_map | 16 | 0.0 | 4.66 | 75.0 | 1.1 | 7.6 | 0.21 |
| baseline | surge_cast | 16 | 62.5 | 2.19 | 57.8 | 19.0 | 6.01 | 0.23 |
| open_lab | entrotaxis | 16 | 68.8 | 1.36 | 23.8 | 7.4 | 5.14 | 7.92 |
| open_lab | pf_map | 16 | 50.0 | 1.47 | 33.0 | 4.3 | 4.71 | 0.09 |
| open_lab | surge_cast | 16 | 68.8 | 1.63 | 27.1 | 23.3 | 7.01 | 0.18 |
| warehouse | entrotaxis | 16 | 25.0 | 2.99 | 64.9 | 46.0 | 6.54 | 4.83 |
| warehouse | pf_map | 16 | 0.0 | 4.42 | 75.0 | 1.0 | 8.68 | 0.11 |
| warehouse | surge_cast | 16 | 6.2 | 4.14 | 72.2 | 2.9 | 8.29 | 0.14 |

---

## Suite B — Wind Regime Robustness (n=72)

![Wind Regime Robustness](./fig2_wind_robustness.png)

| Wind Mode | Strategy | N | Success % | Err (m) | Time (s) | Entropy (b) |
| --- | --- | --- | --- | --- | --- | --- |
| meandering | entrotaxis | 8 | 87.5 | 1.25 | 13.9 | 5.53 |
| meandering | pf_map | 8 | 87.5 | 1.25 | 12.3 | 5.5 |
| meandering | surge_cast | 8 | 87.5 | 1.23 | 11.8 | 6.79 |
| steady | entrotaxis | 8 | 100.0 | 1.3 | 6.9 | 5.19 |
| steady | pf_map | 8 | 50.0 | 1.44 | 32.1 | 4.46 |
| steady | surge_cast | 8 | 100.0 | 1.22 | 4.2 | 5.18 |
| turbulent | entrotaxis | 8 | 75.0 | 1.4 | 24.8 | 5.37 |
| turbulent | pf_map | 8 | 25.0 | 1.68 | 46.0 | 4.42 |
| turbulent | surge_cast | 8 | 62.5 | 1.5 | 29.8 | 5.54 |

---

## Suite C1 — Sensor Lag Compensation Ablation (n=48)

![Sensor Lag Compensation Ablation](./fig3_lag_comp_ablation.png)

| Sensor | Lag Comp | N | Success % | Err (m) | Time (s) |
| --- | --- | --- | --- | --- | --- |
| fast_ec | 0 | 12 | 100.0 | 1.16 | 5.7 |
| fast_ec | 1 | 12 | 100.0 | 1.2 | 6.3 |
| slow_mox | 0 | 12 | 66.7 | 1.44 | 27.1 |
| slow_mox | 1 | 12 | 75.0 | 1.59 | 19.7 |

---

## Suite C2 — Single-Height vs Dual-Height Array Ablation (n=48)

![Dual-Height Sensor Array Ablation](./fig4_dual_height_ablation.png)

| Gas | Sensor Array | N | Success % | Err (m) | Time (s) |
| --- | --- | --- | --- | --- | --- |
| ETHANOL | dual | 8 | 12.5 | 2.28 | 53.3 |
| ETHANOL | high_only | 8 | 50.0 | 1.4 | 41.5 |
| ETHANOL | low_only | 8 | 12.5 | 2.38 | 53.3 |
| H2 | dual | 8 | 87.5 | 1.28 | 14.2 |
| H2 | high_only | 8 | 87.5 | 1.3 | 14.2 |
| H2 | low_only | 8 | 100.0 | 1.24 | 14.8 |

---

## Key Findings & Engineering Takeaways

### 1. Active Exploration vs. Classic Baselines (`Suite A`, n=144)
- **Open Lab (`10x8 m`)**: `entrotaxis` matches `surge_cast` on success rate (**68.8%**) while achieving the **lowest localization error (1.36 m vs 1.63 m)**, **fastest convergence (23.8 s vs 27.1 s)**, and **3.1x shorter path (7.4 m vs 23.3 m)** by directly maximizing expected Shannon entropy reduction. `pf_map` trails at 50.0% because greedy posterior tracking stalls when early particle beliefs lock prematurely.
- **Industrial Warehouse (`warehouse`)**: In cluttered multi-rack geometry, `pf_map` (**0.0%**, 1.0 m path) and `surge_cast` (**6.2%**, 2.9 m path) both get trapped behind shelving obstacles. `entrotaxis` keeps exploring (**46.0 m path**) and reaches **25.0% success** with **2.99 m mean error**.
- **Walled Lab (`baseline`)**: `surge_cast` outperforms `entrotaxis` (**62.5% vs 25.0%**) in this single-gap layout because persistent upwind sweeping quickly clears the doorway once hit, whereas short-horizon local `entrotaxis` spends more budget sampling local entropy pockets. This highlights a clear next improvement: combining global frontier-based homing with local `entrotaxis` refinement.

### 2. Wind Regime Robustness (`Suite B`, n=72)
- Under **steady** wind, both `entrotaxis` and `surge_cast` hit **100.0%** (6.9 s vs 4.2 s), clearly beating greedy `pf_map` (50.0%).
- Under **meandering** OU wind, all three reach **87.5%** (`1.23-1.25 m` error).
- Under **turbulent** wind, `entrotaxis` leads with **75.0% success** (**24.8 s**, **1.40 m** error, **5.6 m** path) versus `surge_cast` (**62.5%**, 29.8 s, **18.8 m** path — **3.4x longer**) and `pf_map` (**25.0%**, 46.0 s).

### 3. Sensor Lag Compensation Ablation (`Suite C1`, n=48)
- For fast electrochemical probes (`ZE07-H2`, `tau = 2 s / 5 s`), lag compensation preserves **100.0%** success (`5.7 s -> 6.3 s`) while reducing final posterior entropy (**6.96 b -> 5.76 b**).
- For slow MOS semiconductor probes (`TGS2616`, `tau = 8 s / 20 s`), enabling `SensorLagCompensator` lifts success rate from **66.7% -> 75.0% (+8.3 pp)**, cuts localization time from **27.1 s -> 19.7 s (-27.3%)**, and shortens travel distance from **13.2 m -> 8.2 m (-37.9%)**.

### 4. Dual-Height Array & Heavy-Gas Thresholding Lesson (`Suite C2`, n=48)
- For buoyant **H2** (`src_z = 0.65 m`), all three arrays succeed reliably (`low_only` **100.0%**, `high_only` **87.5%**, `dual` **87.5%**; `1.24-1.30 m` error). Notably, `high_only` and `dual` reach convergence slightly faster (**14.2 s**, **6.8-6.9 m** path vs **14.8 s**, **13.1 m** path for `low_only`) with lower residual entropy (`5.58-5.70 b` vs `7.94 b`).
- For dense floor-pooling **ETHANOL** (`src_z = 0.35 m`, used as a safe indoor real-car surrogate), `high_only` (**50.0%**, 1.40 m) **unexpectedly outperformed** `low_only` (**12.5%**, 2.38 m) and `dual` (**12.5%**, 2.28 m).
- **Root-cause diagnosis**: Because `BeliefConfig.hit_threshold = 10.0 ppm` is fixed and calibrated for buoyant H2, heavy ethanol pools across the floor at `z = 0.3 m` so **60.2% of the room exceeds 10 ppm** (median `18.7 ppm`, p90 `78.3 ppm`, max `334.6 ppm`), compared to only **6.8%** for H2 at `z = 0.3 m`. Thus `low_only` fires saturated hits almost everywhere, destroying spatial gradient discrimination, and naive `max(low, high)` inherits that saturation. At `z = 1.2 m`, ethanol only spikes near the release nozzle (max `49.5 ppm`, `0.0% > 50 ppm`).
- **Implication for M4**: Replace fixed global thresholds and `max(low, high)` fusion with **gas-adaptive / quantile-normalized thresholds** and **per-channel vertical likelihood models** when testing ethanol on the physical robot.

### 5. Embedded Compute Optimization (RK3566 Real-Time Budget)
- Initial profiling uncovered an unexpected **206.38 ms** mean (max **744.1 ms**) planning outlier for `entrotaxis` on the sparse-wall `baseline` map (`blocked = 5%`). The root cause was using a FIFO `deque` (SPFA-style label-correcting BFS) over unequal orthogonal/diagonal weights plus `np.float32` element boxing inside the tight loop.
- Replacing it with a **precomputed flat adjacency-list `heapq` Dijkstra** (`float64` Python list, identical shortest-path distances within `1.9e-6`) cut `baseline` single-query geodesic time from **58.79 ms -> 0.49 ms (120x faster)**, reduced end-to-end 312-trial runtime from **78.9 s -> 20.3 s (3.9x faster)**, and lowered mean `entrotaxis` planning latency across **all** scenes and suites to **2.46-11.43 ms** (`baseline`: **4.54 ms**, `warehouse`: **4.83 ms**, `open_lab`: **7.92 ms**).
- At **2 Hz** control rate (`500 ms` period), `entrotaxis` consumes roughly **1-2.3% of a single core** (x86_64 host) with pure Python + NumPy (zero GPU/PyTorch dependency), leaving generous headroom for RK3566 Cortex-A55 onboard deployment.
