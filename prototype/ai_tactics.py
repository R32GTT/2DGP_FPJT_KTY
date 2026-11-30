"""접촉 이탈 뒤 분대 판단과 제한된 위치 확률 전파."""

from collections import defaultdict
from heapq import heappop, heappush
from zlib import crc32
import math

from .geometry import Rect


def aggression(actor_id):
    return 0.25 + 0.65 * (crc32(actor_id.encode("utf-8")) % 1009) / 1008


def ammunition(actor):
    weapon = actor.weapon
    if weapon is None:
        return 0
    return (weapon.magazine + int(weapon.chambered) + weapon.reserve
            + actor.inventory.get(f"ammo:{weapon.spec.ammo_type}", 0))


class TacticalCoordinator:
    """한 분대당 2초에 한 번, 목격점 주변의 작은 그래프만 평가한다."""

    MAX_GRAPH_NODES = 64
    MAX_CANDIDATES = 48

    def __init__(self, world):
        self.world = world
        self.predictions = {}
        self.checked = {}
        self.light_at = None

    def _expected_point(self, position, heading, age):
        distance = min(12.0, max(2.0, age * 2.5))
        projected = position[0] + math.cos(heading) * distance, position[1] + math.sin(heading) * distance
        nav = self.world.navigation
        if nav.walkable(projected) and nav.clear(position, projected, ignore_doors=True):
            return projected
        radius = 12.0
        candidates = (nav.nodes[key] for key in nav.point_index.query(
            Rect(projected[0] - radius, projected[1] - radius, radius * 2, radius * 2)))
        return min((point for point in candidates if nav.walkable(point, allow_doors=True)),
                   key=lambda point: math.dist(point, projected), default=position)

    def _candidates(self, origin, heading, age):
        nav = self.world.navigation
        radius = min(30.0, 12.0 + age * 2.0)
        area = Rect(origin[0] - radius, origin[1] - radius, radius * 2, radius * 2)
        nearby = nav.point_index.query(area)
        seeds = sorted(nearby, key=lambda key: math.dist(origin, nav.nodes[key]))[:8]
        attached = [key for key in seeds if nav.clear(origin, nav.nodes[key], ignore_doors=True)][:3]
        queue, costs = [], {}
        for key in attached:
            cost = math.dist(origin, nav.nodes[key])
            costs[key] = cost
            heappush(queue, (cost, key))
        graph = []
        while queue and len(graph) < self.MAX_GRAPH_NODES:
            cost, key = heappop(queue)
            if cost != costs[key]:
                continue
            graph.append((nav.nodes[key], cost))
            for other in nav.edges[key]:
                next_cost = cost + math.dist(nav.nodes[key], nav.nodes[other])
                if next_cost <= radius and next_cost < costs.get(other, math.inf):
                    costs[other] = next_cost
                    heappush(queue, (next_cost, other))

        projected = self._expected_point(origin, heading, age)
        rows = [(origin, 0.0, 0.0), (projected, math.dist(origin, projected), 0.12)]
        rows.extend((point, cost, 0.0) for point, cost in graph)
        tactical = getattr(self.world, "tactical_search", None)
        if tactical is not None:
            points = sorted(set(tactical.query(area)), key=lambda point: math.dist(point, projected))[:32]
            anchors = [(origin, 0.0)] + graph
            links = [min(anchors, key=lambda row: math.dist(row[0], point)) for point in points]
            clear = nav.clear_many([(anchor, point) for point, (anchor, _) in zip(points, links)],
                                   ignore_doors=True)
            rows.extend((point, cost + math.dist(point, anchor), 0.16)
                        for point, (anchor, cost), valid in zip(points, links, clear)
                        if valid and cost + math.dist(point, anchor) <= radius)

        unique = {}
        direction = math.cos(heading), math.sin(heading)
        for point, path_cost, feature in rows:
            if point in unique or path_cost > radius:
                continue
            dx, dy = point[0] - origin[0], point[1] - origin[1]
            length = math.hypot(dx, dy)
            forward = (dx * direction[0] + dy * direction[1]) / length if length > .01 else 0.0
            probability = math.exp(-path_cost / max(9.0, radius * .65)) * (1 + .55 * forward)
            unique[point] = probability + feature - (0.22 if length < 1.5 else 0.0)
        points = list(unique)
        walkable = nav.walkable_many(points, allow_doors=True)
        ranked = sorted(((score, point) for point, score, valid in zip(points, unique.values(), walkable) if valid),
                        reverse=True)
        return ranked[:self.MAX_CANDIDATES]

    def update(self, actors, brains, time):
        groups = defaultdict(list)
        for actor in actors:
            brain = brains[actor.id]
            groups[actor.source_unit or brain.incident or actor.id].append(actor)
        active = set()
        for key, members in groups.items():
            living = [actor for actor in members if actor.hp > 0]
            if not living:
                continue
            latest = max(living, key=lambda actor: brains[actor.id].memory.seen_at)
            leader = brains[latest.id]
            memory = leader.memory
            age = time - memory.seen_at
            if (leader.contact_at is None or time >= leader.combat.combat_alert_until
                    or age > 12 or memory.reported_at > memory.seen_at
                    or any(brains[actor.id].memory.visible for actor in living)):
                for actor in living:
                    brains[actor.id].tactical_mode = ""
                continue
            active.add(key)
            if all(brains[actor.id].tactical_mode != "searched" and
                   time < brains[actor.id].tactical_until and
                   brains[actor.id].tactical_seen_at == memory.seen_at for actor in living):
                continue
            armed = [actor for actor in living if ammunition(actor) > 0]
            strength = len(living) / len(members)
            supply = len(armed) / len(living)
            pressure = sum(brains[actor.id].combat.suppression for actor in living) / len(living)
            health = sum(min(actor.hp / 100, 1.0) for actor in living) / len(living)
            readiness = .32 * strength + .30 * supply + .20 * health + .18 * (1 - pressure)
            temperament = sum(brains[actor.id].aggression for actor in living) / len(living)
            light = self.light_at(latest, memory.last_seen) if self.light_at else 1.0
            home = self.world.navigation.nodes.get(latest.home_node)
            defending = home is not None and math.dist(latest.xy, home) < 15
            withdrawing = readiness < .43 or not armed
            pursuing = (not withdrawing and memory.seen_heading is not None and age < 8
                        and readiness + .3 * temperament + .12 * (light - .5)
                        - (.08 if defending else 0) > .73)
            previous = self.checked.get(key)
            checked = previous[1] if previous and previous[0] == memory.seen_at else set()
            checked.update(brains[actor.id].tactical_goal for actor in living
                           if brains[actor.id].tactical_mode == "searched"
                           and brains[actor.id].tactical_seen_at == memory.seen_at)
            self.checked[key] = memory.seen_at, checked
            candidates = self._candidates(memory.last_seen, memory.seen_heading, age) if pursuing else []
            self.predictions[key] = candidates[0][1] if candidates else memory.last_seen
            chosen = {}
            if pursuing:
                ranked = sorted(armed, key=lambda actor: (
                    -brains[actor.id].aggression, brains[actor.id].combat.suppression,
                    math.dist(actor.xy, self.predictions[key]), actor.id))
                pursuers = ranked[:max(1, len(living) // 2)]
                candidate_points = {point for _, point in candidates}
                for actor in pursuers:
                    brain = brains[actor.id]
                    if (brain.tactical_mode == "pursue" and brain.tactical_seen_at == memory.seen_at
                            and brain.tactical_goal in candidate_points and brain.tactical_goal not in checked
                            and not brain.motion.failed(brain.tactical_goal, self.world.revision)):
                        chosen[actor.id] = brain.tactical_goal
                for actor in pursuers:
                    if actor.id in chosen:
                        continue
                    available = ((score - .018 * math.dist(actor.xy, point)
                                  - sum(.35 if math.dist(point, reserved) < 5 else 0 for reserved in chosen.values()), point)
                                 for score, point in candidates if point not in checked
                                 and point not in chosen.values()
                                 and math.dist(point, memory.last_seen) >= 1.5)
                    best = max(available, default=None)
                    if best is not None:
                        chosen[actor.id] = best[1]
            for actor in living:
                brain = brains[actor.id]
                brain.tactical_mode = "withdraw" if withdrawing else "pursue" if actor.id in chosen else "hold"
                brain.tactical_goal = None if withdrawing else chosen.get(actor.id, self.predictions[key])
                brain.tactical_threat = memory.last_seen
                brain.tactical_until = time + 2.0
                brain.tactical_seen_at = memory.seen_at
        for key in self.predictions.keys() - active:
            del self.predictions[key]
            self.checked.pop(key, None)
