"""병력·차량·물자의 실제 소유 위치를 보존하는 지속 상태."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import random


RESOURCE_TYPES = ("supplies", "ammunition", "repair_parts", "night_gear")
FOOT_OPERATIONS = frozenset({"qrf", "withdrawal"})
TROOP_TRANSPORTS = frozenset({"redeployment", "motor_qrf", "recapture"})
QRF_OPERATIONS = frozenset({"qrf", "motor_qrf"})
TERMINAL_PHASES = frozenset({"completed", "cancelled", "destroyed"})
RULES_VERSION = 1
RULE_KEYS = {"planning_period_s", "consumption_period_s", "supplies_per_soldier",
             "loading_s", "unloading_s", "turnaround_s", "external_departure_interval_s",
             "external_cargo_limit", "escort_soldiers", "provisions_per_vehicle",
             "road_cost_per_vehicle", "minimum_export_batch", "export_provision_buffer"}
RECAPTURE_RULES = {"recapture_delay_s", "recapture_min_troops", "recapture_supplies", "recapture_work_s"}


def stock(**values: int) -> dict[str, int]:
    return {name: values.get(name, 0) for name in RESOURCE_TYPES}


@dataclass
class Position:
    x: float
    y: float
    floor: int = 0


@dataclass
class Node:
    id: str
    position: Position


@dataclass
class Road:
    id: str
    start: str
    end: str
    length_m: float
    blocked: bool = False


@dataclass
class Region:
    id: str
    facility_ids: list[str]
    minimum_garrison: int
    owner: str = "enemy"
    importance: int = 1
    weak_since: int | None = None
    withdrawal_started_at: int | None = None
    bounds: list[float] | None = None
    liberated_at: int | None = None
    recapture_operation_id: str | None = None

    @property
    def control_state(self):
        if self.owner == "player":
            return "reoccupying" if self.recapture_operation_id else "liberated"
        if self.withdrawal_started_at is not None:
            return "withdrawing"
        return "unstable" if self.weak_since is not None else "occupied"


@dataclass
class Facility:
    id: str
    region_id: str
    node_id: str
    capabilities: list[str]
    inventory: dict[str, int]
    minimum_stock: dict[str, int]
    target_stock: dict[str, int]
    damage: int = 0
    relay_disabled: bool = False
    commander_lost: bool = False
    watch_disabled: bool = False
    staffing_target: int = 0


@dataclass
class Unit:
    id: str
    soldiers: int
    node_id: str | None
    faction: str = "enemy"
    operation_id: str | None = None
    status: str = "available"
    losses: int = 0
    position: Position | None = None
    can_escort: bool = True
    mobile: bool = False
    night_kits: int = 0


@dataclass
class Vehicle:
    id: str
    node_id: str | None
    capacity: int
    speed_mps: float
    operation_id: str | None = None
    status: str = "available"
    position: Position | None = None
    troop_seats: int = 0
    profile: str = "truck"


@dataclass
class ExternalSource:
    id: str
    node_id: str
    inventory: dict[str, int]
    mode: str = "finite"
    next_departure: int = 0
    minimum_garrison: int = 0


@dataclass
class ExternalDemand:
    node_id: str
    cargo: dict[str, int]
    period_s: int
    collection_facility_id: str
    outstanding: dict[str, int] = field(default_factory=stock)
    delivered: dict[str, int] = field(default_factory=stock)


@dataclass
class Reservation:
    operation_id: str
    owner_id: str
    cargo: dict[str, int]
    provisions: dict[str, int]


@dataclass
class Operation:
    id: str
    reason: str
    kind: str
    origin_id: str
    destination_id: str
    home_node: str
    destination_node: str
    vehicle_ids: list[str]
    unit_ids: list[str]
    created_at: int
    phase: str = "loading"
    cargo: dict[str, int] = field(default_factory=stock)
    provisions: dict[str, int] = field(default_factory=stock)
    route: list[str] = field(default_factory=list)
    edge_index: int = 0
    progress_m: float = 0.0
    reversing: bool = False
    edge_paid: bool = False
    known_blocked: list[str] = field(default_factory=list)
    waiting_reason: str = ""
    departed_at: int | None = None
    delivered_at: int | None = None
    completed_at: int | None = None
    report_xy: list[float] | None = None
    report_radius_m: float = 0.0
    operating_distance_m: float = 0.0


@dataclass(order=True)
class Event:
    time: int
    priority: int
    sequence: int
    kind: str = field(compare=False)
    operation_id: str | None = field(default=None, compare=False)


@dataclass
class Ledger:
    initial: dict[str, int] = field(default_factory=stock)
    imported: dict[str, int] = field(default_factory=stock)
    consumed: dict[str, int] = field(default_factory=stock)
    destroyed: dict[str, int] = field(default_factory=stock)
    delivered: dict[str, int] = field(default_factory=stock)
    captured: dict[str, int] = field(default_factory=stock)
    returned_external: dict[str, int] = field(default_factory=stock)


@dataclass
class CampaignState:
    seed: int
    nodes: dict[str, Node]
    roads: dict[str, Road]
    regions: dict[str, Region]
    facilities: dict[str, Facility]
    units: dict[str, Unit]
    vehicles: dict[str, Vehicle]
    source: ExternalSource
    demand: ExternalDemand
    rules: dict[str, int]
    world_time: int = 0
    rules_version: int = RULES_VERSION
    next_id: int = 1
    next_sequence: int = 0
    rng_state: tuple = ()
    started: bool = False
    completed_at: int | None = None
    operations: dict[str, Operation] = field(default_factory=dict)
    reservations: dict[str, Reservation] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    ledger: Ledger = field(default_factory=Ledger)
    player_stock: dict[str, int] = field(default_factory=stock)
    history: list[dict] = field(default_factory=list)
    initial_soldiers: int = 0
    initial_vehicle_ids: list[str] = field(default_factory=list)
    resource_priority: list[str] = field(default_factory=lambda: list(RESOURCE_TYPES))
    repair_requests: dict[str, int] = field(default_factory=dict)

    def _index_operations(self):
        if (getattr(self, "_indexed_operations", None) is not self.operations
                or self._indexed_count != len(self.operations)):
            self._indexed_operations = self.operations
            self._indexed_count = len(self.operations)
            self._active_operations = {}
            self._operations_by_kind = {}
            for key, operation in self.operations.items():
                if operation.phase not in TERMINAL_PHASES:
                    self._active_operations[key] = operation
                self._operations_by_kind.setdefault(operation.kind, []).append(operation)

    def _active_operation_table(self):
        self._index_operations()
        return self._active_operations

    def active_operations(self):
        return self._active_operation_table().values()

    def operations_of_kind(self, kind):
        self._index_operations()
        return self._operations_by_kind.get(kind, ())

    def add_operation(self, operation):
        self._index_operations()
        self.operations[operation.id] = operation
        self._indexed_count += 1
        self._active_operations[operation.id] = operation
        self._operations_by_kind.setdefault(operation.kind, []).append(operation)

    def end_operation(self, operation, phase):
        self._index_operations()
        operation.phase, operation.completed_at = phase, self.world_time
        self._active_operations.pop(operation.id, None)

    def new_id(self) -> str:
        result = f"operation_{self.next_id}"
        self.next_id += 1
        return result

    def choose(self, candidates: list[str]) -> str:
        # 화면·월드 생성의 난수 소비와 캠페인 난수를 분리한다.
        generator = random.Random()
        generator.setstate(self.rng_state)
        result = generator.choice(sorted(candidates))
        self.rng_state = generator.getstate()
        return result

    def record(self, kind: str, **details) -> None:
        self.history.append({"time": self.world_time, "kind": kind, **details})


def validate_state(state: CampaignState, *, include_history=True) -> None:
    """입력·저장 파일의 잘못된 참조와 음수 자원을 즉시 거부한다."""
    def require(condition: bool, message: str) -> None:
        if not condition:
            raise ValueError(message)

    require(state.source.mode in {"finite", "infinite"}, "잘못된 외부 지원 모드")
    require(type(state.world_time) is int and state.world_time >= 0, "잘못된 세계 시각")
    if state.completed_at is not None:
        require(type(state.completed_at) is int and state.completed_at == state.world_time
                and bool(state.regions) and all(region.owner == "player" for region in state.regions.values()),
                "캠페인 종료 판정과 지역 소유권 불일치")
    require(type(state.seed) is int and type(state.started) is bool, "잘못된 시드·시작 상태")
    require(type(state.rules_version) is int and state.rules_version == RULES_VERSION,
            "지원하지 않는 규칙 버전")
    require(type(state.next_id) is int and state.next_id > 0, "잘못된 ID 발급 상태")
    require(type(state.next_sequence) is int and state.next_sequence >= 0, "잘못된 사건 순번")
    require(type(state.initial_soldiers) is int and state.initial_soldiers >= 0, "잘못된 초기 병력")
    require(type(state.source.next_departure) is int and state.source.next_departure >= 0,
            "잘못된 외부 출발 시각")
    require(type(state.source.minimum_garrison) is int and state.source.minimum_garrison >= 0,
            "잘못된 외부 최소 주둔량")
    random.Random().setstate(state.rng_state)
    require(len(state.resource_priority) == len(RESOURCE_TYPES)
            and set(state.resource_priority) == set(RESOURCE_TYPES), "잘못된 자원 우선순위")
    require(state.source.node_id in state.nodes, "외부 공급원 노드 누락")
    require(state.demand.node_id in state.nodes, "외부 출하 노드 누락")
    require(state.demand.collection_facility_id in state.facilities, "집적 창고 누락")
    require(type(state.demand.period_s) is int and state.demand.period_s > 0, "잘못된 출하 주기")
    for mapping in (state.nodes, state.roads, state.regions, state.facilities, state.units, state.vehicles):
        require(all(key == item.id for key, item in mapping.items()), "ID와 키 불일치")
    operations = state.operations if include_history else state._active_operation_table()
    require(all(key == operation.id for key, operation in operations.items()), "ID와 키 불일치")
    positions = [node.position for node in state.nodes.values()]
    positions.extend(asset.position for asset in (*state.units.values(), *state.vehicles.values())
                     if asset.position is not None)
    for point in positions:
        require(isinstance(point.x, (int, float)) and math.isfinite(point.x)
                and isinstance(point.y, (int, float)) and math.isfinite(point.y)
                and type(point.floor) is int, "잘못된 좌표")
    for road in state.roads.values():
        require(road.start in state.nodes and road.end in state.nodes, "도로 노드 누락")
        require(math.isfinite(road.length_m) and road.length_m > 0
                and road.start != road.end and type(road.blocked) is bool, "잘못된 도로 상태")
    pairs = {frozenset((road.start, road.end)): road for road in state.roads.values()}
    require(len(pairs) == len(state.roads), "중복 도로 연결")
    for region in state.regions.values():
        require(type(region.minimum_garrison) is int and region.minimum_garrison >= 0,
                "잘못된 최소 주둔량")
        require(region.owner in {"enemy", "player"}, "잘못된 지역 소유 진영")
        for time in (region.weak_since, region.withdrawal_started_at, region.liberated_at):
            require(time is None or (type(time) is int and 0 <= time <= state.world_time), "잘못된 지역 판정 시각")
        if region.bounds is not None:
            require(len(region.bounds) == 4 and all(math.isfinite(axis) for axis in region.bounds)
                    and min(region.bounds[2:]) > 0, "잘못된 지역 경계")
        require(region.liberated_at is None or region.owner == "player", "해방 시각과 소유권 불일치")
        if region.recapture_operation_id is not None:
            op = state.operations.get(region.recapture_operation_id)
            require(region.owner == "player" and op is not None and op.kind == "recapture"
                    and op.phase == "working" and op.destination_id in region.facility_ids,
                    "탈환 작전과 거점 상태 불일치")
        if region.withdrawal_started_at is not None:
            require(region.owner == "enemy" and region.weak_since is not None
                    and region.weak_since <= region.withdrawal_started_at, "잘못된 철수 상태")
        require(len(set(region.facility_ids)) == len(region.facility_ids), "시설 중복 참조")
        require(all(fid in state.facilities and state.facilities[fid].region_id == region.id
                    for fid in region.facility_ids), "지역 시설 참조 오류")
    inventories = [state.source.inventory, state.player_stock, state.demand.cargo,
                   state.demand.outstanding, state.demand.delivered]
    for facility in state.facilities.values():
        require(facility.region_id in state.regions, "시설 지역 누락")
        require(facility.id in state.regions[facility.region_id].facility_ids, "시설 역참조 누락")
        require(facility.node_id in state.nodes, "시설 노드 누락")
        require(type(facility.damage) is int and 0 <= facility.damage <= 100, "잘못된 시설 피해")
        require(type(facility.staffing_target) is int and facility.staffing_target >= 0, "잘못된 주둔 목표")
        require(all(type(value) is bool for value in
                    (facility.relay_disabled, facility.commander_lost, facility.watch_disabled)),
                "잘못된 시설 부속 목표 상태")
        require(all(facility.target_stock[name] >= facility.minimum_stock[name]
                    for name in RESOURCE_TYPES), "목표 비축량이 최소 비축량보다 적음")
        inventories.extend((facility.inventory, facility.minimum_stock, facility.target_stock))
    require(len({f.node_id for f in state.facilities.values()}) == len(state.facilities),
            "시설 노드 중복")
    for unit in state.units.values():
        require(type(unit.soldiers) is int and type(unit.losses) is int
                and unit.soldiers >= 0 and unit.losses >= 0, "잘못된 병력")
        require(type(unit.can_escort) is bool and type(unit.mobile) is bool, "잘못된 병력 배정 설정")
        require(type(unit.night_kits) is int and 0 <= unit.night_kits <= unit.soldiers, "잘못된 병력 장비 수량")
        require((unit.soldiers == 0) == (unit.status == "destroyed"), "병력 격파 상태 불일치")
    for vehicle in state.vehicles.values():
        require(type(vehicle.capacity) is int and vehicle.capacity > 0
                and math.isfinite(vehicle.speed_mps) and vehicle.speed_mps > 0
                and type(vehicle.troop_seats) is int and vehicle.troop_seats >= 0
                and isinstance(vehicle.profile, str) and bool(vehicle.profile), "잘못된 차량 제원")
    for asset in (*state.units.values(), *state.vehicles.values()):
        require(asset.status in {"available", "reserved", "in_transit", "destroyed"}, "잘못된 자산 상태")
        require(asset.node_id is None or asset.node_id in state.nodes, "자산 노드 누락")
        require(asset.operation_id is None or asset.operation_id in state.operations,
                "자산 작전 누락")
        require(asset.node_id is not None or asset.operation_id is not None
                or asset.position is not None, "자산 위치 누락")
    for operation in operations.values():
        require(operation.kind in {"supply", "export", "repair", "equipment"} | FOOT_OPERATIONS | TROOP_TRANSPORTS,
                "잘못된 작전 유형")
        require(operation.kind not in FOOT_OPERATIONS or (not operation.vehicle_ids and bool(operation.unit_ids)),
                "도보 작전 편성 오류")
        if operation.report_xy is not None:
            require(operation.kind in QRF_OPERATIONS and len(operation.report_xy) == 2
                    and all(type(axis) in {int, float} and math.isfinite(axis) for axis in operation.report_xy),
                    "잘못된 위협 보고 위치")
        require(type(operation.report_radius_m) in {int, float}
                and math.isfinite(operation.report_radius_m)
                and 0 <= operation.report_radius_m <= 100, "잘못된 위협 보고 범위")
        require(operation.phase in {"loading", "outbound", "unloading", "working", "turnaround", "returning",
                                    "completed", "cancelled", "stranded", "destroyed"}, "잘못된 작전 상태")
        require(operation.phase != "working" or operation.kind in {"repair", "recapture"}, "잘못된 거점 작업 상태")
        require(operation.origin_id in state.facilities or operation.origin_id == state.source.id,
                "작전 출발지 누락")
        origin_node = (state.source.node_id if operation.origin_id == state.source.id
                       else state.facilities[operation.origin_id].node_id)
        require(operation.home_node == origin_node, "작전 귀환 위치 불일치")
        if operation.kind == "export":
            require(operation.destination_node == state.demand.node_id, "작전 출하 위치 불일치")
        elif operation.kind == "withdrawal" and operation.destination_id == state.source.id:
            require(operation.destination_node == state.source.node_id, "외부 철수 위치 불일치")
        else:
            require(operation.destination_id in state.facilities, "작전 목적지 누락")
            require(operation.destination_node == state.facilities[operation.destination_id].node_id,
                    "작전 목적지 위치 불일치")
        require(len(set(operation.vehicle_ids)) == len(operation.vehicle_ids)
                and all(vid in state.vehicles for vid in operation.vehicle_ids), "작전 차량 참조 오류")
        require(len(set(operation.unit_ids)) == len(operation.unit_ids)
                and all(uid in state.units for uid in operation.unit_ids), "작전 병력 참조 오류")
        if operation.kind in TROOP_TRANSPORTS:
            require(len(operation.vehicle_ids) == len(operation.unit_ids) == 1
                    and state.units[operation.unit_ids[0]].mobile
                    and state.vehicles[operation.vehicle_ids[0]].troop_seats >= state.units[operation.unit_ids[0]].soldiers,
                    "병력 수송 차량·좌석 불일치")
        if operation.kind == "recapture":
            require(RECAPTURE_RULES <= state.rules.keys(), "탈환 작전 설정 누락")
        if operation.kind == "recapture" and operation.phase == "working":
            require(state.regions[state.facilities[operation.destination_id].region_id].recapture_operation_id
                    == operation.id, "탈환 거점 상태 누락")
        require(all(node in state.nodes for node in operation.route), "작전 경로 노드 누락")
        require(type(operation.edge_index) is int and operation.edge_index >= 0, "잘못된 경로 순번")
        require(math.isfinite(operation.progress_m) and operation.progress_m >= 0, "잘못된 이동 진행도")
        require(math.isfinite(operation.operating_distance_m) and operation.operating_distance_m >= 0,
                "잘못된 차량 누적 운행 거리")
        if operation.route:
            require(operation.edge_index < len(operation.route), "경로 순번 초과")
            require(all(frozenset((a, b)) in pairs for a, b in zip(operation.route, operation.route[1:])),
                    "경로 도로 누락")
            if operation.edge_index == len(operation.route) - 1:
                require(operation.progress_m == 0, "도착 후 잔여 이동 거리")
            else:
                pair = frozenset(operation.route[operation.edge_index:operation.edge_index + 2])
                length = pairs[pair].length_m
                require(operation.progress_m < length, "도로 길이를 초과한 이동")
        else:
            require(operation.phase in {"loading", "cancelled"} and operation.progress_m == 0,
                    "이동 경로 누락")
        require(all(rid in state.roads for rid in operation.known_blocked), "관측 도로 누락")
        for time in (operation.created_at, operation.departed_at,
                     operation.delivered_at, operation.completed_at):
            require(time is None or (type(time) is int and 0 <= time <= state.world_time),
                    "잘못된 작전 시각")
        require(operation.id.startswith("operation_") and operation.id[10:].isdigit()
                and 0 < int(operation.id[10:]) < state.next_id, "잘못된 작전 ID 발급 상태")
        inventories.extend((operation.cargo, operation.provisions))
    for key, reservation in state.reservations.items():
        require(key == reservation.operation_id and key in state.operations, "예약 작전 참조 오류")
        require(state.operations[key].phase == "loading"
                and state.operations[key].origin_id == reservation.owner_id, "예약 상태 불일치")
        inventories.extend((reservation.cargo, reservation.provisions))
    for facility_id, damage in state.repair_requests.items():
        require(facility_id in state.facilities and type(damage) is int and 0 < damage <= 100, "잘못된 복구 요청")
    inventories.extend(vars(state.ledger).values())
    for inventory in inventories:
        require(set(inventory) == set(RESOURCE_TYPES), "잘못된 자원 종류")
        require(all(type(value) is int and value >= 0 for value in inventory.values()),
                "재고는 음수가 아닌 정수여야 함")
    require(RULE_KEYS <= set(state.rules)
            and all(type(value) is int and value > 0 for value in state.rules.values()),
            "운영 수치는 양의 정수여야 함")
    require(not RECAPTURE_RULES.intersection(state.rules) or RECAPTURE_RULES <= state.rules.keys(),
            "탈환 작전 설정 누락")
    sequences = set()
    for index, event in enumerate(state.events):
        require(type(event.time) is int and event.time >= state.world_time, "과거 예정 사건")
        require(type(event.priority) is int and type(event.sequence) is int
                and 0 <= event.sequence < state.next_sequence
                and event.sequence not in sequences, "잘못된 사건 순번")
        sequences.add(event.sequence)
        require(index == 0 or state.events[(index - 1) // 2] <= event, "사건 큐 순서 오류")
        require(event.kind in {"planning", "consumption", "demand", "depart", "unload", "begin_return",
                               "repair_retry", "repair_work", "recapture_work"},
                "지원하지 않는 예정 사건")
        if event.kind in {"depart", "unload", "begin_return", "repair_work", "recapture_work"}:
            require(event.operation_id in state.operations, "예정 사건 작전 누락")
