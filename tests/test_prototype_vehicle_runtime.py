"""차량 제원, 현장 차단과 운전의 공통 경로를 확인한다."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from campaign.models import Position
from prototype.context_actions import execute, nearby_actions
from prototype.generated_world import generate_world
from prototype.inventory import C4
from prototype.savegame import load_game, save_game
from prototype.simulation import PlaySimulation
from prototype.vehicle_specs import vehicle_rules


class VehicleRuntimeTests(TestCase):
    @staticmethod
    def convoy():
        play = PlaySimulation(generate_world(42, region_count=2))
        play.campaign.advance_to(40)
        play.time = 40.0
        play._sync_guards()
        truck = next(item for item in play.transports.trucks if item.crew and not item.stopped)
        return play, truck

    def test_generated_vehicle_uses_its_profile(self):
        play, truck = self.convoy()
        self.assertEqual(truck.profile, play.campaign.simulation.state.vehicles[truck.id].profile)
        self.assertEqual(truck.size, vehicle_rules(truck.profile)["size"])

    def test_engine_damage_stops_vehicle_and_dismounts_crew(self):
        play, truck = self.convoy()
        play.transports.damage_vehicle(truck, truck.spec["engine_hp"],
                                       truck.world_point(truck.spec["engine_start_x"] + 0.5, 0))
        play._sync_guards()
        operation = play.campaign.simulation.state.operations[truck.convoy.id]
        self.assertEqual(operation.waiting_reason, "engine_disabled")
        self.assertTrue(play.transports.dismounted)

    def test_driver_shot_allows_player_to_drive_and_save(self):
        play, truck = self.convoy()
        play.combat._damage(truck.crew[0], 1000, play.time, vehicle_id=truck.id, incoming=truck.heading)
        play._dispatch()
        play._sync_guards()
        truck = next(item for item in play.transports.trucks if item.id == truck.id)
        self.assertTrue(truck.stopped)
        self.assertTrue(play.transports.dismounted)
        play.player.position = Position(*truck.world_point(0, -2))
        execute(play, next(item for item in nearby_actions(play) if item.kind == "vehicle_enter"))
        start = play.transports.poses[truck.id].x, play.transports.poses[truck.id].y
        for _ in range(30):
            play.step((0, -1))
        pose = play.transports.poses[truck.id]
        self.assertNotEqual((pose.x, pose.y), start)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "vehicle.json.gz"
            save_game(play, path)
            loaded = load_game(path)
        self.assertEqual(loaded.transports.player_vehicle_id, truck.id)
        self.assertAlmostEqual(loaded.transports.poses[truck.id].x, pose.x)

    def test_road_charge_destroys_vehicle_without_control_switch(self):
        play, truck = self.convoy()
        play.player.position = Position(truck.x, truck.y)
        play.inventory.carried[C4] = 1
        actions = nearby_actions(play)
        self.assertFalse(any(item.kind == "road" for item in actions))
        execute(play, next(item for item in actions if item.kind == "road_charge"))
        self.assertEqual(len(play.road_charges), 1)
        play.player.position = Position(truck.x + 10, truck.y + 10)
        play.detonate_charges()
        self.assertIn(truck.id, play.transports.wrecks)
        self.assertEqual(play.campaign.simulation.state.vehicles[truck.id].status, "destroyed")
