"""플레이어가 확보한 작전 기록과 직접 본 위치를 보관한다."""

from dataclasses import dataclass, replace
from functools import lru_cache
import json
import math
from pathlib import Path

from campaign.models import QRF_OPERATIONS, TROOP_TRANSPORTS
from .interactions import nearby_facility


OPERATION_NAMES = {"supply": "보급 수송", "export": "외부 출하", "repair": "시설 복구", "equipment": "장비 수송",
                   "redeployment": "병력 재배치", "motor_qrf": "차량 증원", "qrf": "도보 증원", "withdrawal": "철수",
                   "recapture": "지역 탈환"}
MINIMAP_OBSERVATION_SECONDS = 45
ENEMY_DOCUMENT_REACH = 1.5
EFFECTS_PATH = Path(__file__).parent / "data/intel_effects.json"


@lru_cache(maxsize=1)
def opportunity_hints():
    data = json.loads(EFFECTS_PATH.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("opportunities"), dict):
        raise ValueError("잘못된 정보 효과 데이터")
    return data["opportunities"]


@dataclass(frozen=True)
class OperationNote:
    operation_id: str
    source: str | None = None
    recorded_at: int | None = None
    departure_at: int | None = None
    departed: bool = False
    route: tuple[str, ...] = ()
    quantity: int | None = None
    cargo: tuple[tuple[str, int], ...] = ()
    observed_at: int | None = None
    observed_position: tuple[float, float] | None = None


def _show_intel_notice(play, message, *, success=False):
    play.message = message
    play.intel_notice = (message, play.time + 4, success)


def assign_enemy_document(play, actor):
    """전투 불능 시점에 해당 병사가 알 법한 지역 작전 하나를 문서로 고정한다."""
    if not play.world.campaign_map or actor.id in play.enemy_documents:
        return
    state = play.campaign.simulation.state
    region = play.world.territory_at(actor.xy)
    candidates = []
    for operation in state.active_operations():
        if operation.kind not in OPERATION_NAMES or operation.phase not in {"loading", "outbound", "unloading", "working"}:
            continue
        endpoints = (state.facilities.get(key) for key in (operation.origin_id, operation.destination_id))
        if not any(site is not None and site.region_id == region for site in endpoints):
            continue
        priority = (0 if actor.source_unit in operation.unit_ids else
                    1 if actor.home_node in operation.route else 2)
        candidates.append((priority, operation.id))
    if candidates:
        operation_id = min(candidates)[1]
        play.enemy_documents[actor.id] = (operation_id, tuple(state.operations[operation_id].route))


def collect_enemy_document(play, actor_id):
    document = play.enemy_documents.get(actor_id)
    actor = play.roster.by_id.get(actor_id)
    if (document is None or actor is None or actor.hp > 0 or play.player.hp <= 0
            or actor.position.floor != play.player.position.floor
            or math.dist(play.player.xy, actor.xy) > ENEMY_DOCUMENT_REACH
            or play.world.geometry.raycast(play.player.xy, actor.xy, category="movement") is not None):
        return
    del play.enemy_documents[actor_id]
    state = play.campaign.simulation.state
    operation_id, recorded_route = document
    note = play.operation_notes.get(operation_id, OperationNote(operation_id))
    if note.source is not None and not note.source.startswith("enemy:"):
        play.message = "수색 완료 · 이미 확보한 작전 기록"
        return
    route = tuple(recorded_route[:max(2, len(note.route) + 1)])
    if len(route) <= len(note.route) and note.source is not None:
        play.message = "수색 완료 · 새로운 경로 단서 없음"
        return
    play.operation_notes[operation_id] = replace(
        note, source=note.source or f"enemy:{actor_id}", recorded_at=state.world_time, route=route)
    refresh_intelligence_view(play)
    play.message = "적 소지 문서 확보 · 정보 노트에 작전 단서 기록"


def _observed_trucks(play):
    player, world = play.player, play.world
    if player.position.floor != 0 or play.time < player.blinded_until:
        return ()
    reach = 10 + 18 * play.sky.daylight
    if player.night_vision or player.lamp == "white":
        reach = max(reach, 17)
    return tuple(truck for truck in play.transports.trucks
                 if math.dist(player.xy, (truck.x, truck.y)) <= reach
                 and world.geometry.sight_clear(player.xy, (truck.x, truck.y), floor=0))


def _record_truck(play, truck, *, announce=False):
    state = play.campaign.simulation.state
    key = truck.convoy.id
    note = play.operation_notes.get(key, OperationNote(key))
    point = (truck.x, truck.y)
    if note.observed_at == state.world_time and note.observed_position == point:
        return
    play.operation_notes[key] = replace(note, observed_at=state.world_time, observed_position=point)
    refresh_intelligence_view(play)
    if announce and note.observed_at is None:
        play.message = "차량 목격 · 마지막 위치가 정보 노트에 기록됨"


def observe_visible(play):
    """직접 보이는 수송대만 낮은 빈도로 마지막 위치를 갱신한다."""
    if not play.world.campaign_map or play.time < getattr(play, "_observe_again_at", 0):
        return
    play._observe_again_at = play.time + 2
    for truck in _observed_trucks(play):
        _record_truck(play, truck, announce=True)


def collect(play, *, site=None, truck=None):
    if not play.world.campaign_map or play.player.hp <= 0:
        return
    player, world = play.player, play.world
    if play.time < player.blinded_until:
        _show_intel_notice(play, "시야가 흐려 기록을 확인할 수 없음")
        return
    state = play.campaign.simulation.state
    explicit_site = site is not None
    site = site if site is not None else nearby_facility(world, player.xy)
    if (truck is None and site and site["kind"] in {"warehouse", "hq", "comms"}
            and state.facilities[site["campaign_id"]].damage < 100
            and state.nodes[site["service_node"]].position.floor == player.position.floor
            and math.dist(player.xy, site["terminal"]) <= 1.8
            and world.geometry.sight_clear(player.xy, site["terminal"], floor=player.position.floor)):
        key = site["campaign_id"]
        departures = {event.operation_id: event.time for event in state.events if event.kind == "depart"}
        count = 0
        new_count = 0
        first_kind = None
        for operation in state.active_operations():
            endpoints = (state.facilities.get(name) for name in (operation.origin_id, operation.destination_id))
            regional = any(item is not None and item.region_id == state.facilities[key].region_id for item in endpoints)
            if (operation.kind not in OPERATION_NAMES or operation.phase not in {"loading", "outbound", "unloading", "working"}
                    or key not in {operation.origin_id, operation.destination_id}
                    and not (site["kind"] == "comms" and regional)):
                continue
            note = play.operation_notes.get(operation.id, OperationNote(operation.id))
            new_count += note.source is None or note.source.startswith("enemy:")
            quantity = None
            if operation.kind in TROOP_TRANSPORTS | QRF_OPERATIONS:
                quantity = sum(state.units[uid].soldiers for uid in operation.unit_ids)
            elif operation.kind == "equipment":
                reservation = state.reservations.get(operation.id)
                quantity = (reservation.cargo if reservation else operation.cargo)["night_gear"]
            reservation = state.reservations.get(operation.id)
            cargo = reservation.cargo if reservation else operation.cargo
            departed = operation.departed_at is not None
            play.operation_notes[operation.id] = replace(
                note, source=key, recorded_at=state.world_time, departed=departed,
                departure_at=operation.departed_at if departed else departures.get(operation.id),
                route=tuple(operation.route), quantity=quantity,
                cargo=tuple((name, amount) for name, amount in cargo.items() if amount))
            if first_kind is None:
                first_kind = OPERATION_NAMES[operation.kind]
            count += 1
        if count:
            refresh_intelligence_view(play)
            remainder = f" 외 {count - 1}건" if count > 1 else ""
            _show_intel_notice(play, f"정보 {'확보' if new_count else '갱신'} · {first_kind}{remainder}",
                               success=True)
            return
        if explicit_site:
            _show_intel_notice(play, "이 단말에 현재 작전 기록이 없음")
            return
    elif explicit_site:
        _show_intel_notice(play, "이 단말의 작전 기록을 확인할 수 없음")
        return

    if player.position.floor != 0:
        _show_intel_notice(play, "근처에 확인할 작전 기록이나 차량이 없음")
        return
    nearby = (truck,) if truck is not None else _observed_trucks(play)
    if not nearby or truck is not None and truck not in _observed_trucks(play):
        _show_intel_notice(play, "근처에 확인할 작전 기록이나 차량이 없음")
        return
    truck = min(nearby, key=lambda item: (math.dist(player.xy, (item.x, item.y)), item.id))
    _record_truck(play, truck)
    _show_intel_notice(play, "차량의 마지막 위치를 정보 노트에 기록", success=True)


def refresh_intelligence_view(play):
    """기록 변경 시에만 노트 순서와 지도 표시 정보를 갱신한다."""
    state = play.campaign.simulation.state
    notes = sorted(play.operation_notes.values(),
                   key=lambda note: (-max(note.recorded_at or 0, note.observed_at or 0), note.operation_id))
    play._sorted_operation_notes = tuple(notes)
    play._observed_vehicle_markers = tuple(
        (note.observed_position, state.operations[note.operation_id].kind if note.source else None, note.observed_at)
        for note in notes if note.observed_position is not None and note.observed_at is not None
        and note.operation_id in state.operations)
    play._observed_vehicle_positions = tuple((position, kind)
                                             for position, kind, _ in play._observed_vehicle_markers)
    play._recent_vehicle_markers = {}


def sorted_notes(play):
    if not hasattr(play, "_sorted_operation_notes"):
        refresh_intelligence_view(play)
    return play._sorted_operation_notes


def observed_vehicles(play, *, max_age=None):
    """작전 기록에 남은 차량의 마지막 관측 위치만 돌려준다."""
    if not hasattr(play, "_observed_vehicle_markers"):
        refresh_intelligence_view(play)
    markers = play._observed_vehicle_markers
    if max_age is None:
        return play._observed_vehicle_positions
    now = play.campaign.simulation.state.world_time
    cached = play._recent_vehicle_markers.get(max_age)
    if cached is None or now >= cached[0]:
        active = tuple((position, kind) for position, kind, seen_at in markers
                       if now - seen_at <= max_age)
        expires = min((seen_at + max_age + 1 for _, _, seen_at in markers
                       if now - seen_at <= max_age), default=float("inf"))
        cached = expires, active
        play._recent_vehicle_markers[max_age] = cached
    return cached[1]


def restore_notes(state, rows):
    result = {}
    roads = {frozenset((road.start, road.end)) for road in state.roads.values()}
    for row in rows:
        point = row["observed_position"]
        note = OperationNote(**{**row, "route": tuple(row["route"]),
                                "cargo": tuple(tuple(item) for item in row.get("cargo", ())),
                                "observed_position": tuple(point) if point is not None else None})
        op = state.operations[note.operation_id]
        field_source = (isinstance(note.source, str) and
                        (note.source.startswith("enemy:") and len(note.source) > 6
                         or note.source.startswith("poi:") and len(note.source) > 4))
        source = state.facilities.get(note.source) if note.source is not None and not field_source else None
        endpoints = (state.facilities.get(name) for name in (op.origin_id, op.destination_id))
        regional_source = (source is not None and "communication" in source.capabilities
                           and any(item is not None and item.region_id == source.region_id for item in endpoints))
        if (note.operation_id in result or type(note.departed) is not bool
                or note.source is not None and (source is None and not field_source
                                                or note.source not in {op.origin_id, op.destination_id}
                                                and not regional_source and not field_source)
                or any(type(value) is not int or not 0 <= value <= state.world_time
                       for value in (note.recorded_at, note.observed_at) if value is not None)
                or note.departure_at is not None and (type(note.departure_at) is not int or note.departure_at < 0)
                or note.quantity is not None and (type(note.quantity) is not int or note.quantity < 0)
                or any(len(item) != 2 or item[0] not in state.resource_priority
                       or type(item[1]) is not int or item[1] < 0 for item in note.cargo)
                or (note.recorded_at is None) != (note.source is None)
                or note.source is None and (note.route or note.departure_at is not None or note.departed
                                             or note.quantity is not None or note.cargo)
                or (note.observed_at is None) != (point is None)
                or note.recorded_at is None and note.observed_at is None
                or any(node not in state.nodes for node in note.route)
                or any(frozenset(edge) not in roads for edge in zip(note.route, note.route[1:]))
                or point is not None and (len(point) != 2 or not all(math.isfinite(axis) for axis in point))):
            raise ValueError("잘못된 작전 정보 노트")
        result[note.operation_id] = note
    return result
