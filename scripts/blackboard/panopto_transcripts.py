from __future__ import annotations

import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlunparse

from .archive_io import (
    atomic_write_json,
    atomic_write_text,
    safe_artifact_name,
    utc_now_iso,
)
from . import captions
from .browser_backend import has_browser_method
from .fetch_errors import FetchError
from .sync_models import Page
from .site_config import SiteConfig
from .url_policy import is_blackboard_url, is_panopto_url

if TYPE_CHECKING:
    from .browser_backend import BrowserSession
    from .safe_fetch import HttpFetcher


POLL_INTERVAL_SECONDS = 0.25


def poll_until(read: Callable[[], Any], *, budget: float) -> Any:
    """Return the first non-None ``read()`` within ``budget`` seconds, else None.

    The first read runs at once and later reads every ``POLL_INTERVAL_SECONDS``.
    No sleep follows the last read, so a page that never settles costs at most
    ``budget``.
    """
    deadline = time.monotonic() + budget
    while True:
        result = read()
        if result is not None:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(POLL_INTERVAL_SECONDS, remaining))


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


def _links_on_page(info: dict[str, Any], *, site_config: SiteConfig) -> bool:
    return bool(info.get("links")) or is_viewer_url(str(info.get("url") or ""), site_config=site_config)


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


def _course_menu_ready(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("panoptoTools"):
        return True
    if payload.get("settled") is True:
        return True
    return payload.get("classicStatus") == 200 and payload.get("ultraStatus") == 200


def resolve_panopto_tool_links(
    browser: BrowserSession,
    root: Path,
    tool_url: str,
    *,
    wait_seconds: float,
    retry_count: int,
    site_config: SiteConfig,
) -> list[PanoptoLink]:
    """Open one LTI tool and read its recording links once the page has settled.

    The first read is used as is when it already answers. Later reads are
    polled within ``wait_seconds * retry_count``; no sleep follows the last.
    """
    site = site_config
    if not is_blackboard_url(tool_url, prefixes=("/webapps/blackboard/",), site_config=site):
        return []
    budget = wait_seconds * max(1, retry_count)
    if has_browser_method(browser, "open_and_poll_json"):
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
        final_info, _ = browser.open_and_poll_json(
            tool_url,
            panopto_page_info_script(),
            ready_js=ready_js,
            timeout_seconds=budget,
            poll_interval_seconds=POLL_INTERVAL_SECONDS,
            iframe_follow=iframe_follow,
        )
        return _page_links(final_info, root, site_config=site) if isinstance(final_info, dict) else []

    browser.open(tool_url)
    info: dict[str, Any] = browser.eval_json(panopto_page_info_script())
    if _links_on_page(info, site_config=site):
        return _page_links(info, root, site_config=site)

    # Blackboard wraps the LTI launch in a same-origin iframe. Navigating that
    # iframe URL as the top page lets Panopto complete the redirect and render
    # the sessions list where recording links are visible.
    if not is_panopto_url(str(info.get("url", "")), site_config=site):
        for iframe_src in info.get("iframes") or []:
            if is_blackboard_url(iframe_src, prefixes=("/webapps/blackboard/execute/blti/",), site_config=site) or is_panopto_url(iframe_src, site_config=site):
                browser.goto(iframe_src)
                break

    def settled() -> dict[str, Any] | None:
        current: dict[str, Any] = browser.eval_json(panopto_page_info_script())
        return current if _links_on_page(current, site_config=site) else None

    final_info = poll_until(settled, budget=budget)
    return _page_links(final_info, root, site_config=site) if final_info is not None else []


def discover_course_menu_panopto_links(
    root: Path,
    browser: BrowserSession,
    *,
    wait_seconds: float,
    retry_count: int,
    course_id: str,
    pages: list[Page],
    site_config: SiteConfig,
) -> list[PanoptoLink]:
    site = site_config
    links: dict[str, PanoptoLink] = {}
    tools = archived_panopto_tools(pages, site_config=site)
    if not tools:
        # The Ultra outline settles after navigation. Its menu was read once
        # after ``wait_seconds``; it is now polled within that same budget.
        outline_url = f"{site.origin}/ultra/courses/{course_id}/outline"
        menu_script = blackboard_course_menu_script(course_id)
        if has_browser_method(browser, "open_and_poll_json"):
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
        else:
            browser.open(outline_url)

            def _read_menu() -> list[dict[str, Any]] | None:
                payload = browser.eval_json(menu_script)
                if _course_menu_ready(payload):
                    return list(payload.get("panoptoTools") or [])
                return None

            tools = poll_until(_read_menu, budget=wait_seconds) or []
    for tool in tools:
        href = tool.get("href") or ""
        if not href:
            continue
        for link in resolve_panopto_tool_links(browser, root.resolve(), href, wait_seconds=wait_seconds, retry_count=retry_count, site_config=site):
            add_unique_link(links, link, site_config=site)
    return list(links.values())


def delivery_script(video_id: str, is_tid: bool) -> str:
    return f"""
(() => {{
  const videoId = {json.dumps(video_id)};
  const isTid = {str(is_tid).lower()};
  const makeBody = language => {{
    if (isTid) {{
      return language
        ? `tid=${{encodeURIComponent(videoId)}}&getCaptions=true&language=${{encodeURIComponent(language)}}&responseType=json`
        : `&tid=${{encodeURIComponent(videoId)}}&isLiveNotes=false&refreshAuthCookie=true&isActiveBroadcast=false&isEditing=false&isKollectiveAgentInstalled=false&isEmbed=false&responseType=json`;
    }}
    return language
      ? `deliveryId=${{encodeURIComponent(videoId)}}&getCaptions=true&language=${{encodeURIComponent(language)}}&responseType=json`
      : `deliveryId=${{encodeURIComponent(videoId)}}&isEmbed=true&responseType=json`;
  }};
  const post = body => {{
    const xhr = new XMLHttpRequest();
    xhr.open('POST', location.origin + '/Panopto/Pages/Viewer/DeliveryInfo.aspx', false);
    xhr.setRequestHeader('accept', 'application/json, text/javascript, */*; q=0.01');
    xhr.setRequestHeader('content-type', 'application/x-www-form-urlencoded;charset=UTF-8');
    xhr.send(body);
    if (xhr.status < 200 || xhr.status >= 300) {{
      return {{ ErrorCode: xhr.status, ErrorMessage: xhr.responseText || xhr.statusText }};
    }}
    return JSON.parse(xhr.responseText);
  }};
  const delivery = post(makeBody(null));
  const captions = [];
  for (const item of (delivery?.Delivery?.AvailableCaptions || [])) {{
    const language = item.Language;
    const content = post(makeBody(language));
    captions.push({{ language, content }});
  }}
  return JSON.stringify({{ ok: !delivery.ErrorCode, delivery, captions }});
}})()
"""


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
    message = str(exc)
    if "Redirect target rejected" in message or "non-JSON response" in message:
        return True
    return False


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
    """Fetch Panopto delivery metadata and captions directly via HTTP POST.

    Returns a ``{ok, delivery, captions}`` payload matching :func:`save_transcripts`.
    Raises :class:`PanoptoAuthError` when Panopto cookies are rejected or redirected
    to authentication so callers can run a one-time browser auth bootstrap.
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
    caption_languages = [str(item.get("language") or "") for item in caption_sets if isinstance(item, dict)]
    atomic_write_json(out_dir / "delivery.json", safe_delivery_summary(delivery, caption_languages))
    atomic_write_json(out_dir / "source.json", {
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
        atomic_write_text(srt_path, captions_to_srt(captions))
        atomic_write_json(json_path, captions)
        atomic_write_text(md_path, captions_to_markdown(str(title), canonical_url, language, captions))
        written.extend([str(srt_path), str(json_path), str(md_path)])
    return {"url": canonical_url, "status": "downloaded" if written else "no-captions", "out_dir": str(out_dir), "files": written}
