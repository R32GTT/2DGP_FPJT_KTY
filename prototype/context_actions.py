"""실제 현장 동작에서 선택지를 모아 공통 상호작용 UI에 제공한다."""

from dataclasses import dataclass
from functools import lru_cache
import json
import math
from pathlib import Path

from .geometry import Rect, segment_distance
from .interactions import _reachable_terminal, nearby_facility, use_facility
from .inventory import C4, MULTITOOL, CARGO_ITEMS, PICKUP_REACH
from .intelligence import (ENEMY_DOCUMENT_REACH, collect as collect_intel,
                           collect_enemy_document)
from .poi import collect as collect_poi
from .supply_stacks import nearby_containers


DATA_PATH = Path(__file__).parent / "data/context_actions.json"


@lru_cache(maxsize=1)
def definitions():
    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("labels"), dict):
        raise ValueError("지원하지 않는 상호작용 데이터")
    return data


@dataclass(frozen=True)
class ContextAction:
    key: tuple
    label: str
    kind: str
    target: object
    hold: bool = False
    mode: str | None = None
    resource: str | None = None


def _sabotage_modes(play):
    yield "hand"
    if play.inventory.carried.get(MULTITOOL):
        yield "multitool"
    if play.inventory.carried.get(C4):
        yield "c4"


def nearby_actions(play):
    """주변 대상과 가방의 현장 행동이 제공하는 동작을 빠짐없이 모은다."""
    if play.player.hp <= 0:
        return ()
    if play.transports.player_vehicle_id is not None:
        return (ContextAction(("vehicle_exit", play.transports.player_vehicle_id),
                              definitions()["labels"]["vehicle_exit"], "vehicle_exit", None),)
    world, point = play.world, play.player.xy
    data = definitions()
    labels = data["labels"]
    actions = []
    safehouse = nearby_facility(world, point)
    if safehouse and safehouse["kind"] == "safehouse":
        actions.append(ContextAction(("open_container", safehouse["id"]),
                                     labels["open_safehouse_container"], "open_container",
                                     ("safehouse", safehouse["id"])))
    else:
        for site_id, _ in nearby_containers(play):
            actions.append(ContextAction(("open_container", site_id), labels["open_stock_container"],
                                         "open_container", ("stock", site_id)))
    area = Rect(point[0] - 2, point[1] - 2, 4, 4)
    for collider in sorted(world.collider_index.query(area), key=lambda item: item.id):
        center = (collider.rect.x + collider.rect.w / 2, collider.rect.y + collider.rect.h / 2)
        if collider.kind == "door" and math.dist(point, center) <= 1.8:
            label = labels["door_close" if not collider.active else "door_open"]
            actions.append(ContextAction(("door", collider.id), label, "door", collider.id))
    if (play.player.position.floor == 0 and play.inventory.carried.get(C4)
            and any(segment_distance(*point, *segment) <= 2.5 for segment in play.road_segments)
            and all(math.dist(point, charge) >= 1.5 for charge in play.road_charges)):
        actions.append(ContextAction(("road_charge",), labels["road_charge"], "road_charge", None))
    state = play.campaign.simulation.state
    for site in play.poi_sites.values():
        if (site["id"] not in play.poi_completed
                and _reachable_terminal(world, point, site["position"], 1.8)):
            mission = site["mission"]
            actions.append(ContextAction(("poi_intel", site["id"]),
                                         f"{mission['name']} · {mission['label']}", "poi_intel", site))
    for site in world.facilities:
        if _reachable_terminal(world, point, site["terminal"], 1.8):
            facility = state.facilities.get(site["campaign_id"])
            for kind in data["facility_actions"].get(site["kind"], ("sabotage",) if facility else ()):
                if (kind == "safehouse_kit" and (play.player.loadout or not play.kit_available)
                        or kind == "intel" and (not world.campaign_map or facility is None
                                                or facility.damage == 100
                                                or state.nodes[site["service_node"]].position.floor
                                                != play.player.position.floor)
                        or kind == "relay" and (facility is None or facility.relay_disabled or facility.damage == 100)
                        or kind == "sabotage" and (facility is None or facility.damage == 100)):
                    continue
                if kind == "sabotage":
                    for mode in _sabotage_modes(play):
                        if mode == "c4" and site["id"] in play.planted_charges:
                            continue
                        actions.append(ContextAction((kind, site["id"], mode),
                                                     labels[f"sabotage_{mode}"].format(name=site["name"]),
                                                     kind, site, True, mode))
                else:
                    actions.append(ContextAction((kind, site["id"]), labels[kind].format(name=site["name"]),
                                                 kind, site, kind == "relay"))
        post = site.get("watch_post")
        if (post and state.facilities.get(site["campaign_id"])
                and not state.facilities[site["campaign_id"]].watch_disabled
                and state.facilities[site["campaign_id"]].damage < 100
                and _reachable_terminal(world, point, post[0], 1.5)):
            for mode in _sabotage_modes(play):
                if mode == "c4" and site["id"] + "#watch" in play.planted_charges:
                    continue
                actions.append(ContextAction(("watch", site["id"], mode),
                                             labels[f"watch_{mode}"].format(name=site["name"]),
                                             "watch", site, True, mode))
    for label, inventory_action in play.inventory.local_rows():
        actions.append(ContextAction(("inventory", repr(inventory_action)), label,
                                     "inventory", inventory_action))
        if inventory_action[0] == "facility_stock" and play.inventory.carried.get(C4):
            _, site_id, resource = inventory_action
            if f"{site_id}#stock:{resource}" not in play.planted_charges:
                site = play.facilities_by_id[site_id]
                actions.append(ContextAction(("stock_c4", site_id, resource),
                                             labels["stock_c4"].format(name=site["name"],
                                                                        resource=CARGO_ITEMS[resource][0]),
                                             "stock_c4", site, True, "c4", resource))
    if (not world.facilities and math.dist(point, world.crate) <= PICKUP_REACH
            and world.geometry.raycast(point, world.crate) is None):
        actions.append(ContextAction(("crate",), labels["crate"], "crate", None))
    for actor_id in play.enemy_documents:
        actor = play.roster.by_id.get(actor_id)
        if (actor is not None and actor.hp <= 0 and actor.position.floor == play.player.position.floor
                and math.dist(point, actor.xy) <= ENEMY_DOCUMENT_REACH
                and world.geometry.raycast(point, actor.xy, category="movement") is None):
            actions.append(ContextAction(("enemy_document", actor_id), labels["enemy_document"],
                                         "enemy_document", actor_id))
    for truck in play.transports.trucks:
        trip = play.transports.trips.get(truck.convoy.id)
        if (truck.stopped and trip is not None and play.transports.poses[truck.id].engine_hp > 0
                and math.dist(point, (truck.x, truck.y)) <= 4
                and all(actor.hp <= 0 or actor.id in trip.exits for actor in truck.crew[:2])):
            actions.append(ContextAction(("vehicle_enter", truck.id), labels["vehicle_enter"],
                                         "vehicle_enter", truck.id))
        if (play.player.position.floor == 0 and math.dist(point, (truck.x, truck.y)) <= 6
                and world.geometry.sight_clear(point, (truck.x, truck.y), floor=0)):
            actions.append(ContextAction(("vehicle_intel", truck.id), labels["vehicle_intel"],
                                         "vehicle_intel", truck))
    return tuple(actions)


def execute(play, action):
    if action.key not in {candidate.key for candidate in nearby_actions(play)}:
        return
    if action.kind == "door":
        play.use_door(action.target)
    elif action.kind == "road_charge":
        play.plant_road_charge()
    elif action.kind == "vehicle_enter":
        play.message = "운전석 탑승 · 이동키로 운전" if play.transports.board_player(action.target) else "탑승할 수 없음"
    elif action.kind == "vehicle_exit":
        play.message = "차량에서 내림" if play.transports.exit_player() else "차량을 멈춘 뒤 내릴 수 있음"
    elif action.kind == "intel":
        collect_intel(play, site=action.target)
    elif action.kind == "poi_intel":
        collect_poi(play, action.target)
    elif action.kind == "vehicle_intel":
        collect_intel(play, truck=action.target)
    elif action.kind == "enemy_document":
        collect_enemy_document(play, action.target)
    elif action.kind == "inventory":
        play.inventory.activate_action(action.target)
    elif action.kind == "open_container":
        play.inventory.open_container(*action.target)
    elif action.kind == "safehouse_kit":
        play.message = use_facility(play, action.target)
    elif action.kind == "crate":
        play.take_supplies()
