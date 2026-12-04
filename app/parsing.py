"""Parsing and validation of uploaded page PNGs and OCR CSV files.

Accepted CSV layouts
--------------------
* With a header row. Recognized (case-insensitive, whitespace-trimmed)
  column names:

  * page:   ``page`` / ``page_no`` / ``page_number`` / ``page_num`` / ``pageno``
  * word:   ``word`` / ``text`` / ``token``
  * box:    ``x0,y0,x1,y1`` or ``x,y,width,height`` (the header names decide)

* Without a header: every row must be ``page,word,x0,y0,x1,y1``.

Coordinates are image pixels with origin at the top-left. A word box that is
outside its page image, has zero/negative size or fails float parsing makes
the whole upload fail (nothing is saved).
"""

from __future__ import annotations

import csv
import io
import os
import re
from typing import Any, BinaryIO, Dict, List, Tuple

from PIL import Image

from .redaction import make_rect
from .storage import Page

PAGE_ALIASES = {"page", "page_no", "pageno", "page_num", "pagenum", "p"}
WORD_ALIASES = {"word", "text", "token", "ocr"}
XYXY_ALIASES = {"x0", "y0", "x1", "y1"}
XYWH_ALIASES = {"x", "y", "width", "height", "w", "h"}

_NUMBER_RE = re.compile(r"(\d+)")


class UploadError(ValueError):
    """Raised when uploaded files do not satisfy the required format."""


def page_number_from_filename(filename: str) -> int:
    """Extract the leading integer of a filename, e.g. ``page_003.png`` -> 3."""
    base = os.path.basename(filename)
    match = _NUMBER_RE.search(base)
    if not match:
        raise UploadError(
            f"image {base!r} has no page number in its filename "
            "(expected e.g. page_1.png)"
        )
    return int(match.group(1))


def _norm_header(name: str) -> str:
    return name.strip().lower().replace("-", "_").replace(" ", "_")


def _looks_like_header(row: List[str]) -> bool:
    normalized = {_norm_header(c) for c in row}
    if normalized & PAGE_ALIASES and normalized & WORD_ALIASES:
        return True
    if normalized & XYXY_ALIASES or normalized & XYWH_ALIASES:
        return True
    return False


def parse_ocr_csv(stream: BinaryIO) -> Dict[int, List[Dict[str, Any]]]:
    """Parse an OCR CSV stream into ``{page_no: [word, ...]}``.

    Each word is ``{"text": str, "rect": {x0,y0,x1,y1}}``; stable ids are
    assigned later once pages are assembled.
    """
    text = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")
    reader = csv.reader(text)
    rows = [row for row in reader if row and any(cell.strip() for cell in row)]
    if not rows:
        raise UploadError("OCR CSV is empty")

    first = [c.strip() for c in rows[0]]
    has_header = _looks_like_header(first)
    if has_header:
        header = [_norm_header(c) for c in first]
        data_rows = rows[1:]
        try:
            page_idx = next(i for i, h in enumerate(header) if h in PAGE_ALIASES)
            word_idx = next(i for i, h in enumerate(header) if h in WORD_ALIASES)
        except StopIteration as exc:  # pragma: no cover - guarded by _looks_like_header
            raise UploadError("CSV header must contain page and word columns") from exc
        if set(header) >= XYXY_ALIASES:
            x_idx = header.index("x0")
            y_idx = header.index("y0")
            x1_idx = header.index("x1")
            y1_idx = header.index("y1")
            box_mode = "xyxy"
        elif {"x", "y"} <= set(header) and (
            {"width", "height"} <= set(header) or {"w", "h"} <= set(header)
        ):
            x_idx = header.index("x")
            y_idx = header.index("y")
            w_idx = header.index("width") if "width" in header else header.index("w")
            h_idx = header.index("height") if "height" in header else header.index("h")
            x1_idx = w_idx
            y1_idx = h_idx
            box_mode = "xywh"
        else:
            raise UploadError(
                "CSV header must contain x0,y0,x1,y1 or x,y,width,height columns"
            )
    else:
        if len(first) != 6:
            raise UploadError(
                "headerless CSV rows must have exactly 6 columns: "
                "page,word,x0,y0,x1,y1"
            )
        page_idx, word_idx, x_idx, y_idx, x1_idx, y1_idx = range(6)
        box_mode = "xyxy"
        data_rows = rows

    out: Dict[int, List[Dict[str, Any]]] = {}
    for line_no, raw in enumerate(data_rows, start=2 if has_header else 1):
        if len(raw) < (6 if box_mode == "xyxy" else 5):
            raise UploadError(f"CSV line {line_no}: expected 6 columns, got {len(raw)}")
        try:
            page_no = int(raw[page_idx].strip())
            word_text = raw[word_idx].strip()
            x = float(raw[x_idx])
            y = float(raw[y_idx])
            a = float(raw[x1_idx])
            b = float(raw[y1_idx])
        except (ValueError, IndexError) as exc:
            raise UploadError(f"CSV line {line_no}: unparseable value ({exc})") from exc
        if page_no < 1:
            raise UploadError(f"CSV line {line_no}: page number must be >= 1")
        if not word_text:
            raise UploadError(f"CSV line {line_no}: empty word text")
        if box_mode == "xyxy":
            rect = make_rect(x, y, a, b)
        else:
            rect = make_rect(x, y, x + a, y + b)
        out.setdefault(page_no, []).append({"text": word_text, "rect": rect})

    if not any(out.values()):
        raise UploadError("OCR CSV contains no word rows")
    return out


def save_pages(
    images: List[Tuple[str, BinaryIO]],
    csv_stream: BinaryIO,
    page_dir: str,
) -> Dict[int, Page]:
    """Validate and persist uploads; build the initial ``Page`` objects.

    All inputs are validated before anything is written, so a failed upload
    leaves no partial directory behind.
    """
    if not images:
        raise UploadError("please upload at least one PNG page image")
    words_by_page = parse_ocr_csv(csv_stream)

    staged: List[Tuple[int, int, int, bytes]] = []
    seen_pages: set = set()
    for filename, stream in images:
        if not filename.lower().endswith(".png"):
            raise UploadError(f"{filename}: only .png page images are supported")
        page_no = page_number_from_filename(filename)
        if page_no in seen_pages:
            raise UploadError(f"duplicate page number {page_no} among uploaded images")
        seen_pages.add(page_no)
        blob = stream.read()
        try:
            with Image.open(io.BytesIO(blob)) as im:
                im.verify()
        except Exception as exc:
            raise UploadError(f"{filename}: not a valid PNG image ({exc})") from exc
        with Image.open(io.BytesIO(blob)) as im:
            if im.format != "PNG":
                raise UploadError(f"{filename}: file is {im.format}, expected PNG")
            width, height = im.size
        staged.append((page_no, width, height, blob))

    missing_images = sorted(set(words_by_page) - seen_pages)
    if missing_images:
        raise UploadError(
            "OCR CSV references pages without an uploaded image: "
            + ", ".join(str(p) for p in missing_images)
        )

    # Validate every word box before touching the filesystem.
    validated_words: Dict[int, List[Dict[str, Any]]] = {}
    for page_no, width, height, _blob in staged:
        words = []
        for idx, item in enumerate(words_by_page.get(page_no, []), start=1):
            rect = item["rect"]
            if (
                rect["x0"] < 0
                or rect["y0"] < 0
                or rect["x1"] > width
                or rect["y1"] > height
            ):
                raise UploadError(
                    f"page {page_no}: word box {item['text']!r} "
                    f"{rect} lies outside the {width}x{height} image"
                )
            words.append(
                {"id": f"p{page_no}-w{idx:04d}", "text": item["text"], "rect": rect}
            )
        validated_words[page_no] = words

    pages: Dict[int, Page] = {}
    os.makedirs(page_dir, exist_ok=True)
    for page_no, width, height, blob in staged:
        dest = os.path.join(page_dir, f"page_{page_no:04d}.png")
        with open(dest, "wb") as fh:
            fh.write(blob)
        pages[page_no] = Page(
            page_no=page_no,
            image_path=dest,
            width=width,
            height=height,
            words=validated_words[page_no],
        )
    return pages
