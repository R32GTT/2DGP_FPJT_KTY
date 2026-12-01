"""현장의 지속 상태만 변환한다. 경로·그리기·행동 트리 캐시는 재생성한다."""

from dataclasses import asdict
import math

from campaign.models import Position
from .actors import Actor
from .ai_state import Brain, CombatState, Incident, RadioState, SearchCue
from .lighting import OPTICS_MODES
from .inventory import AMMUNITION, BAG_LIMIT
from .intelligence import refresh_intelligence_view, restore_notes
from .perception import Knowledge
from .simulation import RegionAlarm
from .supply_uses import EQUIPMENT_USES
from .transport import Trip, VehiclePose, Wreck
from .vehicle_specs import vehicle_rules
from .weapons import WeaponState


RUNTIME = ("time", "footstep_at", "respawn_target", "kit_available")
SEARCH = ("next_sweep_at", "sweep_pass", "look_until", "checked_sound_at")


def tuples(value):
    return tuple(map(tuples, value)) if isinstance(value, list) else value


def weapons(loadout):
    return {key: {"spec_id": weapon.spec.id,
                  **{name: value for name, value in vars(weapon).items() if name != "spec"}}
            for key, weapon in loadout.items()}


def restore_weapons(rows, specs):
    loadout = {}
    for key, row in rows.items():
        values = dict(row)
        spec_id = values.pop("spec_id", key)
        weapon = WeaponState(specs[spec_id], **values)
        if (type(weapon.stage) is not int or not 0 <= weapon.stage < len(weapon.spec.reload_stages)
                or type(weapon.reloading) is not bool
                or type(weapon.stage_elapsed) not in (int, float)
                or not math.isfinite(weapon.stage_elapsed)
                or not 0 <= weapon.stage_elapsed < weapon.reload_duration(weapon.stage)
                or not weapon.reloading and weapon.stage_elapsed != 0):
            raise ValueError(f"잘못된 재장전 상태: {key}")
        if (type(weapon.magazine) is not int or not 0 <= weapon.magazine <= weapon.capacity
                or type(weapon.reserve) is not int or weapon.reserve < 0
                or type(weapon.chambered) is not bool or type(weapon.magazine_attached) is not bool
                or not weapon.magazine_attached and weapon.magazine != 0):
            raise ValueError(f"잘못된 탄약 상태: {key}")
        if weapon.magazine_attached != (weapon.stage != 1) or weapon.stage == 2 and weapon.chambered:
            raise ValueError(f"잘못된 재장전 상태: {key}")
        loadout[key] = weapon
    return loadout


def actor_state(actor):
    return {**vars(actor), "position": asdict(actor.position), "loadout": weapons(actor.loadout)}


def restore_actor(row, specs, throwable_specs):
    actor = Actor(**{**row, "armor_max": row.get("armor_max", max(row["armor"], 40 if row["team"] == "player" else 15)),
                     "position": Position(**row["position"]),
                     "loadout": restore_weapons(row["loadout"], specs),
                     "boarding_goal": tuples(row["boarding_goal"])})
    if (not all(math.isfinite(value) for value in (*actor.xy, actor.hp, actor.facing, actor.radius,
                                                 actor.speed, actor.blinded_until))
            or actor.hp < 0 or actor.radius <= 0 or actor.speed <= 0
            or type(actor.armor) is not int or type(actor.armor_max) is not int
            or actor.armor_max < actor.armor or actor.armor < 0
            or not isinstance(actor.armor_equipment, dict)
            or any(key not in EQUIPMENT_USES or not EQUIPMENT_USES[key].armor_bonus or value is not True
                   for key, value in actor.armor_equipment.items())
            or actor.blinded_until < 0
            or actor.night_kit is not None and type(actor.night_kit) is not bool
            or actor.lamp not in OPTICS_MODES or type(actor.night_vision) is not bool or type(actor.ir_laser) is not bool
            or actor.active_weapon and actor.active_weapon not in actor.loadout):
        raise ValueError("잘못된 현장 개체 상태")
    valid_inventory = ({f"ammo:{key}" for key in AMMUNITION}
                       | {f"throwable:{key}" for key in throwable_specs})
    if (not isinstance(actor.inventory, dict) or any(
            key not in valid_inventory or type(amount) is not int or amount < 0
            for key, amount in actor.inventory.items())):
        raise ValueError("잘못된 병사 장비 인벤토리")
    actor.inventory = {key: amount for key, amount in actor.inventory.items() if amount}
    return actor


def capture(play):
    roster = play.roster
    brains = {}
    for key, brain in play.ai.brains.items():
        brains[key] = {"patrol": brain.patrol, "waypoint": brain.waypoint, "incident": brain.incident,
                       "radio_at": brain.radio_at, "contact_at": brain.contact_at,
                       "resupply_at": brain.resupply_at,
                       "radio": asdict(brain.radio),
                       "memory": asdict(brain.memory), "combat": asdict(brain.combat),
                       "search": {key: getattr(brain.search, key) for key in SEARCH},
                       "checked": list(brain.search.checked),
                       "priority": asdict(brain.search.priority_cue) if brain.search.priority_cue else None}
    return {"runtime": {key: getattr(play, key) for key in RUNTIME}, "player": actor_state(play.player),
            "operation_notes": [vars(note) for note in play.operation_notes.values()],
            "poi_completed": sorted(play.poi_completed),
            "enemy_documents": play.enemy_documents,
            "respawn_site_id": play.respawn_site_id,
            "alarms": {key: asdict(alarm) for key, alarm in play.alarms.items() if alarm.until > play.time},
            "actors": [actor_state(actor) for actor in roster.actors], "brains": brains,
            "roster": {"spawns": roster.spawns, "deaths": sorted(roster.local_deaths),
                       "seated_deaths": sorted(roster.seated_deaths), "materialized": roster.materialized},
            "trips": {key: {"seats": {vid: [a.id for a in crew] for vid, crew in trip.seats.items()},
                            "exits": trip.exits, "stopped_at": trip.stopped_at}
                      for key, trip in play.transports.trips.items()},
            "dropped": [[point, weapons(loadout)] for point, loadout in play.dropped],
            "road_charges": play.road_charges,
            "vehicle_poses": {key: vars(pose) for key, pose in play.transports.poses.items()},
            "vehicle_wrecks": {key: vars(wreck) for key, wreck in play.transports.wrecks.items()},
            "player_vehicle_id": play.transports.player_vehicle_id,
            "safehouse_stash": {key: weapons({weapon.spec.id: weapon})
                                for key, weapon in play.safehouse_stash.items()},
            "planted_charges": play.planted_charges,
            "inventory": {"carried": play.inventory.carried,
                          "carried_weapons": weapons(play.inventory.carried_weapons),
                          "shared_items": play.inventory.shared_items,
                          "shared_weapons": weapons(play.inventory.shared_weapons),
                          "stored": play.inventory.stored,
                          "ground": play.inventory.ground, "selected_throwable": play.inventory.selected_throwable,
                          "selected_sabotage_mode": play.inventory.selected_sabotage_mode},
            "throwables": play.throwables.snapshot(),
            "pending_events": [asdict(event) for event in play.events.pending],
            "random": play.combat.random.getstate(), "reports": play.campaign._reports,
            "resumed_at": play.campaign._resumed_at,
            "received": sorted(play.presence.received)}


def restore(play, row):
    state, roster = play.campaign.simulation.state, play.roster
    if set(row["runtime"]) != set(RUNTIME):
        raise ValueError("현장 저장 필드 불일치")
    for key in RUNTIME:
        setattr(play, key, row["runtime"][key])
    if not math.isfinite(play.time) or int(play.time + 1e-8) != state.world_time:
        raise ValueError("현장·캠페인 시각 불일치")
    play.operation_notes = restore_notes(state, row["operation_notes"])
    if any(note.source.startswith("poi:") and note.source[4:] not in play.poi_sites
           for note in play.operation_notes.values() if note.source):
        raise ValueError("잘못된 POI 정보 출처")
    completed = row.get("poi_completed", ())
    if not isinstance(completed, list) or not set(completed) <= set(play.poi_sites) or len(completed) != len(set(completed)):
        raise ValueError("잘못된 POI 임무 상태")
    play.poi_completed = set(completed)
    refresh_intelligence_view(play)
    for key, saved in row.get("alarms", {}).items():
        position, until = tuple(saved["position"]), saved["until"]
        report = tuple(saved["report"]) if saved.get("report") is not None else None
        if (key not in state.regions or len(position) != 2 or not all(map(math.isfinite, position))
                or report is not None and (len(report) != 2 or not all(map(math.isfinite, report)))
                or not math.isfinite(until) or until <= play.time):
            raise ValueError("잘못된 지역 경보 상태")
        play.alarms[key] = RegionAlarm(position, until, report)
    play.player = restore_actor(row["player"], play.specs, play.throwables.specs)
    play.transports.player = play.player
    play.respawn_site_id = row.get("respawn_site_id")
    if play.respawn_site_id is not None and (play.respawn_target is None or play.respawn_site_id not in play.respawn_sites):
        raise ValueError("잘못된 안전가옥 복귀 지점")
    play.world.update_chunks(play.player.xy)
    roster.actors[:] = [restore_actor(actor, play.specs, play.throwables.specs) for actor in row["actors"]]
    roster.by_id = {actor.id: actor for actor in roster.actors}
    documents = row.get("enemy_documents", {})
    if (not isinstance(documents, dict) or any(
            actor_id not in roster.by_id or roster.by_id[actor_id].hp > 0
            or not isinstance(document, (list, tuple)) or len(document) != 2
            or not isinstance(document[0], str) or document[0] not in state.operations
            or not isinstance(document[1], (list, tuple))
            or any(node not in state.nodes for node in document[1])
            for actor_id, document in documents.items())):
        raise ValueError("잘못된 적 소지 문서 상태")
    play.enemy_documents = {actor_id: (document[0], tuple(document[1]))
                            for actor_id, document in documents.items()}
    if len(roster.by_id) != len(roster.actors) or set(row["brains"]) != set(roster.by_id):
        raise ValueError("중복 병사 또는 AI 상태 누락")
    authored = {guard["id"] for guard in play.world.data.get("guards", ())}
    for actor in roster.actors:
        if actor.source_unit:
            if (actor.source_unit not in state.units or type(actor.member) is not int or actor.member < 0
                    or actor.id != f"{actor.source_unit}:{actor.member}" or actor.home_node not in state.nodes):
                raise ValueError("캠페인 병사 참조 불일치")
        elif actor.id not in authored or actor.member != -1:
            raise ValueError("현장 병사 참조 불일치")
    roster.index_members()
    roster.spawns = {key: tuple(point) for key, point in row["roster"]["spawns"].items()}
    roster.local_deaths, roster.seated_deaths = (set(row["roster"][key]) for key in ("deaths", "seated_deaths"))
    if (set(roster.spawns) != set(roster.by_id) or not roster.seated_deaths <= roster.local_deaths <= roster.by_id.keys()
            or any(roster.by_id[key].hp > 0 for key in roster.local_deaths)):
        raise ValueError("병사 손실·초기 위치 불일치")
    play.ai.brains.clear()
    for key, saved in row["brains"].items():
        brain = Brain([tuple(point) for point in saved["patrol"]])
        brain.waypoint, brain.incident = saved["waypoint"], saved["incident"]
        brain.radio_at, brain.contact_at, brain.sense_at = saved["radio_at"], saved["contact_at"], play.time
        brain.resupply_at = saved.get("resupply_at", 0.0)
        if type(brain.resupply_at) not in {float, int} or not math.isfinite(brain.resupply_at) or brain.resupply_at < 0:
            raise ValueError("잘못된 탄약 보급 재시도 시각")
        brain.radio = RadioState(**{key: tuples(value) for key, value in saved.get("radio", {}).items()})
        brain.memory = Knowledge(**{key: tuples(value) for key, value in saved["memory"].items()})
        started = brain.radio.started_at
        if started is not None and (not math.isfinite(started) or started > play.time
                                    or brain.contact_at is None or brain.memory.last_seen is None):
            raise ValueError("잘못된 무전 진행 상태")
        combat_values = {key: tuples(value) for key, value in saved["combat"].items()}
        combat_values.pop("return_fire_started_at", None)
        brain.combat = CombatState(**combat_values)
        for name in SEARCH:
            setattr(brain.search, name, saved["search"][name])
        brain.search.checked = set(map(tuples, saved["checked"]))
        if saved["priority"]:
            brain.search.priority_cue = SearchCue(**{**saved["priority"], "point": tuple(saved["priority"]["point"])})
        play.ai.brains[key] = brain
        point = brain.memory.last_seen or brain.memory.reported
        if brain.incident and point is not None:
            play.ai.incidents.setdefault(brain.incident, Incident(play.time, point))
    play.transports.trips = {key: Trip({vid: [roster.by_id[aid] for aid in crew] for vid, crew in trip["seats"].items()},
                                      {aid: tuple(point) for aid, point in trip["exits"].items()}, trip["stopped_at"])
                             for key, trip in row["trips"].items()}
    poses = row.get("vehicle_poses", {})
    wrecks = row.get("vehicle_wrecks", {})
    if (not isinstance(poses, dict) or not isinstance(wrecks, dict)
            or any(key not in state.vehicles or state.vehicles[key].status == "destroyed"
                   or not all(math.isfinite(value) for value in pose.values())
                   or not 0 <= pose["engine_hp"] <= vehicle_rules(state.vehicles[key].profile)["engine_hp"]
                   or not 0 <= pose["hull_hp"] <= vehicle_rules(state.vehicles[key].profile)["hull_hp"]
                   for key, pose in poses.items())
            or any(key not in state.vehicles or state.vehicles[key].status != "destroyed"
                   or row_wreck["id"] != key
                   or row_wreck.get("profile", "truck") != state.vehicles[key].profile
                   or not all(math.isfinite(value) for value in (row_wreck["x"], row_wreck["y"], row_wreck["heading"]))
                   for key, row_wreck in wrecks.items())):
        raise ValueError("잘못된 차량 상태")
    play.transports.poses = {key: VehiclePose(**pose) for key, pose in poses.items()}
    play.transports.wrecks = {key: Wreck(**item) for key, item in wrecks.items()}
    vehicle_id = row.get("player_vehicle_id")
    if vehicle_id is not None and (vehicle_id not in poses or state.vehicles[vehicle_id].operation_id is None):
        raise ValueError("잘못된 탑승 차량")
    play.transports.player_vehicle_id = vehicle_id
    charges = row.get("road_charges", [])
    if (not isinstance(charges, list) or any(len(point) != 2 or not all(math.isfinite(axis) for axis in point)
                                              for point in charges)):
        raise ValueError("잘못된 도로 C4 상태")
    play.road_charges = [tuple(point) for point in charges]
    play.dropped = [(tuple(point), restore_weapons(loadout, play.specs)) for point, loadout in row["dropped"]]
    for key, slot in row.get("safehouse_stash", {}).items():
        if key not in play.respawn_sites or len(slot) != 1:
            raise ValueError("잘못된 안전가옥 보관함")
        play.safehouse_stash[key] = next(iter(restore_weapons(slot, play.specs).values()))
    inventory = row["inventory"]
    play.inventory.carried = play.inventory.validate_items(inventory["carried"])
    play.inventory.carried_weapons = restore_weapons(inventory.get("carried_weapons", {}), play.specs)
    play.inventory.shared_items = play.inventory.validate_items(inventory.get("shared_items", {}))
    play.inventory.shared_weapons = restore_weapons(inventory.get("shared_weapons", {}), play.specs)
    if play.inventory.bag_weight > BAG_LIMIT + 1e-8:
        raise ValueError("가방 용량 초과")
    selection = inventory["selected_throwable"]
    if selection is not None and (selection not in play.inventory.carried or not selection.startswith("throwable:")):
        raise ValueError("잘못된 투척물 선택 상태")
    play.inventory.selected_throwable = selection
    mode = inventory.get("selected_sabotage_mode", "hand")
    if mode not in ("hand", "multitool", "c4"):
        raise ValueError("잘못된 시설 파괴 방식")
    play.inventory.selected_sabotage_mode = mode
    charges = row.get("planted_charges", {})
    site_ids = {site["id"] for site in play.world.facilities if site["campaign_id"]}
    site_ids.update(site["id"] + "#watch" for site in play.world.facilities
                    if site["campaign_id"] and site.get("watch_post"))
    site_ids.update(f"{site}#stock:{resource}" for site, resource, _ in play.supply_stacks)
    if (not isinstance(charges, dict) or not charges.keys() <= site_ids
            or any(type(floor) is not int or floor < 0 for floor in charges.values())):
        raise ValueError("잘못된 C4 설치 상태")
    play.planted_charges = dict(charges)
    play.throwables.restore(row["throwables"], play.time)
    play.inventory.stored = {key: play.inventory.validate_items(items) for key, items in inventory["stored"].items()}
    if not play.inventory.stored.keys() <= play.respawn_sites.keys():
        raise ValueError("잘못된 인벤토리 보관소")
    play.inventory.ground = []
    for point, items in inventory["ground"]:
        if len(point) != 2 or not all(math.isfinite(value) for value in point):
            raise ValueError("잘못된 현장 물자 위치")
        play.inventory.ground.append((tuple(point), play.inventory.validate_items(items)))
    for weapon in play.player.loadout.values():
        if weapon.stage == 0 and not weapon.reloading:
            play.inventory.stow_reserve(weapon)
    for actor in roster.actors:
        for weapon in actor.loadout.values():
            if weapon.reserve and weapon.stage == 0 and not weapon.reloading:
                key = f"ammo:{weapon.spec.ammo_type}"
                actor.inventory[key] = actor.inventory.get(key, 0) + weapon.reserve
                weapon.reserve = 0
    play.inventory.validate_cargo()
    play.inventory.sync_night_gear()
    play.combat.random.setstate(tuples(row["random"]))
    play.campaign._reports, play.campaign._resumed_at = row["reports"], row["resumed_at"]
    play.presence.received = set(map(tuple, row["received"]))
    roster.materialized = row["roster"]["materialized"]
    play._sync_guards()
    for event in row.get("pending_events", ()):
        kind, time, source, position, data = (event[key] for key in ("kind", "time", "source", "position", "data"))
        if (not isinstance(kind, str) or not isinstance(source, str) or not isinstance(data, dict)
                or type(time) not in (int, float) or not 0 <= time <= play.time
                or len(position) != 2 or any(type(axis) not in (int, float) or not math.isfinite(axis) for axis in position)):
            raise ValueError("잘못된 현장 대기 이벤트")
        play.events.emit_at(kind, time, source, tuple(position), {key: tuples(value) for key, value in data.items()})
