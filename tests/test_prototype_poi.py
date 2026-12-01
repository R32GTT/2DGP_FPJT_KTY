"""절차 생성 POI의 배치, 수색, 정보 공개와 저장을 확인한다."""

from pathlib import Path
import tempfile
import unittest

from campaign.models import Position

from prototype.context_actions import execute, nearby_actions
from prototype.generated_world import generate_world
from prototype.savegame import load_game, save_game
from prototype.simulation import PlaySimulation


class PoiTests(unittest.TestCase):
    def test_village_has_no_floor_and_reveals_meeting_site(self):
        play = PlaySimulation(generate_world(42, region_count=2))
        village = next(site for site in play.poi_sites.values()
                       if site["mission"]["id"] == "village_records")
        meeting = next(site for site in play.poi_sites.values()
                       if site["mission"]["id"] == "elite_meeting")
        self.assertFalse(any(row["id"].startswith(village["id"] + "/")
                             for row in play.world.data["layers"]))
        self.assertNotIn(meeting["mission"]["id"],
                         {site["mission"].get("reveal") for site in play.poi_sites.values()
                          if site["id"] in play.poi_completed})
        play.player.position = Position(*village["position"])
        play.world.update_chunks(play.player.xy)
        action = next(action for action in nearby_actions(play) if action.kind == "poi_intel")
        execute(play, action)
        self.assertIn(village["id"], play.poi_completed)
        play.player.position = Position(*meeting["position"])
        play.world.update_chunks(play.player.xy)
        action = next(action for action in nearby_actions(play) if action.kind == "poi_intel")
        execute(play, action)
        self.assertIn(meeting["id"], play.poi_completed)
        self.assertTrue(any(note.source == f"poi:{meeting['id']}"
                            for note in play.operation_notes.values()))
        self.assertTrue(any(guard.id.startswith(meeting["id"] + "/guard/") for guard in play.guards))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "poi.json.gz"
            save_game(play, path)
            restored = load_game(path)
        self.assertIn(village["id"], restored.poi_completed)
        self.assertIn(meeting["id"], restored.poi_completed)
        self.assertEqual(restored.poi_sites[meeting["id"]]["mission"]["id"], "elite_meeting")


if __name__ == "__main__":
    unittest.main()
