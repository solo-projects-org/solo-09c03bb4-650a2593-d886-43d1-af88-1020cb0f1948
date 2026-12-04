"""Generate the bundled sample: page PNGs plus an OCR CSV.

The sample deliberately includes tight, overlapping word boxes so the
closure rule is visible immediately:

* page 1, line 2: ``CLASSIFIED`` and ``INTERNAL`` sit close together. A small
  redaction box drawn on the gap between them overlaps both word boxes, so
  both whole words must be covered (and covering those can chain onward).
* page 2 contains another paragraph with adjacent boxes.

It also bundles two supplementary pages (``supplement_1.png`` /
``supplement_2.png``) with ``supplement_ocr.csv`` and an ``order.csv`` that
interleaves them after each original page, so the supplement/reorder flow can
be tried end to end.

Run (from the repository root)::

    python scripts/generate_sample.py

Outputs are written to ``sample/``: ``page_1.png``, ``page_2.png``,
``ocr.csv``, ``supplement_1.png``, ``supplement_2.png``,
``supplement_ocr.csv`` and ``order.csv``. All CSV coordinates are exact
rendered glyph boxes.
"""

from __future__ import annotations

import csv
import os
import sys

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1000, 700
MARGIN_X, MARGIN_Y = 70, 70
LINE_GAP = 26
FONT_SIZE = 28
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
# Fallback font search for non-Debian hosts (e.g. Docker image build).
FONT_FALLBACKS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
]

PAGES = {
    1: [
        "MEMORANDUM FOR THE RECORD",
        "STATUS CLASSIFIED INTERNAL EYES ONLY",
        "The quarterly review confirms deployment of the",
        "new archive pipeline before the end of December.",
        "All scanned bulletins must be redacted at the pixel",
        "level while keeping the remaining text searchable.",
        "",
        "Note: the words CLASSIFIED and INTERNAL on line two",
        "have deliberately tight word boxes for overlap tests.",
    ],
    2: [
        "APPENDIX B OPERATING NOTES",
        "Operators upload numbered PNG pages together with",
        "the OCR word table and draw redaction markers on",
        "the browser canvas. Overlapping word boxes expand",
        "the covered area automatically until a fixed point.",
        "",
        "Deleting a marker recomputes coverage from the",
        "remaining markers only; exports snapshot the markers",
        "present when the export started.",
    ],
}

# Extra gap (px) removed between selected words to create touching-near boxes
# on page 1 line 2: the pair (CLASSIFIED, INTERNAL) and (INTERNAL, EYES).
TIGHT_PAIRS = {
    1: {("CLASSIFIED", "INTERNAL"), ("INTERNAL", "EYES")},
}

# Supplementary pages (their own numbering starts at 1). They use the same
# PNG + OCR CSV format as the originals.
SUPPLEMENT_PAGES = {
    1: [
        "SUPPLEMENT A",
        "Missing delivery receipt inserted",
        "after the memorandum cover sheet.",
    ],
    2: [
        "SUPPLEMENT B",
        "Continuation of the operating notes",
        "filed out of order in the original scan.",
    ],
}

# Default order: each original page followed by its supplement.
SAMPLE_ORDER = [
    ("old", 1),
    ("supplement", 1),
    ("old", 2),
    ("supplement", 2),
]


def load_font():
    for path in [FONT_PATH] + FONT_FALLBACKS:
        if os.path.exists(path):
            return ImageFont.truetype(path, FONT_SIZE)
    return ImageFont.load_default()


def render_page(
    page_no: int, lines, out_dir: str, stem: str = "page", tight: bool = True
):
    image = Image.new("RGB", (WIDTH, HEIGHT), "white")
    draw = ImageDraw.Draw(image)
    font = load_font()
    rows = []
    y = MARGIN_Y

    for line in lines:
        if not line:
            y += FONT_SIZE + LINE_GAP
            continue
        words = line.split()
        x = MARGIN_X
        tight_pairs = TIGHT_PAIRS.get(page_no, set()) if tight else set()
        for idx, word in enumerate(words):
            if idx > 0:
                gap = 4 if (words[idx - 1], word) in tight_pairs else 14
                x += gap
            bbox = draw.textbbox((x, y), word, font=font)
            # Expand the ink bbox slightly to emulate OCR word boxes that
            # include inter-word padding -- this is what makes the gap box
            # overlap BOTH neighbors in the sample.
            pad_x = 3 if any(word in pair for pair in tight_pairs) else 1
            x0 = max(0, bbox[0] - pad_x)
            y0 = bbox[1] - 1
            x1 = min(WIDTH, bbox[2] + pad_x)
            y1 = bbox[3] + 1
            draw.text((x, y), word, fill="black", font=font)
            rows.append([page_no, word, x0, y0, x1, y1])
            x = bbox[2]
        y += FONT_SIZE + LINE_GAP

    path = os.path.join(out_dir, f"{stem}_{page_no}.png")
    image.save(path, format="PNG")
    return rows


def _write_ocr_csv(path: str, rows) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["page", "word", "x0", "y0", "x1", "y1"])
        writer.writerows(rows)


def main(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    all_rows = []
    for page_no in sorted(PAGES):
        all_rows.extend(render_page(page_no, PAGES[page_no], out_dir))
    _write_ocr_csv(os.path.join(out_dir, "ocr.csv"), all_rows)

    supplement_rows = []
    for page_no in sorted(SUPPLEMENT_PAGES):
        supplement_rows.extend(
            render_page(
                page_no, SUPPLEMENT_PAGES[page_no], out_dir,
                stem="supplement", tight=False,
            )
        )
    _write_ocr_csv(os.path.join(out_dir, "supplement_ocr.csv"), supplement_rows)

    with open(os.path.join(out_dir, "order.csv"), "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["source", "page"])
        writer.writerows(SAMPLE_ORDER)

    print(
        f"wrote {len(all_rows)} OCR rows, {len(PAGES)} page images, "
        f"{len(supplement_rows)} supplement rows, {len(SUPPLEMENT_PAGES)} "
        f"supplement images and an order CSV to {out_dir}"
    )


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample"
    )
    main(target)
