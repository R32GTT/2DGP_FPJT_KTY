import math
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from campaign.models import Position
from prototype.actors import Actor
from prototype.ai import EnemyAI, Incident, SearchCue
from prototype.ai_state import Brain, Intent, MoveRequest, MoveStatus
from prototype.ai_motion import MotionController
from prototype.combat import Combat
from prototype.events import EventBus
from prototype.geometry import Collider, Rect, SpatialIndex
from prototype.indoor_search import IndoorSweep, SearchArea
from prototype.movement import move_actor
from prototype.navigation import Navigation
from prototype.perception import Knowledge, hear, observe
from prototype.simulation import PlaySimulation
from prototype.weapons import WeaponState, load_weapons, weapon_pose


DOOR_SCENE = Path(__file__).resolve().parents[1] / "prototype/scenarios/ai_door_queue.json"
FIELD_SCENE = DOOR_SCENE.with_name("field_proving_ground.json")


def field_approach(count, y=-65, distance=15):
    simulation = PlaySimulation(FIELD_SCENE)
    guards = simulation.guards[:count]
    for other in simulation.guards[count:]:
        other.hp = 0
    simulation.player.position = Position(0, y)
    for index, guard in enumerate(guards):
        guard.position = Position(-distance - 0.47 * (index % 3), y + 0.46 * (index // 3))
        guard.facing = 0
    return simulation, guards


def establish_contact(ai, guards, player, time=0):
    """Start a combat scenario after the guards have actually identified the player."""
    for guard in guards:
        brain = ai.brains[guard.id]
        brain.memory.visible = brain.memory.exposed = True
        brain.memory.recognition = 1.0
        brain.memory.vision_at = brain.memory.seen_at = time
        brain.memory.last_seen = player.xy
        brain.contact_at = time
        brain.combat.combat_alert_until = time + 5


class PrototypeAITests(unittest.TestCase):
    def test_move_result_distinguishes_arrival_failure_and_temporary_wait(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry))
        actor, brain = Actor("guard", Position(0, 0)), Brain([])
        motion = MotionController(world)
        goal = (2, 0)
        motion.move(actor, brain, Intent(), MoveRequest(goal), 0, 0)
        self.assertIs(brain.motion.status, MoveStatus.PLANNING)
        motion.move(actor, brain, Intent(), MoveRequest(goal), 0.1, 1)
        self.assertIs(brain.motion.status, MoveStatus.MOVING)
        motion.record_step(brain, Actor("blocker", Position(1, 0)), 0.2)
        self.assertIs(brain.motion.status, MoveStatus.WAITING)
        actor.position = Position(*goal)
        motion.record_step(brain, None, 0.3)
        motion.move(actor, brain, Intent(), MoveRequest(goal), 0.3, 1)
        self.assertTrue(brain.motion.arrived(goal, world.revision))

        geometry.add(Collider("sealed", Rect(3, -100, 1, 200)))
        motion.move(actor, brain, Intent(), MoveRequest((6, 0)), 0.6, 1)
        self.assertTrue(brain.motion.failed((6, 0), world.revision))
        self.assertFalse(brain.motion.arrived((6, 0), world.revision))
        motion.move(actor, brain, Intent(), MoveRequest(None), 0.7, 1)
        self.assertIs(brain.motion.status, MoveStatus.IDLE)

    def test_reset_keeps_controller_references_and_discards_personal_task_state(self):
        simulation, guards = field_approach(2)
        ai = simulation.ai
        previous = ai.brains[guards[0].id]
        previous.motion.path.append((3, 4))
        previous.search.task.scan.exposure[(1, 1)] = 0
        ai.reset()
        for controller in (ai.combat, ai.search, ai.squad):
            self.assertIs(controller.brains, ai.brains)
        current = ai.brains[guards[0].id]
        self.assertIsNot(current, previous)
        self.assertFalse(current.motion.path)
        self.assertFalse(current.search.task.scan.exposure)
        self.assertIs(ai.search.incidents, ai.squad.incidents)

    def test_cover_is_rechecked_before_peeking_toward_a_new_threat_direction(self):
        geometry = SpatialIndex()
        geometry.add(Collider("wall", Rect(4, 2.5, 0.2, 1)))
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry),
                                door_on_ai_path=lambda *_: None,
                                door_on_ai_path_from=lambda *args, **kwargs: None, indoor_search_area=lambda *_: None)
        guard = Actor("guard", Position(2, 3), facing=-math.pi / 2, state="retreat", active_weapon="ar_a")
        guard.loadout["ar_a"] = WeaponState.ready(load_weapons()["ar_a"])
        player = Actor("player", Position(2, 0), team="player")
        ai = EnemyAI(world, [guard], [[]])
        brain = ai.brains[guard.id]
        brain.combat.action, brain.combat.action_goal = "cover", guard.xy
        brain.combat.cover_threat, brain.combat.cover_revision = (6, 3), world.revision
        establish_contact(ai, [guard], player, 1)
        ai.update([guard], player, 1)
        self.assertIsNone(brain.combat.peek_home)
        self.assertEqual(brain.combat.action, "fire")

    def test_burst_advances_only_when_a_clear_shot_is_fired(self):
        simulation, (shooter, blocker) = field_approach(2, distance=11)
        shooter.state = "combat"
        blocker.position = Position(-8, -65)
        blocker.facing = math.pi
        blocker_brain = simulation.ai.brains[blocker.id]
        blocker_brain.patrol = [blocker.xy]
        brain = simulation.ai.brains[shooter.id]
        establish_contact(simulation.ai, [shooter], simulation.player)

        simulation.step()
        self.assertEqual((simulation.combat.shots, brain.combat.burst, brain.combat.fire_at), (0, 0, 0))
        blocker.position.y += 1
        blocker_brain.patrol = [blocker.xy]
        with patch.object(simulation.combat, "fire", return_value=False) as failed_shot:
            simulation.step()
        failed_shot.assert_called_once()
        self.assertEqual((brain.combat.burst, brain.combat.fire_at), (0, 0))

        simulation.step()
        self.assertEqual((simulation.combat.shots, brain.combat.burst), (1, 1))
        self.assertGreater(brain.combat.fire_at, simulation.time)

    def test_guards_fire_once_their_lines_open_during_a_flank(self):
        simulation, guards = field_approach(3, distance=7)
        for index, guard in enumerate(guards):
            guard.position = Position(-7 - index * 0.65, -65)
        establish_contact(simulation.ai, guards, simulation.player)
        with patch.object(simulation.combat, "_damage", return_value=False):
            for _ in range(105):
                simulation.step()
        self.assertTrue(all(simulation.ai.brains[guard.id].combat.fired_at > 0 for guard in guards))

    def test_suppressed_guard_withdraws_when_exposed_without_cover(self):
        simulation, (guard,) = field_approach(1, y=-74, distance=7)
        start = math.dist(guard.xy, simulation.player.xy)
        self.assertIsNone(simulation.ai.cover_finder.choose(guard, simulation.player.xy))
        simulation.events.emit("pressure", simulation.time, guard, strength=0.8, caliber=25,
                               incoming=0.0, hit=False, close=True)
        for _ in range(40):
            simulation.step()
        self.assertEqual(simulation.ai.brains[guard.id].combat.action, "retreat")
        self.assertGreater(math.dist(guard.xy, simulation.player.xy), start + 0.5)

    def test_pressure_return_fire_uses_prior_contact_and_a_bounded_bearing(self):
        simulation, (guard,) = field_approach(1)
        simulation.player.position = Position(5, -65)
        ai = simulation.ai
        ai.vision_reach = lambda *_: .1
        bus = EventBus()

        def pressure(time, bearing=0):
            bus.emit("pressure", time, guard, strength=.7, caliber=30,
                     incoming=bearing, hit=True, close=True)
            ai.receive([guard], bus.drain())

        pressure(1)
        self.assertFalse(ai.update([guard], simulation.player, 1)[guard.id].suppress_fire)
        brain = ai.brains[guard.id]
        self.assertIsNone(brain.combat.return_fire_point)

        establish_contact(ai, [guard], simulation.player, time=1.1)
        brain.memory.visible = False
        pressure(2)
        intent = ai.update([guard], simulation.player, 2)[guard.id]
        self.assertTrue(intent.suppress_fire)
        self.assertNotEqual(brain.combat.return_fire_point, simulation.player.xy)
        first_point, first_until = brain.combat.return_fire_point, brain.combat.return_fire_until
        pressure(2.5, math.pi / 2)
        self.assertEqual(brain.combat.return_fire_point, first_point)
        self.assertGreater(brain.combat.return_fire_until, first_until)

        simulation.world.geometry.add(Collider("return_fire_wall", Rect(-13, -66, 1, 2)))
        self.assertFalse(ai.update([guard], simulation.player, 2.6)[guard.id].suppress_fire)
        simulation.world.geometry.remove("return_fire_wall")
        brain.memory.seen_at = -1000
        self.assertFalse(ai.update([guard], simulation.player,
                                   brain.combat.return_fire_until + .1)[guard.id].suppress_fire)

    def test_continuous_pressure_keeps_short_return_fire_and_cover_peeks_active(self):
        simulation, (guard,) = field_approach(1)
        simulation.player.position = Position(5, -65)
        simulation.player.hp = 10000
        establish_contact(simulation.ai, [guard], simulation.player)
        brain = simulation.ai.brains[guard.id]
        brain.memory.visible = False
        simulation.ai.vision_reach = lambda *_: .1
        guard.inventory["throwable:frag"] = guard.inventory["throwable:smoke"] = 0

        for frame in range(600):
            if frame % 15 == 0:
                simulation.events.emit("pressure", simulation.time, guard, strength=.25,
                                       caliber=25, incoming=0, hit=False, close=True)
            simulation.step()

        shots = [event.time for event in simulation.events.history
                 if event.kind == "weapon_fired" and event.source == guard.id]
        actions = [row["to"][1] for row in simulation.ai.trace if row["actor"] == guard.id]
        self.assertGreaterEqual(sum(time >= 6 for time in shots), 2)
        self.assertIn("cover", actions)
        self.assertIn("peek", actions)
        self.assertIn("peek_return", actions)

    def test_live_player_fire_allows_cover_movement_fire_and_smoke(self):
        simulation, (guard,) = field_approach(1, distance=15)
        simulation.player.hp = 10000
        guard.inventory["throwable:smoke"] = 1
        with patch.object(simulation.combat, "_damage", return_value=False):
            for _ in range(240):
                simulation.step(aim=guard.xy, firing=True, trigger_pressed=True)

        shots = [event for event in simulation.events.history
                 if event.kind == "weapon_fired" and event.source == guard.id]
        throws = [event for event in simulation.events.history if event.kind == "enemy_throw"
                  and event.source == guard.id]
        player_shots = [event for event in simulation.events.history
                        if event.kind == "weapon_fired" and event.source == simulation.player.id]
        cover = simulation.ai.brains[guard.id].combat.action_goal
        self.assertTrue(shots)
        self.assertGreaterEqual(shots[0].time, player_shots[2].time)
        self.assertLess(shots[0].time, 3)
        self.assertGreater(math.dist(shots[0].position, cover), 0.3)
        self.assertTrue(any(event.data["throwable"] == "smoke" for event in throws))

    def test_sustained_night_fire_gets_approximate_return_fire_without_visual_contact_or_cover(self):
        simulation, (guard,) = field_approach(1, y=-74, distance=15)
        simulation.player.hp = 10000
        guard.inventory["throwable:smoke"] = guard.inventory["throwable:frag"] = 1
        self.assertIsNone(simulation.ai.cover_finder.choose(guard, simulation.player.xy))
        with patch.object(simulation.combat, "_damage", return_value=False):
            for _ in range(120):
                simulation.step(aim=guard.xy, firing=True, trigger_pressed=True)

        shots = [event for event in simulation.events.history if event.kind == "weapon_fired"]
        player_shots = [event for event in shots if event.source == simulation.player.id]
        guard_shots = [event for event in shots if event.source == guard.id]
        brain = simulation.ai.brains[guard.id]
        self.assertIsNone(brain.contact_at)
        self.assertGreaterEqual(len(guard_shots), 3)
        self.assertGreaterEqual(guard_shots[0].time, player_shots[2].time)
        self.assertNotEqual(brain.combat.return_fire_point, simulation.player.xy)
        throws = [event.data["throwable"] for event in simulation.events.history
                  if event.kind == "enemy_throw" and event.source == guard.id]
        self.assertIn("smoke", throws)
        self.assertNotIn("frag", throws)

    def test_prior_contact_still_authorizes_return_fire_after_twelve_seconds(self):
        simulation, (guard,) = field_approach(1, y=-74, distance=15)
        simulation.player.hp = 10000
        establish_contact(simulation.ai, [guard], simulation.player)
        brain = simulation.ai.brains[guard.id]
        brain.memory.visible = False
        brain.combat.combat_alert_until = 100
        simulation.ai.vision_reach = lambda *_: .1
        simulation.events.emit("pressure", 20, guard, strength=.7, caliber=25,
                               incoming=0, hit=False, close=False)
        simulation.ai.receive([guard], simulation.events.drain())

        self.assertTrue(simulation.ai.update([guard], simulation.player, 20)[guard.id].suppress_fire)
        self.assertGreater(brain.combat.combat_alert_until, 20)

    def test_one_unconfirmed_shot_with_multiple_pressure_events_does_not_trigger_fire(self):
        simulation, (guard,) = field_approach(1, y=-74, distance=15)
        simulation.ai.vision_reach = lambda *_: .1
        for _ in range(4):
            simulation.events.emit("pressure", 1, guard, strength=.25, caliber=25,
                                   incoming=0, hit=False, close=False)
        simulation.ai.receive([guard], simulation.events.drain())

        self.assertIsNone(simulation.ai.brains[guard.id].combat.return_fire_point)
        self.assertFalse(simulation.ai.update([guard], simulation.player, 1)[guard.id].suppress_fire)

    def test_sustained_night_engagement_reports_once_without_stopping_squad_fire(self):
        simulation, guards = field_approach(2, y=-74, distance=15)
        simulation.player.hp = 10000
        with patch.object(simulation.combat, "_damage", return_value=False):
            for _ in range(300):
                simulation.step(aim=guards[0].xy, firing=True, trigger_pressed=True)
            self.assertFalse(simulation.alarms)
            for _ in range(180):
                simulation.step(aim=guards[0].xy, firing=True, trigger_pressed=True)

        reports = [event for event in simulation.events.history if event.kind == "radio_completed"]
        alarms = [event for event in simulation.events.history if event.kind == "alarm_started"]
        shots = [event for event in simulation.events.history
                 if event.kind == "weapon_fired" and event.source in {guard.id for guard in guards}]
        self.assertEqual(len(reports), 1)
        self.assertEqual(len(alarms), 1)
        self.assertEqual(reports[0].data["radius"], 12.0)
        self.assertIn(simulation._radio_region(guards[0]), simulation.alarms)
        self.assertTrue(any(event.time > reports[0].time for event in shots))

    def test_unseen_hit_is_reported_after_grace_without_a_visual_contact(self):
        simulation, (guard,) = field_approach(1, y=-74, distance=15)
        simulation.player.hp = 10000
        simulation.ai.vision_reach = lambda *_: .1
        simulation.events.emit("pressure", simulation.time, guard, strength=.7,
                               caliber=25, incoming=0, hit=True, close=False)
        for _ in range(300):
            simulation.step()
        self.assertFalse(simulation.alarms)
        for _ in range(60):
            simulation.step()

        brain = simulation.ai.brains[guard.id]
        reports = [event for event in simulation.events.history if event.kind == "radio_completed"]
        self.assertIsNone(brain.contact_at)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].data["radius"], 12.0)
        self.assertNotEqual(reports[0].data["report"], simulation.player.xy)
        self.assertIn(simulation._radio_region(guard), simulation.alarms)

    def test_single_unseen_near_miss_does_not_raise_a_region_alarm(self):
        simulation, (guard,) = field_approach(1, y=-74, distance=15)
        simulation.ai.vision_reach = lambda *_: .1
        simulation.events.emit("pressure", simulation.time, guard, strength=.25,
                               caliber=25, incoming=0, hit=False, close=False)
        for _ in range(420):
            simulation.step()

        self.assertFalse(simulation.alarms)

    def test_sight_and_hitscan_only_consider_actors_on_the_same_floor(self):
        world = SimpleNamespace(geometry=SpatialIndex())
        player = Actor("player", Position(0, 0, 0), team="player", active_weapon="ar_a")
        player.loadout["ar_a"] = WeaponState.ready(load_weapons()["ar_a"])
        shot_y = weapon_pose(player)[1][1]
        upstairs = Actor("upstairs", Position(3, shot_y, 1))
        downstairs = Actor("downstairs", Position(6, shot_y, 0))
        memory = Knowledge(visible=True)
        observe(upstairs, player, world.geometry, memory, 0)
        self.assertFalse(memory.visible)

        events = EventBus()
        combat = Combat(events)
        combat.prepare([player, upstairs, downstairs], 1 / 60)
        self.assertFalse(combat.clear_fire_line(player, upstairs, world))
        self.assertTrue(combat.clear_fire_line(player, downstairs, world))
        with patch.object(combat.random, "uniform", return_value=0):
            self.assertTrue(combat.fire(player, world, 1.0))
        self.assertEqual(upstairs.hp, 50)
        self.assertLess(downstairs.hp, 50)
        self.assertTrue(any(event.kind == "pressure" and event.source == downstairs.id for event in events.pending))
        self.assertFalse(any(event.kind == "pressure" and event.source == upstairs.id for event in events.pending))

    def test_unreachable_sound_is_only_checked_after_access_opens(self):
        for reason, relocate in (("gunshot", False), ("footstep", False), ("gunshot", True)):
            with self.subTest(reason=reason, relocate=relocate):
                geometry = SpatialIndex()
                wall = Collider("barrier", Rect(3, 0, 1, 8))
                geometry.add(wall)
                bounds = Rect(0, 0, 10, 8)
                world = SimpleNamespace(geometry=geometry, bounds=bounds, revision=0,
                                        navigation=Navigation({}, [], geometry, bounds=bounds),
                                        door_on_ai_path=lambda *_: None,
                                        door_on_ai_path_from=lambda *args, **kwargs: None, indoor_search_area=lambda *_: None)
                guard = Actor("guard", Position(1, 4))
                source = Actor("player", Position(6, 4), team="player", hp=0)
                ai = EnemyAI(world, [guard], [[]])
                brain = ai.brains[guard.id]
                events = EventBus()
                events.emit("noise", 0, source, radius=15, strength=0.8, reason=reason)
                ai.receive([guard], events.drain())

                for frame in range(1, 100):
                    ai.update([guard], source, frame / 60)
                self.assertFalse(brain.search.priority_checked)
                self.assertLess(brain.search.checked_sound_at, 0)
                self.assertEqual(brain.search.sound_response, "unreachable")

                if relocate:
                    guard.position = Position(4.7, 4)
                else:
                    wall.active = False
                    world.revision += 1
                    world.navigation.invalidate()
                for frame in range(100, 700):
                    intent = ai.update([guard], source, frame / 60)[guard.id]
                    move_actor(guard, intent.direction, world, intent.step_dt,
                               speed=guard.speed * intent.move_multiplier)
                    if brain.search.checked_sound_at == 0:
                        break
                self.assertEqual(brain.search.checked_sound_at, 0)
                self.assertEqual(brain.search.sound_response, "checked")

    def test_visibility_at_the_range_boundary_is_stable_and_can_be_reported(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry),
                                door_on_ai_path=lambda *_: None,
                                door_on_ai_path_from=lambda *args, **kwargs: None, indoor_search_area=lambda *_: None)
        guard = Actor("guard", Position(0, 0), active_weapon="ar_a")
        guard.loadout["ar_a"] = WeaponState.ready(load_weapons()["ar_a"])
        ally = Actor("ally", Position(0, 2), facing=math.pi)
        player = Actor("player", Position(15.99, 0), team="player")
        ai = EnemyAI(world, [guard, ally], [[], []])
        establish_contact(ai, [guard], player)
        for frame in range(1, 121):
            player.position.x = 15.99 if (frame - 1) // 9 % 2 == 0 else 16.01
            ai.update([guard, ally], player, frame / 60)
            self.assertTrue(ai.brains[guard.id].visible)
        self.assertIsNotNone(ai.brains[ally.id].memory.reported)
        geometry.add(Collider("wall", Rect(4, -1, 1, 2)))
        ai.update([guard, ally], player, 2.2)
        self.assertFalse(ai.brains[guard.id].visible)

    def test_radio_reports_the_next_grid_cell_and_keeps_observation_time(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, navigation=Navigation({}, [], geometry))
        sender, receiver = Actor("sender", Position(0, 0)), Actor("receiver", Position(1, 0))
        actors = [sender, receiver]
        ai = EnemyAI(world, actors, [[], []])
        brain = ai.brains[sender.id]
        brain.memory.last_seen, brain.memory.seen_at = (0, 4), 1.0
        ai.squad.report_sighting(sender, brain, actors, 1.1)
        brain.memory.last_seen, brain.memory.seen_at = (4, 4), 5.0
        ai.squad.report_sighting(sender, brain, actors, 5.1)
        memory = ai.brains[receiver.id].memory
        self.assertEqual((memory.reported, memory.reported_at), ((4, 4), 5.0))

    def test_finished_search_retains_evidence_without_resuming_old_contact(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry),
                                door_on_ai_path=lambda *_: None,
                                door_on_ai_path_from=lambda *args, **kwargs: None,
                                indoor_search_area=lambda *_: None)
        guard = Actor("guard", Position(0, 0))
        player = Actor("player", Position(20, 0), team="player", hp=0)
        ai = EnemyAI(world, [guard], [[]])
        brain = ai.brains[guard.id]
        brain.memory.last_seen, brain.memory.seen_at = (3, 0), 1.0
        brain.memory.reported, brain.memory.reported_at = (6, 0), 2.0
        brain.contact_at = 2.0
        brain.combat.combat_alert_until = 0.0

        brain.clear_contact()
        ai.update([guard], player, 3.0)

        self.assertEqual((brain.memory.last_seen, brain.memory.seen_at), ((3, 0), 1.0))
        self.assertEqual((brain.memory.reported, brain.memory.reported_at), ((6, 0), 2.0))
        self.assertIsNone(brain.contact_at)
        self.assertEqual(guard.state, "idle")
        self.assertIsNone(brain.search.priority_cue)

    def test_newer_radio_report_supersedes_old_personal_sighting(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry),
                                door_on_ai_path=lambda *_: None,
                                door_on_ai_path_from=lambda *args, **kwargs: None,
                                indoor_search_area=lambda *_: None)
        guard = Actor("guard", Position(0, 0))
        player = Actor("player", Position(20, 0), team="player", hp=0)
        ai = EnemyAI(world, [guard], [[]])
        brain = ai.brains[guard.id]
        brain.memory.last_seen, brain.memory.seen_at = (3, 0), 1.0
        brain.combat.combat_alert_until = 20.0

        ai.update([guard], player, 2.0)
        self.assertEqual(brain.search.priority_cue, SearchCue("seen", (3, 0), 1.0))
        brain.memory.reported, brain.memory.reported_at = (8, 0), 5.0
        ai.update([guard], player, 6.0)

        self.assertEqual(brain.search.priority_cue, SearchCue("reported", (8, 0), 5.0))
        self.assertEqual(brain.search.task.target, (8, 0))

    def test_quiet_footstep_does_not_replace_an_active_gunshot_investigation(self):
        guard = Actor("guard", Position(0, 0))
        player = Actor("player", Position(8, 0), team="player")
        nav = Navigation({}, [], SpatialIndex())
        events, memory = EventBus(), Knowledge()
        shot = events.emit("noise", 0, player, radius=15, strength=0.8, reason="gunshot")
        self.assertEqual(hear(guard, memory, shot, nav, checked_sound_at=-1), "new")
        player.position.x = 3
        step = events.emit("noise", 0.1, player, radius=15, strength=0.25, reason="footstep")
        self.assertEqual(hear(guard, memory, step, nav, checked_sound_at=-1), "lower_priority")
        self.assertEqual(memory.last_sound, (8, 0))
        self.assertEqual(hear(guard, memory, step, nav, checked_sound_at=0), "new")

    def test_close_footstep_can_supersede_an_older_distant_gunshot(self):
        guard = Actor("guard", Position(0, 0))
        player = Actor("player", Position(6, 0), team="player")
        nav = Navigation({}, [], SpatialIndex())
        events, memory = EventBus(), Knowledge()
        shot = events.emit("noise", 0, player, radius=15, strength=0.8, reason="gunshot")
        self.assertEqual(hear(guard, memory, shot, nav, checked_sound_at=-1), "new")
        player.position.x = 1
        step = events.emit("noise", 0.1, player, radius=15, strength=0.25, reason="footstep")
        self.assertEqual(hear(guard, memory, step, nav, checked_sound_at=-1), "new")
        self.assertEqual(memory.last_sound, (1, 0))
        self.assertGreaterEqual(memory.suspicion, 0.3)

    def test_near_footstep_behind_wall_does_not_gain_direct_sound_priority(self):
        geometry = SpatialIndex()
        geometry.add(Collider("wall", Rect(0.4, -1, 0.2, 2)))
        guard = Actor("guard", Position(0, 0))
        player = Actor("player", Position(1, 0), team="player")
        event = EventBus().emit("noise", 0, player, radius=5, strength=0.25, reason="footstep")
        memory = Knowledge()

        hear(guard, memory, event, Navigation({}, [], geometry), checked_sound_at=-1)

        self.assertLess(memory.suspicion, 0.3)

    def test_visible_player_interrupts_radio_before_combat_decision(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry))
        spec = load_weapons()["ar_a"]
        guard = Actor("guard", Position(0, 0), active_weapon="ar_a",
                      loadout={"ar_a": WeaponState.ready(spec)})
        player = Actor("player", Position(5, 0), team="player")
        ai = EnemyAI(world, [guard], [[]])
        brain = ai.brains[guard.id]
        brain.memory.visible = brain.memory.exposed = True
        brain.memory.recognition = 1.0
        brain.memory.vision_at = brain.memory.seen_at = 3.4
        brain.memory.last_seen = player.xy
        brain.contact_at = 0.0
        brain.combat.combat_alert_until = 10.0
        brain.radio.started_at = 3.0

        ai.update([guard], player, 3.5)

        self.assertEqual(guard.state, "combat")
        self.assertIsNone(brain.radio.started_at)
        intent = ai.update([guard], player, 3.9)[guard.id]
        self.assertTrue(intent.fire)

    def test_ally_gunshot_warns_distant_guard_without_revealing_enemy_position(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry))
        guard = Actor("guard", Position(0, 0))
        ally = Actor("ally", Position(2, 0))
        player = Actor("player", Position(80, 0), team="player", hp=0)
        ai = EnemyAI(world, [guard, ally], [[], []])
        events = EventBus()
        events.emit("noise", 1.0, ally, radius=20, strength=0.8, reason="gunshot")

        ai.receive([guard, ally], events.drain())
        ai.update([guard, ally], player, 1.0)

        brain = ai.brains[guard.id]
        self.assertEqual(guard.state, "alert")
        self.assertEqual(brain.look.point, ally.xy)
        self.assertIsNone(brain.memory.last_sound)
        self.assertIsNone(brain.search.task.target)

    def test_new_weak_sound_waits_until_current_approach_has_settled(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry))
        guard = Actor("guard", Position(0, 0))
        ai = EnemyAI(world, [guard], [[]])
        brain = ai.brains[guard.id]
        original = SearchCue("sound", (4, 0), 1.0)
        brain.search.priority_cue = original
        brain.search.task.cue = ("sound", original.point, original.at)
        brain.search.task.target = original.point
        brain.memory.last_sound, brain.memory.sound_at = (8, 0), 1.2

        ai.search.update_priority_cue(guard, brain, False, True, None, 1.2)
        self.assertEqual(brain.search.priority_cue, original)
        self.assertEqual(brain.search.task.target, original.point)

        ai.search.update_priority_cue(guard, brain, False, True, None, 3.0)
        self.assertEqual(brain.search.priority_cue.point, (8, 0))

    def test_squad_does_not_rush_an_exposed_player_after_a_small_step(self):
        simulation, guards = field_approach(2)
        establish_contact(simulation.ai, guards, simulation.player)
        with patch.object(simulation.combat, "fire"):
            for _ in range(30):
                simulation.step()
            simulation.player.position.x += 1
            for _ in range(330):
                simulation.step()
        self.assertTrue(all(math.dist(guard.xy, simulation.player.xy) > 12 for guard in guards))
        self.assertTrue(all(simulation.ai.brains[guard.id].combat.action != "advance" for guard in guards))

    def test_squad_holds_a_clear_firing_line_inside_a_narrow_corridor(self):
        geometry = SpatialIndex()
        geometry.add(Collider("north", Rect(-2, -2, 3.15, 1.55)))
        geometry.add(Collider("south", Rect(-2, 0.45, 3.15, 1.55)))
        bounds = Rect(-2, -10, 30, 20)
        world = SimpleNamespace(geometry=geometry, bounds=bounds, revision=0,
                                navigation=Navigation({}, [], geometry, bounds=bounds),
                                door_on_ai_path=lambda *_: None,
                                door_on_ai_path_from=lambda *args, **kwargs: None)
        spec = load_weapons()["ar_a"]
        guards = [Actor(str(index), Position(-0.47 * index, 0), source_unit="squad", active_weapon="ar_a",
                        loadout={"ar_a": WeaponState.ready(spec)}) for index in range(2)]
        player = Actor("player", Position(15.5, 0), team="player")
        ai = EnemyAI(world, guards, [[], []])
        establish_contact(ai, guards, player)
        for frame in range(1, 140):
            intents = ai.update(guards, player, frame / 60)
            for guard in guards:
                intent = intents[guard.id]
                move_actor(guard, intent.direction, world, intent.step_dt, neighbors=guards)
            if frame == 5:
                self.assertFalse(ai.squad.approaches)
        self.assertTrue(all(ai.brains[guard.id].combat.action == "fire" for guard in guards))
        self.assertTrue(all(math.dist(guard.xy, player.xy) > 13 for guard in guards))

    def test_distant_door_does_not_restart_an_investigation_approach(self):
        simulation, guards = field_approach(2, distance=11)
        simulation.player.hp = 0
        simulation.events.emit("noise", 0, simulation.player, radius=15, strength=0.8, reason="gunshot")
        for _ in range(200):
            simulation.step()
        plan, = simulation.ai.squad.approaches.values()
        self.assertTrue(all(order.passed for order in plan.orders.values()))
        door = next(item for item in simulation.world.geometry.objects.values() if item.kind == "door")
        center = (door.rect.x + door.rect.w / 2, door.rect.y + door.rect.h / 2)
        self.assertGreater(math.dist(center, simulation.player.xy), 20)
        self.assertIsNotNone(simulation.world.toggle_door(center))
        previous = [guard.xy[0] for guard in guards]
        for _ in range(20):
            simulation.step()
        self.assertTrue(all(guard.xy[0] > x for guard, x in zip(guards, previous)))

    def test_regroup_provides_positions_for_every_member_of_a_large_squad(self):
        geometry = SpatialIndex()
        bounds = Rect(-30, -30, 60, 60)
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry, bounds=bounds))
        center = (0, 0)
        area = SearchArea("room", (bounds,), (center,), {center: 0}, {0: (center,)}, {0: ()})
        sweep = IndoorSweep(area, center, 0)
        sweep.confirm(center, 0)
        guards = [Actor(str(index), Position(15 + index * 0.5, 0)) for index in range(26)]
        ai = EnemyAI(world, guards, [[] for _ in guards])
        ai.incidents["search"] = Incident(0, center, indoor=sweep)
        for guard in guards:
            ai.brains[guard.id].incident = "search"

        ai.squad.update_regroups(guards, 1)
        self.assertEqual(len(sweep.regroup_slots), len(guards))
        for guard in guards[:-1]:
            guard.position = Position(*sweep.regroup_slots[guard.id])
        ai.squad.update_regroups(guards, 3)
        self.assertIsNone(sweep.regroup_until)
        guards[-1].position = Position(*sweep.regroup_slots[guards[-1].id])
        ai.squad.update_regroups(guards, 4)
        ai.squad.update_regroups(guards, 5)
        self.assertTrue(sweep.regroup_done)

    def test_navigation_rejects_a_clear_goal_outside_the_map(self):
        nav = Navigation({}, [], SpatialIndex(), bounds=Rect(0, 0, 10, 8))
        self.assertEqual(nav.route((9, 4), (11, 4)), [])
        self.assertEqual(nav.route((9, 4), (9.7, 4)), [(9.7, 4)])

    def test_reported_threat_can_be_used_to_check_support_without_direct_sighting(self):
        geometry = SpatialIndex()
        world = SimpleNamespace(geometry=geometry, revision=0, navigation=Navigation({}, [], geometry))
        guard = Actor("guard", Position(0, 0), active_weapon="ar_a")
        support = Actor("support", Position(1, 0), active_weapon="ar_a")
        spec = load_weapons()["ar_a"]
        for actor in (guard, support):
            actor.loadout["ar_a"] = WeaponState.ready(spec)
        ai = EnemyAI(world, [guard, support], [[], []])
        brain, ally = ai.brains[guard.id], ai.brains[support.id]
        brain.incident = ally.incident = "report"
        brain.role, brain.memory.reported = "intercept", (8, 0)
        ally.memory.visible, ally.combat.action, ally.combat.fired_at = True, "fire", 0.8

        ai.combat.choose(guard, brain, [guard, support], brain.memory.reported, 1.0)

        self.assertIsNone(brain.memory.last_seen)
        self.assertEqual(brain.combat.action, "flank")

    def test_visible_squad_uses_its_clear_firing_line_without_immediate_advance(self):
        for count, y in ((1, -65), (2, -65), (6, -65), (2, -79.65)):
            with self.subTest(count=count, y=y):
                simulation, guards = field_approach(count, y)
                establish_contact(simulation.ai, guards, simulation.player)

                # 사격 피해 없이 접촉 이후의 실제 이동을 비교한다.
                with patch.object(simulation.combat, "fire"):
                    for _ in range(30):
                        simulation.step()
                self.assertTrue(all(simulation.ai.brains[guard.id].combat.action == "fire" for guard in guards))
                self.assertTrue(all(simulation.ai.brains[guard.id].motion.goal != simulation.player.xy
                                    for guard in guards))
                self.assertTrue(all(math.dist(guard.xy, simulation.player.xy) > 13 for guard in guards))

    def test_investigators_spread_before_checking_the_same_clue(self):
        for reason in ("gunshot", "footstep", "seen"):
            with self.subTest(reason=reason):
                simulation, (front, following) = field_approach(2, distance=15 if reason == "seen" else 11)
                player = simulation.player
                clue = player.xy
                with patch.object(simulation.combat, "fire"):
                    if reason == "seen":
                        establish_contact(simulation.ai, [front, following], player)
                        for _ in range(30):
                            simulation.step()
                        player.position = Position(20, clue[1])
                    else:
                        player.hp = 0
                        simulation.events.emit("noise", 0, player, radius=15, strength=0.8, reason=reason)
                    for _ in range(90):
                        simulation.step()

                    self.assertGreater(abs(front.xy[1] - following.xy[1]), 1.5 if reason == "seen" else 2.0)
                    for guard in (front, following):
                        brain = simulation.ai.brains[guard.id]
                        self.assertFalse(brain.visible)
                        self.assertIn(guard.state, {"alert", "search"})
                        self.assertNotEqual(brain.motion.goal, clue)
                        self.assertEqual(brain.search.task.target, clue)
                    for _ in range(360):
                        simulation.step()

                for guard in (front, following):
                    brain = simulation.ai.brains[guard.id]
                    if reason != "footstep":
                        self.assertTrue(brain.search.priority_checked)
                    else:
                        self.assertNotIn(clue, brain.search.task.points)

    def test_gunshot_behind_wall_keeps_visible_route_boundary_in_focus(self):
        simulation = PlaySimulation(DOOR_SCENE)
        guard = simulation.guards[0]
        simulation.player.hp = 0
        cue = (9, 9)
        brain = simulation.ai.brains[guard.id]
        brain.combat.combat_alert_until = 60
        brain.search.priority_cue = SearchCue("sound", cue, 0)

        for tick in range(1, 31):
            intent = simulation.ai.update([guard], simulation.player, tick / 60)[guard.id]

        self.assertGreater(intent.direction[0], 0)
        self.assertNotEqual(brain.motion.path[0], cue)
        self.assertNotEqual(brain.look.point, cue)
        self.assertIsNone(simulation.world.geometry.raycast(guard.xy, brain.look.point, category="sight"))
        self.assertAlmostEqual(guard.facing, math.atan2(brain.look.point[1] - guard.xy[1],
                                                       brain.look.point[0] - guard.xy[0]))

    def test_searchers_can_pass_an_occupied_door_in_opposite_directions(self):
        for start, opposite in ((6.2, 7.88), (6.8, 7.48)):
            with self.subTest(start=start, opposite=opposite):
                simulation = PlaySimulation(DOOR_SCENE)
                simulation.player.hp = 0
                front, following = simulation.guards
                front.position, following.position = Position(start, 6), Position(opposite, 6)
                for actor, goal in ((front, (10, 6)), (following, (4, 6))):
                    brain = simulation.ai.brains[actor.id]
                    brain.incident = "door_test"
                    brain.combat.combat_alert_until = 60
                    brain.search.priority_cue = SearchCue("seen", goal, 0)

                passed = set()
                while simulation.time < 5 and len(passed) < 2:
                    simulation.step()
                    if front.xy[0] >= 9:
                        passed.add(front.id)
                    if following.xy[0] <= 5:
                        passed.add(following.id)

                self.assertEqual(passed, {front.id, following.id})

    def test_investigators_stack_along_the_wall_then_pass(self):
        simulation = PlaySimulation(DOOR_SCENE, stack_drill=True)
        front, following = simulation.guards
        door = simulation.world.geometry.objects["shared_door"]
        while simulation.time < 1 and not simulation.ai.door_traffic.stacks:
            simulation.step()

        stack = simulation.ai.door_traffic.stacks["shared_door"]
        first, second = stack.slots[front.id], stack.slots[following.id]
        self.assertLess(first[0], door.rect.x)
        self.assertAlmostEqual(first[0], second[0])
        self.assertLess(first[1], door.rect.y)
        self.assertGreater(second[1], door.rect.bottom)
        while simulation.time < 1.5 and stack.ready_at is None:
            simulation.step()

        self.assertIsNotNone(stack.ready_at)
        self.assertTrue(door.active)
        self.assertLess(math.dist(front.xy, first), 0.06)
        self.assertLess(math.dist(following.xy, second), 0.06)
        center_y = door.rect.y + door.rect.h / 2
        for actor in simulation.guards:
            look_x, look_y = simulation.ai.brains[actor.id].look.point
            self.assertGreater(look_x, door.rect.right)
            self.assertLess((look_y - center_y) * (actor.xy[1] - center_y), 0)
            expected = math.atan2(look_y - actor.xy[1], look_x - actor.xy[0])
            self.assertLessEqual(abs(math.remainder(actor.facing - expected, math.tau)), math.radians(5))
        self.assertGreater(front.facing, 0)
        self.assertLess(following.facing, 0)

        while simulation.time < 3 and not all(actor.xy[0] > door.rect.right + actor.radius
                                               for actor in simulation.guards):
            simulation.step()

        self.assertTrue(all(actor.xy[0] > door.rect.right + actor.radius for actor in simulation.guards))
        self.assertTrue(all(simulation.ai.brains[actor.id].search.task.sweep is None
                            for actor in simulation.guards))
        self.assertFalse(simulation.ai.door_traffic.stacks)
        self.assertFalse(door.active)
        self.assertEqual(simulation.player.hp, 100)

    def test_each_door_drill_layout_assembles_and_passes(self):
        layouts = ((1, 1), (2, 0), (3, 0), (2, 1), (1, 2), (4, 0), (3, 1), (2, 2), (1, 3))
        for index, (left, right) in enumerate(layouts):
            with self.subTest(left=left, right=right):
                simulation = PlaySimulation(DOOR_SCENE, stack_drill=True, stack_variant=index)
                self.assertEqual(len(simulation.guards), left + right)
                stack = None
                while simulation.time < 1.5:
                    simulation.step()
                    stack = simulation.ai.door_traffic.stacks.get("shared_door")
                    if stack is not None and stack.ready_at is not None:
                        break
                self.assertIsNotNone(stack)
                self.assertIsNotNone(stack.ready_at)
                self.assertEqual(sum(point[1] < 6 for point in stack.slots.values()), left)
                self.assertEqual(sum(point[1] > 6 for point in stack.slots.values()), right)
                self.assertEqual(len(set(stack.slots.values())), left + right)

                door = simulation.world.geometry.objects["shared_door"]
                opened_at = passed_at = None
                while simulation.time < 15:
                    simulation.step()
                    if not door.active and opened_at is None:
                        opened_at = simulation.time
                    if passed_at is None and all(actor.xy[0] > door.rect.right + actor.radius
                                                 for actor in simulation.guards):
                        passed_at = simulation.time
                    if passed_at is not None:
                        break
                self.assertIsNotNone(opened_at)
                self.assertIsNotNone(passed_at)
                self.assertLess(passed_at - opened_at, 3.3)
                self.assertTrue(all(brain.search.task.sweep is None for brain in simulation.ai.brains.values()))
                self.assertFalse(simulation.ai.door_traffic.stacks)
                self.assertEqual(simulation.player.hp, 100)

    def test_solo_door_drill_approaches_clue_without_sample_sweep(self):
        simulation = PlaySimulation(DOOR_SCENE, stack_drill=True, stack_variant=9)
        guard, = simulation.guards
        brain = simulation.ai.brains[guard.id]
        door = simulation.world.geometry.objects["shared_door"]
        while simulation.time < 15:
            simulation.step()
            if brain.search.next_sweep_at:
                break

        self.assertIsNone(brain.search.task.sweep)
        self.assertGreater(guard.xy[0], door.rect.right + guard.radius)
        self.assertFalse(simulation.ai.door_traffic.stacks)

    def test_new_gunshot_releases_stack(self):
        simulation = PlaySimulation(DOOR_SCENE, stack_drill=True)
        while simulation.time < 1 and not simulation.ai.door_traffic.stacks:
            simulation.step()
        self.assertIn("shared_door", simulation.ai.door_traffic.stacks)

        source = Actor("new_sound", Position(3, 6), team="player")
        simulation.events.emit("noise", simulation.time, source,
                               radius=30, strength=0.8, reason="gunshot")
        simulation.step()

        self.assertFalse(simulation.ai.door_traffic.stacks)
        self.assertTrue(simulation.world.geometry.objects["shared_door"].active)
        for actor in simulation.guards:
            brain = simulation.ai.brains[actor.id]
            self.assertIsNone(brain.motion.door_stack)
            self.assertEqual(brain.search.priority_cue.point, (3, 6))

    def test_gunshot_replaces_a_patrol_route_while_waiting_at_a_door(self):
        simulation = PlaySimulation(DOOR_SCENE)
        simulation.player.hp = 0
        waiter = None
        while waiter is None and simulation.time < 2:
            simulation.step()
            waiter = next((actor for actor in simulation.guards if simulation.ai.brains[actor.id].motion.door_wait), None)
        self.assertIsNotNone(waiter)
        brain = simulation.ai.brains[waiter.id]
        self.assertEqual(waiter.state, "patrol")
        old_goal = brain.motion.goal

        simulation.player.position = Position(4, 4)
        simulation.events.emit("noise", simulation.time, simulation.player,
                               radius=30, strength=0.8, reason="gunshot")
        simulation.step()

        self.assertEqual(brain.search.priority_cue.kind, "sound")
        self.assertNotEqual(brain.motion.goal, old_goal)
        self.assertFalse(brain.motion.door_wait)
        self.assertEqual(waiter.state, "search")

    def test_peek_keeps_its_direction_and_can_fire_after_reacquiring_sight(self):
        geometry = SpatialIndex()
        geometry.add(Collider("wall", Rect(4, 2.5, 0.2, 1)))
        world = SimpleNamespace(geometry=geometry, revision=0, door_on_ai_path=lambda *_: None,
                                door_on_ai_path_from=lambda *args, **kwargs: None,
                                navigation=Navigation({}, [], geometry))
        guard = Actor("guard", Position(2, 3), facing=math.pi / 2, state="retreat")
        guard.loadout["ar_a"] = WeaponState.ready(load_weapons()["ar_a"])
        guard.active_weapon = "ar_a"
        player = Actor("player", Position(6, 3), team="player")
        ai = EnemyAI(world, [guard], [[]])
        brain = ai.brains[guard.id]
        brain.combat.combat_alert_until = 60
        brain.memory.last_seen, brain.memory.seen_at = player.xy, 0.1
        brain.combat.peek_home = guard.xy
        brain.combat.action, brain.combat.action_goal, brain.combat.action_until = "peek", (2, 4.8), 1.01
        brain.combat.fire_at = 1.2

        initial = ai.update([guard], player, 0.35)[guard.id]
        self.assertEqual(initial.direction, (0, 0))
        self.assertLess(guard.facing, math.pi / 2)
        for tick in range(22, 55):
            move = ai.update([guard], player, tick / 60)[guard.id]
        self.assertEqual(brain.combat.action, "peek")
        self.assertGreater(move.direction[1], 0)
        self.assertEqual(guard.facing, 0)

        guard.position = Position(2, 4.8)
        brain.sense_at = 0
        ai.update([guard], player, 1.02)
        self.assertTrue(brain.visible)
        self.assertEqual(brain.combat.action, "peek")
        self.assertTrue(ai.update([guard], player, 1.2)[guard.id].fire)

        combat = Combat(EventBus())
        combat.prepare([guard, player], 1 / 60)
        self.assertTrue(combat.clear_fire_line(guard, player, world))
        self.assertTrue(combat.fire(guard, world, 1.2))

    def test_cover_recovery_keeps_priority_search_from_pulling_guard_out(self):
        geometry = SpatialIndex()
        geometry.add(Collider("wall", Rect(4, 2.5, 0.2, 1)))
        bounds = Rect(0, 0, 12, 10)
        world = SimpleNamespace(geometry=geometry, bounds=bounds, revision=0,
                                navigation=Navigation({}, [], geometry, bounds=bounds),
                                door_on_ai_path=lambda *_: None,
                                door_on_ai_path_from=lambda *args, **kwargs: None)
        home = (2, 3.75)
        guard = Actor("guard", Position(*home), state="retreat", active_weapon="ar_a")
        guard.loadout["ar_a"] = WeaponState.ready(load_weapons()["ar_a"])
        player = Actor("player", Position(6, 3), team="player")
        ai = EnemyAI(world, [guard], [[]])
        brain = ai.brains[guard.id]
        brain.combat.action, brain.combat.action_goal = "cover", home
        brain.combat.cover_threat, brain.combat.cover_revision = player.xy, world.revision
        brain.combat.suppression, brain.combat.combat_alert_until = 0.53, 60
        brain.memory.last_seen, brain.memory.seen_at = player.xy, 0
        brain.search.priority_cue = SearchCue("seen", player.xy, 0)

        def step(frame):
            intent = ai.update([guard], player, frame / 60)[guard.id]
            move_actor(guard, intent.direction, world, intent.step_dt,
                       speed=guard.speed * intent.move_multiplier, allow_slide=not intent.move_straight)
            return intent

        for frame in range(1, 36):
            step(frame)
            self.assertEqual((guard.state, brain.combat.action, guard.xy), ("retreat", "cover", home))
        for frame in range(36, 120):
            intent = step(frame)
            self.assertIn(brain.combat.action, {"cover", "peek"})
            if intent.fire:
                break
        else:
            self.fail("제압에서 회복한 NPC가 피킹 중 시야를 되찾아 사격하지 못함")
        self.assertTrue(brain.visible)
        self.assertEqual(brain.combat.action, "peek")

        brain.combat.suppression = 0.56
        step(frame + 1)
        self.assertEqual(brain.combat.action, "peek_return")
        for frame in range(frame + 2, frame + 60):
            step(frame)
            self.assertEqual(guard.state, "retreat")
            if brain.combat.action == "cover":
                break
        else:
            self.fail("다시 제압된 NPC가 엄폐로 복귀하지 못함")
        recovered_position = guard.xy
        for frame in range(frame + 1, math.ceil(brain.combat.peek_at * 60)):
            step(frame)
            self.assertEqual((guard.state, brain.combat.action, guard.xy), ("retreat", "cover", recovered_position))
