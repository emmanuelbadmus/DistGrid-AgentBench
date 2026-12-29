from __future__ import annotations

import csv
import json
import math
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

import matplotlib

matplotlib.use("Agg", force=True)
import matplotlib.pyplot as plt
import numpy as np

from distgrid_bench.tools.decorators import agent_tool

from distgrid_bench.tools import tool_config as config
from distgrid_bench.tools.shared_registry import SharedRegistry


@dataclass
class DSSECase:
    feeder: str
    backend: str
    network_model: Any
    bus_names: list[str]
    linear: Any
    demand: Any


@dataclass
class DSSEReport:
    voltage_rmse_pu: Optional[float] = None
    max_abs_error_pu: Optional[float] = None
    residual_threshold: Optional[float] = None
    bad_measurement_count: int = 0
    notes: list[str] = field(default_factory=list)


class DSSEAdapter:
    """
    Distribution-system state estimation on the active three-phase feeder.

    The truth is a power flow, the measurements are its voltage magnitudes with noise, and
    the estimator is weighted least squares on the network equations. A bus here is one phase
    of a feeder node, named `<node>_<phase>`.
    """

    def __init__(self, registry: SharedRegistry):
        self.registry = registry
        self.output_dir = config.EXECUTION_OUTPUT_DIR / "dsse"

    def _get(self, key: str):
        return self.registry.get(key)

    def _set(self, key: str, value: Any) -> None:
        self.registry.set(key, value)

    @agent_tool
    def load_dsse_case(
        self,
        feeder: Literal["south_hero", "rochester", "stowe", "glover"] = "south_hero",
        backend: Literal["auto", "synthetic", "openpy_dsse"] = "auto",
    ) -> str:
        """
        Load a DSSE benchmark case for the specified distribution feeder.

        Args:
            feeder: Distribution feeder used as the DSSE benchmark network.
            backend: `auto` and `synthetic` both use the built-in power flow and estimator. `openpy_dsse` is not available.

        Returns:
            str: Status message describing the loaded DSSE case and active backend.
        """
        if backend == "openpy_dsse":
            return "Error: The OpenPy-DSSE backend is not available. Use 'auto' or 'synthetic'."
        network_model = self._get("network:active")
        if not network_model:
            return "Error: Required network state is missing."
        loaded = self._get("network:feeder")
        if loaded and feeder != loaded:
            return f"Error: The active feeder is '{loaded}', not '{feeder}'. Load '{feeder}' first."
        try:
            from .network.feeder_study import LinearFeeder, feeder_demand
        except ImportError:
            return "Error: The network package (tools/network), which this tool needs, is not installed."
        try:
            linear = LinearFeeder(network_model)
            demand = feeder_demand(network_model, feeder, self.registry)
        except Exception as exc:
            return f"Error: Could not set up the DSSE case: {exc}"

        case = DSSECase(feeder, "built-in", network_model, linear.names, linear, demand)
        self._set("network_model", network_model)
        self._set("dsse:case", case)
        return (
            f"Loaded DSSE case for '{feeder}' with {len(case.bus_names)} buses (one per phase) and "
            f"{len(network_model.loads)} loads. Demand: {demand.p_w.sum() / 1000.0:.1f} kW ({demand.source})."
        )

    @agent_tool
    def run_truth_powerflow(self) -> str:
        """
        Create a synthetic ground-truth voltage state for the loaded feeder.

        Solves the three-phase power flow of the feeder. Its voltage magnitudes are the
        reference for measurement synthesis and estimation error calculation.

        Returns:
            str: Summary of the truth voltage state including bus count.
        """
        case = self._get("dsse:case")
        if not case:
            return "Error: Missing dsse:case."

        try:
            voltage = case.linear.per_unit(
                case.linear.power_flow(case.demand.p_w - case.demand.solar_w, case.demand.q_var))
        except ArithmeticError as exc:
            return f"Error: {exc}."
        truth = dict(zip(case.bus_names, voltage.tolist()))
        self._set("truth_voltage_state", truth)
        self._set(
            "truth_powerflow_state",
            {"backend": case.backend, "feeder": case.feeder, "bus_count": len(truth)},
        )
        return (
            f"Truth power flow solved for {len(truth)} buses: {voltage.min():.4f}-{voltage.max():.4f} p.u. "
            "Registered `truth_voltage_state`."
        )

    @agent_tool
    def generate_measurements_from_truth(
        self,
        noise_std_pu: float = 0.003,
        coverage: float = 1.0,
        seed: int = 7,
    ) -> str:
        """
        Generate noisy voltage measurements from the synthetic truth state.

        Produces a measurement set by adding Gaussian noise to the truth voltages,
        covering a configurable fraction of buses. Every load also gets a
        pseudo-measurement: its average demand in a week of meter data, with the
        spread of that week as its uncertainty.

        Args:
            noise_std_pu: Standard deviation of voltage measurement noise in per-unit.
            coverage: Fraction of buses receiving direct measurements (0 to 1).
            seed: Random seed for repeatable benchmark generation.

        Returns:
            str: Summary of generated measurements and pseudo-measurements.
        """
        truth = self._get("truth_voltage_state")
        case = self._get("dsse:case")
        if not truth or not case:
            return "Error: Missing truth_voltage_state."
        if noise_std_pu < 0:
            return "Error: noise_std_pu must not be negative."
        from .network.feeder_study import load_keys, pseudo_loads

        rng = random.Random(seed)
        coverage = max(0.0, min(1.0, coverage))
        measurements = []
        for bus, value in truth.items():
            if rng.random() <= coverage:
                noisy = value + rng.gauss(0.0, noise_std_pu)
                measurements.append({
                    "id": f"v_{bus}",
                    "type": "voltage_magnitude",
                    "bus": bus,
                    "value_pu": round(noisy, 6),
                    "std_pu": noise_std_pu,
                })

        p, q, p_std = pseudo_loads(case.network_model, case.feeder)
        pseudo = [
            {"load": load, "p_w": float(a), "q_var": float(b), "std_w": float(c)}
            for load, a, b, c in zip(load_keys(case.network_model), p, q, p_std)
        ]
        covariance = {m["id"]: round(m["std_pu"] ** 2, 10) for m in measurements}
        self._set("measurement_set", measurements)
        self._set("measurement_covariance", covariance)
        self._set("pseudo_measurement_set", pseudo)
        return f"Generated {len(measurements)} measurements and {len(pseudo)} pseudo-measurements."

    def load_measurement_file(self, file_path: str) -> str:
        """
        Load DSSE measurements from a JSON or CSV file.

        Args:
            file_path: JSON or CSV measurement file path.

        Returns:
            str: Status message with measurement count.
        """
        path = Path(file_path)
        if not path.exists():
            return f"Error: Measurement file not found: {file_path}"
        if path.suffix.lower() == ".json":
            rows = json.loads(path.read_text())
        elif path.suffix.lower() == ".csv":
            with path.open(newline="") as fh:
                rows = list(csv.DictReader(fh))
        else:
            return "Error: Unsupported measurement format. Use JSON or CSV."

        measurements = []
        for idx, row in enumerate(rows):
            bus = str(row.get("bus") or row.get("bus_id") or "").strip()
            value = row.get("value_pu", row.get("voltage_pu"))
            if not bus or value is None:
                continue
            std = float(row.get("std_pu", 0.003))
            measurements.append({
                "id": str(row.get("id") or f"file_v_{idx}"),
                "type": "voltage_magnitude",
                "bus": bus,
                "value_pu": float(value),
                "std_pu": std,
            })
        self._set("measurement_set", measurements)
        self._set("measurement_covariance", {m["id"]: m["std_pu"] ** 2 for m in measurements})
        return f"Loaded {len(measurements)} measurements from {file_path}."

    @agent_tool
    def drop_measurements(self, drop_fraction: float = 0.2, seed: int = 11) -> str:
        """
        Remove a random fraction of measurements to emulate telemetry outages.

        Args:
            drop_fraction: Fraction of measurements to remove (0 to 1).
            seed: Random seed for repeatable dropping.

        Returns:
            str: Count of removed and remaining measurements.
        """
        measurements = list(self._get("measurement_set") or [])
        if not measurements:
            return "Error: Missing measurement_set. Generate or load measurements first."
        rng = random.Random(seed)
        count = max(1, int(len(measurements) * max(0.0, min(1.0, drop_fraction))))
        drop_ids = set(rng.sample([m["id"] for m in measurements], min(count, len(measurements))))
        kept = [m for m in measurements if m["id"] not in drop_ids]
        self._set("measurement_set", kept)
        self._set("missing_measurement_mask", sorted(drop_ids))
        return f"Dropped {len(drop_ids)} measurements; {len(kept)} measurements remain."

    @agent_tool
    def inject_bad_data(
        self,
        target_fraction: float = 0.1,
        magnitude_pu: float = 0.05,
        seed: int = 19,
    ) -> str:
        """
        Inject a deterministic voltage bias into a fraction of measurements.

        Corrupts selected measurements by adding a fixed offset, simulating
        meter failures or communication errors for bad-data detection testing.

        Args:
            target_fraction: Fraction of measurements to corrupt (0 to 1).
            magnitude_pu: Voltage bias added to each corrupted measurement in per-unit.
            seed: Random seed for target selection.

        Returns:
            str: Count of corrupted measurements.
        """
        measurements = [dict(m) for m in (self._get("measurement_set") or [])]
        if not measurements:
            return "Error: Missing measurement_set. Generate or load measurements first."
        rng = random.Random(seed)
        count = max(1, int(len(measurements) * max(0.0, min(1.0, target_fraction))))
        target_ids = set(rng.sample([m["id"] for m in measurements], min(count, len(measurements))))
        for measurement in measurements:
            if measurement["id"] in target_ids:
                measurement["value_pu"] = round(float(measurement["value_pu"]) + magnitude_pu, 6)
                measurement["bad_data"] = True
        record = {"target_ids": sorted(target_ids), "magnitude_pu": magnitude_pu}
        self._set("measurement_set", measurements)
        self._set("bad_data_injection_record", record)
        return f"Injected bad data into {len(target_ids)} measurements."

    @agent_tool
    def build_measurement_topology(self) -> str:
        """
        Construct the observation matrix that maps measurements to network state variables.

        The state variables are the real and reactive current of every load, which fix all
        voltages through the network equations. The matrix holds the change of each measured
        voltage per unit of each state, weighted by the measurement noise. The summary says
        how many states the measurements can determine without pseudo-measurements.

        Returns:
            str: Summary of the observation topology including state count, measurement count, and coverage.
        """
        case = self._get("dsse:case")
        measurements = self._get("measurement_set")
        if not case or not measurements:
            return "Error: Missing dsse:case or measurement_set."
        try:
            estimator = self._estimator(case, measurements)
        except ValueError as exc:
            return f"Error: {exc}"
        n_states = 2 * estimator.loads
        observed = len({m["bus"] for m in measurements})
        coverage = round(observed / len(case.bus_names), 4)
        topology = {
            "n_states": n_states,
            "n_measurements": len(measurements),
            "coverage": coverage,
            "observed_buses": observed,
            "observable_states": estimator.observable_states(),
        }
        self._set("dsse:topology", topology)
        return (
            f"Measurement topology built: {n_states} state variables, {len(measurements)} measurements, "
            f"{coverage:.0%} of {len(case.bus_names)} buses measured. The measurements alone determine "
            f"{topology['observable_states']} of the {n_states} states. Registered `dsse:topology`."
        )

    @staticmethod
    def _estimator(case: DSSECase, measurements: list[dict]):
        from .network.feeder_study import StateEstimator

        position = {name: k for k, name in enumerate(case.bus_names)}
        unknown = [m["bus"] for m in measurements if m["bus"] not in position]
        if unknown:
            raise ValueError(f"{len(unknown)} measurements are at buses that are not in the feeder, e.g. '{unknown[0]}'.")
        return StateEstimator(
            case.linear,
            np.array([position[m["bus"]] for m in measurements]),
            np.array([float(m["value_pu"]) for m in measurements]),
            np.array([float(m["std_pu"]) for m in measurements]),
        )

    @agent_tool
    def run_dsse(self, use_pseudo_measurements: bool = True) -> str:
        """
        Run the weighted least-squares state estimator on the active measurement set.

        Estimates the load currents that best explain the measurements through the network
        equations, and from them every bus voltage. Load pseudo-measurements supplement sparse
        telemetry; without them, loads that the measurements cannot see are taken as zero.

        Args:
            use_pseudo_measurements: Include the load pseudo-measurements.

        Returns:
            str: Estimation summary including bus count and measurement count.
        """
        measurements = self._get("measurement_set")
        if not measurements:
            return "Error: Missing measurement_set. Generate or load measurements first."

        case = self._get("dsse:case")
        if not case:
            return "Error: Missing dsse:case."
        pseudo = self._get("pseudo_measurement_set") if use_pseudo_measurements else None
        loads = None
        if pseudo:
            p, q, std = (np.array([row[key] for row in pseudo]) for key in ("p_w", "q_var", "std_w"))
            loads = (p - case.demand.solar_w, q, std, std)
        try:
            estimate = self._estimator(case, measurements).solve(loads)
        except (ValueError, ArithmeticError) as exc:
            return f"Error: {exc}"

        estimated = dict(zip(case.bus_names, estimate.voltage_pu.tolist()))
        self._set("estimated_state", estimated)
        self._set("dsse:estimate", {"solution": estimate, "measurements": measurements})
        self._set("residual_report", [
            {"id": m["id"], "bus": m["bus"], "residual_pu": round(float(r), 6), "normalized_residual": round(float(n), 3)}
            for m, r, n in zip(measurements, estimate.residual_pu, estimate.normalized_residual)
        ])
        support = f"{len(pseudo)} load pseudo-measurements" if pseudo else "no pseudo-measurements"
        message = f"DSSE completed for {len(estimated)} buses using {len(measurements)} measurements and {support}."
        if estimate.unobservable_states:
            message += (
                f" The measurements cannot determine {estimate.unobservable_states} of the "
                f"{2 * len(case.network_model.loads)} load states, which stay at zero load."
            )
        return message

    @agent_tool
    def compute_state_estimation_error(self) -> str:
        """
        Compute voltage estimation error relative to the synthetic truth state.

        Calculates RMSE and maximum absolute error across all buses where both
        estimated and truth voltages are available.

        Returns:
            str: Voltage RMSE and maximum absolute error in per-unit.
        """
        estimated = self._get("estimated_state")
        truth = self._get("truth_voltage_state")
        if not estimated or not truth:
            return "Error: Missing estimated_state or truth_voltage_state."
        common = sorted(set(estimated) & set(truth))
        if not common:
            return "Error: No common buses between estimate and truth."
        errors = [float(estimated[b]) - float(truth[b]) for b in common]
        rmse = math.sqrt(sum(e * e for e in errors) / len(errors))
        max_abs = max(abs(e) for e in errors)
        report = DSSEReport(voltage_rmse_pu=rmse, max_abs_error_pu=max_abs)
        self._set("state_error_report", report)
        return f"Voltage RMSE: {rmse:.6f} p.u.; Max abs error: {max_abs:.6f} p.u."

    @agent_tool
    def detect_bad_data(self, normalized_residual_threshold: float = 3.0) -> str:
        """
        Flag suspicious measurements using normalized residuals from the latest estimation.

        Applies the largest-normalized-residual test: the measurement with the largest
        normalized residual is flagged and removed, the other residuals are updated, and
        this repeats until none reaches the threshold. The estimated state is not changed.

        Args:
            normalized_residual_threshold: Detection threshold in standard deviations.

        Returns:
            str: Count and IDs of flagged bad-data candidates.
        """
        estimate = self._get("dsse:estimate")
        if not self._get("residual_report") or not estimate:
            return "Error: Missing residual_report."
        if normalized_residual_threshold <= 0:
            return "Error: normalized_residual_threshold must be positive."
        from .network.feeder_study import identify_bad_data

        measurements = estimate["measurements"]
        flagged = [
            {"id": measurements[k]["id"], "bus": measurements[k]["bus"], "normalized_residual": round(size, 3)}
            for k, size in identify_bad_data(estimate["solution"], normalized_residual_threshold)
        ]
        report = {"threshold": normalized_residual_threshold, "flagged": flagged}
        message = f"Detected {len(flagged)} bad-data candidates among {len(measurements)} measurements at threshold {normalized_residual_threshold}"
        if flagged:
            message += f", e.g. {', '.join(r['id'] for r in flagged[:5])}"
        injected = {m["id"] for m in measurements if m.get("bad_data")}
        if injected:
            hits = len(injected & {r["id"] for r in flagged})
            report["injected"] = len(injected)
            report["injected_found"] = hits
            message += f". They include {hits} of the {len(injected)} injected errors and {len(flagged) - hits} good measurements"
        self._set("bad_data_report", report)
        return f"{message}. Use export_dsse_report for full details."

    @agent_tool
    def export_dsse_report(
        self,
        file_format: Literal["json", "csv", "txt"] = "json",
    ) -> str:
        """
        Export DSSE estimation results to a file.

        Writes the measurements, estimated voltages, error metrics, and bad-data records.
        The CSV holds the estimated voltages, or the measurements when no state was estimated.

        Args:
            file_format: Output format — `json`, `csv`, or `txt`.

        Returns:
            str: Path to the exported report file.
        """
        self.output_dir.mkdir(parents=True, exist_ok=True)
        path = self.output_dir / f"dsse_report.{file_format}"
        payload = {
            "measurement_set": self._get("measurement_set") or [],
            "estimated_state": self._get("estimated_state") or {},
            "state_error_report": self._get("state_error_report").__dict__ if self._get("state_error_report") else None,
            "bad_data_report": self._get("bad_data_report") or {},
            "bad_data_injection_record": self._get("bad_data_injection_record") or {},
        }
        if file_format == "json":
            path.write_text(json.dumps(payload, indent=2))
        elif file_format == "txt":
            path.write_text(json.dumps(payload, indent=2))
        elif file_format == "csv":
            with path.open("w", newline="") as fh:
                writer = csv.writer(fh)
                if payload["estimated_state"]:
                    writer.writerow(["bus", "estimated_voltage_pu"])
                    writer.writerows(sorted(payload["estimated_state"].items()))
                else:
                    writer.writerow(["id", "bus", "value_pu", "std_pu"])
                    writer.writerows([m["id"], m["bus"], m["value_pu"], m["std_pu"]] for m in payload["measurement_set"])
        else:
            return f"Error: Unsupported report format '{file_format}'."
        return f"DSSE report exported to '{path}'."

    @agent_tool
    def plot_estimated_voltage_map(self) -> str:
        """
        Plot estimated bus voltages as a compact profile chart.

        Returns:
            str: Path to the saved PNG voltage map.
        """
        estimated = self._get("estimated_state")
        if not estimated:
            return "Error: Missing estimated_state."
        self.output_dir.mkdir(parents=True, exist_ok=True)
        path = self.output_dir / "estimated_voltage_map.png"
        values = sorted(estimated.values(), reverse=True)
        plt.figure(figsize=(10, 4))
        plt.plot(range(1, len(values) + 1), values, linewidth=2)
        plt.ylabel("Estimated |V| (p.u.)")
        plt.xlabel("Buses, from highest to lowest voltage")
        plt.tight_layout()
        plt.savefig(path, dpi=200)
        plt.close()
        return f"Estimated voltage map saved to '{path}'."

    @agent_tool
    def plot_residuals(self) -> str:
        """
        Plot normalized measurement residuals as a bar chart.

        Returns:
            str: Path to the saved PNG residual plot.
        """
        residuals = self._get("residual_report")
        if not residuals:
            return "Error: Missing residual_report."
        self.output_dir.mkdir(parents=True, exist_ok=True)
        path = self.output_dir / "dsse_residuals.png"
        values = [float(r["normalized_residual"]) for r in residuals]
        threshold = (self._get("bad_data_report") or {}).get("threshold", 3.0)
        plt.figure(figsize=(10, 4))
        plt.bar(range(len(values)), values, width=1.0)
        plt.axhline(threshold, color="red", linestyle="--", linewidth=1, label=f"Threshold {threshold}")
        plt.legend()
        plt.ylabel("Normalized residual")
        plt.xlabel("Measurement index")
        plt.tight_layout()
        plt.savefig(path, dpi=200)
        plt.close()
        return f"Residual plot saved to '{path}'."
