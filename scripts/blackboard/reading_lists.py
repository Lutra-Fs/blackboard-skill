from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from . import resource_store
from .browser_backend import has_browser_method
from .archive_io import (
    atomic_write_json,
    safe_artifact_name,
    utc_now_iso,
)
from .site_config import SiteConfig
from .sync_models import Page
from .url_policy import is_blackboard_url, is_leganto_url

if TYPE_CHECKING:
    from .browser_backend import BrowserSession
    from .safe_fetch import HttpFetcher


POLL_INTERVAL_SECONDS = 0.25


def leganto_list_id(url: str, *, site_config: SiteConfig) -> str | None:
    if not is_leganto_url(url, site_config=site_config):
        return None
    match = re.search(r"/leganto/nui/lists/(\d+)(?:/|$)", urlparse(url).path)
    return match.group(1) if match else None


def leganto_ris_export_target(list_url: str, *, site_config: SiteConfig) -> tuple[str, str] | None:
    list_id = leganto_list_id(list_url, site_config=site_config)
    if not list_id:
        return None
    parsed = urlparse(list_url)
    return list_id, f"{parsed.scheme}://{parsed.netloc}/leganto/rl/files/ris/list/{list_id}?"


def leganto_excel_export_url(list_url: str, *, site_config: SiteConfig) -> str | None:
    """Build Leganto's native Excel export URL for a reading list.

    The URL pattern mirrors the RIS export but lives under
    ``/rl/files/en/excel/list/{id}/true`` with query parameters controlling
    permalink/availability/notes/tags export. The HTTP fetcher downloads it
    directly with the Leganto session cookie — no DOM click needed.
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
    handle: str = "leganto_reading_list"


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
                handle=handle,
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
    cookie_store: Any = None,
) -> tuple[str, str, int] | None:
    """Open the LTI launch and read the list once the browser has settled on it.

    The first read runs at once and later reads every ``POLL_INTERVAL_SECONDS``
    within ``wait_seconds * retry_count``; no sleep follows the last read, so a
    settled launch costs no wait and an unsettled one costs at most the budget.
    """
    budget = wait_seconds * max(1, retry_count)
    if has_browser_method(browser, "open_and_poll_json"):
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
        can_update_cookies = (
            cookie_store is not None
            and hasattr(cookie_store, "domains")
            and callable(getattr(cookie_store, "update", None))
        )
        cookie_urls = list(cookie_store.domains) if can_update_cookies else None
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
        if can_update_cookies and cookies is not None:
            cookie_store.update(cookies)
        return current_url, str(info.get("title") or tool.title), int(info.get("citationCount") or 0)

    browser.open(tool.launch_url)
    deadline = time.monotonic() + budget
    while True:
        info = browser.eval_json(leganto_page_info_script())
        current_url = str(info.get("url") or "")
        if leganto_list_id(current_url, site_config=site_config):
            return current_url, str(info.get("title") or tool.title), int(info.get("citationCount") or 0)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(POLL_INTERVAL_SECONDS, remaining))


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
    from .safe_fetch import FetchError

    try:
        fetcher.download(excel_url, temporary, url_policy=lambda url: is_leganto_url(url, site_config=site))
    except FetchError as exc:
        temporary.unlink(missing_ok=True)
        return {"status": "failed", "reason": f"leganto-excel-download-failed: {exc}"}
    if temporary.stat().st_size <= 0:
        temporary.unlink(missing_ok=True)
        return {"status": "failed", "reason": "leganto-excel-empty"}
    from .resource_store import VERIFIED_EVIDENCE_KEY, file_evidence, file_stat_key
    try:
        evidence = file_evidence(temporary, out_path.name)
    except (RuntimeError, ValueError) as exc:
        temporary.unlink(missing_ok=True)
        return {"status": "failed", "reason": str(exc)}
    temporary.replace(out_path)
    result: dict[str, Any] = {"status": "downloaded", "source_path": str(out_path)}
    stat_key = file_stat_key(out_path)
    if stat_key is not None:
        result[VERIFIED_EVIDENCE_KEY] = {out_path.resolve(): (stat_key, evidence)}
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
    refresh_credentials: Callable[[], None] | None = None,
    resolved_cache: dict[str, tuple[str, str, int]] | None = None,
) -> dict[str, Any]:
    site = site_config
    cached = resolved_cache.get(tool.launch_url) if resolved_cache is not None else None
    if cached is not None:
        resolved = cached
    else:
        cookie_store = getattr(fetcher, "cookie_store", None)
        can_capture_cookies = (
            has_browser_method(browser, "open_and_poll_json")
            and cookie_store is not None
            and hasattr(cookie_store, "domains")
            and callable(getattr(cookie_store, "update", None))
        )
        if can_capture_cookies:
            resolved = resolve_leganto_list(
                browser, tool, wait_seconds=wait_seconds, retry_count=retry_count,
                site_config=site, cookie_store=cookie_store,
            )
        else:
            resolved = resolve_leganto_list(
                browser, tool, wait_seconds=wait_seconds, retry_count=retry_count,
                site_config=site,
            )
        if not resolved:
            return {"course_id": tool.course_id, "status": "failed", "reason": "leganto-list-not-resolved"}
        # The LTI launch just established the Leganto session cookie. When the
        # compound browser helper already captured and injected cookies, skip
        # the redundant refresh subprocess.
        if not can_capture_cookies and refresh_credentials is not None:
            refresh_credentials()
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
    from .safe_fetch import FetchError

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
    old_entries = ris_entry_count(out_path) if out_path.exists() else 0
    if old_entries and entries < old_entries:
        candidate_path = out_path.with_name(out_path.stem + ".candidate" + out_path.suffix)
        temporary.replace(candidate_path)
        return {
            **base,
            "status": "ambiguous",
            "reason": "leganto-ris-entry-count-regressed",
            "entry_count": entries,
            "previous_entry_count": old_entries,
            "candidate": str(candidate_path),
        }
    temporary.replace(out_path)
    excel_path = out_dir / safe_artifact_name(f"{code}-reading-list.xlsx", fallback="reading-list.xlsx")
    excel_result = export_leganto_excel(fetcher, list_url, excel_path, site_config=site) if "xlsx" in formats else {"status": "not-requested"}
    from .resource_store import VERIFIED_EVIDENCE_KEY
    verified_evidence = excel_result.pop(VERIFIED_EVIDENCE_KEY, None)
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
    if verified_evidence:
        result[VERIFIED_EVIDENCE_KEY] = verified_evidence
    return result
