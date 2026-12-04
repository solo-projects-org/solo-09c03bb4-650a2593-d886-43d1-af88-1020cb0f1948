"""In-memory document store plus on-disk data directory management.

Documents, manual redaction rectangles and export jobs live in memory;
uploaded page images and produced PDFs live under ``DATA_DIR``. A single
background thread per export job does the rendering, so the web UI stays
editable while an export runs. Every export first takes a *snapshot* of the
document's markers under the document lock and then renders from that
snapshot -- edits made after the export started never leak into the PDF.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .redaction import clip_rect, compute_closure


@dataclass
class Page:
    page_no: int
    image_path: str
    width: int
    height: int
    # word: {"id", "text", "rect": {x0,y0,x1,y1}}
    words: List[Dict[str, Any]] = field(default_factory=list)
    # manual marker: {"id", "rect": {...}}
    rects: List[Dict[str, Any]] = field(default_factory=list)

    def state(self) -> Dict[str, Any]:
        closure = compute_closure([r["rect"] for r in self.rects], self.words)
        return {
            "page_no": self.page_no,
            "width": self.width,
            "height": self.height,
            "words": self.words,
            "manual_rects": self.rects,
            "covered_word_ids": sorted(closure["covered_word_ids"]),
            "effective_rects": closure["effective_rects"],
        }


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

    def page_numbers(self) -> List[int]:
        return sorted(self.pages)

    def snapshot(self) -> List[Dict[str, Any]]:
        """Deep copy of everything an export needs, taken under the lock."""
        snap: List[Dict[str, Any]] = []
        for page_no in self.page_numbers():
            page = self.pages[page_no]
            snap.append(
                {
                    "page_no": page.page_no,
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
    def add_rect(
        self, doc: Document, page_no: int, rect: Dict[str, float]
    ) -> Dict[str, Any]:
        with doc.lock:
            page = doc.pages.get(page_no)
            if page is None:
                raise KeyError(f"page {page_no} does not exist")
            clipped = clip_rect(rect, page.width, page.height)
            marker = {"id": uuid.uuid4().hex, "rect": clipped}
            page.rects.append(marker)
            return page.state()

    def delete_rect(self, doc: Document, rect_id: str) -> Dict[str, Any]:
        with doc.lock:
            for page_no in self._iter_page_numbers(doc):
                page = doc.pages[page_no]
                for idx, marker in enumerate(page.rects):
                    if marker["id"] == rect_id:
                        del page.rects[idx]
                        # recompute from the remaining markers
                        return page.state()
        raise KeyError(f"rect {rect_id} does not exist")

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
