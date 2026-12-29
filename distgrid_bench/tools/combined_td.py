from __future__ import annotations

import cmath
import csv
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from distgrid_bench.tools.decorators import agent_tool

from distgrid_bench.tools import tool_config as config
from distgrid_bench.tools.shared_registry import SharedRegistry


@dataclass
class TransmissionBus:
    bus_id: int
    name: str
    base_kv: float
    voltage_pu: float
    angle_deg: float = 0.0
    p_load_mw: float = 0.0
    q_load_mvar: float = 0.0
    g_shunt_mw: float = 0.0
    b_shunt_mvar: float = 0.0


@dataclass
class TransmissionBranch:
    from_bus: int
    to_bus: int
    r_pu: float = 0.0
    x_pu: float = 0.0
    b_pu: float = 0.0
    tap: float = 1.0
    shift_deg: float = 0.0


@dataclass
class TransmissionGenerator:
    bus_id: int
    p_mw: float
    voltage_setpoint_pu: float
    q_min_mvar: float
    q_max_mvar: float
    is_slack: bool = False


@dataclass
class TransmissionNetwork:
    source_path: str
    buses: Dict[int, TransmissionBus]
    branches: list[TransmissionBranch] = field(default_factory=list)
    generators: list[TransmissionGenerator] = field(default_factory=list)

    @property
    def total_load_mw(self) -> float:
        return sum(bus.p_load_mw for bus in self.buses.values())

    @property
    def total_load_mvar(self) -> float:
        return sum(bus.q_load_mvar for bus in self.buses.values())


@dataclass
class DistributionBus:
    name: str
    nominal_voltage_v: float
    phase_voltage_pu: Dict[str, float] = field(default_factory=dict)

    @property
    def voltage_pu(self) -> float:
        """Lowest phase voltage."""
        return min(self.phase_voltage_pu.values())


@dataclass
class DistributionNetwork:
    """A loaded feeder and the demand it is studied with. The loaded feeder itself is not changed."""

    source_path: str
    buses: Dict[str, DistributionBus]
    source_bus: str
    model: Any
    demand: Any
    load_multiplier: float = 1.0

    @property
    def total_load_kw(self) -> float:
        return float(self.demand.p_w.sum()) * self.load_multiplier / 1000.0

    @property
    def total_load_kvar(self) -> float:
        return float(self.demand.q_var.sum()) * self.load_multiplier / 1000.0

    @property
    def net_p_w(self) -> Any:
        return self.demand.p_w * self.load_multiplier - self.demand.solar_w


@dataclass
class CouplingPort:
    transmission_bus_id: int
    distribution_source_bus: str
    transmission_voltage_pu: float = 1.0
    distribution_voltage_pu: float = 1.0
    p_exchange_mw: float = 0.0
    q_exchange_mvar: float = 0.0


@dataclass
class CombinedTDResult:
    solved: bool
    solver_requested: str
    method: str
    tolerance: float
    max_iter: int
    analysis_basis: str
    message: str
    total_transmission_load_mw: float
    total_distribution_load_mw: float
    coupling_port: CouplingPort
    transmission_voltage_pu: Dict[int, float]
    distribution_voltage_pu: Dict[str, float]
    weak_locations: list[dict] = field(default_factory=list)
    generators_at_reactive_limit: list[int] = field(default_factory=list)
    infeasibility: Optional[dict] = None


@dataclass
class CombinedTDNetwork:
    transmission: TransmissionNetwork
    distribution: DistributionNetwork
    coupling_port: CouplingPort
    voltage_limits: dict = field(
        default_factory=lambda: {
            "transmission_vmin_pu": 0.95,
            "transmission_vmax_pu": 1.05,
            "distribution_vmin_pu": 0.95,
            "distribution_vmax_pu": 1.05,
        }
    )
    original_transmission_loads: Dict[int, tuple[float, float]] = field(default_factory=dict)
    solved: bool = False
    result: Optional[CombinedTDResult] = None

    def __post_init__(self) -> None:
        if not self.original_transmission_loads:
            self.original_transmission_loads = {
                bus_id: (bus.p_load_mw, bus.q_load_mvar)
                for bus_id, bus in self.transmission.buses.items()
            }


def _resolve_path(path_value: str | Path) -> Path:
    path = Path(str(path_value).replace("//", "/")).expanduser()
    if not path.is_absolute():
        path = config.BASE_DIR / path
    return path


def _split_csv_line(line: str) -> list[str]:
    reader = csv.reader([line], skipinitialspace=True)
    return [part.strip().strip("'\"") for part in next(reader)]


def _parse_float(value: object, default: float = 0.0) -> float:
    try:
        text = str(value).strip().rstrip(";")
        return float(text)
    except (TypeError, ValueError):
        return default


def _embedded_ieee14() -> TransmissionNetwork:
    """The IEEE 14-bus test system on 100 MVA, with its published power-flow solution."""
    loads = {
        2: (21.7, 12.7),
        3: (94.2, 19.0),
        4: (47.8, -3.9),
        5: (7.6, 1.6),
        6: (11.2, 7.5),
        9: (29.5, 16.6),
        10: (9.0, 5.8),
        11: (3.5, 1.8),
        12: (6.1, 1.6),
        13: (13.5, 5.8),
        14: (14.9, 5.0),
    }
    solution = {
        1: (1.060, 0.00),
        2: (1.045, -4.98),
        3: (1.010, -12.72),
        4: (1.019, -10.33),
        5: (1.020, -8.78),
        6: (1.070, -14.22),
        7: (1.062, -13.37),
        8: (1.090, -13.36),
        9: (1.056, -14.94),
        10: (1.051, -15.10),
        11: (1.057, -14.79),
        12: (1.055, -15.07),
        13: (1.050, -15.16),
        14: (1.036, -16.04),
    }
    buses = {
        bus_id: TransmissionBus(
            bus_id=bus_id,
            name=f"IEEE14_BUS_{bus_id}",
            base_kv=69.0,
            voltage_pu=voltage,
            angle_deg=angle,
            p_load_mw=loads.get(bus_id, (0.0, 0.0))[0],
            q_load_mvar=loads.get(bus_id, (0.0, 0.0))[1],
            b_shunt_mvar=19.0 if bus_id == 9 else 0.0,
        )
        for bus_id, (voltage, angle) in solution.items()
    }
    branches = [
        TransmissionBranch(1, 2, 0.01938, 0.05917, 0.0528),
        TransmissionBranch(1, 5, 0.05403, 0.22304, 0.0492),
        TransmissionBranch(2, 3, 0.04699, 0.19797, 0.0438),
        TransmissionBranch(2, 4, 0.05811, 0.17632, 0.0340),
        TransmissionBranch(2, 5, 0.05695, 0.17388, 0.0346),
        TransmissionBranch(3, 4, 0.06701, 0.17103, 0.0128),
        TransmissionBranch(4, 5, 0.01335, 0.04211),
        TransmissionBranch(4, 7, 0.0, 0.20912, tap=0.978),
        TransmissionBranch(4, 9, 0.0, 0.55618, tap=0.969),
        TransmissionBranch(5, 6, 0.0, 0.25202, tap=0.932),
        TransmissionBranch(6, 11, 0.09498, 0.19890),
        TransmissionBranch(6, 12, 0.12291, 0.25581),
        TransmissionBranch(6, 13, 0.06615, 0.13027),
        TransmissionBranch(7, 8, 0.0, 0.17615),
        TransmissionBranch(7, 9, 0.0, 0.11001),
        TransmissionBranch(9, 10, 0.03181, 0.08450),
        TransmissionBranch(9, 14, 0.12711, 0.27038),
        TransmissionBranch(10, 11, 0.08205, 0.19207),
        TransmissionBranch(12, 13, 0.22092, 0.19988),
        TransmissionBranch(13, 14, 0.17093, 0.34802),
    ]
    generators = [
        TransmissionGenerator(1, 232.4, 1.060, -math.inf, math.inf, is_slack=True),
        TransmissionGenerator(2, 40.0, 1.045, -40.0, 50.0),
        TransmissionGenerator(3, 0.0, 1.010, 0.0, 40.0),
        TransmissionGenerator(6, 0.0, 1.070, -6.0, 24.0),
        TransmissionGenerator(8, 0.0, 1.090, -6.0, 24.0),
    ]
    return TransmissionNetwork("built-in IEEE 14-bus data", buses, branches, generators)


def _parse_custom_raw(path: Path, text: str) -> Optional[TransmissionNetwork]:
    current = None
    buses: Dict[int, TransmissionBus] = {}
    branches: list[TransmissionBranch] = []
    loads: Dict[int, tuple[float, float]] = {}

    for raw_line in text.splitlines():
        line = raw_line.split("/", 1)[0].strip()
        if not line:
            continue
        marker = line.upper()
        if marker == "BEGIN BUS":
            current = "bus"
            continue
        if marker == "BEGIN LOAD":
            current = "load"
            continue
        if marker == "BEGIN BRANCH":
            current = "branch"
            continue
        if marker.startswith("END "):
            current = None
            continue
        if current is None:
            continue

        parts = _split_csv_line(line)
        if current == "bus" and len(parts) >= 5:
            bus_id = int(parts[0])
            buses[bus_id] = TransmissionBus(
                bus_id=bus_id,
                name=parts[1],
                voltage_pu=_parse_float(parts[2], 1.0),
                angle_deg=_parse_float(parts[3]),
                base_kv=_parse_float(parts[4], 69.0),
            )
        elif current == "load" and len(parts) >= 3:
            loads[int(parts[0])] = (_parse_float(parts[1]), _parse_float(parts[2]))
        elif current == "branch" and len(parts) >= 4:
            branches.append(
                TransmissionBranch(
                    from_bus=int(parts[0]),
                    to_bus=int(parts[1]),
                    r_pu=_parse_float(parts[2]),
                    x_pu=_parse_float(parts[3]),
                )
            )

    if not buses:
        return None
    for bus_id, (p_load, q_load) in loads.items():
        if bus_id in buses:
            buses[bus_id].p_load_mw = p_load
            buses[bus_id].q_load_mvar = q_load
    return TransmissionNetwork(source_path=str(path), buses=buses, branches=branches)


def _parse_psse_raw(path: Path, text: str) -> Optional[TransmissionNetwork]:
    """Read the bus, load, fixed shunt, generator, branch and two-winding transformer sections."""
    buses: Dict[int, TransmissionBus] = {}
    branches: list[TransmissionBranch] = []
    generators: list[TransmissionGenerator] = []
    slack_buses: set[int] = set()
    section = "BUS"
    transformer: list[list[str]] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        upper = line.upper()
        if "END OF " in upper:
            section = upper.split("BEGIN ")[1].split(" DATA")[0].strip() if "BEGIN " in upper else ""
            continue
        if not line or line.startswith("@"):
            continue
        parts = _split_csv_line(line)
        if section == "TRANSFORMER":
            transformer.append(parts)
            if int(transformer[0][2]) != 0:
                raise ValueError("Three-winding transformers in RAW files are not supported.")
            if len(transformer) == 4:
                head, impedance, winding, other = transformer
                if head[4:6] != ["1", "1"]:
                    raise ValueError("RAW transformers must give turns ratios and impedances in system p.u. (CW=CZ=1).")
                if int(head[11]):
                    ratio = _parse_float(winding[0], 1.0) / _parse_float(other[0], 1.0)
                    branches.append(TransmissionBranch(
                        int(head[0]), int(head[1]), _parse_float(impedance[0]), _parse_float(impedance[1]),
                        tap=ratio, shift_deg=_parse_float(winding[2])))
                transformer = []
            continue
        if not parts[0].lstrip("-").isdigit():
            continue
        bus_id = int(parts[0])
        if section == "BUS" and len(parts) >= 9:
            buses[bus_id] = TransmissionBus(
                bus_id=bus_id,
                name=parts[1] or f"BUS_{bus_id}",
                base_kv=_parse_float(parts[2], 69.0),
                voltage_pu=_parse_float(parts[7], 1.0),
                angle_deg=_parse_float(parts[8]),
            )
            if parts[3] == "3":
                slack_buses.add(bus_id)
        elif bus_id not in buses:
            continue
        elif section == "LOAD" and len(parts) >= 7 and int(parts[2]):
            buses[bus_id].p_load_mw += _parse_float(parts[5])
            buses[bus_id].q_load_mvar += _parse_float(parts[6])
        elif section == "FIXED SHUNT" and len(parts) >= 5 and int(parts[2]):
            buses[bus_id].g_shunt_mw += _parse_float(parts[3])
            buses[bus_id].b_shunt_mvar += _parse_float(parts[4])
        elif section == "GENERATOR" and len(parts) >= 15 and int(parts[14]):
            if any(g.bus_id == bus_id for g in generators):
                raise ValueError(f"RAW bus {bus_id} has more than one generator, which is not supported.")
            generators.append(TransmissionGenerator(
                bus_id=bus_id,
                p_mw=_parse_float(parts[2]),
                voltage_setpoint_pu=_parse_float(parts[6], 1.0),
                q_min_mvar=_parse_float(parts[5]),
                q_max_mvar=_parse_float(parts[4]),
                is_slack=bus_id in slack_buses,
            ))
        elif section == "BRANCH" and len(parts) >= 14 and int(parts[13]):
            branches.append(TransmissionBranch(
                from_bus=bus_id,
                to_bus=abs(int(parts[1])),
                r_pu=_parse_float(parts[3]),
                x_pu=_parse_float(parts[4]),
                b_pu=_parse_float(parts[5]),
            ))

    if not buses:
        return None
    return TransmissionNetwork(str(path), buses, branches, generators)


def parse_transmission_raw(path: Path) -> TransmissionNetwork:
    if not path.exists():
        if path == config.COMBINED_TD_DEFAULT_RAW:
            return _embedded_ieee14()
        raise FileNotFoundError(f"RAW file not found: {path}")

    text = path.read_text(encoding="utf-8", errors="ignore")
    parsed = _parse_custom_raw(path, text) or _parse_psse_raw(path, text)
    if parsed is None:
        raise ValueError(f"Could not parse transmission RAW file: {path}")
    return parsed


def distribution_from_dx_model(model: Any, source_path: str, demand: Any) -> DistributionNetwork:
    buses: Dict[str, DistributionBus] = {}
    for bus in model.buses:
        name = str(bus.NodeName or "").strip()
        if not name or name.lower() == "gnd" or bus.IsVirtual:
            continue
        entry = buses.setdefault(name, DistributionBus(name, float(bus.V_Nominal)))
        entry.phase_voltage_pu[str(bus.NodePhase)] = math.hypot(bus.Vr, bus.Vi) / bus.V_Nominal
    if not buses or not model.slack:
        raise ValueError("Active distribution model has no usable buses or no source.")
    return DistributionNetwork(source_path, buses, model.slack[0].bus.NodeName, model, demand)


def _violation_severity(voltage_pu: float, vmin: float, vmax: float) -> float:
    if voltage_pu < vmin:
        return vmin - voltage_pu
    if voltage_pu > vmax:
        return voltage_pu - vmax
    return 0.0


def _worst_phase(bus: DistributionBus, vmin: float, vmax: float) -> tuple[float, float]:
    """Voltage and limit violation of the phase that violates the limits most, else of the lowest phase."""
    voltage = max(
        bus.phase_voltage_pu.values(),
        key=lambda v: (_violation_severity(v, vmin, vmax), -v),
    )
    return voltage, _violation_severity(voltage, vmin, vmax)


UNSOLVED = "not solved for the current loads; voltages and exchange below are earlier or starting values"


class CombinedTDTools:
    def __init__(self, registry: SharedRegistry):
        self.registry = registry
        self.output_dir = config.EXECUTION_OUTPUT_DIR / "combined_td"

    def _combined(self) -> Optional[CombinedTDNetwork]:
        model = self.registry.get("combined_td:active")
        return model if isinstance(model, CombinedTDNetwork) else None

    def _clear_solution(self, combined: CombinedTDNetwork) -> None:
        combined.solved = False
        combined.result = None
        self.registry.set("combined_td:result", None)

    @agent_tool
    def load_transmission_network(self, path_raw: str = "") -> str:
        """
        Load the transmission network from a RAW file.

        Args:
            path_raw: Optional RAW file path. Use "" unless the user provides
                a specific RAW path. The default is the IEEE 14-bus test system,
                which stands in for the Vermont transmission system.

        Returns:
            str: Status showing the number of buses, branches, and total load.
        """
        try:
            path = _resolve_path(path_raw) if path_raw else config.COMBINED_TD_DEFAULT_RAW
            prompt = str(self.registry.get("last_user_prompt") or "").lower()
            model_invented_path = (
                bool(path_raw)
                and not path.exists()
                and ".raw" not in prompt
            )
            if model_invented_path:
                path = config.COMBINED_TD_DEFAULT_RAW

            network = parse_transmission_raw(path)
            self.registry.set("transmission:active", network)
            return (
                f"{config.COMBINED_TD_TRANSMISSION_LABEL} loaded from '{network.source_path}'. "
                f"Buses: {len(network.buses)} | Branches: {len(network.branches)} | "
                f"Total load: {network.total_load_mw:.3f} MW / {network.total_load_mvar:.3f} MVAr."
            )
        except Exception as exc:
            return f"Error: {exc}"

    @agent_tool
    def summarize_transmission_network(self) -> str:
        """
        Summarize the active transmission network.

        This tool does not create a combined T&D model. Use it for lightweight
        upstream transmission context such as bus count, branch count, total
        load, and voltage range.

        Returns:
            str: Standalone transmission summary with load and voltage range.
        """
        network = self.registry.get("transmission:active")
        if not isinstance(network, TransmissionNetwork):
            return "Error: Required transmission state is missing."

        voltages = [bus.voltage_pu for bus in network.buses.values()]
        min_v = min(voltages) if voltages else 0.0
        max_v = max(voltages) if voltages else 0.0
        return (
            "--- Transmission Network Summary ---\n"
            f"System: {config.COMBINED_TD_TRANSMISSION_LABEL}\n"
            f"Source: {network.source_path}\n"
            f"Buses: {len(network.buses)} | Branches: {len(network.branches)}\n"
            f"Total load: {network.total_load_mw:.3f} MW / {network.total_load_mvar:.3f} MVAr\n"
            f"Voltage range: {min_v:.4f}-{max_v:.4f} p.u."
        )

    @agent_tool
    def get_transmission_bus_voltage(self, bus_id: int) -> str:
        """
        Report voltage magnitude and angle for one transmission bus.

        Args:
            bus_id: Transmission bus id to inspect.

        Returns:
            str: Bus name, base kV, voltage p.u., angle, and load.
        """
        network = self.registry.get("transmission:active")
        if not isinstance(network, TransmissionNetwork):
            return "Error: Required transmission state is missing."
        if bus_id not in network.buses:
            sample = sorted(str(b) for b in network.buses)[:5]
            return f"Error: Transmission bus {bus_id} not found. {len(network.buses)} buses available, e.g. {', '.join(sample)}."

        bus = network.buses[bus_id]
        return (
            f"Transmission bus {bus.bus_id} ({bus.name}) | "
            f"Base: {bus.base_kv:.3f} kV | V: {bus.voltage_pu:.4f} p.u. | "
            f"Angle: {bus.angle_deg:.3f} deg | "
            f"Load: {bus.p_load_mw:.3f} MW / {bus.q_load_mvar:.3f} MVAr"
        )

    @agent_tool
    def list_transmission_voltage_violations(
        self,
        vmin_pu: float = 0.95,
        vmax_pu: float = 1.05,
        top_k: int = 50,
    ) -> str:
        """
        List upstream transmission buses outside a voltage range.

        Args:
            vmin_pu: Minimum acceptable transmission voltage in p.u.
            vmax_pu: Maximum acceptable transmission voltage in p.u.
            top_k: Maximum number of highest-severity violations to list.

        Returns:
            str: Violation list or a clean-status message.
        """
        network = self.registry.get("transmission:active")
        if not isinstance(network, TransmissionNetwork):
            return "Error: Required transmission state is missing."
        if vmin_pu >= vmax_pu:
            return "Error: vmin_pu must be lower than vmax_pu."

        violations = [
            bus
            for bus in network.buses.values()
            if bus.voltage_pu < vmin_pu or bus.voltage_pu > vmax_pu
        ]
        if not violations:
            return (
                f"No transmission voltage violations found for "
                f"{vmin_pu:.3f}-{vmax_pu:.3f} p.u."
            )

        top_k = max(1, min(int(top_k), 200))
        ranked = sorted(
            violations,
            key=lambda item: (-_violation_severity(item.voltage_pu, vmin_pu, vmax_pu), item.bus_id),
        )
        shown = ranked[:top_k]
        lines = [
            f"Transmission voltage violations found: {len(violations)} "
            f"outside {vmin_pu:.3f}-{vmax_pu:.3f} p.u.",
            f"Showing top {len(shown)} by voltage-limit severity.",
        ]
        for bus in shown:
            lines.append(
                f"Bus {bus.bus_id} ({bus.name}) | V={bus.voltage_pu:.4f} p.u. | "
                f"severity={_violation_severity(bus.voltage_pu, vmin_pu, vmax_pu):.6f}"
            )
        if len(violations) > len(shown):
            lines.append(
                f"{len(violations) - len(shown)} additional violations omitted; "
                "increase top_k only if a longer listing is required."
            )
        return "\n".join(lines)

    @agent_tool
    def prepare_distribution_for_coupling(
        self,
        feeder: Literal["south_hero", "rochester", "stowe", "glover", "active"] = "active",
        path_glm: str = "",
    ) -> str:
        """
        Prepare a distribution network for combined T&D coupling.

        Uses the feeder model in network:active. Load the feeder first with
        NetworkLoader.load_distribution_network. The feeder is studied with the demand
        loaded with it, or with its peak hour when no demand was loaded.

        Args:
            feeder: Distribution source. Use 'active' for the current network:active
                model, or one of the configured feeder names.
            path_glm: Optional explicit GLM file path. If provided, the file becomes
                the active feeder and `feeder` is ignored.

        Returns:
            str: Status showing the number of distribution buses, source bus,
            and total distribution load.
        """
        try:
            from .network.feeder_study import feeder_demand
            from .network.network_loader import NetworkLoader
        except ImportError:
            return "Error: The network package (tools/network), which this tool needs, is not installed."
        try:
            if path_glm:
                message = NetworkLoader(self.registry).load_network_file(_resolve_path(path_glm), "custom")
                if message.startswith("Error"):
                    return message
                feeder = "active"
            active_model = self.registry.get("network:active")
            if active_model is None:
                return "Error: Required distribution state is missing."
            loaded = self.registry.get("network:feeder")
            if feeder != "active" and loaded and feeder != loaded:
                return f"Error: The active feeder is '{loaded}', not '{feeder}'. Load '{feeder}' first."

            demand = feeder_demand(active_model, loaded or feeder, self.registry)
            network = distribution_from_dx_model(active_model, str(_resolve_path(path_glm)) if path_glm else f"network:active/{feeder}", demand)
            self.registry.set("distribution:active", network)
            solar = f" Solar output: {demand.solar_w.sum() / 1000.0:.3f} kW." if demand.solar_w.any() else ""
            return (
                f"Distribution network loaded from '{network.source_path}'. "
                f"Buses: {len(network.buses)} | Source bus: {network.source_bus} | "
                f"Total load: {network.total_load_kw:.3f} kW / {network.total_load_kvar:.3f} kVAr "
                f"({demand.source}).{solar}"
            )
        except Exception as exc:
            return f"Error: {exc}"

    @agent_tool
    def create_combined_td_model(
        self,
        transmission_poi_bus: int = 14,
        distribution_source_bus: Optional[str] = None,
    ) -> str:
        """
        Couple the active Vermont transmission/subtransmission system and one
        active distribution feeder into a combined T&D model.

        Couples the active transmission and distribution networks into a combined T&D model.

        Args:
            transmission_poi_bus: Transmission point-of-interconnection bus id.
            distribution_source_bus: Optional distribution source bus name. If
                omitted, the active distribution source bus is used.

        Returns:
            str: Creation summary with registry keys and coupling endpoint.
        """
        try:
            transmission = self.registry.get("transmission:active")
            if not isinstance(transmission, TransmissionNetwork):
                return "Error: Required transmission state is missing."

            distribution = self.registry.get("distribution:active")
            if not isinstance(distribution, DistributionNetwork):
                return "Error: Required distribution state is missing."

            if transmission_poi_bus not in transmission.buses:
                sample = sorted(str(b) for b in transmission.buses)[:5]
                return f"Error: Transmission POI bus {transmission_poi_bus} not found. {len(transmission.buses)} buses available, e.g. {', '.join(sample)}."
            if distribution_source_bus and distribution_source_bus != distribution.source_bus:
                return (
                    f"Error: The feeder can only be coupled at its substation bus '{distribution.source_bus}', "
                    f"not at '{distribution_source_bus}'."
                )

            poi_voltage = transmission.buses[transmission_poi_bus].voltage_pu
            port = CouplingPort(
                transmission_bus_id=transmission_poi_bus,
                distribution_source_bus=distribution.source_bus,
                transmission_voltage_pu=poi_voltage,
                distribution_voltage_pu=poi_voltage,
                p_exchange_mw=float(distribution.net_p_w.sum()) / 1e6,
                q_exchange_mvar=distribution.total_load_kvar / 1000.0,
            )
            combined = CombinedTDNetwork(transmission, distribution, port)
            self.registry.set("combined_td:active", combined)
            self.registry.set("combined_td:result", None)
            return (
                "Combined T&D model created and stored as 'combined_td:active'. "
                f"Transmission system: {config.COMBINED_TD_TRANSMISSION_LABEL} | "
                f"Transmission buses: {len(transmission.buses)} | Distribution buses: {len(distribution.buses)} | "
                f"POI: transmission bus {transmission_poi_bus} -> distribution bus '{distribution.source_bus}'."
            )
        except Exception as exc:
            return f"Error: {exc}"

    @agent_tool
    def run_combined_td_powerflow(
        self,
        solver: str = "ipopt",
        tolerance: float = 1e-6,
        max_iter: int = 1000,
    ) -> str:
        """
        Run the coupled T&D power flow.

        Solves the transmission power flow and the three-phase feeder as one set of
        equations: the feeder source follows the POI voltage, and the feeder's power is a
        load at the POI. Generators hold their voltage until a reactive limit binds.
        A failed run leaves the model unsolved.

        Args:
            solver: Solver name, usually 'ipopt'.
            tolerance: Positive convergence tolerance.
            max_iter: Positive maximum iteration count.

        Returns:
            str: Solve status, analysis basis, and POI exchange summary.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."
        if tolerance <= 0 or max_iter <= 0:
            return "Error: tolerance and max_iter must both be positive. Combined T&D state was not updated."

        self._clear_solution(combined)
        try:
            transmission, distribution, port = combined.transmission, combined.distribution, combined.coupling_port
            solution = self._coupled_model(combined).power_flow(solver, tolerance, max_iter)
        except Exception as exc:
            return f"Error: Combined T&D solve failed and state was not updated: {exc}"

        for bus_id, voltage in solution.transmission_voltage.items():
            transmission.buses[bus_id].voltage_pu = abs(voltage)
            transmission.buses[bus_id].angle_deg = math.degrees(cmath.phase(voltage))
        for bus in distribution.model.buses:
            if not bus.IsVirtual:
                distribution.buses[bus.NodeName].phase_voltage_pu[str(bus.NodePhase)] = float(
                    solution.feeder_voltage_pu[bus.int_bus_id])
        port.transmission_voltage_pu = transmission.buses[port.transmission_bus_id].voltage_pu
        port.distribution_voltage_pu = distribution.buses[port.distribution_source_bus].voltage_pu
        port.p_exchange_mw = solution.exchange_mva.real
        port.q_exchange_mvar = solution.exchange_mva.imag
        result = CombinedTDResult(
            solved=True,
            solver_requested=solver,
            method="coupled_ac_powerflow",
            tolerance=tolerance,
            max_iter=max_iter,
            analysis_basis="coupled_ac_powerflow",
            message="The transmission and three-phase feeder equations were solved together.",
            total_transmission_load_mw=transmission.total_load_mw,
            total_distribution_load_mw=distribution.total_load_kw / 1000.0,
            coupling_port=port,
            transmission_voltage_pu={i: bus.voltage_pu for i, bus in transmission.buses.items()},
            distribution_voltage_pu={name: bus.voltage_pu for name, bus in distribution.buses.items()},
            weak_locations=self._rank_weak_locations(combined),
            generators_at_reactive_limit=solution.generators_at_limit,
        )
        combined.solved = True
        combined.result = result
        self.registry.set("combined_td:result", result)
        limited = (
            f" Generators at a reactive limit: buses {', '.join(map(str, result.generators_at_reactive_limit))}."
            if result.generators_at_reactive_limit else ""
        )
        return (
            f"Combined T&D power flow completed with method='{result.method}' using '{solver}'. "
            f"POI voltage: {port.transmission_voltage_pu:.4f} p.u. | "
            f"P/Q exchange: {port.p_exchange_mw:.4f} MW / {port.q_exchange_mvar:.4f} MVAr."
            f"{limited}"
        )

    def _coupled_model(self, combined: CombinedTDNetwork, norm: Optional[str] = None):
        from .network.coupled_power_flow import CoupledModel

        distribution = combined.distribution
        return CoupledModel(
            combined.transmission,
            combined.coupling_port.transmission_bus_id,
            distribution.model,
            distribution.net_p_w,
            distribution.demand.q_var * distribution.load_multiplier,
            norm,
        )

    @agent_tool
    def scale_combined_td_loads(
        self,
        system: Literal["transmission", "distribution", "both"],
        multiplier: float,
    ) -> str:
        """
        Scale transmission and/or distribution loads.

        Args:
            system: Which side to scale: transmission, distribution, or both.
            multiplier: Non-negative load multiplier.

        Returns:
            str: Load totals after scaling. Solved state is cleared.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."
        if multiplier < 0:
            return "Error: multiplier must be non-negative."

        if system in {"transmission", "both"}:
            for bus_id, (p_load, q_load) in combined.original_transmission_loads.items():
                combined.transmission.buses[bus_id].p_load_mw = p_load * multiplier
                combined.transmission.buses[bus_id].q_load_mvar = q_load * multiplier
        if system in {"distribution", "both"}:
            combined.distribution.load_multiplier = multiplier

        self._clear_solution(combined)
        return (
            f"Scaled {system} loads by {multiplier:.3f}. "
            f"Transmission load: {combined.transmission.total_load_mw:.3f} MW | "
            f"Distribution load: {combined.distribution.total_load_kw:.3f} kW. "
            "Solved state cleared; rerun run_combined_td_powerflow."
        )

    @agent_tool
    def reset_combined_td_loads(self) -> str:
        """
        Reset combined T&D loads to their baselines.

        Returns:
            str: Reset confirmation and baseline load totals.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."

        for bus_id, (p_load, q_load) in combined.original_transmission_loads.items():
            combined.transmission.buses[bus_id].p_load_mw = p_load
            combined.transmission.buses[bus_id].q_load_mvar = q_load
        combined.distribution.load_multiplier = 1.0

        self._clear_solution(combined)
        return (
            "Combined T&D loads reset to baseline. "
            f"Transmission load: {combined.transmission.total_load_mw:.3f} MW | "
            f"Distribution load: {combined.distribution.total_load_kw:.3f} kW. "
            "Solved state cleared."
        )

    @agent_tool
    def set_combined_td_voltage_limits(
        self,
        transmission_vmin_pu: float = 0.95,
        transmission_vmax_pu: float = 1.05,
        distribution_vmin_pu: float = 0.95,
        distribution_vmax_pu: float = 1.05,
    ) -> str:
        """
        Set voltage limits for combined T&D reporting.

        The violation and weak-location lists use these limits, and the infeasibility
        analysis enforces them. The power flow does not enforce them.

        Args:
            transmission_vmin_pu: Minimum transmission voltage in p.u.
            transmission_vmax_pu: Maximum transmission voltage in p.u.
            distribution_vmin_pu: Minimum distribution voltage in normalized p.u.
            distribution_vmax_pu: Maximum distribution voltage in normalized p.u.

        Returns:
            str: Configured limits and enforcement basis.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."
        if transmission_vmin_pu >= transmission_vmax_pu or distribution_vmin_pu >= distribution_vmax_pu:
            return "Error: Minimum voltage limits must be lower than maximum voltage limits."

        combined.voltage_limits = {
            "transmission_vmin_pu": transmission_vmin_pu,
            "transmission_vmax_pu": transmission_vmax_pu,
            "distribution_vmin_pu": distribution_vmin_pu,
            "distribution_vmax_pu": distribution_vmax_pu,
        }
        return (
            "Combined T&D voltage limits updated for violation checks and infeasibility analysis. "
            f"Transmission: {transmission_vmin_pu:.3f}-{transmission_vmax_pu:.3f} p.u. | "
            f"Distribution normalized: {distribution_vmin_pu:.3f}-{distribution_vmax_pu:.3f} p.u."
        )

    @agent_tool
    def run_combined_td_infeasibility(
        self,
        norm: Literal["l1", "l2"] = "l2",
        top_k: int = 10,
    ) -> str:
        """
        Run combined T&D infeasibility analysis within the set voltage limits.

        Finds the least slack power that keeps every transmission and feeder voltage
        within the limits, where any bus may add or absorb power. Generator voltages may
        move within the limits. Locations with slack power are where the system falls short.

        Args:
            norm: 'l1' concentrates the slack power at few buses; 'l2' spreads it.
            top_k: Number of locations to show.

        Returns:
            str: Total slack power on each side and the largest locations.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."
        if not combined.solved or not combined.result:
            return "Error: Required power flow results are missing."
        if norm not in {"l1", "l2"}:
            return "Error: norm must be 'l1' or 'l2'."

        try:
            found = self._coupled_model(combined, norm).infeasibility(
                combined.voltage_limits, combined.result.solver_requested,
                combined.result.tolerance, combined.result.max_iter)
        except Exception as exc:
            return f"Error: Combined T&D infeasibility analysis failed: {exc}"

        feeder_nodes = combined.distribution.model.buses
        locations = [
            {
                "system": item.system,
                "id": item.location if item.system == "transmission"
                else f"{feeder_nodes[item.location].NodeName}_{feeder_nodes[item.location].NodePhase}",
                "slack_kw": item.kva.real,
                "slack_kvar": item.kva.imag,
                "slack_kva": abs(item.kva),
            }
            for item in found
        ]
        totals = {
            side: sum(item["slack_kva"] for item in locations if item["system"] == side)
            for side in ("transmission", "distribution")
        }
        combined.result.infeasibility = {
            "norm": norm,
            "voltage_limits": dict(combined.voltage_limits),
            "total_slack_kva": totals,
            "locations": locations,
        }
        limits = combined.voltage_limits
        lines = [
            f"Combined T&D {norm.upper()} infeasibility analysis complete for transmission "
            f"{limits['transmission_vmin_pu']:.3f}-{limits['transmission_vmax_pu']:.3f} p.u. and distribution "
            f"{limits['distribution_vmin_pu']:.3f}-{limits['distribution_vmax_pu']:.3f} p.u.",
        ]
        if not locations:
            lines.append("The limits can be met without slack power, by moving generator voltages within the limits.")
            return "\n".join(lines)
        lines.append(
            f"The limits cannot be met without slack power: {totals['transmission']:.2f} kVA on the transmission side, "
            f"{totals['distribution']:.2f} kVA on the feeder, at {len(locations)} locations."
        )
        shown = locations[:max(1, min(int(top_k), 200))]
        lines.append(f"Top {len(shown)} locations (positive = power added):")
        for idx, item in enumerate(shown, start=1):
            lines.append(
                f"{idx}. {item['system']} {item['id']} | P={item['slack_kw']:.3f} kW | Q={item['slack_kvar']:.3f} kVAr"
            )
        return "\n".join(lines)

    @agent_tool
    def summarize_combined_td_results(self) -> str:
        """
        Summarize the latest combined T&D state and solve result.

        Returns:
            str: Transmission load, distribution load, POI voltage/exchange,
            voltage basis, and solved status.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."

        status = "solved" if combined.solved and combined.result else UNSOLVED
        basis = combined.result.analysis_basis if combined.result else "not_available"
        return (
            "--- Combined T&D Summary ---\n"
            f"Status: {status}\n"
            f"Transmission system: {config.COMBINED_TD_TRANSMISSION_LABEL}\n"
            f"Transmission source: {combined.transmission.source_path}\n"
            f"Distribution source: {combined.distribution.source_path}\n"
            f"Transmission buses: {len(combined.transmission.buses)} | "
            f"Distribution buses: {len(combined.distribution.buses)}\n"
            f"Transmission load: {combined.transmission.total_load_mw:.3f} MW / "
            f"{combined.transmission.total_load_mvar:.3f} MVAr\n"
            f"Distribution load: {combined.distribution.total_load_kw:.3f} kW / "
            f"{combined.distribution.total_load_kvar:.3f} kVAr ({combined.distribution.demand.source})\n"
            f"POI bus: {combined.coupling_port.transmission_bus_id} -> "
            f"{combined.coupling_port.distribution_source_bus}\n"
            f"POI voltage: {combined.coupling_port.transmission_voltage_pu:.4f} p.u.\n"
            f"P/Q exchange: {combined.coupling_port.p_exchange_mw:.4f} MW / "
            f"{combined.coupling_port.q_exchange_mvar:.4f} MVAr\n"
            f"Voltage range: transmission {min(b.voltage_pu for b in combined.transmission.buses.values()):.4f}-"
            f"{max(b.voltage_pu for b in combined.transmission.buses.values()):.4f} p.u. | distribution "
            f"{min(min(b.phase_voltage_pu.values()) for b in combined.distribution.buses.values()):.4f}-"
            f"{max(max(b.phase_voltage_pu.values()) for b in combined.distribution.buses.values()):.4f} p.u. of nominal\n"
            f"Analysis basis: {basis}"
        )

    @agent_tool
    def summarize_coupling_port(self) -> str:
        """
        Report the transmission-distribution coupling port values.

        Returns:
            str: POI endpoints, voltage, and real/reactive exchange.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."
        port = combined.coupling_port
        return (
            "--- Combined T&D Coupling Port ---\n"
            f"Status: {'solved' if combined.solved else UNSOLVED}\n"
            f"Transmission POI bus: {port.transmission_bus_id}\n"
            f"Distribution source bus: {port.distribution_source_bus}\n"
            f"Transmission voltage: {port.transmission_voltage_pu:.4f} p.u.\n"
            f"Distribution source voltage: {port.distribution_voltage_pu:.4f} p.u. "
            "(normalized by V_Nominal, not raw volts)\n"
            f"P exchange: {port.p_exchange_mw:.4f} MW\n"
            f"Q exchange: {port.q_exchange_mvar:.4f} MVAr"
        )

    @agent_tool
    def list_combined_td_voltage_violations(self, top_k: int = 10) -> str:
        """
        List transmission and distribution voltage violations.

        Distribution voltages are reported in normalized p.u. using each bus
        nominal voltage; raw distribution volts are not reported as p.u.

        Args:
            top_k: Maximum number of highest-severity violations to list.

        Returns:
            str: Violation list or a clean-status message.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."

        violations = self._voltage_violations(combined)
        if not violations:
            return (
                "No combined T&D voltage violations found. "
                "Distribution voltages were normalized by nominal voltage."
            )

        top_k = max(1, min(int(top_k), 50))
        ranked = sorted(
            violations,
            key=lambda item: (-float(item["severity_pu"]), str(item["system"]), str(item["id"])),
        )
        shown = ranked[:top_k]
        lines = [
            f"Combined T&D voltage violations found: {len(violations)}",
            f"Showing top {len(shown)} by voltage-limit severity.",
        ]
        for item in shown:
            lines.append(
                f"{item['system']} {item['id']} | V={item['voltage_pu']:.4f} p.u. | "
                f"limit={item['vmin_pu']:.3f}-{item['vmax_pu']:.3f} p.u. | "
                f"severity={item['severity_pu']:.6f}"
            )
        if len(violations) > len(shown):
            lines.append(
                f"{len(violations) - len(shown)} additional violations omitted; "
                "increase top_k only if a longer listing is required."
            )
        return "\n".join(lines)

    @agent_tool
    def list_combined_td_weak_locations(self, top_k: int = 10) -> str:
        """
        Rank weak combined T&D locations by voltage-limit deficit.

        Args:
            top_k: Number of locations to list.

        Returns:
            str: Sorted weak-location list across transmission and distribution.
        """
        combined = self._combined()
        if not combined:
            return "Error: Required combined T&D state is missing."

        top_k = max(1, min(int(top_k), 200))
        weak_locations = self._rank_weak_locations(combined)
        if not weak_locations:
            return "No weak locations found under the current reporting limits."

        lines = [f"--- Top {min(top_k, len(weak_locations))} Combined T&D Weak Locations ---"]
        for idx, item in enumerate(weak_locations[:top_k], start=1):
            lines.append(
                f"{idx}. {item['system']} {item['id']} | V={item['voltage_pu']:.4f} p.u. | "
                f"severity={item['severity_pu']:.6f}"
            )
        return "\n".join(lines)

    @agent_tool
    def export_combined_td_results(
        self,
        export_type: Literal["summary", "voltages", "violations", "weak_locations"],
        file_format: Literal["csv", "json"],
    ) -> str:
        """
        Export combined T&D results to CSV or JSON.

        Args:
            export_type: summary, voltages, violations, or weak_locations.
            file_format: csv or json.

        Returns:
            str: Output file path and row count.
        """
        combined = self._combined()
        if not combined:
            return "Error: No combined T&D model is active."

        self.output_dir.mkdir(parents=True, exist_ok=True)
        path = self.output_dir / f"{export_type}.{file_format}"

        if export_type == "summary":
            payload = {
                "status": "solved" if combined.solved else "not_solved",
                "transmission_source": combined.transmission.source_path,
                "distribution_source": combined.distribution.source_path,
                "transmission_load_mw": combined.transmission.total_load_mw,
                "distribution_load_mw": combined.distribution.total_load_kw / 1000.0,
                "coupling_port": asdict(combined.coupling_port),
                "voltage_limits": combined.voltage_limits,
                "result": asdict(combined.result) if combined.result else None,
            }
            rows = [payload]
        elif export_type == "voltages":
            rows = self._voltage_rows(combined)
        elif export_type == "violations":
            rows = self._voltage_violations(combined)
        elif export_type == "weak_locations":
            rows = self._rank_weak_locations(combined)
        else:
            return f"Error: Invalid export_type '{export_type}'."

        if file_format == "json":
            path.write_text(json.dumps(rows if export_type != "summary" else rows[0], indent=2, default=str), encoding="utf-8")
        elif file_format == "csv":
            if not rows:
                path.write_text("", encoding="utf-8")
            else:
                with path.open("w", newline="", encoding="utf-8") as handle:
                    writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
                    writer.writeheader()
                    writer.writerows(rows)
        else:
            return f"Error: Invalid file_format '{file_format}'."

        return f"Exported combined T&D {export_type} to '{path}' ({len(rows)} rows)."

    def _voltage_rows(self, combined: CombinedTDNetwork) -> list[dict]:
        rows = []
        for bus_id, bus in sorted(combined.transmission.buses.items()):
            rows.append(
                {
                    "system": "transmission",
                    "id": bus_id,
                    "name": bus.name,
                    "voltage_pu": bus.voltage_pu,
                    "nominal_voltage": bus.base_kv,
                    "raw_voltage": bus.voltage_pu,
                    "raw_voltage_units": "p.u.",
                }
            )
        for name, bus in sorted(combined.distribution.buses.items()):
            for phase, voltage in sorted(bus.phase_voltage_pu.items()):
                rows.append(
                    {
                        "system": "distribution",
                        "id": f"{name}_{phase}",
                        "name": name,
                        "voltage_pu": voltage,
                        "nominal_voltage": bus.nominal_voltage_v,
                        "raw_voltage": voltage * bus.nominal_voltage_v,
                        "raw_voltage_units": "V",
                    }
                )
        return rows

    def _voltage_violations(self, combined: CombinedTDNetwork) -> list[dict]:
        limits = combined.voltage_limits
        violations = []
        for bus_id, bus in sorted(combined.transmission.buses.items()):
            vmin = limits["transmission_vmin_pu"]
            vmax = limits["transmission_vmax_pu"]
            severity = _violation_severity(bus.voltage_pu, vmin, vmax)
            if severity > 0:
                violations.append(
                    {
                        "system": "transmission",
                        "id": bus_id,
                        "voltage_pu": bus.voltage_pu,
                        "vmin_pu": vmin,
                        "vmax_pu": vmax,
                        "severity_pu": severity,
                    }
                )
        for name, bus in sorted(combined.distribution.buses.items()):
            vmin = limits["distribution_vmin_pu"]
            vmax = limits["distribution_vmax_pu"]
            voltage, severity = _worst_phase(bus, vmin, vmax)
            if severity > 0:
                violations.append(
                    {
                        "system": "distribution",
                        "id": name,
                        "voltage_pu": voltage,
                        "vmin_pu": vmin,
                        "vmax_pu": vmax,
                        "severity_pu": severity,
                    }
                )
        return violations

    def _rank_weak_locations(self, combined: CombinedTDNetwork) -> list[dict]:
        limits = combined.voltage_limits
        weak = []
        for bus_id, bus in sorted(combined.transmission.buses.items()):
            vmin = limits["transmission_vmin_pu"]
            vmax = limits["transmission_vmax_pu"]
            severity = _violation_severity(bus.voltage_pu, vmin, vmax)
            weak.append(
                {
                    "system": "transmission",
                    "id": bus_id,
                    "voltage_pu": bus.voltage_pu,
                    "severity_pu": severity,
                }
            )
        for name, bus in sorted(combined.distribution.buses.items()):
            vmin = limits["distribution_vmin_pu"]
            vmax = limits["distribution_vmax_pu"]
            voltage, severity = _worst_phase(bus, vmin, vmax)
            weak.append(
                {
                    "system": "distribution",
                    "id": name,
                    "voltage_pu": voltage,
                    "severity_pu": severity,
                }
            )
        return sorted(weak, key=lambda item: (item["severity_pu"], 1.0 - item["voltage_pu"]), reverse=True)
