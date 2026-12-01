"""외부 데이터의 짧은 작전 수첩을 현재 조작 설정으로 표시한다."""

from functools import lru_cache
import json
from pathlib import Path
import re

from .settings import binding_name


TUTORIAL_PATH = Path(__file__).parent / "data/tutorial.json"
BINDING_TOKEN = re.compile(r"\{bind:([a-z0-9_]+)\}")


@lru_cache(maxsize=1)
def pages():
    payload = json.loads(TUTORIAL_PATH.read_text(encoding="utf-8"))
    if payload.get("version") != 1 or not isinstance(payload.get("pages"), list):
        raise ValueError("지원하지 않는 튜토리얼 데이터")
    result = []
    ids = set()
    for row in payload["pages"]:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or row["id"] in ids or not isinstance(row.get("title"), str)
                or not isinstance(row.get("lines"), list)
                or not all(isinstance(line, str) for line in row["lines"])):
            raise ValueError("잘못된 튜토리얼 페이지")
        ids.add(row["id"])
        result.append(row)
    return tuple(result)


def displayed_lines(page, bindings):
    def substitute(match):
        return binding_name(bindings[match.group(1)])
    return tuple(BINDING_TOKEN.sub(substitute, line) for line in page["lines"])
