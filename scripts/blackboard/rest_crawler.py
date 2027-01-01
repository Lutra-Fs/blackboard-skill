"""REST API course crawler for Blackboard Ultra (the sole content source for the crawl stage).

Enumerates the course content tree via ``/learn/api/public/v1/courses/{courseId}/contents``
plus announcements, calendar items, LTI placements and per-file attachment endpoints,
returning ``Page`` objects with native ``_NNNNN_1`` content ids.
"""

from __future__ import annotations

import hashlib
import os
import time
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse, urlsplit

from .archive_io import ACQUISITION_ERRORS, ArchiveIntegrityError, safe_path_component, strip_unsafe_filename_chars
from .bbml import classify_content_handler, parse_body
from .content_rules import normalize_inline
from .browser_backend import SessionRequired
from .redaction import redact_urls_for_error, stable_url
from .safe_fetch import FetchError, RateLimitedError
from .sync_models import Attachment, Page
from .site_config import SiteConfig
from .url_policy import canonical_ultra_course_url, is_blackboard_url, require_blackboard_id


# Ultra UI route shells are navigation entries, not content nodes, so the REST
# contents endpoint omits them; synthesise them for the expected route ids.
_ROUTE_SHELLS: tuple[tuple[str, str, str], ...] = (
    ("outline", "outline", "ultra-outline"),
    ("calendar", "calendar", "ultra-calendar"),
    ("announcements", "announcements", "ultra-announcements"),
    ("discussions", "outline/discussionBoard", "ultra-discussions"),
    ("booksAndTools", "outline/booksAndTools", "ultra-books-and-tools"),
)

# Max reply nesting depth (route shell = 0, forum = 1, message = 2): deeper threads
# still record the message page but skip further fetches rather than RecursionError.
_MAX_DISCUSSION_REPLY_DEPTH = 32
_MAX_DISCUSSION_PAGE_ID_BYTES = 180


def _bounded_discussion_page_id(prefix: str, *parts: str) -> str:
    """Build a flat, deterministic discussion page id bounded well below POSIX NAME_MAX."""
    candidate = "-".join((prefix, *parts))
    if len(candidate.encode("utf-8")) <= _MAX_DISCUSSION_PAGE_ID_BYTES:
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    return f"{prefix}-sha256-{digest}"

# Optional minimum interval between REST calls (set BB_REST_DELAY in seconds to opt in).
_REST_CALL_DELAY_SECONDS = float(os.environ.get("BB_REST_DELAY", "0"))

# Bounded backoff for HTTP 429/503 only; 401/403/404 and SessionRequired propagate immediately.
_REST_RETRYABLE_HTTP_STATUSES: frozenset[int] = frozenset({429, 503})
_REST_MAX_RETRIES: int = 2
_REST_RETRY_BASE_DELAY_SECONDS: float = 0.5

# Pagination caps bound runaway ``paging.nextPage`` loops while fitting large courses.
_MAX_COLLECTION_PAGES: int = 500
_MAX_COLLECTION_ITEMS: int = 50_000


class RestCrawler:
    """Enumerate a course via Blackboard's REST API using the session's ``HttpFetcher``/``CookieStore``
    (the full cookie set, including ``HttpOnly`` ``BbRouter``, with no Bearer token or browser tab)."""

    def __init__(self, fetcher: Any, course_id: str, *, site_config: SiteConfig) -> None:
        self.fetcher = fetcher
        self.course_id = require_blackboard_id(course_id, label="Blackboard course id")
        self.site = site_config
        self._last_request_monotonic: float | None = None
        self.rest_status: dict[str, Any] = {
            "attempted": False,
            "pages": 0,
            "api_calls": 0,
            "errors": [],
        }

    def crawl(self) -> list[Page]:
        """Return the full course content tree as ``Page`` objects.

        Authentication interruptions propagate; a per-node failure is recorded in
        ``rest_status.errors`` and skipped, never aborting the whole crawl.
        """
        self.rest_status["attempted"] = True
        pages: list[Page] = []
        errors: list[dict[str, Any]] = []

        if self.site.ultra_supported:
            # Route shells first, so they appear at the top of the merged tree.
            pages.extend(self._route_shell_pages())

            try:
                pages.extend(self._announcement_pages(errors))
            except (SessionRequired, RateLimitedError):
                raise
            except (RestError, *ACQUISITION_ERRORS) as exc:
                errors.append({"phase": "announcements", "error": redact_urls_for_error(str(exc))})
            try:
                pages.extend(self._calendar_pages(errors))
            except (SessionRequired, RateLimitedError):
                raise
            except (RestError, *ACQUISITION_ERRORS) as exc:
                errors.append({"phase": "calendar", "error": redact_urls_for_error(str(exc))})
            try:
                pages.extend(self._books_and_tools_pages(errors))
            except (SessionRequired, RateLimitedError):
                raise
            except (RestError, *ACQUISITION_ERRORS) as exc:
                errors.append({"phase": "books_and_tools", "error": redact_urls_for_error(str(exc))})

        try:
            self._crawl_contents_recursive(pages, errors)
        except (SessionRequired, RateLimitedError):
            raise
        except (RestError, *ACQUISITION_ERRORS) as exc:
            errors.append({"phase": "bfs", "error": redact_urls_for_error(str(exc))})

        # The forum list endpoint returns 403 for students, so forum IDs must come
        # from forumlink ``contentDetailUrl`` values reached via courselink targets.
        if self.site.ultra_supported:
            try:
                pages.extend(self._discussion_pages(errors))
            except (SessionRequired, RateLimitedError):
                raise
            except (RestError, *ACQUISITION_ERRORS) as exc:
                errors.append({"phase": "discussions", "error": redact_urls_for_error(str(exc))})

        self.rest_status["pages"] = len(pages)
        self.rest_status["api_calls"] = int(self.rest_status.get("api_calls", 0))
        self.rest_status["errors"] = errors
        return pages

    def _route_shell_pages(self) -> list[Page]:
        """Synthesise top-level route pages that mirror the DOM ``route_id`` ids."""
        if not self.site.ultra_supported:
            return []
        pages: list[Page] = []
        for route_name, path, content_id in _ROUTE_SHELLS:
            url = f"{self.site.origin}/ultra/courses/{self.course_id}/{path}"
            pages.append(
                Page(
                    content_id=content_id,
                    title=_route_title(route_name),
                    parent_title=None,
                    parent_id=None,
                    depth=0,
                    breadcrumbs=[_route_title(route_name)],
                    url=url,
                    body_text="",
                    node_type_hint="route",
                )
            )
        return pages

    def _announcement_pages(
        self, errors: list[dict[str, Any]]
    ) -> list[Page]:
        """Fetch announcements as child Pages of ``ultra-announcements`` (clean HTML from the API)."""
        path = f"/learn/api/public/v1/courses/{self.course_id}/announcements"
        results = self._fetch_collection(path, phase="announcements", errors=errors)
        pages: list[Page] = []
        route_title = _route_title("announcements")
        for item in results:
            raw_ann_id = str(item.get("id") or "").strip()
            if not raw_ann_id:
                continue
            try:
                ann_id = require_blackboard_id(raw_ann_id, label="Blackboard announcement id")
            except ValueError as exc:
                errors.append({"phase": "announcements", "error": str(exc)})
                continue
            title = str(item.get("title") or ann_id).strip()
            body_html = item.get("body") if isinstance(item.get("body"), str) else ""
            body = parse_body(body_html, site_config=self.site)
            created = str(item.get("created") or "").strip()
            display_title = f"{title} ({created[:10]})" if created else title
            pages.append(
                Page(
                    content_id=ann_id,
                    title=display_title,
                    parent_title=route_title,
                    parent_id="ultra-announcements",
                    depth=1,
                    breadcrumbs=[route_title, display_title],
                    url=f"{self.site.origin}/ultra/courses/{self.course_id}/announcements",
                    body_text=body.text,
                    attachments=body.attachments,
                    node_type_hint="announcement",
                )
            )
        return pages

    def _calendar_pages(
        self, errors: list[dict[str, Any]]
    ) -> list[Page]:
        """Fetch calendar items as child Pages under the ``ultra-calendar`` route shell."""
        path = f"/learn/api/public/v1/calendars/items?courseId={self.course_id}"
        results = self._fetch_collection(path, phase="calendar", errors=errors)
        pages: list[Page] = []
        route_title = _route_title("calendar")
        for item in results:
            raw_cal_id = str(item.get("id") or "").strip()
            if not raw_cal_id:
                continue
            try:
                cal_id = require_blackboard_id(raw_cal_id, label="Blackboard calendar id")
            except ValueError as exc:
                errors.append({"phase": "calendar", "error": str(exc)})
                continue
            title = str(item.get("title") or cal_id).strip()
            cal_type = str(item.get("calendarType") or "").strip()
            start = str(item.get("start") or "").strip()
            end = str(item.get("end") or "").strip()
            body_text = _calendar_body_text(title, cal_type, start, end)
            display_title = f"{title} ({start[:10]})" if start else title
            pages.append(
                Page(
                    content_id=cal_id,
                    title=display_title,
                    parent_title=route_title,
                    parent_id="ultra-calendar",
                    depth=1,
                    breadcrumbs=[route_title, display_title],
                    url=f"{self.site.origin}/ultra/courses/{self.course_id}/calendar",
                    body_text=body_text,
                    node_type_hint="calendar",
                )
            )
        return pages

    def _discussion_pages(
        self, errors: list[dict[str, Any]]
    ) -> list[Page]:
        """Discover and capture discussion forums and messages.

        Forums live under the ``INTERACTIVE`` container as ``resource/x-bb-forumlink``
        nodes whose ``contentDetailUrl`` is ``/learn/api/v1/courses/{cid}/discussionboards/{confId}/forums/{forumId}``.
        Messages come from internal ``/learn/api/v1/`` (cookie-only, no XSRF header);
        bodies are ``{rawText, displayText}``.
        """
        route_title = _route_title("discussions")
        pages: list[Page] = []

        interactive = self._fetch_collection(
            f"/learn/api/v1/courses/{self.course_id}/contents/INTERACTIVE/children",
            phase="discussion-forums", errors=errors, optional_404=True,
        )
        for node in interactive:
            detail_url = str(node.get("contentDetailUrl") or "")
            if "/forums/" not in detail_url:
                continue
            raw_forum_id = detail_url.split("/forums/")[1].split("/")[0].split("?")[0]
            if not raw_forum_id:
                continue
            try:
                forum_id = require_blackboard_id(raw_forum_id, label="Blackboard forum id")
            except ValueError as exc:
                errors.append({"phase": "discussion-forums", "error": str(exc)})
                continue
            forum_title = str(node.get("title") or forum_id).strip()
            forum_page_id = _bounded_discussion_page_id("discussion-forum", forum_id)
            pages.append(
                Page(
                    content_id=forum_page_id,
                    title=forum_title,
                    parent_title=route_title,
                    parent_id="ultra-discussions",
                    depth=1,
                    breadcrumbs=[route_title, forum_title],
                    url=f"{self.site.origin}/ultra/courses/{self.course_id}/engagement/discussion",
                    body_text="",
                    node_type_hint="discussion_forum",
                )
            )
            messages = self._fetch_collection(
                f"/learn/api/v1/courses/{self.course_id}/discussionboards/default/forums/{forum_id}/messages",
                phase=f"discussion-messages-{forum_id}", errors=errors, optional_404=True,
            )
            visited_ids: set[str] = set()
            for message in messages:
                self._append_message_page(
                    pages, message, route_title, forum_title,
                    forum_page_id, forum_id, errors, depth=2,
                    visited_ids=visited_ids,
                )
        return pages

    def _append_message_page(
        self,
        pages: list[Page],
        message: dict[str, Any],
        route_title: str,
        parent_title: str,
        parent_page_id: str,
        forum_id: str,
        errors: list[dict[str, Any]],
        depth: int,
        breadcrumbs_prefix: list[str] | None = None,
        visited_ids: set[str] | None = None,
    ) -> None:
        """Build a Page for one discussion message and recurse into its replies."""
        raw_msg_id = str(message.get("id") or "").strip()
        if not raw_msg_id:
            return
        try:
            msg_id = require_blackboard_id(raw_msg_id, label="Blackboard message id")
        except ValueError as exc:
            errors.append({"phase": f"discussion-messages-{forum_id}", "error": str(exc)})
            return
        if visited_ids is None:
            visited_ids = set()
        if msg_id in visited_ids:
            return
        visited_ids.add(msg_id)
        msg_subject = str(message.get("subject") or "(no subject)").strip()
        raw_body = message.get("body")
        msg_body_html = ""
        if isinstance(raw_body, dict):
            msg_body_html = str(raw_body.get("rawText") or raw_body.get("displayText") or "")
        elif isinstance(raw_body, str):
            msg_body_html = raw_body
        msg_body = parse_body(msg_body_html, site_config=self.site)
        # Author: replies carry givenName/familyName; top-level posts carry userId.
        given = str(message.get("givenName") or "").strip()
        family = str(message.get("familyName") or "").strip()
        author = f"{given} {family}".strip() or str(message.get("userId") or "").strip()
        created = str(message.get("postDate") or message.get("createdDate") or "").strip()
        meta_parts = [
            part for part in (
                f"Author: {author}" if author else "",
                f"Posted: {created[:10]}" if created else "",
            ) if part
        ]
        full_body = ("\n".join(meta_parts) + "\n\n" + msg_body.text).strip() if meta_parts else msg_body.text
        msg_display = f"{msg_subject} ({created[:10]})" if created else msg_subject
        crumbs = (breadcrumbs_prefix or [route_title, parent_title]) + [msg_display]
        msg_page_id = _bounded_discussion_page_id("discussion-forum", forum_id, msg_id)
        pages.append(
            Page(
                content_id=msg_page_id,
                title=msg_display,
                parent_title=parent_title,
                parent_id=parent_page_id,
                depth=depth,
                breadcrumbs=crumbs,
                url=f"{self.site.origin}/ultra/courses/{self.course_id}/engagement/discussion",
                body_text=full_body,
                attachments=msg_body.attachments,
                node_type_hint="discussion_message",
            )
        )
        status = message.get("messageStatus")
        num_children = 0
        if isinstance(status, dict):
            try:
                num_children = int(status.get("numberOfChildren") or 0)
            except (TypeError, ValueError):
                num_children = 0
        if num_children > 0 and depth < _MAX_DISCUSSION_REPLY_DEPTH:
            replies = self._fetch_collection(
                f"/learn/api/v1/courses/{self.course_id}/discussionboards/default/forums/{forum_id}/messages/{msg_id}/replies",
                phase=f"discussion-replies-{forum_id}-{msg_id}", errors=errors, optional_404=True,
            )
            for reply in replies:
                self._append_message_page(
                    pages, reply, route_title, msg_display,
                    msg_page_id, forum_id, errors,
                    depth=depth + 1, breadcrumbs_prefix=crumbs,
                    visited_ids=visited_ids,
                )

    def _books_and_tools_pages(
        self, errors: list[dict[str, Any]]
    ) -> list[Page]:
        """Fetch student-visible LTI placements into ``lti_tool`` Pages.

        Each carries the ``external_links`` block (``handle``/``kind="lti_launch"``) Panopto/
        Reading List select on. REST avoids the DOM tab's lazy LTI iframe and auto-redirect.
        """
        path = (
            f"/learn/api/public/v1/lti/placements"
            f"?courseId={self.course_id}&type=Application"
        )
        results = self._fetch_collection(path, phase="books_and_tools", errors=errors)
        pages: list[Page] = []
        route_title = _route_title("booksAndTools")
        for placement in results:
            # ``allowStudents`` is the REST equivalent of the UI visibility filter.
            if placement.get("allowStudents") is not True:
                continue
            availability = placement.get("availability")
            if isinstance(availability, dict) and str(availability.get("available") or "").lower() != "yes":
                continue
            raw_placement_id = str(placement.get("id") or "")
            raw_handle = str(placement.get("handle") or "")
            placement_id = normalize_inline(raw_placement_id)
            handle = normalize_inline(raw_handle)
            launch_link = str(placement.get("launchLink") or "")
            launch_url = build_lti_launch_url(launch_link, self.course_id, site_config=self.site)
            if not handle or launch_url is None:
                continue
            try:
                if placement_id:
                    safe_placement_id = _validate_lti_identifier(
                        raw_placement_id, label="Blackboard LTI placement id"
                    )
                    content_id = safe_path_component(
                        f"ultra-lti-{safe_placement_id}", label="Blackboard LTI content id"
                    )
                    placement_id = safe_placement_id
                else:
                    safe_handle = _validate_lti_identifier(
                        raw_handle, label="Blackboard LTI handle"
                    )
                    content_id = safe_path_component(
                        f"ultra-lti-{safe_handle}", label="Blackboard LTI content id"
                    )
                    handle = safe_handle
            except (ArchiveIntegrityError, ValueError) as exc:
                errors.append({"phase": "books_and_tools", "error": str(exc)})
                continue
            title = normalize_inline(str(placement.get("name") or handle)) or handle
            description = normalize_inline(str(placement.get("description") or ""))
            provider_url = str(placement.get("url") or "").strip()
            external_links: list[dict[str, Any]] = [{
                "text": title,
                "href": launch_url,
                "kind": "lti_launch",
                "handle": handle,
                "placement_id": placement_id,
                "launch_in_new_window": bool(placement.get("launchInNewWindow")),
            }]
            if provider_url:
                external_links.append({
                    "text": f"{title} provider",
                    "href": provider_url,
                    "kind": "lti_provider",
                    "handle": handle,
                    "placement_id": placement_id,
                })
            pages.append(
                Page(
                    content_id=content_id,
                    title=title,
                    parent_title=route_title,
                    parent_id="ultra-books-and-tools",
                    depth=1,
                    breadcrumbs=[route_title, title],
                    url=launch_url,
                    body_text=description or title,
                    external_links=external_links,
                    node_type_hint="lti_tool",
                )
            )
        return pages

    def _crawl_contents_recursive(
        self,
        pages: list[Page],
        errors: list[dict[str, Any]],
    ) -> None:
        """Fetch the content tree via paginated ``?recursive=true`` calls (up to 200 nodes/page,
        ``paging.nextPage`` cursor) and rebuild breadcrumbs/depth from ``parentId``.

        ``resource/x-bb-file`` nodes have an empty body, so their file attachments come
        from a batch pass over the ``/attachments`` endpoint.
        """
        results = self._fetch_collection(
            f"/learn/api/public/v1/courses/{self.course_id}/contents?recursive=true",
            phase="contents-recursive",
            errors=errors,
        )
        if not results:
            return

        valid_nodes: list[tuple[str, dict[str, Any]]] = []
        id_to_node: dict[str, dict[str, Any]] = {}
        for node in results:
            raw_id = str(node.get("id") or "").strip()
            if not raw_id:
                continue
            try:
                content_id = require_blackboard_id(raw_id, label="Blackboard content id")
            except ValueError as exc:
                errors.append({"phase": "contents-recursive", "error": str(exc)})
                continue
            valid_nodes.append((content_id, node))
            id_to_node.setdefault(content_id, node)

        # The attachments endpoint returns HTTP 400 for Ultra document nodes on this
        # Blackboard instance, so it is queried only for x-bb-file nodes; document
        # filenames come from the CDN's Content-Disposition at download time instead.
        file_attachments: dict[str, list[Attachment]] = {}
        file_node_ids = [
            nid
            for nid, node in id_to_node.items()
            if _handler_id(node) == "resource/x-bb-file"
        ]
        for nid in file_node_ids:
            try:
                atts = self._fetch_file_attachments(nid, errors)
                if atts:
                    file_attachments[nid] = atts
            except (SessionRequired, RateLimitedError):
                raise
            except (RestError, *ACQUISITION_ERRORS) as exc:
                errors.append({"phase": "file-attachments", "content_id": nid, "error": str(exc)})

        id_to_title = {
            nid: str(node.get("title") or nid).strip()
            for nid, node in id_to_node.items()
        }
        breadcrumb_cache: dict[str, list[str]] = {}

        def breadcrumbs_for(nid: str) -> tuple[list[str], int, str]:
            node = id_to_node.get(nid)
            if not node:
                return [], 0, ""
            parent_id = node.get("parentId")
            if parent_id and parent_id in id_to_node:
                parent_title = id_to_title.get(parent_id, str(parent_id))
            elif parent_id:
                parent_title = str(parent_id)
            else:
                parent_title = ""

            if nid in breadcrumb_cache:
                cached = breadcrumb_cache[nid]
                return cached, len(cached) - 1, parent_title

            chain: list[str] = []
            seen: set[str] = set()
            current: str | None = nid
            base_crumbs: list[str] = []

            while current is not None:
                if current in breadcrumb_cache:
                    base_crumbs = breadcrumb_cache[current]
                    break
                if current in seen:
                    base_crumbs = []  # cycle guard
                    break
                curr_node = id_to_node.get(current)
                if not curr_node:
                    base_crumbs = []
                    break
                seen.add(current)
                chain.append(current)
                next_parent = curr_node.get("parentId")
                if isinstance(next_parent, str) and next_parent in id_to_node:
                    current = next_parent
                else:
                    base_crumbs = []
                    break

            crumbs = base_crumbs
            for node_id in reversed(chain):
                crumbs = [*crumbs, id_to_title.get(node_id, node_id)]
                breadcrumb_cache[node_id] = crumbs

            result = breadcrumb_cache[nid]
            return result, len(result) - 1, parent_title

        for content_id, node in valid_nodes:
            title = str(node.get("title") or content_id).strip()
            crumbs, depth, parent_title = breadcrumbs_for(content_id)
            parent_id = node.get("parentId") or None
            handler_id = _handler_id(node)
            page = self._page_from_content(
                node=node,
                content_id=content_id,
                title=title,
                parent_id=parent_id,
                parent_title=parent_title,
                breadcrumbs=crumbs,
                depth=depth,
                handler_id=handler_id,
                extra_attachments=file_attachments.get(content_id),
            )
            if page is not None:
                pages.append(page)

    def _fetch_file_attachments(
        self, content_id: str, errors: list[dict[str, Any]]
    ) -> list[Attachment]:
        """Fetch a file node's ``/attachments`` list into ``Attachment`` rows; per-page errors go to *errors*."""
        content_id = require_blackboard_id(content_id, label="Blackboard content id")
        path = f"/learn/api/public/v1/courses/{self.course_id}/contents/{content_id}/attachments"
        results = self._fetch_collection(
            path, phase=f"file-attachments-{content_id}", errors=errors
        )
        attachments: list[Attachment] = []
        for item in results:
            raw_att_id = str(item.get("id") or "").strip()
            file_name = str(item.get("fileName") or "").strip()
            if not raw_att_id or not file_name:
                continue
            try:
                att_id = require_blackboard_id(raw_att_id, label="Blackboard attachment id")
            except ValueError as exc:
                errors.append({"phase": f"file-attachments-{content_id}", "error": str(exc)})
                continue
            download_url = (
                f"{self.site.origin}/learn/api/public/v1/courses/{self.course_id}"
                f"/contents/{content_id}/attachments/{att_id}/download"
            )
            attachments.append(
                Attachment(
                    text=file_name,
                    href=download_url,
                    mime_type=str(item.get("mimeType") or ""),
                    source_kind="rest-file-attachment",
                    original_filename=file_name,
                )
            )
        return attachments

    def _validate_rest_path(
        self, path: Any, *, allow_same_origin_url: bool = False
    ) -> str | None:
        """Validate a REST path (or same-origin REST URL) and normalize it to a relative ``/learn/api/`` path.

        Rejects whitespace/backslashes, ``//`` paths, ``..`` segments, fragments, and any other origin/port.
        """
        if not isinstance(path, str) or not path:
            return None
        if "\\" in path or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in path):
            return None
        candidate = path
        if allow_same_origin_url and candidate.lower().startswith(("http://", "https://")):
            if not self.site.matches_origin(candidate):
                return None
            parsed_abs = urlsplit(candidate)
            if parsed_abs.fragment:
                return None
            candidate = parsed_abs.path + (f"?{parsed_abs.query}" if parsed_abs.query else "")
        if not candidate.startswith("/learn/api/") or candidate.startswith("//"):
            return None
        url = f"{self.site.origin}{candidate}"
        if not self.site.matches_origin(url):
            return None
        parsed = urlsplit(url)
        if parsed.fragment or not parsed.path.startswith("/learn/api/"):
            return None
        decoded_path = unquote(parsed.path)
        if "\\" in decoded_path or any(seg == ".." for seg in decoded_path.split("/")):
            return None
        return candidate

    def _throttle_rest_call(self) -> None:
        """Enforce ``_REST_CALL_DELAY_SECONDS`` as a minimum start-to-start interval."""
        delay = _REST_CALL_DELAY_SECONDS
        if delay <= 0:
            return
        now = time.monotonic()
        if self._last_request_monotonic is not None:
            remaining = delay - (now - self._last_request_monotonic)
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_monotonic = time.monotonic()

    def _rest_get(self, path: str) -> Any:
        """Issue an authenticated REST GET: HTTP 429/503 get bounded backoff; other HTTP errors and ``SessionRequired`` never retry."""
        validated_path = self._validate_rest_path(path, allow_same_origin_url=False)
        if validated_path is None:
            safe_raw = redact_urls_for_error(path) if isinstance(path, str) else path
            raise RestError(f"Invalid Blackboard REST path: {safe_raw!r}")
        url = f"{self.site.origin}{validated_path}"
        for attempt in range(_REST_MAX_RETRIES + 1):
            self._throttle_rest_call()
            self.rest_status["api_calls"] = int(self.rest_status.get("api_calls", 0)) + 1
            try:
                return self.fetcher.fetch_json(url, url_policy=self.site.matches_origin)
            except (FetchError, RateLimitedError) as exc:
                status = exc.http_status
                # HttpFetcher already retried HTTP 429 with shared Retry-After backoff.
                if (
                    isinstance(exc, RateLimitedError)
                    or status not in _REST_RETRYABLE_HTTP_STATUSES
                    or attempt >= _REST_MAX_RETRIES
                ):
                    safe_path = stable_url(validated_path)
                    safe_exc = redact_urls_for_error(str(exc))
                    raise RestError(f"REST {safe_path} failed: {safe_exc}", http_status=status) from exc
                backoff = (
                    min(exc.retry_after, 30.0)
                    if exc.retry_after is not None
                    else _REST_RETRY_BASE_DELAY_SECONDS * (2 ** attempt)
                )
                time.sleep(backoff)
        raise AssertionError("unreachable")

    def _fetch_collection(
        self,
        path: str,
        *,
        phase: str,
        errors: list[dict[str, Any]],
        optional_404: bool = False,
    ) -> list[dict[str, Any]]:
        """Follow ``paging.nextPage`` and return the concatenated ``results`` (never aborting on one bad collection).

        With ``optional_404`` (discussions: courses without forums 404), page-1 404 is empty.
        Page-2+ failure sets ``pagination_truncated`` so ``crawl_policy`` refuses partial publish.
        """
        results: list[dict[str, Any]] = []
        next_path: Any = path
        page = 0
        visited: set[str] = set()
        while next_path:
            if page >= _MAX_COLLECTION_PAGES:
                errors.append({
                    "phase": f"{phase}-page-{page + 1}",
                    "error": f"pagination page limit exceeded ({_MAX_COLLECTION_PAGES} pages)",
                })
                self.rest_status["pagination_truncated"] = True
                self.rest_status["truncated_at_page"] = page + 1
                break
            normalized_path = self._validate_rest_path(next_path, allow_same_origin_url=True)
            if normalized_path is None or normalized_path in visited:
                errors.append({"phase": phase, "error": "invalid or repeated pagination cursor"})
                self.rest_status["pagination_truncated"] = True
                break
            visited.add(normalized_path)
            page += 1
            try:
                payload = self._rest_get(normalized_path)
            except RestError as exc:
                # A 404 on an optional collection (e.g. no discussion forums) is an empty result.
                if optional_404 and page == 1 and exc.http_status == 404:
                    break
                errors.append({
                    "phase": f"{phase}-page-{page}",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "http_status": exc.http_status,
                })
                if page > 1:
                    self.rest_status["pagination_truncated"] = True
                    self.rest_status["truncated_at_page"] = page
                break
            except (SessionRequired, RateLimitedError):
                raise
            except (*ACQUISITION_ERRORS,) as exc:  # RestError is handled above
                # Preserve the exception type so downstream diagnosis can
                # distinguish e.g. RestError (server/transport) from a bug.
                errors.append({
                    "phase": f"{phase}-page-{page}",
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                })
                if page > 1:
                    self.rest_status["pagination_truncated"] = True
                    self.rest_status["truncated_at_page"] = page
                break
            if not isinstance(payload, dict):
                errors.append({"phase": f"{phase}-page-{page}", "error": "non-dict payload"})
                if page > 1:
                    self.rest_status["pagination_truncated"] = True
                    self.rest_status["truncated_at_page"] = page
                break
            page_results = payload.get("results")
            if not isinstance(page_results, list):
                errors.append({"phase": f"{phase}-page-{page}", "error": "missing or non-list results"})
                if page > 1:
                    self.rest_status["pagination_truncated"] = True
                    self.rest_status["truncated_at_page"] = page
                break
            if any(not isinstance(item, dict) for item in page_results):
                errors.append({"phase":f"{phase}-page-{page}","error":"non-object collection item"})
                self.rest_status["pagination_truncated"] = True
                break
            if len(results) + len(page_results) > _MAX_COLLECTION_ITEMS:
                errors.append({
                    "phase": f"{phase}-page-{page}",
                    "error": f"pagination item limit exceeded ({_MAX_COLLECTION_ITEMS} items)",
                })
                self.rest_status["pagination_truncated"] = True
                self.rest_status["truncated_at_page"] = page
                break
            results.extend(page_results)
            paging = payload.get("paging")
            if paging is None:
                paging = {}
            if not isinstance(paging, dict):
                errors.append({"phase":f"{phase}-page-{page}","error":"invalid paging envelope"})
                self.rest_status["pagination_truncated"] = True
                break
            next_path = paging.get("nextPage")
        return results

    def _page_from_content(
        self,
        *,
        node: dict[str, Any],
        content_id: str,
        title: str,
        parent_id: str | None,
        parent_title: str,
        breadcrumbs: list[str],
        depth: int,
        handler_id: str | None,
        extra_attachments: list[Attachment] | None = None,
    ) -> Page | None:
        """Build a ``Page`` from a REST content node (pure: no network calls).

        ``extra_attachments`` supplies pre-fetched file attachments the recursive
        contents payload does not include.
        """
        body_raw = node.get("body")
        body = parse_body(body_raw if isinstance(body_raw, str) else None, site_config=self.site)
        body_text, attachments = body.text, body.attachments
        external_links: list[dict[str, Any]] = list(body.external_links)

        # Ultra stores the text shown beneath an item title in ``description``;
        # LTI assessment nodes commonly have no ``body`` at all.  Keep this
        # separate from the BBML body so the archive preserves the API's two
        # fields without inventing a synthetic body.
        description_raw = node.get("description")
        description = parse_body(
            description_raw if isinstance(description_raw, str) else None, site_config=self.site
        )
        description_text, description_attachments = description.text, description.attachments

        # Launch URLs live in contentHandler rather than the body; expose them for discovery.
        handler_attachments = _attachments_from_handler(node, handler_id)
        seen_hrefs = {a.href for a in attachments}
        description_only_attachments = [
            a for a in description_attachments if a.href not in seen_hrefs
        ]
        seen_hrefs.update(a.href for a in description_only_attachments)
        deduped_handler = [
            a for a in handler_attachments if a.href not in seen_hrefs
        ]
        seen_hrefs.update(a.href for a in deduped_handler)
        deduped_extra = [
            a for a in (extra_attachments or []) if a.href not in seen_hrefs
        ]
        all_attachments: list[Attachment] = [
            *attachments, *description_only_attachments,
            *deduped_handler, *deduped_extra,
        ]

        seen_links = {str(link.get("href") or "") for link in external_links}
        for link in description.external_links:
            href = str(link.get("href") or "")
            if href and href not in seen_links:
                external_links.append(link)
                seen_links.add(href)

        node_type_hint = classify_content_handler(handler_id)
        url = _content_url(self.course_id, content_id, handler_id, site_config=self.site)

        return Page(
            content_id=content_id,
            title=title,
            parent_title=parent_title or None,
            parent_id=parent_id,
            depth=depth,
            breadcrumbs=breadcrumbs,
            url=url,
            body_text=body_text,
            attachments=all_attachments,
            external_links=external_links,
            node_type_hint=node_type_hint,
            description_text=description_text,
            due_at=_due_at_from_node(node),
        )


class RestError(RuntimeError):
    """Raised when a Blackboard REST endpoint returns a non-2xx response."""

    def __init__(self, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


def _validate_lti_identifier(raw_value: str, *, label: str) -> str:
    """Validate an LTI placement ID or handle for safe use in page content IDs."""
    if strip_unsafe_filename_chars(raw_value) != raw_value:
        raise ValueError(f"Invalid {label}: {raw_value!r}")
    value = normalize_inline(raw_value)
    if ".." in value:
        raise ValueError(f"Invalid {label}: {raw_value!r}")
    return safe_path_component(value, label=label)


def _handler_id(node: dict[str, Any]) -> str | None:
    handler = node.get("contentHandler")
    if isinstance(handler, dict):
        return str(handler.get("id") or "") or None
    return None


def _route_title(route_name: str) -> str:
    titles = {
        "outline": "Content",
        "calendar": "Calendar",
        "announcements": "Announcements",
        "discussions": "Discussion Board",
        "booksAndTools": "Books & Tools",
    }
    return titles.get(route_name, route_name)


def _calendar_body_text(title: str, cal_type: str, start: str, end: str) -> str:
    parts = [f"Title: {title}" if title else "", f"Type: {cal_type}" if cal_type else ""]
    if start:
        parts.append(f"Start: {start}")
    if end:
        parts.append(f"End: {end}")
    return "\n".join(p for p in parts if p)


def _content_url(
    course_id: str,
    content_id: str,
    handler_id: str | None,
    *,
    site_config: SiteConfig,
) -> str:
    """Canonical Ultra outline deep link: the REST API returns no per-node URL."""
    return f"{canonical_ultra_course_url(course_id, site_config=site_config)}/document/{content_id}"


def build_lti_launch_url(
    launch_link: str,
    course_id: str,
    *,
    site_config: SiteConfig,
) -> str | None:
    """Join a placement ``launchLink`` to the origin, require the ``launchPlacement`` path and add
    ``course_id``/``from_ultra=true`` (None when missing or not a launch placement URL)."""
    if not launch_link:
        return None
    launch_url = urljoin(site_config.origin, launch_link)
    if not is_blackboard_url(
        launch_url,
        prefixes=("/webapps/blackboard/execute/blti/launchPlacement",),
        site_config=site_config,
    ):
        return None
    launch = urlparse(launch_url)
    query = dict(parse_qsl(launch.query, keep_blank_values=True))
    query.update({"course_id": course_id, "from_ultra": "true"})
    return urlunparse(launch._replace(query=urlencode(query)))


def _due_at_from_node(node: dict[str, Any]) -> str | None:
    """Return a current due timestamp from a REST content node.

    Grading sits inside ``contentHandler`` for LTI items and at the root for native
    assessments. ``customParameters.default_duedate`` is ignored: it is a tool default
    that can be stale or refer to another copy of the item.
    """
    candidates: list[Any] = [node.get("grading")]
    handler = node.get("contentHandler")
    if isinstance(handler, dict):
        candidates.append(handler.get("grading"))
    for grading in candidates:
        if not isinstance(grading, dict):
            continue
        due = grading.get("due")
        if isinstance(due, str) and due.strip():
            return due.strip()
    return None


def _attachments_from_handler(
    node: dict[str, Any], handler_id: str | None
) -> list[Attachment]:
    """Extract launch/external URLs from contentHandler for LTI/external nodes."""
    handler = node.get("contentHandler")
    if not isinstance(handler, dict) or not handler_id:
        return []
    handler_lower = handler_id.lower()

    if handler_lower == "resource/x-bb-externallink":
        url = str(handler.get("url") or "").strip()
        if url:
            title = str(node.get("title") or url)
            return [
                Attachment(
                    text=title,
                    href=url,
                    mime_type="text/html",
                    source_kind="rest-external-link",
                    original_filename=title,
                )
            ]

    if handler_lower.startswith("resource/x-bb-blti"):
        url = str(handler.get("url") or "").strip()
        if url:
            title = str(node.get("title") or url)
            placement = str(handler.get("placementHandle") or "").strip()
            label = f"{title} ({placement})" if placement else title
            return [
                Attachment(
                    text=label,
                    href=url,
                    mime_type="text/html",
                    source_kind="rest-lti-launch",
                    original_filename=title,
                )
            ]

    return []
