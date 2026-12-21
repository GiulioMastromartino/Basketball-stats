"""Regression test: upload page wires the PDF wizard to the commit-pdf route."""


def test_upload_page_pdf_wizard_wired_to_commit_endpoint(auth_client):
    resp = auth_client.get("/upload-game")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    # Commit click handler POSTs to the real backend endpoint with the PDF payload.
    assert "/upload-game/commit-pdf" in html
    assert "wizPost('/upload-game/commit-pdf'" in html
    assert "filename: pdfWizFilename, pdf_base64: pdfWizBase64" in html
    assert "wizCollectMapping('pdf-wiz-')" in html
    assert "document.getElementById('pdf-wiz-date').value" in html
    assert "if (status === 201 && data.game_id)" in html
    assert "/game/" in html and "Imported!" in html
    assert "wizRenderPreview(data, 'pdf-wiz-')" in html
    assert "Import blocked until validation passes." in html

    # Stale TODO placeholder copy/comments must be gone.
    lowered = html.lower()
    assert "not wired" not in lowered
    assert "pending backend" not in lowered
    assert "todo: post /upload-game/commit-pdf" not in lowered
    assert "endpoint is not wired" not in lowered


def test_pdf_wizard_namespaced_renderer_enables_commit(auth_client):
    """Shared wizRenderPreview handles the pdf-wiz- namespace and toggles commit."""
    resp = auth_client.get("/upload-game")
    html = resp.get_data(as_text=True)
    assert "ns = ns || 'wiz-';" in html
    assert "const commit = document.getElementById(ns + 'commit');" in html
    assert "commit.disabled = !data.valid;" in html
    assert 'id="pdf-wiz-commit"' in html
    assert 'id="pdf-wiz-status"' in html
