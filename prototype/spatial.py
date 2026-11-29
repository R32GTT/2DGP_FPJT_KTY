"""정적 지형·그림·내비게이션 점이 공유하는 지연 생성 공간 인덱스."""

import math

from shapely import STRtree, box


class BoundsIndex:
    def __init__(self, *, cell_size=None):
        self.items = {}
        self.rects = {}
        self.tree = None
        self.cell_size = cell_size
        self.cells = None

    def add(self, key, rect, value):
        if key in self.items:
            raise ValueError(f"중복 공간 항목: {key}")
        self.items[key] = rect, value
        self.rects[key] = rect
        self.tree = None
        self.cells = None

    @staticmethod
    def prepare(rects, *, cell_size=None):
        keys = tuple(sorted(rects))
        tree = STRtree([box(rect.x, rect.y, rect.right, rect.bottom) for rect in (rects[key] for key in keys)])
        if cell_size is None:
            return keys, tree, rects
        cells, oversized = {}, []
        for index, key in enumerate(keys):
            rect = rects[key]
            left, right = math.floor(rect.x / cell_size), math.floor(rect.right / cell_size)
            top, bottom = math.floor(rect.y / cell_size), math.floor(rect.bottom / cell_size)
            if (right - left + 1) * (bottom - top + 1) > 128:
                oversized.append(index)
                continue
            for x in range(left, right + 1):
                for y in range(top, bottom + 1):
                    cells.setdefault((x, y), []).append(index)
        return keys, tree, rects, (cells, tuple(oversized))

    def use_prepared(self, prepared):
        keys, tree, rects, *grid = prepared
        if self.rects == rects:
            self.keys, self.tree = keys, tree
            self.cells = grid[0] if self.cell_size is not None and grid else None

    def _ensure_tree(self):
        if self.tree is None:
            prepared = self.prepare(self.rects, cell_size=self.cell_size)
            self.keys, self.tree = prepared[:2]
            self.cells = prepared[3] if len(prepared) > 3 else None

    def _query(self, shape, predicate=None):
        self._ensure_tree()
        return sorted(self.tree.query(shape, predicate=predicate))

    def remove(self, key):
        del self.items[key]
        del self.rects[key]
        self.tree = None
        self.cells = None

    def query_candidates(self, shape):
        # 호출자가 선분과 확장 사각형의 실제 충돌을 검사한다.
        return [self.items[self.keys[index]][1] for index in self._query(shape)]

    def _grid_indices(self, left, top, right, bottom, limit):
        if self.cell_size is None:
            return None
        x0, x1 = math.floor(left / self.cell_size), math.floor(right / self.cell_size)
        y0, y1 = math.floor(top / self.cell_size), math.floor(bottom / self.cell_size)
        if (x1 - x0 + 1) * (y1 - y0 + 1) > limit:
            return None
        self._ensure_tree()
        if self.cells is None:
            return None
        cells, oversized = self.cells
        candidates = set(oversized)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                candidates.update(cells.get((x, y), ()))
        return sorted(candidates)

    def query_small_candidates(self, left, top, right, bottom):
        indices = self._grid_indices(left, top, right, bottom, 4)
        return None if indices is None else [self.items[self.keys[index]][1] for index in indices]

    def candidate_pairs(self, shapes):
        self._ensure_tree()
        rows, columns = self.tree.query(shapes)
        return ((row, self.items[self.keys[column]][1]) for row, column in zip(rows, columns))

    def query(self, rect):
        indices = self._grid_indices(rect.x, rect.y, rect.right, rect.bottom, 64)
        if indices is not None:
            return [self.items[self.keys[index]][1] for index in indices
                    if self.items[self.keys[index]][0].overlaps(rect)]
        return [self.items[self.keys[index]][1]
                for index in self._query(box(rect.x, rect.y, rect.right, rect.bottom))
                if self.items[self.keys[index]][0].overlaps(rect)]
