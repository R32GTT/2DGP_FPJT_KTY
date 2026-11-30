"""시설 프리팹의 전술 후보를 로컬 좌표에서 한 번 생성한다."""

from .actors import Actor
from .geometry import Collider, Rect, SpatialIndex
from .navigation import Navigation


FORMAT = "revenant.tactical_bake.v1"


def _unique(points):
    return sorted({(round(x, 3), round(y, 3)) for x, y in points})


def bake_definition(definition):
    geometry = SpatialIndex()
    for row in definition["colliders"]:
        collider = Collider(row["id"], Rect(*row["rect"]), row.get("kind", "wall"),
                            row.get("active", True))
        if "blocks" in row:
            collider.blocks = tuple(row["blocks"])
        geometry.add(collider)
    navigation = Navigation({}, (), geometry, bounds=Rect(*definition["bounds"]))
    floors = [Rect(*row["rect"]) for row in definition["layers"] if row.get("style") == "floor"]

    def on_floor(point):
        return any(rect.segment_entry(point, point) is not None for rect in floors)

    cover, corners, portals = [], [], []
    clearance = Actor.radius + 0.12
    for collider in geometry.objects.values():
        rect = collider.rect
        if collider.kind == "door":
            center = rect.x + rect.w / 2, rect.y + rect.h / 2
            offset = (rect.w if rect.w <= rect.h else rect.h) / 2 + clearance
            sides = (((center[0] - offset, center[1]), (center[0] + offset, center[1]))
                     if rect.w <= rect.h else
                     ((center[0], center[1] - offset), (center[0], center[1] + offset)))
            if all(navigation.walkable(point, allow_doors=True) for point in sides):
                portals.append({"id": collider.id, "center": center, "sides": sides})
            continue
        if "sight" in collider.blocks:
            for point in ((rect.x - clearance, rect.y - clearance),
                          (rect.right + clearance, rect.y - clearance),
                          (rect.x - clearance, rect.bottom + clearance),
                          (rect.right + clearance, rect.bottom + clearance)):
                if on_floor(point) and navigation.walkable(point):
                    corners.append(point)
        if "bullet" in collider.blocks:
            for point in ((rect.x - clearance, rect.y + rect.h / 2),
                          (rect.right + clearance, rect.y + rect.h / 2),
                          (rect.x + rect.w / 2, rect.y - clearance),
                          (rect.x + rect.w / 2, rect.bottom + clearance)):
                if on_floor(point) and navigation.walkable(point):
                    cover.append(point)
    return {"format": FORMAT, "cover": _unique(cover), "corners": _unique(corners),
            "portals": portals}


def place_bake(bake, placement):
    return {"cover": [placement.point(point) for point in bake["cover"]],
            "corners": [placement.point(point) for point in bake["corners"]],
            "portals": [{"id": f"{placement.id}/{row['id']}",
                         "center": placement.point(row["center"]),
                         "sides": [placement.point(point) for point in row["sides"]]}
                        for row in bake["portals"]]}
