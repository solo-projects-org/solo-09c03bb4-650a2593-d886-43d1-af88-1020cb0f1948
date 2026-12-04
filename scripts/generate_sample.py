"""Generate the bundled sample: page PNGs plus an OCR CSV.

The sample deliberately includes tight, overlapping word boxes so the
closure rule is visible immediately:

* page 1, line 2: ``CLASSIFIED`` and ``INTERNAL`` sit close together. A small
  redaction box drawn on the gap between them overlaps both word boxes, so
  both whole words must be covered (and covering those can chain onward).
* page 2 contains another paragraph with adjacent boxes.

Run (from the repository root)::

    python scripts/generate_sample.py

Outputs are written to ``sample/``: ``page_1.png``, ``page_2.png`` and
``ocr.csv``. All CSV coordinates are exact rendered glyph boxes.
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


def load_font():
    for path in [FONT_PATH] + FONT_FALLBACKS:
        if os.path.exists(path):
            return ImageFont.truetype(path, FONT_SIZE)
    return ImageFont.load_default()


def render_page(page_no: int, lines, out_dir: str):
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
        tight = TIGHT_PAIRS.get(page_no, set())
        for idx, word in enumerate(words):
            if idx > 0:
                gap = 4 if (words[idx - 1], word) in tight else 14
                x += gap
            bbox = draw.textbbox((x, y), word, font=font)
            # Expand the ink bbox slightly to emulate OCR word boxes that
            # include inter-word padding -- this is what makes the gap box
            # overlap BOTH neighbors in the sample.
            pad_x = 3 if any(word in pair for pair in tight) else 1
            x0 = max(0, bbox[0] - pad_x)
            y0 = bbox[1] - 1
            x1 = min(WIDTH, bbox[2] + pad_x)
            y1 = bbox[3] + 1
            draw.text((x, y), word, fill="black", font=font)
            rows.append([page_no, word, x0, y0, x1, y1])
            x = bbox[2]
        y += FONT_SIZE + LINE_GAP

    path = os.path.join(out_dir, f"page_{page_no}.png")
    image.save(path, format="PNG")
    return rows


def main(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    all_rows = []
    for page_no in sorted(PAGES):
        all_rows.extend(render_page(page_no, PAGES[page_no], out_dir))
    csv_path = os.path.join(out_dir, "ocr.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["page", "word", "x0", "y0", "x1", "y1"])
        writer.writerows(all_rows)
    print(f"wrote {len(all_rows)} OCR rows and {len(PAGES)} page images to {out_dir}")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample"
    )
    main(target)
