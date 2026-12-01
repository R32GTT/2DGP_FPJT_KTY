from copy import deepcopy
import json
from pathlib import Path
import unittest

from prototype.movement import move_actor
from prototype.prefabs import Placement, generation_usable
from prototype.simulation import PlaySimulation
from prototype.world import World


SCENE = Path(__file__).resolve().parents[1] / "prototype/scenarios/prefab_test.json"


class FacilityPrefabTests(unittest.TestCase):
    def test_generated_facilities_have_two_entries_and_indoor_outdoor_patrols(self):
        source = json.loads(SCENE.read_text(encoding="utf-8"))
        directory = SCENE.parents[1] / "data/prefabs"
        definitions = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(directory.glob("*.json"))]
        definitions = [row for row in definitions if row["kind"] != "poi"]
        self.assertEqual({row["kind"] for row in definitions},
                         {"safehouse", "hq", "comms", "warehouse", "garrison", "sam"})
        for definition in definitions:
            with self.subTest(prefab=definition["id"]):
                self.assertTrue(generation_usable(definition))
                self.assertIn("door_yard", {row["id"] for row in definition["colliders"]})
                self.assertIn("door_rear", {row["id"] for row in definition["colliders"]})
                building_width, building_height = next(
                    row["rect"][2:] for row in definition["layers"] if row["id"] == "corridor")
                self.assertGreater(building_height, 0)
                inside = lambda point: abs(point[1]) < building_height / 2
                routes = [[definition["navigation"][key] for key in post["route"]]
                          for post in definition["guard_posts"] if len(post["route"]) > 1]
                self.assertTrue(any(all(inside(point) for point in route) for route in routes))
                self.assertTrue(any(all(not inside(point) for point in route) for route in routes))
                self.assertTrue(any(any(inside(point) for point in route)
                                    and any(not inside(point) for point in route) for route in routes))
                for angle in (0, 90, 180, 270):
                    scene = deepcopy(source)
                    scene["bounds"] = [-60, -60, 120, 120]
                    scene["navigation"], scene["navigation_edges"] = {}, []
                    scene["prefab_instances"] = [{"id": "site", "prefab":
                                                  f"prototype/data/prefabs/{definition['id']}.json",
                                                  "position": [0, 0], "rotation": angle}]
                    world = World(scene)
                    placement = Placement("site", (0, 0), angle // 90)
                    terminal = placement.point(definition["navigation"][definition["terminal_node"]])
                    for entry in ("entry_outside", "rear_outside"):
                        start = placement.point(definition["navigation"][entry])
                        self.assertTrue(world.navigation.route(start, terminal, allow_doors=True),
                                        (definition["id"], angle, entry))

    def test_baked_search_matches_runtime_geometry_after_rotation(self):
        source = json.loads(SCENE.read_text(encoding="utf-8"))
        for prefab in ("field_comms_01", "field_hq_01", "field_warehouse_01"):
            for angle in (0, 90):
                with self.subTest(prefab=prefab, rotation=angle):
                    scene = deepcopy(source)
                    scene["navigation"], scene["navigation_edges"] = {}, []
                    scene["prefab_instances"] = [{"id": "site", "prefab": f"prototype/data/prefabs/{prefab}.json",
                                                  "position": [0, 0], "rotation": angle}]
                    baked = World(scene)
                    self.assertIn("baked_search", baked._search_layouts["site"][1])
                    scene["search_layouts"] = {"site": {}}
                    runtime = World(scene)
                    a, b = baked.search_areas[0], runtime.search_areas[0]
                    def normalized(rows):
                        return frozenset(tuple(round(value, 6) for value in point) for point in rows)

                    self.assertEqual(normalized(a.points), normalized(b.points))
                    self.assertEqual({normalized(rows) for rows in a.room_points.values()},
                                     {normalized(rows) for rows in b.room_points.values()})
                    self.assertEqual({normalized(rows) for rows in a.room_corners.values()},
                                     {normalized(rows) for rows in b.room_corners.values()})
                    for room, samples in a.room_points.items():
                        views = a.viewpoints[room]
                        self.assertLess(len(views), len(samples))
                        self.assertEqual(set(samples), set().union(*(a.view_coverage[point] for point in views)))

    def test_rotated_prefab_keeps_connectors_and_every_room_reachable(self):
        source = json.loads(SCENE.read_text(encoding="utf-8"))
        for angle in (0, 90, 180, 270):
            with self.subTest(rotation=angle):
                scene = deepcopy(source)
                scene["navigation"], scene["navigation_edges"] = {}, []
                scene["prefab_instances"] = [{**source["prefab_instances"][0], "position": [0, 0], "rotation": angle}]
                world = World(scene)
                instance, = world.data["placed_prefabs"]
                vehicle = instance["connectors"]["vehicle"]
                start = world.navigation.nodes[vehicle["node"]]
                self.assertEqual(tuple(vehicle["position"]), start)
                self.assertEqual(sum(abs(value) for value in vehicle["direction"]), 1)
                for key, point in world.navigation.nodes.items():
                    self.assertTrue(world.navigation.route(start, point, allow_doors=True), key)
                self.assertEqual(len(world.search_areas), 1)
                self.assertNotIn("placed_prefabs", world.source)
                self.assertEqual(World(world.source).data, world.data)

    def test_instances_have_independent_doors_and_player_can_enter(self):
        simulation = PlaySimulation(SCENE)
        self.assertEqual(len(simulation.world.data["placed_prefabs"]), 2)
        door = simulation.world.geometry.objects["hq_a/door_yard"]
        other = simulation.world.geometry.objects["hq_b/door_yard"]
        self.assertAlmostEqual(door.rect.w, 2.2)
        self.assertTrue(door.active and other.active)
        move_actor(simulation.player, (0, -1), simulation.world, 2, speed=3)
        self.assertGreater(simulation.player.position.y, door.rect.bottom)
        simulation.use_door()
        self.assertFalse(door.active)
        self.assertTrue(other.active)
        move_actor(simulation.player, (0, -1), simulation.world, 0.5, speed=3)
        self.assertLess(simulation.player.position.y, door.rect.y)
