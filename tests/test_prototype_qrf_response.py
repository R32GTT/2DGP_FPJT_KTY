"""보고를 받은 현장 병력과 차량 QRF의 도착 행동을 확인한다."""

import math
import unittest

from campaign.models import Position
from prototype.generated_world import generate_world
from prototype.simulation import PlaySimulation


class QRFResponseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scene = generate_world(42, region_count=2)

    def setUp(self):
        self.play = PlaySimulation(self.scene)
        self.site = next(site for site in self.play.world.facilities
                         if site["kind"] == "warehouse" and site.get("campaign_id"))

    def test_facility_alarm_sends_nearby_guards_to_reported_point(self):
        play = self.play
        point = tuple(self.site["terminal"])
        play.raise_facility_alarm(self.site["campaign_id"], point)
        responders = [actor for actor in play.guards
                      if play.ai.brains[actor.id].memory.report_source == play.player.id]
        self.assertTrue(responders)
        self.assertTrue(any("/warehouse/" in actor.id for actor in responders))
        self.assertTrue(all(play.ai.brains[actor.id].memory.reported == point for actor in responders))
        play.ai.update(play.guards, play.player, 0.1)
        self.assertTrue(all(actor.state in {"search", "combat_guard"} for actor in responders))

    def test_motor_qrf_dismounts_in_sequence_and_keeps_positions(self):
        play = self.play
        state = play.campaign.simulation.state
        result = play.campaign.report_facility_attack(
            self.site["campaign_id"], tuple(self.site["terminal"]), play.time)
        operation = state.operations[result[1]]
        self.assertEqual(operation.kind, "motor_qrf")

        # 출발지는 화면 밖으로 두고 도착지에서 현장 승하차를 관찰한다.
        play.roster.materialized = False
        for second in range(1, 400):
            play.campaign.advance_to(second)
            play.time = float(second)
            if operation.phase == "outbound" and not play.roster.materialized:
                play.roster.materialized = True
                play.player.position = Position(*self.site["terminal"])
            play._sync_guards()
            if operation.phase == "unloading":
                break
        self.assertEqual(operation.phase, "unloading")
        members = [actor for unit_id in operation.unit_ids for actor in play.roster.by_unit[unit_id]]
        truck = next(truck for truck in play.transports.trucks if truck.convoy.id == operation.id)
        trip = play.transports.trips[operation.id]
        self.assertEqual(len(trip.exits), 1)

        play.time = second + 0.3
        play._sync_guards()
        self.assertEqual(len(trip.exits), 2)
        play.time = second + 0.9
        play._sync_guards()
        self.assertEqual(len(trip.exits), len(members))
        self.assertTrue(all(math.dist(actor.xy, (truck.x, truck.y)) < 6 for actor in members))
        self.assertTrue(all(play.ai.brains[actor.id].memory.reported == tuple(operation.report_xy)
                            for actor in members))
        self.assertEqual(len(play.guards), len({actor.id for actor in play.guards}))
        exits = {actor.id: actor.xy for actor in members}

        play.campaign.advance_to(second + 2)
        play.time = float(second + 2)
        play._sync_guards()
        self.assertEqual(operation.phase, "completed")
        self.assertEqual({actor.id: actor.xy for actor in members}, exits)
        self.assertTrue(all(actor.present for actor in members))
        play.ai.update(play.guards, play.player, play.time)
        self.assertTrue(all(actor.state in {"search", "combat_guard"} for actor in members))

    def test_redeployment_walks_from_truck_into_facility_patrol(self):
        play = self.play
        state = play.campaign.simulation.state
        operation = next(operation for operation in state.operations.values()
                         if operation.kind == "redeployment" and operation.destination_id.startswith("region/1"))
        site = next(site for site in play.world.facilities
                    if site["campaign_id"] == operation.destination_id)
        play.player.position = Position(*site["terminal"])
        arrived_at = None
        arrival_positions = {}
        before_completion = {}
        for _ in range(60 * 70):
            play.step()
            if operation.phase == "unloading" and arrived_at is None:
                arrived_at = play.time
                self.assertEqual(len(play.transports.trips[operation.id].exits), 1)
                members = [actor for unit_id in operation.unit_ids for actor in play.roster.by_unit[unit_id]]
                arrival_positions = {actor.id: actor.xy for actor in members if actor.id in play.transports.trips[operation.id].exits}
            if operation.phase == "unloading":
                before_completion = {actor.id: actor.xy for actor in members
                                     if actor.id in play.transports.trips[operation.id].exits}
            if operation.phase == "completed" and before_completion:
                self.assertTrue(all(math.dist(actor.xy, before_completion[actor.id]) < 1
                                    for actor in members))
                break
        self.assertIsNotNone(arrived_at)
        self.assertEqual(operation.phase, "completed")
        self.assertTrue(all(actor.present for actor in members))
        self.assertEqual(len(play.guards), len({actor.id for actor in play.guards}))

        for _ in range(60 * 8):
            play.step()
        self.assertTrue(any(len(play.ai.brains[actor.id].patrol) > 1 for actor in members))
        self.assertTrue(any(math.dist(actor.xy, arrival_positions[actor.id]) > 3
                            for actor in members if actor.id in arrival_positions))
        self.assertTrue(any(actor.state == "patrol" for actor in members))


if __name__ == "__main__":
    unittest.main()
