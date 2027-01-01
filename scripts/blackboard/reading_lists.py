from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from . import lti_http
from . import resource_store
from .archive_io import (
    atomic_write_json,
    safe_artifact_name,
    utc_now_iso,
)
from .resource_store import file_evidence, file_stat_key, record_stage_evidence
from .safe_fetch import FetchError
from .site_config import SiteConfig
from .sync_models import Page
from .url_policy import is_blackboard_url, is_leganto_url

if TYPE_CHECKING:
    from .browser_backend import BrowserSession
    from .cookie_store import CookieStore
    from .safe_fetch import HttpFetcher


POLL_INTERVAL_SECONDS = 0.25
# A Leganto list id embedded in the settled page's HTML (e.g. ``"listId":"<digits>"``) or in
# a list path the page links to, for tenants whose final URL carries no list route.
_LEGANTO_LIST_ID_IN_HTML = re.compile(r"""\blistId["']?\s*[:=]\s*["']?(\d{6,})""")
_LEGANTO_LIST_PATH_IN_HTML = re.compile(r"/leganto/nui/lists/(\d+)")


def leganto_list_id(url: str, *, site_config: SiteConfig) -> str | None:
    if not is_leganto_url(url, site_config=site_config):
        return None
    match = re.search(r"/leganto/nui/lists/(\d+)(?:/|$)", urlparse(url).path)
    return match.group(1) if match else None


def leganto_list_url_for(final_url: str, html: str, *, site_config: SiteConfig) -> str | None:
    """The canonical list URL an LTI launch settled on: the final URL when it is a list route,
    else ``{leganto_origin}/leganto/nui/lists/{id}`` from the list id in the page's HTML."""
    if leganto_list_id(final_url, site_config=site_config):
        return final_url
    if not is_leganto_url(final_url, site_config=site_config):
        return None
    match = _LEGANTO_LIST_ID_IN_HTML.search(html or "") or _LEGANTO_LIST_PATH_IN_HTML.search(html or "")
    if not match or not site_config.leganto_origin:
        return None
    return f"{site_config.leganto_origin.rstrip('/')}/leganto/nui/lists/{match.group(1)}"


def leganto_ris_export_target(list_url: str, *, site_config: SiteConfig) -> tuple[str, str] | None:
    list_id = leganto_list_id(list_url, site_config=site_config)
    if not list_id:
        return None
    parsed = urlparse(list_url)
    return list_id, f"{parsed.scheme}://{parsed.netloc}/leganto/rl/files/ris/list/{list_id}?"


def leganto_excel_export_url(list_url: str, *, site_config: SiteConfig) -> str | None:
    """Leganto's native Excel export URL: ``/rl/files/en/excel/list/{id}/true`` plus export options.

    Downloaded directly by the HTTP fetcher with the Leganto session cookie — no DOM click.
    """
    list_id = leganto_list_id(list_url, site_config=site_config)
    if not list_id:
        return None
    parsed = urlparse(list_url)
    return (
        f"{parsed.scheme}://{parsed.netloc}/leganto/rl/files/en/excel/list/{list_id}/true"
        "?exportPermalinksType=pretty&exportAvailability=true"
        "&exportPublicNotes=true&exportTags=true&exportPermalinks=true&"
    )


def ris_entry_count(path: Path, *, max_bytes: int | None = None) -> int:
    limit = resource_store.MAX_IN_MEMORY_TEXT_BYTES if max_bytes is None else max_bytes
    try:
        if path.stat().st_size > limit:
            return 0
        starts = 0
        ends = 0
        total_chars = 0
        with path.open(encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                total_chars += len(line)
                if total_chars > limit:
                    return 0
                if line.startswith("TY  - "):
                    starts += 1
                elif line.startswith("ER  -") and line[5:].strip() == "":
                    ends += 1
    except OSError:
        return 0
    return starts if starts > 0 and starts == ends else 0


@dataclass(frozen=True)
class ReadingListTool:
    course_root: Path
    course_id: str
    launch_url: str
    title: str = "Reading List"


def iter_archived_reading_list_tools(
    root: Path,
    *,
    tree: dict[str, Any],
    pages: list[Page],
    site_config: SiteConfig,
) -> list[ReadingListTool]:
    site = site_config
    tools: dict[str, ReadingListTool] = {}
    course_root = root.resolve()
    course_id = str(tree.get("course_id") or "").strip()
    if not course_id:
        return []
    for page in pages:
        for item in page.external_links:
            handle = str(item.get("handle") or "")
            kind = str(item.get("kind") or "")
            href = str(item.get("href") or "")
            if (
                handle != "leganto_reading_list"
                or kind != "lti_launch"
                or not is_blackboard_url(href, prefixes=("/webapps/blackboard/execute/blti/launchPlacement",), site_config=site)
            ):
                continue
            tools.setdefault(href, ReadingListTool(
                course_root=course_root,
                course_id=course_id,
                launch_url=href,
                title=str(item.get("text") or "Reading List"),
            ))
    return list(tools.values())


def leganto_page_info_script() -> str:
    return r"""
(() => JSON.stringify({
  url: location.href,
  title: (document.querySelector('#page-title')?.textContent || document.title || '')
    .replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim(),
  sectionCount: document.querySelectorAll('lg-section h2').length,
  citationCount: document.querySelectorAll('div[id^="citation-"]').length
}))()
"""


def resolve_leganto_list(
    browser: BrowserSession,
    tool: ReadingListTool,
    *,
    wait_seconds: float,
    retry_count: int,
    site_config: SiteConfig,
    cookie_store: CookieStore | None = None,
    fetcher: HttpFetcher | None = None,
) -> tuple[str, str, int] | None:
    """Resolve the LTI launch to its list: over HTTP first, else in one ego-browser subprocess.

    With ``fetcher`` and ``cookie_store``, the launch is replayed over HTTP (``lti_http``)
    and a list id in the final URL or the settled HTML resolves the list without a browser;
    otherwise the browser settles the launch (``SessionRequired`` propagates).

    Polls every ``POLL_INTERVAL_SECONDS`` within ``wait_seconds * retry_count`` (no sleep
    after the last read). With ``cookie_store``, the LTI-minted Leganto session cookie is
    captured and injected in the same script.
    """
    if fetcher is not None and cookie_store is not None and site_config.leganto_origin:
        resolved = _resolve_leganto_list_http(tool, fetcher, site_config=site_config, cookie_store=cookie_store)
        if resolved is not None:
            return resolved
    budget = wait_seconds * max(1, retry_count)
    leganto_origin = json.dumps(site_config.leganto_origin or "")
    ready_js = (
        "(info) => {"
        " if (!info || !info.url) return false;"
        f" const legantoOrigin = {leganto_origin};"
        " if (!legantoOrigin || !matchesOrigin(info.url, legantoOrigin)) return false;"
        " try {"
        "  return /\\/leganto\\/nui\\/lists\\/(\\d+)(?:\\/|$)/.test(new URL(String(info.url)).pathname);"
        " } catch (_) { return false; }"
        "}"
    )
    cookie_urls = list(cookie_store.domains) if cookie_store is not None else None
    info, cookies = browser.open_and_poll_json(
        tool.launch_url,
        leganto_page_info_script(),
        ready_js=ready_js,
        timeout_seconds=budget,
        poll_interval_seconds=POLL_INTERVAL_SECONDS,
        cookie_urls=cookie_urls,
    )
    if not isinstance(info, dict):
        return None
    current_url = str(info.get("url") or "")
    if not leganto_list_id(current_url, site_config=site_config):
        return None
    if cookie_store is not None and cookies is not None:
        cookie_store.update(cookies)
    return current_url, str(info.get("title") or tool.title), int(info.get("citationCount") or 0)


def _resolve_leganto_list_http(
    tool: ReadingListTool,
    fetcher: HttpFetcher,
    *,
    site_config: SiteConfig,
    cookie_store: CookieStore,
) -> tuple[str, str, int] | None:
    """Pure-HTTP LTI launch → list URL; ``None`` when the browser must take over.

    ``SessionRequired`` propagates (never masked by a fallback); ``LtiHttpError`` or a settled
    page without a list id means the browser resolves the launch instead.
    """
    try:
        result = lti_http.launch_lti_http(
            tool.launch_url,
            site_config=site_config,
            target_origin=site_config.leganto_origin or "",
            cookie_store=cookie_store,
            transport=lti_http.transport_for(fetcher),
        )
    except lti_http.LtiHttpError:
        return None
    list_url = leganto_list_url_for(result.final_url, result.html, site_config=site_config)
    if not list_url:
        return None
    return list_url, tool.title, 0


def export_leganto_excel(
    fetcher: HttpFetcher,
    list_url: str,
    out_path: Path,
    *,
    site_config: SiteConfig,
) -> dict[str, Any]:
    site = site_config
    excel_url = leganto_excel_export_url(list_url, site_config=site)
    if not excel_url:
        return {"status": "failed", "reason": "leganto-excel-url-missing"}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(out_path.name + ".part")

    try:
        fetcher.download(excel_url, temporary, url_policy=lambda url: is_leganto_url(url, site_config=site))
    except FetchError as exc:
        temporary.unlink(missing_ok=True)
        return {"status": "failed", "reason": f"leganto-excel-download-failed: {exc}"}
    if temporary.stat().st_size <= 0:
        temporary.unlink(missing_ok=True)
        return {"status": "failed", "reason": "leganto-excel-empty"}
    try:
        evidence = file_evidence(temporary, out_path.name)
    except (RuntimeError, ValueError) as exc:
        temporary.unlink(missing_ok=True)
        return {"status": "failed", "reason": str(exc)}
    temporary.replace(out_path)
    result: dict[str, Any] = {"status": "downloaded", "source_path": str(out_path)}
    stat_key = file_stat_key(out_path)
    if stat_key is not None:
        record_stage_evidence(out_path, stat_key, evidence)
    return result


def export_reading_list(
    browser: BrowserSession,
    fetcher: HttpFetcher,
    tool: ReadingListTool,
    *,
    wait_seconds: float,
    retry_count: int,
    formats: tuple[str, ...] = ("ris", "xlsx"),
    site_config: SiteConfig,
    resolved_cache: dict[str, tuple[str, str, int]] | None = None,
) -> dict[str, Any]:
    site = site_config
    cached = resolved_cache.get(tool.launch_url) if resolved_cache is not None else None
    if cached is not None:
        resolved = cached
    else:
        cookie_store = getattr(fetcher, "cookie_store", None)
        # The LTI launch mints the Leganto session cookie (over HTTP, else inside the
        # browser subprocess); the store captures it so the RIS/Excel downloads carry it.
        resolved = resolve_leganto_list(
            browser, tool, wait_seconds=wait_seconds, retry_count=retry_count,
            site_config=site, cookie_store=cookie_store, fetcher=fetcher,
        )
        if not resolved:
            return {"course_id": tool.course_id, "status": "failed", "reason": "leganto-list-not-resolved"}
        if resolved_cache is not None:
            resolved_cache[tool.launch_url] = resolved
    list_url, list_title, visible_count = resolved
    export_target = leganto_ris_export_target(list_url, site_config=site)
    if not export_target:
        return {"course_id": tool.course_id, "status": "failed", "reason": "leganto-list-id-missing"}
    list_id, export_url = export_target

    code = tool.course_root.name.split("_", 1)[0]
    out_dir = tool.course_root / "_blackboard" / "reading-list"
    out_path = out_dir / safe_artifact_name(f"{code}-reading-list.ris", fallback="reading-list")
    manifest_path = out_dir / "manifest.json"
    base = {
        "course_id": tool.course_id,
        "title": list_title,
        "list_id": list_id,
        "list_url": list_url,
        "format": "RIS",
        "path": str(out_path),
    }

    if formats == ("xlsx",):
        excel_path = out_dir / safe_artifact_name(f"{code}-reading-list.xlsx", fallback="reading-list.xlsx")
        return export_leganto_excel(fetcher, list_url, excel_path, site_config=site)

    # The HTTP fetcher + Leganto cookie downloads RIS directly (no browser navigation).
    out_dir.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(out_path.name + ".part")
    temporary.unlink(missing_ok=True)

    try:
        fetcher.download(export_url, temporary, url_policy=lambda url: is_leganto_url(url, site_config=site))
    except FetchError as exc:
        temporary.unlink(missing_ok=True)
        return {**base, "status": "failed", "reason": f"leganto-ris-download-failed: {exc}"}

    entries = ris_entry_count(temporary)
    if entries <= 0:
        temporary.unlink(missing_ok=True)
        return {**base, "status": "failed", "reason": "leganto-ris-invalid"}

    if visible_count and entries < visible_count:
        candidate_path = out_path.with_name(out_path.stem + ".candidate" + out_path.suffix)
        temporary.replace(candidate_path)
        return {
            **base,
            "status": "ambiguous",
            "reason": "leganto-ris-below-visible-citation-count",
            "entry_count": entries,
            "visible_citation_count": visible_count,
            "candidate": str(candidate_path),
        }
    temporary.replace(out_path)
    excel_path = out_dir / safe_artifact_name(f"{code}-reading-list.xlsx", fallback="reading-list.xlsx")
    excel_result = export_leganto_excel(fetcher, list_url, excel_path, site_config=site) if "xlsx" in formats else {"status": "not-requested"}
    manifest = {
        **base,
        "captured_at": utc_now_iso(),
        "entry_count": entries,
        "visible_citation_count": visible_count,
        "mime_type": "application/x-research-info-systems",
        "size": out_path.stat().st_size,
        "excel_path": str(excel_path) if excel_result.get("status") == "downloaded" else None,
        "excel_status": excel_result.get("status"),
    }
    atomic_write_json(manifest_path, manifest)
    result: dict[str, Any] = {
        **manifest,
        "status": "downloaded" if excel_result.get("status") in {"downloaded", "not-requested"} else "partial",
        "excel": excel_result,
        "manifest": str(manifest_path),
    }
    return result
