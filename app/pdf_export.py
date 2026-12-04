"""Searchable PDF export with pixel-level redaction via PyMuPDF.

Pipeline per page
-----------------
1. Insert the page PNG as a full-page image (the page size equals the image
   size in PDF points, so pixel and point coordinates coincide 1:1).
2. Add one redaction annotation per *effective* rectangle (manual markers
   plus every whole word box pulled in by the closure). PyMuPDF merges
   overlapping redactions itself.
3. ``apply_redactions`` paints the black rectangles into the page's pixel
   content. This happens **before** any text is added, so redaction can never
   remove text-layer words.
4. Insert each *uncovered* word as invisible (render mode 3) text at its OCR
   box. Covered words never enter the text layer, so they cannot be found by
   copy/paste or search.

The PDF is fully written to ``tmp_path`` and only renamed to ``out_path``
after the file closes without error: a failed export never leaves a partial
PDF at the download path.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Mapping, Sequence

import pymupdf

from .redaction import EPS, compute_closure


def _insert_invisible_text(
    page: "pymupdf.Page", rect: Mapping[float, float], text: str
) -> bool:
    """Insert one word as invisible (render-mode 3) text inside ``rect``.

    Returns ``True`` on success. The font size is chosen from the box height
    and shrunk until the text fits the box width.
    """
    clip = pymupdf.Rect(
        rect["x0"], rect["y0"], rect["x1"], rect["y1"]
    )
    box_h = max(clip.height, EPS)
    box_w = max(clip.width, EPS)
    fontsize = box_h * 0.8
    for _ in range(12):
        if fontsize <= 0.5:
            break
        rc = page.insert_textbox(
            clip,
            text,
            fontsize=fontsize,
            fontname="helv",
            color=(0, 0, 0),
            fill_opacity=0.0,
            render_mode=3,  # invisible text: searchable, never painted
            align=pymupdf.TEXT_ALIGN_LEFT,
        )
        if rc >= 0:
            return True
        fontsize *= 0.85
    # Last resort: place the word at the box origin, still invisible.
    try:
        page.insert_text(
            (clip.x0, max(clip.y1 - box_h * 0.2, box_h * 0.2)),
            text,
            fontsize=min(box_h * 0.7, box_w / max(len(text), 1) * 1.4),
            fontname="helv",
            render_mode=3,
            color=(0, 0, 0),
        )
        return True
    except Exception:
        return False


def export_pdf(snapshot: Sequence[Mapping[str, Any]], tmp_path: str, out_path: str) -> Dict[str, Any]:
    """Render a snapshot (as produced by ``Document.snapshot``) to a PDF.

    Raises on failure; only ``tmp_path`` may exist after a failure, never a
    partial ``out_path``. On success ``tmp_path`` is atomically renamed.
    """
    if not snapshot:
        raise ValueError("snapshot contains no pages")

    doc = pymupdf.open()
    total_words = 0
    total_covered = 0
    total_redactions = 0
    try:
        for item in snapshot:
            width, height = int(item["width"]), int(item["height"])
            page = doc.new_page(width=width, height=height)
            page.insert_image(pymupdf.Rect(0, 0, width, height), filename=item["image_path"])

            closure = compute_closure(
                [r["rect"] for r in item["manual_rects"]], item["words"]
            )
            covered_ids = closure["covered_word_ids"]
            total_words += len(item["words"])
            total_covered += len(covered_ids)

            for entry in closure["effective_rects"]:
                r = entry["rect"]
                # An explicit black fill is required: PyMuPDF's default
                # redaction appearance leaves the area white otherwise.
                page.add_redact_annot(
                    pymupdf.Rect(r["x0"], r["y0"], r["x1"], r["y1"]),
                    fill=(0, 0, 0),
                )
                total_redactions += 1
            # PIXELS: erase the covered image area in place, then the black
            # redaction fill is painted over it -- pixels are truly gone.
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_PIXELS)

            for word in item["words"]:
                if word["id"] in covered_ids:
                    continue
                _insert_invisible_text(page, word["rect"], word["text"])

        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        doc.save(tmp_path, garbage=4, deflate=True, clean=True)
    finally:
        doc.close()

    os.replace(tmp_path, out_path)
    return {
        "pages": len(snapshot),
        "words": total_words,
        "covered_words": total_covered,
        "redaction_rects": total_redactions,
    }
