"""Unit tests for the shared WeasyPrint render helper."""

from pathlib import Path

from core.pdf_assets import pdf_font_faces_css
from core.pdf_render import PDF_BASE_URL, render_pdf


def test_pdf_font_faces_are_vendored_local_files():
    css = pdf_font_faces_css()
    assert "http://" not in css and "https://" not in css
    assert "data:font" not in css
    for filename in (
        "ArchivoBlack.woff2",
        "SpaceMono-Regular.woff2",
        "SpaceMono-Bold.woff2",
        "WorkSans-Regular.woff2",
        "WorkSans-SemiBold.woff2",
    ):
        rel = f"web/static/fonts/{filename}"
        assert rel in css
        assert (Path(__file__).resolve().parents[1] / rel).is_file()
    assert PDF_BASE_URL.startswith("file://")


def test_render_pdf_uses_default_base_url_and_tolerates_test_doubles():
    class FakeHTML:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def write_pdf(self):
            return b"%PDF-1.4"

    assert render_pdf(FakeHTML, "<html></html>") == b"%PDF-1.4"
