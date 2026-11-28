"""
Polygon overlap detection for toolpath safety checks.

Given a dict of shape_name -> list of (x, y) polygon vertices (in mm), find
pairs whose interiors overlap. Used to warn the user before generating a
toolpath that would cut overlapping shapes.
"""

from typing import Dict, List, Tuple

import numpy as np

Point = Tuple[float, float]
Polygon = List[Point]

# Tolerance (mm) used to ignore numerically-touching edges/vertices.
_EPS = 1e-6

# Upper bound on the number of edge-pair (or vertex-edge) elements evaluated in
# one numpy batch. Keeps peak memory to a few MB on the Pi.
_BATCH_ELEMENTS = 200_000


def _bbox(poly: Polygon) -> Tuple[float, float, float, float]:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return min(xs), min(ys), max(xs), max(ys)


def _bboxes_overlap(a: Tuple[float, float, float, float],
                    b: Tuple[float, float, float, float]) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return not (ax1 < bx0 - _EPS or bx1 < ax0 - _EPS or
                ay1 < by0 - _EPS or by1 < ay0 - _EPS)


def _clean_polygon(poly: Polygon) -> np.ndarray:
    """Return the polygon as an (n, 2) array with zero-length edges removed.

    Closed outlines repeat their first vertex at the end. That repeat (and any
    other consecutive duplicate) forms a zero-length edge, which the boundary
    test treats as touching every point, so it must be dropped."""
    arr = np.asarray(poly, dtype=float).reshape(-1, 2)
    if len(arr) == 0:
        return arr
    keep = np.ones(len(arr), dtype=bool)
    keep[1:] = np.any(np.abs(np.diff(arr, axis=0)) > _EPS, axis=1)
    arr = arr[keep]
    while len(arr) > 1 and np.all(np.abs(arr[0] - arr[-1]) <= _EPS):
        arr = arr[:-1]
    return arr


def _edges_within(poly: np.ndarray, box: Tuple[float, float, float, float]):
    """Edges (start, end arrays) of ``poly`` whose bounding box meets ``box``."""
    p1 = poly
    p2 = np.roll(poly, -1, axis=0)
    x0, y0, x1, y1 = box
    mask = ~((np.maximum(p1[:, 0], p2[:, 0]) < x0 - _EPS) |
             (np.minimum(p1[:, 0], p2[:, 0]) > x1 + _EPS) |
             (np.maximum(p1[:, 1], p2[:, 1]) < y0 - _EPS) |
             (np.minimum(p1[:, 1], p2[:, 1]) > y1 + _EPS))
    return p1[mask], p2[mask]


def _any_proper_crossing(a1, a2, b1, b2) -> bool:
    """True if any edge a1->a2 properly crosses any edge b1->b2."""
    if len(a1) == 0 or len(b1) == 0:
        return False
    bdx = (b2[:, 0] - b1[:, 0])[None, :]
    bdy = (b2[:, 1] - b1[:, 1])[None, :]
    rows = max(1, _BATCH_ELEMENTS // len(b1))
    for start in range(0, len(a1), rows):
        p1 = a1[start:start + rows]
        p2 = a2[start:start + rows]
        p1x, p1y = p1[:, 0:1], p1[:, 1:2]
        p2x, p2y = p2[:, 0:1], p2[:, 1:2]
        # Same orientation tests as the scalar version, for a block of edges.
        d1 = bdx * (p1y - b1[None, :, 1]) - bdy * (p1x - b1[None, :, 0])
        d2 = bdx * (p2y - b1[None, :, 1]) - bdy * (p2x - b1[None, :, 0])
        adx, ady = p2x - p1x, p2y - p1y
        d3 = adx * (b1[None, :, 1] - p1y) - ady * (b1[None, :, 0] - p1x)
        d4 = adx * (b2[None, :, 1] - p1y) - ady * (b2[None, :, 0] - p1x)
        crosses = ((((d1 > _EPS) & (d2 < -_EPS)) | ((d1 < -_EPS) & (d2 > _EPS))) &
                   (((d3 > _EPS) & (d4 < -_EPS)) | ((d3 < -_EPS) & (d4 > _EPS))))
        if crosses.any():
            return True
    return False


def _any_point_strictly_inside(points: np.ndarray, poly: np.ndarray) -> bool:
    """True if any of ``points`` lies strictly inside ``poly`` (not on its boundary)."""
    if len(points) == 0 or len(poly) < 3:
        return False
    ex1 = poly[None, :, 0]                     # edge i end
    ey1 = poly[None, :, 1]
    ex0 = np.roll(poly, 1, axis=0)[None, :, 0]  # edge i start (vertex j = i - 1)
    ey0 = np.roll(poly, 1, axis=0)[None, :, 1]
    edx, edy = ex1 - ex0, ey1 - ey0
    seg_tol = _EPS * np.maximum(1.0, np.abs(edx) + np.abs(edy))
    seg_sq = edx * edx + edy * edy
    rows = max(1, _BATCH_ELEMENTS // len(poly))
    for start in range(0, len(points), rows):
        block = points[start:start + rows]
        px, py = block[:, 0:1], block[:, 1:2]
        cross = edx * (py - ey0) - edy * (px - ex0)
        dot = (px - ex0) * edx + (py - ey0) * edy
        on_edge = (np.abs(cross) <= seg_tol) & (dot >= -_EPS) & (dot <= seg_sq + _EPS)
        straddles = (ey1 > py) != (ey0 > py)
        with np.errstate(divide='ignore', invalid='ignore'):
            x_cross = edx * (py - ey1) / np.where(straddles, edy, 1.0) + ex1
        hits = straddles & (px < x_cross)
        inside = (np.count_nonzero(hits, axis=1) % 2 == 1) & ~on_edge.any(axis=1)
        if inside.any():
            return True
    return False


def _polygons_overlap(a: Polygon, b: Polygon) -> bool:
    pa, pb = _clean_polygon(a), _clean_polygon(b)
    if len(pa) < 3 or len(pb) < 3:
        return False
    box_a = (pa[:, 0].min(), pa[:, 1].min(), pa[:, 0].max(), pa[:, 1].max())
    box_b = (pb[:, 0].min(), pb[:, 1].min(), pb[:, 0].max(), pb[:, 1].max())
    if not _bboxes_overlap(box_a, box_b):
        return False
    # Any properly-crossing edge pair => overlap. Only edges that reach into
    # the other shape's bounding box can cross it.
    a1, a2 = _edges_within(pa, box_b)
    b1, b2 = _edges_within(pb, box_a)
    if _any_proper_crossing(a1, a2, b1, b2):
        return True
    # Containment: any strictly-interior vertex of one inside the other.
    return _any_point_strictly_inside(pa, pb) or _any_point_strictly_inside(pb, pa)


def find_overlapping_pairs(shapes: Dict[str, Polygon]) -> List[Tuple[str, str]]:
    """Return pairs of shape names whose polygon interiors overlap."""
    names = list(shapes.keys())
    bboxes = {n: _bbox(shapes[n]) for n in names if len(shapes[n]) >= 3}
    pairs: List[Tuple[str, str]] = []
    for i in range(len(names)):
        ni = names[i]
        if ni not in bboxes:
            continue
        for j in range(i + 1, len(names)):
            nj = names[j]
            if nj not in bboxes:
                continue
            if not _bboxes_overlap(bboxes[ni], bboxes[nj]):
                continue
            if _polygons_overlap(shapes[ni], shapes[nj]):
                pairs.append((ni, nj))
    return pairs
