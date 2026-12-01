"""보이는 현장 행동과 실제 실행 경로가 일치하는지 확인한다."""

import ctypes
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

import sdl2

from campaign.models import Position
from prototype.context_actions import execute, nearby_actions
from prototype.controls import Controls
from prototype.generated_world import generate_world
from prototype.inventory import C4, MULTITOOL
from prototype.intelligence import restore_notes
from prototype.savegame import load_game, save_game
from prototype.settings import AppSettings, key
from prototype.simulation import PlaySimulation
from prototype.tutorial import displayed_lines, pages


SCENE = Path(__file__).resolve().parents[1] / "prototype/scenarios/two_region_campaign.json"


class ContextActionTests(TestCase):
    def test_enemy_document_search_reveals_partial_route_once_and_survives_save(self):
        play = PlaySimulation(generate_world(42, region_count=2))
        actor = next(guard for guard in play.guards if guard.source_unit)
        actor.hp = 0
        play.events.emit("killed", play.time, actor)
        play._dispatch()
        self.assertIn(actor.id, play.enemy_documents)
        play.player.position = Position(actor.position.x, actor.position.y, actor.position.floor)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "field.json.gz"
            save_game(play, path)
            restored = load_game(path)
            action = next(item for item in nearby_actions(restored) if item.kind == "enemy_document")
            execute(restored, action)
            self.assertNotIn(actor.id, restored.enemy_documents)
            self.assertFalse(any(item.kind == "enemy_document" for item in nearby_actions(restored)))
            note = next(note for note in restored.operation_notes.values() if note.source == f"enemy:{actor.id}")
            self.assertLessEqual(len(note.route), 2)
            self.assertFalse(note.cargo)
            save_game(restored, path)
            reloaded = load_game(path)
        self.assertEqual(reloaded.operation_notes[note.operation_id], note)

    def test_hq_shows_records_relay_sabotage_and_every_local_inventory_action(self):
        play = PlaySimulation(SCENE)
        site = next(site for site in play.world.facilities if site["kind"] == "hq")
        play.player.position = Position(*site["terminal"])
        actions = nearby_actions(play)
        self.assertTrue({"intel", "relay", "sabotage"} <= {action.kind for action in actions})
        self.assertEqual([action.target for action in actions if action.kind == "inventory"],
                         [action for _, action in play.inventory.local_rows()])
        execute(play, next(action for action in actions if action.kind == "intel"))
        self.assertTrue(play.operation_notes)
        note = next(iter(play.operation_notes.values()))
        self.assertTrue(note.cargo)
        self.assertEqual(restore_notes(play.campaign.simulation.state, [vars(note)])[note.operation_id], note)
        relay = next(action for action in actions if action.kind == "relay")
        for _ in range(100):
            play.update_facility_interaction(True, selected=relay)
        self.assertTrue(play.campaign.simulation.state.facilities[site["id"]].relay_disabled)
        self.assertFalse(any(action.kind == "relay" for action in nearby_actions(play)))

    def test_available_sabotage_methods_and_stock_charge_are_all_listed(self):
        play = PlaySimulation(SCENE)
        site = next(site for site in play.world.facilities if site["kind"] == "hq")
        play.player.position = Position(*site["terminal"])
        play.inventory.carried.update({MULTITOOL: 1, C4: 1})
        actions = nearby_actions(play)
        self.assertEqual({action.mode for action in actions if action.kind == "sabotage"},
                         {"hand", "multitool", "c4"})
        charge = next(action for action in actions if action.kind == "stock_c4")
        for _ in range(125):
            play.update_facility_interaction(True, selected=charge)
        self.assertIn(f"{site['id']}#stock:{charge.resource}", play.planted_charges)

    def test_door_option_uses_the_selected_door(self):
        play = PlaySimulation(SCENE)
        door = next(collider for collider in play.world.geometry.objects.values()
                    if collider.kind == "door" and collider.active)
        center = (door.rect.x + door.rect.w / 2, door.rect.y + door.rect.h / 2)
        point = (center[0] + 1.2, center[1]) if door.rect.w < door.rect.h else (center[0], center[1] + 1.2)
        play.player.position = Position(*point)
        action = next(option for option in nearby_actions(play)
                      if option.kind == "door" and option.target == door.id)
        before = door.active
        execute(play, action)
        self.assertNotEqual(door.active, before)

    def test_communications_console_provides_regional_operation_records(self):
        play = PlaySimulation(SCENE)
        site = next(site for site in play.world.facilities if site["kind"] == "comms")
        play.player.position = Position(*site["terminal"])
        action = next(option for option in nearby_actions(play) if option.kind == "intel")
        execute(play, action)
        self.assertTrue(any(note.source == site["id"] for note in play.operation_notes.values()))

    def test_tutorial_uses_current_binding(self):
        settings = AppSettings()
        settings.bindings["supplies"] = key(sdl2.SDLK_q)
        lines = displayed_lines(pages()[1], settings.bindings)
        self.assertTrue(any("Q" in line for line in lines))
        self.assertFalse(any("{bind:" in line for line in lines))

    def test_focus_loss_requests_the_real_pause_menu_and_wheel_selects_actions(self):
        controls = Controls(AppSettings())
        lost = sdl2.SDL_Event()
        lost.type = sdl2.SDL_WINDOWEVENT
        lost.window.event = sdl2.SDL_WINDOWEVENT_FOCUS_LOST
        wheel = sdl2.SDL_Event()
        wheel.type = sdl2.SDL_MOUSEWHEEL
        wheel.wheel.y = -1
        events = [lost, wheel]

        def poll(pointer):
            if not events:
                return 0
            ctypes.memmove(pointer, ctypes.byref(events.pop(0)), ctypes.sizeof(sdl2.SDL_Event))
            return 1

        with patch("sdl2.SDL_PollEvent", side_effect=poll):
            actions = controls.poll(object(), context_active=True)
        self.assertTrue(controls.pause_requested)
        self.assertEqual(controls.pause_page, "menu")
        self.assertFalse(controls.paused)
        self.assertEqual(actions, [("context_scroll", -1)])
