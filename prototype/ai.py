"""관측 정보로 행동을 선택하고 각 담당의 실행 요청을 연결한다."""

from collections import deque
import math

from py_trees.common import Status

from .ai_state import (
    ActionPlan, ApproachMove, Brain, Incident, Intent, MoveRequest, SearchCue, Situation,
)
from .ai_combat import CombatController
from .ai_tactics import TacticalCoordinator, aggression
from .ai_search import SearchController
from .ai_squad import SquadCoordinator
from .ai_motion import MotionController, face, turn_toward, turn_indoor_gaze
from .ai_crowd import CrowdMotion
from .cover import CoverFinder
from .geometry import segment_distance
from .door_traffic import DoorTraffic
from .perception import (INSPECT_THRESHOLD, NOTICE_THRESHOLD, SOUND_MEMORY_SECONDS, SIGHT_RANGE,
                         SIGHT_RETENTION_MARGIN,
                         hear, sight_sample, update_vision)
from .weapons import weapon_pose

from . import ai_config as config


class EnemyAI:
    def __init__(self, world, actors, patrols, *, can_radio=None, report_contact=None, emit=None, light_at=None):
        self.world = world
        self.cover_finder = CoverFinder(world)
        self.can_radio = can_radio
        self.report_contact, self.emit = report_contact, emit
        self.report_prediction = None
        self.report_engagement = None
        self.throwable_specs = {}
        self.throw_clear = None
        self.throw_claims = {}
        self.trace = deque(maxlen=256)
        self.light_at = light_at
        self.vision_reach = None
        self.light_source = None
        self.resupply = None
        self.sight_reach = None
        self.exits = {point for key, point in world.navigation.nodes.items() if key.endswith("/outside")}
        self.incidents = {}
        self.brains = {actor.id: Brain([tuple(point) for point in patrol], sense_at=index * 0.01,
                                       aggression=aggression(actor.id))
                       for index, (actor, patrol) in enumerate(zip(actors, patrols))}
        self.decisions = {}
        self.door_traffic = DoorTraffic()
        self.motion = MotionController(world, emit)
        self.crowd = CrowdMotion(world)
        self.search = SearchController(world, self.brains, self.incidents)
        self.combat = CombatController(world, self.brains, self.cover_finder)
        self.squad = SquadCoordinator(world, self.brains, self.incidents, self.can_radio)
        self.tactics = TacticalCoordinator(world)

    def start_search_drill(self, actors, point):
        self.search.start_search_drill(actors, point)

    @staticmethod
    def _record_engagement(combat, point, time):
        if point is None:
            return
        if time - combat.report_activity_at > config.COMBAT_REPORT_ACTIVITY_SECONDS:
            combat.report_started_at = time
        combat.report_activity_at, combat.report_point = time, point

    def receive(self, actors, events):
        noises = [event for event in events if event.kind == "noise"]
        for event in events:
            if event.kind == "weapon_fired" and event.source in self.brains:
                brain = self.brains[event.source]
                brain.combat.fired_at = event.time
                point = (brain.memory.last_seen if brain.memory.visible else
                         brain.combat.return_fire_point or brain.combat.incoming or brain.memory.last_seen)
                self._record_engagement(brain.combat, point, event.time)
            if event.kind == "pressure" and event.source in self.brains:
                brain = self.brains[event.source]
                memory, combat = brain.memory, brain.combat
                confirmed_before = (memory.visible
                                    or brain.contact_at is not None and event.time < combat.combat_alert_until
                                    or memory.reported is not None and memory.report_source
                                    and event.time - memory.reported_at <= config.RETURN_FIRE_CONTACT_AGE_S
                                    or combat.return_fire_point is not None
                                    and event.time <= combat.return_fire_until + .3)
                strength = event.data["strength"] * min(1.5, event.data["caliber"] / 18)
                combat.suppression = min(1.0, combat.suppression + strength)
                combat.pressure_at = event.time
                gap = event.time - combat.pressure_shot_at
                if gap > .05:
                    combat.pressure_shots = (combat.pressure_shots + 1
                                             if gap <= config.RETURN_FIRE_PRESSURE_GAP_S else 1)
                    combat.pressure_shot_at = event.time
                sustained_attack = (combat.pressure_shots >= config.RETURN_FIRE_PRESSURE_SHOTS
                                    and combat.suppression >= config.RETURN_FIRE_PRESSURE_THRESHOLD)
                engaged = confirmed_before or sustained_attack
                bearing = round(event.data["incoming"] / (math.pi / 8)) * (math.pi / 8)
                distance = 6 if event.data["close"] else 11
                origin = event.position
                combat.incoming = (origin[0] + math.cos(bearing) * distance, origin[1] + math.sin(bearing) * distance)
                combat.incoming_at = event.time
                # 실제 피격이나 지속 사격은 시각 목격이 없어도 교전 보고의 근거가 된다.
                if engaged or event.data["hit"]:
                    self._record_engagement(combat, combat.incoming, event.time)
                if engaged:
                    direction_changed = (abs(math.remainder(bearing - combat.return_fire_bearing, math.tau))
                                         >= config.RETURN_FIRE_DIRECTION_CHANGE_RAD)
                    fresh_stream = event.time > combat.return_fire_until + .3
                    if (combat.return_fire_point is None or
                            event.time >= combat.return_fire_reanchor_at
                            and (direction_changed or fresh_stream
                                 or math.dist(origin, combat.return_fire_point) < 2)):
                        combat.return_fire_point = combat.incoming
                        combat.return_fire_bearing = bearing
                        combat.return_fire_anchor_at = event.time
                        combat.return_fire_reanchor_at = event.time + config.RETURN_FIRE_REANCHOR_S
                        combat.return_fire_check_at = event.time
                    combat.return_fire_until = event.time + config.RETURN_FIRE_WINDOW_S
                    combat.combat_alert_until = event.time + config.COMBAT_ALERT_SECONDS
                brain.sense_at = min(brain.sense_at, event.time)
                if not engaged and (event.data["hit"] or event.data["close"]):
                    combat.combat_alert_until = event.time + config.COMBAT_ALERT_SECONDS
        if not noises:
            return
        indoors = getattr(self.world, "is_indoors", None)
        source_indoors = {id(event): indoors(event.position) for event in noises} if indoors else {}
        for actor in actors:
            if actor.hp <= 0:
                continue
            brain = self.brains[actor.id]
            listener_indoors = None
            for event in noises:
                friendly = event.data.get("team") == actor.team
                if (friendly and (event.source == actor.id or event.data.get("reason") != "gunshot"
                                  or event.data.get("suppressed"))):
                    continue
                if (event.data.get("floor", actor.position.floor) != actor.position.floor
                        or (distance := math.dist(actor.xy, event.position)) > event.data["radius"]):
                    continue
                transmission = 1.0
                if indoors and listener_indoors is None:
                    listener_indoors = indoors(actor.xy)
                if indoors and source_indoors[id(event)] != listener_indoors:
                    reason = event.data.get("reason")
                    if reason == "gunshot" and not event.data.get("suppressed"):
                        transmission = 0.55
                    elif reason == "explosion":
                        transmission = 0.7
                    else:
                        continue
                if friendly:
                    if distance <= event.data["radius"] * (0.5 + 0.5 * transmission):
                        brain.memory.ally_gunfire_point = event.position
                        brain.memory.ally_gunfire_at = event.time
                        brain.search.look_until = max(brain.search.look_until, event.time + 1.0)
                        brain.sense_at = min(brain.sense_at, event.time)
                    continue
                result = hear(actor, brain.memory, event, self.world.navigation,
                              checked_sound_at=brain.search.checked_sound_at,
                              transmission=transmission)
                if result is not None and event.data.get("reason") == "gunshot":
                    brain.search.sound_response = result
                    brain.search.sound_response_at = event.time
                if result in {"new", "renewed"}:
                    brain.search.look_until = event.time + 0.65
                    brain.sense_at = min(brain.sense_at, event.time)

    def _patrol(self, actor, brain, time):
        if actor.boarding_goal is not None:
            return "boarding", actor.boarding_goal
        if (self.resupply is not None and not brain.visible and time >= brain.combat.combat_alert_until
                and time >= actor.hurt_until and brain.combat.suppression < 0.3):
            supply_point = self.resupply(actor, brain, time)
            if supply_point is not None:
                return "return", supply_point
        goal = brain.patrol[brain.waypoint] if brain.patrol else actor.xy
        if not brain.patrol or len(brain.patrol) == 1 and math.dist(actor.xy, goal) < 0.25:
            if brain.post_facing is not None:
                actor.facing = brain.post_facing
            return "idle", None
        if (math.dist(actor.xy, goal) < 0.25
                or brain.motion.arrived(goal, self.world.revision)
                or brain.motion.failed(goal, self.world.revision)):
            brain.waypoint = (brain.waypoint + 1) % len(brain.patrol)
            return "patrol", None
        state = "return" if actor.state in {"combat", "combat_guard", "search", "alert", "return", "retreat"} else "patrol"
        return state, goal

    def reset(self):
        patrols = {key: brain.patrol for key, brain in self.brains.items()}
        self.decisions.clear()
        self.throw_claims.clear()
        self.trace.clear()
        self.brains.clear()
        self.incidents.clear()
        self.squad.approaches.clear()
        self.squad.approach_jobs.clear()
        self.squad.assign_at = 0.0
        self.door_traffic = DoorTraffic()
        self.crowd = CrowdMotion(self.world)
        self.tactics = TacticalCoordinator(self.world)
        for key, patrol in patrols.items():
            self.brains[key] = Brain(patrol, aggression=aggression(key))

    def _sense_actor(self, actor, brain, player, time, previous_facing, player_motion, *,
                     clear_sight=None, reach=None, source=None):
        memory = brain.memory
        brain.look.point, brain.look.reason, brain.look.sample = None, "", None
        self.search.refresh_failure(actor, brain)
        brain.combat.suppression = max(0, brain.combat.suppression - 0.2 * (time - brain.combat.pressure_at))
        brain.combat.pressure_at = time
        situation = Situation(actor, brain, player, time)
        if not situation.distant:
            brain.far_updated = time
            self.near_count += 1
            if time >= brain.sense_at:
                was_visible = memory.visible
                last_seen_at = memory.seen_at
                reach = reach if reach is not None else self.vision_reach(actor, player.position) if self.vision_reach else (
                    self.sight_reach(actor) if self.sight_reach else SIGHT_RANGE)
                sample = sight_sample(actor, player, self.world.geometry, memory, time=time, reach=reach,
                                      clear=clear_sight)
                # 순찰 방향에서 먼저 확인하고, 발견하지 못했을 때 소리 쪽도 살핀다.
                fresh_incoming = situation.incoming is not None and time - brain.combat.incoming_at < 1
                if sample is None and (fresh_incoming or situation.fresh_sound):
                    look = (situation.incoming if fresh_incoming else
                            memory.ally_gunfire_point if memory.ally_gunfire_at > memory.sound_heard_at
                            and time - memory.ally_gunfire_at < 1.0 else memory.last_sound)
                    if look is not None:
                        face(actor, look)
                        actor.facing = turn_toward(previous_facing[actor.id], actor.facing, 1 / 60)
                        sample = sight_sample(actor, player, self.world.geometry, memory, time=time, reach=reach,
                                              clear=clear_sight)
                light = self.light_at(actor, player.position) if sample is not None and self.light_at else 1.0
                if source is not None and not memory.visible and sight_sample(
                        actor, player, self.world.geometry, memory, time=time, reach=source[1],
                        clear=clear_sight) is not None:
                    origin = tuple(round(axis / 2) * 2 for axis in player.xy)
                    if (memory.light_origin != origin or memory.light_kind != source[0]
                            or time - memory.light_at >= SOUND_MEMORY_SECONDS):
                        memory.light_origin, memory.light_at, memory.light_kind = origin, time, source[0]
                        memory.suspicion = max(memory.suspicion, 0.4)
                update_vision(player, memory, time, sample,
                              alert=situation.investigating or situation.confirmed or memory.suspicion >= 0.3,
                              reacquire=situation.confirmed and (memory.last_seen is not None or fresh_incoming),
                              motion=player_motion, light=light)
                new_contact = brain.contact_at is None or time - last_seen_at > config.RADIO_CONTACT_MAX_AGE
                if memory.visible and not was_visible and new_contact:
                    brain.contact_at = time
                    if self.emit:
                        self.emit("contact_confirmed", time, actor)
                if memory.visible:
                    brain.combat.combat_alert_until = time + config.COMBAT_ALERT_SECONDS
                brain.sense_at = time + (0.10 if situation.confirmed or memory.exposed else 0.18)
            if memory.visible:
                if situation.old_state not in {"combat", "retreat"} or brain.search.task.target is not None:
                    self.search.interrupt_search(actor, brain)
            elif situation.confirmed or (situation.investigating and memory.gunshot_origin is not None):
                reactive = (brain.combat.return_fire_point is not None
                            and time < brain.combat.return_fire_until)
                incoming = brain.combat.return_fire_point if reactive else situation.incoming
                self.search.update_priority_cue(
                    actor, brain, situation.tracking and brain.combat.peek_home is None,
                    situation.investigating, incoming if situation.confirmed else None, time,
                    incoming_at=brain.combat.return_fire_anchor_at if reactive else None)
            else:
                brain.search.priority_cue = None
        elif memory.exposed or memory.recognition or memory.suspicion:
            update_vision(player, memory, time, None)
        situation.priority_search = brain.search.investigating_priority
        return situation

    def _act_yield(self, actor, brain, actors, intent, situation, time):
        goal = brain.motion.yield_point
        if goal is None:
            return None
        if (brain.visible or actor.transport_boarding or brain.motion.blocked_by
                or math.dist(actor.xy, goal) <= 0.2 or not self.world.navigation.clear(actor.xy, goal)):
            brain.motion.yield_point = None
            return None
        return ActionPlan(goal, mode="yield")

    def _act_regroup(self, actor, brain, actors, intent, situation, time):
        incident = self.incidents.get(brain.incident)
        sweep = incident.indoor if incident is not None else None
        if sweep is None or not sweep.regroup_slots or sweep.regroup_done:
            return None
        if brain.visible:
            incident.indoor = None
        elif actor.id in sweep.regroup_slots and not actor.transport_boarding and not situation.priority_search:
            actor.state = "regroup"
            goal = sweep.regroup_slots[actor.id]
            return ActionPlan(goal if math.dist(actor.xy, goal) > config.REGROUP_ARRIVAL_M else None, mode="regroup")
        return None

    def _act_boarding(self, actor, brain, actors, intent, situation, time):
        if actor.transport_boarding and not brain.visible:
            actor.state = "boarding"
            return ActionPlan(actor.boarding_goal, mode="boarding", face=True, approximate=True)
        return None

    def _act_contact(self, actor, brain, actors, intent, situation, time):
        memory = brain.memory
        if not memory.visible:
            return None
        brain.combat.combat_alert_until = time + config.COMBAT_ALERT_SECONDS
        brain.search.next_sweep_at, brain.search.sweep_pass = 0.0, 0
        brain.search.cover = None
        actor.state = "combat"
        brain.search.task.cue = None
        brain.search.task.target = None
        brain.look.point, brain.look.reason = memory.last_seen, "교전 대상"
        if situation.old_state not in {"combat", "retreat"}:
            brain.combat.blocked_fire_at = None
            brain.combat.fire_at, brain.combat.burst = time + 0.28, 0
            if brain.combat.peek_home is None:
                # 대량 동시 발각 때 모든 병사가 같은 프레임에 엄폐 후보를 찾지 않게 한다.
                brain.combat.action = "fire"
                brain.combat.action_until = time + (int(brain.aggression * 1000) % 8) * .025
        if not self.combat.peek(actor, brain, memory.last_seen, time):
            visibility = self.light_at(actor, situation.player.position) if self.light_at else 1.0
            self.combat.choose(actor, brain, actors, memory.last_seen, time, visibility=visibility)
        goal = brain.combat.action_goal
        if brain.combat.action in {"cover", "retreat", "pin", "reload", "peek_return"}:
            actor.state = "retreat"
        if (time >= brain.combat.fire_at and time >= actor.equip_until and actor.weapon and not actor.weapon.reloading
              and time >= actor.weapon.next_shot
              and actor.weapon.chambered and brain.combat.action in {"fire", "advance", "peek", "flank", "reposition", "pin"}):
            intent.fire = True
        return ActionPlan(goal, approach="advance" if brain.combat.action == "advance" else None)

    @staticmethod
    def _radio_blocked(actor, brain, time):
        return (actor.hp <= 0 or not actor.present or actor.transport_boarding or actor.hurt_until > time
                or brain.combat.suppression >= 0.55 or brain.motion.door_stack is not None
                or brain.combat.peek_home is not None
                or brain.visible
                or (brain.memory.recognition >= NOTICE_THRESHOLD
                    and time - brain.memory.glimpse_at < 0.5))

    def cancel_radio(self, actor, time, reason):
        brain = self.brains.get(actor.id)
        if brain is None or brain.radio.started_at is None:
            return
        brain.radio.started_at = None
        brain.radio_at = time + config.RADIO_RETRY_SECONDS
        if self.emit:
            self.emit("radio_interrupted", time, actor, reason=reason)

    def _act_radio(self, actor, brain, actors, intent, situation, time):
        memory, radio = brain.memory, brain.radio
        if brain.contact_at is None or memory.last_seen is None or time - memory.seen_at > config.RADIO_CONTACT_MAX_AGE:
            self.cancel_radio(actor, time, "stale_contact")
            return None
        since_contact = time - brain.contact_at
        if since_contact >= config.LOCAL_REPORT_DELAY_SECONDS and radio.shouted_contact_at != brain.contact_at:
            self.squad.report_sighting(actor, brain, actors, time, local_only=True)
            radio.shouted_contact_at = brain.contact_at
        if self._radio_blocked(actor, brain, time):
            self.cancel_radio(actor, time, "pressure")
            return None
        if radio.started_at is None:
            point = self.squad.report_point(brain)
            if (since_contact + 1e-8 < config.RADIO_GRACE_SECONDS or time < brain.radio_at
                    or (point == radio.sent_point and memory.seen_at - radio.sent_at < config.RADIO_CONTACT_MAX_AGE)):
                return None
            radio.started_at = time
            if self.emit:
                self.emit("radio_started", time, actor)
        actor.state = "radio"
        brain.look.point, brain.look.reason = memory.last_seen, "목격 무전"
        return ActionPlan(None, mode="radio")

    def finish_radios(self, actors, time):
        """이 틱의 피격·사망을 처리한 뒤에만 보고를 전달한다."""
        for actor in actors:
            brain = self.brains[actor.id]
            radio = brain.radio
            if radio.started_at is None:
                continue
            if brain.memory.last_seen is None:
                self.cancel_radio(actor, time, "stale_contact")
                continue
            if self._radio_blocked(actor, brain, time):
                self.cancel_radio(actor, time, "pressure")
                continue
            if time - radio.started_at + 1e-8 < config.RADIO_TRANSMIT_SECONDS:
                continue
            point = self.squad.report_point(brain)
            success = self.report_contact(actor, point, time) if self.report_contact else True
            radio.started_at = None
            brain.radio_at = time + (config.RADIO_UPDATE_SECONDS if success else config.RADIO_CONTACT_MAX_AGE)
            if success:
                self.squad.report_sighting(actor, brain, actors, time)
                radio.sent_point, radio.sent_at = point, time
            if self.emit and (not success or not self.report_contact):
                self.emit("radio_completed" if success else "radio_failed", time, actor, report=point)
        self._report_engagements(actors, time)

    def _report_engagements(self, actors, time):
        if self.report_engagement is None:
            return
        groups = {}
        for actor in actors:
            if actor.hp <= 0 or not actor.present or actor.transport_boarding:
                continue
            brain = self.brains[actor.id]
            combat = brain.combat
            if (combat.report_point is None or time - combat.report_activity_at > config.COMBAT_REPORT_ACTIVITY_SECONDS
                    or time - combat.report_started_at < config.COMBAT_REPORT_GRACE_SECONDS + config.COMBAT_REPORT_TRANSMIT_SECONDS):
                continue
            key = actor.position.floor, actor.source_unit or brain.incident or actor.id
            groups.setdefault(key, []).append(actor)
        for members in groups.values():
            if time - max(max(self.brains[member.id].radio.combat_reported_at,
                              self.brains[member.id].radio.sent_at) for member in members) < config.COMBAT_REPORT_REFRESH_SECONDS:
                continue
            if time < max(self.brains[member.id].radio.combat_retry_at for member in members):
                continue
            actor = min(members, key=lambda member: (self.brains[member.id].combat.suppression, member.id))
            brain = self.brains[actor.id]
            memory, combat = brain.memory, brain.combat
            seen = memory.last_seen is not None and time - memory.seen_at < 3
            point = self.squad.report_point(brain) if seen else combat.report_point
            if point is None:
                continue
            radius = 0.0 if seen else config.COMBAT_REPORT_RADIUS_M
            sent = self.report_engagement(actor, point, radius, time)
            for member in members:
                self.brains[member.id].radio.combat_retry_at = time + config.COMBAT_REPORT_RETRY_SECONDS
            if not sent:
                continue
            for member in members:
                self.brains[member.id].radio.combat_reported_at = time
            if seen:
                brain.radio.started_at = None
                brain.radio.sent_point, brain.radio.sent_at = point, time

    def _act_peek(self, actor, brain, actors, intent, situation, time):
        memory = brain.memory
        combat = brain.combat
        threat = (combat.return_fire_point if combat.return_fire_point is not None
                  and time < combat.return_fire_until else memory.last_seen)
        if not (combat.peek_home is not None and self.combat.peek(actor, brain, threat, time)):
            return None
        actor.state = "retreat"
        return ActionPlan(combat.action_goal, threat or combat.cover_threat)

    def _act_tactical(self, actor, brain, actors, intent, situation, time):
        mode, target = brain.tactical_mode, brain.tactical_goal
        threat = brain.tactical_threat
        if (mode == "pursue" and brain.memory.recognition >= NOTICE_THRESHOLD
                and time - brain.memory.glimpse_at < 0.5):
            return None
        if not mode or situation.priority_search and brain.search.priority_cue.kind not in {"seen", "reported"}:
            return None
        if mode == "withdraw":
            if target is None or brain.motion.failed(target, self.world.revision):
                target = self.cover_finder.withdraw(actor, threat, ())
                brain.tactical_goal = target
            if target is None:
                return None
            actor.state = "retreat" if math.dist(actor.xy, target) > .5 else "combat_guard"
            brain.look.point, brain.look.reason = threat, "후퇴 중 위협 경계"
            return ActionPlan(target if actor.state == "retreat" else None, threat)
        if mode != "pursue" or target is None:
            return None
        if math.dist(actor.xy, target) < .75 or brain.motion.failed(target, self.world.revision):
            brain.tactical_mode = "searched"
            return None
        actor.state = "search"
        self.search.watch_visible_space(actor, brain, threat, time)
        return ActionPlan(target, threat, face=False, approximate=True)

    def _act_formation(self, actor, brain, actors, intent, situation, time):
        formation = brain.combat.formation
        if (formation is None or situation.urgent or brain.combat.action in {"cover", "peek", "peek_return"}
                or brain.memory.recognition >= NOTICE_THRESHOLD
                and time - brain.memory.glimpse_at < 0.5):
            return None
        anchor, goal = formation
        if math.dist(anchor, goal) <= SIGHT_RANGE or (situation.priority_search and brain.search.priority_cue.kind != "seen"):
            return None
        memory = brain.memory
        known = memory.reported if memory.reported_at > memory.seen_at else memory.last_seen
        if (known is None or time - max(memory.seen_at, memory.reported_at) > 8
                or math.dist(anchor, known) > 1.5 or not self.world.navigation.walkable(goal)
                or brain.motion.failed(goal, self.world.revision)):
            brain.combat.formation = None
            return None
        actor.state = "search" if math.dist(actor.xy, goal) > 0.12 else "combat_guard"
        brain.look.point, brain.look.reason = anchor, "분대 목표"
        return ActionPlan(goal if actor.state == "search" else None, anchor)

    def _act_search(self, actor, brain, actors, intent, situation, time):
        memory, search, combat = brain.memory, brain.search, brain.combat
        priority = situation.priority_search
        if not (priority or situation.tracking or situation.investigating or situation.reported
                or situation.incoming is not None or (situation.confirmed and combat.incoming is not None)):
            return None
        cue = search.priority_cue
        point = memory.last_seen if situation.tracking else None
        contact_at = memory.seen_at if situation.tracking else -math.inf
        if situation.reported and (point is None or (memory.report_source != actor.id and memory.reported_at > contact_at)):
            point, contact_at = memory.reported, memory.reported_at
        if cue is not None and (priority or (search.priority_checked and cue.kind != "seen"
                and cue.at >= contact_at and time - cue.at < SOUND_MEMORY_SECONDS)):
            point, contact_at = cue.point, cue.at
        elif situation.investigating and memory.last_sound is not None and (
                point is None or memory.sound_at > contact_at + 0.5):
            point = memory.last_sound
        if situation.light and (point is None or memory.light_at > contact_at):
            point, contact_at = memory.light_origin, memory.light_at
        point = point if point is not None else situation.incoming or combat.incoming
        defensive_threat = (combat.return_fire_point
                            if combat.return_fire_point is not None and time < combat.return_fire_until
                            else point)
        sound_only = situation.investigating and point == memory.last_sound and memory.last_sound is not None
        actor.state = "search" if priority or situation.confirmed else "alert"
        cover_context = combat.peek_home is not None or (combat.action == "cover" and (priority or situation.old_state == "retreat"))
        if cover_context and self.combat.continue_cover(actor, brain, actors, defensive_threat, time):
            actor.state = "retreat"
            return ActionPlan(combat.action_goal, defensive_threat)
        if combat.suppression >= 0.55 or (priority and situation.urgent):
            search.task.cue = None
            self.combat.choose(actor, brain, actors, defensive_threat, time)
            actor.state = "retreat"
            return ActionPlan(combat.action_goal, defensive_threat)
        holding = not priority and situation.confirmed and not situation.investigating and (
            time < search.next_sweep_at)
        if holding:
            goal = search.cover
            if goal is None or math.dist(actor.xy, goal) <= 0.35 or brain.motion.failed(goal, self.world.revision):
                goal = search.cover = None
            actor.state = "combat_guard"
            self.search.watch_visible_space(actor, brain, point, time)
            return ActionPlan(goal, point)
        indoors = getattr(self.world, "is_indoors", lambda _: False)
        indoor_search = indoors(actor.xy) or indoors(point)
        if situation.confirmed or indoor_search:
            intent.move_multiplier = config.INDOOR_MOVE_MULTIPLIER
        if search.next_sweep_at and (situation.investigating or time >= search.next_sweep_at):
            search.task.cue, search.next_sweep_at = None, 0.0
        key = (cue.kind, cue.point, cue.at) if priority else (actor.state, point)
        goal, finished = self.search.investigate(actor, brain, key, time,
            sound_only=sound_only, confirmed=priority or situation.confirmed, direct=priority or indoor_search)
        if finished:
            if priority or sound_only:
                checked_cue = cue if priority else SearchCue("sound", point, memory.sound_at)
                verified = point in search.checked
                self.search.finish_investigation(actor, brain, checked_cue, time, verified)
                if verified:
                    self.squad.report_inspection(actor, brain, actors, checked_cue, time)
            if priority:
                search.task.sound_cue = None
            elif situation.confirmed:
                search.next_sweep_at = time + config.RESEARCH_INTERVAL_SECONDS
                search.sweep_pass += 1
                actor.state = "combat_guard"
                goal = search.cover = self.cover_finder.choose(actor, point)
                self.search.watch_visible_space(actor, brain, point, time)
            else:
                actor.state, goal = self._patrol(actor, brain, time)
        elif not priority and (situation.urgent or (combat.action in {"cover", "pin", "retreat"} and time < combat.action_until)):
            self.combat.choose(actor, brain, actors, point, time)
            if combat.action in {"cover", "retreat", "pin"}:
                actor.state, goal = "retreat", combat.action_goal
        focused_approach = actor.state == "search" and goal is not None and (priority or indoor_search)
        approach = None
        if goal is not None and actor.state in {"search", "alert"}:
            if priority and cue.point == goal and cue.kind in {"seen", "reported"}:
                approach = "seen"
            elif (priority and cue.point == goal and cue.kind == "sound") or (not situation.priority_search and goal == memory.last_sound):
                approach = ("sound", memory.sound_at)
        return ActionPlan(goal, point, priority=focused_approach, approach=approach,
            approximate=actor.state in {"search", "alert"} and not focused_approach and goal != memory.last_sound and goal not in self.exits,
            face=not focused_approach and actor.state not in {"retreat", "combat_guard"} and combat.action != "peek")

    def _act_sound(self, actor, brain, actors, intent, situation, time):
        memory = brain.memory
        if not situation.looking_for_sound:
            return None
        ally_fire = memory.ally_gunfire_at > memory.sound_heard_at and time - memory.ally_gunfire_at < 1.0
        actor.state = "alert" if ally_fire else "idle"
        brain.look.point = memory.ally_gunfire_point if ally_fire else memory.last_sound
        brain.look.reason = "아군 사격 방향 경계" if ally_fire else "소리 방향 확인"
        return ActionPlan(None)

    def _act_notice(self, actor, brain, actors, intent, situation, time):
        memory = brain.memory
        if (situation.confirmed or situation.incoming is not None or memory.glimpse is None
                or memory.recognition < NOTICE_THRESHOLD):
            return None
        actor.state = "alert"
        brain.look.point, brain.look.reason = memory.glimpse, "수상한 움직임 확인"
        inspecting = memory.recognition >= INSPECT_THRESHOLD and math.dist(actor.xy, memory.glimpse) > 1.5
        return ActionPlan(memory.glimpse if inspecting else None, approximate=inspecting)

    def _act_patrol(self, actor, brain, actors, intent, situation, time):
        brain.clear_contact()
        actor.state, goal = self._patrol(actor, brain, time)
        return ActionPlan(goal, face=True, approximate=goal not in self.exits)

    def _execute_plan(self, actor, brain, intent, plan, situation, time, budget, previous_facing, approaches, approach_looks):
        goal, weapon, combat = plan.goal, actor.weapon, brain.combat
        if actor.state not in {"search", "alert"} and brain.search.task.execution is not None:
            brain.search.task.execution.stop(Status.INVALID)
        if plan.mode == "radio":
            return self.motion.move(actor, brain, intent, MoveRequest(None), time, budget)
        moving_to_cover = actor.state == "retreat" and combat.action == "cover" and goal is not None and math.dist(actor.xy, goal) > 0.3
        intent.reload = bool(weapon and not weapon.chambered and not weapon.reloading
                             and not moving_to_cover and (weapon.reserve > 0 or weapon.stage >= 2
                                                          or actor.inventory.get(f"ammo:{weapon.spec.ammo_type}", 0) > 0))
        if brain.search.task.scanning and plan.goal is None and actor.state in {"search", "alert"}:
            return self.motion.move(actor, brain, intent, MoveRequest(None), time, budget)
        if actor.state == "retreat" and not brain.visible:
            watch = plan.threat
            if combat.peek_home is None:
                watch = situation.incoming or (brain.memory.last_sound if situation.fresh_sound and not situation.tracking else watch)
            if watch is not None:
                brain.look.point, brain.look.reason = watch, "엄폐 중 경계"
        if actor.state == "retreat" and combat.action == "cover" and not moving_to_cover:
            goal = None
        starting_peek = combat.peek_home is not None and combat.action == "peek" and not combat.peek_departed
        if starting_peek and not brain.visible and plan.threat is not None and abs(math.remainder(
                math.atan2(plan.threat[1] - actor.xy[1], plan.threat[0] - actor.xy[0]) - previous_facing[actor.id], math.tau)) > math.radians(15):
            combat.action_until += 1 / 60
            goal = None
        group = actor.source_unit or brain.incident
        grouped = group and plan.approach is not None
        if grouped:
            key = (actor.team, actor.position.floor, bool(actor.source_unit), group, plan.approach)
            approaches.setdefault(key, []).append(ApproachMove(actor, brain, intent, goal, plan.approximate, priority=plan.priority))
        else:
            budget = self.motion.move(actor, brain, intent, MoveRequest(goal, face=plan.face, approximate=plan.approximate), time, budget)
        if starting_peek and any(intent.direction):
            combat.peek_departed = True
        if plan.room_sweep or plan.priority or plan.mode in {"yield", "regroup"}:
            sweep = brain.search.task.sweep if plan.mode == "yield" and actor.state == "search" else None
            if not grouped:
                self.search.pace_indoor_movement(actor, brain, intent, time,
                    room_sweep=plan.room_sweep, independent_look=plan.priority or sweep is not None)
            if sweep is not None:
                self.search.look_at_indoor_samples(actor, brain, time, sweep)
            if plan.priority:
                approach_looks[actor.id] = plan.threat, plan.sound_sweep
        else:
            brain.motion.speed = 0.0
            if not brain.search.task.staging:
                brain.search.task.scan.exposure.clear()
        intent.retreat_fire = bool(not plan.mode and actor.state == "retreat" and brain.visible
            and (any(intent.direction) or (combat.action == "cover" and not moving_to_cover))
            and combat.action in {"cover", "retreat"} and time >= combat.fire_at
            and weapon and weapon.chambered and not weapon.reloading)
        return budget

    def _finish_looks(self, actors, intents, approach_looks, time, previous_facing):
        for actor in actors:
            if actor.id in intents and not self.brains[actor.id].memory.visible:
                brain = self.brains[actor.id]
                intent = intents[actor.id]
                approach_look = approach_looks.get(actor.id)
                if approach_look is not None and brain.motion.door_stack is None:
                    cue_point, sweep = approach_look
                    if sweep is not None and (any(intent.direction) or brain.motion.door_wait):
                        self.search.look_at_indoor_samples(actor, brain, time, sweep)
                    if sweep is None or not brain.search.task.scan.walk_look_started:
                        self.search.watch_visible_space(actor, brain, cue_point, time)
                rate = (config.INDOOR_TURN_RADIANS_PER_S if actor.state == "regroup" or brain.motion.yield_point is not None
                        or (actor.state == "search" and (brain.search.task.sweep is not None or brain.search.investigating_priority))
                        else config.SEARCH_TURN_RADIANS_PER_S)
                if brain.motion.door_stack is not None:
                    brain.search.task.scan.exposure.clear()
                    rate = config.INDOOR_TURN_RADIANS_PER_S
                elif intent.face_path:
                    rate = config.PATH_TURN_RADIANS_PER_S
                elif actor.state == "search" and (brain.search.task.target is not None and brain.motion.goal == brain.search.task.target
                                                or approach_look is not None and brain.search.task.scan.walk_look_started):
                    rate = config.INDOOR_SWEEP_TURN_RADIANS_PER_S
                if brain.look.point is not None:
                    face(actor, brain.look.point)
                if brain.look.sample is not None and brain.motion.door_stack is None:
                    actor.facing = turn_indoor_gaze(actor, brain, previous_facing[actor.id], rate)
                else:
                    brain.look.turn_rate = 0.0
                    actor.facing = turn_toward(previous_facing[actor.id], actor.facing, 1 / 60, rate=rate)
                if brain.look.sample is not None:
                    self.search.confirm_view(actor, brain, time)
            elif actor.id in intents and self.brains[actor.id].look.point is not None:
                face(actor, self.brains[actor.id].look.point)

    def _throwable_decisions(self, actors, intents, time, previous_facing):
        if not self.throwable_specs or self.throw_clear is None:
            return
        self.throw_claims = {key: value for key, value in self.throw_claims.items() if time < value[1]}
        for actor in actors:
            intent = intents.get(actor.id)
            if intent is None or actor.hp <= 0:
                continue
            brain = self.brains[actor.id]
            combat, memory = brain.combat, brain.memory
            if (time >= combat.combat_alert_until or time < combat.throw_until
                    or brain.radio.started_at is not None or combat.peek_home is not None
                    or actor.state not in {"combat", "retreat", "combat_guard"}):
                continue
            group = actor.source_unit or brain.incident or actor.id
            claim = self.throw_claims.get(group)
            if claim is not None and claim[0] != actor.id:
                continue
            seen_threat = memory.last_seen if memory.last_seen is not None and time - memory.seen_at < 3 else None
            threat = seen_threat or (combat.return_fire_point if time < combat.return_fire_until else None)
            if threat is None:
                continue
            distance = math.dist(actor.xy, threat)
            pressure = combat.suppression
            kind, target = None, None
            if actor.inventory.get("throwable:smoke", 0) and (pressure >= .55 or brain.tactical_mode == "withdraw"):
                kind = "smoke"
                fraction = min(4.0 / max(distance, .01), .7)
                target = (actor.xy[0] + (threat[0] - actor.xy[0]) * fraction,
                          actor.xy[1] + (threat[1] - actor.xy[1]) * fraction)
                if any(cloud.floor == actor.position.floor and math.dist(cloud.position, target) < cloud.radius + 2
                       for cloud in self.world.geometry.smoke):
                    kind = None
            elif (actor.inventory.get("throwable:frag", 0) and seen_threat is not None
                  and time - memory.seen_at < 1.5
                  and pressure < .75 and combat.action in {"cover", "pin"}
                  and brain.contact_at is not None and time - brain.contact_at >= 2
                  and 5 <= distance <= self.throwable_specs["frag"].throw_range):
                kind, target = "frag", threat
            if kind is None or not self.throw_clear(actor, target):
                continue
            effect = self.throwable_specs[kind].effect
            if kind == "frag" and any(other.hp > 0 and other.team == actor.team
                                       and other.position.floor == actor.position.floor
                                       and math.dist(other.xy, target) < effect.radius + 1.5 for other in actors):
                continue
            self.throw_claims[group] = actor.id, time + 1.5
            bearing = math.atan2(target[1] - actor.xy[1], target[0] - actor.xy[0])
            actor.facing = turn_toward(previous_facing[actor.id], bearing, 1 / 60,
                                       rate=config.PATH_TURN_RADIANS_PER_S)
            brain.look.point, brain.look.reason = target, "투척 지점 확인"
            intent.direction = (0, 0)
            intent.open_door = False
            intent.fire = intent.retreat_fire = intent.suppress_fire = intent.reload = False
            if abs(math.remainder(bearing - actor.facing, math.tau)) <= math.radians(12):
                intent.throwable_kind, intent.throwable_target = kind, target
                combat.throw_until = time + 9.0
                self.throw_claims[group] = actor.id, time + 2.0

    def _suppressive_fire(self, actors, intents, time, previous_facing):
        groups = {}
        door_controlled = {passage.actor_id for passage in self.door_traffic.passages.values()}
        for actor in actors:
            intent = intents.get(actor.id)
            if (intent is None or intent.fire or intent.retreat_fire or intent.throwable_kind
                    or intent.reload or actor.id in door_controlled or actor.hp <= 0):
                continue
            brain, weapon = self.brains[actor.id], actor.weapon
            memory, combat = brain.memory, brain.combat
            reactive = combat.return_fire_point is not None and time < combat.return_fire_until
            target = combat.return_fire_point if reactive else memory.last_seen
            if (memory.visible or target is None or
                    (not reactive and (time - memory.seen_at > 3.0 or brain.search.task.sweep is not None))
                    or time >= combat.combat_alert_until or actor.state not in {"search", "combat_guard", "retreat"}
                    or combat.action in {"peek_return", "reload"}
                    or (not reactive and combat.action == "retreat" and any(intent.direction))
                    or brain.motion.door_wait or brain.motion.door_stack is not None
                    or (reactive and time < combat.return_fire_check_at)
                    or weapon is None or not weapon.chambered
                    or weapon.reloading or time < combat.fire_at or time < actor.equip_until
                    or math.dist(actor.xy, target) > weapon.spec.range_m):
                continue
            key = actor.position.floor, actor.source_unit or brain.incident or actor.id
            groups.setdefault(key, []).append((actor, target, reactive))
        for members in groups.values():
            limit = max(1, len(members) // 3)
            members.sort(key=lambda row: (not row[2], self.brains[row[0].id].combat.fired_at,
                                          self.brains[row[0].id].combat.suppression, row[0].id))
            issued = 0
            for actor, target, reactive in members:
                if issued >= limit:
                    break
                brain = self.brains[actor.id]
                if reactive and self.world.geometry.raycast(actor.xy, target, category="bullet") is not None:
                    brain.combat.return_fire_check_at = time + config.RETURN_FIRE_BLOCKED_RETRY_S
                    continue
                dx, dy = target[0] - actor.xy[0], target[1] - actor.xy[1]
                bearing = math.atan2(dy, dx)
                actor.facing = turn_toward(previous_facing[actor.id], bearing, 1 / 60,
                                           rate=config.INDOOR_TURN_RADIANS_PER_S)
                brain.look.point, brain.look.reason = target, (
                    "피탄 방향 대응" if reactive else "마지막 목격 위치 제압")
                if abs(math.remainder(bearing - actor.facing, math.tau)) > math.radians(8):
                    continue
                muzzle = weapon_pose(actor)[1]
                if (self.world.geometry.raycast(actor.xy, muzzle, category="bullet") is not None
                        or self.world.geometry.raycast(muzzle, target, category="bullet") is not None):
                    if reactive:
                        brain.combat.return_fire_check_at = time + config.RETURN_FIRE_BLOCKED_RETRY_S
                    continue
                if any(other.id != actor.id and other.hp > 0 and other.team == actor.team
                       and other.position.floor == actor.position.floor
                       and segment_distance(*other.xy, *muzzle, *target) < other.radius + .2
                       for other in actors):
                    if reactive:
                        brain.combat.return_fire_check_at = time + config.RETURN_FIRE_ALLY_RETRY_S
                    continue
                intents[actor.id].suppress_fire = True
                intents[actor.id].return_fire = reactive
                issued += 1

    def _report_predictions(self, actors, time):
        if self.report_prediction is None:
            return
        groups = {}
        for actor in actors:
            if actor.hp <= 0:
                continue
            brain = self.brains[actor.id]
            if brain.tactical_mode != "pursue" or brain.tactical_goal is None:
                continue
            age = time - brain.tactical_seen_at
            if (not 2 <= age <= 10 or brain.radio.sent_at < brain.tactical_seen_at
                    or brain.tactical_qrf_reported_at >= brain.tactical_seen_at
                    or time < brain.tactical_qrf_retry_at):
                continue
            key = actor.source_unit or brain.incident or actor.id
            groups.setdefault(key, []).append(actor)
        for members in groups.values():
            actor = min(members, key=lambda member: member.id)
            brain = self.brains[actor.id]
            radius = min(20.0, 2.0 + (time - brain.tactical_seen_at) * 2.5)
            key = actor.source_unit or brain.incident or actor.id
            predicted = self.tactics.predictions.get(key, brain.tactical_goal)
            sent = self.report_prediction(actor, predicted, radius, time)
            for member in members:
                other = self.brains[member.id]
                other.tactical_qrf_retry_at = time + 1.0
                if sent:
                    other.tactical_qrf_reported_at = brain.tactical_seen_at

    def update(self, actors, player, time, *, player_motion=1.0):
        self.search.begin_tick()
        self.squad.begin_tick(actors)
        intents, budget = {}, 2 if len(actors) >= 32 else 1
        if len(actors) >= 32:
            self.motion.prepare_routes(actors, self.brains, budget, time)
        else:
            self.motion.route_owners = None
        approach_looks = {}
        approaches = {}
        self.squad.maintain_incidents(time)
        self.tactics.update(actors, self.brains, time)
        self._report_predictions(actors, time)
        self.squad.unblock_search(actors, time)
        self.near_count = 0
        previous_facing = {actor.id: actor.facing for actor in actors}
        px, py = player.xy
        ordered = sorted(actors, key=lambda actor: (actor.position.x - px) ** 2 + (actor.position.y - py) ** 2)
        candidates, reaches, sources = [], {}, {}
        if player.hp > 0:
            for actor in ordered:
                brain = self.brains[actor.id]
                if (actor.hp <= 0 or actor.position.floor != player.position.floor
                        or time < brain.sense_at or time < actor.blinded_until):
                    continue
                reach = (self.vision_reach(actor, player.position) if self.vision_reach else
                         self.sight_reach(actor) if self.sight_reach else SIGHT_RANGE)
                reaches[actor.id] = reach
                source = self.light_source(actor, player) if self.light_source else None
                margin = SIGHT_RETENTION_MARGIN if brain.memory.exposed or brain.memory.visible else 0
                dx, dy = px - actor.position.x, py - actor.position.y
                distance_squared = dx * dx + dy * dy
                facing_dot = dx * math.cos(actor.facing) + dy * math.sin(actor.facing)
                if (distance_squared <= (max(reach + margin, source[1] if source else 0)) ** 2
                        and facing_dot >= 0 and facing_dot * facing_dot >= distance_squared * 0.25):
                    candidates.append(actor)
                    if source is not None and distance_squared <= source[1] ** 2:
                        sources[actor.id] = source
        sight = (dict(zip((actor.id for actor in candidates),
                          self.world.geometry.sight_flags((px, py), [actor.xy for actor in candidates],
                                                          floor=player.position.floor)))
                 if len(candidates) > 3 else {})
        for actor in ordered:
            if actor.hp <= 0:
                continue
            brain, intent = self.brains[actor.id], Intent()
            previous_action = actor.state, brain.combat.action, brain.tactical_mode
            situation = self._sense_actor(actor, brain, player, time, previous_facing, player_motion,
                                          clear_sight=sight.get(actor.id), reach=reaches.get(actor.id),
                                          source=sources.get(actor.id))
            if situation.distant:
                if time < brain.far_at:
                    continue
                intent.step_dt = min(0.5, time - brain.far_updated)
                brain.far_at, brain.far_updated = time + 0.5, time
                brain.memory.visible = False
                brain.clear_contact()
                actor.state, goal = self._patrol(actor, brain, time)
                budget = self.motion.move(actor, brain, intent, MoveRequest(goal, approximate=True), time, budget)
            else:
                decision = self.decisions.get(actor.id)
                if decision is None:
                    decision = self.decisions[actor.id] = ActorDecision([
                        self._act_radio, self._act_yield, self._act_regroup, self._act_boarding,
                        self._act_contact, self._act_peek, self._act_tactical, self._act_formation, self._act_notice,
                        self._act_search, self._act_sound, self._act_patrol,
                    ])
                plan = decision.choose(actor, brain, actors, intent, situation, time)
                budget = self._execute_plan(
                    actor, brain, intent, plan, situation, time, budget, previous_facing, approaches, approach_looks)
            current_action = actor.state, brain.combat.action, brain.tactical_mode
            if current_action != previous_action:
                self.trace.append({"at": round(time, 2), "actor": actor.id,
                                   "from": previous_action, "to": current_action,
                                   "goal": brain.combat.action_goal or brain.tactical_goal or brain.motion.goal,
                                   "visible": brain.memory.visible,
                                   "suppression": round(brain.combat.suppression, 2),
                                   "look": brain.look.reason})
            intents[actor.id] = intent
        self.squad.move_approaches(approaches, time, budget, self.motion, self.search)
        self.squad.update_regroups(actors, time)
        self.door_traffic.update(self.world, actors, self.brains, intents, time, previous_facing=previous_facing)
        self.crowd.apply(actors, intents, time, self.brains,
                         controlled={passage.actor_id for passage in self.door_traffic.passages.values()})
        self._finish_looks(actors, intents, approach_looks, time, previous_facing)
        self._throwable_decisions(actors, intents, time, previous_facing)
        self._suppressive_fire(actors, intents, time, previous_facing)
        self.combat.blocked_search_budget = 4 if self.near_count >= 64 else 8 if self.near_count >= 32 else None
        self.squad.end_tick()
        return intents


class ActorDecision:
    """우선순위대로 행동을 선택하고, 선점된 수색 예약만 반납한다."""

    def __init__(self, actions):
        self.actions = tuple(actions)
        self.current = None
        self.plan = None

    def choose(self, *frame):
        previous = self.current
        for index, action in enumerate(self.actions):
            plan = action(*frame)
            if plan is None:
                continue
            if previous is not None and index < previous and self.actions[previous].__name__ == "_act_search":
                execution = frame[1].search.task.execution
                if execution is not None:
                    execution.stop(Status.INVALID)
            self.current = index
            self.plan = plan
            return plan
        self.current = None
        return self.plan
