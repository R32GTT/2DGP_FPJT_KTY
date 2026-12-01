"""차량 종류별 제원을 외부 데이터에서 한 번 읽어 공유한다."""

from functools import lru_cache
import json
from pathlib import Path


DATA_PATH = Path(__file__).parent / "data/vehicles.json"


@lru_cache(maxsize=1)
def catalog():
    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("base"), dict) or not isinstance(data.get("profiles"), dict):
        raise ValueError("지원하지 않는 차량 설정")
    return data


@lru_cache(maxsize=None)
def vehicle_rules(profile="truck"):
    data = catalog()
    if profile not in data["profiles"]:
        raise ValueError(f"등록되지 않은 차량 종류: {profile}")
    return {**data["base"], **data["profiles"][profile]}
