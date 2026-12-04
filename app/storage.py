"""In-memory document store plus on-disk data directory management.

Documents, manual redaction rectangles and export jobs live in memory;
uploaded page images and produced PDFs live under ``DATA_DIR``. A single
background thread per export job does the rendering, so the web UI stays
editable while an export runs. Every export first takes a *snapshot* of the
document's markers under the document lock and then renders from that
snapshot -- edits made after the export started never leak into the PDF.

Page identity
-------------
A ``Page`` object owns one physical scanned image plus its OCR words and
manual markers. ``page_id`` is stable for the life of the page and never
changes; ``page_no`` is only its current position in the volume and is
reassigned when a supplement/reorder swap replaces the volume. Reusing the
same ``Page`` objects across a swap is what keeps saved markers attached to
the image the archivist actually drew them on.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .redaction import clip_rect, compute_closure


class StalePageError(ValueError):
    """The client refers to an image/version it can no longer identify."""


@dataclass
class Page:
    page_no: int
    image_path: str
    width: int
    height: int
    # Stable identity: survives reorder/supplement swaps.
    page_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # "old" (came with the original volume) or "supplement" (inserted later).
    kind: str = "old"
    # word: {"id", "text", "rect": {x0,y0,x1,y1}}
    words: List[Dict[str, Any]] = field(default_factory=list)
    # manual marker: {"id", "rect": {...}}
    rects: List[Dict[str, Any]] = field(default_factory=list)

    def state(self, volume_revision: Optional[int] = None) -> Dict[str, Any]:
        closure = compute_closure([r["rect"] for r in self.rects], self.words)
        payload = {
            "page_no": self.page_no,
            "page_id": self.page_id,
            "kind": self.kind,
            "width": self.width,
            "height": self.height,
            "words": self.words,
            "manual_rects": self.rects,
            "covered_word_ids": sorted(closure["covered_word_ids"]),
            "effective_rects": closure["effective_rects"],
        }
        if volume_revision is not None:
            payload["volume_revision"] = volume_revision
        return payload


@dataclass
class ExportJob:
    id: str
    doc_id: str
    status: str = "pending"  # pending -> running -> done / error
    error: Optional[str] = None
    file_name: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    # human-readable summary of the snapshot the job renders
    snapshot_summary: Optional[Dict[str, Any]] = None

    def state(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "error": self.error,
            "file_name": self.file_name,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "snapshot_summary": self.snapshot_summary,
        }


@dataclass
class Document:
    id: str
    title: str
    created_at: float
    pages: Dict[int, Page]
    jobs: Dict[str, ExportJob] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)
    # Bumped exactly once per committed volume swap. Clients send the
    # revision they were looking at; a mismatch means their tab is stale.
    volume_revision: int = 0
    # Number of supplement pages carried by the current volume.
    supplement_count: int = 0

    def page_numbers(self) -> List[int]:
        return sorted(self.pages)

    def page_by_id(self, page_id: str) -> Optional[Page]:
        for page in self.pages.values():
            if page.page_id == page_id:
                return page
        return None

    def page_states(self) -> Dict[str, Dict[str, Any]]:
        return {
            str(n): self.pages[n].state(self.volume_revision)
            for n in self.page_numbers()
        }

    def snapshot(self) -> List[Dict[str, Any]]:
        """Deep copy of everything an export needs, taken under the lock."""
        snap: List[Dict[str, Any]] = []
        for page_no in self.page_numbers():
            page = self.pages[page_no]
            snap.append(
                {
                    "page_no": page.page_no,
                    "page_id": page.page_id,
                    "image_path": page.image_path,
                    "width": page.width,
                    "height": page.height,
                    "words": [
                        {
                            "id": w["id"],
                            "text": w["text"],
                            "rect": dict(w["rect"]),
                        }
                        for w in page.words
                    ],
                    "manual_rects": [
                        {"id": r["id"], "rect": dict(r["rect"])} for r in page.rects
                    ],
                }
            )
        return snap


class Store:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self._docs: Dict[str, Document] = {}
        self._lock = threading.Lock()

    # -- documents ---------------------------------------------------------
    def create_document(
        self, title: str, pages: Dict[int, Page], doc_id: Optional[str] = None
    ) -> Document:
        doc_id = doc_id or uuid.uuid4().hex
        doc = Document(
            id=doc_id,
            title=title or f"document-{doc_id[:8]}",
            created_at=time.time(),
            pages=pages,
        )
        os.makedirs(self.doc_dir(doc_id), exist_ok=True)
        os.makedirs(self.export_dir(doc_id), exist_ok=True)
        with self._lock:
            if doc_id in self._docs:
                raise KeyError(f"document id {doc_id} already exists")
            self._docs[doc_id] = doc
        return doc

    def get_document(self, doc_id: str) -> Document:
        with self._lock:
            doc = self._docs.get(doc_id)
        if doc is None:
            raise KeyError(doc_id)
        return doc

    def list_documents(self) -> List[Dict[str, Any]]:
        with self._lock:
            docs = list(self._docs.values())
        return [
            {
                "id": d.id,
                "title": d.title,
                "created_at": d.created_at,
                "page_count": len(d.pages),
            }
            for d in sorted(docs, key=lambda d: d.created_at, reverse=True)
        ]

    # -- manual markers ----------------------------------------------------
    def _resolve_page(
        self,
        doc: Document,
        page_no: Optional[int],
        page_id: Optional[str],
        volume_revision: Optional[int],
    ) -> Page:
        """Resolve the page a stale-or-fresh tab meant to edit.

        A client that knows its ``page_id`` always resolves by identity: after
        a swap the same physical image may have a different ``page_no``, but
        its markers still belong to it. If the client sends a ``page_no``
        without a ``page_id`` and the volume was reordered underneath it
        (``volume_revision`` changed or page ``page_no`` now points at a
        different page), the reference is ambiguous -> ``StalePageError`` so
        the UI can ask the user to reopen the page.
        """
        if page_id:
            page = doc.page_by_id(page_id)
            if page is None:
                raise StalePageError(
                    "this page is no longer part of the document; reopen the page"
                )
            return page
        if page_no is None:
            raise KeyError("page number is required")
        page = doc.pages.get(page_no)
        if page is None:
            raise KeyError(f"page {page_no} does not exist")
        # A caller that names neither a page nor a volume version cannot be
        # tied to any particular image once the volume has ever been swapped.
        if volume_revision is None and doc.volume_revision != 0:
            raise StalePageError(
                "the volume changed since this page was opened "
                "(reorder/supplement); reopen the page"
            )
        if volume_revision is not None and volume_revision != doc.volume_revision:
            raise StalePageError(
                "the volume changed since this page was opened "
                "(reorder/supplement); reopen the page"
            )
        return page

    def add_rect(
        self,
        doc: Document,
        page_no: Optional[int],
        rect: Dict[str, float],
        page_id: Optional[str] = None,
        volume_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        with doc.lock:
            page = self._resolve_page(doc, page_no, page_id, volume_revision)
            clipped = clip_rect(rect, page.width, page.height)
            marker = {"id": uuid.uuid4().hex, "rect": clipped}
            page.rects.append(marker)
            return page.state(doc.volume_revision)

    def delete_rect(
        self,
        doc: Document,
        rect_id: str,
        page_id: Optional[str] = None,
        volume_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        with doc.lock:
            page = None
            if page_id:
                page = doc.page_by_id(page_id)
            if page is not None:
                for idx, marker in enumerate(page.rects):
                    if marker["id"] == rect_id:
                        del page.rects[idx]
                        return page.state(doc.volume_revision)
                raise KeyError(f"rect {rect_id} does not exist on this page")
            # Legacy callers without a page_id: fall back to a global scan,
            # but refuse if the volume was reordered since they loaded.
            if volume_revision is not None and volume_revision != doc.volume_revision:
                raise StalePageError(
                    "the volume changed since this page was opened "
                    "(reorder/supplement); reopen the page"
                )
            for page_no in self._iter_page_numbers(doc):
                current = doc.pages[page_no]
                for idx, marker in enumerate(current.rects):
                    if marker["id"] == rect_id:
                        del current.rects[idx]
                        return current.state(doc.volume_revision)
        raise KeyError(f"rect {rect_id} does not exist")

    # -- volume swap (supplement / reorder) --------------------------------
    def replace_volume(
        self,
        doc: Document,
        order: List[Tuple[str, int]],
        supplement_pages: List[Page],
        base_revision: Optional[int],
        previous_supplement_ids: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """Atomically install a new page order for the document.

        ``order`` is ``[(source, source_page_no), ...]`` from the order CSV.
        Every original page and every supplement page must appear exactly
        once. Original ``Page`` objects (image + OCR + markers) are reused;
        they are only renumbered. Supplement pages are the freshly validated
        ``Page`` objects. Validation must already have happened -- this
        method only checks completeness/consistency and swaps.

        ``base_revision`` is the revision the client's order was computed
        against. If the volume changed in the meantime the swap is refused so
        an order built from an outdated page sequence is never applied.

        ``previous_supplement_ids`` lets pages carried over from an earlier
        swap keep their ``supplement`` kind, so ``supplement_count`` reports
        the total number of supplements in the volume (not just newly added
        ones). Pages absent from it and not newly uploaded fall back to the
        ``old`` kind that they already carry.
        """
        previous_supplement_ids = previous_supplement_ids or set()
        with doc.lock:
            if base_revision is not None and base_revision != doc.volume_revision:
                raise StalePageError(
                    "the volume changed while the order was being prepared; "
                    "reopen the page and submit the order again"
                )

            old_pages: Dict[int, Page] = dict(doc.pages)
            supplements: Dict[int, Page] = {p.page_no: p for p in supplement_pages}
            if len(supplements) != len(supplement_pages):
                raise ValueError("supplement page numbers must be unique")

            seen_old: Set[int] = set()
            seen_supp: Set[int] = set()
            for source, src_no in order:
                if source == "old":
                    if src_no not in old_pages:
                        raise ValueError(
                            f"order CSV references old page {src_no}, which "
                            "does not exist in the current volume"
                        )
                    if src_no in seen_old:
                        raise ValueError(f"old page {src_no} appears more than once")
                    seen_old.add(src_no)
                elif source == "supplement":
                    if src_no not in supplements:
                        raise ValueError(
                            f"order CSV references supplement page {src_no}, "
                            "which was not uploaded"
                        )
                    if src_no in seen_supp:
                        raise ValueError(
                            f"supplement page {src_no} appears more than once"
                        )
                    seen_supp.add(src_no)
                else:  # pragma: no cover - parser guarantees this
                    raise ValueError(f"unknown source {source!r}")

            missing_old = sorted(set(old_pages) - seen_old)
            if missing_old:
                raise ValueError(
                    "order CSV is missing old pages: "
                    + ", ".join(str(n) for n in missing_old)
                )
            missing_supp = sorted(set(supplements) - seen_supp)
            if missing_supp:
                raise ValueError(
                    "order CSV is missing supplement pages: "
                    + ", ".join(str(n) for n in missing_supp)
                )

            new_pages: Dict[int, Page] = {}
            for new_no, (source, src_no) in enumerate(order, start=1):
                if source == "old":
                    page = old_pages[src_no]
                    if page.page_id in previous_supplement_ids:
                        page.kind = "supplement"
                else:
                    page = supplements[src_no]
                    page.kind = "supplement"
                page.page_no = new_no
                new_pages[new_no] = page

            doc.pages = new_pages
            doc.supplement_count = sum(
                1 for p in new_pages.values() if p.kind == "supplement"
            )
            doc.volume_revision += 1
            return {
                "volume_revision": doc.volume_revision,
                "page_numbers": doc.page_numbers(),
                "supplement_count": doc.supplement_count,
                "pages": [
                    {
                        "page_no": p.page_no,
                        "page_id": p.page_id,
                        "kind": p.kind,
                        "manual_rect_count": len(p.rects),
                        "word_count": len(p.words),
                    }
                    for p in (new_pages[n] for n in sorted(new_pages))
                ],
            }

    # -- export jobs -------------------------------------------------------
    def add_job(self, doc: Document, job: ExportJob) -> None:
        with doc.lock:
            doc.jobs[job.id] = job

    def get_job(self, doc: Document, job_id: str) -> ExportJob:
        with doc.lock:
            job = doc.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    def list_jobs(self, doc: Document) -> List[Dict[str, Any]]:
        with doc.lock:
            jobs = list(doc.jobs.values())
        return [j.state() for j in sorted(jobs, key=lambda j: j.created_at, reverse=True)]

    def export_pdf_path(self, doc_id: str, job_id: str) -> str:
        return os.path.join(self.export_dir(doc_id), f"{job_id}.pdf")

    def temp_pdf_path(self, doc_id: str, job_id: str) -> str:
        return os.path.join(self.export_dir(doc_id), f"{job_id}.pdf.tmp")

    # -- directories -------------------------------------------------------
    def doc_dir(self, doc_id: str) -> str:
        return os.path.join(self.data_dir, doc_id)

    def page_dir(self, doc_id: str) -> str:
        return os.path.join(self.doc_dir(doc_id), "pages")

    def export_dir(self, doc_id: str) -> str:
        return os.path.join(self.doc_dir(doc_id), "exports")

    @staticmethod
    def _iter_page_numbers(doc: Document):
        return sorted(doc.pages)
