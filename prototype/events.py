"""유한 이력의 게임 이벤트. 소음 판정·화면 효과·향후 오디오가 함께 사용한다."""

from collections import Counter, deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class GameEvent:
    kind: str
    time: float
    source: str
    position: tuple[float, float]
    data: dict = field(default_factory=dict)


class EventBus:
    def __init__(self):
        self.pending = []
        self.history = deque(maxlen=128)
        self.counts = Counter()
        self.on_emit = None

    def emit(self, kind, time, actor, **data):
        return self.emit_at(kind, time, actor.id, actor.xy,
                            {"team": actor.team, "floor": actor.position.floor, **data})

    def emit_at(self, kind, time, source, position, data):
        event = GameEvent(kind, time, source, position, data)
        self.pending.append(event)
        self.history.append(event)
        self.counts[kind] += 1
        if self.on_emit is not None:
            self.on_emit(event)
        return event

    def drain(self):
        events, self.pending = self.pending, []
        return events
