"""HTML sanitisation and asset rewriting."""

import re

from bs4 import BeautifulSoup, NavigableString

_STRIP_PREFIX = re.compile(r"^\./+")
# URLs that must never be rewritten to archive-relative paths.
_EXTERNAL_PREFIXES = ("http://", "https://", "//", "data:", "blob:", "mailto:", "tel:")

# ---------------------------------------------------------------------------
# Sanitisation policy (archived-html-serving / D6 layer 1):
# - <script> elements are removed entirely;
# - every `on*` event-handler attribute is stripped from all elements;
# - URI-bearing attributes (href, src, action, formaction, xlink:href) with a
#   `javascript:` or `data:text/html` value are neutralised (rewritten to an
#   inert "#" for link-class attributes, dropped for src);
# - other `data:` URIs are allowed — archived pages legitimately embed
#   inline data:image/* payloads;
# - `srcdoc` embeds are dropped (HTML-in-HTML vector from the audit).
# Comparison normalises case and strips whitespace/control characters, so
# evasions like "JaVaScRiPt:" or "java\tscript:" are caught.
# ---------------------------------------------------------------------------
_URI_ATTRS = ("href", "src", "action", "formaction", "xlink:href")
_URI_ATTRS_REWRITE_TO_INERT = ("href", "action", "formaction", "xlink:href")
_CONTROL_AND_WS = re.compile(r"[\x00-\x20\x7f]")


def _is_dangerous_uri(value: str) -> bool:
    """True for javascript: and data:text/html URIs (evasion-normalised)."""
    normalized = _CONTROL_AND_WS.sub("", value).lower()
    return normalized.startswith(("javascript:", "data:text/html"))


def _sanitize_elements(soup) -> None:
    """Strip event handlers, dangerous URIs, and srcdoc embeds in place."""
    for tag in soup.find_all(True):
        # on* event handlers: nothing legitimate starts with "on".
        for attr in [a for a in tag.attrs if a.lower().startswith("on")]:
            del tag.attrs[attr]

        # srcdoc embeds a full HTML document — dropped outright.
        if "srcdoc" in tag.attrs:
            del tag.attrs["srcdoc"]

        for attr in _URI_ATTRS:
            val = tag.get(attr)
            if not isinstance(val, str) or not _is_dangerous_uri(val):
                continue
            if attr in _URI_ATTRS_REWRITE_TO_INERT:
                tag.attrs[attr] = "#"  # inert value, element content preserved
            else:
                del tag.attrs[attr]


def _rewrite_asset_url(val: str, asset_map: dict[str, str]) -> str | None:
    """Resolve an asset reference to an archive-relative path.

    Returns the rewritten value, or ``None`` if the reference should be left
    untouched (external, anchor, already-correct, or not an asset).
    """
    if not val or val.startswith(_EXTERNAL_PREFIXES) or val.startswith("#"):
        return None

    # Strip query strings and ./ prefix for matching.
    normalized = _STRIP_PREFIX.sub("", val).split("?")[0].split("#")[0]
    if not normalized:
        return None

    # Already-rewritten relative path present in the map.
    if normalized in asset_map:
        mapped = asset_map[normalized]
        return mapped if mapped != normalized else None

    # Root-absolute URL (e.g. "/_next/static/chunks/x.js"): strip the leading
    # slash so it resolves inside the archive folder instead of the host
    # origin. The share/app viewer serves files under the archive path, so a
    # host-root reference would otherwise 404.
    if normalized.startswith("/"):
        rel = normalized.lstrip("/")
        if rel in asset_map:
            return asset_map[rel]
        basename = rel.rsplit("/", 1)[-1]
        if basename in asset_map:
            return asset_map[basename]
        # No stored asset — keep it relative to the archive so the request
        # stays within the archive namespace rather than hitting the host root.
        return rel

    # Document-relative path: try basename match.
    basename = normalized.rsplit("/", 1)[-1]
    if basename in asset_map:
        return asset_map[basename]

    return None


# Text extraction skips exactly these elements (fix-quota-meter-drift D8):
# their text was decomposed away in the pre-refactor text soup, so skipping
# their subtrees during extraction is byte-identical to that second parse.
_TEXT_SKIP_TAGS = ["script", "style", "noscript"]


def _extract_text(soup) -> str:
    """Plain-text extraction from a PRISTINE soup (fix-quota-meter-drift D8).

    Byte-identical to the pre-refactor two-parse behaviour — parsing a fresh
    soup from the original HTML, decomposing every script/style/noscript
    element, and calling ``get_text(separator=" ", strip=True)`` — implemented
    as one pass over the SAME soup: the strings BeautifulSoup's get_text
    would visit (its default ``interesting_string_types`` — plain
    NavigableString/CData, so comments, doctypes and the script/style string
    containers are excluded) in document order, stripped, empties dropped,
    joined with single spaces — minus the text inside script/style/noscript,
    which the decompose would have removed anyway.
    """
    skip_ids = set()
    for skipped in soup.find_all(_TEXT_SKIP_TAGS):
        for node in skipped.descendants:
            skip_ids.add(id(node))

    types = soup.interesting_string_types
    parts = []
    for node in soup.descendants:
        if id(node) in skip_ids or not isinstance(node, NavigableString):
            continue
        if types is not None:
            node_type = type(node)
            if isinstance(types, type):
                if node_type is not types:
                    continue
            elif node_type not in types:
                continue
        text = node.strip()
        if text:
            parts.append(text)
    return " ".join(parts)


def _title_fallback(soup) -> str | None:
    """The ``<title>`` fallback from the SAME pristine parse (D8).

    Returns the stripped title text, or None when the document carries no
    title element / no title string — the caller's fallback chain
    (request title → <title> → url) then falls back to the URL. Mirrors the
    parse IngestPage used to do separately: ``t.string.strip()``.
    """
    t = soup.find("title")
    return t.string.strip() if t and t.string else None


def sanitise_and_rewrite(html_bytes: bytes, asset_map: dict[str, str]) -> tuple[bytes, str | None, str, str]:
    """Rewrite asset references in HTML and extract text (single parse, D8).

    Args:
        html_bytes: Raw HTML content
        asset_map: Mapping of original filename -> new relative path

    Returns:
        (rewritten_html, title_fallback, preview_text, body_text) where
        title_fallback is the stripped ``<title>`` text of the document or
        None when it has no title text, and ``preview_text == body_text[:500]``.

    One lxml parse feeds everything (D8): text and title are extracted from
    the pristine tree BEFORE any mutation — equivalent to the separate
    pre-rewrite parses they replace — and the soup is decomposed and dropped
    as soon as ``rewritten`` is produced.
    """
    soup = BeautifulSoup(html_bytes, "lxml")

    # Extract text and the title fallback FIRST, on the pristine tree —
    # before <base> removal, asset rewriting or script stripping touch it.
    body_text = _extract_text(soup)
    title_fallback = _title_fallback(soup)
    preview_text = body_text[:500]

    # Remove <base> tags — they override relative path resolution
    for base_tag in soup.find_all("base"):
        base_tag.decompose()

    # Rewrite src/href in tags that reference assets
    for tag in soup.find_all(["img", "script", "link", "source", "video", "audio"]):
        for attr in ["src", "href", "data-src"]:
            val = tag.get(attr)
            if not isinstance(val, str):
                continue

            rewritten = _rewrite_asset_url(val, asset_map)
            if rewritten is not None:
                tag[attr] = rewritten

    # Scripts can never run in the sandboxed viewer — remove them to
    # avoid "blocked script execution" console errors and save storage
    for script in soup.find_all("script"):
        script.decompose()

    # Strip event handlers, javascript:/data:text/html URIs, and srcdoc
    # embeds from everything that remains (D6 layer 1 — runs BEFORE the
    # HTML is persisted, so no stored page contains executable payload).
    _sanitize_elements(soup)

    rewritten = str(soup).encode("utf-8")

    # D8: the parsed tree is dead weight now — free it immediately so the
    # caller's upload phase does not carry the whole lxml tree in memory.
    soup.decompose()
    del soup

    return rewritten, title_fallback, preview_text, body_text
