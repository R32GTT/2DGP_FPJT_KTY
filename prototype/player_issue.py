"""생성 캠페인의 시작·부활 장비를 데이터에서 읽는다."""

import json
from pathlib import Path

from .weapons import WeaponState


DATA_PATH = Path(__file__).parent / "data/player_issue.json"


def load_player_issue(specs, parts, path=DATA_PATH):
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if set(rows) != {"start", "respawn"}:
        raise ValueError("플레이어 지급 단계 설정 오류")
    for phase, row in rows.items():
        if set(row) != {"weapon", "attachments"} or row["weapon"] not in specs:
            raise ValueError(f"플레이어 {phase} 지급 총기 오류")
        spec = specs[row["weapon"]]
        if (not isinstance(row["attachments"], list)
                or len(row["attachments"]) != len(set(row["attachments"]))
                or any(key not in parts or parts[key] not in spec.compatible for key in row["attachments"])):
            raise ValueError(f"플레이어 {phase} 부착물 오류")
    return rows


def issued_weapon(issue, phase, specs, parts):
    row = issue[phase]
    weapon = WeaponState.ready(specs[row["weapon"]])
    for key in row["attachments"]:
        part = parts[key]
        weapon.change_attachment(part.slot, part)
    return weapon
