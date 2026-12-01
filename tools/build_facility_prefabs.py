"""Compile declarative facility layouts into the runtime prefab JSON format.

Usage: python tools/build_facility_prefabs.py
"""

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "prototype/data"
OUTPUT = DATA / "prefabs"
WALL = 0.25
HALL_HALF_WIDTH = 1.5
ROOM_DOOR_WIDTH = 1.8


def compile_layout(layout):
    if layout.get("plan") == "ruins":
        return compile_ruins(layout)
    yard_width, yard_height = layout["yard"]
    width, height = layout["building"]
    left, right = -width / 2, width / 2
    top, bottom = -height / 2, height / 2
    quarter_y = height / 4
    room_x = (right + HALL_HALF_WIDTH) / 2
    open_doors = set(layout.get("open_doors", ()))
    stock = layout.get("stock_container")
    layers = [
        {"id": "yard", "rect": [-yard_width / 2, -yard_height / 2, yard_width, yard_height],
         "style": "yard", "image": "", "color": layout["colors"]["yard"]},
        {"id": "front_approach", "rect": [-1.6, bottom, 3.2, yard_height / 2 - bottom],
         "style": "pavement", "image": "", "color": [111, 111, 101]},
        {"id": "rear_approach", "rect": [-1.2, -yard_height / 2, 2.4, top + yard_height / 2],
         "style": "pavement", "image": "", "color": [109, 109, 99]},
        {"id": "corridor", "rect": [-HALL_HALF_WIDTH, top, 2 * HALL_HALF_WIDTH, height],
         "style": "floor", "image": "", "color": layout["colors"]["front"]},
    ]
    for side, x in (("west", left), ("east", HALL_HALF_WIDTH)):
        room_width = right - HALL_HALF_WIDTH
        if side == "west":
            room_width = -HALL_HALF_WIDTH - left
        for half, y, color in (("north", top, layout["colors"]["rear"]),
                               ("south", 0, layout["colors"]["front"])):
            layers.append({"id": f"{half}_{side}", "rect": [x, y, room_width, height / 2],
                           "style": "floor", "image": "", "color": color})

    colliders = []

    def wall_with_doors(name, start, end, axis, fixed, openings):
        cursor = start
        for index, (center, span, door_name, material) in enumerate(sorted(openings)):
            gap_start, gap_end = center - span / 2, center + span / 2
            if gap_start > cursor:
                rect = ([cursor, fixed - WALL / 2, gap_start - cursor, WALL] if axis == "x"
                        else [fixed - WALL / 2, cursor, WALL, gap_start - cursor])
                colliders.append({"id": f"{name}_wall_{index}", "rect": rect})
            door_rect = ([gap_start, fixed - WALL / 2, span, WALL] if axis == "x"
                         else [fixed - WALL / 2, gap_start, WALL, span])
            colliders.append({"id": door_name, "rect": door_rect, "kind": "door",
                              "material": material, "ai_access": True, "active": door_name not in open_doors,
                              **({"rotation": 90} if axis == "y" else {})})
            cursor = gap_end
        if cursor < end:
            rect = ([cursor, fixed - WALL / 2, end - cursor, WALL] if axis == "x"
                    else [fixed - WALL / 2, cursor, WALL, end - cursor])
            colliders.append({"id": f"{name}_wall_end", "rect": rect})

    wall_with_doors("front", left, right, "x", bottom,
                    [(0, layout["main_door"], "door_yard", layout.get("main_door_material", "wood"))])
    wall_with_doors("rear", left, right, "x", top,
                    [(0, layout["rear_door"], "door_rear", "metal")])
    colliders.extend((
        {"id": "outer_west", "rect": [left - WALL / 2, top, WALL, height]},
        {"id": "outer_east", "rect": [right - WALL / 2, top, WALL, height]},
    ))
    if layout.get("plan", "four_room") == "four_room":
        for side, x in (("west", -HALL_HALF_WIDTH), ("east", HALL_HALF_WIDTH)):
            wall_with_doors(f"divider_{side}", top, bottom, "y", x,
                            [(-quarter_y, ROOM_DOOR_WIDTH, f"door_{side}_north", "wood"),
                             (quarter_y, ROOM_DOOR_WIDTH, f"door_{side}_south", "wood")])
        for side, start, end, center in (("west", left, -HALL_HALF_WIDTH, -room_x),
                                         ("east", HALL_HALF_WIDTH, right, room_x)):
            wall_with_doors(f"room_{side}", start, end, "x", 0,
                            [(center, ROOM_DOOR_WIDTH, f"door_{side}_link", "wood")])
    elif layout["plan"] != "open_hall":
        raise ValueError(f"Unknown floor plan: {layout['plan']}")
    colliders.extend(layout.get("props", ()))
    if stock:
        colliders.append({"id": "stock_container", "rect": stock["rect"],
                          "kind": "stock_container", "material": "metal"})

    side_x = right + 2
    back_y, front_y = top - 2, bottom + 2
    nodes = {
        "vehicle_gate": [0, yard_height / 2], "front_yard": [0, front_y],
        "entry_outside": [0, bottom + 0.9], "entry_inside": [0, bottom - 0.9],
        "corridor_front": [0, quarter_y], "corridor_center": [0, 0],
        "corridor_rear": [0, -quarter_y], "rear_inside": [0, top + 0.9],
        "rear_outside": [0, top - 0.9], "rear_yard": [0, back_y],
        "west_front": [-side_x, front_y], "west_back": [-side_x, back_y],
        "east_front": [side_x, front_y], "east_back": [side_x, back_y],
    }
    edges = [
        ["vehicle_gate", "front_yard"], ["front_yard", "entry_outside"],
        ["entry_outside", "entry_inside"], ["entry_inside", "corridor_front"],
        ["corridor_front", "corridor_center"], ["corridor_center", "corridor_rear"],
        ["corridor_rear", "rear_inside"], ["rear_inside", "rear_outside"],
        ["rear_outside", "rear_yard"],
        ["front_yard", "west_front"], ["west_front", "west_back"],
        ["west_back", "rear_yard"], ["rear_yard", "east_back"],
        ["east_back", "east_front"], ["east_front", "front_yard"],
    ]
    for side, sign in (("west", -1), ("east", 1)):
        for half, y, corridor in (("north", -quarter_y, "corridor_rear"),
                                  ("south", quarter_y, "corridor_front")):
            prefix = f"{side}_{half}"
            nodes[prefix] = [sign * room_x, y]
            nodes[f"{prefix}_door_out"] = [sign * (HALL_HALF_WIDTH - 0.7), y]
            nodes[f"{prefix}_door_in"] = [sign * (HALL_HALF_WIDTH + 0.7), y]
            edges.extend(([corridor, f"{prefix}_door_out"],
                          [f"{prefix}_door_out", f"{prefix}_door_in"],
                          [f"{prefix}_door_in", prefix]))
        edges.append([f"{side}_north", f"{side}_south"])

    markers = dict(layout.get("markers", {}))
    if stock:
        markers["stock_access"] = stock["access"]
    for key, point in markers.items():
        nodes[key] = point
        nearest = min((node for node in nodes if node != key),
                      key=lambda node: (nodes[node][0] - point[0]) ** 2 + (nodes[node][1] - point[1]) ** 2)
        edges.append([key, nearest])

    guard_posts = [
        {"route": ["front_yard"], "facing": [0, 1]},
        {"route": ["front_yard", "entry_outside", "entry_inside", "corridor_front",
                   "corridor_rear", "rear_inside", "rear_outside", "rear_yard",
                   "west_back", "west_front"], "facing": [0, 1]},
        {"route": ["west_front", "west_back", "rear_yard", "east_back", "east_front", "front_yard"],
         "facing": [0, 1]},
        {"route": ["corridor_front", "corridor_rear"], "facing": [0, -1]},
        {"route": ["west_north", "west_south"], "facing": [0, 1]},
        {"route": ["east_north", "east_south"], "facing": [0, 1]},
    ]
    return {
        "format": "revenant.facility_prefab.v1", "id": layout["id"],
        "version": layout["version"], "name": layout["name"], "kind": layout["kind"],
        "region_sizes": layout["region_sizes"],
        "bounds": [-yard_width / 2, -yard_height / 2, yard_width, yard_height],
        "terminal_node": layout["terminal"],
        "connectors": {
            "vehicle": {"position": [0, yard_height / 2], "direction": [0, 1],
                        "width_m": layout.get("road_width_m", 3),
                        "node": "vehicle_gate"},
            "pedestrian": {"position": nodes["entry_outside"], "direction": [0, 1],
                           "width_m": layout["main_door"], "node": "entry_outside"},
        },
        "layers": layers,
        "lights": [
            {"id": "front_room", "position": [0, quarter_y], "radius": 6,
             "color": [255, 229, 190], "intensity": 0.85},
            {"id": "rear_room", "position": [0, -quarter_y], "radius": 6,
             "color": [215, 231, 255], "intensity": 0.8},
        ],
        "colliders": colliders, "navigation": nodes, "navigation_edges": edges,
        "guard_posts": guard_posts,
        **({"poi_guards": layout["poi_guards"]} if layout.get("poi_guards") else {}),
        **({"guard_weapon": layout["guard_weapon"]} if layout.get("guard_weapon") else {}),
        **({"stock_container": {"rect": stock["rect"], "access_node": "stock_access"}}
           if stock else {}),
    }


def compile_ruins(layout):
    width, height = layout["yard"]
    nodes = {"entry": [0, height / 2], "center": [0, 0], "rear": [0, -height / 2 + 2],
             "west": [-width / 2 + 3, 0], "east": [width / 2 - 3, 0],
             **layout["markers"]}
    return {
        "format": "revenant.facility_prefab.v1", "id": layout["id"],
        "version": layout["version"], "name": layout["name"], "kind": layout["kind"],
        "region_sizes": layout["region_sizes"], "bounds": [-width / 2, -height / 2, width, height],
        "terminal_node": layout["terminal"],
        "connectors": {"vehicle": {"position": nodes["entry"], "direction": [0, 1],
                                    "width_m": 3, "node": "entry"},
                       "pedestrian": {"position": nodes["entry"], "direction": [0, 1],
                                      "width_m": 3, "node": "entry"}},
        "layers": [], "lights": [], "colliders": layout["props"],
        "navigation": nodes,
        "navigation_edges": [["entry", "center"], ["center", "rear"],
                             ["center", layout["terminal"]]],
        "guard_posts": []
    }


def main():
    source = json.loads((DATA / "prefab_blueprints.json").read_text(encoding="utf-8"))
    if source["format"] != "revenant.facility_blueprints.v1":
        raise ValueError("Unsupported prefab blueprint format")
    for layout in source["layouts"]:
        definition = compile_layout(layout)
        path = OUTPUT / f"{layout['id']}.json"
        path.write_text(json.dumps(definition, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(path.relative_to(ROOT))


if __name__ == "__main__":
    main()
