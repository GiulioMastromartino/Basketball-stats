"""Regression tests: upload page wires the PDF wizard to the commit-pdf route."""
from html.parser import HTMLParser
import re


class _UploadPageParser(HTMLParser):
    """Collect element ids and inline script text from the upload page."""

    def __init__(self):
        super().__init__()
        self.ids = set()
        self._in_script = False
        self._script_parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        if tag == "script":
            self._in_script = True

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script:
            self._script_parts.append(data)

    @property
    def script(self):
        return "\n".join(self._script_parts)


def _render_upload_page(auth_client):
    resp = auth_client.get("/upload-game")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    parser = _UploadPageParser()
    parser.feed(html)
    # Collapse whitespace so assertions don't depend on source formatting.
    script = re.sub(r"\s+", " ", parser.script)
    return html, script, parser.ids


def test_upload_page_pdf_wizard_wired_to_commit_endpoint(auth_client):
    html, js, ids = _render_upload_page(auth_client)

    # Wizard DOM elements exist.
    assert {"pdf-wiz-commit", "pdf-wiz-status", "pdf-wiz-date",
            "pdf-wiz-mapping", "pdf-wiz-revalidate"} <= ids

    # PDF commit handler delegates to the shared commit helper with the PDF body.
    assert re.search(r"wizCommit\s*\(\s*['\"]/upload-game/commit-pdf['\"]",
                     js), "PDF commit must call wizCommit for commit-pdf"
    assert re.search(r"function\s+wizCommit\s*\(", js), \
        "shared wizCommit helper must be defined"
    assert re.search(r"wizCommit\s*\(\s*['\"]/upload-game/commit['\"]", js), \
        "CSV commit should also use the shared wizCommit helper"
    assert re.search(r"filename\s*:\s*pdfWizFilename\b", js)
    assert re.search(r"pdf_base64\s*:\s*pdfWizBase64\b", js)
    assert re.search(r"wizCollectMapping\s*\(\s*['\"]pdf-wiz-['\"]\s*\)", js)
    assert re.search(
        r"getElementById\s*\(\s*['\"]pdf-wiz-date['\"]\s*\)\s*\.value", js)

    # Shared commit helper posts JSON, handles 201 success and 400/409 errors.
    assert re.search(r"wizPost\s*\(\s*url\s*,\s*payload\s*\)", js)
    assert re.search(r"status\s*===?\s*201", js)
    assert "data.game_id" in js
    assert re.search(r"Imported!\s*<a href=\"/game/", js)
    assert "encodeURIComponent(data.game_id)" in js
    assert re.search(r"data\.error\s*\|\|\s*data\.fatal", js), \
        "commit helper must surface fatal errors as well as data.error"
    assert re.search(r"wizEsc\s*\(", js)
    assert "Import blocked until validation passes." in js
    # A successful import disables the commit button to prevent duplicate POSTs.
    assert re.search(r"commit\.disabled\s*=\s*true", js)

    # The success/error logic lives once in the shared helper, not duplicated.
    assert len(re.findall(r"Imported!", js)) == 1
    assert len(re.findall(r"status\s*===?\s*201", js)) == 1

    # Stale TODO placeholder copy/comments must be gone.
    lowered = html.lower()
    assert "not wired" not in lowered
    assert "pending backend" not in lowered
    assert "todo: post /upload-game/commit-pdf" not in lowered
    assert "endpoint is not wired" not in lowered


def test_pdf_wizard_namespaced_renderer_toggles_commit(auth_client):
    """Shared wizRenderPreview handles the pdf-wiz- namespace and toggles commit."""
    _, js, ids = _render_upload_page(auth_client)
    assert "pdf-wiz-commit" in ids
    assert "pdf-wiz-status" in ids
    assert re.search(r"ns\s*=\s*ns\s*\|\|\s*['\"]wiz-['\"]", js)
    assert re.search(r"getElementById\s*\(\s*ns\s*\+\s*['\"]commit['\"]\s*\)", js)
    assert re.search(r"commit\.disabled\s*=\s*!data\.valid", js)
