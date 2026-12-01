"""시설 한 단위의 그림·벽·문·노드를 같은 변환으로 배치한다."""

from dataclasses import dataclass
import json
import math
import warnings

from .actors import Actor
from .geometry import Rect
from .search_bake import place_bake, source_hash, FORMAT as SEARCH_BAKE_FORMAT
from .tactical_bake import bake_definition as bake_tactics, place_bake as place_tactics


def has_walkable_access(definition):
    """차량 진입점에서 보행 입구와 시설 내부까지 플레이어 몸체가 통과할 수 있는지 확인한다."""
    nodes = definition["navigation"]
    connectors = definition["connectors"]
    vehicle = connectors["vehicle"]
    entrance = connectors.get("pedestrian", vehicle)
    # 부지 예약 여백(6m) 안에 충돌물과 보행 경로를 함께 유지한다.
    reserved = Rect(*definition["bounds"]).expanded(5)
    if any(reserved.segment_entry(point, point) is None
           for point in (*nodes.values(), entrance["position"])):
        return False
    if any(rect.x < reserved.x or rect.y < reserved.y or rect.right > reserved.right
           or rect.bottom > reserved.bottom for rect in (Rect(*row["rect"]) for row in definition["colliders"])):
        return False
    blockers = [Rect(*row["rect"]).expanded(Actor.radius) for row in definition["colliders"]
                if row.get("kind") != "door" and row.get("active", True)
                and "movement" in row.get("blocks", ("movement",))]

    def clear(a, b):
        return all(rect.segment_entry(a, b) is None for rect in blockers)

    start = vehicle["node"]
    if start not in nodes or math.dist(vehicle["position"], nodes[start]) > 1e-6:
        return False
    if entrance["node"] not in nodes or not clear(entrance["position"], nodes[entrance["node"]]):
        return False
    graph = {key: [] for key in nodes}
    for a, b in definition["navigation_edges"]:
        if a not in nodes or b not in nodes or not clear(nodes[a], nodes[b]):
            return False
        graph[a].append(b)
        graph[b].append(a)
    pending, visited = [start], {start}
    for key in pending:
        for other in graph[key]:
            if other not in visited:
                visited.add(other)
                pending.append(other)
    for post in definition.get("guard_posts", ()):
        route = post["route"]
        if not route or not set(route) <= visited:
            return False
        if not all(clear(nodes[a], nodes[b]) for a, b in zip(route, route[1:] + route[:1])):
            return False
    return ({entrance["node"], definition["terminal_node"]} <= visited
            and (definition["kind"] != "safehouse"
                 or any(clear((0, 0), nodes[key]) for key in visited)))


def generation_usable(definition):
    """배치 전에 새 프리팹의 확장·전술 베이크 입력을 검증한다."""
    if not has_walkable_access(definition):
        return False
    for kind in ("layers", "colliders"):
        ids = [row["id"] for row in definition[kind]]
        if len(ids) != len(set(ids)):
            return False
    return True


def rotate(point, turns):
    x, y = point
    return ((x, y), (-y, x), (-x, -y), (y, -x))[turns % 4]


@dataclass(frozen=True)
class Placement:
    id: str
    position: tuple
    turns: int = 0

    def point(self, value):
        x, y = rotate(value, self.turns)
        return self.position[0] + x, self.position[1] + y

    def rect(self, values):
        x, y, w, h = values
        points = [self.point(point) for point in ((x, y), (x + w, y), (x, y + h), (x + w, y + h))]
        left, top = min(p[0] for p in points), min(p[1] for p in points)
        return [left, top, max(p[0] for p in points) - left, max(p[1] for p in points) - top]


def load_catalog(root, *, strict=True):
    catalog = {}
    for path in sorted((root / "prototype/data/prefabs").glob("*.json")):
        try:
            definition = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(definition, dict) or definition.get("format") != "revenant.facility_prefab.v1":
                raise ValueError("지원하지 않는 시설 프리팹 형식")
        except (OSError, ValueError, TypeError) as error:
            if strict:
                raise ValueError(f"시설 프리팹을 읽을 수 없음: {path}") from error
            warnings.warn(f"시설 프리팹 제외: {path.name}: {error}", stacklevel=2)
            continue
        catalog[path.relative_to(root).as_posix()] = definition
    return catalog


def _placed_lights(definition, placement):
    result = []
    ids = set()
    for row in definition.get("lights", ()):
        key, point, radius, color = (row[name] for name in ("id", "position", "radius", "color"))
        intensity = row.get("intensity", 1.0)
        if (not isinstance(key, str) or not key or key in ids
                or len(point) != 2 or not all(type(axis) in (int, float) and math.isfinite(axis) for axis in point)
                or len(color) != 3 or any(type(channel) is not int or not 0 <= channel <= 255 for channel in color)
                or any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
                       for value in (radius, intensity))):
            raise ValueError(f"잘못된 프리팹 광원: {definition['id']}/{key}")
        ids.add(key)
        result.append({"id": f"facility/{placement.id}/{key}", "position": placement.point(point),
                       "radius": radius, "color": tuple(color), "intensity": intensity})
    return result


def expand_instances(scene, root):
    scene = {**scene,
             "layers": list(scene["layers"]),
             "colliders": list(scene["colliders"]),
             "navigation": dict(scene["navigation"]),
             "navigation_edges": list(scene["navigation_edges"]),
             "search_areas": dict(scene.get("search_areas", {})),
             "search_layouts": dict(scene.get("search_layouts", {})),
             "guards": list(scene.get("guards", ()))}
    definitions = {}
    search_bakes = {}
    tactical_bakes = {}
    scene["placed_prefabs"] = []
    scene["tactical_sites"] = {}
    for row in scene.get("prefab_instances", ()):
        path = root / row["prefab"]
        if path not in definitions:
            definitions[path] = json.loads(path.read_text(encoding="utf-8"))
        definition = definitions[path]
        if path not in search_bakes:
            bake_path = path.parent / "search_bakes" / path.name
            bake = json.loads(bake_path.read_text(encoding="utf-8")) if bake_path.exists() else None
            search_bakes[path] = (bake if bake is not None and bake.get("format") == SEARCH_BAKE_FORMAT
                                  and bake.get("source_hash") == source_hash(definition) else None)
            tactical_bakes[path] = bake_tactics(definition)
        if definition.get("format") != "revenant.facility_prefab.v1":
            raise ValueError(f"지원하지 않는 시설 프리팹: {path}")
        if row.get("version", definition["version"]) != definition["version"]:
            raise ValueError(f"시설 프리팹 버전 불일치: {path}")
        angle = row.get("rotation", 0)
        if angle % 90:
            raise ValueError("시설 배치는 90도 회전 단위여야 함")
        placement = Placement(row["id"], tuple(row["position"]), angle // 90)
        scene["tactical_sites"][row["id"]] = place_tactics(tactical_bakes[path], placement)
        prefix = row["id"] + "/"
        if any(item["id"] == row["id"] for item in scene["placed_prefabs"]):
            raise ValueError(f"중복 프리팹 배치 ID: {row['id']}")
        floors = []
        for layer in definition["layers"]:
            rect = placement.rect(layer["rect"])
            scene["layers"].append({**layer, "id": prefix + layer["id"], "rect": rect,
                                    "rotation": (layer.get("rotation", 0) + angle) % 360,
                                    "image_size": layer.get("image_size", layer["rect"][2:])})
            if layer.get("style") == "floor":
                floors.append(rect)
        for collider in definition["colliders"]:
            placed = {**collider, "id": prefix + collider["id"], "rect": placement.rect(collider["rect"]),
                      "rotation": (collider.get("rotation", 0) + angle) % 360}
            if collider.get("visual_layer"):
                placed["visual_layer"] = prefix + collider["visual_layer"]
            scene["colliders"].append(placed)
        for key, point in definition["navigation"].items():
            if prefix + key in scene["navigation"]:
                raise ValueError(f"중복 프리팹 이동 노드: {prefix + key}")
            scene["navigation"][prefix + key] = placement.point(point)
        scene["navigation_edges"].extend((prefix + a, prefix + b) for a, b in definition["navigation_edges"])
        scene.setdefault("search_areas", {})[row["id"]] = floors
        if search_bakes[path] is not None and row["id"] not in scene["search_layouts"]:
            scene["search_layouts"][row["id"]] = {"baked_search": place_bake(search_bakes[path], placement)}
        connectors = {key: {**connector, "position": placement.point(connector["position"]),
                            "direction": rotate(connector["direction"], placement.turns),
                            "node": prefix + connector["node"]}
                      for key, connector in definition["connectors"].items()}
        if row.get("road_node"):
            road_node = row["road_node"]
            vehicle_node = connectors["vehicle"]["node"]
            if math.dist(scene["navigation"][road_node], scene["navigation"][vehicle_node]) > 1e-6:
                raise ValueError(f"도로와 프리팹 차량 진입점 불일치: {row['id']}")
            scene["navigation_edges"].append((road_node, vehicle_node))
        guard_posts = []
        for post in definition.get("guard_posts", ()):
            dx, dy = rotate(post["facing"], placement.turns)
            route = [scene["navigation"][prefix + key] for key in post["route"]]
            guard_posts.append((route, math.atan2(dy, dx)))
        if definition["kind"] == "poi":
            for index, key in enumerate(definition.get("poi_guards", ())):
                scene["guards"].append({"id": f"{row['id']}/guard/{index}",
                                        "position": scene["navigation"][prefix + key],
                                        "patrol": guard_posts[min(index + 1, len(guard_posts) - 1)][0],
                                        "weapon": definition["guard_weapon"]})
        stock = definition.get("stock_container")
        scene["placed_prefabs"].append({"id": row["id"], "prefab_id": definition["id"],
                                       "version": definition["version"], "kind": definition["kind"],
                                       "rect": placement.rect(definition["bounds"]), "connectors": connectors,
                                       "terminal": prefix + definition["terminal_node"], "guard_posts": guard_posts,
                                       **({"stock_container": {"rect": placement.rect(stock["rect"]),
                                                               "access": scene["navigation"][prefix + stock["access_node"]]}}
                                          if stock else {}),
                                       "lights": _placed_lights(definition, placement)})
    return scene


def instantiate(row, definition):
    angle = row.get("rotation", 0)
    if angle % 90:
        raise ValueError("시설 배치는 90도 회전 단위여야 함")
    placement = Placement(row["id"], tuple(row["position"]), angle // 90)
    width, height = definition["size"]
    thick, door = definition.get("wall_thickness", 0.25), definition.get("door_width", 1.8)
    rect = [-width / 2, -height / 2, width, height]
    prefix = row["id"] + "/"
    layers = [{"id": prefix + "yard", "rect": placement.rect([-width / 2 - 5, -height / 2 - 5, width + 10, height + 10]),
               "style": "yard", "image": "", "color": [87, 94, 78]}]
    for role in ("floor", "walls"):
        layers.append({"id": prefix + role, "rect": placement.rect(rect), "style": role,
                       "image": f"assets/region/{row['prefab']}_{role}.png", "color": definition.get("color", [121, 130, 119]),
                       "rotation": angle, "image_size": [width, height]})
    walls = [(-width / 2, -height / 2, width, thick), (-width / 2, -height / 2, thick, height),
             (width / 2 - thick, -height / 2, thick, height),
             (-width / 2, height / 2 - thick, (width - door) / 2, thick),
             (door / 2, height / 2 - thick, (width - door) / 2, thick)]
    colliders = [{"id": prefix + f"wall_{index}", "rect": placement.rect(wall),
                  "visual_layer": prefix + "walls"} for index, wall in enumerate(walls)]
    colliders.append({"id": prefix + "door", "rect": placement.rect([-door / 2, height / 2 - thick, door, thick]),
                      "kind": "door", "active": row.get("closed", True),
                      "ai_access": row.get("ai_access", True), "material": "wood", "rotation": angle})
    for index, prop in enumerate(definition.get("props", [])):
        colliders.append({"id": prefix + f"prop_{index}", "rect": placement.rect(prop["rect"]),
                          "kind": prop.get("kind", "cover"), "material": prop.get("material", "wood"),
                          "rotation": angle})
    nodes = {prefix + "hall": placement.point((0, 0)),
             prefix + "inside": placement.point((0, height / 2 - 1.2)),
             prefix + "outside": placement.point((0, height / 2 + 1.2)),
             prefix + "terminal": placement.point(definition.get("terminal", (width / 4, 0)))}
    # 실외 순찰과 접근로를 시설 프리팹에 함께 둔다.
    corners = [(x, y) for x, y in ((-width / 2 - 4, -height / 2 - 4),
                                  (width / 2 + 4, -height / 2 - 4),
                                  (width / 2 + 4, height / 2 + 4),
                                  (-width / 2 - 4, height / 2 + 4))]
    for index, point in enumerate(corners):
        nodes[prefix + f"corner_{index}"] = placement.point(point)
    edges = [(prefix + "hall", prefix + "inside"), (prefix + "inside", prefix + "outside"),
             (prefix + "hall", prefix + "terminal"), (row["service_node"], prefix + "outside")]
    for index in range(4):
        edges.append((prefix + f"corner_{index}", prefix + f"corner_{(index + 1) % 4}"))
    edges.extend(((prefix + "corner_2", prefix + "outside"), (prefix + "corner_3", prefix + "outside")))
    facility = {"id": row["id"], "name": row["name"], "kind": row["prefab"],
                "rect": placement.rect(rect), "campaign_id": row.get("campaign_id", ""),
                "position": list(placement.position), "terminal": list(nodes[prefix + "terminal"]),
                "service_node": row["service_node"]}
    layout = definition.get("search_layout")
    if layout:
        facility["search_layout"] = {
            **layout,
            "corner_points": [placement.point(point) for point in layout.get("corner_points", ())],
            "observation_points": [placement.point(point) for point in layout.get("observation_points", ())],
            "entry_poses": [{"position": placement.point(pose["position"]), "look": placement.point(pose["look"])}
                            for pose in layout.get("entry_poses", ())],
        }
    return layers, colliders, nodes, edges, facility
