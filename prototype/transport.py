"""실제 군수 차량의 좌석, 하차 전투, 교대 운전을 현장에 연결한다."""

from dataclasses import dataclass, field
import math

from campaign.models import Position

from .actors import Actor
from .ai import Brain
from .bridge import VISIBLE_PHASES, ConvoyView
from .geometry import Rect
from .inventory import PICKUP_REACH
from .vehicle_specs import vehicle_rules


QUIET_SECONDS = 10.0
TRUCK_SIZE = tuple(vehicle_rules()["size"])


def _hull_distance(body, point):
    x, y = point
    dx, dy = max(body.x - x, x - body.right), max(body.y - y, y - body.bottom)
    return max(dx, dy) if max(dx, dy) <= 0 else math.hypot(max(0, dx), max(0, dy))


@dataclass
class VehiclePose:
    x: float
    y: float
    heading: float
    speed: float = 0.0
    engine_hp: float = 0.0
    hull_hp: float = 0.0


@dataclass
class Wreck:
    id: str
    x: float
    y: float
    heading: float
    profile: str = "truck"

    @property
    def size(self):
        return vehicle_rules(self.profile)["size"]

    @property
    def bounds(self):
        c, s = abs(math.cos(self.heading)), abs(math.sin(self.heading))
        width = self.size[0] * c + self.size[1] * s
        height = self.size[0] * s + self.size[1] * c
        return Rect(self.x - width / 2, self.y - height / 2, width, height)

    def raycast(self, start, end):
        c, s = math.cos(self.heading), math.sin(self.heading)
        local = lambda point: ((point[0] - self.x) * c + (point[1] - self.y) * s,
                               -(point[0] - self.x) * s + (point[1] - self.y) * c)
        return Rect(*vehicle_rules(self.profile)["body"]).segment_entry(local(start), local(end))

    def hull_distance(self, point):
        c, s = math.cos(self.heading), math.sin(self.heading)
        dx, dy = point[0] - self.x, point[1] - self.y
        x, y = dx * c + dy * s, -dx * s + dy * c
        return _hull_distance(Rect(*vehicle_rules(self.profile)["body"]), (x, y))


@dataclass
class Truck:
    id: str
    convoy: ConvoyView
    x: float
    y: float
    crew: list[Actor]
    stopped: bool
    direction: float | None = None
    player_driven: bool = False
    profile: str = "truck"

    @property
    def spec(self):
        return vehicle_rules(self.profile)

    @property
    def size(self):
        return self.spec["size"]

    @property
    def heading(self):
        return self.convoy.heading if self.direction is None else self.direction

    @property
    def bounds(self):
        c, s = abs(math.cos(self.heading)), abs(math.sin(self.heading))
        width = self.size[0] * c + self.size[1] * s
        height = self.size[0] * s + self.size[1] * c
        return Rect(self.x - width / 2, self.y - height / 2, width, height)

    def world_point(self, x, y):
        c, s = math.cos(self.heading), math.sin(self.heading)
        return self.x + x * c - y * s, self.y + x * s + y * c

    def local_point(self, point):
        dx, dy = point[0] - self.x, point[1] - self.y
        c, s = math.cos(self.heading), math.sin(self.heading)
        return dx * c + dy * s, -dx * s + dy * c

    def hull_distance(self, point):
        x, y = self.local_point(point)
        return _hull_distance(Rect(*self.spec["body"]), (x, y))

    def raycast(self, start, end):
        a, b = self.local_point(start), self.local_point(end)
        body, windshield = Rect(*self.spec["body"]), Rect(*self.spec["windshield"])
        hull = body.segment_entry(a, b)
        if hull is None:
            return None
        glass = windshield.segment_entry(a, b)
        if (self.stopped or self.player_driven or not self.crew or a[0] < body.right or glass is None
                or a[0] + (b[0] - a[0]) * hull < windshield.x):
            return hull, None
        # 전면 유리를 두 좌석으로 나누고, 차체를 먼저 맞은 탄은 여기서 막는다.
        y = a[1] + (b[1] - a[1]) * glass
        seat = 0 if y < 0 else 1
        occupant = self.crew[seat] if seat < len(self.crew) else None
        return hull, occupant if occupant and occupant.hp > 0 else None


@dataclass
class Trip:
    seats: dict[str, list[Actor]]
    exits: dict[str, tuple[float, float]] = field(default_factory=dict)
    stopped_at: float | None = None


class TransportCrew:
    def __init__(self, world, bridge, roster, ai, weapon, events):
        self.world, self.bridge, self.roster = world, bridge, roster
        self.ai, self.weapon, self.events = ai, weapon, events
        self.trips = {}
        self.trucks = []
        self.display_trucks = []
        self.stationary_trucks = []
        self.dismounted = []
        self.poses = {}
        self.wrecks = {}
        self.player_vehicle_id = None
        self.player = None
        self.arrival_goals = {site["campaign_id"]: tuple(site["terminal"])
                              for site in world.facilities if site.get("campaign_id")}

    @staticmethod
    def assign(vehicle_ids, crew):
        return {key: list(crew[index::len(vehicle_ids)]) for index, key in enumerate(vehicle_ids)}

    def _exit_points(self, truck, occupied):
        for dx, dy in truck.spec["exit_positions"]:
            point = truck.world_point(dx, dy)
            if (self.world.navigation.walkable(point)
                    and all(math.dist(point, other) >= 0.7 for other in occupied)):
                yield point

    def _dismount(self, trip, trucks, seconds, *, stagger=False):
        if trip.stopped_at is None:
            trip.stopped_at = seconds
        occupied = [actor.xy for actor in self.roster.sync() if actor.hp > 0]
        occupied.extend(actor.xy for truck in trucks for actor in truck.crew
                        if actor.hp > 0 and actor.id in trip.exits)
        for truck in trucks:
            for index, actor in enumerate(truck.crew):
                if actor.hp <= 0 or actor.id in trip.exits:
                    continue
                if stagger and seconds - trip.stopped_at < index * 0.25:
                    continue
                point = next(self._exit_points(truck, occupied), None)
                if point is None:
                    continue
                occupied.append(point)
                trip.exits[actor.id] = point
                actor.position = Position(*point)
                actor.facing = truck.heading
                actor.boarding_goal = None
                actor.transport_boarding = False
                actor.state = "alert"
                self.ai.brains[actor.id] = Brain([point])

    def sync(self, seconds):
        self.trucks, self.display_trucks, self.stationary_trucks, self.dismounted = [], [], [], []
        if not self.world.campaign_map or not self.roster.materialized:
            return
        state = self.bridge.simulation.state
        bounds = self.world.bounds.expanded(12)
        local_bounds = self.world.chunks.loaded_bounds if self.world.chunks else bounds
        local_operations = {state.vehicles[key].operation_id for key in self.poses if key in state.vehicles}
        for view in self.bridge.convoys(seconds, bounds=local_bounds, include_ids=local_operations):
            operation = state.operations[view.id]
            ids = [key for key in operation.vehicle_ids if state.vehicles[key].status != "destroyed"]
            if not ids:
                continue
            securing = operation.kind == "recapture" and operation.phase == "working"
            arriving_troops = operation.kind in {"motor_qrf", "redeployment"} and operation.phase == "unloading"
            stopped = securing or arriving_troops or operation.waiting_reason in {"driver_down", "no_driver", "engine_disabled", "hijacked"}
            moving = view.phase in {"outbound", "returning"} and not stopped
            trucks = [Truck(ids[0], view, view.x, view.y, [], stopped,
                            profile=state.vehicles[ids[0]].profile)]
            distance = 0.0
            for previous, key in zip(ids, ids[1:]):
                distance += ((vehicle_rules(state.vehicles[previous].profile)["size"][0]
                              + vehicle_rules(state.vehicles[key].profile)["size"][0]) / 2
                             + vehicle_rules(state.vehicles[key].profile)["convoy_gap"])
                x, y, heading = self.bridge.following_pose(view, distance)
                trucks.append(Truck(key, view, x, y, [], stopped, heading,
                                    profile=state.vehicles[key].profile))
            for truck in trucks:
                pose = self.poses.get(truck.id)
                if pose is None:
                    rules = truck.spec
                    pose = self.poses[truck.id] = VehiclePose(
                        truck.x, truck.y, truck.heading,
                        state.vehicles[truck.id].speed_mps if moving else 0.0,
                        rules["engine_hp"], rules["hull_hp"])
                truck.x, truck.y, truck.direction = pose.x, pose.y, pose.heading
                if truck.id == self.player_vehicle_id:
                    truck.stopped = False
                    truck.player_driven = True
            self.display_trucks.extend(trucks)
            # 활성 청크와 겹치는 대열만 현장에서 상호작용한다.
            if not any(bounds.overlaps(truck.bounds) and self.world.detail_overlaps(truck.bounds)
                       for truck in trucks):
                continue
            trip = self.trips.get(view.id)
            if trip is None:
                crew = self.roster.transport_members(operation, self.weapon)
                for actor in crew:
                    self.ai.brains.setdefault(actor.id, Brain([]))
                trip = self.trips[view.id] = Trip(self.assign(ids, crew))

            if moving and trip.exits:
                trip.exits.clear()
                trip.stopped_at = None
                for actor in (actor for crew in trip.seats.values() for actor in crew):
                    actor.boarding_goal, actor.transport_boarding = None, False
            for truck in trucks:
                if moving or stopped:
                    truck.crew = trip.seats.get(truck.id, [])
                if moving and truck.id != self.player_vehicle_id:
                    for seat, actor in enumerate(truck.crew):
                        if seat < 2 and actor.hp > 0:
                            actor.position = Position(*truck.world_point(
                                *truck.spec["driver_seat" if seat == 0 else "passenger_seat"]))
                            actor.facing = truck.heading
                    for actor in truck.crew:
                        actor.last_node = ""
            self.trucks.extend(trucks)
            if not moving or operation.waiting_reason:
                self.stationary_trucks.extend(trucks)
            if stopped:
                if any(actor.hp > 0 and actor.id not in trip.exits for truck in trucks for actor in truck.crew):
                    seated = {actor.id for truck in trucks for actor in truck.crew if actor.id not in trip.exits}
                    self._dismount(trip, trucks, seconds, stagger=arriving_troops)
                    if arriving_troops and operation.kind == "redeployment":
                        goal = self.arrival_goals.get(operation.destination_id)
                        if goal is not None:
                            for truck in trucks:
                                for actor in truck.crew:
                                    if actor.id in seated and actor.id in trip.exits:
                                        brain = self.ai.brains[actor.id]
                                        brain.patrol, brain.waypoint = [goal], 0
                                        brain.resupply_at = seconds + 20
                self.dismounted.extend(actor for truck in trucks for actor in truck.crew
                                       if actor.hp > 0 and actor.id in trip.exits)
        for key in tuple(self.trips):
            operation = state.operations[key]
            if operation.phase not in VISIBLE_PHASES:
                if operation.kind in {"motor_qrf", "redeployment"} and operation.phase == "completed":
                    for crew in self.trips[key].seats.values():
                        for actor in crew:
                            if actor.id in self.trips[key].exits:
                                actor.last_node = operation.destination_node
                del self.trips[key]
        dismounted_ids = {actor.id for actor in self.dismounted}
        for trip in self.trips.values():
            for actor in (actor for crew in trip.seats.values() for actor in crew):
                if actor.hp > 0 and actor.id in trip.exits and actor.id not in dismounted_ids:
                    self.dismounted.append(actor)
                    dismounted_ids.add(actor.id)
        for key, trip in self.trips.items():
            operation = state.operations[key]
            if operation.kind in {"motor_qrf", "redeployment"} and operation.phase == "unloading":
                self.roster.in_transit.update(trip.exits)
        visible = {truck.id for truck in self.trucks}
        for vehicle_id in tuple(self.poses):
            if vehicle_id not in visible and vehicle_id != self.player_vehicle_id:
                del self.poses[vehicle_id]

    def _advance_pose(self, truck, throttle, steer, dt):
        pose = self.poses[truck.id]
        rules = truck.spec
        limit = self.bridge.simulation.state.vehicles[truck.id].speed_mps
        acceleration = rules["acceleration"] if throttle >= 0 else rules["braking"]
        target_speed = max(-limit * 0.35, min(limit, throttle * limit))
        pose.speed += max(-acceleration * dt, min(acceleration * dt, target_speed - pose.speed))
        if abs(pose.speed) < 0.05:
            pose.speed = 0.0
        pose.heading += steer * rules["turn_rate"] * dt * min(1.0, abs(pose.speed) / 2)
        target = (pose.x + math.cos(pose.heading) * pose.speed * dt,
                  pose.y + math.sin(pose.heading) * pose.speed * dt)
        if (self.world.bounds.segment_entry(target, target) is None
                or self.world.geometry.raycast((pose.x, pose.y), target,
                                               padding=rules["collision_padding"], category="movement") is not None):
            pose.speed = 0.0
            self.disable_engine(truck)
            return
        pose.x, pose.y = target
        truck.x, truck.y, truck.direction = pose.x, pose.y, pose.heading

    def advance(self, dt, direction=(0, 0)):
        state = self.bridge.simulation.state
        for truck in self.trucks:
            pose = self.poses.get(truck.id)
            if pose is None:
                continue
            if truck.id == self.player_vehicle_id:
                self._advance_pose(truck, -direction[1], direction[0], dt)
                if self.player is not None:
                    self.player.position = Position(*truck.world_point(*truck.spec["driver_seat"]))
                    self.player.facing = truck.heading
                continue
            if truck.stopped or pose.engine_hp <= 0:
                pose.speed = 0.0
                continue
            operation = state.operations[truck.convoy.id]
            if operation.phase not in {"outbound", "returning"} or len(operation.route) < 2:
                pose.speed = 0.0
                continue
            index = min(operation.edge_index + 1, len(operation.route) - 1)
            point = state.nodes[operation.route[index]].position
            if math.dist((pose.x, pose.y), (point.x, point.y)) < 2 and index + 1 < len(operation.route):
                point = state.nodes[operation.route[index + 1]].position
            delta = (math.atan2(point.y - pose.y, point.x - pose.x) - pose.heading + math.pi) % (2 * math.pi) - math.pi
            steer = max(-1.0, min(1.0, delta / max(0.1, truck.spec["turn_rate"] * dt)))
            self._advance_pose(truck, 1.0, steer, dt)

    def disable_engine(self, truck):
        pose = self.poses.get(truck.id)
        if pose is None:
            return
        pose.engine_hp = 0.0
        pose.speed = 0.0
        operation = self.bridge.simulation.state.operations[truck.convoy.id]
        if operation.phase in {"outbound", "returning"} and operation.waiting_reason != "engine_disabled":
            self.bridge.simulation.apply_action({"type": "stop_transport", "vehicle_id": truck.id,
                                                 "reason": "engine_disabled"})
        truck.stopped = True

    def damage_vehicle(self, truck, damage, point):
        pose = self.poses.get(truck.id)
        if pose is None or truck.id in self.wrecks:
            return
        local_x, _ = truck.local_point(point)
        pose.hull_hp -= damage
        if local_x >= truck.spec["engine_start_x"]:
            pose.engine_hp -= damage
        if pose.hull_hp <= 0:
            self.destroy_vehicle(truck)
        elif pose.engine_hp <= 0:
            self.disable_engine(truck)

    def destroy_vehicle(self, truck):
        pose = self.poses.pop(truck.id, None)
        if pose is None or truck.id in self.wrecks:
            return
        trip = self.trips.get(truck.convoy.id)
        if trip is not None:
            self._dismount(trip, [truck], self.bridge.simulation.state.world_time)
        self.wrecks[truck.id] = Wreck(truck.id, pose.x, pose.y, pose.heading, truck.profile)
        if self.player_vehicle_id == truck.id:
            self.exit_player(force=True)
        self.bridge.simulation.apply_action({"type": "destroy_vehicle", "vehicle_id": truck.id})
        self.events.emit_at("explosion_audio", self.bridge.simulation.state.world_time, truck.id,
                            (pose.x, pose.y), {"floor": 0, "team": "player"})

    def blast_vehicles(self, point, radius):
        for truck in tuple(self.trucks):
            distance = math.dist(point, (truck.x, truck.y))
            if distance <= radius + truck.size[0] / 2:
                damage = truck.spec["hull_hp"] * max(0.25, 1 - distance / (radius + 1))
                self.damage_vehicle(truck, damage, point)

    def board_player(self, truck_id):
        truck = next((item for item in self.trucks if item.id == truck_id), None)
        if (truck is None or not truck.stopped or self.player_vehicle_id is not None
                or self.player is None or self.player.position.floor != 0
                or math.dist(self.player.xy, (truck.x, truck.y)) > 4
                or self.poses[truck.id].engine_hp <= 0):
            return False
        trip = self.trips.get(truck.convoy.id)
        if trip is None or any(actor.hp > 0 and actor.id not in trip.exits for actor in truck.crew[:2]):
            return False
        operation = self.bridge.simulation.state.operations[truck.convoy.id]
        if operation.phase not in {"outbound", "returning"}:
            return False
        self.bridge.simulation.apply_action({"type": "stop_transport", "vehicle_id": truck.id,
                                             "reason": "hijacked"})
        self._dismount(trip, [truck], self.bridge.simulation.state.world_time)
        self.player_vehicle_id = truck.id
        self.player.position = Position(*truck.world_point(*truck.spec["driver_seat"]))
        return True

    def exit_player(self, *, force=False):
        truck = next((item for item in self.trucks if item.id == self.player_vehicle_id), None)
        if truck is None or self.player is None:
            self.player_vehicle_id = None
            return False
        pose = self.poses.get(truck.id)
        if not force and pose is not None and abs(pose.speed) > 0.5:
            return False
        point = next(self._exit_points(truck, [actor.xy for actor in self.roster.sync() if actor.hp > 0]), None)
        if point is None and force:
            point = truck.world_point(0, -3)
        if point is None:
            return False
        self.player.position = Position(*point)
        self.player_vehicle_id = None
        if pose is not None:
            pose.speed = 0.0
        return True

    def blocks_movement(self, actor, start, end):
        if actor.position.floor != 0:
            return False
        for truck in (*self.stationary_trucks, *self.wrecks.values()):
            if math.dist((truck.x, truck.y), end) > truck.size[0] / 2 + actor.radius:
                continue
            distance = truck.hull_distance(end)
            # 정차 시 이미 겹친 개체가 차체 밖으로 빠져나올 수 있다.
            if distance < actor.radius - 1e-8 and distance < truck.hull_distance(start) - 1e-8:
                return True
        return False

    def driver_shot(self, actor, vehicle_id):
        return next((truck for truck in self.trucks if truck.id == vehicle_id and not truck.stopped
                     and truck.crew and truck.crew[0] is actor), None)

    def react_to_stop(self, truck, seconds, incoming):
        for actor in self.dismounted:
            if actor.id in self.trips[truck.convoy.id].exits:
                self.events.emit("pressure", seconds, actor, strength=0.55, caliber=18,
                                 incoming=incoming, hit=False, close=True)

    def try_resume(self, seconds):
        resumed = False
        for key, trip in self.trips.items():
            if not trip.exits or self.bridge.simulation.state.operations[key].waiting_reason != "driver_down":
                continue
            trucks = [truck for truck in self.trucks if truck.convoy.id == key and truck.stopped]
            if not trucks:
                continue
            crew = [actor for truck in trucks for actor in truck.crew if actor.hp > 0]
            quiet = seconds - trip.stopped_at >= QUIET_SECONDS
            # 장기 경계 상태에서도 최근 교전이 끝났으면 차량으로 복귀할 수 있다.
            for actor in crew:
                brain = self.ai.brains[actor.id]
                memory = brain.memory
                quiet &= (not memory.visible and seconds - max(memory.seen_at, memory.sound_heard_at,
                                                                brain.combat.incoming_at, brain.combat.fired_at) >= QUIET_SECONDS)
            can_board = quiet and len(crew) >= len(trucks) and all(actor.id in trip.exits for actor in crew)
            for actor in crew:
                actor.transport_boarding = can_board
                actor.boarding_goal = trip.exits.get(actor.id) if can_board else None
            if can_board and all(math.dist(actor.xy, actor.boarding_goal) <= 0.75 for actor in crew):
                for actor in crew:
                    actor.boarding_goal = None
                    actor.transport_boarding = False
                trip.seats = self.assign([truck.id for truck in trucks], crew)
                trip.exits.clear()
                trip.stopped_at = None
                self.bridge.resume_transport(key, seconds)
                resumed = True
        return resumed

    def recapture_ready(self, operation, seconds):
        if not self.roster.materialized:
            return True
        trucks = [truck for truck in self.trucks if truck.convoy.id == operation.id]
        if not trucks:
            return True
        trip = self.trips[operation.id]
        crew = [actor for truck in trucks for actor in truck.crew if actor.hp > 0]
        for actor in crew:
            point = trip.exits.get(actor.id)
            brain = self.ai.brains[actor.id]
            if (point is None or math.dist(actor.xy, point) > 6 or brain.memory.visible
                    or seconds - max(brain.memory.seen_at, brain.combat.incoming_at, brain.combat.fired_at) < QUIET_SECONDS):
                return False
        return bool(crew)

    def nearby_cargo(self, actor, operation_id=None):
        if actor.hp <= 0 or actor.position.floor != 0:
            return None
        state = self.bridge.simulation.state
        closest = None
        for truck in self.trucks:
            if operation_id is not None and truck.convoy.id != operation_id:
                continue
            operation = state.operations[truck.convoy.id]
            if not any(operation.cargo.values()) or not (
                    operation.phase in {"unloading", "working", "stranded"}
                    or (operation.phase in {"outbound", "returning"}
                        and operation.waiting_reason in {"driver_down", "route_unavailable", "no_provisions"})):
                continue
            rear = truck.world_point(*truck.spec["cargo_point"])
            distance = math.dist(actor.xy, rear)
            if (distance <= PICKUP_REACH and (closest is None or distance < closest[0])
                    and self.world.geometry.raycast(actor.xy, rear) is None):
                closest = distance, operation
        return closest[1] if closest is not None else None

    def raycast(self, start, end):
        result = None
        for truck in self.trucks:
            if truck.id in self.wrecks:
                continue
            impact = truck.raycast(start, end)
            if impact is not None and (result is None or impact[0] < result[0]):
                result = impact[0], truck, impact[1]
        for wreck in self.wrecks.values():
            hit = wreck.raycast(start, end)
            if hit is not None and (result is None or hit < result[0]):
                result = hit, wreck, None
        return result
