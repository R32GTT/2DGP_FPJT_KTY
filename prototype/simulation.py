"""고정 틱의 플레이 조합. 총기·지각·AI·효과·군수 모듈을 이벤트로 연결한다."""

from dataclasses import dataclass
import math
from zlib import crc32

from campaign.models import Position

from .actors import Actor
from .ai import EnemyAI
from .ai_scenarios import configure
from .bridge import CampaignBridge, create_campaign
from .combat import Combat
from .door_layout import DoorLayout
from .events import EventBus
from .feedback import Feedback
from .movement import move_actor
from .interactions import (
    _emit_sabotage,
    disable_watch_post, exchange_safehouse_weapon, nearby_facility,
    nearby_watch_post, use_facility,
)
from .geometry import Rect
from .inventory import AMMUNITION, C4, MULTITOOL, NIGHT_KIT, PICKUP_REACH, FieldInventory, weapon_slots
from .intelligence import assign_enemy_document, observe_visible, refresh_intelligence_view
from .lighting import Light, OPTICS_MODES, actor_optics, beam_end, incident_light, sky_at
from .perception import SIGHT_RANGE
from .player_issue import issued_weapon, load_player_issue
from .poi import sites as poi_sites
from .roster import CampaignRoster
from .supply_uses import AMMO_USES
from .supply_stacks import build_containers, build_stacks, nearby_stack
from .throwables import Activation, BURST_SECONDS, SmokeCloud, Throwables
from .transport import TransportCrew
from .vehicle_specs import vehicle_rules
from .campaign_presence import CampaignPresence
from .weapons import WeaponState, load_attachments, load_weapons
from .world import DEFAULT_SCENE, World


FIXED_DT = 1 / 60
RESPAWN_PAGE_SIZE = 4
ALARM_SECONDS = 60
ALARM_NOTICE_RANGE = 100.0


@dataclass(frozen=True)
class RegionAlarm:
    position: tuple[float, float]
    until: float
    report: tuple[float, float] | None = None

    def near(self, point):
        return (math.dist(point, self.position) <= ALARM_NOTICE_RANGE
                or self.report is not None and math.dist(point, self.report) <= ALARM_NOTICE_RANGE)


class PlaySimulation:
    def __init__(self, scene=DEFAULT_SCENE, *, ai_scenario=None, search_drill=False,
                 stack_drill=False, stack_variant=0, campaign=None, materialized=True, equipment_range=False,
                 world_root=None, initial_position=None):
        self.world = World(scene, world_root=world_root, initial_position=initial_position)
        self.facilities_by_id = {site["id"]: site for site in self.world.facilities}
        self.poi_sites = poi_sites(self.world)
        self.poi_completed = set()
        self.supply_containers = build_containers(self.world)
        self.supply_stacks = build_stacks(self.world, self.supply_containers)
        stock_centers = {site: (stock["rect"][0] + stock["rect"][2] / 2,
                                stock["rect"][1] + stock["rect"][3] / 2)
                         for site, stock in self.supply_containers.items()}
        self.supply_stack_points = {(site, resource): stock_centers[site]
                                    for site, resource, _ in self.supply_stacks}
        self.equipment_range, self.range_night = equipment_range, False
        range_setup = self.world.data.get("equipment_range")
        if equipment_range and (not range_setup or ai_scenario or search_drill or stack_drill):
            raise ValueError("선택한 장면이나 훈련과 장비 시험장을 함께 사용할 수 없습니다")
        drill = self.world.data.get("search_drill")
        if search_drill and (drill is None or ai_scenario is not None):
            raise ValueError("이 장면에서는 실내 수색 훈련을 시작할 수 없습니다")
        self.search_drill = search_drill
        stack_setup = self.world.data.get("stack_drill")
        if stack_drill and (stack_setup is None or search_drill or ai_scenario is not None):
            raise ValueError("이 장면에서는 문 옆 집결 훈련을 시작할 수 없습니다")
        if stack_drill and not 0 <= stack_variant < len(stack_setup["layouts"]):
            raise ValueError("문 집결 배치 번호가 범위를 벗어났습니다")
        self.stack_drill = stack_drill
        self.stack_variant = stack_variant
        self.stack_title = ""
        player_spawn = drill["observer_spawn"] if search_drill else self.world.data["player_spawn"]
        if initial_position is not None:
            player_spawn = initial_position
        parts = load_attachments()
        self.specs = load_weapons(attachments=parts)
        self.player_issue = load_player_issue(self.specs, parts) if self.world.data.get("generation") else None
        if any(spec.ammo_type not in AMMO_USES for spec in self.specs.values()):
            raise ValueError("총기에 등록되지 않은 탄종 보급 규칙")
        self.player = Actor("player", Position(*player_spawn), speed=3.0,
                            hp=100, armor=40, armor_max=40, team="player", state="player")
        guard_rows = self.world.data["guards"]
        if stack_drill:
            left, right = stack_setup["layouts"][stack_variant]
            self.stack_title = f"{left + right}인 집결 · {left}+{right}"
            layout = DoorLayout.from_rect(self.world.geometry.objects[stack_setup["door"]].rect)
            side = stack_setup["approach_side"]
            positions = []
            for flank, count in ((-1, left), (1, right)):
                for level in range(count):
                    point = list(layout.waiting_position(side, flank, level, Actor.radius))
                    point[layout.across] += side * 0.72
                    positions.append(point)
            guard_rows = [dict(row, position=point) for row, point in
                          zip(guard_rows + stack_setup["extra_guards"], positions)]
        self.guard_records = [Actor(row["id"], Position(*row["position"]), armor=15, armor_max=15,
                                     source_unit=row.get("source_unit", ""), member=row.get("member", -1),
                                     home_node=row.get("home_node", "")) for row in guard_rows]
        new_campaign = campaign is None
        self.player.loadout = {key: WeaponState.ready(self.specs[key])
                               for key in self.world.data.get("player_weapons", ["ar_a", "ar_b"])}
        if new_campaign and self.player_issue:
            weapon = issued_weapon(self.player_issue, "start", self.specs, parts)
            self.player.loadout[weapon.spec.id] = weapon
        self.player.active_weapon = next(iter(self.player.loadout), "")
        for actor, row in zip(self.guard_records, guard_rows):
            key = row.get("weapon", "ar_a")
            actor.loadout = {key: WeaponState.ready(self.specs[key])}
            actor.active_weapon = key
            actor.inventory[f"ammo:{actor.weapon.spec.ammo_type}"] = actor.weapon.reserve
            slot = crc32(actor.id.encode("utf-8")) % 3
            if slot < 2:
                actor.inventory[f"throwable:{'frag' if slot == 0 else 'smoke'}"] = 1
            actor.weapon.reserve = 0
        campaign = create_campaign(self.world) if new_campaign else campaign
        self.campaign = CampaignBridge(campaign, self.world.data["campaign_facility"])
        state = self.campaign.simulation.state
        for profile in {vehicle.profile for vehicle in state.vehicles.values()}:
            vehicle_rules(profile)
        self.road_segments = tuple((state.nodes[road.start].position.x, state.nodes[road.start].position.y,
                                    state.nodes[road.end].position.x, state.nodes[road.end].position.y)
                                   for road in state.roads.values())
        self.roster = CampaignRoster(self.campaign, self.guard_records, self.world)
        self.roster.materialized = materialized
        self.roster.track_player(self.player.xy)
        self.guards = self.roster.sync()
        self.events, self.feedback = EventBus(), Feedback()
        self.operation_notes = {}
        self.enemy_documents = {}
        refresh_intelligence_view(self)
        self.alarms = {}
        authored_lights = {instance["id"]: instance["lights"] for instance in self.world.data.get("placed_prefabs", ())
                           if instance.get("lights")}
        self.fixed_lights = (
            *(Light(**row) for fixtures in authored_lights.values() for row in fixtures),
            *(Light(f"facility/{facility['id']}", tuple(facility["terminal"]), 6.5, (255, 221, 167), 0.75)
              for facility in self.world.facilities if facility["id"] not in authored_lights),
        )
        self._player_exposure = None
        self.ai = EnemyAI(self.world, self.guard_records, [row["patrol"] for row in guard_rows],
                          can_radio=self._can_radio, report_contact=self._report_contact, emit=self.events.emit,
                          light_at=self._light_at)
        self.ai.vision_reach = self._vision_reach
        self.ai.light_source = self._light_source
        self.ai.tactics.light_at = self._tactical_light
        self.ai.report_prediction = self._report_prediction
        self.ai.report_engagement = self._report_engagement
        weapon_roles = {role: spec for spec in self.specs.values() for role in spec.issue_roles}
        self.presence = (CampaignPresence(self.world, self.campaign, self.roster, self.ai, weapon_roles)
                         if self.world.data.get("generation") else None)
        self.transports = TransportCrew(self.world, self.campaign, self.roster, self.ai, weapon_roles["escort"], self.events)
        self.transports.player = self.player
        campaign.recapture_ready = self.transports.recapture_ready
        self.combat = Combat(self.events, self.transports)
        self.time, self.footstep_at = float(campaign.state.world_time), 0.0
        self.guard_footstep_at = {}
        self._chunk_velocity = (0.0, 0.0)
        self.message = "문·단말 가까이에서 행동 목록 확인 · 설정에서 조작 변경 가능"
        if self.world.territories:
            self.message = "지도에서 동서 보급로 확인 · 차단기 가까이에서 상호작용"
        self.respawn_target = None
        self.respawn_site_id = None
        self.respawn_selecting = False
        self.respawn_selected_id = None
        self.respawn_page = 0
        self.respawn_sites = {site["id"]: site for site in self.world.facilities if site["kind"] == "safehouse"}
        self.dropped = []
        self.safehouse_stash = {}
        self.inventory = FieldInventory(self, parts)
        self.facility_interaction = None
        self.interaction_latched = False
        self.planted_charges = {}
        self.road_charges = []
        if new_campaign and self.presence and campaign.state.player_stock["night_gear"]:
            self.inventory.carried[NIGHT_KIT] = campaign.state.player_stock["night_gear"]
        self.throwables = Throwables(self.inventory.throwable_specs)
        self.world.geometry.smoke = self.throwables.smoke
        self.ai.throwable_specs = self.throwables.specs
        self.ai.throw_clear = lambda actor, target: self._trace_throw(
            actor.position.floor, actor.xy, target) is None
        self.throwable_bursts = []
        self._throwable_effects = {"smoke": self._activate_smoke, "flash": self._activate_flash, "frag": self._activate_frag}
        for spec in self.throwables.specs.values():
            if spec.effect.kind not in self._throwable_effects:
                raise ValueError(f"등록되지 않은 투척 효과: {spec.effect.kind}")
        self.kit_available = True
        self.ai_scenario, self.ai_hint = ai_scenario, ""
        if self.presence:
            self._sync_guards()
        if equipment_range:
            self.fixed_lights += tuple(Light(**{**row, "position": tuple(row["position"]), "color": tuple(row["color"])})
                                       for row in range_setup["lights"])
            for guard in self.guards:
                optics = range_setup["guard_optics"].get(guard.id, {})
                guard.lamp = optics.get("lamp", "off")
                guard.night_vision = optics.get("night_vision", False)
                guard.ir_laser = optics.get("ir_laser", False)
            self.restock_range()
            self.message = "장비 시험장 · F2 초기화 / F3 낮·밤 / F4 보충"
        elif ai_scenario:
            configure(self, ai_scenario)
        elif search_drill:
            self.ai.start_search_drill(self.guards, tuple(drill["last_seen"]))
            self.message = "실내 수색 훈련 · P 시작 · F2 다시 보기"
            self.ai_hint = "관찰 위치에서 M 평면도 · F1 경로 및 판단 표시"
        elif stack_drill:
            source = Actor("stack_drill_sound", Position(*stack_setup["sound"]), team="player")
            self.events.emit("noise", self.time, source, radius=30, strength=0.8, reason="gunshot")
            self.message = f"{self.stack_title} · Esc 메뉴에서 시작"
            self.ai_hint = "M 평면도 · F2 다시 보기 · F3 다음 배치 · 집결 시 자동 일시 정지"
        elif self.world.data.get("training_facility"):
            self.message = "실내 AI 검증 · Esc 메뉴에서 시작 · F2 재시작"
            action_hint = "F 문 사용"
            if drill:
                action_hint = "F3 실내 수색 훈련"
            elif stack_setup:
                action_hint = "F3 문 옆 집결 훈련"
            self.ai_hint = f"{action_hint} · M 평면도 · F1 적군 판단 표시"

    def _signals(self, actor, signals):
        for signal in signals:
            signal = dict(signal)
            kind = signal.pop("kind")
            self.events.emit(kind, self.time, actor, weapon=actor.weapon.spec.id, **signal)
            if kind == "reload_step_started" and signal["noise_radius"] > 0:
                self.events.emit("noise", self.time, actor, radius=signal["noise_radius"], strength=0.25, reason="reload")

    def reload(self, actor=None):
        actor = actor or self.player
        if actor.hp > 0 and actor.weapon is not None:
            if actor is self.player:
                self.inventory.feed_reserve(actor.weapon)
            else:
                key = f"ammo:{actor.weapon.spec.ammo_type}"
                amount = min(actor.inventory.get(key, 0), max(0, actor.weapon.capacity - actor.weapon.reserve))
                if amount:
                    actor.weapon.reserve += amount
                    actor.inventory[key] -= amount
                    if not actor.inventory[key]:
                        del actor.inventory[key]
            self._signals(actor, actor.weapon.start_reload())

    def cancel_reload(self, actor=None):
        actor = actor or self.player
        if actor.weapon is not None:
            self._signals(actor, actor.weapon.cancel_reload())

    def switch_weapon(self, slot):
        keys = weapon_slots(self.player.loadout)
        if self.player.hp <= 0 or not 0 <= slot < len(keys) or keys[slot] in (None, self.player.active_weapon):
            return
        self.cancel_reload()
        self.inventory.stow_reserve(self.player.weapon)
        self.player.active_weapon = keys[slot]
        self.player.equip_until = self.time + 0.25
        self.message = f"{self.player.weapon.spec.name} 장착 / 이전 총기의 완료 단계 보존"

    def _dispatch(self):
        events = self.events.drain()
        stops = []
        for event in events:
            if (event.kind == "killed" and event.data.get("attacker") == self.player.id
                    and event.data.get("team") == "enemy"):
                self.campaign.simulation.state.record("player_kill", actor_id=event.source)
            if event.kind == "facility_damaged" and self.presence:
                key = event.data["facility"]
                if self.campaign.simulation.state.facilities[key].damage:
                    self.campaign.simulation.apply_action({"type": "report_facility_damage", "facility_id": key})
                region = self.campaign.simulation.state.facilities[key].region_id
                point = event.data.get("point", event.position)
                result = self.campaign.report_facility_attack(key, point, event.time)
                if result is not None:
                    self.presence.alert_region(region, point, event.time, key)
            if event.kind == "killed" and event.source in self.roster.by_id:
                actor = self.roster.by_id[event.source]
                if "vehicle_id" not in event.data:
                    assign_enemy_document(self, actor)
                self.ai.cancel_radio(actor, self.time, "killed")
                truck = self.transports.driver_shot(actor, event.data.get("vehicle_id"))
                if truck is None:
                    self.roster.record_loss(actor, seated="vehicle_id" in event.data)
                else:
                    operation = self.campaign.simulation.state.operations[truck.convoy.id]
                    progress = (truck.convoy.progress_m
                                if operation.edge_paid and operation.edge_index == truck.convoy.edge_index else None)
                    self.roster.record_loss(actor, seated=True, driver_vehicle_id=truck.id,
                                            progress_m=progress)
                    stops.append((truck, event.data["incoming"]))
                    self.message = "운전자 전투 불능 · 수송 정차"
                if self.presence:
                    self.presence.record_role_loss(actor)
                for weapon in actor.loadout.values():
                    if weapon.reserve:
                        key = f"ammo:{weapon.spec.ammo_type}"
                        actor.inventory[key] = actor.inventory.get(key, 0) + weapon.reserve
                        weapon.reserve = 0
                if actor.inventory and "vehicle_id" not in event.data:
                    self.inventory.ground.append((actor.xy, actor.inventory))
                actor.inventory = {}
                if actor.loadout:
                    if "vehicle_id" not in event.data:
                        self.dropped.append((actor.xy, actor.loadout))
                    actor.loadout, actor.active_weapon = {}, ""
        if stops:
            self._sync_guards()
            for truck, incoming in stops:
                self.transports.react_to_stop(truck, self.time, incoming)
            events.extend(self.events.drain())
        else:
            self.guards = self.roster.sync() + [actor for actor in self.transports.dismounted
                                                 if actor.hp > 0 and not actor.present]
        self.ai.receive(self.guards, events)
        self.feedback.receive(events)
        if any(event.kind == "killed" and event.source == "player" for event in events):
            if self.transports.player_vehicle_id is not None:
                self.transports.exit_player(force=True)
            self._drop_equipment()
            self.message = "전투 불능 — 안전가옥을 선택해 무장 없이 복귀"

    def _sync_guards(self, *, restore=False):
        previous = self.guards
        self.world.update_chunks(self.player.xy, self._chunk_velocity)
        self.roster.track_player(self.player.xy)
        if self.presence:
            self.presence.prepare(self.time, self.player.xy)
        self.transports.sync(self.time)
        self.guards = self.roster.sync(restore=restore) + [actor for actor in self.transports.dismounted
                                                            if not actor.present]
        active = {actor.id for actor in self.guards}
        for actor in previous:
            if actor.id not in active:
                self.ai.cancel_radio(actor, self.time, "unavailable")
        if self.presence and not self.campaign_complete:
            self.presence.sync_role_losses()
            self.presence.receive_orders(self.time)

    def _radio_region(self, actor):
        territory = self.world.territory_at(actor.xy)
        if territory in self.campaign.simulation.state.regions:
            return territory
        return self.campaign.actor_region(actor)

    def _can_radio(self, sender, receiver):
        region = self._radio_region(sender)
        if region != self._radio_region(receiver):
            return False
        command = self.campaign.local_command(region)
        if self.campaign.has_signal(region) and (command is None or not command.relay_disabled):
            return True
        return command is not None and math.dist(sender.xy, receiver.xy) <= (18 if command.commander_lost else 28)

    def _alarm_position(self, region_id, actor):
        state = self.campaign.simulation.state
        facilities = [state.facilities[key] for key in state.regions[region_id].facility_ids]
        sites = {site["campaign_id"]: site["terminal"] for site in self.world.facilities}
        speakers = [facility for facility in facilities if facility.damage < 100 and facility.id in sites]
        if not speakers:
            return actor.xy
        speaker = min(speakers, key=lambda facility: (math.dist(actor.xy, sites[facility.id]), facility.id))
        return tuple(sites[speaker.id])

    def _report_contact(self, actor, point, seconds, *, estimated_radius=0.0):
        region = self._radio_region(actor)
        if not self.campaign.can_radio_locally(region):
            self.message = "무전 전달 실패 · 통신 연결 없음"
            return False
        result = (self.campaign.report_contact(actor, region, point, seconds,
                                               predicted=estimated_radius > 0, radius_m=estimated_radius)
                  if self.presence else None)
        if result is not None and self.presence:
            self.presence.alert_region(region, point, seconds, actor.id)
        self.events.emit("radio_completed", seconds, actor, report=point, radius=estimated_radius)
        previous = self.alarms.get(region)
        if previous is None or previous.until <= seconds:
            position = self._alarm_position(region, actor)
            self.events.emit("alarm_started", seconds, actor, region=region, speaker=position)
            self.message = ("적이 교전 보고를 접수했습니다 · 지역 경보" if estimated_radius
                            else "적이 목격 보고를 접수했습니다 · 지역 경보")
        else:
            position = previous.position
        self.alarms[region] = RegionAlarm(position, seconds + ALARM_SECONDS, tuple(point))
        if result and result[0] == "ordered":
            self.message = "목격 보고 전달 · 다른 지역에서 지원 병력 출발 준비"
            self.events.emit("support_ordered", seconds, actor, operation_id=result[1], report=point)
        return True

    def _report_engagement(self, actor, point, radius, seconds):
        return self._report_contact(actor, point, seconds, estimated_radius=radius)

    def _report_prediction(self, actor, point, radius, seconds):
        if self.presence is None:
            return False
        region = self._radio_region(actor)
        if not self.campaign.can_radio_locally(region):
            return False
        result = self.campaign.report_contact(actor, region, point, seconds,
                                              predicted=True, radius_m=radius)
        if result is None:
            return False
        self.events.emit("retreat_region_reported", seconds, actor, report=point, radius=radius,
                         response=result[0])
        return True

    def _expire_alarms(self):
        for region in [key for key, alarm in self.alarms.items() if alarm.until <= self.time]:
            del self.alarms[region]

    def raise_facility_alarm(self, facility_id, point):
        region = self.campaign.simulation.state.facilities[facility_id].region_id
        if self.presence:
            self.presence.alert_region(region, point, self.time, self.player.id)
        previous = self.alarms.get(region)
        until = max(previous.until if previous else 0, self.time + ALARM_SECONDS)
        self.alarms[region] = RegionAlarm(tuple(point), until, tuple(point))
        self.events.emit_at("alarm_started", self.time, self.player.id, tuple(point),
                            {"team": self.player.team, "region": region, "speaker": tuple(point)})

    def update_facility_interaction(self, held, *, alternate=False, selected=None):
        if not held or self.player.hp <= 0:
            self.facility_interaction = None
            self.interaction_latched = False
            return
        if self.interaction_latched:
            return
        if selected is not None:
            from .context_actions import nearby_actions
            if selected.key not in {action.key for action in nearby_actions(self)}:
                self.facility_interaction = None
                return
            alternate = selected.kind == "sabotage"
        progress = self.facility_interaction
        if (selected is None and progress is not None and progress["position"] == self.player.xy
                and progress["identity"][3] == alternate):
            site = self.facilities_by_id[progress["identity"][0]]
            at_watch = progress["identity"][1] == "watch"
            stock_resource = progress["identity"][4] if len(progress["identity"]) > 4 else None
        else:
            if selected is not None:
                site = selected.target
                at_watch = selected.kind == "watch"
                stock_resource = selected.resource
            elif self.inventory.nearby(self.dropped) is not None:
                self.facility_interaction = None
                return
            else:
                site = nearby_facility(self.world, self.player.xy)
                watch = nearby_watch_post(self.world, self.player.xy)
                at_watch = watch is not None and (site is None or
                            math.dist(self.player.xy, watch["watch_post"][0])
                            < math.dist(self.player.xy, site["terminal"]))
                if at_watch:
                    site = watch
                stock_resource = None
                if not alternate and not at_watch:
                    pile = nearby_stack(self)
                    if pile is not None:
                        candidate = self.facilities_by_id[pile[0]]
                        if candidate["kind"] in ("warehouse", "hq") and (
                                site is None or math.dist(self.player.xy, pile[2])
                                <= math.dist(self.player.xy, site["terminal"])):
                            site, stock_resource = candidate, pile[1]
        if site is None:
            self.facility_interaction = None
            return
        kind = site["kind"]
        action = "stock" if stock_resource else "watch" if at_watch else ("stash" if alternate else "normal") if kind == "safehouse" else (
            "sabotage" if alternate or kind not in ("warehouse", "hq") else "normal")
        mode = (selected.mode if selected is not None and selected.mode else
                self.inventory.sabotage_mode if action in ("sabotage", "watch", "stock") else "hand")
        charge_id = site["id"] + ("#watch" if at_watch else f"#stock:{stock_resource}" if stock_resource else "")
        if action in ("sabotage", "watch", "stock") and site["campaign_id"]:
            facility = self.campaign.simulation.state.facilities[site["campaign_id"]]
            if action != "stock" and (facility.damage == 100 or at_watch and facility.watch_disabled):
                self.facility_interaction = None
                return
            if action == "stock" and not facility.inventory[stock_resource]:
                self.facility_interaction = None
                return
            if mode == "c4" and charge_id in self.planted_charges:
                self.message = "이 시설에는 C4가 이미 설치됨 · B로 기폭"
                self.facility_interaction = None
                self.interaction_latched = True
                return
        duration = (2.0 if mode == "c4" else 4.0 if mode == "multitool" else 8.0)
        if action not in ("sabotage", "watch", "stock") or action == "stock" and mode != "c4":
            duration = 1.5
        label = ("C4 설치" if mode == "c4" else "멀티툴 파괴" if mode == "multitool" else "맨손 파괴") if action in ("sabotage", "watch") or action == "stock" and mode == "c4" else (
            "무기 보관함" if action == "stash" else "시설 상자 회수" if action == "stock" else "시설 상호작용")
        if selected is not None:
            label = selected.label
        identity = (site["id"], action, mode, alternate, stock_resource)
        if progress is None or progress["identity"] != identity or progress["position"] != self.player.xy:
            progress = {"identity": identity, "elapsed": 0.0, "duration": duration, "label": label,
                        "binding": "supplies" if selected is not None else "facility_alternate" if alternate else "supplies",
                        "position": self.player.xy}
            self.facility_interaction = progress
        progress["elapsed"] = min(duration, progress["elapsed"] + FIXED_DT)
        if progress["elapsed"] < duration - 1e-9:
            return
        self.facility_interaction = None
        self.interaction_latched = True
        if action == "stash":
            self.message = exchange_safehouse_weapon(self, site)
        elif action == "stock" and mode != "c4":
            self.inventory.take_facility_stock(site["id"], stock_resource)
        elif action == "normal":
            self.message = use_facility(self, site, method="hand" if kind == "hq" else None)
        elif mode == "c4":
            self.inventory._remove(self.inventory.carried, C4, 1)
            if C4 not in self.inventory.carried:
                self.inventory.selected_sabotage_mode = "hand"
            self.planted_charges[charge_id] = self.player.position.floor
            self.message = f"{site['name']}에 C4 설치 · B로 원격 기폭"
        elif action == "watch":
            self.message = disable_watch_post(self, site, method=mode)
        else:
            self.message = use_facility(self, site, sabotage=True, method=mode)

    def detonate_charges(self):
        if self.player.hp <= 0 or not (self.planted_charges or self.road_charges):
            self.message = "설치된 C4 없음"
            return
        charges, self.planted_charges = self.planted_charges, {}
        road_charges, self.road_charges = self.road_charges, []
        for charge_id, floor in sorted(charges.items()):
            at_watch = charge_id.endswith("#watch")
            site_id, _, stock_resource = charge_id.partition("#stock:")
            site_id = site_id.removesuffix("#watch")
            site = self.facilities_by_id[site_id]
            point = (self.supply_stack_points[(site_id, stock_resource)] if stock_resource else
                     tuple(site["watch_post"][0] if at_watch else site["terminal"]))
            if stock_resource:
                state = self.campaign.simulation.state
                count = state.facilities[site_id].inventory[stock_resource]
                if count:
                    self.campaign.simulation.apply_action({"type": "destroy_stock", "owner_id": site_id,
                                                           "amount": {stock_resource: count}})
                before = state.facilities[site_id].damage
                self.campaign.damage_facility(site_id, damage=25)
                if state.facilities[site_id].damage > before:
                    state.record("player_sabotage", facility_id=site_id)
                _emit_sabotage(self, site_id, point, method="c4")
            elif at_watch:
                disable_watch_post(self, site, method="c4")
            else:
                use_facility(self, site, sabotage=True, method="c4")
            frag = self.throwables.specs["frag"]
            self.throwable_bursts.append(Activation(frag, self.player.id, floor, point,
                                                    self.time, self.player.team))
            self.combat.blast(self.world, point, floor, frag.effect.radius,
                              (self.player, *self.guards), self.time, self.player.id)
            if floor == 0:
                self.transports.blast_vehicles(point, frag.effect.radius)
            self.events.emit_at("explosion_audio", self.time, self.player.id, point,
                                {"floor": floor, "team": self.player.team})
        for point in road_charges:
            frag = self.throwables.specs["frag"]
            self.throwable_bursts.append(Activation(frag, self.player.id, 0, point,
                                                    self.time, self.player.team))
            self.combat.blast(self.world, point, 0, frag.effect.radius,
                              (self.player, *self.guards), self.time, self.player.id)
            self.transports.blast_vehicles(point, frag.effect.radius)
            self.events.emit_at("explosion_audio", self.time, self.player.id, point,
                                {"floor": 0, "team": self.player.team})
        self.message = f"C4 {len(charges) + len(road_charges)}개 원격 기폭"

    def plant_road_charge(self):
        if self.player.hp <= 0 or self.player.position.floor != 0 or not self.inventory.carried.get(C4):
            return
        self.inventory._remove(self.inventory.carried, C4, 1)
        self.road_charges.append(self.player.xy)
        self.message = "도로에 C4 설치 · 원격 기폭 대기"

    def _drop_equipment(self):
        self.cancel_reload()
        for weapon in self.player.loadout.values():
            self.inventory.stow_reserve(weapon)
        if self.player.loadout:
            self.dropped.append((self.player.xy, self.player.loadout))
        self.player.loadout, self.player.active_weapon = {}, ""
        self.inventory.drop_carried()

    @property
    def danger(self):
        weights = {"combat": 1.0, "radio": 0.85, "search": 0.65, "combat_guard": 0.55, "alert": 0.4, "retreat": 0.8}
        return max((weights.get(actor.state, 0) for actor in self.guards
                    if actor.hp > 0 and math.dist(actor.xy, self.player.xy) < 24), default=0.0)

    @property
    def campaign_complete(self):
        return self.campaign.simulation.state.completed_at is not None

    @property
    def lighting_time(self):
        if self.equipment_range:
            return 0 if self.range_night else 12 * 3600
        return self.campaign.simulation.state.world_time

    @property
    def sky(self):
        lighting_time = self.lighting_time
        if getattr(self, "_sky_time", None) != lighting_time:
            self._sky_time, self._sky_value = lighting_time, sky_at(lighting_time)
        return self._sky_value

    def light_sources(self, sky, floor, *, infrared=False):
        if floor == 0:
            yield from self.fixed_lights
            if self.alarms:
                pulse = 0.5 + 0.5 * math.sin(self.time * math.tau)
                for key, alarm in self.alarms.items():
                    if alarm.until > self.time:
                        yield Light(f"alarm/{key}", alarm.position, 5.0, (255, 56, 40), 0.35 + pulse * 0.55)
        for actor in (self.player, *self.guards):
            if actor.position.floor != floor:
                continue
            lamp, _, _ = actor_optics(actor, sky)
            if lamp == "white":
                yield Light(f"actor/{actor.id}", actor.xy, 11.0, (255, 241, 214),
                            0.95, actor.facing, math.radians(28), floor=floor)
            elif lamp == "infrared" and infrared and sky.infrared:
                yield Light(f"actor/{actor.id}", actor.xy, 12.0, (240, 240, 240),
                            1.0, actor.facing, math.radians(25), infrared=True, floor=floor)

    def laser_targets(self, sky, viewport):
        if (not self.player.night_vision or not sky.infrared or self.player.hp <= 0
                or self.time < self.player.blinded_until):
            return
        reach = 30.0
        for actor in (self.player, *self.guards):
            if (actor.position.floor != self.player.position.floor or not actor_optics(actor, sky)[2]
                    or not Rect(*actor.xy, 0, 0).expanded(reach).overlaps(viewport)):
                continue
            point = beam_end(self.world, actor.xy, actor.facing, reach)
            if point is None or self.world.geometry.smoke_blocks(self.player.xy, point, self.player.position.floor):
                continue
            dx, dy = point[0] - self.player.position.x, point[1] - self.player.position.y
            distance = math.hypot(dx, dy)
            if distance <= 0.01 or beam_end(self.world, self.player.xy, math.atan2(dy, dx), distance) is None:
                yield point

    def _light_at(self, observer, position):
        sky = self.sky
        if self._player_exposure is None:
            self._player_exposure = incident_light(self.world, (position.x, position.y), sky,
                                                   self.light_sources(sky, position.floor, infrared=True))
        visible, infrared = self._player_exposure
        if actor_optics(observer, sky)[1]:
            visible = 1.9 * visible + infrared
        # 근접한 위협은 어둠에서도 조금씩 식별할 수 있다.
        close = 0.46 if math.dist(observer.xy, (position.x, position.y)) <= 2 else 0.0
        return min(1.2, max(0.10, close, visible))

    def _tactical_light(self, observer, point):
        sky = self.sky
        visible, infrared = incident_light(self.world, point, sky,
                                            self.light_sources(sky, observer.position.floor, infrared=True))
        return min(1.2, 1.9 * visible + infrared if actor_optics(observer, sky)[1] else visible)

    def _vision_reach(self, observer, position):
        base = self.ai.sight_reach(observer) if self.ai.sight_reach else SIGHT_RANGE
        light = self._light_at(observer, position)
        factor = min(1.15, max(0.35, 0.30 + 0.70 * light))
        if actor_optics(observer, self.sky)[1]:
            factor = max(factor, 0.68)
        brain = self.ai.brains.get(observer.id)
        if brain is not None and brain.memory.exposed and self.time - brain.memory.seen_at < 0.75:
            factor = max(factor, 1.0)
        return max(2.5, base * factor)

    def _light_source(self, observer, player):
        sky = self.sky
        lamp = actor_optics(player, sky)[0]
        if lamp == "white" and sky.daylight < 0.65:
            return "white", 24.0
        if lamp == "infrared" and sky.infrared > 0.35 and actor_optics(observer, sky)[1]:
            return "infrared", 22.0
        return None

    def toggle_optics(self, action):
        player = self.player
        if player.hp <= 0:
            return
        if action in {"night_vision", "ir_laser"} and not self.inventory.has_night_gear:
            self.message = "야간 장비 세트를 휴대해야 합니다"
            return
        if action == "night_vision":
            player.night_vision = not player.night_vision
        elif action == "ir_laser":
            player.ir_laser = not player.ir_laser
        elif action == "lamp":
            modes = OPTICS_MODES if self.inventory.has_night_gear else OPTICS_MODES[:2]
            player.lamp = modes[(OPTICS_MODES.index(player.lamp) + 1) % len(modes)]

    def throw_selected(self, target):
        player = self.player
        if player.hp <= 0:
            return False
        key = self.inventory.active_throwable
        if key is None:
            self.message = "휴대한 투척물이 없습니다 · 가방을 확인하세요"
            return False
        self.throwables.launch(key.removeprefix("throwable:"), source=player.id, floor=player.position.floor,
                               origin=player.xy, target=target, time=self.time, team=player.team)
        self.inventory.consume_throwable(key)
        return True

    def _trace_throw(self, floor, start, end):
        wall = self.world.geometry.raycast(start, end, category="movement")
        truck = self.transports.raycast(start, end) if floor == 0 else None
        return min((hit[0] for hit in (wall, truck) if hit is not None), default=None)

    def _activate_smoke(self, activation):
        effect = activation.spec.effect
        expires_at = activation.time + effect.duration
        if expires_at <= self.time:
            return
        self.throwables.smoke.append(SmokeCloud(activation.floor, activation.position, effect.radius, expires_at))
        for brain in self.ai.brains.values():
            if brain.memory.visible:
                brain.sense_at = self.time

    def _activate_flash(self, activation):
        effect = activation.spec.effect
        expires_at = activation.time + effect.duration
        if expires_at <= self.time:
            return
        for actor in (self.player, *self.guards):
            if (actor.hp <= 0 or actor.position.floor != activation.floor
                    or math.dist(actor.xy, activation.position) > effect.radius
                    or not self.world.geometry.sight_clear(actor.xy, activation.position, floor=activation.floor)
                    or (activation.floor == 0 and self.transports.raycast(actor.xy, activation.position) is not None)):
                continue
            actor.blinded_until = max(actor.blinded_until, expires_at)
            brain = self.ai.brains.get(actor.id)
            if brain:
                brain.memory.visible, brain.memory.exposed = False, False
                brain.sense_at = self.time

    def _activate_frag(self, activation):
        self.events.emit_at("explosion_audio", self.time, activation.source, activation.position,
                            {"floor": activation.floor, "team": activation.team})
        self.combat.blast(self.world, activation.position, activation.floor, activation.spec.effect.radius,
                          (self.player, *self.guards), self.time, activation.source)
        if activation.floor == 0:
            self.transports.blast_vehicles(activation.position, activation.spec.effect.radius)

    def _update_throwables(self):
        if self.throwable_bursts:
            self.throwable_bursts[:] = [burst for burst in self.throwable_bursts
                                        if self.time - burst.time < BURST_SECONDS]
        if not self.throwables.flights and not self.throwables.smoke:
            return
        for activation in self.throwables.update(self.time, self._trace_throw):
            effect = activation.spec.effect
            self._throwable_effects[effect.kind](activation)
            if effect.kind != "smoke" and self.time - activation.time < BURST_SECONDS:
                self.throwable_bursts.append(activation)
            if effect.noise_radius:
                self.events.emit_at("noise", self.time, activation.source, activation.position,
                                    {"team": activation.team, "floor": activation.floor, "radius": effect.noise_radius,
                                     "strength": min(1.0, effect.noise_radius / 20), "reason": effect.kind})

    def step(self, direction=(0, 0), aim=None, firing=False, sprint=False, *, aiming=False,
             trigger_pressed=False, walking=False, aim_offset=None,
             interact_held=False, interact_alternate=False, context_action=None):
        if self.campaign_complete:
            return
        if self.respawn_target is not None:
            self.update_facility_interaction(False)
            current = self.campaign.simulation.state.world_time
            self.campaign.simulation.advance_to(min(self.respawn_target, current + 60))
            self.time = float(self.campaign.simulation.state.world_time)
            self._expire_alarms()
            self._update_throwables()
            if self.events.pending:
                self._dispatch()
            if self.time >= self.respawn_target:
                site = self.respawn_sites.get(self.respawn_site_id)
                self.respawn_target = None
                self.respawn_site_id = None
                self.player.position = Position(*(site["position"] if site else self.world.safehouse))
                self.player.hp, self.player.armor = 100, 0
                self.player.armor_max = 40
                self.player.armor_equipment.clear()
                self.player.lamp, self.player.night_vision, self.player.ir_laser = "off", False, False
                if self.player_issue:
                    weapon = issued_weapon(self.player_issue, "respawn", self.specs, self.inventory.parts)
                    self.player.loadout[weapon.spec.id] = weapon
                    self.player.active_weapon = weapon.spec.id
                    self.inventory.stow_reserve(weapon)
                self.roster.materialized = True
                self.ai.reset()
                self._sync_guards(restore=True)
                for actor in self.guard_records:
                    if actor.hp > 0 and actor.weapon is not None:
                        actor.weapon.tick(21600)
                equipment = f"{self.player.weapon.spec.name} 지급 후" if self.player.weapon else "무장 없이"
                self.message = f"{site['name'] if site else '안전가옥'}에 {equipment} 복귀"
            self.feedback.update(FIXED_DT, 0)
            return
        self.time += FIXED_DT
        self._expire_alarms()
        self.world.update_chunks(self.player.xy, self._chunk_velocity)
        vehicle_previous = self.player.xy
        self.transports.advance(FIXED_DT, direction if self.transports.player_vehicle_id else (0, 0))
        if trigger_pressed and self.player.weapon is not None and self.player.weapon.reloading:
            self.cancel_reload()
        if aim_offset is not None and self.player.hp > 0:
            self.player.facing = math.atan2(aim_offset[1], aim_offset[0])
        elif aim is not None and self.player.hp > 0:
            self.player.facing = math.atan2(aim[1] - self.player.position.y, aim[0] - self.player.position.x)
        for actor in [self.player, *self.guards]:
            if actor.hp > 0 and actor.weapon is not None:
                self._signals(actor, actor.weapon.tick(FIXED_DT))
                if actor is self.player and not actor.weapon.reloading and actor.weapon.stage == 0:
                    self.inventory.stow_reserve(actor.weapon)
                elif (actor is not self.player and actor.weapon.reserve and
                      not actor.weapon.reloading and actor.weapon.stage == 0):
                    key = f"ammo:{actor.weapon.spec.ammo_type}"
                    actor.inventory[key] = actor.inventory.get(key, 0) + actor.weapon.reserve
                    actor.weapon.reserve = 0
        previous = vehicle_previous
        player_motion = 1.0
        self._chunk_velocity = (0.0, 0.0)
        if self.player.hp > 0:
            speed = 1.5 if walking else 5 if sprint else 3
            speed *= self.inventory.movement_multiplier
            if self.player.weapon is not None and self.player.weapon.reloading:
                speed *= self.player.weapon.spec.reload_move_multiplier
            if self.transports.player_vehicle_id is None:
                move_actor(self.player, direction, self.world, FIXED_DT, speed=speed,
                           vehicle_blocked=self.transports.blocks_movement)
            self._chunk_velocity = ((self.player.xy[0] - previous[0]) / FIXED_DT,
                                    (self.player.xy[1] - previous[1]) / FIXED_DT)
            moved = math.dist(previous, self.player.xy)
            if moved > 0.001:
                player_motion = 0.72 if walking else 1.25 if sprint else 1.0
            if (self.transports.player_vehicle_id is None and moved > 0.001
                    and self.time >= self.footstep_at):
                self.events.emit("footstep", self.time, self.player)
                if not walking:
                    self.events.emit("noise", self.time, self.player, radius=12 if sprint else 5,
                                     strength=0.45 if sprint else 0.25, reason="footstep")
                self.footstep_at = self.time + (0.35 if sprint else 0.65 if walking else 0.5)
            if self.player.weapon is not None:
                self.player.weapon.update_accuracy(
                    FIXED_DT, aiming=aiming, movement_speed_mps=moved / FIXED_DT,
                    sprinting=sprint and not walking)
        self._update_throwables()
        self.update_facility_interaction(interact_held and direction == (0, 0) and not firing
                                         and self.transports.player_vehicle_id is None,
                                         alternate=interact_alternate, selected=context_action)
        self._dispatch()
        self._player_exposure = None
        intents = self.ai.update(self.guards, self.player, self.time, player_motion=player_motion)
        active_guards = [actor for actor in self.guards if actor.hp > 0]
        # 이동 방향과 무관하게 처리 순서가 특정 병사에게 계속 유리하지 않도록 번갈아 적용한다.
        if int(round(self.time / FIXED_DT)) % 2:
            active_guards.reverse()
        for actor in active_guards:
            intent = intents.get(actor.id)
            if intent is not None:
                brain = self.ai.brains[actor.id]
                if intent.throwable_kind and actor.inventory.get(f"throwable:{intent.throwable_kind}", 0):
                    key = f"throwable:{intent.throwable_kind}"
                    self.throwables.launch(intent.throwable_kind, source=actor.id,
                                           floor=actor.position.floor, origin=actor.xy,
                                           target=intent.throwable_target, time=self.time, team=actor.team)
                    actor.inventory[key] -= 1
                    if actor.inventory[key] == 0:
                        del actor.inventory[key]
                    self.events.emit("enemy_throw", self.time, actor, throwable=intent.throwable_kind,
                                     target=intent.throwable_target)
                if intent.open_door and brain.motion.path:
                    door = self.world.open_for_ai(actor, brain.motion.path[0])
                    if door:
                        self.events.emit("door_opened", self.time, actor, door=door.id)
                        self.events.emit("noise", self.time, actor, radius=4, strength=0.25, reason="door")
                speed = actor.speed * intent.move_multiplier * (actor.weapon.spec.reload_move_multiplier
                                       if actor.weapon and actor.weapon.reloading else 1)
                guard_previous = actor.xy
                blocker = move_actor(actor, intent.direction, self.world, intent.step_dt, speed=speed,
                                     neighbors=self.ai.crowd.neighbors.get(actor.id, ()), allow_slide=not intent.move_straight,
                                     vehicle_blocked=self.transports.blocks_movement)
                if (actor.xy != guard_previous and actor.position.floor == self.player.position.floor
                        and math.dist(actor.xy, self.player.xy) < 9
                        and self.time >= self.guard_footstep_at.get(actor.id, 0)):
                    self.events.emit("footstep", self.time, actor)
                    self.guard_footstep_at[actor.id] = self.time + 0.55
                if actor.weapon is not None:
                    movement_speed = math.dist(guard_previous, actor.xy) / max(FIXED_DT, intent.step_dt)
                    actor.weapon.update_accuracy(FIXED_DT, movement_speed_mps=movement_speed)
                blocker = blocker or self.ai.crowd.blockers.get(actor.id)
                self.ai.motion.record_step(brain, blocker, self.time)
                if intent.reload:
                    self.reload(actor)
        self.combat.prepare([self.player, *self.guards], FIXED_DT)
        weapon = self.player.weapon
        if (firing and self.transports.player_vehicle_id is None and weapon is not None
                and (weapon.automatic or trigger_pressed)):
            self.combat.fire(self.player, self.world, self.time)
        for actor in self.guards:
            intent = intents.get(actor.id)
            if actor.hp <= 0 or self.player.hp <= 0 or intent is None or self.time < actor.blinded_until:
                continue
            if intent.retreat_fire:
                if (self.combat.clear_fire_line(actor, self.player, self.world)
                        and self.combat.fire(actor, self.world, self.time)):
                    combat = self.ai.brains[actor.id].combat
                    if self.time - combat.incoming_at < 1:
                        self.ai.combat.record_shot(actor, self.time, return_fire=True)
                    else:
                        combat.fire_at = self.time + 0.7 * (1 + combat.suppression * 2)
            elif intent.suppress_fire:
                if self.combat.fire(actor, self.world, self.time):
                    self.ai.combat.record_shot(actor, self.time, return_fire=intent.return_fire)
            elif intent.fire:
                brain = self.ai.brains[actor.id]
                if (self.ai.near_count >= 64 and self.time < brain.combat.blocked_check_at
                        and brain.combat.blocked_check_revision == self.world.revision):
                    continue
                if self.combat.clear_fire_line(actor, self.player, self.world):
                    brain.combat.blocked_check_at = 0.0
                    if self.combat.fire(actor, self.world, self.time):
                        self.ai.combat.record_shot(actor, self.time)
                else:
                    if self.ai.near_count >= 64:
                        brain.combat.blocked_check_at = self.time + 0.08 + (crc32(actor.id.encode()) % 7) * 0.01
                        brain.combat.blocked_check_revision = self.world.revision
                    self.ai.combat.record_blocked_shot(
                        actor, self.player.xy, self.time,
                        lambda point: self.combat.clear_fire_line(actor, self.player, self.world, origin=point),
                    )
        self._dispatch()
        self.ai.finish_radios(self.guards, self.time)
        if self.transports.try_resume(self.time) and self.player.hp > 0:
            self.message = "생존 호위가 운전석에 복귀 · 수송 재출발"
        self.feedback.update(FIXED_DT, self.danger if self.player.hp > 0 else 0)
        self.campaign.advance_to(self.time)
        self._sync_guards()
        observe_visible(self)

    def use_door(self, door_id=None):
        if self.player.hp <= 0:
            return
        collider = self.world.toggle_door(self.player.xy, door_id)
        if collider is None:
            self.message = "문 가까이에서 상호작용"
            return
        if collider.active and any(collider.rect.expanded(actor.radius).segment_entry(actor.xy, actor.xy) is not None
                                   for actor in [self.player, *self.guards] if actor.hp > 0):
            collider.active = False
            self.message = "몸체가 문을 막고 있음"
        else:
            self.message = "문 닫힘" if collider.active else "문 열림"
            self.events.emit("door_changed", self.time, self.player, door=collider.id, closed=collider.active)
            self.events.emit("noise", self.time, self.player, radius=4, strength=0.25, reason="door")

    def restock_range(self):
        if not self.equipment_range:
            return
        point = self.world.crate
        guns = next((loadout for location, loadout in self.dropped if location == point), None)
        if guns is None:
            guns = {}
            if self.player.loadout.keys() != self.specs.keys():
                self.dropped.append((point, guns))
        for key, spec in self.specs.items():
            if key not in self.player.loadout and key not in guns:
                guns[key] = WeaponState.ready(spec)

        inventory = self.inventory
        items = next((pile for location, pile in inventory.ground if location == point), None)
        if items is None:
            items = {}
            inventory.ground.append((point, items))
        stock = {**dict.fromkeys(inventory.parts, 1),
                 **{f"ammo:{key}": row[2] for key, row in AMMUNITION.items()},
                 **{f"throwable:{key}": 2 for key in inventory.throwable_specs},
                 MULTITOOL: 1, C4: 3}
        for key, count in stock.items():
            items[key] = max(items.get(key, 0), count)
        self.message = "입구 보급함 재고 보충"

    def take_supplies(self):
        if self.player.hp <= 0:
            return
        if self.inventory.nearby(self.dropped) is not None:
            self.message = "가방에서 바닥 무기를 선택하세요"
            return
        if self.equipment_range:
            self.message = "입구 보급함 가까이에서 가방을 여세요"
            return
        facility = nearby_facility(self.world, self.player.xy)
        if facility is not None:
            self.message = use_facility(self, facility)
            return
        watch = nearby_watch_post(self.world, self.player.xy)
        if watch is not None:
            self.message = disable_watch_post(self, watch)
            return
        if self.world.facilities:
            self.message = "시설 단말·보급 상자 가까이에서 상호작용"
            return
        if not self.player.loadout and self.kit_available and math.dist(self.player.xy, self.world.safehouse) < 2:
            self.player.loadout = {"ar_a": WeaponState.ready(self.specs["ar_a"])}
            self.player.active_weapon, self.kit_available = "ar_a", False
            self.inventory.stow_reserve(self.player.weapon)
            self.message = "장면에 배치된 훈련용 예비 키트 확보"
        elif math.dist(self.player.xy, self.world.crate) <= PICKUP_REACH:
            self.message = f"실제 창고에서 보급품 {self.campaign.take_supplies()}개 확보"
        else:
            self.message = "보급 상자·무기 가까이에서 상호작용"

    def use_facility_alternate(self):
        if self.player.hp <= 0:
            return
        facility = nearby_facility(self.world, self.player.xy)
        kind = facility["kind"] if facility else None
        if kind == "safehouse":
            self.message = exchange_safehouse_weapon(self, facility)
        elif kind in {"warehouse", "hq"}:
            self.message = use_facility(self, facility, sabotage=True)
        else:
            self.message = "안전가옥·물류창고·HQ 단말 가까이에서 보조 동작"

    @property
    def respawn_pages(self):
        return max(1, math.ceil(len(self.respawn_sites) / RESPAWN_PAGE_SIZE))

    def change_respawn_page(self, delta):
        self.respawn_page = max(0, min(self.respawn_pages - 1, self.respawn_page + delta))

    def choose_respawn_slot(self, key):
        sites = tuple(self.respawn_sites)
        index = self.respawn_page * RESPAWN_PAGE_SIZE + key
        if 0 <= index < len(sites):
            self.select_respawn_site(sites[index])

    def select_respawn_site(self, site_id):
        if not self.respawn_selecting or site_id not in self.respawn_sites:
            return False
        self.respawn_selected_id = site_id
        self.respawn_page = tuple(self.respawn_sites).index(site_id) // RESPAWN_PAGE_SIZE
        return True

    def cancel_respawn_selection(self):
        self.respawn_selecting = False
        self.respawn_selected_id = None

    def confirm_respawn(self):
        if (not self.respawn_selecting or self.respawn_selected_id is None
                or self.player.hp > 0 or self.respawn_target is not None):
            return False
        self._begin_respawn(self.respawn_selected_id)
        return True

    def request_respawn(self, slot=None):
        if self.player.hp > 0 or self.respawn_target is not None:
            return
        if slot is None and self.respawn_sites:
            self.respawn_page = 0
            self.respawn_selecting = True
            self.respawn_selected_id = None
            return
        sites = tuple(self.respawn_sites)
        if slot is not None and not 0 <= slot < len(sites):
            return
        self._begin_respawn(sites[slot or 0] if sites else None)

    def _begin_respawn(self, site_id):
        self.respawn_selecting = False
        self.respawn_selected_id = None
        self.respawn_site_id = site_id
        self._drop_equipment()
        self.combat.traces.clear()
        self.roster.materialized = False
        self._sync_guards()
        self.respawn_target = self.campaign.simulation.state.world_time + 21600
        self.message = "안전가옥으로 복귀 중 — 실제 군수 세계 시간 6시간 진행"
