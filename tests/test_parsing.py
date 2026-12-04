"""Unit tests for CSV parsing and upload validation."""

import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image  # noqa: E402

from app.parsing import UploadError, parse_ocr_csv, save_pages  # noqa: E402


def csv_stream(text):
    return io.BytesIO(text.encode("utf-8"))


def png_blob(w=120, h=80):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, format="PNG")
    buf.seek(0)
    return buf


def test_headerless_six_columns():
    rows = parse_ocr_csv(csv_stream("1,hello,0,0,10,20\n2,world,5,5,15,25\n"))
    assert set(rows) == {1, 2}
    assert rows[1][0]["text"] == "hello"
    assert rows[1][0]["rect"]["x1"] == 10.0


def test_header_with_xywh_aliases():
    text = "Page,Text,X,Y,Width,Height\n1,box,10,10,30,12\n"
    rows = parse_ocr_csv(csv_stream(text))
    assert rows[1][0]["rect"] == {"x0": 10.0, "y0": 10.0, "x1": 40.0, "y1": 22.0}


def test_bad_row_rejected():
    try:
        parse_ocr_csv(csv_stream("1,hello,0,0,oops,20\n"))
    except UploadError as exc:
        assert "line 1" in str(exc)
    else:
        raise AssertionError("expected UploadError")


def test_word_box_outside_image_rejected(tmp_path):
    images = [("page_1.png", png_blob(50, 50))]
    csv = csv_stream("page,word,x0,y0,x1,y1\n1,big,10,10,60,20\n")
    try:
        save_pages(images, csv, str(tmp_path / "pages"))
    except UploadError as exc:
        assert "outside" in str(exc)
    else:
        raise AssertionError("expected UploadError")
    assert not (tmp_path / "pages").exists()


def test_csv_page_without_image_rejected(tmp_path):
    images = [("page_1.png", png_blob())]
    csv = csv_stream("1,hello,0,0,10,10\n2,ghost,0,0,10,10\n")
    try:
        save_pages(images, csv, str(tmp_path / "pages"))
    except UploadError as exc:
        assert "2" in str(exc)
    else:
        raise AssertionError("expected UploadError")


def test_duplicate_page_numbers_rejected(tmp_path):
    images = [("page_1.png", png_blob()), ("001_other.png", png_blob())]
    csv = csv_stream("1,hello,0,0,10,10\n")
    try:
        save_pages(images, csv, str(tmp_path / "pages"))
    except UploadError as exc:
        assert "duplicate" in str(exc)
    else:
        raise AssertionError("expected UploadError")


def test_valid_upload_builds_pages_with_ids(tmp_path):
    images = [("page_1.png", png_blob()), ("page_2.png", png_blob())]
    csv = csv_stream(
        "page,word,x0,y0,x1,y1\n1,hello,0,0,10,10\n1,world,20,0,30,10\n2,page,0,0,5,5\n"
    )
    pages = save_pages(images, csv, str(tmp_path / "pages"))
    assert sorted(pages) == [1, 2]
    assert [w["id"] for w in pages[1].words] == ["p1-w0001", "p1-w0002"]
    assert os.path.exists(pages[1].image_path)


def test_order_csv_header_and_headerless():
    from app.parsing import parse_order_csv

    rows = parse_order_csv(csv_stream("source,page\nsupplement,1\nold,2\nold,1\n"))
    assert rows == [("supplement", 1), ("old", 2), ("old", 1)]
    assert parse_order_csv(csv_stream("old,1\nsupplement,1\n")) == [
        ("old", 1),
        ("supplement", 1),
    ]


def test_order_csv_rejects_duplicate_and_unknown():
    from app.parsing import parse_order_csv

    for body, needle in [
        ("old,1\nold,1\n", "duplicate"),
        ("bogus,1\n", "unknown source"),
        ("old,0\n", ">= 1"),
        ("old\n", "exactly 2 columns"),
    ]:
        try:
            parse_order_csv(csv_stream(body))
        except UploadError as exc:
            assert needle in str(exc), (body, str(exc))
        else:
            raise AssertionError(f"expected UploadError for {body!r}")


def test_supplement_staging_rejects_out_of_bounds_word():
    from app.parsing import stage_supplement_pages

    images = [("supplement_1.png", png_blob(50, 50))]
    csv = csv_stream("page,word,x0,y0,x1,y1\n1,bad,10,10,60,20\n")
    try:
        stage_supplement_pages(images, csv)
    except UploadError as exc:
        assert "outside" in str(exc)
    else:
        raise AssertionError("expected UploadError")


if __name__ == "__main__":
    import inspect
    import tempfile

    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and inspect.isfunction(fn):
            try:
                params = inspect.signature(fn).parameters
                if "tmp_path" in params:
                    with tempfile.TemporaryDirectory() as d:
                        fn(type("P", (), {"__truediv__": lambda self, x: __import__("pathlib").Path(d) / x})())
                else:
                    fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}: {exc!r}")
    raise SystemExit(1 if failures else 0)
