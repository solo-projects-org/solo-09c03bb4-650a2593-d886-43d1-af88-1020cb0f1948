"""End-to-end tests: HTTP API, closure behavior and PDF contents.

Verified against real PyMuPDF output:

* covered words disappear from the PDF text layer;
* uncovered words remain searchable;
* the covered image region is actually painted black in the pixels;
* an export started before an edit renders the pre-edit snapshot while the
  edit stays in the live document;
* a failed export leaves no downloadable file and the markers are untouched.
"""

import os
import sys
import tempfile
import time

import pymupdf
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402


# -- fixtures ---------------------------------------------------------------

def make_png(path, w=400, h=200):
    Image.new("RGB", (w, h), "white").save(path, format="PNG")


def make_csv(path):
    # Two adjacent words that overlap each other, plus a distant one.
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("page,word,x0,y0,x1,y1\n")
        fh.write("1,ALPHA,10,10,90,40\n")
        fh.write("1,BETA,80,10,150,40\n")   # overlaps ALPHA (80..90)
        fh.write("1,GAMMA,300,150,380,185\n")


def new_client():
    tmp = tempfile.mkdtemp()
    img = os.path.join(tmp, "page_1.png")
    csv = os.path.join(tmp, "ocr.csv")
    make_png(img)
    make_csv(csv)
    app = create_app(data_dir=os.path.join(tmp, "data"))
    client = app.test_client()
    with open(img, "rb") as a, open(csv, "rb") as b:
        resp = client.post(
            "/documents",
            data={
                "title": "memo",
                "pages": [(a, "page_1.png")],
                "ocr_csv": [(b, "ocr.csv")],
            },
            content_type="multipart/form-data",
            follow_redirects=False,
        )
    assert resp.status_code in (302, 303), resp.data
    doc_id = resp.headers["Location"].rstrip("/").split("/")[-1]
    return client, doc_id, tmp


def wait_job(client, doc_id, job_id, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/documents/{doc_id}/jobs/{job_id}")
        job = r.get_json()
        if job["status"] in ("done", "error"):
            return job
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def pdf_word_set(pdf_path):
    doc = pymupdf.open(pdf_path)
    words = []
    for page in doc:
        words.extend(w[4] for w in page.get_text("words"))
    return set(words), doc


# -- tests ------------------------------------------------------------------

def test_full_flow_draw_delete_download():
    client, doc_id, tmp = new_client()

    # Initially nothing is covered.
    state = client.get(f"/api/documents/{doc_id}/pages/1").get_json()
    assert state["covered_word_ids"] == []

    # A small box overlapping ALPHA's corner must cover all of ALPHA and,
    # because BETA's box overlaps ALPHA's, BETA as well (chain closure).
    r = client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 5, "y0": 15, "x1": 20, "y1": 35},
    )
    assert r.status_code == 200
    state = r.get_json()
    assert set(state["covered_word_ids"]) == {"p1-w0001", "p1-w0002"}
    manual_id = state["manual_rects"][0]["id"]

    # GAMMA is untouched and must remain the only text-layer word.
    job = client.post(f"/api/documents/{doc_id}/exports").get_json()
    assert job["status"] in ("pending", "running")
    finished = wait_job(client, doc_id, job["id"])
    assert finished["status"] == "done", finished.get("error")

    dl = client.get(f"/api/documents/{doc_id}/jobs/{job['id']}/download")
    assert dl.status_code == 200
    assert dl.headers["Content-Type"] == "application/pdf"
    pdf_path = os.path.join(tmp, "out1.pdf")
    with open(pdf_path, "wb") as fh:
        fh.write(dl.data)

    words, doc = pdf_word_set(pdf_path)
    page = doc[0]
    try:
        assert words == {"GAMMA"}, words
        # Pixel check: a point inside ALPHA's box must be black now.
        pix = page.get_pixmap(dpi=72)
        x, y = 50, 25  # inside ALPHA (10..90, 10..40)
        assert pix.pixel(x, y) == (0, 0, 0), pix.pixel(x, y)
        # A point in blank space stays white.
        assert pix.pixel(200, 100) == (255, 255, 255)
    finally:
        doc.close()

    # Delete the marker: closure recomputes to empty; a fresh export keeps
    # all words searchable and has no black region.
    r = client.delete(f"/api/documents/{doc_id}/rects/{manual_id}")
    assert r.status_code == 200
    assert r.get_json()["covered_word_ids"] == []

    job2 = client.post(f"/api/documents/{doc_id}/exports").get_json()
    finished2 = wait_job(client, doc_id, job2["id"])
    assert finished2["status"] == "done", finished2.get("error")
    dl2 = client.get(f"/api/documents/{doc_id}/jobs/{job2['id']}/download")
    pdf_path2 = os.path.join(tmp, "out2.pdf")
    with open(pdf_path2, "wb") as fh:
        fh.write(dl2.data)
    words2, doc2 = pdf_word_set(pdf_path2)
    try:
        assert words2 == {"ALPHA", "BETA", "GAMMA"}
        pix = doc2[0].get_pixmap(dpi=72)
        assert pix.pixel(50, 25) == (255, 255, 255)
    finally:
        doc2.close()


def test_export_snapshot_is_immune_to_later_edits():
    client, doc_id, _ = new_client()
    # Start an export with no markers.
    job = client.post(f"/api/documents/{doc_id}/exports").get_json()
    # While it is running/queued, draw a redaction box.
    client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 5, "y0": 15, "x1": 20, "y1": 35},
    )
    state = client.get(f"/api/documents/{doc_id}/pages/1").get_json()
    assert set(state["covered_word_ids"]) == {"p1-w0001", "p1-w0002"}

    finished = wait_job(client, doc_id, job["id"])
    assert finished["status"] == "done"
    assert finished["snapshot_summary"]["manual_rect_total"] == 0
    dl = client.get(f"/api/documents/{doc_id}/jobs/{job['id']}/download")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as fh:
        fh.write(dl.data)
        snap_pdf = fh.name
    words, doc = pdf_word_set(snap_pdf)
    doc.close()
    assert words == {"ALPHA", "BETA", "GAMMA"}, words  # pre-edit snapshot

    # A subsequent export reflects the edit.
    job2 = client.post(f"/api/documents/{doc_id}/exports").get_json()
    finished2 = wait_job(client, doc_id, job2["id"])
    assert finished2["snapshot_summary"]["manual_rect_total"] == 1
    dl2 = client.get(f"/api/documents/{doc_id}/jobs/{job2['id']}/download")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as fh:
        fh.write(dl2.data)
        later_pdf = fh.name
    words2, doc2 = pdf_word_set(later_pdf)
    doc2.close()
    assert words2 == {"GAMMA"}


def test_failed_export_leaves_no_file_but_keeps_edits():
    import app.pdf_export as pdfmod

    client, doc_id, tmp = new_client()
    client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 5, "y0": 15, "x1": 20, "y1": 35},
    )
    original = pdfmod.export_pdf

    def boom(snapshot, tmp_path, out_path):
        raise RuntimeError("simulated render failure")

    pdfmod.export_pdf = boom
    try:
        # jobs.py imported the name by value, patch there too.
        import app.jobs as jobsmod
        jobsmod.export_pdf = boom
        job = client.post(f"/api/documents/{doc_id}/exports").get_json()
        finished = wait_job(client, doc_id, job["id"])
    finally:
        pdfmod.export_pdf = original
        import app.jobs as jobsmod
        jobsmod.export_pdf = original

    assert finished["status"] == "error"
    assert "simulated render failure" in finished["error"]
    # No half file at the download path; download is refused.
    dl = client.get(f"/api/documents/{doc_id}/jobs/{job['id']}/download")
    assert dl.status_code == 409
    export_dir = os.path.join(tmp, "data", doc_id, "exports")
    assert not any(f.endswith(".pdf") for f in os.listdir(export_dir))
    # Editing state survives.
    state = client.get(f"/api/documents/{doc_id}/pages/1").get_json()
    assert len(state["manual_rects"]) == 1
    assert set(state["covered_word_ids"]) == {"p1-w0001", "p1-w0002"}

    # A retry after the fault is cleared succeeds.
    job2 = client.post(f"/api/documents/{doc_id}/exports").get_json()
    finished2 = wait_job(client, doc_id, job2["id"])
    assert finished2["status"] == "done", finished2.get("error")


def test_invalid_rect_and_missing_page():
    client, doc_id, _ = new_client()
    r = client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 10, "y0": 10, "x1": 10, "y1": 10},
    )
    assert r.status_code == 400
    r = client.post(
        f"/api/documents/{doc_id}/pages/99/rects",
        json={"x0": 0, "y0": 0, "x1": 10, "y1": 10},
    )
    assert r.status_code == 404
    r = client.delete(f"/api/documents/{doc_id}/rects/nope")
    assert r.status_code == 404


if __name__ == "__main__":
    import inspect

    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                import traceback

                failures += 1
                print(f"FAIL {name}: {exc!r}")
                traceback.print_exc()
    raise SystemExit(1 if failures else 0)
