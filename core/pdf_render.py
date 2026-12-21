"""Shared WeasyPrint rendering helpers.

Two costs dominated PDF generation before this module existed:

* every ``HTML(...).write_pdf()`` call built a fresh ``FontConfiguration``
  (fontconfig scan + writing/inlining every ``@font-face`` to a temp dir),
  even though the same five fonts are used by every report; and
* relative asset paths required every caller to remember ``base_url``.

A thread-local ``FontConfiguration`` is reused across documents rendered on
the same thread (WeasyPrint's font map is not thread-safe, so each worker in
the bulk-render pool gets its own).  ``render_pdf`` takes the caller's ``HTML``
symbol so existing tests that monkeypatch ``module.HTML`` keep working.
"""

from __future__ import annotations

from pathlib import Path
from threading import local

from weasyprint.text.fonts import FontConfiguration

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PDF_BASE_URL = f"file://{PROJECT_ROOT}/"

_thread_state = local()


def _font_config() -> FontConfiguration:
    config = getattr(_thread_state, "font_config", None)
    if config is None:
        config = FontConfiguration()
        _thread_state.font_config = config
    return config


def render_pdf(html_cls, html: str, base_url: str | None = None, **options) -> bytes:
    """Render *html* to PDF bytes with a thread-local font configuration.

    ``html_cls`` is the module-level ``HTML`` import from the calling module
    (usually ``from weasyprint import HTML``) so test monkeypatching of that
    symbol is preserved.
    """
    # Only the real WeasyPrint HTML accepts font_config; test doubles (and
    # lightweight wrappers) define write_pdf() without** kwargs.
    if getattr(html_cls, "__module__", "") == "weasyprint":
        options.setdefault("font_config", _font_config())
    html_doc = html_cls(
        string=html,
        base_url=base_url if base_url is not None else PDF_BASE_URL,
    )
    return html_doc.write_pdf(**options)
