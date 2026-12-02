from __future__ import annotations

import hashlib
import heapq
import json
import math
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Dict, Mapping, Sequence, Tuple


NodeKey = Tuple[str, str]
DeviceKey = Tuple[str, str]


@dataclass(frozen=True)
class ResourceRef:
    technology: str
    dev_type: str
    dev_name: str


@dataclass(frozen=True)
class ResourceConnection:
    technology: str
    dev_type: str
    dev_name: str
    connection_side: str
    actively_connected: bool
    busbar_type: str = ""
    busbar_name: str = ""
    busbar_node: str = ""
    structural_path: Tuple[DeviceKey, ...] = ()
    active_path: Tuple[DeviceKey, ...] = ()
    converter_path: Tuple[DeviceKey, ...] = ()
    grid_component_id: str = ""
    dc_transfer_group_id: str = ""
    topology_status_label: str = ""


@dataclass(frozen=True)
class DcTransferGroup:
    group_id: str
    dc_nodes: Tuple[str, ...]
    converter_keys: Tuple[DeviceKey, ...]
    ac_component_ids: Tuple[str, ...]


@dataclass(frozen=True)
class HydrogenIsland:
    island_id: str
    node_ids: Tuple[str, ...]
    tank_keys: Tuple[DeviceKey, ...]


@dataclass(frozen=True)
class ResourceTopology:
    resources: Mapping[DeviceKey, ResourceConnection]
    dc_transfer_groups: Mapping[str, DcTransferGroup]
    # Component ids are derived for all terminal devices in the single graph
    # pass.  This lets callers inspect non-dispatchable balance devices (such
    # as diesel generators) without resolving the topology a second time.
    device_component_ids: Mapping[DeviceKey, str] = field(
        default_factory=lambda: MappingProxyType({})
    )
    # Active AC/DC converters join one same-domain AC component and one
    # same-domain DC component.  Keeping both endpoint component ids lets
    # dispatch callers build hybrid topology islands and apply the converter
    # sensitivity with the correct sign on each side.
    converter_component_ids: Mapping[DeviceKey, Tuple[str, str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    hydrogen_islands: Mapping[str, HydrogenIsland] = field(
        default_factory=lambda: MappingProxyType({})
    )
    hydrogen_device_island_ids: Mapping[DeviceKey, str] = field(
        default_factory=lambda: MappingProxyType({})
    )
    hydrogen_invalid_devices: Tuple[DeviceKey, ...] = ()


RESOURCE_TERMINALS = {
    "ACGenerator": ("AC", "node"),
    "DCGenerator": ("DC", "node"),
    "ACLoad": ("AC", "node"),
    "DCLoad": ("DC", "node"),
}

SAME_DOMAIN_EDGES = {
    "ACBranch": ("AC", "i_node", "j_node", False),
    "ACTransformer": ("AC", "i_node", "j_node", False),
    "ACZeroBranch": ("AC", "i_node", "j_node", True),
    "ACSwitch": ("AC", "i_node", "j_node", True),
    "ACBreak": ("AC", "i_node", "j_node", True),
    "DCBranch": ("DC", "i_node", "j_node", False),
    "DCZeroBranch": ("DC", "i_node", "j_node", True),
    "DCSwitch": ("DC", "i_node", "j_node", True),
    "DCBreak": ("DC", "i_node", "j_node", True),
    "ACACConverter": ("AC", "i_node", "j_node", False),
    "DCDCConverter": ("DC", "i_node", "j_node", False),
}

CROSS_DOMAIN_EDGES = {
    "ACDCConverter": (("AC", "ac_node"), ("DC", "dc_node")),
    "DCACConverter": (("AC", "ac_node"), ("DC", "dc_node")),
}

REAL_BUSBARS = {
    "ACRealBs": ("AC", "node"),
    "DCRealBs": ("DC", "node"),
}


_NODE_BLOCKS = {
    "ACNode": "AC",
    "DCNode": "DC",
}
_CONVERTER_TYPES = frozenset(
    {"ACACConverter", "DCDCConverter", "ACDCConverter", "DCACConverter"}
)
_AC_DC_CONVERTER_TYPES = ("ACDCConverter", "DCACConverter")
_HYDROGEN_ENDPOINT_TYPES = ("HydroSource", "HydroLoad", "HydroStorage")
_HYDROGEN_EDGE_TYPES = (
    "HydroPipe",
    "HydroValve",
    "HydroCompressor",
    "HydroPressRegulator",
    "HydroStopValve",
)
_SWITCHLIKE_TYPES = frozenset(
    dev_type
    for dev_type, (*_, switchlike) in SAME_DOMAIN_EDGES.items()
    if switchlike
)
_STATUS_LABELS = {
    "AC": "结构接入交流母线",
    "DC": "结构接入直流母线",
    "AMBIGUOUS": "交流/直流真实母线路径等价，拓扑歧义",
    "UNRESOLVED": "未找到可达真实母线",
    "INVALID": "资源模型引用或端子无效",
}
_Cost = Tuple[int, int]


@dataclass(frozen=True)
class _Edge:
    neighbor: NodeKey
    device_key: DeviceKey
    cost: _Cost


@dataclass(frozen=True)
class _Anchor:
    domain: str
    busbar_type: str
    busbar_name: str
    busbar_node: str


@dataclass(frozen=True)
class _AnchorPath:
    cost: _Cost
    busbar_type: str
    busbar_name: str
    busbar_node: str
    path: Tuple[DeviceKey, ...]

    def rank(self) -> Tuple[object, ...]:
        return (
            self.cost,
            self.busbar_type,
            self.busbar_name,
            self.busbar_node,
            self.path,
        )


@dataclass(frozen=True)
class _ParsedModel:
    model: Mapping[str, object]
    declared_nodes: frozenset[NodeKey]
    model_rows: Mapping[DeviceKey, Mapping[str, object]]
    node_rows: Mapping[NodeKey, Mapping[str, object]]
    resource_rows: Mapping[DeviceKey, Mapping[str, object]]
    anchors: Mapping[NodeKey, Tuple[_Anchor, ...]]


@dataclass(frozen=True)
class _StructuralGraph:
    adjacency: Mapping[NodeKey, Tuple[_Edge, ...]]
    invalid_converter_nodes: frozenset[NodeKey]


@dataclass(frozen=True)
class ResourceTopologyStaticContext:
    """Definition-only topology structures reusable across runtime samples."""

    parsed: _ParsedModel = field(repr=False)
    graph: _StructuralGraph = field(repr=False)
    structural_anchor_indexes: Mapping[
        str,
        Mapping[NodeKey, _AnchorPath],
    ] = field(repr=False)
    invalid_converter_nodes: frozenset[NodeKey] = field(repr=False)


@dataclass(frozen=True)
class _OperatingState:
    run_stat: float
    status: float
    dead_island: bool
    mode: str = ""


@dataclass(frozen=True)
class _ActiveGraph:
    adjacency: Mapping[NodeKey, Tuple[_Edge, ...]]
    active_nodes: frozenset[NodeKey]
    active_anchors: Mapping[NodeKey, Tuple[_Anchor, ...]]


@dataclass(frozen=True)
class _ActiveComponents:
    node_component_ids: Mapping[NodeKey, str]
    nodes_by_component_id: Mapping[str, Tuple[NodeKey, ...]]


@dataclass(frozen=True)
class _AnchorObjective:
    cost: _Cost
    busbar_type: str
    busbar_name: str
    busbar_node: str

    def rank(self) -> Tuple[object, ...]:
        return (
            self.cost,
            self.busbar_type,
            self.busbar_name,
            self.busbar_node,
        )


def _model_blocks(snapshot: Mapping[str, object]) -> Mapping[str, object]:
    definitions = snapshot.get("definitions")
    if not (type(definitions) is dict or isinstance(definitions, Mapping)):
        return {}
    model = definitions.get("model")
    return model if (type(model) is dict or isinstance(model, Mapping)) else {}


def _block_rows(
    model: Mapping[str, object], block_name: str
) -> Tuple[Mapping[str, object], ...]:
    block = model.get(block_name)
    if not (type(block) is dict or isinstance(block, Mapping)):
        return ()
    rows = block.get("rows")
    if not isinstance(rows, (list, tuple)):
        return ()
    return tuple(row for row in rows if (type(row) is dict or isinstance(row, Mapping)))


def _node_id(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value)
    return normalized if normalized.strip() else None


def _device_name(row: Mapping[str, object]) -> str | None:
    name = row.get("name")
    return name if isinstance(name, str) and name else None


def _runtime_device_name(row: Mapping[str, object]) -> str | None:
    for field in ("dev_name", "name"):
        name = row.get(field)
        if isinstance(name, str) and name:
            return name
    return None


def _row_rank(row: Mapping[str, object]) -> Tuple[Tuple[str, str], ...]:
    return tuple(sorted((str(key), repr(value)) for key, value in row.items()))


def _parse_model(snapshot: Mapping[str, object]) -> _ParsedModel:
    model = _model_blocks(snapshot)
    declared_nodes = set()
    node_candidates: Dict[NodeKey, list[Mapping[str, object]]] = {}
    for block_name, domain in _NODE_BLOCKS.items():
        for row in _block_rows(model, block_name):
            node_id = _node_id(row.get("idx"))
            if node_id is not None:
                node_key = (domain, node_id)
                declared_nodes.add(node_key)
                node_candidates.setdefault(node_key, []).append(row)

    node_rows = {
        node_key: min(rows, key=_row_rank)
        for node_key, rows in node_candidates.items()
    }

    model_candidates: Dict[DeviceKey, list[Mapping[str, object]]] = {}
    for block_name in sorted(model):
        for row in _block_rows(model, block_name):
            dev_name = _device_name(row)
            if dev_name is not None:
                model_candidates.setdefault((block_name, dev_name), []).append(row)
    model_rows = {
        device_key: min(rows, key=_row_rank)
        for device_key, rows in model_candidates.items()
    }

    resource_candidates: Dict[DeviceKey, list[Mapping[str, object]]] = {}
    for dev_type in RESOURCE_TERMINALS:
        for row in _block_rows(model, dev_type):
            dev_name = _device_name(row)
            if dev_name is not None:
                resource_candidates.setdefault((dev_type, dev_name), []).append(row)

    resource_rows: Dict[DeviceKey, Mapping[str, object]] = {}
    for device_key, rows in resource_candidates.items():
        terminal_field = RESOURCE_TERMINALS[device_key[0]][1]
        resource_rows[device_key] = min(
            rows,
            key=lambda row: _node_id(row.get(terminal_field)) or "",
        )

    anchors: Dict[NodeKey, list[_Anchor]] = {}
    for busbar_type, (domain, terminal_field) in REAL_BUSBARS.items():
        for row in _block_rows(model, busbar_type):
            busbar_name = _device_name(row)
            busbar_node = _node_id(row.get(terminal_field))
            node_key = (domain, busbar_node) if busbar_node is not None else None
            if (
                busbar_name is None
                or node_key is None
                or node_key not in declared_nodes
            ):
                continue
            anchors.setdefault(node_key, []).append(
                _Anchor(
                    domain=domain,
                    busbar_type=busbar_type,
                    busbar_name=busbar_name,
                    busbar_node=busbar_node,
                )
            )

    sorted_anchors = {
        node_key: tuple(
            sorted(
                node_anchors,
                key=lambda anchor: (
                    anchor.busbar_type,
                    anchor.busbar_name,
                    anchor.busbar_node,
                ),
            )
        )
        for node_key, node_anchors in anchors.items()
    }
    return _ParsedModel(
        model=model,
        declared_nodes=frozenset(declared_nodes),
        model_rows=MappingProxyType(model_rows),
        node_rows=MappingProxyType(node_rows),
        resource_rows=MappingProxyType(resource_rows),
        anchors=MappingProxyType(sorted_anchors),
    )


def _finite_number(value: object, default: float | None = None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _boolean(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    number = _finite_number(value)
    if number is not None:
        return number != 0.0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "on"}:
            return True
        if normalized in {"false", "no", "off", ""}:
            return False
    return default


def _state_from_model_row(row: Mapping[str, object]) -> _OperatingState:
    raw_status = (
        row.get("closed_status")
        if ("closed_status" in row and row.get("closed_status") not in (None, ""))
        else row.get("status")
    )
    return _OperatingState(
        run_stat=_finite_number(row.get("run_stat"), 1.0) or 0.0,
        status=_finite_number(raw_status, 1.0) or 0.0,
        dead_island=_boolean(row.get("dead_island"), False),
        mode=str(row.get("mode", row.get("control_type", "")) or "").strip().upper(),
    )


def _runtime_rows(
    snapshot: Mapping[str, object], field: str
) -> Tuple[Mapping[str, object], ...]:
    rows = snapshot.get(field)
    if not isinstance(rows, (list, tuple)):
        return ()
    return tuple(row for row in rows if (type(row) is dict or isinstance(row, Mapping)))


def _runtime_row_key(row: Mapping[str, object]) -> DeviceKey | None:
    dev_type = row.get("dev_type")
    dev_name = _runtime_device_name(row)
    if not isinstance(dev_type, str) or not dev_type or dev_name is None:
        return None
    return (dev_type, dev_name)


def _overlay_runtime_rows(
    states: Dict[DeviceKey, _OperatingState],
    rows: Sequence[Mapping[str, object]],
    *,
    include_status: bool,
) -> None:
    # 绝大多数场景下每个 device_key 仅出现 1 次，仅在同 key 存在多条记录时才按 _row_rank 排序，避免每帧全表 repr 排序
    grouped_single: Dict[DeviceKey, Mapping[str, object]] = {}
    grouped_multi: Dict[DeviceKey, list[Mapping[str, object]]] = {}
    for row in rows:
        device_key = _runtime_row_key(row)
        if device_key is None or device_key not in states:
            continue
        if device_key in grouped_multi:
            grouped_multi[device_key].append(row)
        elif device_key in grouped_single:
            grouped_multi[device_key] = [grouped_single.pop(device_key), row]
        else:
            grouped_single[device_key] = row

    def _apply_row(device_key: DeviceKey, row: Mapping[str, object]) -> None:
        current = states[device_key]
        run_stat = current.run_stat
        status = current.status
        dead_island = current.dead_island
        mode = current.mode
        if "run_stat" in row and row.get("run_stat_valid") is not False:
            run_stat = _finite_number(row.get("run_stat"), run_stat) or 0.0
        if include_status:
            if "closed_status" in row and row.get("closed_status") not in (None, "") and row.get("closed_status_valid") is not False:
                status = _finite_number(row.get("closed_status"), status) or 0.0
            elif "status" in row and row.get("status_valid") is not False:
                status = _finite_number(row.get("status"), status) or 0.0
        if "dead_island" in row:
            dead_island = _boolean(row.get("dead_island"), dead_island)
        if "mode" in row and row.get("mode") not in (None, ""):
            mode = str(row.get("mode") or "").strip().upper()
        if (
            run_stat != current.run_stat
            or status != current.status
            or dead_island != current.dead_island
            or mode != current.mode
        ):
            states[device_key] = _OperatingState(
                run_stat=run_stat,
                status=status,
                dead_island=dead_island,
                mode=mode,
            )

    for device_key, row in grouped_single.items():
        _apply_row(device_key, row)
    for device_key, dup_rows in grouped_multi.items():
        for row in sorted(dup_rows, key=_row_rank):
            _apply_row(device_key, row)


def _measurement_values(
    snapshot: Mapping[str, object],
) -> Mapping[Tuple[str, str, str], float]:
    measurements = snapshot.get("measurements")
    if not (type(measurements) is dict or isinstance(measurements, Mapping)):
        return {}
    values: Dict[Tuple[str, str, str], float] = {}
    scada_invalid_keys: set[Tuple[str, str, str]] = set()
    invalid_status_tokens = {"invalid", "undefined", "disabled", "off", "0", "false", "dead"}
    for source in ("scada", "real"):
        rows = measurements.get(source)
        if not isinstance(rows, (list, tuple)):
            continue
        is_scada = source == "scada"
        for row in rows:
            if not (type(row) is dict or isinstance(row, Mapping)):
                continue
            raw_meas_type = row.get("meas_type", "")
            if raw_meas_type in ("RUN_STAT", "STATUS", "CLOSED_STATUS"):
                meas_type = raw_meas_type
            else:
                if not raw_meas_type:
                    continue
                meas_type = str(raw_meas_type).upper()
                if meas_type not in ("RUN_STAT", "STATUS", "CLOSED_STATUS"):
                    continue
            dev_type = row.get("dev_type")
            dev_name = row.get("dev_name")
            if (
                not isinstance(dev_type, str)
                or not dev_type
                or not isinstance(dev_name, str)
                or not dev_name
            ):
                continue
            key = (dev_type, dev_name, meas_type)
            if not is_scada and key in scada_invalid_keys:
                continue
            raw_valid = row.get("valid")
            status_token = str(row.get("status", "") or "").strip().casefold()
            is_valid = (
                (raw_valid == 1 or raw_valid == 1.0 or raw_valid == "1" or _finite_number(raw_valid) == 1.0)
                and status_token not in invalid_status_tokens
            )
            value = _finite_number(row.get("value")) if is_valid else None
            if value is None:
                if is_scada:
                    scada_invalid_keys.add(key)
                continue
            values.setdefault(key, value)
    return MappingProxyType(values)


def _operating_states(
    snapshot: Mapping[str, object], parsed: _ParsedModel
) -> Mapping[DeviceKey, _OperatingState]:
    states = {
        device_key: _state_from_model_row(row)
        for device_key, row in parsed.model_rows.items()
    }
    _overlay_runtime_rows(
        states,
        _runtime_rows(snapshot, "device_states"),
        include_status=True,
    )
    _overlay_runtime_rows(
        states,
        _runtime_rows(snapshot, "devices"),
        include_status=True,
    )
    # 叠加运行态 settings.modes 覆盖（如氢网阀门在线切 CLOSED）
    settings_block = snapshot.get("settings")
    raw_modes = (
        settings_block.get("modes")
        if (type(settings_block) is dict or isinstance(settings_block, Mapping))
        else None
    )
    if isinstance(raw_modes, (list, tuple)):
        for mode_item in raw_modes:
            if not (type(mode_item) is dict or isinstance(mode_item, Mapping)):
                continue
            dev_type = str(mode_item.get("dev_type") or "").strip()
            dev_name = str(mode_item.get("dev_name") or mode_item.get("name") or "").strip()
            mode_val = str(mode_item.get("mode") or mode_item.get("control_type") or "").strip().upper()
            if not dev_type or not dev_name or not mode_val:
                continue
            current = states.get((dev_type, dev_name))
            if current is not None and current.mode != mode_val:
                states[(dev_type, dev_name)] = replace(current, mode=mode_val)
    meas_vals = _measurement_values(snapshot)
    # 先写 STATUS，再写权威字段 CLOSED_STATUS，确保 CLOSED_STATUS 优先级更高
    for target_meas in ("RUN_STAT", "STATUS", "CLOSED_STATUS"):
        for (dev_type, dev_name, meas_type), value in meas_vals.items():
            if meas_type != target_meas:
                continue
            device_key = (dev_type, dev_name)
            current = states.get(device_key)
            if current is None:
                continue
            states[device_key] = replace(
                current,
                **(
                    {"run_stat": value}
                    if meas_type == "RUN_STAT"
                    else {"status": value}
                ),
            )
    return MappingProxyType(states)


def _row_state(
    dev_type: str,
    row: Mapping[str, object],
    states: Mapping[DeviceKey, _OperatingState],
) -> _OperatingState:
    dev_name = _device_name(row)
    if dev_name is not None:
        state = states.get((dev_type, dev_name))
        if state is not None:
            return state
    return _state_from_model_row(row)


def _is_active_state(state: _OperatingState, *, switchlike: bool = False) -> bool:
    return (
        state.run_stat == 1.0
        and not state.dead_island
        and (not switchlike or state.status != 0.0)
    )


def _device_is_active(
    device_key: DeviceKey,
    parsed: _ParsedModel,
    states: Mapping[DeviceKey, _OperatingState],
) -> bool:
    row = parsed.model_rows.get(device_key)
    if row is None:
        return False
    return _is_active_state(
        _row_state(device_key[0], row, states),
        switchlike=device_key[0] in _SWITCHLIKE_TYPES,
    )


def _hydrogen_edge_is_active(
    dev_type: str,
    row: Mapping[str, object],
    states: Mapping[DeviceKey, _OperatingState],
) -> bool:
    dev_name = _device_name(row)
    state = _row_state(dev_type, row, states)
    if dev_name is None or not _is_active_state(state):
        return False
    if state.status == 0.0:
        return False
    control_type = (state.mode or str(row.get("control_type", "")).strip().upper())
    if control_type in {"CLOSE", "CLOSED", "OFF"}:
        return False
    return True


def _hydrogen_topology(
    parsed: _ParsedModel,
    states: Mapping[DeviceKey, _OperatingState],
) -> Tuple[
    Mapping[str, HydrogenIsland],
    Mapping[DeviceKey, str],
    Tuple[DeviceKey, ...],
]:
    node_rows = _block_rows(parsed.model, "HydroNode")
    node_counts: Dict[str, int] = {}
    for row in node_rows:
        node_id = _node_id(row.get("idx"))
        if node_id is not None:
            node_counts[node_id] = node_counts.get(node_id, 0) + 1
    valid_node_rows = {
        node_id: row
        for row in node_rows
        if (node_id := _node_id(row.get("idx"))) is not None
        and node_counts.get(node_id) == 1
    }
    active_nodes = {
        node_id
        for node_id, row in valid_node_rows.items()
        if _is_active_state(_row_state("HydroNode", row, states))
    }
    adjacency: Dict[str, set[str]] = {node_id: set() for node_id in active_nodes}
    invalid_devices: set[DeviceKey] = set()
    active_edges: list[Tuple[DeviceKey, str, str]] = []

    for dev_type in _HYDROGEN_EDGE_TYPES:
        rows = _block_rows(parsed.model, dev_type)
        name_counts: Dict[str, int] = {}
        for row in rows:
            name = _device_name(row)
            if name is not None:
                name_counts[name] = name_counts.get(name, 0) + 1
        for row in rows:
            name = _device_name(row)
            if name is None:
                continue
            key = (dev_type, name)
            left = _node_id(row.get("i_node"))
            right = _node_id(row.get("j_node"))
            endpoints_valid = bool(
                name_counts.get(name) == 1
                and left is not None
                and right is not None
                and left in valid_node_rows
                and right in valid_node_rows
            )
            if not endpoints_valid:
                invalid_devices.add(key)
                continue
            if (
                left not in active_nodes
                or right not in active_nodes
                or not _hydrogen_edge_is_active(dev_type, row, states)
            ):
                continue
            adjacency[left].add(right)
            adjacency[right].add(left)
            active_edges.append((key, left, right))

    components: list[Tuple[str, ...]] = []
    component_by_node: Dict[str, str] = {}
    unseen = set(active_nodes)
    while unseen:
        start = min(unseen)
        pending = [start]
        nodes = set()
        while pending:
            node_id = pending.pop()
            if node_id in nodes:
                continue
            nodes.add(node_id)
            unseen.discard(node_id)
            pending.extend(sorted(adjacency.get(node_id, ()), reverse=True))
        components.append(tuple(sorted(nodes)))

    island_nodes: Dict[str, Tuple[str, ...]] = {}
    for nodes in components:
        payload = _component_payload("H2", nodes)
        island_id = _component_id("H2", payload)
        island_nodes[island_id] = nodes
        for node_id in nodes:
            component_by_node[node_id] = island_id

    device_islands: Dict[DeviceKey, str] = {}
    tank_keys_by_island: Dict[str, list[DeviceKey]] = {
        island_id: [] for island_id in island_nodes
    }
    for dev_type in _HYDROGEN_ENDPOINT_TYPES:
        rows = _block_rows(parsed.model, dev_type)
        name_counts: Dict[str, int] = {}
        for row in rows:
            name = _device_name(row)
            if name is not None:
                name_counts[name] = name_counts.get(name, 0) + 1
        for row in rows:
            name = _device_name(row)
            if name is None:
                continue
            key = (dev_type, name)
            node_id = _node_id(row.get("node"))
            if (
                name_counts.get(name) != 1
                or node_id is None
                or node_id not in valid_node_rows
            ):
                invalid_devices.add(key)
                continue
            island_id = component_by_node.get(node_id, "")
            if not island_id or not _is_active_state(_row_state(dev_type, row, states)):
                continue
            device_islands[key] = island_id
            if dev_type == "HydroStorage":
                tank_keys_by_island[island_id].append(key)

    for key, left, right in active_edges:
        island_id = component_by_node.get(left, "")
        if island_id and island_id == component_by_node.get(right, ""):
            device_islands[key] = island_id

    islands = {
        island_id: HydrogenIsland(
            island_id=island_id,
            node_ids=nodes,
            tank_keys=tuple(sorted(tank_keys_by_island.get(island_id, ()))),
        )
        for island_id, nodes in sorted(island_nodes.items())
    }
    return (
        MappingProxyType(islands),
        MappingProxyType(dict(sorted(device_islands.items()))),
        tuple(sorted(invalid_devices)),
    )


def _add_undirected_edge(
    adjacency: Dict[NodeKey, list[_Edge]],
    left: NodeKey,
    right: NodeKey,
    device_key: DeviceKey,
    cost: _Cost,
) -> None:
    adjacency.setdefault(left, []).append(_Edge(right, device_key, cost))
    adjacency.setdefault(right, []).append(_Edge(left, device_key, cost))


def _build_structural_graph(parsed: _ParsedModel) -> _StructuralGraph:
    adjacency: Dict[NodeKey, list[_Edge]] = {}
    invalid_converter_nodes = set()

    for dev_type, (domain, left_field, right_field, switchlike) in (
        SAME_DOMAIN_EDGES.items()
    ):
        cost = (0, 0) if switchlike else (0, 1)
        for row in _block_rows(parsed.model, dev_type):
            dev_name = _device_name(row)
            left_id = _node_id(row.get(left_field))
            right_id = _node_id(row.get(right_field))
            if dev_name is None or left_id is None or right_id is None:
                continue
            left = (domain, left_id)
            right = (domain, right_id)
            if left not in parsed.declared_nodes or right not in parsed.declared_nodes:
                continue
            _add_undirected_edge(
                adjacency,
                left,
                right,
                (dev_type, dev_name),
                cost,
            )

    for dev_type, (left_terminal, right_terminal) in CROSS_DOMAIN_EDGES.items():
        left_domain, left_field = left_terminal
        right_domain, right_field = right_terminal
        for row in _block_rows(parsed.model, dev_type):
            dev_name = _device_name(row)
            if dev_name is None:
                continue
            left_id = _node_id(row.get(left_field))
            right_id = _node_id(row.get(right_field))
            left = (left_domain, left_id) if left_id is not None else None
            right = (right_domain, right_id) if right_id is not None else None
            left_valid = left is not None and left in parsed.declared_nodes
            right_valid = right is not None and right in parsed.declared_nodes
            if not left_valid or not right_valid:
                if left_valid:
                    invalid_converter_nodes.add(left)
                if right_valid:
                    invalid_converter_nodes.add(right)
                continue
            _add_undirected_edge(
                adjacency,
                left,
                right,
                (dev_type, dev_name),
                (1, 1),
            )

    sorted_adjacency = {
        node_key: tuple(
            sorted(
                edges,
                key=lambda edge: (
                    edge.device_key,
                    edge.neighbor,
                    edge.cost,
                ),
            )
        )
        for node_key, edges in adjacency.items()
    }
    return _StructuralGraph(
        adjacency=MappingProxyType(sorted_adjacency),
        invalid_converter_nodes=frozenset(invalid_converter_nodes),
    )


def _active_node_keys(
    parsed: _ParsedModel,
    states: Mapping[DeviceKey, _OperatingState],
) -> frozenset[NodeKey]:
    active_nodes = set()
    for node_key, row in parsed.node_rows.items():
        dev_type = f"{node_key[0]}Node"
        if _is_active_state(_row_state(dev_type, row, states)):
            active_nodes.add(node_key)
    return frozenset(active_nodes)


def _build_active_graph(
    parsed: _ParsedModel,
    structural_graph: _StructuralGraph,
    states: Mapping[DeviceKey, _OperatingState],
) -> _ActiveGraph:
    active_nodes = _active_node_keys(parsed, states)
    adjacency: Dict[NodeKey, list[_Edge]] = {}
    for node_key in sorted(active_nodes):
        for edge in structural_graph.adjacency.get(node_key, ()):
            if edge.neighbor not in active_nodes:
                continue
            if not _device_is_active(edge.device_key, parsed, states):
                continue
            adjacency.setdefault(node_key, []).append(edge)

    active_anchors: Dict[NodeKey, Tuple[_Anchor, ...]] = {}
    for node_key, anchors in parsed.anchors.items():
        if node_key not in active_nodes:
            continue
        available = tuple(
            anchor
            for anchor in anchors
            if _device_is_active(
                (anchor.busbar_type, anchor.busbar_name),
                parsed,
                states,
            )
        )
        if available:
            active_anchors[node_key] = available

    sorted_adjacency = {
        node_key: tuple(
            sorted(
                edges,
                key=lambda edge: (
                    edge.device_key,
                    edge.neighbor,
                    edge.cost,
                ),
            )
        )
        for node_key, edges in adjacency.items()
    }
    return _ActiveGraph(
        adjacency=MappingProxyType(sorted_adjacency),
        active_nodes=active_nodes,
        active_anchors=MappingProxyType(active_anchors),
    )


def _component_payload(domain: str, node_ids: Sequence[str]) -> bytes:
    return json.dumps(
        {"domain": domain, "nodes": list(node_ids)},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _component_id(domain: str, payload: bytes) -> str:
    return f"{domain}:{hashlib.sha256(payload).hexdigest()}"


def _build_active_components(active_graph: _ActiveGraph) -> _ActiveComponents:
    same_domain_neighbors: Dict[NodeKey, set[NodeKey]] = {
        node_key: set() for node_key in active_graph.active_nodes
    }
    for node_key, edges in active_graph.adjacency.items():
        for edge in edges:
            if edge.neighbor[0] == node_key[0]:
                same_domain_neighbors[node_key].add(edge.neighbor)

    node_component_ids: Dict[NodeKey, str] = {}
    nodes_by_component_id: Dict[str, Tuple[NodeKey, ...]] = {}
    payloads_by_component_id: Dict[str, bytes] = {}
    unseen = set(active_graph.active_nodes)
    while unseen:
        start = min(unseen)
        pending = [start]
        component_nodes = set()
        while pending:
            node_key = pending.pop()
            if node_key in component_nodes:
                continue
            component_nodes.add(node_key)
            unseen.discard(node_key)
            pending.extend(
                sorted(
                    same_domain_neighbors.get(node_key, ()),
                    reverse=True,
                )
            )
        ordered_nodes = tuple(sorted(component_nodes))
        domain = ordered_nodes[0][0]
        component_payload = _component_payload(
            domain,
            tuple(node_id for _, node_id in ordered_nodes),
        )
        component_id = _component_id(domain, component_payload)
        existing_payload = payloads_by_component_id.get(component_id)
        if existing_payload is not None and existing_payload != component_payload:
            raise ValueError(f"active component id collision: {component_id}")
        payloads_by_component_id[component_id] = component_payload
        nodes_by_component_id[component_id] = ordered_nodes
        for node_key in ordered_nodes:
            node_component_ids[node_key] = component_id

    return _ActiveComponents(
        node_component_ids=MappingProxyType(node_component_ids),
        nodes_by_component_id=MappingProxyType(
            dict(sorted(nodes_by_component_id.items()))
        ),
    )


def _build_domain_anchor_index(
    adjacency: Mapping[NodeKey, Tuple[_Edge, ...]],
    anchors: Mapping[NodeKey, Tuple[_Anchor, ...]],
    barrier_nodes: frozenset[NodeKey],
    target_domain: str,
) -> Mapping[NodeKey, _AnchorPath]:
    graph_nodes = set(adjacency)
    graph_nodes.update(
        edge.neighbor
        for edges in adjacency.values()
        for edge in edges
    )
    graph_nodes.difference_update(barrier_nodes)

    zero_neighbors: Dict[NodeKey, list[NodeKey]] = {
        node_key: [] for node_key in graph_nodes
    }
    for node_key in sorted(graph_nodes):
        for edge in adjacency.get(node_key, ()):
            if edge.neighbor in graph_nodes and edge.cost == (0, 0):
                zero_neighbors[node_key].append(edge.neighbor)

    component_by_node: Dict[NodeKey, int] = {}
    nodes_by_component: Dict[int, Tuple[NodeKey, ...]] = {}
    unseen = set(graph_nodes)
    while unseen:
        start = min(unseen)
        pending = [start]
        component_nodes = set()
        while pending:
            node_key = pending.pop()
            if node_key in component_nodes:
                continue
            component_nodes.add(node_key)
            unseen.discard(node_key)
            pending.extend(
                sorted(zero_neighbors.get(node_key, ()), reverse=True)
            )
        component_id = len(nodes_by_component)
        ordered_nodes = tuple(sorted(component_nodes))
        nodes_by_component[component_id] = ordered_nodes
        for node_key in ordered_nodes:
            component_by_node[node_key] = component_id

    portals_by_component: Dict[int, Tuple[Tuple[NodeKey, _Edge], ...]] = {}
    internal_edges: Dict[NodeKey, Tuple[_Edge, ...]] = {}
    for component_id, component_nodes in nodes_by_component.items():
        portals = []
        for node_key in component_nodes:
            internal = []
            for edge in adjacency.get(node_key, ()):
                if component_by_node.get(edge.neighbor) == component_id:
                    if edge.cost == (0, 0):
                        internal.append(edge)
                    continue
                portals.append((node_key, edge))
            internal_edges[node_key] = tuple(
                sorted(
                    internal,
                    key=lambda edge: (edge.device_key, edge.neighbor),
                )
            )
        portals_by_component[component_id] = tuple(
            sorted(
                portals,
                key=lambda item: (
                    item[0],
                    item[1].device_key,
                    item[1].neighbor,
                    item[1].cost,
                ),
            )
        )

    def extend_objective(
        objective: _AnchorObjective,
        edge_cost: _Cost,
    ) -> _AnchorObjective:
        return _AnchorObjective(
            cost=(
                objective.cost[0] + edge_cost[0],
                objective.cost[1] + edge_cost[1],
            ),
            busbar_type=objective.busbar_type,
            busbar_name=objective.busbar_name,
            busbar_node=objective.busbar_node,
        )

    component_objectives: Dict[int, _AnchorObjective] = {}
    queue: list[Tuple[Tuple[object, ...], int]] = []

    def update_objective(
        component_id: int,
        candidate: _AnchorObjective,
    ) -> None:
        current = component_objectives.get(component_id)
        if current is not None and current.rank() <= candidate.rank():
            return
        component_objectives[component_id] = candidate
        heapq.heappush(queue, (candidate.rank(), component_id))

    for component_id, portals in portals_by_component.items():
        for _, edge in portals:
            if edge.neighbor not in barrier_nodes:
                continue
            for anchor in anchors.get(edge.neighbor, ()):
                if anchor.domain != target_domain:
                    continue
                update_objective(
                    component_id,
                    _AnchorObjective(
                        cost=edge.cost,
                        busbar_type=anchor.busbar_type,
                        busbar_name=anchor.busbar_name,
                        busbar_node=anchor.busbar_node,
                    ),
                )

    while queue:
        objective_rank, component_id = heapq.heappop(queue)
        objective = component_objectives.get(component_id)
        if objective is None or objective.rank() != objective_rank:
            continue
        for _, edge in portals_by_component.get(component_id, ()):
            if edge.neighbor in barrier_nodes:
                continue
            neighbor_component = component_by_node.get(edge.neighbor)
            if neighbor_component is None or neighbor_component == component_id:
                continue
            update_objective(
                neighbor_component,
                extend_objective(objective, edge.cost),
            )

    indexed_paths: Dict[NodeKey, _AnchorPath] = {}
    for node_key in sorted(barrier_nodes):
        matching = tuple(
            anchor
            for anchor in anchors.get(node_key, ())
            if anchor.domain == target_domain
        )
        if not matching:
            continue
        anchor = min(
            matching,
            key=lambda item: (
                item.busbar_type,
                item.busbar_name,
                item.busbar_node,
            ),
        )
        indexed_paths[node_key] = _AnchorPath(
            cost=(0, 0),
            busbar_type=anchor.busbar_type,
            busbar_name=anchor.busbar_name,
            busbar_node=anchor.busbar_node,
            path=(),
        )

    def can_reach_exit(
        start: NodeKey,
        blocked: frozenset[NodeKey],
        exit_nodes: frozenset[NodeKey],
    ) -> bool:
        pending = [start]
        seen = set(blocked)
        while pending:
            node_key = pending.pop()
            if node_key in seen:
                continue
            if node_key in exit_nodes:
                return True
            seen.add(node_key)
            pending.extend(
                edge.neighbor
                for edge in reversed(internal_edges.get(node_key, ()))
                if edge.neighbor not in seen
            )
        return False

    def canonical_path(
        source: NodeKey,
        objective: _AnchorObjective,
        exits: Mapping[NodeKey, Tuple[_AnchorPath, ...]],
    ) -> _AnchorPath | None:
        exit_nodes = frozenset(exits)
        current = source
        visited = {source}
        prefix: list[DeviceKey] = []
        while True:
            actions = []
            for option in exits.get(current, ()):
                if option.path:
                    actions.append(
                        (
                            (option.path[0], 0, option.path),
                            "exit",
                            option,
                        )
                    )
            blocked = frozenset(visited)
            for edge in internal_edges.get(current, ()):
                if edge.neighbor in visited:
                    continue
                if not can_reach_exit(edge.neighbor, blocked, exit_nodes):
                    continue
                actions.append(
                    (
                        (edge.device_key, 1, edge.neighbor),
                        "edge",
                        edge,
                    )
                )
            if not actions:
                return None
            _, action_type, payload = min(actions, key=lambda item: item[0])
            if action_type == "exit":
                option = payload
                return _AnchorPath(
                    cost=objective.cost,
                    busbar_type=option.busbar_type,
                    busbar_name=option.busbar_name,
                    busbar_node=option.busbar_node,
                    path=tuple(prefix) + option.path,
                )
            edge = payload
            prefix.append(edge.device_key)
            current = edge.neighbor
            visited.add(current)

    ordered_components = sorted(
        component_objectives,
        key=lambda component_id: (
            component_objectives[component_id].rank(),
            component_id,
        ),
    )
    for component_id in ordered_components:
        objective = component_objectives[component_id]
        exit_candidates: Dict[NodeKey, list[_AnchorPath]] = {}
        for inside_node, edge in portals_by_component.get(component_id, ()):
            if edge.neighbor in barrier_nodes:
                for anchor in anchors.get(edge.neighbor, ()):
                    if anchor.domain != target_domain:
                        continue
                    candidate_objective = _AnchorObjective(
                        cost=edge.cost,
                        busbar_type=anchor.busbar_type,
                        busbar_name=anchor.busbar_name,
                        busbar_node=anchor.busbar_node,
                    )
                    if candidate_objective != objective:
                        continue
                    exit_candidates.setdefault(inside_node, []).append(
                        _AnchorPath(
                            cost=objective.cost,
                            busbar_type=anchor.busbar_type,
                            busbar_name=anchor.busbar_name,
                            busbar_node=anchor.busbar_node,
                            path=(edge.device_key,),
                        )
                    )
                continue

            neighbor_component = component_by_node.get(edge.neighbor)
            neighbor_objective = component_objectives.get(neighbor_component)
            neighbor_path = indexed_paths.get(edge.neighbor)
            if neighbor_objective is None or neighbor_path is None:
                continue
            if extend_objective(neighbor_objective, edge.cost) != objective:
                continue
            exit_candidates.setdefault(inside_node, []).append(
                _AnchorPath(
                    cost=objective.cost,
                    busbar_type=neighbor_path.busbar_type,
                    busbar_name=neighbor_path.busbar_name,
                    busbar_node=neighbor_path.busbar_node,
                    path=(edge.device_key,) + neighbor_path.path,
                )
            )

        exits = {
            node_key: tuple(sorted(set(options), key=lambda item: item.rank()))
            for node_key, options in exit_candidates.items()
        }
        for node_key in nodes_by_component[component_id]:
            path = canonical_path(node_key, objective, exits)
            if path is not None:
                indexed_paths[node_key] = path

    return MappingProxyType(dict(sorted(indexed_paths.items())))


def _build_reverse_anchor_indexes(
    adjacency: Mapping[NodeKey, Tuple[_Edge, ...]],
    anchors: Mapping[NodeKey, Tuple[_Anchor, ...]],
    barrier_nodes: Sequence[NodeKey],
) -> Mapping[str, Mapping[NodeKey, _AnchorPath]]:
    locked_nodes = frozenset(barrier_nodes)
    return MappingProxyType(
        {
            domain: _build_domain_anchor_index(
                adjacency,
                anchors,
                locked_nodes,
                domain,
            )
            for domain in ("AC", "DC")
        }
    )


def _anchor_paths_for_node(
    indexes: Mapping[str, Mapping[NodeKey, _AnchorPath]],
    node_key: NodeKey,
) -> Mapping[str, _AnchorPath]:
    return MappingProxyType(
        {
            domain: anchor_path
            for domain in ("AC", "DC")
            if (anchor_path := indexes.get(domain, {}).get(node_key)) is not None
        }
    )


def _invalid_converter_reachable_nodes(
    graph: _StructuralGraph,
    anchors: Mapping[NodeKey, Tuple[_Anchor, ...]],
) -> frozenset[NodeKey]:
    barrier_nodes = frozenset(anchors)
    pending = sorted(
        graph.invalid_converter_nodes - barrier_nodes,
        reverse=True,
    )
    reachable = set()
    while pending:
        node_key = pending.pop()
        if node_key in reachable or node_key in barrier_nodes:
            continue
        reachable.add(node_key)
        pending.extend(
            edge.neighbor
            for edge in reversed(graph.adjacency.get(node_key, ()))
            if edge.neighbor not in reachable
            and edge.neighbor not in barrier_nodes
        )
    return frozenset(reachable)


def _active_ac_grid_component_ids(
    active_graph: _ActiveGraph,
    components: _ActiveComponents,
) -> frozenset[str]:
    component_ids = set()
    for node_key, anchors in active_graph.active_anchors.items():
        if not any(anchor.domain == "AC" for anchor in anchors):
            continue
        component_id = components.node_component_ids.get(node_key)
        if component_id is not None:
            component_ids.add(component_id)
    return frozenset(component_ids)


def _dc_transfer_groups(
    parsed: _ParsedModel,
    states: Mapping[DeviceKey, _OperatingState],
    active_graph: _ActiveGraph,
    components: _ActiveComponents,
) -> Mapping[str, DcTransferGroup]:
    converter_keys: Dict[str, set[DeviceKey]] = {}
    ac_component_ids: Dict[str, set[str]] = {}
    ac_grid_components = _active_ac_grid_component_ids(
        active_graph,
        components,
    )

    converter_rows = sorted(
        (
            (converter_type, row)
            for converter_type in _AC_DC_CONVERTER_TYPES
            for row in _block_rows(parsed.model, converter_type)
        ),
        key=lambda item: (
            item[0],
            _device_name(item[1]) or "",
            _row_rank(item[1]),
        ),
    )
    for converter_type, row in converter_rows:
        dev_name = _device_name(row)
        dc_node_id = _node_id(row.get("dc_node"))
        ac_node_id = _node_id(row.get("ac_node"))
        if dev_name is None or dc_node_id is None or ac_node_id is None:
            continue
        device_key = (converter_type, dev_name)
        dc_node = ("DC", dc_node_id)
        ac_node = ("AC", ac_node_id)
        if (
            dc_node not in active_graph.active_nodes
            or ac_node not in active_graph.active_nodes
            or not _device_is_active(device_key, parsed, states)
        ):
            continue
        dc_component_id = components.node_component_ids.get(dc_node)
        ac_component_id = components.node_component_ids.get(ac_node)
        if (
            dc_component_id is None
            or ac_component_id is None
            or ac_component_id not in ac_grid_components
        ):
            continue
        converter_keys.setdefault(dc_component_id, set()).add(device_key)
        ac_component_ids.setdefault(dc_component_id, set()).add(ac_component_id)

    groups: Dict[str, DcTransferGroup] = {}
    for component_id, nodes in components.nodes_by_component_id.items():
        if not component_id.startswith("DC:"):
            continue
        groups[component_id] = DcTransferGroup(
            group_id=component_id,
            dc_nodes=tuple(sorted(node_id for _, node_id in nodes)),
            converter_keys=tuple(sorted(converter_keys.get(component_id, ()))),
            ac_component_ids=tuple(
                sorted(ac_component_ids.get(component_id, ()))
            ),
        )
    return MappingProxyType(dict(sorted(groups.items())))


def _active_converter_component_ids(
    parsed: _ParsedModel,
    states: Mapping[DeviceKey, _OperatingState],
    active_graph: _ActiveGraph,
    components: _ActiveComponents,
) -> Mapping[DeviceKey, Tuple[str, str]]:
    endpoints: Dict[DeviceKey, Tuple[str, str]] = {}
    converter_rows = sorted(
        (
            (converter_type, row)
            for converter_type in _AC_DC_CONVERTER_TYPES
            for row in _block_rows(parsed.model, converter_type)
        ),
        key=lambda item: (
            item[0],
            _device_name(item[1]) or "",
            _row_rank(item[1]),
        ),
    )
    for converter_type, row in converter_rows:
        dev_name = _device_name(row)
        ac_node_id = _node_id(row.get("ac_node"))
        dc_node_id = _node_id(row.get("dc_node"))
        if dev_name is None or ac_node_id is None or dc_node_id is None:
            continue
        device_key = (converter_type, dev_name)
        ac_node = ("AC", ac_node_id)
        dc_node = ("DC", dc_node_id)
        if (
            ac_node not in active_graph.active_nodes
            or dc_node not in active_graph.active_nodes
            or not _device_is_active(device_key, parsed, states)
        ):
            continue
        ac_component_id = components.node_component_ids.get(ac_node)
        dc_component_id = components.node_component_ids.get(dc_node)
        if ac_component_id and dc_component_id:
            endpoints[device_key] = (ac_component_id, dc_component_id)
    return MappingProxyType(dict(sorted(endpoints.items())))


def _empty_connection(resource: ResourceRef, connection_side: str) -> ResourceConnection:
    return ResourceConnection(
        technology=resource.technology,
        dev_type=resource.dev_type,
        dev_name=resource.dev_name,
        connection_side=connection_side,
        actively_connected=False,
        topology_status_label=_STATUS_LABELS[connection_side],
    )


def _format_connection(
    resource: ResourceRef,
    anchor_paths: Mapping[str, _AnchorPath],
) -> ResourceConnection:
    ac_path = anchor_paths.get("AC")
    dc_path = anchor_paths.get("DC")
    if ac_path is None and dc_path is None:
        return _empty_connection(resource, "UNRESOLVED")
    if ac_path is not None and dc_path is not None and ac_path.cost == dc_path.cost:
        return _empty_connection(resource, "AMBIGUOUS")

    if ac_path is None:
        connection_side = "DC"
        chosen = dc_path
    elif dc_path is None or ac_path.cost < dc_path.cost:
        connection_side = "AC"
        chosen = ac_path
    else:
        connection_side = "DC"
        chosen = dc_path

    if chosen is None:
        return _empty_connection(resource, "UNRESOLVED")
    converter_path = tuple(
        device_key
        for device_key in chosen.path
        if device_key[0] in _CONVERTER_TYPES
    )
    return ResourceConnection(
        technology=resource.technology,
        dev_type=resource.dev_type,
        dev_name=resource.dev_name,
        connection_side=connection_side,
        actively_connected=True,
        busbar_type=chosen.busbar_type,
        busbar_name=chosen.busbar_name,
        busbar_node=chosen.busbar_node,
        structural_path=chosen.path,
        active_path=chosen.path,
        converter_path=converter_path,
        topology_status_label=_STATUS_LABELS[connection_side],
    )


def _resolve_resource(
    resource: ResourceRef,
    parsed: _ParsedModel,
    anchor_indexes: Mapping[str, Mapping[NodeKey, _AnchorPath]],
    invalid_converter_nodes: frozenset[NodeKey],
) -> ResourceConnection:
    terminal_spec = RESOURCE_TERMINALS.get(resource.dev_type)
    resource_row = parsed.resource_rows.get((resource.dev_type, resource.dev_name))
    if terminal_spec is None or resource_row is None:
        return _empty_connection(resource, "INVALID")

    domain, terminal_field = terminal_spec
    terminal_id = _node_id(resource_row.get(terminal_field))
    terminal = (domain, terminal_id) if terminal_id is not None else None
    if terminal is None or terminal not in parsed.declared_nodes:
        return _empty_connection(resource, "INVALID")

    anchor_paths = _anchor_paths_for_node(anchor_indexes, terminal)
    if anchor_paths:
        return _format_connection(resource, anchor_paths)
    if terminal in invalid_converter_nodes:
        return _empty_connection(resource, "INVALID")
    return _format_connection(resource, anchor_paths)


def _resource_terminal(
    resource: ResourceRef,
    parsed: _ParsedModel,
) -> NodeKey | None:
    terminal_spec = RESOURCE_TERMINALS.get(resource.dev_type)
    resource_row = parsed.resource_rows.get((resource.dev_type, resource.dev_name))
    if terminal_spec is None or resource_row is None:
        return None
    domain, terminal_field = terminal_spec
    terminal_id = _node_id(resource_row.get(terminal_field))
    terminal = (domain, terminal_id) if terminal_id is not None else None
    if terminal not in parsed.declared_nodes:
        return None
    return terminal


def _apply_active_topology(
    resource: ResourceRef,
    connection: ResourceConnection,
    parsed: _ParsedModel,
    states: Mapping[DeviceKey, _OperatingState],
    active_graph: _ActiveGraph,
    active_anchor_indexes: Mapping[str, Mapping[NodeKey, _AnchorPath]],
    components: _ActiveComponents,
) -> ResourceConnection:
    if connection.connection_side not in {"AC", "DC"}:
        return replace(
            connection,
            actively_connected=False,
            active_path=(),
            grid_component_id="",
            dc_transfer_group_id="",
        )

    device_key = (resource.dev_type, resource.dev_name)
    terminal = _resource_terminal(resource, parsed)
    resource_active = _device_is_active(device_key, parsed, states)
    terminal_active = terminal in active_graph.active_nodes if terminal else False
    dc_transfer_group_id = ""
    if (
        connection.connection_side == "DC"
        and resource_active
        and terminal_active
        and terminal is not None
        and terminal[0] == "DC"
    ):
        dc_transfer_group_id = components.node_component_ids.get(terminal, "")

    if not resource_active or not terminal_active or terminal is None:
        return replace(
            connection,
            actively_connected=False,
            active_path=(),
            grid_component_id="",
            dc_transfer_group_id=dc_transfer_group_id,
        )

    active_anchor = active_anchor_indexes.get(
        connection.connection_side,
        {},
    ).get(terminal)
    if active_anchor is None:
        return replace(
            connection,
            actively_connected=False,
            active_path=(),
            grid_component_id="",
            dc_transfer_group_id=dc_transfer_group_id,
        )

    anchor_node = (connection.connection_side, active_anchor.busbar_node)
    grid_component_id = components.node_component_ids.get(anchor_node, "")
    if connection.connection_side == "DC" and terminal[0] != "DC":
        dc_transfer_group_id = grid_component_id
    return replace(
        connection,
        actively_connected=True,
        active_path=active_anchor.path,
        grid_component_id=grid_component_id,
        dc_transfer_group_id=dc_transfer_group_id,
    )


_STATIC_CONTEXT_CACHE: Dict[Any, ResourceTopologyStaticContext] = {}
_STATIC_CONTEXT_CACHE_MAX = 16
_RESOLVED_TOPOLOGY_CACHE: Dict[Any, ResourceTopology] = {}
_RESOLVED_TOPOLOGY_CACHE_MAX = 32


def _topology_static_cache_key(snapshot: Mapping[str, object]) -> Optional[Tuple[Any, ...]]:
    """根据静态模型定义签名生成缓存键，模型定义未变化时复用静态拓扑图与锚点索引。"""
    model = snapshot.get("model")
    static_meta = snapshot.get("static_meta")
    device_params = snapshot.get("device_parameters")
    definitions = snapshot.get("definitions")
    model_id = model.get("id") if (type(model) is dict or isinstance(model, Mapping)) else None
    def_rev = (
        static_meta.get("definition_revision")
        if (type(static_meta) is dict or isinstance(static_meta, Mapping))
        else None
    )
    if def_rev is None and (type(definitions) is dict or isinstance(definitions, Mapping)):
        def_rev = definitions.get("revision")
    if model_id is None and def_rev is None:
        return None
    blocks = None
    if (type(definitions) is dict or isinstance(definitions, Mapping)):
        model_def = definitions.get("model")
        if (type(model_def) is dict or isinstance(model_def, Mapping)):
            blocks = model_def
    if blocks is None and (type(device_params) is dict or isinstance(device_params, Mapping)):
        blocks = device_params.get("blocks") if isinstance(device_params.get("blocks"), Mapping) else device_params
    if isinstance(blocks, Mapping):
        sig_items = []
        for name, block in sorted(blocks.items()):
            rows = block.get("rows") if isinstance(block, Mapping) else block
            if isinstance(rows, (list, tuple)):
                if def_rev is not None:
                    sig_items.append((name, len(rows)))
                else:
                    sig_items.append((name, len(rows), id(rows)))
        block_sig = tuple(sig_items)
    else:
        block_sig = ()
    return (str(model_id or ""), def_rev, block_sig)


def prepare_resource_topology_static_context(
    snapshot: Mapping[str, object],
) -> ResourceTopologyStaticContext:
    """Build topology data that changes only when model definitions change."""

    cache_key = _topology_static_cache_key(snapshot)
    if cache_key is not None:
        cached = _STATIC_CONTEXT_CACHE.get(cache_key)
        if cached is not None:
            return cached

    parsed = _parse_model(snapshot)
    graph = _build_structural_graph(parsed)
    structural_anchor_indexes = _build_reverse_anchor_indexes(
        graph.adjacency,
        parsed.anchors,
        parsed.anchors,
    )
    invalid_converter_nodes = _invalid_converter_reachable_nodes(
        graph,
        parsed.anchors,
    )
    context = ResourceTopologyStaticContext(
        parsed=parsed,
        graph=graph,
        structural_anchor_indexes=MappingProxyType(
            {
                domain: MappingProxyType(dict(index))
                for domain, index in structural_anchor_indexes.items()
            }
        ),
        invalid_converter_nodes=invalid_converter_nodes,
    )
    if cache_key is not None:
        if len(_STATIC_CONTEXT_CACHE) >= _STATIC_CONTEXT_CACHE_MAX and cache_key not in _STATIC_CONTEXT_CACHE:
            _STATIC_CONTEXT_CACHE.pop(next(iter(_STATIC_CONTEXT_CACHE)))
        _STATIC_CONTEXT_CACHE[cache_key] = context
    return context


def resolve_resource_topology(
    snapshot: Mapping[str, object],
    resources: Sequence[ResourceRef],
    *,
    static_context: ResourceTopologyStaticContext | None = None,
) -> ResourceTopology:
    context = static_context or prepare_resource_topology_static_context(snapshot)
    parsed = context.parsed
    graph = context.graph
    structural_anchor_indexes = context.structural_anchor_indexes
    invalid_converter_nodes = context.invalid_converter_nodes
    states = _operating_states(snapshot, parsed)
    resources_tuple = tuple(resources)
    # 开关与设备运行状态未变化时直接复用不可变 ResourceTopology，避免每帧重算整张拓扑图与锚点索引
    state_sig = tuple(
        (key, st.run_stat, st.status, st.dead_island, st.mode)
        for key, st in states.items()
    )
    resolved_cache_key = (id(context), state_sig, resources_tuple)
    cached_topology = _RESOLVED_TOPOLOGY_CACHE.get(resolved_cache_key)
    if cached_topology is not None:
        return cached_topology

    active_graph = _build_active_graph(parsed, graph, states)
    active_anchor_indexes = _build_reverse_anchor_indexes(
        active_graph.adjacency,
        active_graph.active_anchors,
        parsed.anchors,
    )
    components = _build_active_components(active_graph)
    dc_transfer_groups = _dc_transfer_groups(
        parsed,
        states,
        active_graph,
        components,
    )
    converter_component_ids = _active_converter_component_ids(
        parsed,
        states,
        active_graph,
        components,
    )
    (
        hydrogen_islands,
        hydrogen_device_island_ids,
        hydrogen_invalid_devices,
    ) = _hydrogen_topology(parsed, states)
    device_component_ids: Dict[DeviceKey, str] = {}
    for device_key in parsed.resource_rows:
        resource = ResourceRef(
            technology="",
            dev_type=device_key[0],
            dev_name=device_key[1],
        )
        terminal = _resource_terminal(resource, parsed)
        if terminal is None:
            continue
        component_id = components.node_component_ids.get(terminal, "")
        if component_id:
            device_component_ids[device_key] = component_id
    resolved: Dict[DeviceKey, ResourceConnection] = {}
    for resource in resources_tuple:
        device_key = (resource.dev_type, resource.dev_name)
        structural_connection = _resolve_resource(
            resource,
            parsed,
            structural_anchor_indexes,
            invalid_converter_nodes,
        )
        resolved[device_key] = _apply_active_topology(
            resource,
            structural_connection,
            parsed,
            states,
            active_graph,
            active_anchor_indexes,
            components,
        )
    topology_result = ResourceTopology(
        resources=MappingProxyType(resolved),
        dc_transfer_groups=dc_transfer_groups,
        device_component_ids=MappingProxyType(device_component_ids),
        converter_component_ids=converter_component_ids,
        hydrogen_islands=hydrogen_islands,
        hydrogen_device_island_ids=hydrogen_device_island_ids,
        hydrogen_invalid_devices=hydrogen_invalid_devices,
    )
    if (
        len(_RESOLVED_TOPOLOGY_CACHE) >= _RESOLVED_TOPOLOGY_CACHE_MAX
        and resolved_cache_key not in _RESOLVED_TOPOLOGY_CACHE
    ):
        _RESOLVED_TOPOLOGY_CACHE.pop(next(iter(_RESOLVED_TOPOLOGY_CACHE)))
    _RESOLVED_TOPOLOGY_CACHE[resolved_cache_key] = topology_result
    return topology_result
