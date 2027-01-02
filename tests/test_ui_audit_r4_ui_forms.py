"""Regression tests for the R4 UI form audit fixes.

1. /games-list search and record filter used two independent handlers that each
   overwrote card visibility based on only one input. Both controls must call a
   single combined applyTeamsFilters() that reads both inputs, toggles a visible
   empty state, and runs on initial load.
2. Upload wizard commit errors (e.g. 409 duplicate game) wiped the preview
   because wizCommit unconditionally called wizRenderPreview(). Commit must only
   re-render when the response carries the full preview shape (rows or
   row_errors); otherwise it preserves preview/mapping/commit state and shows
   the escaped error in the status area.
"""

from html.parser import HTMLParser
import re


class _PageParser(HTMLParser):
    """Collect ids, raw html, and inline script text from a rendered page."""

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


def _get_page(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    parser = _PageParser()
    parser.feed(html)
    js = re.sub(r"\s+", " ", parser.script)
    return html, js, parser.ids


def test_games_list_combined_search_and_record_filter(auth_client):
    html, js, ids = _get_page(auth_client, "/games-list")

    # Controls and empty-state element are present.
    assert {"team-search", "team-record-filter", "team-empty-state"} <= ids
    assert "No opponents match your filters" in html
    assert re.search(r'id="team-empty-state"[^>]*\bhidden\b', html), \
        "empty state must start hidden for the initial all-cards state"

    # Both inline handlers call the single combined filter function.
    assert re.search(r'onkeyup="applyTeamsFilters\(\)"', html)
    assert re.search(r'onchange="applyTeamsFilters\(\)"', html)
    assert "searchTeams" not in js
    assert "filterTeams" not in js

    assert "function applyTeamsFilters()" in js
    start = js.index("function applyTeamsFilters()")
    end = js.index("document.addEventListener", start)
    body = js[start:end]

    # It reads both control values and composes visibility from both.
    assert re.search(
        r"getElementById\(\s*['\"]team-search['\"]\s*\)", body)
    assert re.search(
        r"getElementById\(\s*['\"]team-record-filter['\"]\s*\)", body)
    assert ".value" in body
    assert re.search(r"matchesSearch\s*&&\s*matchesRecord", body), \
        "card visibility must require both search and record checks"
    # Exact record key matching for all/winning/losing.
    assert re.search(r"recordFilter\s*===\s*['\"]all['\"]", body)
    assert re.search(r"record\s*===\s*recordFilter", body)
    # Empty state is toggled from the visible count.
    assert re.search(
        r"getElementById\(\s*['\"]team-empty-state['\"]\s*\)", body)
    assert re.search(r"emptyState\.hidden\s*=\s*visibleCount\s*!==\s*0", body)
    # Initial all state is applied when the page finishes loading.
    assert re.search(
        r"DOMContentLoaded['\"]\s*,\s*applyTeamsFilters\s*\)", js)


def test_upload_commit_only_rerenders_on_full_preview_payload(auth_client):
    html, js, ids = _get_page(auth_client, "/upload-game")
    assert {"wiz-status", "wiz-commit", "pdf-wiz-status", "pdf-wiz-commit"} <= ids

    # Preview-shape guard checks rows or row_errors.
    assert "function wizHasPreviewShape(data)" in js
    guard_start = js.index("function wizHasPreviewShape(data)")
    guard_end = js.index("async function wizCommit", guard_start)
    guard_body = js[guard_start:guard_end]
    assert "Array.isArray(data.rows)" in guard_body
    assert "Array.isArray(data.row_errors)" in guard_body

    start = js.index("async function wizCommit")
    end = js.index("async function wizPreviewFile")
    commit_body = js[start:end]

    # wizRenderPreview is called once, inside the preview-shape guard.
    assert len(re.findall(r"wizRenderPreview\s*\(", commit_body)) == 1
    assert re.search(
        r"if\s*\(\s*wizHasPreviewShape\s*\(\s*data\s*\)\s*\)\s*\{\s*"
        r"wizRenderPreview\s*\(\s*data\s*,\s*ns\s*\)\s*;\s*\}",
        commit_body,
    ), "wizRenderPreview must be guarded by a full-preview payload check"

    # Commit is wrapped so network failures are handled without losing preview.
    assert re.search(r"try\s*\{", commit_body)
    assert re.search(r"catch\s*\(", commit_body)
    assert re.search(r"wizPost\s*\(\s*url\s*,\s*payload\s*\)", commit_body)

    # Error text is escaped and appended to the existing status area.
    assert re.search(r"data\.error\s*\|\|\s*data\.fatal", commit_body)
    assert "wizEsc(msg)" in commit_body
    assert re.search(
        r"class=\\?\"wiz-commit-error\\?\"", commit_body) or \
        "wiz-commit-error" in commit_body
    assert re.search(r"box\.innerHTML\s*\+=", commit_body)
    assert re.search(r"reason", commit_body)
    assert "Import blocked until validation passes." in commit_body

    # 201 success path remains intact for both CSV and PDF shared flows.
    assert re.search(r"status\s*===?\s*201\s*&&\s*data\.game_id", commit_body)
    assert "Imported! <a href=\"/game/" in commit_body
    assert "encodeURIComponent(data.game_id)" in commit_body
    assert commit_body.count("commit.disabled = true") == 1
    assert commit_body.count("commit.disabled") == 1, \
        "error path must not overwrite commit button state"
    assert "commit.textContent = 'Imported'" in commit_body
