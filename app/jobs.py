"""Background export job runner.

A job renders an immutable snapshot: the snapshot is taken while holding the
document lock, then the lock is released and rendering runs in a worker
thread. Edits made afterwards update the live document but never affect the
running job. On failure the temporary file is removed and the job is marked
``error`` -- no partial PDF is ever exposed at the download path, while the
live editing state is untouched.
"""

from __future__ import annotations

import os
import threading
import time
import traceback
import uuid
from typing import Any, Dict, List

from .pdf_export import export_pdf
from .storage import Document, ExportJob, Store


def _snapshot_summary(snapshot: List[Dict[str, Any]]) -> Dict[str, Any]:
    pages = []
    for item in snapshot:
        pages.append(
            {
                "page_no": item["page_no"],
                "manual_rect_count": len(item["manual_rects"]),
                "word_count": len(item["words"]),
            }
        )
    return {
        "pages": pages,
        "manual_rect_total": sum(p["manual_rect_count"] for p in pages),
        "word_total": sum(p["word_count"] for p in pages),
    }


def start_export_job(store: Store, doc: Document) -> ExportJob:
    """Register a job from the current state and spawn its worker thread."""
    job = ExportJob(id=uuid.uuid4().hex, doc_id=doc.id)
    with doc.lock:
        snapshot = doc.snapshot()
        job.snapshot_summary = _snapshot_summary(snapshot)
        store.add_job(doc, job)

    thread = threading.Thread(
        target=_run,
        name=f"export-{doc.id[:8]}-{job.id[:8]}",
        args=(store, doc, job, snapshot),
        daemon=True,
    )
    thread.start()
    return job


def _run(store: Store, doc: Document, job: ExportJob, snapshot: List[Dict[str, Any]]) -> None:
    job.status = "running"
    job.started_at = time.time()
    tmp_path = store.temp_pdf_path(doc.id, job.id)
    out_path = store.export_pdf_path(doc.id, job.id)
    try:
        export_pdf(snapshot, tmp_path, out_path)
        with doc.lock:
            job.status = "done"
            job.file_name = f"{doc.title or doc.id}.pdf"
    except Exception as exc:  # noqa: BLE001 - surfaced through job state
        traceback.print_exc()
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        with doc.lock:
            job.status = "error"
            job.error = f"{type(exc).__name__}: {exc}"
    finally:
        job.finished_at = time.time()
