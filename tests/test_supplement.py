"""Tests for supplement uploads and the atomic volume swap (补页 / 换册).

Covered here:

* order-CSV parsing and all rejection cases (missing / duplicate / unknown /
  out-of-range page, bad source, bad page number);
* validation failures leave the live volume, its markers and running exports
  untouched (nothing written to disk);
* a successful swap renumbers rows from 1, keeps old Page objects (image + OCR
  + manual markers) and gives supplement pages their own OCR;
* page state is served with ``page_id`` + ``volume_revision`` and the image
  endpoint by ``page_id`` always returns the image of that version;
* a stale tab's rect add/delete can only target the image it saw; an
  indistinguishable reference (no ``page_id`` + changed revision) gets 409;
* an export started before the swap renders the *old* order/content while a
  later export renders the new volume;
* the end-to-end flow works with the bundled sample files.
"""

import io
import os
import sys
import tempfile
import time

import pymupdf
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.parsing import UploadError, parse_order_csv  # noqa: E402

SAMPLE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample")


# -- helpers ----------------------------------------------------------------
def png_blob(color="white", w=300, h=200):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    buf.seek(0)
    return buf


def ocr_stream(rows):
    text = "page,word,x0,y0,x1,y1\n" + "".join(
        f"{p},{w},{x0},{y0},{x1},{y1}\n" for (p, w, x0, y0, x1, y1) in rows
    )
    return io.BytesIO(text.encode("utf-8"))


def order_stream(rows):
    text = "source,page\n" + "".join(f"{s},{p}\n" for s, p in rows)
    return io.BytesIO(text.encode("utf-8"))


def create_doc(n_pages=3):
    tmp = tempfile.mkdtemp()
    app = create_app(data_dir=os.path.join(tmp, "data"))
    client = app.test_client()
    colors = ["white", "red", "blue", "green", "yellow", "cyan"]
    data = {
        "title": "volume",
        "pages": [
            (png_blob(colors[i % len(colors)]), f"page_{i + 1}.png")
            for i in range(n_pages)
        ],
        "ocr_csv": (
            ocr_stream([(i + 1, f"OLD{i + 1}", 10, 10, 80, 40) for i in range(n_pages)]),
            "ocr.csv",
        ),
    }
    resp = client.post(
        "/documents", data=data, content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303), resp.data
    doc_id = resp.headers["Location"].rstrip("/").split("/")[-1]
    return client, doc_id, tmp


def supplement_request(client, doc_id, order, base_revision=0, supplement_rows=None, ocr_rows=None):
    if supplement_rows is None:
        supplement_rows = [(png_blob("green"), "spage_1.png"), (png_blob("yellow"), "spage_2.png")]
    if ocr_rows is None:
        ocr_rows = [(1, "SUPONE", 10, 10, 80, 40), (2, "SUPTWO", 10, 10, 80, 40)]
    data = {
        "volume_revision": str(base_revision),
        "supplement_pages": supplement_rows,
        "supplement_ocr_csv": (ocr_stream(ocr_rows), "supplement_ocr.csv"),
        "order_csv": (order_stream(order), "order.csv"),
    }
    return client.post(
        f"/api/documents/{doc_id}/volume",
        data=data,
        content_type="multipart/form-data",
    )


def sample_upload_files():
    """Open bundled sample files, asserting closed by the caller."""
    return {
        "title": "sample",
        "pages": [
            (open(os.path.join(SAMPLE_DIR, "page_1.png"), "rb"), "page_1.png"),
            (open(os.path.join(SAMPLE_DIR, "page_2.png"), "rb"), "page_2.png"),
        ],
        "ocr_csv": (open(os.path.join(SAMPLE_DIR, "ocr.csv"), "rb"), "ocr.csv"),
    }


def wait_job(client, doc_id, job_id, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/documents/{doc_id}/jobs/{job_id}").get_json()
        if job["status"] in ("done", "error"):
            return job
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def download_pdf_words(client, doc_id, job_id, band=None):
    """Download a PDF export and return per-page word text sets.

    ``band`` (y0, y1) restricts extraction to words whose vertical position
    falls in that band, matching the "line 2" check the smoke test uses.
    """
    resp = client.get(f"/api/documents/{doc_id}/jobs/{job_id}/download")
    assert resp.status_code == 200
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as fh:
        fh.write(resp.data)
        path = fh.name
    doc = pymupdf.open(path)
    try:
        if band is None:
            return [set(w[4] for w in page.get_text("words")) for page in doc]
        return [
            {
                w[4]
                for w in page.get_text("words")
                if band[0] <= w[1] <= band[1]
            }
            for page in doc
        ]
    finally:
        doc.close()
        os.unlink(path)


def get_page(client, doc_id, n):
    r = client.get(f"/api/documents/{doc_id}/pages/{n}")
    assert r.status_code == 200, r.data
    return r.get_json()


def add_rect(client, doc_id, n, page, rect=None):
    rect = rect or {"x0": 5, "y0": 5, "x1": 20, "y1": 20}
    return client.post(
        f"/api/documents/{doc_id}/pages/{n}/rects",
        json=dict(rect, page_id=page["page_id"], volume_revision=page["volume_revision"]),
    )


def delete_rect(client, doc_id, rect_id, page):
    return client.delete(
        f"/api/documents/{doc_id}/rects/{rect_id}",
        json={"page_id": page["page_id"], "volume_revision": page["volume_revision"]},
    )


# -- order CSV parsing ------------------------------------------------------
def test_parse_order_header_and_headerless():
    rows = parse_order_csv(io.BytesIO(b"source,page\nsupplement,1\nold,2\nold,1\n"))
    assert rows == [("supplement", 1), ("old", 2), ("old", 1)]
    rows2 = parse_order_csv(io.BytesIO(b"old,1\nsupplement,1\n"))
    assert rows2 == [("old", 1), ("supplement", 1)]


def test_parse_order_source_aliases():
    # Chinese / alternative source labels are accepted.
    rows = parse_order_csv(io.BytesIO(b"\xe6\x9d\xa5\xe6\xba\x90,\xe9\xa1\xb5\xe5\x8f\xb7\n\xe6\x97\xa7,1\n\xe8\xa1\xa5,2\n"))
    assert rows == [("old", 1), ("supplement", 2)]


def test_parse_order_rejects_duplicate():
    try:
        parse_order_csv(io.BytesIO(b"old,1\nold,1\n"))
    except UploadError as exc:
        assert "duplicate" in str(exc)
    else:
        raise AssertionError("expected UploadError")


def test_parse_order_rejects_bad_source_and_number():
    for body, needle in [
        (b"bogus,1\n", "unknown source"),
        (b"old,zero\n", "must be an integer"),
        (b"old,0\n", ">= 1"),
        (b"old\n", "exactly 2 columns"),
        (b"", "empty"),
    ]:
        try:
            parse_order_csv(io.BytesIO(body))
        except UploadError as exc:
            assert needle in str(exc), (body, str(exc))
        else:
            raise AssertionError(f"expected UploadError for {body!r}")


# -- rejection leaves everything untouched ----------------------------------
def _snapshot_document(client, doc_id):
    d = client.get(f"/api/documents/{doc_id}").get_json()
    return (
        d["volume_revision"],
        d["page_numbers"],
        {n: p["page_id"] for n, p in d["pages"].items()},
        {n: len(p["manual_rects"]) for n, p in d["pages"].items()},
    )


def test_missing_page_rejected_and_volume_unchanged():
    client, doc_id, tmp = create_doc(3)
    before = _snapshot_document(client, doc_id)
    # order omits old page 3
    r = supplement_request(client, doc_id, [("supplement", 1), ("old", 1), ("old", 2)], base_revision=0)
    assert r.status_code == 400, r.data
    assert "missing old pages" in r.get_json()["error"]
    assert _snapshot_document(client, doc_id) == before
    # no supplement directory should have been written
    leftovers = [
        d for d in os.listdir(os.path.join(tmp, "data", doc_id))
        if d.startswith("supplement-")
    ]
    assert leftovers == [], leftovers


def test_duplicate_order_rejected():
    client, doc_id, tmp = create_doc(3)
    before = _snapshot_document(client, doc_id)
    # parser catches the duplicate before anything is staged
    r = supplement_request(
        client, doc_id,
        [("supplement", 1), ("old", 1), ("old", 1), ("old", 2), ("old", 3)],
        base_revision=0,
    )
    assert r.status_code == 400, r.data
    assert "duplicate" in r.get_json()["error"]
    assert _snapshot_document(client, doc_id) == before


def test_unknown_pages_rejected():
    client, doc_id, _ = create_doc(3)
    # references a supplement page that was never uploaded
    r = supplement_request(
        client, doc_id,
        [("supplement", 1), ("old", 1), ("old", 2), ("old", 3), ("supplement", 3)],
        base_revision=0,
    )
    assert r.status_code == 400, r.data
    assert "supplement pages that were not uploaded" in r.get_json()["error"]

    # references an old page that does not exist
    r = supplement_request(
        client, doc_id,
        [("supplement", 1), ("supplement", 2), ("old", 1), ("old", 2), ("old", 3), ("old", 9)],
        base_revision=0,
    )
    assert r.status_code == 400
    assert "old pages that do not exist" in r.get_json()["error"]


def test_missing_supplement_in_order_rejected():
    client, doc_id, _ = create_doc(3)
    r = supplement_request(
        client, doc_id,
        [("supplement", 1), ("old", 1), ("old", 2), ("old", 3)],
        base_revision=0,
    )
    assert r.status_code == 400
    assert "missing supplement pages" in r.get_json()["error"]


def test_bad_supplement_ocr_box_rejected():
    client, doc_id, tmp = create_doc(3)
    before = _snapshot_document(client, doc_id)
    # SUPTWO's box lies outside the 300x200 supplement image
    r = supplement_request(
        client, doc_id,
        [("supplement", 1), ("old", 1), ("supplement", 2), ("old", 2), ("old", 3)],
        base_revision=0,
        ocr_rows=[(1, "SUPONE", 10, 10, 80, 40), (2, "SUPTWO", 400, 10, 500, 40)],
    )
    assert r.status_code == 400, r.data
    assert "outside" in r.get_json()["error"]
    assert _snapshot_document(client, doc_id) == before
    leftovers = [
        d for d in os.listdir(os.path.join(tmp, "data", doc_id))
        if d.startswith("supplement-")
    ]
    assert leftovers == [], leftovers


def test_stale_base_revision_rejected():
    client, doc_id, _ = create_doc(3)
    # First successful swap -> revision becomes 1.
    r = supplement_request(
        client, doc_id,
        [("supplement", 1), ("old", 1), ("old", 2), ("old", 3)],  # one supplement only
        base_revision=0,
        supplement_rows=[(png_blob("green"), "spage_1.png")],
        ocr_rows=[(1, "SUPONE", 10, 10, 80, 40)],
    )
    assert r.status_code == 200, r.data
    assert r.get_json()["volume_revision"] == 1

    # A tab that still thinks it is at revision 0 must be refused.
    before = _snapshot_document(client, doc_id)
    r2 = supplement_request(
        client, doc_id,
        [("supplement", 1), ("old", 1), ("old", 2), ("old", 3), ("old", 4)],
        base_revision=0,
        supplement_rows=[(png_blob("green"), "spage_1.png")],
        ocr_rows=[(1, "S", 10, 10, 80, 40)],
    )
    assert r2.status_code == 409, r2.data
    assert _snapshot_document(client, doc_id) == before


def test_second_swap_preserves_supplement_kind_and_count():
    client, doc_id, _ = create_doc(2)
    r = supplement_request(
        client, doc_id, [("old", 1), ("supplement", 1), ("old", 2)], base_revision=0,
        supplement_rows=[(png_blob("green"), "spage_1.png")],
        ocr_rows=[(1, "SUP1", 10, 10, 80, 40)],
    )
    assert r.status_code == 200, r.data
    assert r.get_json()["supplement_count"] == 1

    # The current volume is [old1, sup1, old2]; in the next order the
    # already-inserted supplement is addressed by its current position, but
    # it must stay tagged as a supplement and still be counted.
    r = supplement_request(
        client, doc_id,
        [("old", 1), ("old", 2), ("old", 3), ("supplement", 1)], base_revision=1,
        supplement_rows=[(png_blob("yellow"), "spage_1.png")],
        ocr_rows=[(1, "SUP2", 10, 10, 80, 40)],
    )
    assert r.status_code == 200, r.data
    assert r.get_json()["supplement_count"] == 2
    d = client.get(f"/api/documents/{doc_id}").get_json()
    kinds = [d["pages"][str(n)]["kind"] for n in d["page_numbers"]]
    assert kinds == ["old", "supplement", "old", "supplement"], kinds


# -- successful swap semantics ---------------------------------------------
def test_swap_renumbers_keeps_markers_and_uses_supplement_ocr():
    client, doc_id, _ = create_doc(3)
    page1 = get_page(client, doc_id, 1)
    r = add_rect(client, doc_id, 1, page1)
    assert r.status_code == 200
    rect_id = r.get_json()["manual_rects"][0]["id"]
    old_ids = {n: get_page(client, doc_id, n)["page_id"] for n in (1, 2, 3)}

    # Insert one supplement at the very start, one between old 1 and old 2.
    r = supplement_request(
        client, doc_id,
        [("supplement", 1), ("old", 1), ("supplement", 2), ("old", 2), ("old", 3)],
        base_revision=0,
    )
    assert r.status_code == 200, r.data
    payload = r.get_json()
    assert payload["volume_revision"] == 1
    assert payload["page_numbers"] == [1, 2, 3, 4, 5]
    assert payload["supplement_count"] == 2

    doc = client.get(f"/api/documents/{doc_id}").get_json()
    by_no = doc["pages"]
    # New numbering is exactly the row order.
    assert by_no["1"]["kind"] == "supplement"
    assert by_no["1"]["words"][0]["text"] == "SUPONE"
    assert by_no["2"]["kind"] == "old"
    assert by_no["2"]["page_id"] == old_ids[1]
    assert by_no["2"]["words"][0]["text"] == "OLD1"
    assert by_no["3"]["kind"] == "supplement"
    assert by_no["3"]["words"][0]["text"] == "SUPTWO"
    assert by_no["4"]["page_id"] == old_ids[2]
    assert by_no["5"]["page_id"] == old_ids[3]

    # Manual marker travelled with old page 1 to its new position 2.
    p2 = get_page(client, doc_id, 2)
    assert len(p2["manual_rects"]) == 1
    assert p2["manual_rects"][0]["id"] == rect_id
    assert p2["covered_word_ids"] == ["p1-w0001"]

    # Supplement pages initially have no markers of their own.
    assert get_page(client, doc_id, 1)["manual_rects"] == []
    assert get_page(client, doc_id, 3)["manual_rects"] == []

    # Editing the renumbered old page by page_id still works and deletes the
    # marker it carried.
    r = delete_rect(client, doc_id, rect_id, p2)
    assert r.status_code == 200
    assert r.get_json()["manual_rects"] == []


def test_swap_next_export_uses_new_volume():
    client, doc_id, _ = create_doc(2)
    # Old page 1 word OLD1 is covered; old page 2 word OLD2 is not.
    before = get_page(client, doc_id, 1)
    add_rect(client, doc_id, 1, before)

    # Start a pre-swap export, then swap while it runs/queues.
    job = client.post(f"/api/documents/{doc_id}/exports").get_json()
    r = supplement_request(
        client, doc_id,
        [("old", 1), ("supplement", 1), ("old", 2), ("supplement", 2)],
        base_revision=0,
    )
    assert r.status_code == 200, r.data
    finished = wait_job(client, doc_id, job["id"])
    assert finished["status"] == "done"
    # The snapshot was taken before the swap: still 2 pages, old order.
    assert finished["snapshot_summary"]["pages"][1]["word_count"] == 1
    assert [p["page_no"] for p in finished["snapshot_summary"]["pages"]] == [1, 2]

    pre_words = download_pdf_words(client, doc_id, job["id"])
    assert len(pre_words) == 2  # old volume had 2 pages
    assert pre_words[0] == set()   # OLD1 was redacted -> absent from text layer
    assert pre_words[1] == {"OLD2"}

    # A fresh export renders the new 4-page volume, including supplement OCR.
    job2 = client.post(f"/api/documents/{doc_id}/exports").get_json()
    finished2 = wait_job(client, doc_id, job2["id"])
    assert finished2["status"] == "done"
    post_words = download_pdf_words(client, doc_id, job2["id"])
    assert len(post_words) == 4
    assert post_words[0] == set()           # old 1, marker kept -> OLD1 covered
    assert post_words[1] == {"SUPONE"}  # supplement page 1, its own OCR
    assert post_words[2] == {"OLD2"}
    assert post_words[3] == {"SUPTWO"}

    # Export image pixels: old page 1 image still has its marker applied.
    dl = client.get(f"/api/documents/{doc_id}/jobs/{job2['id']}/download")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as fh:
        fh.write(dl.data)
        path = fh.name
    docpdf = pymupdf.open(path)
    try:
        pix = docpdf[0].get_pixmap(dpi=72)
        assert pix.pixel(5, 5) == (0, 0, 0)  # marker rectangle is black
    finally:
        docpdf.close()
        os.unlink(path)


def test_page_state_and_image_are_the_same_version():
    client, doc_id, _ = create_doc(1)
    page = get_page(client, doc_id, 1)
    assert page["page_id"] and page["volume_revision"] == 0
    r = client.get(f"/api/documents/{doc_id}/page-images/{page['page_id']}")
    assert r.status_code == 200
    assert r.mimetype == "image/png"

    # Unknown id -> 404, never a different image.
    assert client.get(f"/api/documents/{doc_id}/page-images/deadbeef").status_code == 404


# -- stale tabs -------------------------------------------------------------
def test_stale_tab_can_only_edit_image_it_saw():
    client, doc_id, _ = create_doc(2)
    p1 = get_page(client, doc_id, 1)  # tab A loaded page 1 (white image)
    p_id = p1["page_id"]
    rev = p1["volume_revision"]

    # Someone else inserts a supplement in front; old page 1 is now position 2.
    r = supplement_request(
        client, doc_id,
        [("supplement", 1), ("old", 1), ("old", 2)], base_revision=0,
        supplement_rows=[(png_blob("green"), "spage_1.png")],
        ocr_rows=[(1, "SUPONE", 10, 10, 80, 40)],
    )
    assert r.status_code == 200, r.data

    # Tab A submits a marker with the page_id it saw: it lands on the white
    # image (now page 2), not on the new page 1 (green supplement).
    r = client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 5, "y0": 5, "x1": 20, "y1": 20, "page_id": p_id, "volume_revision": rev},
    )
    assert r.status_code == 200, r.data
    state = r.get_json()
    assert state["page_id"] == p_id
    assert state["page_no"] == 2
    assert state["manual_rects"][0]["id"]
    assert get_page(client, doc_id, 1)["manual_rects"] == []


def test_unidentifiable_stale_tab_gets_409():
    client, doc_id, _ = create_doc(2)
    p1 = get_page(client, doc_id, 1)  # tab A at revision 0
    # Swap happens (old 1 -> position 2).
    r = supplement_request(
        client, doc_id, [("supplement", 1), ("old", 1), ("old", 2)], base_revision=0,
        supplement_rows=[(png_blob("green"), "spage_1.png")],
        ocr_rows=[(1, "S", 10, 10, 80, 40)],
    )
    assert r.status_code == 200

    # Tab A has no page_id at all: its page_no now points at a *different*
    # image, so it must be refused rather than silently editing the wrong one.
    r = client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 5, "y0": 5, "x1": 20, "y1": 20, "volume_revision": 0},
    )
    assert r.status_code == 409, r.data
    assert "reopen" in r.get_json()["error"]
    assert len(get_page(client, doc_id, 1)["manual_rects"]) == 0

    # Same for a delete that cannot name its page.
    r = client.delete(
        f"/api/documents/{doc_id}/rects/nonexistent",
        json={"volume_revision": 0},
    )
    assert r.status_code == 409


def test_caller_without_any_version_is_refused_after_swap():
    client, doc_id, _ = create_doc(2)
    r = supplement_request(
        client, doc_id, [("supplement", 1), ("old", 1), ("old", 2)], base_revision=0,
        supplement_rows=[(png_blob("green"), "spage_1.png")],
        ocr_rows=[(1, "S", 10, 10, 80, 40)],
    )
    assert r.status_code == 200
    # Neither page_id nor volume_revision: cannot be tied to any image.
    r = client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 1, "y0": 1, "x1": 10, "y1": 10},
    )
    assert r.status_code == 409, r.data
    assert "reopen" in r.get_json()["error"]


def test_unresolvable_page_id_is_stale():
    client, doc_id, _ = create_doc(2)
    # A page_id that is not in the volume can never be resolved to an image;
    # the request must be refused instead of falling back to a page number.
    r = client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 1, "y0": 1, "x1": 10, "y1": 10,
              "page_id": "does-not-exist", "volume_revision": 0},
    )
    assert r.status_code == 409
    assert "no longer part" in r.get_json()["error"]
    assert get_page(client, doc_id, 1)["manual_rects"] == []


# -- bundled sample ---------------------------------------------------------
def test_sample_supplement_flow():
    client = create_app(data_dir=tempfile.mkdtemp()).test_client()
    data = {
        "title": "sample",
        "pages": [
            (open(os.path.join(SAMPLE_DIR, "page_1.png"), "rb"), "page_1.png"),
            (open(os.path.join(SAMPLE_DIR, "page_2.png"), "rb"), "page_2.png"),
        ],
        "ocr_csv": (open(os.path.join(SAMPLE_DIR, "ocr.csv"), "rb"), "ocr.csv"),
    }
    try:
        resp = client.post(
            "/documents", data=data, content_type="multipart/form-data",
            follow_redirects=False,
        )
    finally:
        for fh, _name in data["pages"]:
            fh.close()
        data["ocr_csv"][0].close()
    assert resp.status_code in (302, 303), resp.data
    doc_id = resp.headers["Location"].rstrip("/").split("/")[-1]
    assert get_page(client, doc_id, 1)["page_id"]
    assert len(get_page(client, doc_id, 1)["words"]) == 57

    # Draw the documented gap box on page 1, so the marker must survive.
    r = client.post(
        f"/api/documents/{doc_id}/pages/1/rects",
        json={"x0": 348, "y0": 135, "x1": 358, "y1": 145, "volume_revision": 0,
              "page_id": get_page(client, doc_id, 1)["page_id"]},
    )
    assert r.status_code == 200
    assert r.get_json()["covered_word_ids"] == ["p1-w0006", "p1-w0007", "p1-w0008"]
    rect_id = r.get_json()["manual_rects"][0]["id"]

    files = {
        "volume_revision": "0",
        "supplement_pages": [
            (open(os.path.join(SAMPLE_DIR, "supplement_1.png"), "rb"), "supplement_1.png"),
            (open(os.path.join(SAMPLE_DIR, "supplement_2.png"), "rb"), "supplement_2.png"),
        ],
        "supplement_ocr_csv": (
            open(os.path.join(SAMPLE_DIR, "supplement_ocr.csv"), "rb"), "supplement_ocr.csv",
        ),
        "order_csv": (open(os.path.join(SAMPLE_DIR, "order.csv"), "rb"), "order.csv"),
    }
    try:
        r = client.post(
            f"/api/documents/{doc_id}/volume", data=files,
            content_type="multipart/form-data",
        )
    finally:
        for fh, _name in files["supplement_pages"]:
            fh.close()
        for key in ("supplement_ocr_csv", "order_csv"):
            files[key][0].close()
    assert r.status_code == 200, r.data
    body = r.get_json()
    assert body["page_numbers"] == [1, 2, 3, 4]
    assert body["supplement_count"] == 2

    # sample order.csv: old 1, supplement 1, old 2, supplement 2.
    # Old page 1 stays at position 1 and keeps its marker + closure.
    p1 = get_page(client, doc_id, 1)
    assert p1["kind"] == "old"
    assert p1["manual_rects"][0]["id"] == rect_id
    assert p1["covered_word_ids"] == ["p1-w0006", "p1-w0007", "p1-w0008"]
    # Supplement page 1 is position 2 with its own OCR.
    p2 = get_page(client, doc_id, 2)
    assert p2["kind"] == "supplement"
    assert [w["text"] for w in p2["words"]][:2] == ["SUPPLEMENT", "A"]

    # Export the new volume.
    job = client.post(f"/api/documents/{doc_id}/exports").get_json()
    finished = wait_job(client, doc_id, job["id"])
    assert finished["status"] == "done", finished.get("error")
    pages = download_pdf_words(client, doc_id, job["id"])
    assert len(pages) == 4
    # Page 1 keeps its redaction: the three line-2 words are gone from the
    # text layer (other lines repeat the words CLASSIFIED/INTERNAL, so check
    # the exact line band instead of the whole page).
    line2 = download_pdf_words(client, doc_id, job["id"], band=(128.5, 151.5))
    assert "CLASSIFIED" not in line2[0] and "INTERNAL" not in line2[0]
    assert "MEMORANDUM" in pages[0]
    assert "SUPPLEMENT" in pages[1]
    assert "SUPPLEMENT" in pages[3]


if __name__ == "__main__":
    import inspect
    import traceback

    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception:
                failures += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    raise SystemExit(1 if failures else 0)
