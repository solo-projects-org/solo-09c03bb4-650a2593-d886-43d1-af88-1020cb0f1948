"""Manual smoke test against a running server (http://127.0.0.1:8000).

Exercises the real browser-facing API end to end with the bundled sample:
upload -> draw -> chained coverage -> delete -> recompute -> export ->
download -> PDF pixel/text verification.
"""

import os
import time

import pymupdf
import requests

BASE = "http://127.0.0.1:8000"
SAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample")


def wait(client, doc_id, job_id):
    for _ in range(100):
        job = client.get(f"{BASE}/api/documents/{doc_id}/jobs/{job_id}").json()
        if job["status"] in ("done", "error"):
            return job
        time.sleep(0.15)
    raise RuntimeError("job timed out")


def main():
    run_dir = f"/tmp/smoke-run-{os.getpid()}"
    os.makedirs(run_dir, exist_ok=True)
    http = requests.Session()
    with open(os.path.join(SAMPLE, "page_1.png"), "rb") as p1, \
         open(os.path.join(SAMPLE, "page_2.png"), "rb") as p2, \
         open(os.path.join(SAMPLE, "ocr.csv"), "rb") as csv_f:
        r = http.post(
            f"{BASE}/documents",
            data={"title": "smoke-memo"},
            files=[
                ("pages", ("page_1.png", p1, "image/png")),
                ("pages", ("page_2.png", p2, "image/png")),
                ("ocr_csv", ("ocr.csv", csv_f, "text/csv")),
            ],
            allow_redirects=False,
        )
    assert r.status_code in (302, 303), r.text
    doc_id = r.headers["Location"].rstrip("/").split("/")[-1]
    print("1. upload OK, doc_id =", doc_id)

    page = http.get(f"{BASE}/api/documents/{doc_id}/pages/1").json()
    assert page["covered_word_ids"] == []
    print("2. initial coverage empty, words on page 1:", len(page["words"]))

    # Box in the CLASSIFIED/INTERNAL gap -> must chain to CLASSIFIED, INTERNAL, EYES
    r = http.post(
        f"{BASE}/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 348, "y0": 135, "x1": 358, "y1": 145},
    )
    page = r.json()
    covered = [
        next(w["text"] for w in page["words"] if w["id"] == wid)
        for wid in page["covered_word_ids"]
    ]
    assert covered == ["CLASSIFIED", "INTERNAL", "EYES"], covered
    rect_id = page["manual_rects"][0]["id"]
    print("3. draw gap box -> whole-word closure:", covered)

    # export while keeping the marker
    job = http.post(f"{BASE}/api/documents/{doc_id}/exports").json()
    job = wait(http, doc_id, job["id"])
    assert job["status"] == "done", job
    pdf_bytes = http.get(
        f"{BASE}/api/documents/{doc_id}/jobs/{job['id']}/download"
    ).content
    assert pdf_bytes[:4] == b"%PDF"
    pdf1 = os.path.join(run_dir, "smoke1.pdf")
    with open(pdf1, "wb") as fh:
        fh.write(pdf_bytes)
    doc = pymupdf.open(pdf1)
    page1 = doc[0]
    text1 = " ".join(w[4] for p in doc for w in p.get_text("words"))
    pix = page1.get_pixmap(dpi=72)
    black = pix.pixel(352, 140)
    # Invisible text is placed at the OCR image coordinates 1:1 (the page is
    # image-sized). PyMuPDF extraction carries float noise, so use a loose band.
    line2_words = [
        w[4]
        for w in page1.get_text("words")
        if 128.5 <= w[1] <= 151.5 and w[4] in ("CLASSIFIED", "INTERNAL", "EYES")
    ]
    doc.close()
    assert line2_words == [], line2_words
    assert "MEMORANDUM" in text1
    assert black == (0, 0, 0), black
    print("4. export #1: redacted line-2 words absent from text layer, pixels black,",
          len(pdf_bytes), "bytes")

    # delete marker -> closure empty -> second export has all words
    page = http.delete(f"{BASE}/api/documents/{doc_id}/rects/{rect_id}").json()
    assert page["covered_word_ids"] == []
    job2 = http.post(f"{BASE}/api/documents/{doc_id}/exports").json()
    job2 = wait(http, doc_id, job2["id"])
    assert job2["status"] == "done", job2
    pdf_bytes2 = http.get(
        f"{BASE}/api/documents/{doc_id}/jobs/{job2['id']}/download"
    ).content
    pdf2 = os.path.join(run_dir, "smoke2.pdf")
    with open(pdf2, "wb") as fh:
        fh.write(pdf_bytes2)
    doc = pymupdf.open(pdf2)
    page1 = doc[0]
    pix2 = page1.get_pixmap(dpi=72)
    whitened = pix2.pixel(352, 140)
    restored = [
        w[4]
        for w in page1.get_text("words")
        if 128.5 <= w[1] <= 151.5 and w[4] in ("CLASSIFIED", "INTERNAL", "EYES")
    ]
    doc.close()
    assert restored == ["CLASSIFIED", "INTERNAL", "EYES"], restored
    assert whitened == (255, 255, 255), whitened
    print("5. delete marker -> coverage recomputed empty; export #2 restores all words")

    # job listing and index page render
    jobs = http.get(f"{BASE}/api/documents/{doc_id}/jobs").json()["jobs"]
    assert len(jobs) == 2 and all(j["status"] == "done" for j in jobs)
    assert http.get(f"{BASE}/documents/{doc_id}").status_code == 200
    print("6. job list + editor page OK")

    # --- supplement / reorder over real HTTP ------------------------------
    doc = http.get(f"{BASE}/api/documents/{doc_id}").json()
    page1 = http.get(f"{BASE}/api/documents/{doc_id}/pages/1").json()
    # Leave a marker on page 1 before the swap so its survival is visible.
    r = http.post(
        f"{BASE}/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 348, "y0": 135, "x1": 358, "y1": 145,
              "page_id": page1["page_id"], "volume_revision": doc["volume_revision"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["covered_word_ids"] == ["p1-w0006", "p1-w0007", "p1-w0008"]

    # A pre-swap export must keep the old 2-page order/content.
    pre_job = http.post(f"{BASE}/api/documents/{doc_id}/exports").json()

    with open(os.path.join(SAMPLE, "supplement_1.png"), "rb") as s1, \
         open(os.path.join(SAMPLE, "supplement_2.png"), "rb") as s2, \
         open(os.path.join(SAMPLE, "supplement_ocr.csv"), "rb") as sc, \
         open(os.path.join(SAMPLE, "order.csv"), "rb") as oc:
        r = http.post(
            f"{BASE}/api/documents/{doc_id}/volume",
            data={"volume_revision": str(doc["volume_revision"])},
            files=[
                ("supplement_pages", ("supplement_1.png", s1, "image/png")),
                ("supplement_pages", ("supplement_2.png", s2, "image/png")),
                ("supplement_ocr_csv", ("supplement_ocr.csv", sc, "text/csv")),
                ("order_csv", ("order.csv", oc, "text/csv")),
            ],
        )
    assert r.status_code == 200, r.text
    swapped = r.json()
    assert swapped["page_numbers"] == [1, 2, 3, 4], swapped
    assert swapped["supplement_count"] == 2
    print("7. sample swap OK -> pages", swapped["page_numbers"])

    after = http.get(f"{BASE}/api/documents/{doc_id}").json()
    assert after["volume_revision"] == doc["volume_revision"] + 1
    p1 = http.get(f"{BASE}/api/documents/{doc_id}/pages/1").json()
    assert p1["kind"] == "old" and len(p1["manual_rects"]) == 1
    p2 = http.get(f"{BASE}/api/documents/{doc_id}/pages/2").json()
    assert p2["kind"] == "supplement"
    assert p2["words"][0]["text"] == "SUPPLEMENT"
    # The immutable image endpoint serves the same version the state names.
    assert http.get(
        f"{BASE}/api/documents/{doc_id}/page-images/{p2['page_id']}"
    ).status_code == 200
    print("8. swap kept marker on old page, supplements have their own OCR")

    # Pre-swap export: 2 pages, page 1 line-2 words redacted.
    pre = wait(http, doc_id, pre_job["id"])
    assert pre["status"] == "done", pre
    assert len(pre["snapshot_summary"]["pages"]) == 2
    pre_pdf = http.get(f"{BASE}/api/documents/{doc_id}/jobs/{pre['id']}/download").content
    pre_path = os.path.join(run_dir, "smoke_pre_swap.pdf")
    with open(pre_path, "wb") as fh:
        fh.write(pre_pdf)
    pre_doc = pymupdf.open(pre_path)
    assert pre_doc.page_count == 2, pre_doc.page_count
    pre_doc.close()

    # New export: 4 pages in the new order, supplement OCR searchable.
    post_job = http.post(f"{BASE}/api/documents/{doc_id}/exports").json()
    post = wait(http, doc_id, post_job["id"])
    assert post["status"] == "done", post
    post_pdf = http.get(f"{BASE}/api/documents/{doc_id}/jobs/{post['id']}/download").content
    post_path = os.path.join(run_dir, "smoke_post_swap.pdf")
    with open(post_path, "wb") as fh:
        fh.write(post_pdf)
    post_doc = pymupdf.open(post_path)
    assert post_doc.page_count == 4, post_doc.page_count
    text0 = " ".join(w[4] for w in post_doc[0].get_text("words"))
    text1 = " ".join(w[4] for w in post_doc[1].get_text("words"))
    # The word CLASSIFIED also occurs on a later page-1 line, so restrict the
    # redaction check to the line-2 band the marker covers.
    line2 = [
        w[4] for w in post_doc[0].get_text("words")
        if 128.5 <= w[1] <= 151.5 and w[4] in ("CLASSIFIED", "INTERNAL", "EYES")
    ]
    page1_pix = post_doc[0].get_pixmap(dpi=72)
    post_doc.close()
    assert "MEMORANDUM" in text0
    assert line2 == []  # marker survived the swap -> line-2 words redacted
    assert "SUPPLEMENT" in text1
    assert page1_pix.pixel(352, 140) == (0, 0, 0)
    print("9. pre-swap export kept 2 old pages; post-swap export has 4 pages",
          "with supplement OCR and the surviving redaction")

    # A stale tab that lost its page_id is refused with 409 (must reopen).
    stale = http.post(
        f"{BASE}/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 1, "y0": 1, "x1": 10, "y1": 10, "volume_revision": doc["volume_revision"]},
    )
    assert stale.status_code == 409, stale.text
    assert "reopen" in stale.json()["error"]
    print("10. stale tab without page_id -> 409, reopen required")

    print("ALL SMOKE CHECKS PASSED")


if __name__ == "__main__":
    main()
