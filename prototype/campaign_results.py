"""저장되는 캠페인 기록에서 클리어 결과를 집계한다."""


VICTORY_FADE_S = 1.2


def summarize_campaign(state):
    kills = 0
    facilities = set()
    for event in state.history:
        if event["kind"] == "player_kill":
            kills += 1
        elif event["kind"] == "player_sabotage":
            facilities.add(event["facility_id"])
    return (("처치한 적", kills), ("사보타지한 시설", len(facilities)),
            ("해방한 지역", sum(region.owner == "player" for region in state.regions.values())))


def menu_button_rect(size):
    width, height = size
    return (width / 2 - 120, height / 2 + 85,
            width / 2 + 120, height / 2 + 139)
