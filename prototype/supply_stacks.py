"""시설별 보급함 위치와 캠페인 재고의 현장 접근을 연결한다."""

import math

from campaign.models import RESOURCE_TYPES


REACH = 1.8


def build_containers(world):
    placed = {row["id"]: row.get("stock_container")
              for row in world.data.get("placed_prefabs", ())}
    containers = {}
    for site in world.facilities:
        if not site["campaign_id"]:
            continue
        stock = placed.get(site["id"])
        if stock is None:
            x, y = site["terminal"]
            stock = {"rect": [x - 0.65, y - 0.5, 1.3, 1.0], "access": [x, y]}
        containers[site["id"]] = stock
    return containers


def build_stacks(world, containers=None):
    containers = build_containers(world) if containers is None else containers
    return tuple((site_id, resource, tuple(stock["access"]))
                 for site_id, stock in containers.items() for resource in RESOURCE_TYPES)


def nearby_containers(play, *, site_id=None):
    x, y = play.player.xy
    reach_sq = REACH * REACH
    for key, stock in play.supply_containers.items():
        if site_id is not None and key != site_id:
            continue
        point = tuple(stock["access"])
        if ((point[0] - x) ** 2 + (point[1] - y) ** 2 <= reach_sq
                and play.world.geometry.raycast((x, y), point, category="movement") is None):
            yield key, point


def nearby_stack(play, *, resource=None, site_id=None):
    state = play.campaign.simulation.state
    resources = (resource,) if resource is not None else RESOURCE_TYPES
    return min(((site, item, point) for site, point in nearby_containers(play, site_id=site_id)
                for item in resources if state.facilities[site].inventory[item] > 0),
               key=lambda row: math.dist(play.player.xy, row[2]), default=None)
