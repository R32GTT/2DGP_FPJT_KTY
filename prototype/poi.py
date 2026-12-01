"""데이터 기반 POI 배치와 현장 정보 임무."""

from dataclasses import replace
from functools import lru_cache
import json
from pathlib import Path
import random

from shapely import box

from .geometry import Rect
from .intelligence import OperationNote, refresh_intelligence_view
from .prefabs import generation_usable, load_catalog
from .road_generation import road_surface


DATA_PATH = Path(__file__).parent / "data/poi_missions.json"


@lru_cache(maxsize=1)
def missions():
    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("missions"), list):
        raise ValueError("POI 임무 설정 오류")
    rows = {row["id"]: row for row in data["missions"]}
    if len(rows) != len(data["missions"]):
        raise ValueError("중복 POI 임무")
    return rows


def place_pois(seed, regions, sites, network, bounds, *, root):
    catalog = load_catalog(root)
    by_prefab = {definition["id"]: (path, definition) for path, definition in catalog.items()
                 if definition["kind"] == "poi" and generation_usable(definition)}
    road = road_surface(network).buffer(3)
    occupied = [Rect(*site["reserved"]) for site in sites]
    placed = []
    for mission in missions().values():
        path, definition = by_prefab[mission["prefab"]]
        width, height = definition["bounds"][2:]
        candidates = [*regions, {"id": "outskirts", "bounds": [bounds.x, bounds.y, bounds.w, bounds.h],
                                 "region_size": "xlarge"}]
        for region in candidates:
            if region["region_size"] not in definition["region_sizes"]:
                continue
            area = Rect(*region["bounds"])
            points = [(x, y) for x in range(int(area.x + width / 2 + 8), int(area.right - width / 2 - 8), 8)
                      for y in range(int(area.y + height / 2 + 8), int(area.bottom - height / 2 - 8), 8)]
            random.Random(f"poi:{seed}:{region['id']}:{mission['id']}").shuffle(points)
            for x, y in points:
                footprint = Rect(x - width / 2, y - height / 2, width, height)
                reserve = footprint.expanded(4)
                if any(reserve.overlaps(other) for other in occupied):
                    continue
                if road.intersects(box(reserve.x, reserve.y, reserve.right, reserve.bottom)):
                    continue
                nearest = min(regions, key=lambda row: (x - row["bounds"][0] - row["bounds"][2] / 2) ** 2
                              + (y - row["bounds"][1] - row["bounds"][3] / 2) ** 2)
                key = f"{nearest['id']}/poi/{mission['id']}"
                placed.append({"id": key, "prefab": path, "version": definition["version"],
                               "position": [x, y], "rotation": 0, "rect": [footprint.x, footprint.y,
                                                                            footprint.w, footprint.h],
                               "mission": mission["id"], "region_id": nearest["id"]})
                occupied.append(reserve)
                break
            else:
                continue
            break
    return placed


def sites(world):
    rules = missions()
    by_prefab = {row["prefab"]: row for row in rules.values()}
    placed = {row["id"]: row for row in world.data.get("poi_instances", ())}
    return {row["id"]: {"id": row["id"], "name": by_prefab[row["prefab_id"]]["name"],
                         "mission": by_prefab[row["prefab_id"]],
                         "position": tuple(world.data["navigation"][row["terminal"]]), "rect": row["rect"],
                         "region_id": placed[row["id"]]["region_id"]}
            for row in world.data.get("placed_prefabs", ())
            if row["prefab_id"] in by_prefab and row["id"] in placed}


def collect(play, site):
    mission = site["mission"]
    if site["id"] in play.poi_completed:
        play.message = "이미 확보한 정보입니다"
        return
    play.poi_completed.add(site["id"])
    if mission["operation_kinds"]:
        state = play.campaign.simulation.state
        region = site["region_id"]
        matching = (op for op in state.active_operations() if op.kind in mission["operation_kinds"]
                    and any(facility is not None and facility.region_id == region
                            for facility in (state.facilities.get(op.origin_id),
                                             state.facilities.get(op.destination_id))))
        operation = next(matching, None)
        if operation is not None:
            note = play.operation_notes.get(operation.id, OperationNote(operation.id))
            if note.source is None or note.source.startswith("enemy:"):
                play.operation_notes[operation.id] = replace(
                    note, source=f"poi:{site['id']}", recorded_at=state.world_time,
                    route=tuple(operation.route))
                refresh_intelligence_view(play)
    play.message = f"{mission['name']} 완료 · 정보 노트에 기록"
    play.intel_notice = (play.message, play.time + 4, True)
