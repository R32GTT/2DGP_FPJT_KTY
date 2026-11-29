"""주변 개체만 ORCA에 전달한다. 월드 좌표는 각 병사의 로컬 좌표로 변환한다."""

from collections import OrderedDict, defaultdict
from heapq import nsmallest
import math

from navground import core

from .geometry import Rect

MAX_ORCA_NEIGHBORS = 8


class CrowdMotion:
    def __init__(self, world):
        self.world = world
        self.previous, self.blockers = {}, {}
        self.neighbors = {}
        self.behavior = core.Behavior.make_type("ORCA")
        self.behavior.kinematics = core.Kinematics.make_type("Omni")
        self.behavior.horizon = 0.8
        self.wall_cells = OrderedDict()
        self.wall_revision = getattr(world, "revision", 0)

    def _walls(self, floor, cx, cy, cell_size, reach):
        revision = getattr(self.world, "revision", 0)
        if self.wall_revision != revision:
            self.wall_cells.clear()
            self.wall_revision = revision
        key = floor, cx, cy
        if key in self.wall_cells:
            self.wall_cells.move_to_end(key)
            return self.wall_cells[key]
        origin_x, origin_y = cx * cell_size, cy * cell_size
        area = Rect(origin_x - reach, origin_y - reach,
                    cell_size + reach * 2, cell_size + reach * 2)
        entries = []
        clearance = self.world.navigation.clearance
        for collider in self.world.geometry.query(area):
            rect = collider.rect
            points = ((rect.x - origin_x, rect.y - origin_y),
                      (rect.right - origin_x, rect.y - origin_y),
                      (rect.right - origin_x, rect.bottom - origin_y),
                      (rect.x - origin_x, rect.bottom - origin_y))
            lines = tuple(core.LineSegment(a, b) for a, b in zip(points, points[1:] + points[:1]))
            entries.append((rect, rect.expanded(clearance), lines))
        self.wall_cells[key] = entries
        if len(self.wall_cells) > 64:
            self.wall_cells.popitem(last=False)
        return entries

    def apply(self, actors, intents, time, brains, controlled=()):
        cell_size, reach, dt = 4.0, 4.0, 1 / 60
        reach_squared = reach * reach
        grid = defaultdict(list)
        living = [actor for actor in actors if actor.hp > 0]
        velocities = {}
        positions = {}
        for actor in living:
            position = actor.xy
            positions[actor.id] = position
            before, stamp = self.previous.get(actor.id, (position, time))
            elapsed = max(time - stamp, dt)
            velocities[actor.id] = ((position[0] - before[0]) / elapsed, (position[1] - before[1]) / elapsed)
            grid[actor.position.floor, math.floor(position[0] / cell_size), math.floor(position[1] / cell_size)].append(actor)
        self.blockers.clear()
        self.neighbors.clear()
        moving = {key for key, intent in intents.items() if any(intent.direction)}
        for actor in living:
            intent = intents.get(actor.id)
            if intent is None or not any(intent.direction):
                continue
            x, y = positions[actor.id]
            cx, cy = math.floor(x / cell_size), math.floor(y / cell_size)
            nearby = [other for i in range(cx - 1, cx + 2) for j in range(cy - 1, cy + 2)
                      for other in grid.get((actor.position.floor, i, j), ())
                      if other is not actor and (positions[other.id][0] - x) ** 2
                      + (positions[other.id][1] - y) ** 2 < reach_squared]
            self.neighbors[actor.id] = nearby
            motion = brains[actor.id].motion
            # 문 통과와 명시적 양보는 통행 조정기가 정한 경로를 그대로 실행한다.
            if (actor.id in controlled or motion.door_wait or motion.door_stack is not None or motion.yield_point is not None
                    or brains[actor.id].search.task.staging):
                continue
            if not nearby:
                continue
            # 충돌 자체는 모든 nearby로 검사한다. ORCA 제약만 가까운 개체로 제한한다.
            orca_nearby = (nearby if len(nearby) <= MAX_ORCA_NEIGHBORS else
                           nsmallest(MAX_ORCA_NEIGHBORS, nearby, key=lambda other:
                                     (positions[other.id][0] - x) ** 2 + (positions[other.id][1] - y) ** 2))
            length = math.hypot(*intent.direction)
            dx, dy = (value / length for value in intent.direction)
            area = Rect(x - reach, y - reach, reach * 2, reach * 2)
            walls = [entry for entry in self._walls(actor.position.floor, cx, cy, cell_size, reach)
                     if entry[0].overlaps(area)]
            probes = [(x + dx * forward - dy * side, y + dy * forward + dx * side)
                      for forward in (0, min(0.8, length)) for side in (-0.75, 0.75)]
            # 네 이동 검사와 ORCA 장애물에 같은 주변 충돌체를 사용한다.
            padded_walls = (entry[1] for entry in walls)
            if any(rect.segment_entry((x, y), point) is not None for rect in padded_walls for point in probes):
                continue
            behavior = self.behavior
            reload_scale = actor.weapon.spec.reload_move_multiplier if actor.weapon and actor.weapon.reloading else 1
            speed = min(actor.speed * intent.move_multiplier * reload_scale,
                        length / max(intent.step_dt, 1e-8))
            origin_x, origin_y = cx * cell_size, cy * cell_size
            behavior.position, behavior.orientation = (x - origin_x, y - origin_y), 0
            behavior.velocity, behavior.radius = velocities[actor.id], actor.radius
            behavior.kinematics.max_speed = behavior.optimal_speed = speed
            behavior.target = core.Target(direction=intent.direction, speed=speed)
            state = behavior.environment_state
            neighbors, obstacles = [], []
            for index, other in enumerate(orca_nearby):
                other_x, other_y = positions[other.id]
                position = (other_x - origin_x, other_y - origin_y)
                if other.id in moving:
                    neighbors.append(core.Neighbor(position, other.radius, velocities[other.id], index + 1))
                else:
                    obstacles.append(core.Disc(position, other.radius))
            state.neighbors, state.static_obstacles = neighbors, obstacles
            state.line_obstacles = [line for _, _, lines in walls for line in lines]
            velocity = behavior.compute_cmd(intent.step_dt, frame=core.Frame.absolute).velocity
            if math.hypot(*velocity) < 0.05 and speed > 0.1:
                self.blockers[actor.id] = min(nearby, key=lambda other: math.dist((x, y), positions[other.id]))
            intent.direction = tuple(float(value) for value in velocity)
            intent.move_multiplier = math.hypot(*velocity) / (actor.speed * reload_scale)
        self.previous = {actor.id: (positions[actor.id], time) for actor in living}
