from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

from .archive_io import (
    atomic_write_json,
    atomic_write_text,
    safe_artifact_name,
    utc_now_iso,
)
from . import captions
from . import lti_http
from .resource_store import is_private_stage, write_stage_json
from .safe_fetch import FetchError
from .sync_models import Page
from .site_config import SiteConfig
from .url_policy import canonical_ultra_course_url, is_blackboard_url, is_panopto_url

if TYPE_CHECKING:
    from .browser_backend import BrowserSession
    from .cookie_store import CookieStore
    from .safe_fetch import HttpFetcher


POLL_INTERVAL_SECONDS = 0.25
# A Panopto folder id as a URL parameter (query or fragment) is an opaque bounded token;
# in HTML only a GUID-shaped ``folderID`` is trusted.
_FOLDER_ID_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_FOLDER_ID_IN_HTML = re.compile(
    r"folder[Ii][Dd]\W{0,3}"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
PANOPTO_SESSIONS_SOURCE = "panopto-api-sessions"


def captions_to_srt(captions_list: list[dict[str, Any]]) -> str:
    return captions.captions_to_srt(captions_list)


def captions_to_markdown(title: str, source_url: str, language: str, captions_list: list[dict[str, Any]]) -> str:
    return captions.captions_to_markdown(title, source_url, language, captions_list)


@dataclass(frozen=True)
class PanoptoLink:
    url: str
    course_root: Path
    page_id: str | None = None
    page_title: str | None = None
    link_title: str | None = None
    source_type: str = "page-link"

    @property
    def video_id(self) -> str:
        query = parse_qs(urlparse(self.url).query)
        return (query.get("id") or query.get("tid") or [""])[0]

    @property
    def is_tid(self) -> bool:
        return bool(parse_qs(urlparse(self.url).query).get("tid"))


def is_viewer_url(url: str, *, site_config: SiteConfig) -> bool:
    parsed = urlparse(url)
    if not is_panopto_url(url, site_config=site_config):
        return False
    query = parse_qs(parsed.query)
    if not (query.get("id") or query.get("tid")):
        return False
    return parsed.path in {"/Panopto/Pages/Viewer.aspx", "/Panopto/Pages/Embed.aspx"}


def extract_folder_id(final_url: str, html: str) -> str | None:
    """The Panopto folder an LTI launch landed on: a ``folderID``/``folderId`` URL parameter
    (query or fragment), else a GUID-shaped ``folderID`` in the HTML."""
    parsed = urlparse(final_url)
    for source in (parsed.query, parsed.fragment.lstrip("#?")):
        for key in ("folderID", "folderId"):
            values = parse_qs(source).get(key)
            if values:
                value = values[0].strip("\"'")
                if _FOLDER_ID_TOKEN.fullmatch(value):
                    return value
    match = _FOLDER_ID_IN_HTML.search(html or "")
    return match.group(1) if match else None


def fetch_folder_sessions(
    fetcher: HttpFetcher,
    folder_id: str,
    *,
    root: Path,
    site_config: SiteConfig,
    max_results: int = 100,
    max_pages: int = 25,
) -> list[PanoptoLink]:
    """List a Panopto folder's sessions through ``Data.svc/GetSessions`` over ``HttpFetcher``.

    Cookie auth, rate limits, origin policy and size caps all come from the fetcher. Pages
    are read until one comes back empty, ``TotalNumber`` is reached or ``max_pages`` is hit;
    every session with a ``DeliveryID`` becomes a viewer link, deduplicated.
    """
    origin = (site_config.panopto_origin or "").rstrip("/")
    if not origin:
        raise ValueError("Panopto origin is not configured")
    if max_results <= 0 or max_pages <= 0:
        raise ValueError("max_results and max_pages must be positive")
    endpoint = f"{origin}/Panopto/Services/Data.svc/GetSessions"
    policy = lambda url: is_panopto_url(url, site_config=site_config)
    links: list[PanoptoLink] = []
    seen: set[str] = set()
    fetched = 0
    for page in range(max_pages):
        payload = fetcher.post_json(
            endpoint,
            {"queryParameters": {"folderID": folder_id, "maxResults": max_results, "page": page}},
            url_policy=policy,
        )
        # Panopto's ASP.NET WCF Data.svc wraps responses in {"d": {"Results": ..., "TotalNumber": ...}}.
        envelope = payload.get("d") if isinstance(payload, dict) and isinstance(payload.get("d"), dict) else payload
        results = envelope.get("Results") if isinstance(envelope, dict) else None
        if not isinstance(results, list) or not results:
            break
        for session in results:
            if not isinstance(session, dict):
                continue
            delivery_id = str(session.get("DeliveryID") or "").strip()
            if not delivery_id:
                continue
            viewer_url = f"{origin}/Panopto/Pages/Viewer.aspx?id={quote(delivery_id, safe='')}"
            if viewer_url in seen:
                continue
            seen.add(viewer_url)
            links.append(PanoptoLink(
                viewer_url,
                course_root=root,
                link_title=str(session.get("SessionName") or "") or None,
                source_type=PANOPTO_SESSIONS_SOURCE,
            ))
        fetched += len(results)
        total = envelope.get("TotalNumber") if isinstance(envelope, dict) else None
        if isinstance(total, int) and not isinstance(total, bool) and fetched >= total:
            break
    return links


def canonical_viewer_url(url: str, *, site_config: SiteConfig) -> str:
    if not is_viewer_url(url, site_config=site_config):
        raise ValueError("Unsupported Panopto viewer URL")
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    key = "id" if query.get("id") else "tid"
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", urlencode({key: query[key][0]}), ""))


def add_unique_link(links: dict[str, PanoptoLink], link: PanoptoLink, *, site_config: SiteConfig) -> None:
    try:
        canonical = canonical_viewer_url(link.url, site_config=site_config)
    except ValueError:
        return
    links.setdefault(canonical, replace(link, url=canonical))


def iter_panopto_links(
    root: Path,
    *,
    pages: list[Page],
    site_config: SiteConfig,
) -> list[PanoptoLink]:
    site = site_config
    links: dict[str, PanoptoLink] = {}
    for page in pages:
        for item in page.external_links + [a.to_dict() for a in page.attachments] + page.child_links:
            add_unique_link(links, PanoptoLink(
                item.get("href") or "", course_root=root.resolve(),
                page_id=page.content_id, page_title=page.title,
                link_title=item.get("text") or item.get("title"),
                source_type="archived-page-link",
            ), site_config=site)
    return list(links.values())


def archived_panopto_tools(
    pages: list[Page],
    *,
    site_config: SiteConfig,
) -> list[dict[str, Any]]:
    site = site_config
    tools: dict[str, dict[str, Any]] = {}
    for page in pages:
        for item in page.external_links:
            href = str(item.get("href") or "")
            handle = str(item.get("handle") or "").lower()
            kind = str(item.get("kind") or "")
            if (
                handle != "panopto"
                or kind != "lti_launch"
                or not is_blackboard_url(href, prefixes=("/webapps/blackboard/execute/blti/launchPlacement",), site_config=site)
            ):
                continue
            tools.setdefault(href, {
                "text": item.get("text") or "Panopto",
                "href": href,
                "placementId": item.get("placement_id") or "",
                "handle": item.get("handle") or "panopto",
                "source": "ultra-books-and-tools-archive",
            })
    return list(tools.values())


def blackboard_course_menu_script(course_id: str) -> str:
    return f"""
(async () => {{
  const courseId = {json.dumps(course_id)};
  const [classicResult, ultraResult] = await Promise.all([
    (async () => {{
      try {{
        const url = `/webapps/blackboard/content/courseMenu.jsp?course_id=${{encodeURIComponent(courseId)}}`;
        const resp = await fetch(url, {{ credentials: 'same-origin' }});
        const status = resp.status;
        if (!resp.ok) return {{ status, tools: [] }};
        const html = await resp.text();
        const doc = new DOMParser().parseFromString(html || '', 'text/html');
        const rows = [...doc.querySelectorAll('a')].map(a => {{
          const text = (a.textContent || '').replace(/\\s+/g, ' ').trim();
          const href = a.getAttribute('href') ? new URL(a.getAttribute('href'), location.origin).href : '';
          return {{ text, href, source: 'classic-course-menu' }};
        }});
        const tools = rows.filter(item => {{
          const haystack = `${{item.text}} ${{item.href}}`.toLowerCase();
          return haystack.includes('panopto') ||
            haystack.includes('tool_id=_8082_1') ||
            (haystack.includes('launchplacement') && haystack.includes('panopto'));
        }});
        return {{ status, tools }};
      }} catch (_) {{
        return {{ status: 0, tools: [] }};
      }}
    }})(),
    (async () => {{
      try {{
        const url = `/learn/api/public/v1/lti/placements?courseId=${{encodeURIComponent(courseId)}}&type=Application`;
        const resp = await fetch(url, {{ credentials: 'same-origin' }});
        const status = resp.status;
        if (!resp.ok) return {{ status, tools: [] }};
        const payload = JSON.parse((await resp.text()) || '{{}}');
        const placements = payload.results || [];
        const tools = placements.filter(item => {{
          const haystack = `${{item.name || ''}} ${{item.handle || ''}} ${{item.url || ''}}`.toLowerCase();
          return item.allowStudents !== false && haystack.includes('panopto');
        }}).map(item => {{
          const launch = new URL(item.launchLink || '', location.origin);
          launch.searchParams.set('course_id', courseId);
          launch.searchParams.set('from_ultra', 'true');
          return {{
            text: item.name || 'Panopto',
            href: launch.href,
            placementId: item.id || '',
            handle: item.handle || '',
            source: 'ultra-books-and-tools'
          }};
        }});
        return {{ status, tools }};
      }} catch (_) {{
        return {{ status: 0, tools: [] }};
      }}
    }})()
  ]);
  const seen = new Set();
  const panoptoTools = [...classicResult.tools, ...ultraResult.tools].filter(item => {{
    if (!item.href || seen.has(item.href)) return false;
    seen.add(item.href);
    return true;
  }});
  return JSON.stringify({{
    courseId,
    panoptoTools,
    classicStatus: classicResult.status,
    ultraStatus: ultraResult.status,
    settled: classicResult.status === 200 && ultraResult.status === 200
  }});
}})()
"""


def panopto_page_info_script() -> str:
    return """
(() => {
  const links = [];
  const seen = new Set();
  const push = (a) => {
    if (!a?.href) return;
    if (!/\\/Panopto\\/Pages\\/(Viewer|Embed)\\.aspx/.test(a.href)) return;
    const url = new URL(a.href, location.href);
    if (!url.searchParams.get('id') && !url.searchParams.get('tid')) return;
    const href = url.href;
    if (seen.has(href)) return;
    seen.add(href);
    links.push({ text: (a.textContent || '').replace(/\\s+/g, ' ').trim(), href });
  };
  for (const selector of [
    '#listViewContainer tbody > tr a.detail-title',
    '#detailsTable tbody > tr a.detail-title',
    '#thumbnailGrid > li a.detail-title',
    'a.detail-title',
    'a[href*="/Panopto/Pages/Viewer.aspx"]',
    'a[href*="/Panopto/Pages/Embed.aspx"]'
  ]) {
    document.querySelectorAll(selector).forEach(push);
  }
  const iframes = [...document.querySelectorAll('iframe')].map(f => f.src).filter(Boolean);
  return JSON.stringify({
    url: location.href,
    title: document.title || '',
    text: (document.body?.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 1200),
    iframes,
    links
  });
})()
"""


def _page_links(info: dict[str, Any], root: Path, *, site_config: SiteConfig) -> list[PanoptoLink]:
    site = site_config
    links: dict[str, PanoptoLink] = {}
    current_url = str(info.get("url") or "")
    if is_viewer_url(current_url, site_config=site):
        add_unique_link(links, PanoptoLink(
            current_url,
            course_root=root,
            link_title=info.get("title"),
            source_type="course-menu-current-viewer",
        ), site_config=site)
    for item in info.get("links") or []:
        add_unique_link(links, PanoptoLink(
            item.get("href") or "",
            course_root=root,
            link_title=item.get("text") or None,
            page_title=info.get("title") or None,
            source_type="course-menu-recordings",
        ), site_config=site)
    return list(links.values())


class _CourseMenuAnchorParser(HTMLParser):
    """Extract ``(text, raw_href)`` pairs from ``<a>`` elements in classic course-menu HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, str]] = []
        self._in_anchor = False
        self._current_href = ""
        self._current_text: list[str] = []

    def _flush(self) -> None:
        if not self._in_anchor:
            return
        text = re.sub(r"\s+", " ", "".join(self._current_text)).strip()
        self.anchors.append((text, self._current_href))
        self._in_anchor = False
        self._current_href = ""
        self._current_text = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        self._flush()
        raw_href = ""
        for key, value in attrs:
            if key.lower() == "href" and value:
                raw_href = value
                break
        self._in_anchor = True
        self._current_href = raw_href
        self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._in_anchor:
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a":
            self._flush()

    def close(self) -> None:
        self._flush()
        super().close()


def _resolve_origin_href(raw_href: str, origin: str) -> str:
    cleaned = (raw_href or "").strip()
    if not cleaned:
        return ""
    try:
        return urljoin(origin.rstrip("/") + "/", cleaned)
    except ValueError:
        return ""


def parse_classic_course_menu_panopto_tools(html: str, *, site_config: SiteConfig) -> list[dict[str, Any]]:
    """Parse classic ``courseMenu.jsp`` HTML for Panopto tool links (parity with ``blackboard_course_menu_script``)."""
    parser = _CourseMenuAnchorParser()
    parser.feed(html or "")
    parser.close()
    tools: list[dict[str, Any]] = []
    for text, raw_href in parser.anchors:
        href = _resolve_origin_href(raw_href, site_config.origin)
        haystack = f"{text} {href}".lower()
        if (
            "panopto" in haystack
            or "tool_id=_8082_1" in haystack
            or ("launchplacement" in haystack and "panopto" in haystack)
        ):
            tools.append({"text": text, "href": href, "source": "classic-course-menu"})
    return tools


def parse_ultra_lti_panopto_tools(payload: Any, *, course_id: str, site_config: SiteConfig) -> list[dict[str, Any]]:
    """Parse ``/learn/api/public/v1/lti/placements`` JSON for Panopto tool launches."""
    if not isinstance(payload, dict):
        return []
    placements = payload.get("results")
    if not isinstance(placements, list):
        return []
    base = site_config.origin.rstrip("/") + "/"
    tools: list[dict[str, Any]] = []
    for item in placements:
        if not isinstance(item, dict):
            continue
        if item.get("allowStudents") is False:
            continue
        haystack = f"{item.get('name') or ''} {item.get('handle') or ''} {item.get('url') or ''}".lower()
        if "panopto" not in haystack:
            continue
        raw_launch = str(item.get("launchLink") or "").strip()
        try:
            resolved = urljoin(base, raw_launch)
            parsed = urlparse(resolved)
        except ValueError:
            continue
        params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        params["course_id"] = course_id
        params["from_ultra"] = "true"
        href = urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(params), parsed.fragment))
        tools.append({
            "text": str(item.get("name") or "Panopto"),
            "href": href,
            "placementId": str(item.get("id") or ""),
            "handle": str(item.get("handle") or ""),
            "source": "ultra-books-and-tools",
        })
    return tools


def _discover_course_menu_panopto_tools_http(
    fetcher: HttpFetcher,
    *,
    course_id: str,
    site_config: SiteConfig,
) -> list[dict[str, Any]]:
    """Query classic course menu HTML and Ultra LTI placements over ``HttpFetcher``."""
    origin = site_config.origin.rstrip("/")
    encoded_course_id = _encode_uri_component(course_id)
    classic_url = f"{origin}/webapps/blackboard/content/courseMenu.jsp?course_id={encoded_course_id}"
    ultra_url = f"{origin}/learn/api/public/v1/lti/placements?courseId={encoded_course_id}&type=Application"

    try:
        classic_html = fetcher.fetch_text(classic_url, url_policy=site_config.matches_origin)
        classic_tools = parse_classic_course_menu_panopto_tools(classic_html, site_config=site_config)
    except FetchError:
        classic_tools = []

    try:
        ultra_payload = fetcher.fetch_json(ultra_url, url_policy=site_config.matches_origin)
        ultra_tools = parse_ultra_lti_panopto_tools(ultra_payload, course_id=course_id, site_config=site_config)
    except FetchError:
        ultra_tools = []

    seen: set[str] = set()
    panopto_tools: list[dict[str, Any]] = []
    for item in (*classic_tools, *ultra_tools):
        href = str(item.get("href") or "")
        if not href or href in seen:
            continue
        seen.add(href)
        panopto_tools.append(item)
    return panopto_tools


def supports_inline_cookie_capture(browser: Any, cookie_store: Any) -> bool:
    """Return True when ``browser`` and ``cookie_store`` support inline LTI cookie capture."""
    return (
        callable(getattr(browser, "open_and_poll_json", None))
        and cookie_store is not None
        and hasattr(cookie_store, "domains")
        and callable(getattr(cookie_store, "update", None))
    )


def _resolve_panopto_tool_links_http(
    fetcher: HttpFetcher,
    root: Path,
    tool_url: str,
    *,
    site_config: SiteConfig,
    cookie_store: CookieStore,
) -> list[PanoptoLink] | None:
    """Pure-HTTP LTI launch → folder listing; ``None`` when the browser must take over.

    ``SessionRequired`` propagates (never masked by a fallback); ``LtiHttpError`` and
    ``FetchError`` mean this tenant's handshake is not replayable over HTTP, and a landing
    page without a ``folderID`` cannot be listed, so the browser resolves it instead.
    """
    try:
        result = lti_http.launch_lti_http(
            tool_url,
            site_config=site_config,
            target_origin=site_config.panopto_origin or "",
            cookie_store=cookie_store,
            transport=lti_http.transport_for(fetcher),
        )
        if is_viewer_url(result.final_url, site_config=site_config):
            return [PanoptoLink(result.final_url, course_root=root, source_type="course-menu-current-viewer")]
        folder_id = extract_folder_id(result.final_url, result.html)
        if not folder_id:
            return None
        return fetch_folder_sessions(fetcher, folder_id, root=root, site_config=site_config)
    except (lti_http.LtiHttpError, FetchError):
        return None


def bootstrap_cookies_http(
    tool_url: str,
    *,
    fetcher: HttpFetcher,
    site_config: SiteConfig,
    cookie_store: CookieStore,
) -> list[dict[str, Any]]:
    """Mint Panopto cookies through the pure-HTTP LTI launch; empty when the browser must bootstrap.

    ``launch_lti_http`` merges the minted cookies into ``cookie_store`` itself. ``SessionRequired``
    propagates; ``LtiHttpError``/``FetchError`` mean the handshake is not replayable here.
    """
    try:
        result = lti_http.launch_lti_http(
            tool_url,
            site_config=site_config,
            target_origin=site_config.panopto_origin or "",
            cookie_store=cookie_store,
            transport=lti_http.transport_for(fetcher),
        )
    except (lti_http.LtiHttpError, FetchError):
        return []
    return result.cookies


def resolve_panopto_tool_links(
    browser: BrowserSession,
    root: Path,
    tool_url: str,
    *,
    wait_seconds: float,
    retry_count: int,
    site_config: SiteConfig,
    cookie_store: CookieStore | None = None,
    fetcher: HttpFetcher | None = None,
) -> list[PanoptoLink]:
    """Resolve one LTI tool's recording links: over HTTP first, else in one ego-browser subprocess.

    With ``fetcher`` and ``cookie_store``, the launch is replayed over HTTP (``lti_http``)
    and the folder is listed through ``GetSessions``; only an unreplayable handshake or an
    unlisted landing page falls back to the browser (``SessionRequired`` propagates).

    Reads repeat within ``wait_seconds * retry_count``; no sleep follows the last read.
    With ``cookie_store``, LTI-minted Panopto cookies are captured and injected inline.
    """
    site = site_config
    if not is_blackboard_url(tool_url, prefixes=("/webapps/blackboard/",), site_config=site):
        return []
    if fetcher is not None and cookie_store is not None and site.panopto_origin:
        http_links = _resolve_panopto_tool_links_http(
            fetcher, root, tool_url, site_config=site, cookie_store=cookie_store,
        )
        if http_links is not None:
            return http_links
    budget = wait_seconds * max(1, retry_count)
    panopto_origin = json.dumps(site.panopto_origin or "")
    ready_js = (
        "(data) => {"
        " if (!data) return false;"
        " if (Array.isArray(data.links) && data.links.length > 0) return true;"
        f" const panoptoOrigin = {panopto_origin};"
        " if (!panoptoOrigin || !matchesOrigin(data.url, panoptoOrigin)) return false;"
        " try {"
        "  const parsed = new URL(String(data.url));"
        "  if (parsed.pathname !== '/Panopto/Pages/Viewer.aspx' && parsed.pathname !== '/Panopto/Pages/Embed.aspx') return false;"
        "  return Boolean(parsed.searchParams.get('id') || parsed.searchParams.get('tid'));"
        " } catch (_) { return false; }"
        "}"
    )
    iframe_follow = {
        "skip_origins": [site.panopto_origin] if site.panopto_origin else [],
        "allow_origins": [site.panopto_origin] if site.panopto_origin else [],
        "allow_origin_prefixes": [
            {"origin": site.origin, "prefixes": ["/webapps/blackboard/execute/blti/"]},
        ],
    }
    can_capture_cookies = cookie_store is not None and supports_inline_cookie_capture(browser, cookie_store)
    poll_kwargs: dict[str, Any] = {
        "ready_js": ready_js,
        "timeout_seconds": budget,
        "poll_interval_seconds": POLL_INTERVAL_SECONDS,
        "iframe_follow": iframe_follow,
    }
    if can_capture_cookies and cookie_store is not None:
        poll_kwargs["cookie_urls"] = list(cookie_store.domains)
    final_info, cookies = browser.open_and_poll_json(
        tool_url,
        panopto_page_info_script(),
        **poll_kwargs,
    )
    if not isinstance(final_info, dict):
        return []
    if can_capture_cookies and cookie_store is not None and cookies is not None:
        cookie_store.update(cookies)
    return _page_links(final_info, root, site_config=site)


def discover_course_menu_panopto_links(
    root: Path,
    browser: BrowserSession,
    *,
    wait_seconds: float,
    retry_count: int,
    course_id: str,
    pages: list[Page],
    site_config: SiteConfig,
    fetcher: HttpFetcher | None = None,
    cookie_store: CookieStore | None = None,
) -> list[PanoptoLink]:
    site = site_config
    links: dict[str, PanoptoLink] = {}
    effective_cookie_store = cookie_store if cookie_store is not None else getattr(fetcher, "cookie_store", None)
    tools = archived_panopto_tools(pages, site_config=site)
    if not tools:
        if (
            fetcher is not None
            and callable(getattr(fetcher, "fetch_text", None))
            and callable(getattr(fetcher, "fetch_json", None))
        ):
            tools = _discover_course_menu_panopto_tools_http(fetcher, course_id=course_id, site_config=site)
        else:
            # Fallback for callers without HttpFetcher: run the menu fetch script in the browser.
            outline_url = canonical_ultra_course_url(course_id, site_config=site)
            menu_script = blackboard_course_menu_script(course_id)
            menu_info, _ = browser.open_and_poll_json(
                outline_url,
                menu_script,
                ready_js=(
                    "(data) => Boolean("
                    "data && ((Array.isArray(data.panoptoTools) && data.panoptoTools.length > 0)"
                    " || data.settled === true"
                    " || (data.classicStatus === 200 && data.ultraStatus === 200))"
                    ")"
                ),
                timeout_seconds=wait_seconds,
                poll_interval_seconds=POLL_INTERVAL_SECONDS,
            )
            tools = list(menu_info.get("panoptoTools") or []) if isinstance(menu_info, dict) else []
    for tool in tools:
        href = tool.get("href") or ""
        if not href:
            continue
        for link in resolve_panopto_tool_links(
            browser,
            root.resolve(),
            href,
            wait_seconds=wait_seconds,
            retry_count=retry_count,
            site_config=site,
            cookie_store=effective_cookie_store,
            fetcher=fetcher,
        ):
            add_unique_link(links, link, site_config=site)
    return list(links.values())


_CAPTION_WORKERS = 4
_AUTH_ERROR_PHRASES = (
    "unauthori",
    "sign in",
    "signin",
    "login",
    "log in",
    "not logged in",
    "session expired",
    "authentication",
)


class PanoptoAuthError(RuntimeError):
    """Raised when Panopto rejects cookies or redirects to sign-in."""


def _encode_uri_component(value: Any) -> str:
    """Match JavaScript ``encodeURIComponent`` escaping."""
    return quote(str(value), safe="-_.!~*'()")


def delivery_info_url(site_config: SiteConfig) -> str:
    """Return the configured Panopto ``DeliveryInfo.aspx`` endpoint URL."""
    if not site_config.panopto_origin:
        raise ValueError("Panopto origin is not configured")
    return f"{site_config.panopto_origin.rstrip('/')}/Panopto/Pages/Viewer/DeliveryInfo.aspx"


def delivery_form_body(video_id: str, is_tid: bool, language: Any = None) -> str:
    """Build the exact form-encoded POST body expected by ``DeliveryInfo.aspx``."""
    encoded_id = _encode_uri_component(video_id)
    has_language = language is not None and str(language) != ""
    if is_tid:
        if has_language:
            return (
                f"tid={encoded_id}&getCaptions=true"
                f"&language={_encode_uri_component(language)}&responseType=json"
            )
        return (
            f"&tid={encoded_id}&isLiveNotes=false&refreshAuthCookie=true"
            "&isActiveBroadcast=false&isEditing=false&isKollectiveAgentInstalled=false"
            "&isEmbed=false&responseType=json"
        )
    if has_language:
        return (
            f"deliveryId={encoded_id}&getCaptions=true"
            f"&language={_encode_uri_component(language)}&responseType=json"
        )
    return f"deliveryId={encoded_id}&isEmbed=true&responseType=json"


def panopto_cookie_header(fetcher: Any, *, site_config: SiteConfig) -> str:
    """The cookies a Panopto delivery request carries, or an empty string when there are none."""
    cookie_store = getattr(fetcher, "cookie_store", None)
    if cookie_store is None:
        return ""
    return str(cookie_store.cookie_header(delivery_info_url(site_config)) or "")


def has_panopto_cookies(fetcher: Any, *, site_config: SiteConfig) -> bool:
    """Return True when Panopto cookies are available (or no cookie store is attached)."""
    cookie_store = getattr(fetcher, "cookie_store", None)
    return cookie_store is None or bool(panopto_cookie_header(fetcher, site_config=site_config))


def _is_auth_fetch_error(exc: FetchError) -> bool:
    if exc.http_status == 401:
        return True
    return exc.code in {"redirect_rejected", "non_json"}


def _is_auth_delivery_error(delivery: Any) -> bool:
    if not isinstance(delivery, dict):
        return False
    error_code = delivery.get("ErrorCode")
    if not error_code:
        return False
    if error_code == 401:
        return True
    message = str(delivery.get("ErrorMessage") or "").lower()
    return any(phrase in message for phrase in _AUTH_ERROR_PHRASES)


def fetch_delivery_info(
    fetcher: HttpFetcher,
    link: PanoptoLink,
    *,
    site_config: SiteConfig,
    max_caption_workers: int = _CAPTION_WORKERS,
) -> dict[str, Any]:
    """Fetch Panopto delivery metadata and captions via HTTP POST into ``{ok, delivery, captions}``.

    Raises ``PanoptoAuthError`` on rejected cookies or a sign-in redirect so callers
    can run a one-time browser auth bootstrap.
    """
    endpoint = delivery_info_url(site_config)
    policy = lambda url: is_panopto_url(url, site_config=site_config)

    try:
        delivery = fetcher.post_form_json(
            endpoint,
            delivery_form_body(link.video_id, link.is_tid),
            url_policy=policy,
        )
    except FetchError as exc:
        if _is_auth_fetch_error(exc):
            raise PanoptoAuthError(f"Panopto authentication required: {exc}") from exc
        if exc.http_status is not None:
            return {
                "ok": False,
                "delivery": {"ErrorCode": exc.http_status, "ErrorMessage": str(exc)},
                "captions": [],
            }
        raise

    if not isinstance(delivery, dict):
        return {
            "ok": False,
            "delivery": {"ErrorMessage": "invalid-delivery-response"},
            "captions": [],
        }
    if _is_auth_delivery_error(delivery):
        raise PanoptoAuthError(
            f"Panopto rejected delivery request (ErrorCode={delivery.get('ErrorCode')}): "
            f"{delivery.get('ErrorMessage') or 'authentication required'}"
        )
    if delivery.get("ErrorCode"):
        return {"ok": False, "delivery": delivery, "captions": []}

    detail = delivery.get("Delivery")
    raw_available = detail.get("AvailableCaptions") if isinstance(detail, dict) else None
    available = raw_available if isinstance(raw_available, list) else []
    languages = [
        item["Language"]
        for item in available
        if isinstance(item, dict) and item.get("Language") is not None and str(item.get("Language")) != ""
    ]

    def _fetch_caption(language: Any) -> dict[str, Any]:
        body = delivery_form_body(link.video_id, link.is_tid, language)
        try:
            content = fetcher.post_form_json(endpoint, body, url_policy=policy)
        except FetchError as exc:
            if _is_auth_fetch_error(exc):
                raise PanoptoAuthError(f"Panopto authentication required: {exc}") from exc
            if exc.http_status is not None:
                content = {"ErrorCode": exc.http_status, "ErrorMessage": str(exc)}
            else:
                raise
        return {"language": language, "content": content}

    if len(languages) >= 2 and max_caption_workers > 1:
        workers = min(max_caption_workers, len(languages))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            caption_rows = list(pool.map(_fetch_caption, languages))
    else:
        caption_rows = [_fetch_caption(lang) for lang in languages]

    return {"ok": True, "delivery": delivery, "captions": caption_rows}


def safe_caption_items(captions_list: Any) -> list[dict[str, Any]]:
    return captions.safe_caption_items(captions_list)


def safe_delivery_summary(delivery: dict[str, Any], caption_languages: list[str] | None = None) -> dict[str, Any]:
    raw_detail = delivery.get("Delivery") if isinstance(delivery, dict) else None
    detail = raw_detail if isinstance(raw_detail, dict) else {}
    recording: dict[str, Any] = {}
    for source_key, output_key in (
        ("SessionName", "title"),
        ("Title", "alternate_title"),
        ("Duration", "duration_seconds"),
        ("SessionStartTime", "started_at"),
        ("Status", "status"),
        ("IsBroadcast", "is_broadcast"),
    ):
        value = detail.get(source_key)
        if isinstance(value, (str, int, float, bool)) and value not in ("", None):
            recording[output_key] = value
    raw_available = detail.get("AvailableCaptions")
    available = raw_available if isinstance(raw_available, list) else []
    languages = caption_languages or [
        str(item.get("Language") or "").strip()
        for item in available
        if isinstance(item, dict) and item.get("Language")
    ]
    return {
        "schema_version": 1,
        "kind": "panopto-recording-summary",
        "recording": recording,
        "caption_languages": sorted(set(language for language in languages if language)),
    }


def _write_stage_text(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="")


def save_transcripts(link: PanoptoLink, data: dict[str, Any], *, site_config: SiteConfig) -> dict[str, Any]:
    canonical_url = canonical_viewer_url(link.url, site_config=site_config)
    raw_delivery = data.get("delivery") if isinstance(data, dict) else None
    delivery = raw_delivery if isinstance(raw_delivery, dict) else {}
    if isinstance(data, dict) and data.get("ok") is False:
        return {"url": canonical_url, "status": "failed", "reason": delivery.get("ErrorMessage") or "delivery-error"}
    raw_detail = delivery.get("Delivery")
    detail = raw_detail if isinstance(raw_detail, dict) else {}
    session_name = detail.get("SessionName")
    alt_title = detail.get("Title")
    title = (
        (session_name if isinstance(session_name, str) and session_name.strip() else "")
        or (alt_title if isinstance(alt_title, str) and alt_title.strip() else "")
        or link.link_title
        or link.page_title
        or link.video_id
    )
    out_dir = link.course_root / "_blackboard" / "panopto" / safe_artifact_name(
        f"{title} {link.video_id}",
        fallback="panopto",
    )
    raw_captions = data.get("captions") if isinstance(data, dict) else None
    caption_sets = raw_captions if isinstance(raw_captions, list) else []
    out_dir.mkdir(parents=True, exist_ok=True)
    staged = is_private_stage(link.course_root)
    write_json = write_stage_json if staged else atomic_write_json
    write_text = _write_stage_text if staged else atomic_write_text
    caption_languages = [str(item.get("language") or "") for item in caption_sets if isinstance(item, dict)]
    write_json(out_dir / "delivery.json", safe_delivery_summary(delivery, caption_languages))
    write_json(out_dir / "source.json", {
        "source_url": canonical_url,
        "video_id": link.video_id,
        "is_tid": link.is_tid,
        "course_root": str(link.course_root),
        "blackboard_page_id": link.page_id,
        "blackboard_page_title": link.page_title,
        "link_title": link.link_title,
        "source_type": link.source_type,
        "captured_at": utc_now_iso(),
    })
    written: list[str] = []
    for item in caption_sets:
        if not isinstance(item, dict):
            continue
        language = safe_artifact_name(str(item.get("language") or "unknown"), fallback="unknown")
        captions = safe_caption_items(item.get("content") or [])
        if not captions:
            continue
        srt_path = out_dir / f"captions_{language}.srt"
        json_path = out_dir / f"captions_{language}.json"
        md_path = out_dir / f"transcript_{language}.md"
        write_text(srt_path, captions_to_srt(captions))
        write_json(json_path, captions)
        write_text(md_path, captions_to_markdown(title, canonical_url, language, captions))
        written.extend([str(srt_path), str(json_path), str(md_path)])
    return {"url": canonical_url, "status": "downloaded" if written else "no-captions", "out_dir": str(out_dir), "files": written}
