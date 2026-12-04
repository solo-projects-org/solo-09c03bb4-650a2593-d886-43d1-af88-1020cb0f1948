"""Geometry helpers and the redaction closure algorithm.

Core rule (archive requirement):

* A manually drawn redaction rectangle covers whatever it touches.
* Whenever the *effective* covered area has a positive-area overlap with a
  word bounding box, the **whole** word box is covered (the box is added to
  the covered area).
* Adding that word box may overlap yet more word boxes, so the rule is
  applied repeatedly until nothing new is covered (fixed point / closure).
* Deleting a manual rectangle recomputes the closure from the remaining
  manual rectangles.

All coordinates are image pixels with the origin at the top-left corner.
"""

from __future__ import annotations

from typing import Dict, List, Mapping, Sequence

EPS = 1e-9


def make_rect(x0: float, y0: float, x1: float, y1: float) -> Dict[str, float]:
    """Build a normalized rectangle; raise ``ValueError`` on zero area."""
    x0, y0, x1, y1 = float(x0), float(y0), float(x1), float(y1)
    rect = {
        "x0": min(x0, x1),
        "y0": min(y0, y1),
        "x1": max(x0, x1),
        "y1": max(y0, y1),
    }
    if rect["x1"] - rect["x0"] <= EPS or rect["y1"] - rect["y0"] <= EPS:
        raise ValueError("rectangle must have a positive width and height")
    return rect


def rect_area(rect: Mapping[str, float]) -> float:
    return max(0.0, rect["x1"] - rect["x0"]) * max(0.0, rect["y1"] - rect["y0"])


def intersection_area(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    """Area of the overlap of two rectangles.

    Edge-only / corner-only contact has zero area and therefore does **not**
    count as an overlap.
    """
    w = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
    h = min(a["y1"], b["y1"]) - max(a["y0"], b["y0"])
    if w <= EPS or h <= EPS:
        return 0.0
    return w * h


def clip_rect(rect: Mapping[str, float], width: int, height: int) -> Dict[str, float]:
    """Clip a rectangle to the image bounds; raise if nothing remains."""
    return make_rect(
        min(max(rect["x0"], 0.0), float(width)),
        min(max(rect["y0"], 0.0), float(height)),
        min(max(rect["x1"], 0.0), float(width)),
        min(max(rect["y1"], 0.0), float(height)),
    )


def compute_closure(
    manual_rects: Sequence[Mapping[str, float]],
    words: Sequence[Mapping],
) -> Dict[str, object]:
    """Compute the effective redaction coverage on one page.

    ``words`` is a sequence of mappings containing at least ``id`` and
    ``rect`` (an x0/y0/x1/y1 mapping).

    Returns a dict with:

    * ``covered_word_ids``: ``set`` of word ids whose whole box is covered;
    * ``effective_rects``: list of ``{"rect", "source", "word_id"}`` entries,
      one per manual rectangle plus one per covered word box. Overlapping
      entries are expected -- the PDF redaction step merges them.

    The overlap test is "positive shared area": merely touching edges does
    not cover a word.
    """
    # Each member of ``covered_regions`` is one rectangle that is definitely
    # blacked out. A word is covered as soon as it overlaps any one of them.
    covered_regions: List[Mapping[str, float]] = [dict(r) for r in manual_rects]
    covered_word_ids: set = set()

    changed = True
    while changed:
        changed = False
        for word in words:
            word_id = word["id"]
            if word_id in covered_word_ids:
                continue
            word_rect = word["rect"]
            for region in covered_regions:
                if intersection_area(region, word_rect) > EPS:
                    covered_word_ids.add(word_id)
                    covered_regions.append(word_rect)
                    changed = True
                    break

    effective_rects: List[Dict[str, object]] = [
        {"rect": dict(r), "source": "manual", "word_id": None} for r in manual_rects
    ]
    for word in words:
        if word["id"] in covered_word_ids:
            effective_rects.append(
                {"rect": dict(word["rect"]), "source": "word", "word_id": word["id"]}
            )

    return {
        "covered_word_ids": covered_word_ids,
        "effective_rects": effective_rects,
    }
