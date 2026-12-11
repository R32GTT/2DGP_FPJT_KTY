"""고정 전략 틱·사건·외부 개입을 묶는 독립 실행 코어."""

from copy import deepcopy
import math

from . import clock
from .logistics import issue_night_gear, plan_equipment, plan_exports, plan_supplies
from .models import FOOT_OPERATIONS, QRF_OPERATIONS, TROOP_TRANSPORTS, CampaignState, Event
from .qrf import dispatch_response, external_support_link, plan_redeployments, regional_command
from .repair import WORK_SECONDS, finish_repair, plan_repairs, queue_repairs
from .resources import (TERMINAL_PHASES, assert_invariants, cancel, consume, depart,
                        finish_relocation, finish_return, handover, owner, remove)
from .routes import move_one_second, position, request_return, road_between, set_route
from .territory import (can_secure_foothold, clear_foothold, evaluate_regions, finish_recapture, foothold_route_open,
                        plan_recaptures, start_foothold)


class Simulation:
    def __init__(self, state: CampaignState, *, departure_ready=None, repair_ready=None, movement_ready=None,
                 recapture_ready=None):
        self.state = state
        self.revision = 0
        self.departure_ready = departure_ready
        self.repair_ready = repair_ready
        self.movement_ready = movement_ready
        self.recapture_ready = recapture_ready
        self._moving = {op.id for op in state.active_operations()
                        if op.phase in {"outbound", "returning"}}

    def advance_to(self, world_time: int) -> None:
        state = self.state
        if type(world_time) is not int or world_time < state.world_time:
            raise ValueError("목표 시각은 현재 이후의 정수 초여야 함")
        self.revision += 1
        if self._finish_if_occupied():
            assert_invariants(state, include_history=False)
            return
        if not state.started:
            state.started = True
            clock.schedule(state, state.world_time, "planning")
            clock.schedule(state, state.world_time + state.rules["consumption_period_s"],
                           "consumption", priority=clock.CONSUMPTION)
            clock.schedule(state, state.world_time + state.demand.period_s,
                           "demand", priority=clock.DEMAND)
        clock.advance_to(state, world_time, self._handle_event, tick=self._tick, stop=self._finish_if_occupied)
        assert_invariants(state, include_history=False)

    def _finish_if_occupied(self):
        state = self.state
        if state.completed_at is None and state.regions and all(region.owner == "player" for region in state.regions.values()):
            state.completed_at = state.world_time
            state.record("campaign_completed")
        return state.completed_at is not None

    def _tick(self) -> None:
        state = self.state
        for operation_id in sorted(self._moving):
            operation = state.operations[operation_id]
            if (operation.kind == "recapture" and operation.phase == "outbound"
                    and operation.waiting_reason != "driver_down" and not can_secure_foothold(state, operation)):
                self._abort_recapture(operation, "insufficient_force_or_cargo")
            if (operation.kind in FOOT_OPERATIONS and operation.phase in {"outbound", "returning"}
                    and self.movement_ready is not None and not self.movement_ready(operation)):
                continue
            if move_one_second(state, operation):
                if operation.phase == "returning":
                    origin = owner(state, operation.origin_id)
                    origin_region = state.regions[origin.region_id] if operation.origin_id != state.source.id else None
                    if (origin_region is not None and (origin_region.owner != "enemy" or
                            (origin.damage == 100 and origin_region.withdrawal_started_at is None
                             and operation.kind != "withdrawal"))):
                        operation.waiting_reason = "origin_unavailable"
                    else:
                        finish_return(state, operation_id)
                elif operation.kind == "withdrawal" and operation.destination_id == state.source.id:
                    finish_relocation(state, operation)
                elif operation.kind == "recapture":
                    if can_secure_foothold(state, operation):
                        start_foothold(state, operation)
                    else:
                        self._abort_recapture(operation, "insufficient_force_or_cargo")
                elif operation.kind in FOOT_OPERATIONS | TROOP_TRANSPORTS:
                    target = state.facilities[operation.destination_id]
                    region = state.regions[target.region_id]
                    if (region.owner == "enemy" and (operation.kind not in TROOP_TRANSPORTS or target.damage < 100)
                            and (operation.kind != "withdrawal"
                            or (region.control_state == "occupied" and target.damage < 100))):
                        if operation.kind in {"motor_qrf", "redeployment"}:
                            operation.phase = "unloading"
                            state.record("arrived", operation_id=operation_id)
                            clock.schedule(state, state.world_time + 2, "unload",
                                           priority=clock.TRANSFER, operation_id=operation_id)
                        else:
                            finish_relocation(state, operation)
                            issue_night_gear(state, target)
                    else:
                        request_return(state, operation)
                elif operation.kind == "repair":
                    operation.phase = "working"
                    state.record("repair_started", operation_id=operation.id, facility_id=operation.destination_id)
                    clock.schedule(state, state.world_time + WORK_SECONDS, "repair_work",
                                   priority=clock.TRANSFER, operation_id=operation.id)
                else:
                    operation.phase = "unloading"
                    state.record("arrived", operation_id=operation_id)
                    clock.schedule(state, state.world_time + state.rules["unloading_s"],
                                   "unload", priority=clock.TRANSFER, operation_id=operation_id)
            if operation.phase not in {"outbound", "returning"}:
                self._moving.discard(operation_id)
        evaluate_regions(state)

    def _return(self, operation):
        if operation.kind == "recapture":
            clear_foothold(self.state, operation)
        request_return(self.state, operation)
        self._moving.add(operation.id)

    def _abort_recapture(self, operation, reason):
        self.state.record("recapture_aborted", operation_id=operation.id, reason=reason)
        self._return(operation)

    def _handle_event(self, event: Event) -> None:
        state = self.state
        operation = state.operations.get(event.operation_id)
        if event.kind == "planning":
            plan_recaptures(state)
            plan_redeployments(state)
            plan_equipment(state)
            plan_supplies(state)
            plan_exports(state)
            clock.schedule(state, state.world_time + state.rules["planning_period_s"], "planning")
        elif event.kind == "repair_retry":
            plan_repairs(state)
            queue_repairs(state)
        elif event.kind == "demand":
            for name, amount in state.demand.cargo.items():
                state.demand.outstanding[name] += amount
            state.record("export_demand", amount=dict(state.demand.cargo))
            clock.schedule(state, state.world_time + state.demand.period_s,
                           "demand", priority=clock.DEMAND)
        elif event.kind == "consumption":
            self._consume_garrisons()
            clock.schedule(state, state.world_time + state.rules["consumption_period_s"],
                           "consumption", priority=clock.CONSUMPTION)
        elif operation is not None:
            if event.kind == "depart" and operation.phase == "loading":
                origin = owner(state, operation.origin_id)
                invalid = False
                if operation.kind == "recapture":
                    destination = state.facilities[operation.destination_id]
                    invalid = (state.regions[destination.region_id].owner != "player"
                               or (operation.origin_id != state.source.id and not external_support_link(state, origin.region_id))
                               or (operation.origin_id == state.source.id and not any(
                                   external_support_link(state, region.id) for region in state.regions.values())))
                elif operation.kind != "export" and not (operation.kind == "withdrawal"
                                                       and operation.destination_id == state.source.id):
                    destination = state.facilities[operation.destination_id]
                    invalid = (state.regions[destination.region_id].owner != "enemy"
                               or (operation.kind in TROOP_TRANSPORTS | {"supply", "equipment"} and destination.damage == 100))
                    if operation.kind == "withdrawal":
                        invalid |= state.regions[destination.region_id].control_state != "occupied" or destination.damage == 100
                if operation.origin_id != state.source.id:
                    origin_region = state.regions[origin.region_id]
                    invalid |= origin_region.owner != "enemy"
                    if operation.kind == "withdrawal":
                        invalid |= origin_region.withdrawal_started_at is None
                    else:
                        invalid |= origin.damage == 100
                if operation.kind in QRF_OPERATIONS:
                    destination = state.facilities[operation.destination_id]
                    invalid |= (operation.origin_id == state.source.id
                                or not external_support_link(state, origin.region_id)
                                or not external_support_link(state, destination.region_id))
                elif operation.kind == "redeployment":
                    invalid |= (not regional_command(state, origin.region_id)
                                or not regional_command(state, destination.region_id)
                                or (origin.region_id != destination.region_id
                                    and not all(external_support_link(state, key)
                                                for key in (origin.region_id, destination.region_id))))
                elif operation.kind == "equipment":
                    invalid |= (not regional_command(state, destination.region_id)
                                or (origin.region_id != destination.region_id and not all(
                                    external_support_link(state, key) for key in (origin.region_id, destination.region_id))))
                if invalid:
                    cancel(state, operation.id)
                elif self.departure_ready is not None and not self.departure_ready(operation):
                    if operation.waiting_reason != "crew_gathering":
                        state.record("departure_wait", operation_id=operation.id, reason="crew_gathering")
                    operation.waiting_reason = "crew_gathering"
                    clock.schedule(state, state.world_time + 5, "depart",
                                   priority=clock.TRANSFER, operation_id=operation.id)
                elif operation.origin_id == state.source.id and state.world_time < state.source.next_departure:
                    clock.schedule(state, state.source.next_departure, "depart",
                                   priority=clock.TRANSFER, operation_id=operation.id)
                elif depart(state, operation.id):
                    operation.waiting_reason = ""
                    if operation.origin_id == state.source.id:
                        state.source.next_departure = state.world_time + state.rules["external_departure_interval_s"]
                    set_route(state, operation)
            elif event.kind == "unload" and operation.phase == "unloading":
                if operation.kind in {"motor_qrf", "redeployment"}:
                    finish_relocation(state, operation)
                    issue_night_gear(state, state.facilities[operation.destination_id])
                elif handover(state, operation.id):
                    if operation.kind == "equipment":
                        issue_night_gear(state, state.facilities[operation.destination_id])
                    clock.schedule(state, state.world_time + state.rules["turnaround_s"],
                                   "begin_return", priority=clock.TRANSFER, operation_id=operation.id)
                else:
                    request_return(state, operation)
            elif event.kind == "repair_work" and operation.phase == "working":
                if self.repair_ready is not None and not self.repair_ready(operation):
                    operation.waiting_reason = "crew_in_combat"
                    clock.schedule(state, state.world_time + 5, "repair_work",
                                   priority=clock.TRANSFER, operation_id=operation.id)
                else:
                    finish_repair(state, operation)
                    request_return(state, operation)
            elif event.kind == "recapture_work" and operation.phase == "working":
                if not can_secure_foothold(state, operation):
                    self._abort_recapture(operation, "insufficient_force_or_cargo")
                elif not foothold_route_open(state, operation):
                    self._abort_recapture(operation, "route_unavailable")
                elif self.recapture_ready is not None and not self.recapture_ready(operation, state.world_time):
                    operation.waiting_reason = "crew_in_combat"
                    clock.schedule(state, state.world_time + 5, "recapture_work",
                                   priority=clock.TRANSFER, operation_id=operation.id)
                else:
                    finish_recapture(state, operation)
            elif event.kind == "begin_return" and operation.phase == "turnaround":
                request_return(state, operation)
            if operation.phase in {"outbound", "returning"}:
                self._moving.add(operation.id)

    def _consume_garrisons(self) -> None:
        state = self.state
        rate = state.rules["supplies_per_soldier"]
        for facility in sorted(state.facilities.values(), key=lambda item: item.id):
            soldiers = sum(u.soldiers for u in state.units.values() if u.node_id == facility.node_id)
            consumed = consume(state, facility.inventory, {"supplies": soldiers * rate},
                               reason="garrison_upkeep", owner_id=facility.id)
            if consumed["supplies"] < soldiers * rate:
                state.record("shortage", facility_id=facility.id,
                             missing=soldiers * rate - consumed["supplies"])
        for operation in state.active_operations():
            if operation.kind in FOOT_OPERATIONS or operation.phase in TERMINAL_PHASES or operation.phase == "loading":
                continue
            soldiers = sum(state.units[uid].soldiers for uid in operation.unit_ids)
            consumed = consume(state, operation.provisions, {"supplies": soldiers * rate},
                               reason="transport_escort_upkeep")
            if consumed["supplies"] < soldiers * rate:
                state.record("shortage", operation_id=operation.id,
                             missing=soldiers * rate - consumed["supplies"])

    def apply_action(self, action: dict):
        state = self.state
        if state.completed_at is not None:
            raise ValueError("종료된 캠페인")
        result = None
        kind = action["type"]
        if kind == "block_road":
            if type(action["blocked"]) is not bool:
                raise ValueError("도로 차단 값은 bool이어야 함")
            state.roads[action["road_id"]].blocked = action["blocked"]
        elif kind in {"capture", "destroy_stock"}:
            owner_id = action.get("owner_id")
            if owner_id is not None and "operation_id" in action:
                raise ValueError("시설과 작전 중 하나만 지정해야 함")
            if "operation_id" in action:
                operation = state.operations[action["operation_id"]]
                if operation.phase in TERMINAL_PHASES:
                    raise ValueError("종료된 작전의 화물을 처리할 수 없음")
                if operation.phase == "loading":
                    owner_id = operation.origin_id
                    if owner_id == state.source.id and state.source.mode == "infinite":
                        raise ValueError("무한 외부 예비 물자는 출발 후 실제 화물에서 처리해야 함")
                    inventory = owner(state, owner_id).inventory
                else:
                    inventory = operation.cargo
            else:
                inventory = state.facilities[owner_id].inventory
            remove(state, inventory, action["amount"],
                   outcome="captured" if kind == "capture" else "destroyed", owner_id=owner_id)
        elif kind == "unpack_player_ammunition":
            amount = action.get("amount", 1)
            if type(amount) is not int or amount <= 0 or state.player_stock["ammunition"] < amount:
                raise ValueError("확보한 탄약 상자 부족")
            consume(state, state.player_stock, {"ammunition": amount}, reason="player_ammunition_unpacked")
        elif kind == "use_player_supplies":
            costs = action["cost"]
            if not isinstance(costs, dict) or not costs or any(
                    type(amount) is not int or amount <= 0 for amount in costs.values()):
                raise ValueError("잘못된 안전가옥 보급 비용")
            consume(state, state.player_stock, costs, reason="player_safehouse_use")
        elif kind in {"destroy_vehicle", "damage_unit"}:
            self._damage_asset(action)
        elif kind == "stop_transport":
            vehicle = state.vehicles[action["vehicle_id"]]
            operation = state.operations.get(vehicle.operation_id)
            if (vehicle.status == "destroyed" or operation is None
                    or operation.phase not in {"outbound", "returning"}
                    or action["reason"] not in {"engine_disabled", "hijacked"}):
                raise ValueError("정차시킬 수 없는 차량")
            operation.waiting_reason = action["reason"]
        elif kind == "resume_transport":
            operation = state.operations[action["operation_id"]]
            vehicles = [vid for vid in operation.vehicle_ids if state.vehicles[vid].status != "destroyed"]
            if (operation.phase not in {"outbound", "returning"}
                    or operation.waiting_reason != "driver_down" or not vehicles
                    or sum(state.units[uid].soldiers for uid in operation.unit_ids) < len(vehicles)):
                raise ValueError("모든 운행 차량에 대체 운전자가 필요함")
            operation.waiting_reason = ""
        elif kind in {"report_facility_attack", "report_contact", "report_predicted_contact"}:
            facility_id = action["facility_id"]
            point = action.get("position")
            sighting = kind in {"report_contact", "report_predicted_contact"}
            predicted = kind == "report_predicted_contact"
            radius = action.get("radius_m", 0.0) if predicted else 0.0
            if type(radius) not in {int, float} or not math.isfinite(radius) or not 0 <= radius <= 100:
                raise ValueError("예상 위협 지역의 반경이 올바르지 않음")
            if (sighting or point is not None) and (not isinstance(point, (list, tuple)) or len(point) != 2
                    or any(type(axis) not in {int, float} or not math.isfinite(axis) for axis in point)):
                raise ValueError("위협 보고에는 유효한 확인 좌표가 필요함")
            if sighting:
                unit = state.units[action["unit_id"]]
                operation = state.operations.get(unit.operation_id)
                assigned = unit.node_id == state.facilities[facility_id].node_id
                field_unit = (unit.status == "in_transit" and operation is not None
                              and facility_id in {operation.origin_id, operation.destination_id})
                if (unit.faction != "enemy" or not unit.soldiers
                        or not (assigned or field_unit)):
                    raise ValueError("보고 병력이 해당 시설에 배치되어 있지 않음")
            position_report = list(point) if point is not None else None
            status, operation_id = dispatch_response(state, facility_id, report_xy=position_report,
                                                     sighting=sighting, predicted=predicted,
                                                     report_radius_m=radius)
            result = status, operation_id
            state.record("qrf_report", facility_id=facility_id, status=status,
                         operation_id=operation_id, position=position_report,
                         radius_m=radius)
        elif kind == "disable_facility_component":
            facility = state.facilities[action["facility_id"]]
            component = action["component"]
            allowed = {"relay_disabled": {"command"}, "commander_lost": {"command"},
                       "watch_disabled": {"command", "communication"}}
            if component not in allowed or not allowed[component].intersection(facility.capabilities):
                raise ValueError("시설에 없는 부속 목표")
            if getattr(facility, component):
                return False
            setattr(facility, component, True)
            result = True
        elif kind == "damage_facility":
            damage = action["damage"]
            destroy_inventory = action.get("destroy_inventory", False)
            if type(damage) is not int or damage < 0:
                raise ValueError("시설 피해는 음수가 아닌 정수여야 함")
            if type(destroy_inventory) is not bool:
                raise ValueError("시설 재고 파괴 여부는 bool이어야 함")
            facility = state.facilities[action["facility_id"]]
            facility.damage = min(100, facility.damage + damage)
            if facility.damage == 100:
                for operation in list(state.active_operations()):
                    if ((operation.origin_id == facility.id and operation.kind != "withdrawal")
                            or (operation.destination_id == facility.id
                                and operation.kind in TROOP_TRANSPORTS | {"supply", "equipment"})):
                        cancel(state, operation.id)
                if destroy_inventory and any(facility.inventory.values()):
                    remove(state, facility.inventory, facility.inventory, outcome="destroyed", owner_id=facility.id)
        elif kind == "report_facility_damage":
            facility = state.facilities[action["facility_id"]]
            if facility.damage and state.regions[facility.region_id].owner == "enemy":
                state.repair_requests[facility.id] = facility.damage
                state.record("repair_report", facility_id=facility.id, damage=facility.damage)
                queue_repairs(state, delay=5)
        elif kind == "return_operation":
            operation = state.operations[action["operation_id"]]
            if operation.waiting_reason == "driver_down":
                raise ValueError("운전자 교대 후 귀환할 수 있음")
            if not cancel(state, operation.id):
                self._return(operation)
        else:
            raise ValueError(f"지원하지 않는 행동: {kind}")
        state.record("action", action=deepcopy(action))
        assert_invariants(state, include_history=False)
        self.revision += 1
        return result

    def _damage_asset(self, action: dict) -> None:
        state = self.state
        vehicle_loss = action["type"] == "destroy_vehicle"
        asset = (state.vehicles[action["vehicle_id"]] if vehicle_loss
                 else state.units[action["unit_id"]])
        if asset.status == "destroyed":
            raise ValueError("이미 격파된 자산")
        losses = 0 if vehicle_loss else action["soldiers"]
        if not vehicle_loss and (type(losses) is not int or not 0 < losses <= asset.soldiers):
            raise ValueError("잘못된 병력 손실량")
        operation = state.operations.get(asset.operation_id)
        driver_vehicle = action.get("driver_vehicle_id") if not vehicle_loss else None
        if driver_vehicle is not None:
            if (operation is None or operation.phase not in {"outbound", "returning"}
                    or operation.waiting_reason == "driver_down" or losses != 1
                    or driver_vehicle not in operation.vehicle_ids
                    or state.vehicles[driver_vehicle].status == "destroyed"):
                raise ValueError("운행 중인 차량의 운전자 손실만 처리할 수 있음")
            progress = action.get("progress_m", operation.progress_m)
            if (type(progress) not in {int, float} or not math.isfinite(progress)
                    or progress < 0 or (progress != operation.progress_m and not operation.edge_paid)):
                raise ValueError("잘못된 정차 위치")
            if progress != operation.progress_m:
                start, end = operation.route[operation.edge_index:operation.edge_index + 2]
                if (progress >= road_between(state, start, end).length_m
                        or (progress < operation.progress_m) != operation.reversing):
                    raise ValueError("현재 도로 구간 안에서 정차해야 함")
                operation.progress_m = progress
            # 기존 이동 단계와 경로를 유지해야 교대 후 같은 지점에서 이어서 운행할 수 있다.
            operation.waiting_reason = "driver_down"
        location = deepcopy(position(state, operation) if asset.node_id is None
                            else state.nodes[asset.node_id].position)
        if vehicle_loss:
            if operation is not None and operation.phase != "loading":
                capacity = sum(state.vehicles[vid].capacity for vid in operation.vehicle_ids
                               if state.vehicles[vid].status != "destroyed")
                # 원거리 화물은 적재 용량 비율로 분산된 것으로 취급한다.
                for inventory in (operation.cargo, operation.provisions):
                    amount = {name: (value * asset.capacity + capacity - 1) // capacity
                              for name, value in inventory.items()}
                    remove(state, inventory, amount, outcome="destroyed")
            asset.status = "destroyed"
        else:
            asset.soldiers -= losses
            asset.losses += losses
            asset.night_kits = min(asset.soldiers, max(0, asset.night_kits - int(action.get("night_kit") is True)))
            if asset.soldiers == 0:
                asset.status = "destroyed"
        if asset.status == "destroyed":
            asset.position, asset.operation_id = location, None
        if operation is not None:
            if operation.phase == "loading":
                cancel(state, operation.id)
            else:
                vehicles = [state.vehicles[vid] for vid in operation.vehicle_ids
                            if state.vehicles[vid].status != "destroyed"]
                soldiers = sum(state.units[uid].soldiers for uid in operation.unit_ids)
                if operation.kind in FOOT_OPERATIONS:
                    if not soldiers:
                        state.end_operation(operation, "destroyed")
                        self._moving.discard(operation.id)
                elif not vehicles:
                    if soldiers:
                        operation.phase = "stranded"
                    else:
                        state.end_operation(operation, "destroyed")
                    operation.waiting_reason = "no_vehicle"
                    self._moving.discard(operation.id)
                elif operation.kind in TROOP_TRANSPORTS and not soldiers:
                    operation.phase = "stranded"
                    operation.waiting_reason = "no_driver"
                    self._moving.discard(operation.id)
                elif operation.kind == "repair" and not soldiers:
                    operation.phase = "stranded"
                    operation.waiting_reason = "no_workers"
                    self._moving.discard(operation.id)
                elif operation.waiting_reason == "driver_down" and soldiers < len(vehicles):
                    operation.phase = "stranded"
                    operation.waiting_reason = "no_driver"
                    self._moving.discard(operation.id)
                elif (operation.kind not in TROOP_TRANSPORTS
                      and soldiers < state.rules["escort_soldiers"] * len(vehicles)
                      and operation.waiting_reason != "driver_down"
                      and operation.phase in {"outbound", "unloading"}):
                    request_return(state, operation)
                    self._moving.add(operation.id)
                if operation.kind == "recapture":
                    if operation.phase in {"stranded", "destroyed"}:
                        clear_foothold(state, operation)
                    elif operation.phase == "working" and not can_secure_foothold(state, operation):
                        self._abort_recapture(operation, "insufficient_force_or_cargo")
        if asset.node_id is not None:
            # 주둔 손실 이후 미출발 동원이 최소 주둔량을 침해하지 않게 한다.
            for candidate in reversed(list(state.active_operations())):
                if candidate.phase != "loading" or candidate.origin_id == state.source.id or candidate.kind == "withdrawal":
                    continue
                origin = state.facilities[candidate.origin_id]
                region = state.regions[origin.region_id]
                nodes = {state.facilities[fid].node_id for fid in region.facility_ids}
                if asset.node_id in nodes:
                    remaining = sum(u.soldiers for u in state.units.values()
                                    if u.node_id in nodes and u.status == "available")
                    if remaining < region.minimum_garrison:
                        cancel(state, candidate.id)
