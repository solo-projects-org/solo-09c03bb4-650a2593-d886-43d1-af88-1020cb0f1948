"""Unit tests for the redaction closure algorithm."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.redaction import (  # noqa: E402
    compute_closure,
    intersection_area,
    make_rect,
)


def words(*specs):
    out = []
    for i, (x0, y0, x1, y1, text) in enumerate(specs, start=1):
        out.append({"id": f"w{i}", "text": text, "rect": make_rect(x0, y0, x1, y1)})
    return out


def test_no_markers_covers_nothing():
    ws = words((0, 0, 10, 10, "a"), (20, 20, 30, 30, "b"))
    result = compute_closure([], ws)
    assert result["covered_word_ids"] == set()
    assert result["effective_rects"] == []


def test_partial_overlap_covers_whole_word_box():
    ws = words((100, 100, 200, 140, "SECRET"))
    marker = make_rect(90, 130, 130, 160)  # overlaps only the lower-left corner
    result = compute_closure([marker], ws)
    assert result["covered_word_ids"] == {"w1"}
    sources = [e["source"] for e in result["effective_rects"]]
    assert sources == ["manual", "word"]
    word_entry = result["effective_rects"][1]
    assert word_entry["rect"] == ws[0]["rect"]  # whole box, not just overlap


def test_chain_expansion_through_adjacent_words():
    # w1 and w2 overlap each other; w2 and w3 overlap; w3 is far from the
    # marker but must still be covered via the chain.
    ws = words(
        (0, 0, 50, 20, "one"),
        (40, 0, 90, 20, "two"),
        (80, 0, 130, 20, "three"),
    )
    marker = make_rect(5, 5, 15, 15)  # touches w1 only
    result = compute_closure([marker], ws)
    assert result["covered_word_ids"] == {"w1", "w2", "w3"}


def test_edge_contact_does_not_count_as_overlap():
    ws = words((0, 0, 10, 10, "a"), (10, 0, 20, 10, "b"))
    assert intersection_area(ws[0]["rect"], ws[1]["rect"]) == 0.0
    marker = make_rect(-5, 0, 0, 10)  # shares only the edge x=0
    result = compute_closure([marker], ws)
    assert result["covered_word_ids"] == set()


def test_delete_marker_recomputes_from_remaining():
    ws = words(
        (0, 0, 50, 20, "one"),
        (40, 0, 90, 20, "two"),
        (200, 200, 260, 230, "far"),
    )
    first = compute_closure([make_rect(5, 5, 15, 15)], ws)
    assert first["covered_word_ids"] == {"w1", "w2"}
    # Deleting the only marker leaves no coverage at all.
    after_delete = compute_closure([], ws)
    assert after_delete["covered_word_ids"] == set()
    assert after_delete["effective_rects"] == []


def test_two_independent_markers_and_fixed_point():
    ws = words(
        (0, 0, 40, 20, "a"),
        (100, 100, 140, 120, "b"),
        (130, 100, 170, 120, "c"),
    )
    result = compute_closure(
        [make_rect(0, 0, 5, 5), make_rect(105, 105, 115, 115)], ws
    )
    assert result["covered_word_ids"] == {"w1", "w2", "w3"}


def test_make_rect_rejects_degenerate_boxes():
    for bad in (
        (0, 0, 0, 10),    # zero width
        (0, 0, 10, 0),    # zero height
        (5, 5, 5, 5),     # point -> zero area
    ):
        try:
            make_rect(*bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad}")
    # positive box works and reversed corners normalize
    r = make_rect(20, 30, 10, 5)
    assert r == {"x0": 10.0, "y0": 5.0, "x1": 20.0, "y1": 30.0}


if __name__ == "__main__":
    import inspect

    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}: {exc!r}")
    raise SystemExit(1 if failures else 0)
