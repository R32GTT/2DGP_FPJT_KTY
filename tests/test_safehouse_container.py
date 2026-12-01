"""E 보관함 화면의 독립적인 넣기·꺼내기와 공유 저장."""

from pathlib import Path
import tempfile
import unittest

from campaign.models import Position
from prototype.context_actions import execute, nearby_actions
from prototype.generated_world import generate_world
from prototype.inventory_ui import build_inventory_layout
from prototype.savegame import load_game, save_game
from prototype.simulation import PlaySimulation
from prototype.weapons import WeaponState


class ContainerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scene = generate_world(42, region_count=2)

    def test_safehouse_put_take_without_pistol_swap_and_share(self):
        play = PlaySimulation(self.scene)
        first, second = [site for site in play.world.facilities if site["kind"] == "safehouse"]
        play.player.position = Position(*first["terminal"])
        play.world.update_chunks(play.player.xy)
        execute(play, next(action for action in nearby_actions(play)
                           if action.kind == "open_container" and action.target[0] == "safehouse"))
        self.assertEqual(play.inventory.container, ("safehouse", first["id"]))
        pistol_before = play.player.weapon
        play.inventory.activate_action(("stash_gun", first))
        self.assertIs(play.player.weapon, pistol_before)

        warehouse = next(site for site in play.world.facilities if site["kind"] == "warehouse")
        play.campaign.simulation.apply_action({"type": "capture", "owner_id": warehouse["id"],
                                               "amount": {"supplies": 3}})
        play.inventory.carried["cargo:supplies"] = 3
        layout = build_inventory_layout(play.inventory, (1280, 720))
        source = next(row for row in layout.bag if row.key == ("bag", "cargo:supplies"))
        play.inventory.interact(source)
        self.assertEqual(play.inventory.shared_items["cargo:supplies"], 3)
        layout = build_inventory_layout(play.inventory, (1280, 720))
        stored_item = next(row for row in layout.floor if row.key == ("stored_item", "cargo:supplies"))
        play.inventory.interact(stored_item, shift=True)
        self.assertEqual(play.inventory.shared_items["cargo:supplies"], 2)
        self.assertEqual(play.inventory.carried["cargo:supplies"], 1)

        original = play.player.weapon
        slot = next(row for row in layout.slots if row.zone == "slot" and row.key == (2,))
        play.inventory.interact(slot, layout.drop_target(layout.floor_box[0] + 15,
                                                        layout.floor_box[3] - 15))
        self.assertIsNone(play.player.weapon)
        self.assertIn(original, play.inventory.shared_weapons.values())

        replacement = WeaponState.ready(play.specs["pistol_45"])
        play.player.loadout["pistol_45"] = replacement
        play.player.active_weapon = "pistol_45"
        layout = build_inventory_layout(play.inventory, (1280, 720))
        stored = next(row for row in layout.floor if row.key[0] == "stored_weapon")
        play.inventory.interact(stored)
        self.assertIs(play.player.weapon, replacement)
        self.assertIn(original, play.inventory.carried_weapons.values())

        play.player.position = Position(*second["terminal"])
        play.world.update_chunks(play.player.xy)
        self.assertTrue(play.inventory.open_container("safehouse", second["id"]))
        self.assertEqual(play.inventory.shared_items["cargo:supplies"], 2)
        layout = build_inventory_layout(play.inventory, (1280, 720))
        slot = next(row for row in layout.slots if row.zone == "slot" and row.key == (2,))
        play.inventory.interact(slot, layout.drop_target(layout.floor_box[0] + 15,
                                                        layout.floor_box[3] - 15))
        self.assertIn(replacement, play.inventory.shared_weapons.values())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "container.json.gz"
            save_game(play, path)
            restored = load_game(path)
        self.assertEqual(restored.inventory.shared_items["cargo:supplies"], 2)
        self.assertIn(replacement.spec.id,
                      {weapon.spec.id for weapon in restored.inventory.shared_weapons.values()})
        self.assertIn(original.spec.id, {weapon.spec.id for weapon in restored.inventory.carried_weapons.values()})
        restored.inventory.prepare_equipment(second["id"], "suppressor")
        self.assertEqual(restored.inventory.shared_items.get("cargo:supplies", 0), 0)
        self.assertEqual(restored.inventory.shared_items["suppressor"], 1)

    def test_stock_container_opens_its_own_inventory(self):
        play = PlaySimulation(self.scene)
        site = next(site for site in play.world.facilities if site["kind"] == "warehouse")
        play.player.position = Position(*play.supply_containers[site["id"]]["access"])
        play.world.update_chunks(play.player.xy)
        execute(play, next(action for action in nearby_actions(play)
                           if action.kind == "open_container" and action.target == ("stock", site["id"])))
        layout = build_inventory_layout(play.inventory, (1280, 720))
        self.assertEqual(layout.container, ("stock", site["id"]))
        self.assertTrue(layout.floor)
        resource = layout.floor[0].action[2]
        before = play.campaign.simulation.state.facilities[site["id"]].inventory[resource]
        play.inventory.interact(layout.floor[0])
        self.assertLess(play.campaign.simulation.state.facilities[site["id"]].inventory[resource], before)

    def test_existing_safehouse_items_move_into_shared_container(self):
        play = PlaySimulation(self.scene)
        first, second = [site for site in play.world.facilities if site["kind"] == "safehouse"]
        play.safehouse_stash[first["id"]] = WeaponState.ready(play.specs["ar_a"])
        play.inventory.stored[first["id"]] = {"ammo:rifle": 7}
        play.player.position = Position(*second["terminal"])
        play.world.update_chunks(play.player.xy)
        self.assertTrue(play.inventory.open_container("safehouse", second["id"]))
        self.assertFalse(play.safehouse_stash)
        self.assertFalse(play.inventory.stored)
        self.assertEqual(play.inventory.shared_items["ammo:rifle"], 7)
        self.assertIn("ar_a", {weapon.spec.id for weapon in play.inventory.shared_weapons.values()})


if __name__ == "__main__":
    unittest.main()
