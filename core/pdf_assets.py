"""Shared, offline-safe assets for server-rendered PDF templates.

PDF templates used to load Archivo Black / Space Mono / Work Sans from
Google Fonts.  WeasyPrint fetches every remote stylesheet and font file on
each render, which adds ~0.7-1.7s per PDF when the network is healthy and
can block until a timeout on an offline or air-gapped deployment.  The same
faces are already vendored in ``web/static/fonts``; pointing the @font-face
rules at those local files (resolved against ``core.pdf_render.PDF_BASE_URL``)
keeps every render on disk with a tiny stylesheet.

We intentionally do not inline fonts as data URIs: each PDF render reparses
the HTML's <style> block, and 190KB of base64 CSS added ~300ms per PDF.
"""

from __future__ import annotations

from functools import lru_cache

# (family, weight, filename) — must match the @font-face set previously
# loaded from Google Fonts / player_report_pdf.html.
_PDF_FONTS = (
    ("Archivo Black", 400, "ArchivoBlack.woff2"),
    ("Space Mono", 400, "SpaceMono-Regular.woff2"),
    ("Space Mono", 700, "SpaceMono-Bold.woff2"),
    ("Work Sans", 400, "WorkSans-Regular.woff2"),
    ("Work Sans", 600, "WorkSans-SemiBold.woff2"),
)


@lru_cache(maxsize=1)
def pdf_font_faces_css() -> str:
    """Return ``@font-face`` rules pointing at the vendored PDF fonts."""
    rules = []
    for family, weight, filename in _PDF_FONTS:
        rules.append(
            "@font-face {"
            f" font-family: '{family}';"
            " font-style: normal;"
            f" font-weight: {weight};"
            " font-display: swap;"
            f' src: url("web/static/fonts/{filename}") format("woff2");'
            " }"
        )
    return "\n".join(rules)
