"""Regression tests for round-4 UI audit fixes on page templates.

Covers:
1. Play Builder sidebar "LET'S GET STARTED!" controls are wired to real
   actions (tutorial dialog and example-play loader), not dead click targets.
2. /analytics Player Report / Scouting Card controls stay in sync with the
   player selector and give accessible feedback instead of silently returning.
3. /players "Download All Player Pages" renders export-too-large feedback as
   structured DOM (message, hint list, suggested export link/guidance) instead
   of one concatenated wall of text.
"""

import re
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parents[1] / "web" / "templates"


def _template(*parts):
    return TEMPLATES.joinpath(*parts).read_text(encoding="utf-8")


def _function_body(html, name):
    """Return the body of a top-level JS function declaration."""
    match = re.search(
        r"function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", html
    )
    assert match, f"missing JS function {name}"
    index = match.end()
    depth = 1
    while index < len(html) and depth:
        char = html[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        index += 1
    assert depth == 0, f"unbalanced braces in {name}"
    return html[match.end():index - 1]


def _element_tag_with_id(html, element_id):
    match = re.search(r"<[^>]*id=\"" + re.escape(element_id) + r"\"[^>]*>", html)
    assert match, f"missing element id={element_id}"
    return match.group(0)


# ---------------------------------------------------------------------------
# 1) Play Builder sidebar controls
# ---------------------------------------------------------------------------


def test_play_builder_sidebar_controls_are_wired_not_dead():
    html = _template("plays", "create.html")

    # The old inert markup must not remain.
    assert (
        '<div class="text-center small cursor-pointer" '
        'style="color: var(--text-dark);">' not in html
    )

    for label, handler in (
        ("Watch Tutorial", "openBuilderTutorial"),
        ("Load Example", "loadBuilderExample"),
    ):
        label_index = html.index(label)
        control_index = html.rfind(
            '<div class="text-center small cursor-pointer" '
            'style="color: var(--text-dark);"',
            0,
            label_index,
        )
        assert control_index != -1, f"{label} lost its sidebar control wrapper"
        tag_end = html.index(">", control_index)
        tag = html[control_index:tag_end + 1]
        assert 'role="button"' in tag
        assert 'tabindex="0"' in tag
        assert f'onclick="{handler}()"' in tag
        assert "onkeydown=" in tag

    tutorial_body = _function_body(html, "openBuilderTutorial")
    assert "builderTutorialModal" in tutorial_body
    assert "classList.add('open')" in tutorial_body
    assert "'aria-hidden'" in tutorial_body
    assert "focus()" in tutorial_body

    close_body = _function_body(html, "closeBuilderTutorial")
    assert "classList.remove('open')" in close_body
    assert "builderTutorialLastFocus.focus()" in close_body

    # Focus trap: Tab / Shift+Tab cycle inside the open dialog.
    trap_body = _function_body(html, "builderTutorialFocusableElements")
    assert "builderTutorialModal" in trap_body
    assert "querySelectorAll" in trap_body
    assert "event.key !== 'Tab'" in html
    assert "event.shiftKey" in html
    assert "builderTutorialFocusableElements()" in html
    assert "!modal.contains(active)" in html

    example_body = _function_body(html, "loadBuilderExample")
    assert "createToken" in example_body
    assert "createArrowGroup" in example_body
    assert "ensureCourtBackdrop" in example_body
    assert "saveStateToHistory" in example_body

    # History lock and arrow tool type are always restored in finally.
    assert "try {" in example_body
    assert "} catch (error) {" in example_body
    assert "} finally {" in example_body
    finally_branch = example_body.split("} finally {", 1)[1]
    assert "arrowTool.currentType = previousArrowType" in finally_branch
    assert "app.isHistoryLocked = false" in finally_branch
    assert "loadError" in example_body
    assert "console.error" in example_body
    assert "'Example failed to load'" in example_body

    # Timeline is replaced with the example drawing's initial frame.
    assert "app.sequence.frames = []" in example_body
    assert "app.sequence.currentIndex = -1" in example_body
    assert "captureCurrentAsFrame('Start')" in example_body
    assert "updateCurrentFrameData()" not in example_body

    # Confirm text warns about metadata overwrite and timeline reset.
    assert "overwrites the play name, type and description" in example_body
    assert "resets the timeline" in example_body

    assert 'id="builderTutorialModal"' in html
    assert 'aria-modal="true"' in html
    assert 'id="builderTutorialClose"' in html


def test_play_builder_page_renders_tutorial_and_example_actions(auth_client):
    resp = auth_client.get("/plays/create")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "openBuilderTutorial()" in html
    assert "loadBuilderExample()" in html
    assert 'id="builderTutorialModal"' in html


# ---------------------------------------------------------------------------
# 2) /analytics player report feedback
# ---------------------------------------------------------------------------


def test_analytics_player_report_controls_have_no_silent_return():
    html = _template("analytics.html")

    feedback_tag = _element_tag_with_id(html, "reportPlayerFeedback")
    assert 'role="status"' in feedback_tag
    assert 'aria-live="polite"' in feedback_tag
    assert 'aria-describedby="reportPlayerFeedback"' in html

    assert 'id="playerReportBtn"' in html
    assert 'id="playerScoutingBtn"' in html

    for function_name, action_label in (
        ("openPlayerReport", "Player Report"),
        ("openPlayerScouting", "Scouting Card"),
    ):
        body = _function_body(html, function_name)
        assert not re.search(
            r"if\s*\(\s*!player\s*\)\s*return\s*;", body
        ), f"{function_name} still returns silently without a player"
        assert "showPlayerSelectionFeedback" in body
        assert f'"{action_label}"' in body

    # Selected-player report URLs remain unchanged.
    assert (
        "/reports/player/${encodeURIComponent(player)}/report.pdf"
        "?game_type=${encodeURIComponent(getReportGameType())}" in html
    )
    assert (
        "/reports/player/${encodeURIComponent(player)}/scouting.pdf"
        "?game_type=${encodeURIComponent(getReportGameType())}" in html
    )

    sync_body = _function_body(html, "syncPlayerReportControls")
    assert '"playerReportBtn"' in sync_body
    assert '"playerScoutingBtn"' in sync_body
    assert "button.disabled = !hasPlayer" in sync_body
    assert "setReportPlayerFeedback" in sync_body

    feedback_body = _function_body(html, "showPlayerSelectionFeedback")
    assert "setReportPlayerFeedback" in feedback_body
    assert "select.focus()" in feedback_body

    assert 'addEventListener("change", syncPlayerReportControls)' in html
    assert "syncPlayerReportControls();" in html


def test_analytics_page_renders_player_feedback_region(admin_client):
    resp = admin_client.get("/analytics")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'id="reportPlayerFeedback"' in html
    assert 'aria-live="polite"' in html
    assert 'id="playerReportBtn"' in html
    assert 'id="playerScoutingBtn"' in html


# ---------------------------------------------------------------------------
# 3) /players export-too-large feedback
# ---------------------------------------------------------------------------


def test_players_export_too_large_renders_structured_feedback():
    html = _template("players.html")

    # Old concatenated wall of text is gone.
    assert "plan.message + ' ' + (plan.hints || []).join(' ')" not in html
    assert "(plan.hints || []).join(' ')" not in html

    # Export flow delegates to the structured renderer.
    assert "renderExportTooLarge(plan)" in html

    body = _function_body(html, "renderExportTooLarge")
    assert "status.replaceChildren()" in body
    assert "document.createElement('p')" in body
    assert "document.createElement('ul')" in body
    assert "document.createElement('li')" in body
    assert "document.createElement('a')" in body
    assert "appendFormattedHint(item, hint)" in body
    assert "plan.message" in body
    # The link is rendered only when the server provides a genuinely narrowed
    # suggestion (suggested_limit). suggested_url alone is always present and
    # can point back to the same failing request.
    assert "if (plan.suggested_url && plan.suggested_limit) {" in body
    assert "} else {" in body
    link_branch, guidance_branch = body.split("} else {", 1)
    assert "plan.suggested_url" in link_branch
    assert "plan.suggested_limit" in link_branch
    assert "document.createElement('a')" in link_branch
    assert "link.href = plan.suggested_url" in link_branch
    assert "Try the suggested export" in link_branch
    assert "document.createElement('a')" not in guidance_branch
    assert "plan.suggested_url" not in guidance_branch
    assert "plan.suggested_limit" not in guidance_branch
    assert (
        "download individual reports from the Players page" in guidance_branch
    )
    # Server-provided strings must be inserted as text, never raw HTML.
    assert "textContent" in body
    assert "innerHTML" not in body
    assert "insertAdjacentHTML" not in body

    hint_body = _function_body(html, "appendFormattedHint")
    assert "document.createElement('code')" in hint_body
    assert "textContent" in hint_body

    status_tag = _element_tag_with_id(html, "playersPagesZipStatus")
    assert 'role="status"' in status_tag
    assert 'aria-live="polite"' in status_tag


def test_players_page_renders_structured_export_renderer(auth_client):
    resp = auth_client.get("/players")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'id="playersPagesZipStatus"' in html
    assert "renderExportTooLarge(plan)" in html
    assert "if (plan.suggested_url && plan.suggested_limit)" in html
    assert "Try the suggested export" in html
