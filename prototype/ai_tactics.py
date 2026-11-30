"""접촉 이탈 뒤 분대 단위의 추격·경계·철수 판단."""

from collections import defaultdict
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
    def __init__(self, world):
        self.world = world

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

    def update(self, actors, brains, time):
        groups = defaultdict(list)
        for actor in actors:
            brain = brains[actor.id]
            groups[actor.source_unit or brain.incident or actor.id].append(actor)
        for members in groups.values():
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
            if all(time < brains[actor.id].tactical_until and
                   brains[actor.id].tactical_seen_at == memory.seen_at for actor in living):
                continue
            armed = [actor for actor in living if ammunition(actor) > 0]
            strength = len(living) / len(members)
            supply = len(armed) / len(living)
            pressure = sum(brains[actor.id].combat.suppression for actor in living) / len(living)
            health = sum(min(actor.hp / 100, 1.0) for actor in living) / len(living)
            readiness = .32 * strength + .30 * supply + .20 * health + .18 * (1 - pressure)
            temperament = sum(brains[actor.id].aggression for actor in living) / len(living)
            withdrawing = readiness < .43 or not armed
            searched = any(brains[actor.id].tactical_mode == "searched" and
                           brains[actor.id].tactical_seen_at == memory.seen_at for actor in living)
            pursuing = (not withdrawing and not searched and memory.seen_heading is not None and age < 8
                        and readiness + .3 * temperament > .73)
            predicted = (self._expected_point(memory.last_seen, memory.seen_heading, age)
                         if pursuing else memory.last_seen)
            pursuers = set()
            if pursuing:
                ranked = sorted(armed, key=lambda actor: (
                    -brains[actor.id].aggression, brains[actor.id].combat.suppression,
                    math.dist(actor.xy, predicted), actor.id))
                pursuers = {actor.id for actor in ranked[:max(1, len(living) // 2)]}
            for actor in living:
                brain = brains[actor.id]
                brain.tactical_mode = "withdraw" if withdrawing else "pursue" if actor.id in pursuers else "hold"
                brain.tactical_goal = None if withdrawing else predicted
                brain.tactical_threat = memory.last_seen
                brain.tactical_until = time + 2.0
                brain.tactical_seen_at = memory.seen_at
