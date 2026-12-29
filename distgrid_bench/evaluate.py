#!/usr/bin/env python3
from __future__ import annotations
"""
DistGrid-AgentBench evaluator.

Scores an agent's results.jsonl against the canonical ground-truth workflows
and writes a per-task CSV.

Usage:
    python3 -m distgrid_bench.evaluate --results results.jsonl --gt_path benchmark
"""

import re
import json
import math
import argparse
import logging
import unicodedata
from datetime import datetime
from pathlib import Path
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from distgrid_bench.tasks import load_benchmark_cases


logger = logging.getLogger("eval")

STATE_CHANGING_TOOLS = {
    "set_transformer_loading_limits",
    "set_cable_current_limits",
    "set_voltage_limits",
}


# =============================================================================
# Ground truth
# =============================================================================

def _benchmark_ground_truth_index(tasks_dir: Path) -> dict[int, dict]:
    cases = load_benchmark_cases(tasks_dir=tasks_dir)
    return {
        int(case.id): {
            "id": case.id,
            "task_family": case.task_family,
            "family_id": case.family_id,
            "query": case.query,
            "workflow": case.workflow,
        }
        for case in cases
    }


class GroundTruthResolver:
    def __init__(self, gt_path: Path):
        self._index: dict[int, dict] = self._load_index(gt_path)

    @staticmethod
    def _load_index(path: Path) -> dict[int, dict]:
        tasks_dir = path / "tasks" if (path / "tasks").is_dir() else path
        if (tasks_dir / "general" / "workflows.json").exists():
            return _benchmark_ground_truth_index(tasks_dir)
        flat = path / "evaluation_workflows.json"
        if flat.exists():
            items = json.loads(flat.read_text(encoding="utf-8"))
            return {int(item["id"]): item for item in items}
        return {}

    def resolve(self, query_id: int) -> Optional[dict]:
        return self._index.get(query_id)


# =============================================================================
# Workflow scoring
# =============================================================================

def normalize_query_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    normalized = normalized.replace("’", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", normalized).strip()


class WorkflowComparator:
    # The feeder values each update tool copies from the last solve.
    FEEDER_UPDATES = {
        "update_network_voltages": "voltages",
        "update_loads_curtailed_power": "curtailment",
        "update_bus_infeasible_currents": "infeasible currents",
        "update_ev_charger_placement": "EV placement",
    }
    # For each study: tools that change its inputs, tools that calculate, and (report tool, what it shows) -> value read.
    STUDY_TOOLS = {
        "feeder": (
            {
                "load_load", "load_solar", "load_ev_charger_data", "load_distribution_network",
                "create_and_initialize_model", "set_voltage_limits", "set_cable_current_limits",
                "set_transformer_loading_limits", "set_ev_charger_placement_targets", "build_constraints",
                "build_objective",
            },
            {"solve"},
            {
                ("check_voltage_violations", None): "voltages",
                ("get_bus_voltages", None): "voltages",
                ("check_ev_charger_voltage_impacts", None): "voltages",
                ("plot_network_data", "voltage"): "voltages",
                ("export_data_to_file", "voltages"): "voltages",
                ("plot_network_data", "curtailment"): "curtailment",
                ("list_top_buses", "curtailment"): "curtailment",
                ("plot_network_data", "infeasibility"): "infeasible currents",
                ("list_top_buses", "infeasibility"): "infeasible currents",
                ("plot_network_data", "ev_placement"): "EV placement",
                ("export_data_to_file", "ev_placement"): "EV placement",
                ("list_top_buses", "ev_served"): "EV placement",
                ("list_top_buses", "ev_unserved"): "EV placement",
                ("summarize_ev_charger_placement", None): "EV placement",
            },
        ),
        "inverter": (
            {
                "load_gfi_parameters", "set_gfi_mode", "set_gfi_disturbance", "set_gfi_parameter",
                "set_simulation_timespan",
            },
            {"run_gfi_simulation", "compare_gfi_solvers"},
            dict.fromkeys(
                [("check_gfi_stability", None), ("get_gfi_overshoot", None), ("get_gfi_settling_time", None),
                 ("plot_gfi_results", None)], "simulation"),
        ),
        "state estimation": (
            {
                "load_dsse_case", "run_truth_powerflow", "generate_measurements_from_truth", "load_measurement_file",
                "drop_measurements", "inject_bad_data",
            },
            {"run_dsse"},
            dict.fromkeys(
                [("compute_state_estimation_error", None), ("detect_bad_data", None),
                 ("plot_estimated_voltage_map", None), ("plot_residuals", None), ("export_dsse_report", None)],
                "estimate"),
        ),
        "combined T&D": (
            {
                "load_transmission_network", "prepare_distribution_for_coupling", "create_combined_td_model",
                "scale_combined_td_loads", "reset_combined_td_loads",
            },
            {"run_combined_td_powerflow", "run_combined_td_infeasibility"},
            dict.fromkeys(
                [("summarize_coupling_port", None), ("summarize_combined_td_results", None),
                 ("export_combined_td_results", None), ("list_combined_td_weak_locations", None),
                 ("list_combined_td_voltage_violations", None)], "solution"),
        ),
        "battery": (
            {
                "load_battery_specs", "load_load_profile", "load_solar_profile", "load_tariff_structure",
                "load_grid_prices", "configure_simulation",
            },
            {"run_simulation"},
            dict.fromkeys(
                [("calculate_savings", None), ("get_simulation_results", None), ("export_simulation_data", None),
                 ("calculate_electricity_bill", "with_bess"), ("generate_investment_report", None)], "simulation"),
        ),
        "PV": (
            {
                "load_pv_dataset", "filter_pv_systems", "load_pv_weather_data", "compute_poa_irradiance",
                "estimate_pv_parameters", "set_calculation_method", "initialize_pv_output_model",
            },
            {"calculate_pv_output"},
            {("summarize_pv_generation", None): "output"},
        ),
    }

    @staticmethod
    def _canonical_timestamp(value: Any) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        normalized = text.replace("T", " ")
        if normalized.endswith("Z"):
            normalized = normalized[:-1]
        formats = [
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d %I:%M:%S %p",
            "%Y-%m-%d %I:%M %p",
            "%Y-%m-%d",
            "%m/%d/%Y %H:%M:%S",
            "%m/%d/%Y %I:%M:%S %p",
            "%m/%d/%Y %I:%M %p",
            "%m/%d/%Y %H:%M",
            "%m/%d/%Y",
        ]
        for fmt in formats:
            try:
                return datetime.strptime(normalized, fmt).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        return normalized.lower()

    @staticmethod
    def _is_numeric(value: Any) -> bool:
        if isinstance(value, bool):
            return False
        try:
            float(value)
            return True
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _numeric_match(agent_value: Any, ref_value: Any, key: str) -> bool:
        av = float(agent_value)
        rv = float(ref_value)
        strict_keys = {
            "tolerance",
            "noise_std_pu",
            "magnitude_pu",
            "normalized_residual_threshold",
            "coverage",
            "target_fraction",
            "max_iter",
            "top_k",
            "bins",
        }
        if key in strict_keys:
            return math.isclose(av, rv, rel_tol=1e-6, abs_tol=1e-9)
        return math.isclose(av, rv, rel_tol=1e-4, abs_tol=5e-5)

    @staticmethod
    def _normalize_arg(arg):
        if isinstance(arg, (list, tuple)):
            return [WorkflowComparator._normalize_arg(x) for x in arg]
        if isinstance(arg, dict):
            return {k: WorkflowComparator._normalize_arg(v) for k, v in arg.items()}
        if isinstance(arg, bool):
            return str(arg).lower()
        if WorkflowComparator._is_numeric(arg):
            return float(arg)
        return str(arg).lower()

    @staticmethod
    def _canonical_step(step: Dict[str, Any]) -> Tuple[str, str]:
        args = WorkflowComparator._normalize_arg(step.get("arguments", {}))
        return step.get("name", ""), json.dumps(args, sort_keys=True, default=str)

    @staticmethod
    def _collapse_idempotent_ref_steps(ref_wf: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        idempotent_tools = {
            "load_distribution_network",
            "load_load",
            "load_solar",
            "load_battery_specs",
            "load_pv_dataset",
            "load_transmission_network",
            "prepare_distribution_for_coupling",
            "load_dsse_case",
            "load_gfi_parameters",
        }
        seen = set()
        collapsed = []
        for step in ref_wf:
            key = WorkflowComparator._canonical_step(step)
            if step.get("name") in idempotent_tools and key in seen:
                continue
            seen.add(key)
            collapsed.append(step)
        return collapsed

    @staticmethod
    def _query_requests_arg(query_text: str, key: str, value: Any = None) -> bool:
        query = str(query_text or "").lower()
        if key == "solver":
            return "solver" in query or (value is not None and str(value).lower() in query)
        if key == "tolerance":
            return "tolerance" in query or re.search(r"\btol(?:erance)?\b", query) is not None
        if key == "max_iter":
            return "iteration" in query or ("max" in query and "iter" in query)
        if key == "strict":
            return "strict" in query
        return True

    @staticmethod
    def _query_requests_top_k(query_text: str, value: Any = None) -> bool:
        query = str(query_text or "").lower()
        return "top" in query or re.search(r"\b\w+-bus placement summary", query) is not None

    @staticmethod
    def _query_states_number(query_text: str, value: Any) -> bool:
        """Whether the question gives this number, as written or as a percentage."""
        if not WorkflowComparator._is_numeric(value):
            return False
        numbers = [float(n) for n in re.findall(r"(?<![\w.])\d+(?:\.\d+)?", str(query_text or ""))]
        return any(math.isclose(n, float(value)) or math.isclose(n / 100, float(value)) for n in numbers)

    @staticmethod
    def _date_range_matches(aa: Dict, ra: Dict, tool_name: str) -> bool:
        """
        Whether the requested days are covered and the range does not end before it starts.

        One day may be written as ending on that day or at midnight of the next. The
        irradiance period only has to lie inside the days the reference covers.
        """
        def day(value):
            stamp = pd.to_datetime(value, errors="coerce")
            return None if pd.isna(stamp) else stamp.normalize()

        start, end = day(aa.get("start_date")), day(aa.get("end_date"))
        last = day(ra.get("end_date"))
        if start is None or end is None or end < start:
            return False
        if last is None:
            return True
        return end <= last + pd.Timedelta(days=1) and (tool_name == "compute_poa_irradiance" or end >= last)

    @staticmethod
    def _apply_line_multipliers(workflow: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Write line impedances as the values the simulation ends up with.

        set_gfi_parameter reads a line resistance or reactance above 1 as a multiplier of
        the present value, so 5 and five times the base value leave the same model.
        """
        base = {"R_line_pu": 0.02852, "X_line_pu": 0.0280846}
        present, resolved = dict(base), []
        for step in workflow:
            args = step.get("arguments", {}) or {}
            key = args.get("key")
            if step.get("name") == "load_gfi_parameters":
                present = dict(base)
            elif (
                step.get("name") == "set_gfi_parameter"
                and key in base
                and step.get("success") is not False
                and WorkflowComparator._is_numeric(args.get("value"))
            ):
                value = float(args["value"])
                present[key] = present[key] * value if value > 1.0 else value
                step = {**step, "arguments": {**args, "value": present[key]}}
            resolved.append(step)
        return resolved

    @staticmethod
    def _query_requests_sensitivity_variations(query_text: str) -> bool:
        query = str(query_text or "").lower()
        if "sensitivity" not in query:
            return False
        # Keep explicit grids strict, e.g. "-30, -15, 0, +15, +30 percent"
        # or "-17.5, 0, and +17.5 percent".
        sensitivity_clause = query[query.find("sensitivity"):]
        numbers = re.findall(r"[-+]?\d+(?:\.\d+)?", sensitivity_clause)
        signed_variations = re.findall(r"[-+]\s*\d+(?:\.\d+)?", sensitivity_clause)
        return "grid" in sensitivity_clause or len(signed_variations) >= 2 or len(numbers) >= 3

    @staticmethod
    def _query_allows_any_node_file_format(query_text: str) -> bool:
        query = str(query_text or "").lower()
        return (
            "machine-readable node list" in query
            and "json" not in query
            and "txt" not in query
            and "csv" not in query
        )

    @staticmethod
    def args_match(
        agent_args: Dict,
        ref_args: Dict,
        tool_name: str,
        ref_feeder=None,
        query_text: str = "",
    ) -> Tuple[bool, str]:
        aa = agent_args.copy()
        ra = ref_args.copy()

        # Cleanup None fields
        for k, v in ra.items():
            if k not in aa and v is None:
                aa[k] = None
        for k, v in list(aa.items()):
            if k not in ra and v is None:
                del aa[k]

        if tool_name == "load_solar":
            for k in ["feeder", "latitude", "longitude"]:
                aa.pop(k, None)
                ra.pop(k, None)

        if tool_name == "set_gfi_mode":
            gfi_defaults = {
                "K_droop_f": 20.0,
                "f_db": 0.0005,
                "K_droop_v": 20.0,
                "Vdb": 0.01,
            }
            for key, default in gfi_defaults.items():
                if key in ra and (key not in aa or aa.get(key) is None):
                    if WorkflowComparator._is_numeric(ra[key]) and math.isclose(
                        float(ra[key]), default, rel_tol=1e-9, abs_tol=1e-12
                    ):
                        aa[key] = default

        if tool_name == "compare_strategies":
            for key in ("strategies",):
                if key in aa and key in ra:
                    aa[key] = ",".join(
                        sorted(
                            part.strip().lower()
                            for part in str(aa.get(key, "")).split(",")
                            if part.strip()
                        )
                    )
                    ra[key] = ",".join(
                        sorted(
                            part.strip().lower()
                            for part in str(ra.get(key, "")).split(",")
                            if part.strip()
                        )
                    )

        ignored_keys = {
            "backend",
            "distribution_source_bus",
            "path_glm",
            "path_raw",
            "save_path",
            "verbose",
        }
        # Compared only when the question gives the number: a battery size or a row count
        # that only the reference mentions is not something an agent could know.
        for key in ("capacity_override_kwh", "efficiency_override", "limit", "power_override_kw"):
            if not WorkflowComparator._query_states_number(query_text, ra.get(key)):
                ignored_keys.add(key)
        if "alignment" not in str(query_text or "").lower():
            ignored_keys.add("check_time")
        if "verbosity" not in str(query_text or "").lower():
            ignored_keys.add("verbosity")
        if tool_name == "analyze_distribution" and "bins" in ra:
            if not WorkflowComparator._query_states_number(query_text, ra["bins"]):
                # "High-resolution" without a number: anything finer than the tool's 10 bins.
                if "high-resolution" in str(query_text or "").lower() and not (
                    WorkflowComparator._is_numeric(aa.get("bins")) and float(aa["bins"]) > 10
                ):
                    return False, f"Mismatch bins: {aa.get('bins')} is not finer than the default 10"
                ignored_keys.add("bins")
        if tool_name == "compare_with_feeder":
            if not WorkflowComparator._query_states_number(query_text, ra.get("substation_id")):
                ignored_keys |= {"dataset_name", "substation_id", "feeder_id"}
        if tool_name in {"load_pv_weather_data", "compute_poa_irradiance"} and "start_date" in ra:
            if not WorkflowComparator._date_range_matches(aa, ra, tool_name):
                return False, f"Mismatch dates: {aa.get('start_date')} to {aa.get('end_date')}"
            ignored_keys.add("end_date")
        if tool_name in {"solve", "run_combined_td_powerflow"}:
            for key in ("solver", "tolerance", "max_iter"):
                if key in ra and not WorkflowComparator._query_requests_arg(query_text, key, ra.get(key)):
                    ignored_keys.add(key)
        if tool_name == "audit_metadata_integrity":
            if "strict" in ra and not WorkflowComparator._query_requests_arg(query_text, "strict"):
                ignored_keys.add("strict")
        if tool_name == "summarize_ev_charger_placement":
            if "top_k" in ra and not WorkflowComparator._query_requests_top_k(query_text, ra.get("top_k")):
                ignored_keys.add("top_k")
        if tool_name == "export_data_to_file":
            export_type = str(ra.get("export_type") or aa.get("export_type") or "").lower()
            if export_type == "nodes" and WorkflowComparator._query_allows_any_node_file_format(query_text):
                ignored_keys.add("file_format")
        if tool_name == "run_sensitivity_analysis":
            if "variations_pct" in ra and not WorkflowComparator._query_requests_sensitivity_variations(query_text):
                ignored_keys.add("variations_pct")
        if tool_name == "load_load_profile":
            # The load-profile tool defaults to a full 24-hour day when the
            # argument is omitted/null, so treat that as equivalent to an
            # explicit 24-hour request without relaxing custom horizons.
            if (
                "hours_to_load" in ra
                and WorkflowComparator._is_numeric(ra.get("hours_to_load"))
                and math.isclose(float(ra.get("hours_to_load")), 24.0, rel_tol=1e-9, abs_tol=1e-12)
                and aa.get("hours_to_load") is None
            ):
                aa["hours_to_load"] = 24
        for k in ignored_keys:
            aa.pop(k, None)
            ra.pop(k, None)

        if "feeder" in aa and "feeder" in ra:
            af, rf = str(aa.get("feeder")), str(ra.get("feeder"))
            # 'active' means "use whatever load_distribution_network loaded" — equivalent to any named feeder
            load_dist = tool_name == "prepare_distribution_for_coupling"
            if af != rf and not (load_dist and af == "active"):
                return False, "Feeder mismatch"

        for k in ra:
            if k not in aa:
                return False, f"Missing key {k}"

        csv_set_keys = {"chemistries", "strategies"}
        for k, rv in ra.items():
            av = aa.get(k)
            if k == "feeder" and tool_name == "prepare_distribution_for_coupling" and str(av) == "active":
                continue
            if k == "timestamp":
                if WorkflowComparator._canonical_timestamp(av) != WorkflowComparator._canonical_timestamp(rv):
                    return False, f"Mismatch {k}: {av} != {rv}"
                continue
            if k in csv_set_keys:
                av_set = {p.strip().lower() for p in str(av or "").split(",") if p.strip()}
                rv_set = {p.strip().lower() for p in str(rv or "").split(",") if p.strip()}
                if av_set != rv_set:
                    return False, f"Mismatch {k}: {av} != {rv}"
                continue
            if WorkflowComparator._is_numeric(av) and WorkflowComparator._is_numeric(rv):
                if not WorkflowComparator._numeric_match(av, rv, k):
                    return False, f"Mismatch {k}: {av} != {rv}"
                continue
            if isinstance(av, (list, tuple)) and isinstance(rv, (list, tuple)):
                # Bus numbers and column names: the order they are listed in means nothing
                if sorted(map(str, WorkflowComparator._normalize_arg(av))) != sorted(
                    map(str, WorkflowComparator._normalize_arg(rv))
                ):
                    return False, f"Mismatch {k}: {av} != {rv}"
                continue
            if WorkflowComparator._normalize_arg(av) != WorkflowComparator._normalize_arg(rv):
                if WorkflowComparator._same_number_list(av, rv):
                    continue
                return False, f"Mismatch {k}: {av} != {rv}"
        return True, ""

    @staticmethod
    def _same_number_list(av: Any, rv: Any) -> bool:
        """'-15,0,+15' and '-15, 0, 15' are the same numbers in the same order."""
        if not (isinstance(av, str) and isinstance(rv, str)):
            return False
        a, r = ([part.strip() for part in text.split(",")] for text in (av, rv))
        return len(a) == len(r) and all(WorkflowComparator._is_numeric(x) for x in a + r) and all(
            math.isclose(float(x), float(y), abs_tol=1e-9) for x, y in zip(a, r)
        )

    @staticmethod
    def _matches_export_nodes_equivalent(
        agent_step: Dict[str, Any], ref_step: Dict[str, Any], ref_wf: List[Dict[str, Any]]
    ) -> bool:
        """
        Whether a full node export may stand in for a filtered one.

        Only for the second of two exports of the same filtered nodes, where the question
        does not say if the second file is filtered too. Elsewhere the filter was asked for.
        """
        if ref_step.get("name") != "export_nodes_by_voltage_condition":
            return False
        def nodes(step):
            args = step.get("arguments", {}) or {}
            return args.get("voltage"), args.get("condition")
        same = [s for s in ref_wf if s.get("name") == ref_step["name"] and nodes(s) == nodes(ref_step)]
        if len(same) < 2 or ref_step is same[0]:
            return False
        if agent_step.get("name") != "export_data_to_file":
            return False
        agent_args = agent_step.get("arguments", {}) or {}
        ref_args = ref_step.get("arguments", {}) or {}
        if str(agent_args.get("export_type", "")).lower() != "nodes":
            return False
        agent_format = str(agent_args.get("file_format", "")).lower()
        ref_format = str(ref_args.get("file_format", "")).lower()
        return bool(agent_format and agent_format == ref_format)

    @staticmethod
    def _tools_equivalent(
        agent_step: Dict[str, Any], ref_step: Dict[str, Any], ref_wf: List[Dict[str, Any]]
    ) -> bool:
        return WorkflowComparator._matches_export_nodes_equivalent(agent_step, ref_step, ref_wf)

    @staticmethod
    def _network_loaded_implicitly(agent_wf: List[Dict[str, Any]], ref_step: Dict[str, Any]) -> bool:
        if ref_step.get("name") != "load_distribution_network":
            return False
        ref_feeder = str((ref_step.get("arguments", {}) or {}).get("feeder", "")).lower()
        if not ref_feeder:
            return False
        network_dependent_tools = {
            "calculate_total_power",
            "check_voltage_violations",
            "export_nodes_by_voltage_condition",
            "get_bus_voltages",
            "plot_network_data",
        }
        feeder_seen = any(
            str((step.get("arguments", {}) or {}).get("feeder", "")).lower() == ref_feeder
            for step in agent_wf
            if step.get("name") in {"load_load", "load_solar"}
        )
        dependent_success = any(
            step.get("name") in network_dependent_tools and step.get("success") is not False
            for step in agent_wf
        )
        return feeder_seen and dependent_success

    @staticmethod
    def _ev_constraints_use_queued_targets(
        agent_wf: List[Dict[str, Any]], agent_step: Dict[str, Any], ref_step: Dict[str, Any]
    ) -> bool:
        if agent_step.get("name") != "build_constraints" or ref_step.get("name") != "build_constraints":
            return False
        agent_args = agent_step.get("arguments", {}) or {}
        ref_args = ref_step.get("arguments", {}) or {}
        if str(agent_args.get("analysis_type", "")) not in {"ev_placement_l1", "ev_placement_l2"}:
            return False
        if agent_args.get("max_chargers") is not None or agent_args.get("min_total_kw") is not None:
            return False
        queued_targets = [
            step for step in agent_wf
            if step.get("name") == "set_ev_charger_placement_targets"
            and step.get("success") is not False
        ]
        if not queued_targets:
            return False
        queued_args = queued_targets[-1].get("arguments", {}) or {}
        for key in ("max_chargers", "min_total_kw"):
            if key in ref_args:
                if key not in queued_args:
                    return False
                if WorkflowComparator._is_numeric(queued_args.get(key)) and WorkflowComparator._is_numeric(ref_args.get(key)):
                    if not WorkflowComparator._numeric_match(queued_args.get(key), ref_args.get(key), key):
                        return False
                    continue
                if WorkflowComparator._normalize_arg(queued_args.get(key)) != WorkflowComparator._normalize_arg(ref_args.get(key)):
                    return False
        return True

    @staticmethod
    def _ev_targets_given_to_constraints(agent_wf: List[Dict[str, Any]], ref_step: Dict[str, Any]) -> bool:
        """build_constraints takes the EV targets itself and only looks for queued ones when they are left out."""
        if ref_step.get("name") != "set_ev_charger_placement_targets":
            return False
        built = [
            step.get("arguments", {}) or {} for step in agent_wf
            if step.get("name") == "build_constraints" and step.get("success") is not False
        ]
        if not built or built[-1].get("analysis_type") not in {"ev_placement_l1", "ev_placement_l2"}:
            return False
        targets = {k: v for k, v in (ref_step.get("arguments", {}) or {}).items() if v is not None}
        return bool(targets) and all(
            WorkflowComparator._is_numeric(built[-1].get(k)) and WorkflowComparator._numeric_match(built[-1][k], v, k)
            for k, v in targets.items()
        )

    @staticmethod
    def _empty_feeder_reason(agent_wf: List[Dict], ref_wf: List[Dict]) -> str:
        """
        Why the run's final result came from a feeder with no load on it, or "".

        load_distribution_network copies the loaded data into the feeder once, and
        create_and_initialize_model copies the feeder into the optimization model once.
        load_load after either step therefore never reaches the solver, yet the solver
        still reports success. Only judged when the reference loads the data first.
        """
        ref_names = [step["name"] for step in ref_wf]
        if "load_load" not in ref_names:
            return ""
        has_load = False
        feeder_has_load = model_has_load = None
        final: dict[str, bool | None] = {}
        for step in agent_wf:
            if step.get("success") is False:
                continue
            name = step["name"]
            if name == "load_load":
                has_load = True
            elif name == "load_distribution_network":
                feeder_has_load = has_load
            elif name == "create_and_initialize_model":
                model_has_load = feeder_has_load
            elif name == "solve":
                final["solve"] = model_has_load if model_has_load is not None else feeder_has_load
            elif name == "calculate_total_power":
                if (step.get("arguments") or {}).get("power_type") == "load":
                    final["calculate_total_power"] = feeder_has_load
        empty = [name for name, loaded in final.items() if loaded is False and name in ref_names]
        if not empty:
            return ""
        return f"Empty feeder: {', '.join(empty)} ran on a feeder loaded before load_load"

    @staticmethod
    def _old_result_reason(agent_wf: List[Dict]) -> str:
        """
        Why the run reported, plotted or saved an old solution, or "".

        solve() keeps its result apart from the feeder. Voltages, curtailment, infeasible currents and the EV placement
        stay as they were until their update tool is called, and every report reads the feeder. In all studies, a report
        is also out of date when a setting or input changed after the last calculation. A report made again later, from
        the new result, replaces the old one, so only the last call of each report is judged.
        """
        old_values: set[str] = set()
        calculated: set[str] = set()
        changed: dict[str, str] = {}
        problems: dict[tuple, str] = {}
        for step in agent_wf:
            if step.get("success") is False:
                continue
            name, args = step["name"], step.get("arguments") or {}
            kind = args.get("plot_type") or args.get("export_type") or args.get("metric") or args.get("profile_type")
            for study, (inputs, calculations, _) in WorkflowComparator.STUDY_TOOLS.items():
                if name in inputs and study in calculated:
                    changed[study] = name
                if name in calculations:
                    calculated.add(study)
                    changed.pop(study, None)
            if name == "solve":
                old_values = set(WorkflowComparator.FEEDER_UPDATES.values())
            elif name == "load_distribution_network":
                old_values = set()
            old_values.discard(WorkflowComparator.FEEDER_UPDATES.get(name, ""))
            for study, (_, _, reports) in WorkflowComparator.STUDY_TOOLS.items():
                shown = reports.get((name, kind)) or reports.get((name, None))
                if not shown:
                    continue
                if shown in old_values:
                    problems[(name, kind)] = f"{name} showed the {shown} from before the last solve"
                elif study in changed:
                    problems[(name, kind)] = f"{name} ran after {changed[study]} without a new calculation"
                else:
                    problems.pop((name, kind), None)
        return f"Old solution: {'; '.join(problems.values())}" if problems else ""

    @staticmethod
    def analyze(agent_wf: List[Dict], ref_wf: List[Dict], query_text: str = "") -> Tuple[bool, str, float]:
        """
        Returns (success, reason, precision) where:
          - success (P@1): True if ALL ground-truth tools are present and
            matched in the agent workflow, the final result did not come from
            a feeder without its load, and no report shows an old solution.
            Extra agent tools are allowed.
          - precision: 1.0 only if every successful agent tool call is matched
            to a required ground-truth step. Any extra call makes precision 0.0.
        """
        ref_wf = WorkflowComparator._apply_line_multipliers(ref_wf)
        agent_wf = WorkflowComparator._apply_line_multipliers(agent_wf)
        # Deduplicate state changing
        ref_wf = WorkflowComparator._collapse_idempotent_ref_steps(ref_wf)
        dedup = []
        last_idxs = {s['name']: i for i, s in enumerate(
            agent_wf) if s['name'] in STATE_CHANGING_TOOLS}
        for i, s in enumerate(agent_wf):
            if s['name'] not in STATE_CHANGING_TOOLS or last_idxs[s['name']] == i:
                dedup.append(s)
        agent_wf = dedup

        if not ref_wf:
            return True, "", 0.0 if agent_wf else 1.0

        ref_feeder = next((s["arguments"].get("feeder")
                          for s in ref_wf if s["name"] == "load_distribution_network"), None)

        # --- Match every GT tool against the agent workflow ---
        agent_matched = set()
        failure_reasons: list[str] = []
        for ref_step in ref_wf:
            ref_name = ref_step["name"]
            found = False
            mismatch_reasons: list[str] = []
            for idx, agent_step in enumerate(agent_wf):
                if idx in agent_matched:
                    continue
                equivalent_match = WorkflowComparator._tools_equivalent(agent_step, ref_step, ref_wf)
                if agent_step["name"] == ref_name or equivalent_match:
                    valid, msg = WorkflowComparator.args_match(
                        agent_step.get("arguments", {}),
                        ref_step.get("arguments", {}),
                        agent_step["name"] if equivalent_match else ref_name,
                        ref_feeder,
                        query_text,
                    )
                    if equivalent_match:
                        valid = True
                    if not valid and WorkflowComparator._ev_constraints_use_queued_targets(agent_wf, agent_step, ref_step):
                        valid = True
                    if valid:
                        if agent_step.get("success") is False:
                            # keep looking — a later retry of the same tool may have succeeded
                            continue
                        agent_matched.add(idx)
                        found = True
                        break
                    if msg and msg not in mismatch_reasons:
                        mismatch_reasons.append(msg)
            if not found:
                if WorkflowComparator._network_loaded_implicitly(agent_wf, ref_step):
                    found = True
                elif WorkflowComparator._ev_targets_given_to_constraints(agent_wf, ref_step):
                    found = True
            if not found and ref_step.get("name") == "set_gfi_mode":
                ref_args = ref_step.get("arguments", {}) or {}
                mode = str(ref_args.get("mode", "")).lower()
                non_mode_vals = [v for k, v in ref_args.items() if k != "mode"]
                if mode in {"pq", "base_pq"} and all(v in (None, "") for v in non_mode_vals):
                    found = True
            if not found and ref_step.get("optional"):
                # The question can be read with or without this step: neither missing nor extra
                continue
            if not found:
                # P@1 fails: a required GT tool is missing
                if mismatch_reasons:
                    reason = f"Missing/mismatched tool {ref_name}: {'; '.join(mismatch_reasons)}"
                else:
                    reason = f"Missing tool {ref_name}"
                failure_reasons.append(reason)

        empty_feeder = WorkflowComparator._empty_feeder_reason(agent_wf, ref_wf)
        if empty_feeder:
            failure_reasons.append(empty_feeder)
        old_result = WorkflowComparator._old_result_reason(agent_wf)
        if old_result:
            failure_reasons.append(old_result)

        # --- P@1 passes: all GT tools are covered, on a feeder that carries its load ---
        if failure_reasons:
            return False, " | ".join(failure_reasons), 0.0

        # Precision is strict workflow cleanliness: P@1 can tolerate extra
        # calls, but Pr. is 1 only when there are no extra successful calls.
        has_extras = any(idx not in agent_matched for idx, _ in enumerate(agent_wf))
        precision = 0.0 if has_extras else 1.0

        return True, "", precision


def _workflow_from_tool_traces(tool_traces: list[dict]) -> list[dict]:
    return [
        {"name": t.get("name"), "arguments": t.get("args", {}), "success": bool(t.get("success", True))}
        for t in tool_traces
        if not t.get("blocked")
    ]


class Evaluator:
    def __init__(self, results_path: Path, gt_path: Path, allow_query_text_mismatch: bool = False):
        self.results_path = results_path
        self.gt = GroundTruthResolver(gt_path)
        self.allow_query_text_mismatch = allow_query_text_mismatch

    def evaluate(self) -> pd.DataFrame:
        rows = []
        for line in self.results_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError as e:
                logger.warning(f"Skipping malformed line: {e}")
                continue

            query_id = int(data["query_id"])
            ref = self.gt.resolve(query_id)
            if ref is None:
                logger.warning(f"No ground truth for query_id={query_id}")
                continue

            agent_wf = _workflow_from_tool_traces(data.get("tool_traces", []))
            gt_wf = ref.get("workflow", [])
            ref_query = normalize_query_text(str(ref.get("query", "")))
            run_query = normalize_query_text(str(data.get("query", "")))

            if (not self.allow_query_text_mismatch and ref_query and run_query
                    and ref_query != run_query):
                success, reason, precision = False, "Query text mismatch with ground truth", 0.0
            elif data.get("error") or not data.get("success", True):
                success, reason, precision = False, str(data.get("error") or "Run failed"), 0.0
            else:
                success, reason, precision = WorkflowComparator.analyze(agent_wf, gt_wf, ref_query)

            agent_tools = [s.get("name") for s in agent_wf]
            gt_tools = [s.get("name") for s in gt_wf]
            agent_counts = Counter(agent_tools)
            gt_counts = Counter(gt_tools)
            required_counts = Counter(s.get("name") for s in gt_wf if not s.get("optional"))

            rows.append({
                "query_id": f"{query_id:03d}",
                "task_family": ref.get("task_family", ""),
                "query": ref_query,
                "success": 1 if success else 0,
                "precision": precision,
                "failure_reason": reason,
                "tool_calls": len(agent_wf),
                "missing_tools": json.dumps(sorted(t for t, c in required_counts.items() if agent_counts[t] < c)),
                "extra_tools": json.dumps(sorted(t for t, c in agent_counts.items() if gt_counts[t] < c)),
                "final_answer": str(data.get("final_answer") or ""),
                "model": str(data.get("model") or ""),
            })

        return pd.DataFrame(rows)


# =============================================================================
# CLI
# =============================================================================

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate agent results against DistGrid-AgentBench ground truth.")
    parser.add_argument("--results", default="results.jsonl", help="Path to agent results.jsonl")
    parser.add_argument("--gt_path", default="benchmark", help="Path to benchmark root (contains tasks/)")
    parser.add_argument("--output", default="evaluation", help="Output directory for results CSV")
    parser.add_argument("--allow-query-text-mismatch", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="[%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler()] if args.verbose else [logging.NullHandler()],
    )

    results_path = Path(args.results)
    if not results_path.exists():
        print(f"Error: results file not found: {results_path}")
        return 1

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    evaluator = Evaluator(results_path, Path(args.gt_path), args.allow_query_text_mismatch)
    df = evaluator.evaluate()

    if df.empty:
        print("No results found.")
        return 1

    df["success"] = pd.to_numeric(df["success"], errors="coerce").fillna(0)
    df["precision"] = pd.to_numeric(df["precision"], errors="coerce").fillna(0)

    csv_path = out_dir / "per_task_results.csv"
    df.to_csv(csv_path, index=False)

    # Summary
    n = len(df)
    p_at_1 = df["success"].mean() * 100
    precision = df["precision"].mean() * 100
    print(f"\nResults: {n} tasks | P@1={p_at_1:.1f}% | Precision={precision:.1f}%")

    if "task_family" in df.columns:
        print("\nBy family:")
        for family, group in df.groupby("task_family"):
            print(f"  {family:<15} P@1={group['success'].mean()*100:.1f}%  ({int(group['success'].sum())}/{len(group)})")

    failed = df[df["success"] == 0]
    if not failed.empty:
        print(f"\nFailed ({len(failed)}):")
        for _, row in failed.sort_values("query_id").iterrows():
            print(f"  {row['query_id']}: {row['failure_reason']}")

    print(f"\nDetailed results saved to {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
