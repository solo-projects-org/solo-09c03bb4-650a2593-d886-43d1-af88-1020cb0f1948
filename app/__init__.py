"""Flask web application: upload, redaction editing and PDF export."""

from __future__ import annotations

import os
import shutil
import uuid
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
from .parsing import (
    UploadError,
    parse_order_csv,
    save_pages,
    stage_supplement_pages,
    write_supplement_pages,
)
from .redaction import make_rect
from .storage import StalePageError, Store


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
            volume_revision = doc.volume_revision
            supplement_count = doc.supplement_count
        return render_template(
            "editor.html",
            doc=doc,
            page_numbers=page_numbers,
            volume_revision=volume_revision,
            supplement_count=supplement_count,
        )

    # -- JSON API ----------------------------------------------------------
    @app.get("/api/documents/<doc_id>")
    def api_document(doc_id: str):
        doc = get_doc_or_404(doc_id)
        with doc.lock:
            payload = {
                "id": doc.id,
                "title": doc.title,
                "page_numbers": doc.page_numbers(),
                "volume_revision": doc.volume_revision,
                "supplement_count": doc.supplement_count,
                "pages": doc.page_states(),
            }
        return jsonify(payload)

    @app.get("/api/documents/<doc_id>/pages/<int:page_no>")
    def api_page(doc_id: str, page_no: int):
        doc = get_doc_or_404(doc_id)
        with doc.lock:
            page = doc.pages.get(page_no)
            if page is None:
                abort(404)
            return jsonify(page.state(doc.volume_revision))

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
                state = store.add_rect(
                    doc,
                    page_no,
                    rect,
                    page_id=body.get("page_id"),
                    volume_revision=body.get("volume_revision"),
                )
        except StalePageError as exc:
            return err(str(exc), 409)
        except KeyError:
            abort(404)
        except ValueError as exc:
            return err(str(exc))
        return jsonify(state)

    @app.delete("/api/documents/<doc_id>/rects/<rect_id>")
    def api_delete_rect(doc_id: str, rect_id: str):
        doc = get_doc_or_404(doc_id)
        body: Dict[str, Any] = request.get_json(silent=True) or {}
        try:
            with doc.lock:
                state = store.delete_rect(
                    doc,
                    rect_id,
                    page_id=body.get("page_id"),
                    volume_revision=body.get("volume_revision"),
                )
        except StalePageError as exc:
            return err(str(exc), 409)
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

    @app.get("/api/documents/<doc_id>/page-images/<page_id>")
    def api_page_image_by_id(doc_id: str, page_id: str):
        """Serve a page image by its stable id.

        ``page_id`` never changes across reorder/supplement swaps, so a client
        that fetched page state and then this image always gets the image that
        belongs to the state it rendered -- even if the volume changed in
        between. Caching is allowed because the bytes never change.
        """
        doc = get_doc_or_404(doc_id)
        with doc.lock:
            page = doc.page_by_id(page_id)
            if page is None:
                abort(404)
            path = page.image_path
        return send_file(
            path,
            mimetype="image/png",
            max_age=31536000,
            conditional=True,
        )

    # -- supplement / reorder ----------------------------------------------
    @app.post("/api/documents/<doc_id>/volume")
    def api_replace_volume(doc_id: str):
        """Supplement pages + an order CSV replace the volume's page order.

        Everything is validated before the document lock is taken, so a
        failing upload (missing/duplicate entries, bad image, changed base
        volume, bad OCR) leaves the live volume, its markers and running
        exports completely untouched.
        """
        doc = get_doc_or_404(doc_id)
        image_files = request.files.getlist("supplement_pages")
        ocr_file = request.files.get("supplement_ocr_csv")
        order_file = request.files.get("order_csv")
        if order_file is None or not order_file.filename:
            return err("an order CSV file is required")
        if ocr_file is None or not ocr_file.filename:
            return err("a supplement OCR CSV file is required")
        if not image_files:
            return err("at least one supplement PNG page image is required")

        base_revision_raw = request.form.get("volume_revision")
        if base_revision_raw is None or base_revision_raw == "":
            return err(
                "volume_revision is required (the volume version this order "
                "was prepared against)"
            )
        try:
            base_revision = int(base_revision_raw)
        except ValueError:
            return err("volume_revision must be an integer")

        staging_dir = os.path.join(store.doc_dir(doc.id), f"supplement-{uuid.uuid4().hex}")
        committed = False
        try:
            order = parse_order_csv(order_file.stream)
            staged = stage_supplement_pages(
                [(f.filename, f.stream) for f in image_files if f and f.filename],
                ocr_file.stream,
            )
            # Pre-check completeness against the live volume under the lock
            # *and* against the base revision; the authoritative re-check
            # happens inside replace_volume.
            with doc.lock:
                old_numbers = set(doc.page_numbers())
                current_revision = doc.volume_revision
                current_ids = {
                    n: doc.pages[n].page_id for n in doc.page_numbers()
                }
                previous_supplement_ids = {
                    doc.pages[n].page_id
                    for n in doc.page_numbers()
                    if doc.pages[n].kind == "supplement"
                }
            if base_revision != current_revision:
                return err(
                    "the volume changed while this supplement was being "
                    "prepared; reopen the page and resubmit", 409
                )
            _check_order_completeness(order, old_numbers, [p.page_no for p in staged])

            # Write supplement images only after all validation passed.
            new_pages = write_supplement_pages(staged, staging_dir)
            for page in new_pages:
                page.kind = "supplement"
            # Capture the base page numbering right before committing; the
            # client's order CSV refers to *these* numbers.
            with doc.lock:
                current_ids_now = {
                    n: doc.pages[n].page_id for n in doc.page_numbers()
                }
                if doc.volume_revision != current_revision or current_ids_now != current_ids:
                    return err(
                        "the volume changed while this supplement was being "
                        "prepared; reopen the page and resubmit", 409
                    )
                result = store.replace_volume(
                    doc, order, new_pages, base_revision=base_revision,
                    previous_supplement_ids=previous_supplement_ids,
                )
                committed = True
        except UploadError as exc:
            return err(str(exc))
        except StalePageError as exc:
            return err(str(exc), 409)
        except ValueError as exc:
            return err(str(exc))
        finally:
            if not committed:
                shutil.rmtree(staging_dir, ignore_errors=True)
        return jsonify(result)

    @app.errorhandler(413)
    def too_large(_exc):
        return err("upload exceeds MAX_UPLOAD_MB", 413)

    return app


def _check_order_completeness(
    order, old_numbers, supplement_numbers
) -> None:
    """Fast, lock-free completeness check used before writing any images."""
    seen_old = {src for source, src in order if source == "old"}
    seen_supp = {src for source, src in order if source == "supplement"}
    unknown_old = sorted(seen_old - old_numbers)
    if unknown_old:
        raise UploadError(
            "order CSV references old pages that do not exist: "
            + ", ".join(str(n) for n in unknown_old)
        )
    missing_old = sorted(old_numbers - seen_old)
    if missing_old:
        raise UploadError(
            "order CSV is missing old pages: "
            + ", ".join(str(n) for n in missing_old)
        )
    unknown_supp = sorted(seen_supp - set(supplement_numbers))
    if unknown_supp:
        raise UploadError(
            "order CSV references supplement pages that were not uploaded: "
            + ", ".join(str(n) for n in unknown_supp)
        )
    missing_supp = sorted(set(supplement_numbers) - seen_supp)
    if missing_supp:
        raise UploadError(
            "order CSV is missing supplement pages: "
            + ", ".join(str(n) for n in missing_supp)
        )


def _create_from_uploads(store, title, image_files, csv_file):
    # Reserve the document id up-front so validated images land in their
    # final directory. save_pages raises before writing if any input is bad.
    doc_id = uuid.uuid4().hex
    page_dir = store.page_dir(doc_id)
    pages = save_pages(
        [(f.filename, f.stream) for f in image_files if f and f.filename],
        csv_file.stream,
        page_dir,
    )
    return store.create_document(title, pages, doc_id=doc_id)
