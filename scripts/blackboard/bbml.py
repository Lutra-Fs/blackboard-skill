"""Parse Blackboard BBML content bodies returned by the REST contents API.

The REST ``GET /learn/api/public/v1/courses/{courseId}/contents`` response puts
Ultra document bodies in a ``body`` field as BBML (Blackboard Markup Language).
In practice BBML is HTML with a few Blackboard-specific attributes; the
attachment download URLs live in ordinary ``<a href=".../bbcswebdav/...">``
anchors. This module converts a BBML body string into the
:class:`ParsedBody` (visible text, attachments, off-platform links) that
:class:`sync_models.Page` consumes.

The parser uses only the Python standard library and mirrors the
``_EmbeddedHtmlDownloadParser`` pattern in ``content_rules.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urlparse

from .content_rules import normalize_block, safe_filename
from .sync_models import Attachment
from .site_config import SiteConfig
from .url_policy import is_blackboard_url, is_trusted_attachment_source_url


@dataclass(frozen=True)
class ParsedBody:
    """What one BBML body contributes to a :class:`sync_models.Page`."""

    text: str
    attachments: list[Attachment]
    external_links: list[dict[str, Any]]


# Anchors whose href signals a downloadable attachment rather than an internal
# navigation link. ``bbcswebdav`` is the canonical Blackboard file-store path;
# the ``xid`` query parameter marks a signed attachment reference.
def _looks_like_attachment_href(href: str, *, site_config: SiteConfig) -> bool:
    if not href:
        return False
    parsed = urlparse(href)
    path = parsed.path.lower()
    query = (parsed.query or "").lower()
    if "/bbcswebdav/" in path:
        return True
    if "xid=" in query:
        return True
    if site_config.is_trusted_host(parsed.hostname):
        return path.endswith((".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".zip", ".ris"))
    return False


def _filename_from_href_or_label(href: str, label: str) -> str:
    """Derive a deterministic filename for a BBML attachment anchor."""
    path_name = ""
    parsed = urlparse(href)
    if parsed.path:
        path_name = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    candidate = path_name or label
    return safe_filename(candidate, href)


def _external_link(href: str, attrs: dict[str, str], *, site_config: SiteConfig) -> dict[str, Any] | None:
    """The ``external_links`` row for an off-platform anchor, or None.

    Only non-Blackboard, non-trusted-attachment-source ``http://``/``https://``
    links qualify; the recorded label is the anchor's ``aria-label``.
    """
    if is_blackboard_url(href, site_config=site_config):
        return None
    if is_trusted_attachment_source_url(href, site_config=site_config):
        return None
    if not href.startswith(("http://", "https://")):
        return None
    return {"text": attrs.get("aria-label", "") or "", "href": href}


class _BbmlBodyParser(HTMLParser):
    """Collect text, attachment anchors and external links from a BBML body in one pass."""

    def __init__(self, *, site_config: SiteConfig) -> None:
        super().__init__()
        self.site = site_config
        self.attachments: list[Attachment] = []
        self.external_links: list[dict[str, Any]] = []
        self._text_parts: list[str] = []
        self._attachment_hrefs: set[str] = set()
        self._external_hrefs: set[str] = set()
        # Track the anchor currently being traversed so its visible text can be
        # used as the attachment label.
        self._anchor_depth = 0
        self._anchor_href: str | None = None
        self._anchor_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "a":
            values = {key.lower(): value or "" for key, value in attrs}
            href = values.get("href", "").strip()
            if href:
                self._record_external_link(href, values)
                self._anchor_depth = 1
                self._anchor_href = href
                self._anchor_text = []
        elif self._anchor_depth:
            self._anchor_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if not self._anchor_depth:
            return
        if tag.lower() == "a" and self._anchor_depth == 1:
            self._finish_anchor()
        else:
            self._anchor_depth = max(0, self._anchor_depth - 1)

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._anchor_depth:
            self._anchor_text.append(data)
        self._text_parts.append(data)

    def _record_external_link(self, href: str, attrs: dict[str, str]) -> None:
        if href in self._external_hrefs:
            return
        link = _external_link(href, attrs, site_config=self.site)
        if link is not None:
            self._external_hrefs.add(href)
            self.external_links.append(link)

    def _finish_anchor(self) -> None:
        href = self._anchor_href
        label = " ".join(part.strip() for part in self._anchor_text if part.strip())
        self._anchor_depth = 0
        self._anchor_href = None
        self._anchor_text = []
        # Dedup attachments by href while preserving order; BBML sometimes repeats
        # the same signed href in a preview control and a download link.
        if href and href not in self._attachment_hrefs and _looks_like_attachment_href(href, site_config=self.site):
            filename = _filename_from_href_or_label(href, label)
            self._attachment_hrefs.add(href)
            self.attachments.append(
                Attachment(
                    text=label or filename,
                    href=href,
                    mime_type=None,
                    source_kind="rest-bbml",
                    original_filename=filename,
                )
            )

    @property
    def text(self) -> str:
        return normalize_block(" ".join(self._text_parts))


def parse_body(body: str | None, *, site_config: SiteConfig) -> ParsedBody:
    """Convert a BBML ``body`` string into text, attachments and external links in one pass.

    Returns empty collections for empty/None bodies. Attachments and external
    links keep document order and are deduplicated by href. The body text
    preserves visible content with whitespace normalized via
    :func:`content_rules.normalize_block`. A malformed BBML fragment must not
    abort the crawl: whatever was gathered before the failure is returned.
    """
    if not body:
        return ParsedBody("", [], [])
    parser = _BbmlBodyParser(site_config=site_config)
    try:
        parser.feed(body)
        parser.close()
    except Exception:
        pass
    return ParsedBody(parser.text, parser.attachments, parser.external_links)


def classify_content_handler(handler_id: str | None) -> str:
    """Map a Blackboard ``contentHandler.id`` to a skill ``node_type`` hint.

    Used by the REST crawler so content nodes carry a consistent node_type
    vocabulary across all handler types.
    """
    handler = (handler_id or "").lower()
    if not handler:
        return "page"
    if handler == "resource/x-bb-lesson":
        return "module"
    if handler == "resource/x-bb-document":
        return "document"
    if handler == "resource/x-bb-file":
        return "document"
    if handler == "resource/x-bb-folder":
        return "module"
    if handler.startswith("resource/x-bb-blti"):
        return "lti_tool"
    if handler == "resource/x-bb-externallink":
        return "external"
    if handler == "resource/x-bb-assignment":
        return "assessment"
    if handler == "resource/x-bb-toollink":
        return "lti_tool"
    if handler == "resource/x-bb-discussionboard" or handler == "resource/x-bb-forum":
        return "discussion_forum"
    return "page"
