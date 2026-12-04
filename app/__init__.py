"""Flask web application: upload, redaction editing and PDF export."""

from __future__ import annotations

import os
from typing import Any, Dict

from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from datetime import datetime

from .jobs import start_export_job
from .parsing import UploadError, save_pages
from .redaction import make_rect
from .storage import Store


def create_app(data_dir: str | None = None) -> Flask:
    app = Flask(__name__)

    @app.template_filter("datetime_filter")
    def _format_ts(value):
        try:
            return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            return ""

    app.config["MAX_CONTENT_LENGTH"] = int(
        os.environ.get("MAX_UPLOAD_MB", "200")
    ) * 1024 * 1024
    store = Store(data_dir or os.environ.get("DATA_DIR", "/data"))
    app.extensions["store"] = store

    def err(message: str, status: int = 400):
        return jsonify({"error": message}), status

    def get_doc_or_404(doc_id: str):
        try:
            return store.get_document(doc_id)
        except KeyError:
            abort(404)

    # -- pages -------------------------------------------------------------
    @app.get("/")
    def index():
        return render_template("index.html", documents=store.list_documents())

    @app.post("/documents")
    def create_document():
        title = (request.form.get("title") or "").strip()
        image_files = request.files.getlist("pages")
        csv_file = request.files.get("ocr_csv")
        if csv_file is None or not csv_file.filename:
            return redirect(url_for("index", error="an OCR CSV file is required"))
        try:
            doc = _create_from_uploads(store, title, image_files, csv_file)
        except UploadError as exc:
            return redirect(url_for("index", error=str(exc)))
        except Exception as exc:  # noqa: BLE001
            app.logger.exception("upload failed")
            return redirect(url_for("index", error=f"unexpected failure: {exc}"))
        return redirect(url_for("editor", doc_id=doc.id))

    @app.get("/documents/<doc_id>")
    def editor(doc_id: str):
        doc = get_doc_or_404(doc_id)
        with doc.lock:
            page_numbers = doc.page_numbers()
        return render_template("editor.html", doc=doc, page_numbers=page_numbers)

    # -- JSON API ----------------------------------------------------------
    @app.get("/api/documents/<doc_id>")
    def api_document(doc_id: str):
        doc = get_doc_or_404(doc_id)
        with doc.lock:
            payload = {
                "id": doc.id,
                "title": doc.title,
                "page_numbers": doc.page_numbers(),
                "pages": {str(n): doc.pages[n].state() for n in doc.page_numbers()},
            }
        return jsonify(payload)

    @app.get("/api/documents/<doc_id>/pages/<int:page_no>")
    def api_page(doc_id: str, page_no: int):
        doc = get_doc_or_404(doc_id)
        with doc.lock:
            page = doc.pages.get(page_no)
            if page is None:
                abort(404)
            return jsonify(page.state())

    @app.post("/api/documents/<doc_id>/pages/<int:page_no>/rects")
    def api_add_rect(doc_id: str, page_no: int):
        doc = get_doc_or_404(doc_id)
        body: Dict[str, Any] = request.get_json(silent=True) or {}
        try:
            rect = make_rect(
                body["x0"], body["y0"], body["x1"], body["y1"]
            )
        except KeyError as exc:
            return err(f"missing coordinate: {exc}")
        except (TypeError, ValueError) as exc:
            return err(f"invalid rectangle: {exc}")
        try:
            with doc.lock:
                state = store.add_rect(doc, page_no, rect)
        except KeyError:
            abort(404)
        except ValueError as exc:
            return err(str(exc))
        return jsonify(state)

    @app.delete("/api/documents/<doc_id>/rects/<rect_id>")
    def api_delete_rect(doc_id: str, rect_id: str):
        doc = get_doc_or_404(doc_id)
        try:
            with doc.lock:
                state = store.delete_rect(doc, rect_id)
        except KeyError:
            abort(404)
        return jsonify(state)

    @app.get("/api/documents/<doc_id>/jobs")
    def api_jobs(doc_id: str):
        doc = get_doc_or_404(doc_id)
        return jsonify({"jobs": store.list_jobs(doc)})

    @app.post("/api/documents/<doc_id>/exports")
    def api_create_export(doc_id: str):
        doc = get_doc_or_404(doc_id)
        job = start_export_job(store, doc)
        return jsonify(job.state()), 202

    @app.get("/api/documents/<doc_id>/jobs/<job_id>")
    def api_job(doc_id: str, job_id: str):
        doc = get_doc_or_404(doc_id)
        try:
            return jsonify(store.get_job(doc, job_id).state())
        except KeyError:
            abort(404)

    @app.get("/api/documents/<doc_id>/jobs/<job_id>/download")
    def api_download(doc_id: str, job_id: str):
        doc = get_doc_or_404(doc_id)
        try:
            job = store.get_job(doc, job_id)
        except KeyError:
            abort(404)
        if job.status != "done":
            abort(409, description=f"job is {job.status}")
        path = store.export_pdf_path(doc.id, job.id)
        if not os.path.exists(path):
            abort(404, description="export file is missing")
        download_name = job.file_name or f"{doc.id}.pdf"
        return send_file(path, as_attachment=True, download_name=download_name)

    @app.get("/api/documents/<doc_id>/pages/<int:page_no>/image")
    def api_page_image(doc_id: str, page_no: int):
        doc = get_doc_or_404(doc_id)
        with doc.lock:
            page = doc.pages.get(page_no)
            if page is None:
                abort(404)
            path = page.image_path
        return send_file(path, mimetype="image/png")

    @app.errorhandler(413)
    def too_large(_exc):
        return err("upload exceeds MAX_UPLOAD_MB", 413)

    return app


def _create_from_uploads(store, title, image_files, csv_file):
    # Reserve the document id up-front so validated images land in their
    # final directory. save_pages raises before writing if any input is bad.
    import uuid

    doc_id = uuid.uuid4().hex
    page_dir = store.page_dir(doc_id)
    pages = save_pages(
        [(f.filename, f.stream) for f in image_files if f and f.filename],
        csv_file.stream,
        page_dir,
    )
    return store.create_document(title, pages, doc_id=doc_id)
