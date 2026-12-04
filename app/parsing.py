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

Supplement uploads reuse the exact same page-image and OCR formats. A
separate order CSV (``old|supplement,page``) decides how the original pages
and the supplementary pages are interleaved into the new volume.
"""

from __future__ import annotations

import csv
import io
import os
import re
from dataclasses import dataclass
from typing import Any, BinaryIO, Dict, List, Optional, Set, Tuple

from PIL import Image

from .redaction import make_rect
from .storage import Page

PAGE_ALIASES = {"page", "page_no", "pageno", "page_num", "pagenum", "p",
                "页号", "页码", "页"}
WORD_ALIASES = {"word", "text", "token", "ocr", "词", "文字"}
XYXY_ALIASES = {"x0", "y0", "x1", "y1"}
XYWH_ALIASES = {"x", "y", "width", "height", "w", "h"}

SOURCE_ALIASES = {"source", "kind", "origin", "from", "type", "来源", "类型"}
OLD_SOURCE_VALUES = {"old", "original", "legacy", "existing", "o", "1",
                     "旧", "旧页", "原页", "原册"}
SUPPLEMENT_SOURCE_VALUES = {"supplement", "supp", "new", "added", "insert",
                            "s", "2", "补", "补页", "补扫", "补扫页"}

_NUMBER_RE = re.compile(r"(\d+)")

OLD = "old"
SUPPLEMENT = "supplement"


class UploadError(ValueError):
    """Raised when uploaded files do not satisfy the required format."""


@dataclass
class StagedUpload:
    """One validated page image + OCR words, still only in memory."""

    page_no: int
    filename: str
    width: int
    height: int
    blob: bytes
    words: List[Dict[str, Any]]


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


def _stage_images(
    images: List[Tuple[str, BinaryIO]],
    words_by_page: Dict[int, List[Dict[str, Any]]],
) -> List[StagedUpload]:
    """Validate PNG blobs + OCR words into memory, before any disk write."""
    staged: List[StagedUpload] = []
    seen_pages: Set[int] = set()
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
        staged.append(
            StagedUpload(
                page_no=page_no,
                filename=filename,
                width=width,
                height=height,
                blob=blob,
                words=[],
            )
        )

    missing_images = sorted(set(words_by_page) - seen_pages)
    if missing_images:
        raise UploadError(
            "OCR CSV references pages without an uploaded image: "
            + ", ".join(str(p) for p in missing_images)
        )
    # Pages present as images but absent from the OCR CSV are allowed (an
    # image-only page is useful for supplements); it simply has no words.

    validated: List[StagedUpload] = []
    for item in staged:
        words = []
        for idx, word in enumerate(words_by_page.get(item.page_no, []), start=1):
            rect = word["rect"]
            if (
                rect["x0"] < 0
                or rect["y0"] < 0
                or rect["x1"] > item.width
                or rect["y1"] > item.height
            ):
                raise UploadError(
                    f"page {item.page_no}: word box {word['text']!r} "
                    f"{rect} lies outside the {item.width}x{item.height} image"
                )
            words.append(
                {
                    "id": f"p{item.page_no}-w{idx:04d}",
                    "text": word["text"],
                    "rect": rect,
                }
            )
        item.words = words
        validated.append(item)
    return validated


def _write_staged(staged: List[StagedUpload], page_dir: str) -> List[Page]:
    os.makedirs(page_dir, exist_ok=True)
    pages: List[Page] = []
    for item in staged:
        dest = os.path.join(page_dir, f"page_{item.page_no:04d}.png")
        with open(dest, "wb") as fh:
            fh.write(item.blob)
        pages.append(
            Page(
                page_no=item.page_no,
                image_path=dest,
                width=item.width,
                height=item.height,
                words=item.words,
            )
        )
    return pages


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
    staged = _stage_images(images, words_by_page)
    return {p.page_no: p for p in _write_staged(staged, page_dir)}


def stage_supplement_pages(
    images: List[Tuple[str, BinaryIO]],
    csv_stream: BinaryIO,
) -> List[StagedUpload]:
    """Validate supplement PNGs + their own OCR CSV without writing them.

    The supplement OCR CSV is validated just like a primary OCR CSV; the
    resulting words are validated against each supplement image's size.
    """
    if not images:
        raise UploadError("please upload at least one supplement PNG page image")
    words_by_page = parse_ocr_csv(csv_stream)
    return _stage_images(images, words_by_page)


def write_supplement_pages(
    staged: List[StagedUpload], page_dir: str
) -> List[Page]:
    """Persist already-validated supplement pages into a fresh directory."""
    return _write_staged(staged, page_dir)


def _norm_source(value: str) -> str:
    v = _norm_header(value)
    if v in OLD_SOURCE_VALUES:
        return OLD
    if v in SUPPLEMENT_SOURCE_VALUES:
        return SUPPLEMENT
    raise UploadError(
        f"order CSV: unknown source {value!r} (expected 'old' or 'supplement')"
    )


def parse_order_csv(stream: BinaryIO) -> List[Tuple[str, int]]:
    """Parse the order CSV into ``[(source, source_page_no), ...]``.

    Each row is ``source,page`` where ``source`` is ``old`` or ``supplement``
    and ``page`` is that page's number within its own source. Both header
    (``source,page``) and headerless layouts are accepted. The list order is
    the new volume order; duplicate rows are rejected here and completeness
    is checked later against the actual page sets.
    """
    text = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")
    reader = csv.reader(text)
    rows = [row for row in reader if row and any(cell.strip() for cell in row)]
    if not rows:
        raise UploadError("order CSV is empty")

    first = [_norm_header(c) for c in rows[0]]
    has_header = SOURCE_ALIASES & set(first) and PAGE_ALIASES & set(first)
    if has_header:
        try:
            source_idx = next(i for i, h in enumerate(first) if h in SOURCE_ALIASES)
            page_idx = next(i for i, h in enumerate(first) if h in PAGE_ALIASES)
        except StopIteration as exc:  # pragma: no cover - guarded above
            raise UploadError("order CSV header must contain source and page") from exc
        data_rows = rows[1:]
        start_line = 2
    else:
        if len(first) != 2:
            raise UploadError(
                "headerless order CSV rows must have exactly 2 columns: source,page"
            )
        source_idx, page_idx = 0, 1
        data_rows = rows
        start_line = 1

    if not data_rows:
        raise UploadError("order CSV contains no rows")

    order: List[Tuple[str, int]] = []
    seen: Set[Tuple[str, int]] = set()
    for line_no, raw in enumerate(data_rows, start=start_line):
        if len(raw) < 2:
            raise UploadError(f"order CSV line {line_no}: expected 2 columns, got {len(raw)}")
        source = _norm_source(raw[source_idx])
        try:
            page_no = int(raw[page_idx].strip())
        except (ValueError, IndexError) as exc:
            raise UploadError(
                f"order CSV line {line_no}: page must be an integer"
            ) from exc
        if page_no < 1:
            raise UploadError(f"order CSV line {line_no}: page number must be >= 1")
        key = (source, page_no)
        if key in seen:
            raise UploadError(
                f"order CSV line {line_no}: duplicate entry {source} page {page_no}"
            )
        seen.add(key)
        order.append(key)
    return order
