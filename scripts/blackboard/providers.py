"""One acquisition provider per resource kind.

Each provider owns its kind's knowledge: how the published tree is scanned for
candidates (``plan``), how one resource is downloaded into the per-attempt
staging directory (``build``), which earlier success still stands in for a
download (``reusable_entry``), how that success is confirmed against the
remote (``check_revision``), and what runs once before the kind's first item
(``prefetch``). Panopto additionally expands its recording list (``expand``).
``course_service.fetch`` orchestrates: it sequences providers, filters by
request scope and stored decisions, and runs every download through
``Store.acquisition``. The ``--url``/``--out`` explicit attachment path is a
one-off override in ``fetch`` and deliberately not a provider.
"""
from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from .archive_io import ACQUISITION_ERRORS, ArchiveIntegrityError, needs_action, safe_archive_path
from .archive_repository import ArchiveState
from .browser_backend import SessionRequired
from .cli_requests import FetchRequest
from .content_rules import (
    MAX_EMBEDDED_HTML_BYTES,
    embedded_html_linked_download,
    is_unsafe_html_attachment_name,
    safe_filename,
)
from . import external_documents as ext
from . import panopto_transcripts as pan
from . import reading_lists as rl
from .redaction import redact_urls_for_error
from .resource_store import (
    Store,
    asset_id,
    file_evidence,
    file_stat_key,
    record_stage_evidence,
    stable_url,
)
from .safe_fetch import cdn_path_key, filename_from_content_disposition
from .site_config import SiteConfig
from .sync_models import Attachment, Page
from .url_policy import (
    canonical_ultra_course_url,
    is_safe_public_https_url,
    is_trusted_attachment_source_url,
)
from . import youtube_transcripts as yt

if TYPE_CHECKING:
    from .safe_fetch import HttpFetcher


_AUTH_TIMEOUT_SECONDS = 2.0
_PROBE_WORKERS = 3
_PANOPTO_WORKERS = 3


class StaticResource(TypedDict):
    """One offline resource description plus its archived source object.

    ``source`` is the kind-specific source object (an AttachmentPlan,
    ReadingListTool, ExternalDoc, YouTubeLink or PanoptoLink); it never
    leaves the in-process plan.
    """
    asset_id: str
    kind: str
    url: str
    metadata: dict[str, Any]
    source: Any


@dataclass
class WorkItem:
    """One executable download: a resource identity plus its stage callback.

    ``source`` is the kind-specific object the plan attached (an
    AttachmentPlan, explicit Attachment, ReadingListTool, ExternalDoc,
    YouTubeLink or PanoptoLink); providers read it for kind-specific facts
    such as a recording's link. It never leaves the in-process plan.
    """

    kind: str
    url: str
    metadata: dict[str, Any]
    callback: Callable[[Path], dict[str, Any]]
    source: Any = None

    @property
    def key(self) -> str:
        return asset_id(self.kind, self.url)


def _default_runner():
    from .runtime import CommandRunner
    return CommandRunner()


@dataclass
class FetchContext:
    """Per-fetch context handed to the provider hooks.

    ``session_factory`` lazily returns the (possibly caller-owned)
    ``course_service.Session``; only browser-backed downloads and live
    Panopto expansion use it. Offline planning never opens a browser. The
    ``panopto_*`` and ``attachment_probes`` fields are provider-private
    caches: only their owning provider reads or writes them.
    """
    root: Path
    tree: dict[str, Any]
    pages: list[Page]
    site: SiteConfig
    request: FetchRequest
    snapshot: str
    session_factory: Callable[[], Any]
    runner: Any = field(default_factory=_default_runner)
    reading_list_resolved: dict[str, tuple[str, str, int]] = field(default_factory=dict)
    external_fetcher: HttpFetcher | None = None
    # Provider-private: PanoptoProvider hands prefetched payloads to build().
    panopto_prefetched: dict[str, tuple[str, Any]] = field(default_factory=dict)
    panopto_bootstrapped: bool = False
    # Provider-private: AttachmentsProvider revision probes run by prefetch().
    attachment_probes: dict[str, tuple[str, Any]] = field(default_factory=dict)

    def get_external_fetcher(self) -> HttpFetcher:
        if self.external_fetcher is None:
            from .safe_fetch import HttpFetcher
            self.external_fetcher = HttpFetcher()
        return self.external_fetcher

    def close(self) -> None:
        fetcher = self.external_fetcher
        self.external_fetcher = None
        if fetcher is not None:
            fetcher.close()


def _record(kind: str, url: str, source: Any, metadata: dict[str, Any] | None = None) -> StaticResource:
    stable = stable_url(url)
    return {'asset_id': asset_id(kind, stable), 'kind': kind, 'url': stable,
            'metadata': metadata or {}, 'source': source}


class Provider:
    """Per-kind acquisition knowledge; see the module docstring."""

    kind: str
    #: HTTP-only kinds may download in worker threads; browser-backed kinds stay sequential.
    supports_concurrent_download: bool = False
    #: The kind's item list is completed live (``expand``) before anything is built.
    has_dynamic_discovery: bool = False

    def plan(self, root: Path, state: ArchiveState, tree: dict[str, Any],
             pages: list, site: SiteConfig) -> list[StaticResource]:
        """Offline enumeration from the published tree; no browser or network."""
        raise NotImplementedError

    def configured(self, ctx: FetchContext) -> bool:
        """Whether the site configuration enables this kind."""
        return True

    def unconfigured_notice(self, ctx: FetchContext) -> dict[str, Any]:
        """Result row explaining an unavailable kind."""
        raise NotImplementedError  # only reached when configured() is False

    def probe(self, ctx: FetchContext, url: str) -> Callable[[], dict[str, Any]] | None:
        """Remote revision probe for the refresh-reuse check, or None."""
        return None

    def build(self, ctx: FetchContext, resource: StaticResource) -> Callable[[Path], dict[str, Any]]:
        """Stage callback that downloads one planned resource."""
        raise NotImplementedError

    def work_item(self, ctx: FetchContext, resource: StaticResource) -> WorkItem:
        """The executable item for one planned resource, in plan order."""
        return WorkItem(resource['kind'], resource['url'], resource['metadata'],
                         self.build(ctx, resource), source=resource['source'])

    def expand(self, ctx: FetchContext, seeds: list[StaticResource], *, catalog, decisions,
               db: Store | None = None) -> tuple[list[StaticResource], list[dict[str, Any]]]:
        """Complete the kind's planned resources; static kinds have nothing to add."""
        return list(seeds), []

    def reusable_entry(self, db: Store, key: str, snapshot: str) -> dict[str, Any] | None:
        """The earlier success that stands in for a download, or None to download again.

        By default a success outlives the snapshot that produced it (attachments
        and public documents). Kinds whose content changes within a term
        restrict reuse to *snapshot*; an uncaptioned video is asked again per
        snapshot until captions exist.
        """
        return db.reusable(key)

    def check_revision(self, db: Store, ctx: FetchContext, item: WorkItem, reusable: dict[str, Any],
                       *, batch_save: bool = False) -> dict[str, Any] | None:
        """Confirm *reusable* still covers *item*: the early row, or None to download."""
        return reusable

    def prefetch(self, db: Store, ctx: FetchContext, items: list[WorkItem]) -> None:
        """Run kind-wide work once, before the first item of the kind executes."""

    def warm_transport(self, ctx: FetchContext) -> None:
        """Initialize shared transports once on the main thread before a fan-out."""


def _is_html_wrapper(attachment: Any) -> bool:
    """True for Blackboard's generated ``UNSAFE_HTML`` page that links the real document."""
    return is_unsafe_html_attachment_name(attachment.original_filename or attachment.text)


def attachment_download(session, attachment, destination, stage, *, site_config: SiteConfig):
    if not is_trusted_attachment_source_url(attachment.href, site_config=site_config):
        raise ArchiveIntegrityError('Attachment source is not authorized')
    _, fetcher = session.transport()
    target = safe_archive_path(stage, destination)
    temp = target.with_name(target.name + '.part')
    is_unsafe_html = _is_html_wrapper(attachment)
    try:
        if is_unsafe_html:
            outcome = fetcher.download(
                attachment.href,
                temp,
                url_policy=is_safe_public_https_url,
                max_bytes=MAX_EMBEDDED_HTML_BYTES,
            )
            linked = embedded_html_linked_download(temp, site_config=site_config)
            if not linked:
                raise ArchiveIntegrityError('HTML wrapper has no trusted document link')
            url, name = linked
            fetcher.download(url, temp, url_policy=lambda value: is_trusted_attachment_source_url(value, site_config=site_config))
            target = target.with_name(safe_filename(name, url))
        else:
            outcome = fetcher.download(attachment.href, temp, url_policy=is_safe_public_https_url)
            real = filename_from_content_disposition(outcome.content_disposition)
            if real:
                target = target.with_name(safe_filename(real, attachment.href))
        evidence = file_evidence(temp, target.name)
        temp.replace(target)  # Only inside an empty per-attempt staging directory.
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    result: dict[str, Any] = {'status': 'downloaded', 'cdn_path': cdn_path_key(outcome.effective_url)}
    stat_key = file_stat_key(target)
    if stat_key is not None:
        record_stage_evidence(target, stat_key, evidence)
    return result


@dataclass(frozen=True)
class AttachmentFetcher:
    """Typed attachment download callback carrying the facts the revision probe needs.

    ``html_wrapper`` marks a Blackboard ``UNSAFE_HTML`` page: the local file is the
    document it links to, so the probed page length cannot be compared with it.
    """

    session_factory: Callable[[], Any]
    attachment: Any
    destination: Path
    site: SiteConfig

    @property
    def html_wrapper(self) -> bool:
        return _is_html_wrapper(self.attachment)

    def __call__(self, stage: Path) -> dict[str, Any]:
        return attachment_download(self.session_factory(), self.attachment, self.destination,
                                   stage, site_config=self.site)


@dataclass
class AttachmentPlan:
    attachment: Any
    destination: Path


def destination_priority(path: Path) -> int:
    text = str(path).casefold()
    if "assessment" in text or text.startswith(("20_assessments/", "50_assessments/")):
        return 30
    if re.search(r"(?:^|/)\d+_week_\d+", text):
        return 20
    if text.startswith("00_admin/"):
        return 0
    return 10


def plan_unique_attachments(
    pages: Iterable[Any],
    bucket_for_page: Callable[[Any], str],
) -> list[AttachmentPlan]:
    """Choose one deterministic, hierarchy-preferred destination per source URL."""
    plans: dict[str, AttachmentPlan] = {}
    order: list[str] = []
    for page in pages:
        bucket = bucket_for_page(page)
        for attachment in page.attachments:
            href = str(attachment.href or "")
            if not href:
                continue
            # LTI launch and external-link handlers are not downloadable files.
            # The crawler surfaces them as attachments so the URL is retained on
            # the page, but routing them through the attachment downloader only
            # produces ``attachment-host-not-allowed`` failures (their hosts are
            # not trusted Blackboard sources). Books & Tools LTI placements
            # remain discoverable via ``external_links`` downstream.
            if attachment.source_kind in {"rest-lti-launch", "rest-external-link"}:
                continue
            destination = page.local_path_for_bucket(bucket, attachment)
            current = plans.get(href)
            if current is None:
                plans[href] = AttachmentPlan(attachment, destination)
                order.append(href)
                continue
            if destination_priority(destination) > destination_priority(current.destination):
                current.attachment = attachment
                current.destination = destination
    return [plans[href] for href in order]


def _local_size(db: Store, key: str, paths: list[str]) -> int | None:
    """Registered size of the one local file an attachment published, or None."""
    if len(paths) != 1:
        return None
    sizes = [row['size'] for row in db.registered_files(key) if row['path'] == paths[0]]
    return sizes[0] if len(sizes) == 1 else None


def _revision_changed(prior: dict[str, Any], head: dict[str, Any], local_size: int | None) -> bool:
    """True when the probe shows another CDN path, or another length on the same path.

    ``local_size`` is None when the probed length cannot be compared with the
    local file: an HTML wrapper's page length, or several registered files.
    """
    remote = cdn_path_key(head.get('effective_url') or '')
    if prior.get('cdn_path') != remote:
        return True
    length = head.get('content_length')
    return local_size is not None and isinstance(length, int) and length != local_size


def _is_html_wrapper_item(item: WorkItem) -> bool:
    """True when the item's callback downloads a Blackboard HTML wrapper page."""
    return isinstance(item.callback, AttachmentFetcher) and item.callback.html_wrapper


class AttachmentsProvider(Provider):
    kind = 'attachments'
    supports_concurrent_download = True

    def plan(self, root, state, tree, pages, site):
        planned = []
        for plan in plan_unique_attachments(pages, state.bucket_for_page):
            if is_trusted_attachment_source_url(plan.attachment.href, site_config=site):
                planned.append(_record('attachments', plan.attachment.href, plan, {'destination': str(plan.destination)}))
        return planned

    def probe(self, ctx, url):
        def revision_probe():
            session = ctx.session_factory()
            _, fetcher = session.transport()
            return fetcher.probe(url, url_policy=is_safe_public_https_url)
        return revision_probe

    def build(self, ctx, resource):
        plan = resource['source']
        return AttachmentFetcher(ctx.session_factory, plan.attachment, plan.destination, ctx.site)

    def check_revision(self, db, ctx, item, reusable, *, batch_save=False):
        """Confirm a reusable attachment against the remote before keeping it.

        A changed CDN path or length downloads again, an unreachable remote
        keeps the local copy (``revision_check_skipped``), and a missing
        sign-in is recorded as the run's action item. The probe comes from
        ``prefetch`` when one ran, else runs live.
        """
        key = item.key
        prior = db.revision(key)
        if prior.get('checked_snapshot') == ctx.snapshot:
            return reusable
        try:
            head = self._probe_head(ctx, key, item.url)
        except SessionRequired as exc:
            # Signing in is the user's action; record it so the run asks for it.
            db.finish(db.start(key, ctx.snapshot), 'failed', {'error': str(exc)})
            return {**reusable, 'status': 'failed', 'error': redact_urls_for_error(str(exc)), 'needs_action': needs_action(exc)}
        except ACQUISITION_ERRORS as exc:
            # An unreachable remote says nothing about the revision: keep the
            # local copy, leave its state alone, and probe again next run.
            return {**reusable, 'revision_check_skipped': True, 'reason': redact_urls_for_error(str(exc))}
        if head is None:
            return {**reusable, 'revision_check_skipped': True, 'reason': 'Remote revision check failed'}
        # A wrapper page is probed by length but publishes the document it links to.
        local_size = None if _is_html_wrapper_item(item) else _local_size(db, key, reusable['files'])
        if _revision_changed(prior, head, local_size):
            return None
        db.asset(item.kind, item.url, {'checked_snapshot': ctx.snapshot}, save=not batch_save)
        return reusable

    def _probe_head(self, ctx: FetchContext, key: str, url: str) -> dict[str, Any] | None:
        """The prefetched probe result for *key*, else a live probe."""
        prefetched = ctx.attachment_probes.get(key)
        if prefetched is not None:
            status_tag, payload = prefetched
            if status_tag == 'err':
                raise payload
            return payload
        return self.probe(ctx, url)()

    def prefetch(self, db, ctx, items):
        """Probe reusable attachments concurrently over Keep-Alive connections.

        The session (and its browser cookie read) is warmed once on the main
        thread before the fan-out; an acquisition failure there ends the
        prefetch cleanly and every check probes live instead.
        """
        if ctx.request.refresh:
            return
        pending = [(item.key, self.probe(ctx, item.url)) for item in items if self._probe_due(db, ctx, item)]
        pending = [(key, probe) for key, probe in pending if probe is not None]
        if len(pending) < 2:
            return
        try:
            self._warm_cookies(ctx)
        except ACQUISITION_ERRORS:
            return

        def _run_probe(item: tuple[str, Callable[[], Any]]) -> tuple[str, str, Any]:
            key, fn = item
            try:
                return key, 'ok', fn()
            except ACQUISITION_ERRORS as exc:
                return key, 'err', exc

        with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(pending))) as pool:
            for key, status_tag, payload in pool.map(_run_probe, pending):
                ctx.attachment_probes[key] = (status_tag, payload)

    @staticmethod
    def _probe_due(db: Store, ctx: FetchContext, item: WorkItem) -> bool:
        """Whether the item's reusable copy still owes a remote revision check."""
        key = item.key
        info = db.decision_info(key)
        if info and info['decision'] != 'fetch':
            return False
        if not db.reusable(key):
            return False
        return db.revision(key).get('checked_snapshot') != ctx.snapshot

    def warm_transport(self, ctx):
        try:
            self._warm_cookies(ctx)
        except ACQUISITION_ERRORS:
            pass

    @staticmethod
    def _warm_cookies(ctx: FetchContext) -> None:
        """Fill the session's cookie cache on the calling (main) thread."""
        session = ctx.session_factory()
        cookies = getattr(session, 'cookies', None)
        if cookies is not None and callable(getattr(cookies, 'warm', None)):
            cookies.warm()


class ReadingListProvider(Provider):
    kind = 'reading-list'

    def plan(self, root, state, tree, pages, site):
        planned = []
        for tool in rl.iter_archived_reading_list_tools(root, tree=tree, pages=pages, site_config=site):
            for fmt in ('ris', 'xlsx'):
                sep = '&' if '?' in tool.launch_url else '?'
                planned.append(_record('reading-list', tool.launch_url + sep + 'export_format=' + fmt,
                                       tool, {'format': fmt}))
        return planned

    def configured(self, ctx):
        return bool(ctx.site.leganto_origin)

    def unconfigured_notice(self, ctx):
        return {'asset_id': 'reading-list:unconfigured', 'kind': 'reading-list',
                'url': None, 'status': 'unavailable',
                'reason': 'site-config-missing-leganto-origin'}

    def reusable_entry(self, db, key, snapshot):
        """Reading lists change within a term: only the same snapshot's success stands in."""
        return db.reusable(key, snapshot)

    def build(self, ctx, resource):
        tool = resource['source']
        fmt = resource['metadata']['format']
        def export(stage):
            session = ctx.session_factory()
            browser, fetcher = session.transport()
            return rl.export_reading_list(browser, fetcher, replace(tool, course_root=stage),
                                          wait_seconds=2, retry_count=2, formats=(fmt,),
                                          site_config=ctx.site,
                                          resolved_cache=ctx.reading_list_resolved)
        return export


class ExternalDocsProvider(Provider):
    kind = 'external-docs'
    supports_concurrent_download = True

    def plan(self, root, state, tree, pages, site):
        return [_record('external-docs', doc.url, doc)
                for doc in ext.iter_external_documents(root, tree=tree, pages=pages, site_config=site)]

    def warm_transport(self, ctx):
        """Create the shared HTTP fetcher on the main thread before worker threads reuse it."""
        ctx.get_external_fetcher()

    def build(self, ctx, resource):
        doc = resource['source']
        def download(stage):
            return ext.download_document(
                replace(doc, course_root=stage),
                fetcher=ctx.get_external_fetcher(),
            )
        return download


class YouTubeProvider(Provider):
    kind = 'youtube'

    def plan(self, root, state, tree, pages, site):
        return [_record('youtube', yt.canonical_viewer_url(link.url), link)
                for link in yt.iter_youtube_links(root, pages=pages)]

    def reusable_entry(self, db, key, snapshot):
        """A captured transcript outlives the snapshot; ``no-captions`` is asked again per snapshot."""
        reusable = db.reusable(key)
        if reusable and reusable['previous_status'] != 'complete':
            return db.reusable(key, snapshot)
        return reusable

    def build(self, ctx, resource):
        link = resource['source']
        def video(stage):
            canonical = yt.canonical_viewer_url(link.url)
            configured_browser = ctx.request.youtube_cookies_browser or None
            used_cookies_browser: str | None = None
            runner = ctx.runner
            from .runtime import CommandExecutionError
            try:
                meta = yt.fetch_video_metadata(canonical, cookies_browser=None, runner=runner)
            except CommandExecutionError:
                if not configured_browser:
                    raise
                used_cookies_browser = configured_browser
                meta = yt.fetch_video_metadata(canonical, cookies_browser=configured_browser, runner=runner)
            return yt.save_transcripts(
                replace(link, course_root=stage),
                meta,
                languages=['en'],
                cookies_browser=configured_browser,
                used_cookies_browser=used_cookies_browser,
                runner=runner,
            )
        return video


class PanoptoProvider(Provider):
    kind = 'panopto'
    has_dynamic_discovery = True

    def plan(self, root, state, tree, pages, site):
        return [_record('panopto', pan.canonical_viewer_url(link.url, site_config=site), link)
                for link in pan.iter_panopto_links(root, pages=pages, site_config=site)]

    @staticmethod
    def discovery_resource(tree, pages, site):
        sources = [page.content_id for page in pages if any(
            link.get('kind') == 'lti_launch' and str(link.get('handle', '')).lower() == 'panopto'
            for link in page.external_links)]
        return _record('panopto-discovery', canonical_ultra_course_url(tree['course_id'], site_config=site),
                       None, {'source_ids': sources})

    def configured(self, ctx):
        return bool(ctx.site.panopto_origin)

    def unconfigured_notice(self, ctx):
        resource = self.discovery_resource(ctx.tree, ctx.pages, ctx.site)
        if resource['metadata']['source_ids']:
            return {'asset_id': resource['asset_id'], 'kind': resource['kind'],
                    'url': resource['url'], 'status': 'unavailable',
                    'reason': 'site-config-missing-panopto-origin'}
        return {'asset_id': 'panopto:unconfigured', 'kind': 'panopto',
                'url': None, 'status': 'unavailable',
                'reason': 'site-config-missing-panopto-origin'}

    def reusable_entry(self, db, key, snapshot):
        """Recordings change within a term: only the same snapshot's success stands in."""
        return db.reusable(key, snapshot)

    def expand(self, ctx, seeds, *, catalog, decisions, db: Store | None = None):
        """Dynamic course-menu discovery for recordings the tree cannot list.

        Planned links seed the recording set; a cached discovery run reuses
        its recorded links, otherwise the Blackboard course menu is walked
        live and the outcome persisted as its own ``panopto-discovery`` asset.
        """
        results = []
        links = {item['url']: item['source'] for item in seeds}
        discovery = self.discovery_resource(ctx.tree, ctx.pages, ctx.site)
        discovery_url, discovery_key = discovery['url'], discovery['asset_id']
        selected = list(dict.fromkeys(ctx.request.assets or ()))
        selected_panopto = {key for key in selected if key in catalog and catalog[key]['kind'] == 'panopto'}
        for key in sorted(selected_panopto - set(decisions)):
            url = catalog[key]['url']
            links.setdefault(url, pan.PanoptoLink(url, course_root=ctx.root))
        # A selected attachment (or a recording with an acquisition decision) must not
        # trigger dynamic menu discovery.  Discovery itself is a network
        # operation and is therefore gated before it can create a state
        # record or call the browser.
        need_discovery = not selected or discovery_key in selected or bool(selected_panopto - set(decisions))
        discovery_decision = decisions.get(discovery_key)
        if discovery_decision:
            results.append({'asset_id': discovery_key, 'kind': 'panopto-discovery',
                            'url': discovery_url,
                            'status': discovery_decision['decision'], 'reason': discovery_decision['reason']})
            need_discovery = False
        if not ctx.request.dry_run and need_discovery:
            with (contextlib.nullcontext(db) if db is not None else Store(ctx.root, create=True)) as discovery_db:
                discovery_key = discovery_db.asset('panopto-discovery', discovery_url)
                cached = None if ctx.request.refresh else discovery_db.reusable(discovery_key, ctx.snapshot)
                if cached:
                    for item in discovery_db.success(discovery_key).get('links', []):
                        link = pan.PanoptoLink(item['url'], course_root=ctx.root, link_title=item.get('title'))
                        links.setdefault(pan.canonical_viewer_url(link.url, site_config=ctx.site), link)
                else:
                    attempt = discovery_db.start(discovery_key, ctx.snapshot)
                    try:
                        session = ctx.session_factory()
                        browser, _ = session.transport()
                        discovered = pan.discover_course_menu_panopto_links(
                            ctx.root, browser, wait_seconds=2, retry_count=2,
                            course_id=ctx.tree['course_id'], pages=ctx.pages, site_config=ctx.site)
                        refresh = getattr(session, 'refresh_credentials', None)
                        if callable(refresh):
                            refresh()
                        for link in discovered:
                            links.setdefault(pan.canonical_viewer_url(link.url, site_config=ctx.site), link)
                        discovery_db.finish(attempt, 'complete', {
                            'links': [{'url': pan.canonical_viewer_url(l.url, site_config=ctx.site),
                                       'title': l.link_title} for l in discovered]})
                    except Exception as exc:
                        discovery_db.finish(attempt, 'failed', {'error': str(exc)})
                        results.append({'asset_id': discovery_key, 'status': 'failed',
                                        'error': redact_urls_for_error(str(exc)),
                                        'needs_action': needs_action(exc)})
        if discovery_key in selected and not discovery_decision and not any(r['status'] == 'failed' for r in results):
            if not ctx.request.dry_run:
                # Discovery-only retries must still expose unacquired recordings.
                with (contextlib.nullcontext(db) if db is not None else Store(ctx.root, create=True)) as inventory_db:
                    for url in links:
                        inventory_db.asset('panopto', url)
            results.append({'asset_id': discovery_key, 'kind': 'panopto-discovery',
                            'url': discovery_url,
                            'status': 'planned' if ctx.request.dry_run else 'complete'})
        return [_record('panopto', url, link) for url, link in links.items()], results

    def bootstrap_auth(self, ctx: FetchContext, link: pan.PanoptoLink) -> None:
        """Open one Panopto recording or archived LTI tool once to mint Panopto cookies.

        Navigation and cookie polling run inside one ego-browser subprocess:
        cookies are re-read at short intervals until the navigation turns them
        over, for at most ``_AUTH_TIMEOUT_SECONDS``, and the result is injected
        into the session's cookie store, which every Panopto fetch needs: a
        fetcher without one could not carry the minted cookies at all.
        """
        if ctx.panopto_bootstrapped:
            return
        ctx.panopto_bootstrapped = True
        session = ctx.session_factory()
        browser, fetcher = session.transport()
        cookie_store = getattr(fetcher, 'cookie_store', None)
        if cookie_store is None:
            raise RuntimeError('Panopto auth bootstrap requires the session cookie store')
        tools = pan.archived_panopto_tools(ctx.pages, site_config=ctx.site)
        target_url = tools[0]['href'] if tools else link.url
        match_url = pan.delivery_info_url(ctx.site)
        cookies = browser.open_and_poll_cookies(
            target_url,
            list(cookie_store.domains),
            match_url=match_url,
            previous_header=cookie_store.cached_cookie_header(match_url),
            timeout_seconds=_AUTH_TIMEOUT_SECONDS,
            poll_interval_seconds=pan.POLL_INTERVAL_SECONDS,
        )
        cookie_store.update(cookies)

    def fetch_with_bootstrap(self, ctx: FetchContext, link: pan.PanoptoLink) -> dict[str, Any]:
        """Fetch one Panopto recording over HTTP, bootstrapping auth at most once per run."""
        session = ctx.session_factory()
        _, fetcher = session.transport()
        if not pan.has_panopto_cookies(fetcher, site_config=ctx.site) and not ctx.panopto_bootstrapped:
            self.bootstrap_auth(ctx, link)
        try:
            return pan.fetch_delivery_info(fetcher, link, site_config=ctx.site)
        except pan.PanoptoAuthError as exc:
            if ctx.panopto_bootstrapped:
                raise SessionRequired(f'Panopto session expired: {exc}') from exc
            self.bootstrap_auth(ctx, link)
            try:
                return pan.fetch_delivery_info(fetcher, link, site_config=ctx.site)
            except pan.PanoptoAuthError as retry_exc:
                raise SessionRequired(f'Panopto session expired: {retry_exc}') from retry_exc

    def prefetch(self, db, ctx, items):
        """Prefetch delivery payloads concurrently over Keep-Alive connections.

        The first pending recording goes through ``fetch_with_bootstrap`` (a
        browser hop on the main thread when cookies are missing); the rest
        fan out over the session's HTTP fetcher. A sign-in failure on that
        first recording ends the prefetch there. Payloads reach ``build``
        through ``ctx.panopto_prefetched``.
        """
        pending = [item for item in items if self._download_pending(db, ctx, item)]
        if len(pending) < 2:
            return

        first = pending[0]
        try:
            first_data = self.fetch_with_bootstrap(ctx, first.source)
        except SessionRequired as exc:
            ctx.panopto_prefetched[first.key] = ('err', exc)
            return
        except ACQUISITION_ERRORS as exc:
            ctx.panopto_prefetched[first.key] = ('err', exc)
        else:
            ctx.panopto_prefetched[first.key] = ('ok', first_data)

        remaining = pending[1:]
        _, fetcher = ctx.session_factory().transport()

        def _fetch_one(item: WorkItem) -> tuple[str, str, Any]:
            try:
                return item.key, 'ok', pan.fetch_delivery_info(fetcher, item.source, site_config=ctx.site)
            except pan.PanoptoAuthError as exc:
                return item.key, 'err', SessionRequired(f'Panopto session expired: {exc}')
            except ACQUISITION_ERRORS as exc:
                return item.key, 'err', exc

        with ThreadPoolExecutor(max_workers=min(_PANOPTO_WORKERS, len(remaining))) as pool:
            for key, status_tag, payload in pool.map(_fetch_one, remaining):
                ctx.panopto_prefetched[key] = (status_tag, payload)

    @staticmethod
    def _download_pending(db: Store, ctx: FetchContext, item: WorkItem) -> bool:
        """Whether the recording still needs a payload: fetch-decided and not reusable."""
        key = item.key
        info = db.decision_info(key)
        if info and info['decision'] != 'fetch':
            return False
        return bool(ctx.request.refresh) or not db.reusable(key, ctx.snapshot)

    def build(self, ctx, resource):
        link = resource['source']
        key = resource['asset_id']
        return _PanoptoRecordingFetcher(
            provider=self,
            ctx=ctx,
            key=key,
            _panopto_link=link,
        )


@dataclass(frozen=True)
class _PanoptoRecordingFetcher:
    """Typed callable returned by :meth:`PanoptoProvider.build` with prefetch metadata."""

    provider: PanoptoProvider
    ctx: FetchContext
    key: str
    _panopto_link: pan.PanoptoLink

    def __call__(self, stage: Path) -> dict[str, Any]:
        prefetched = self.ctx.panopto_prefetched.pop(self.key, None)
        if prefetched is not None:
            tag, payload = prefetched
            if tag == 'err':
                raise payload
            data = payload
        else:
            data = self.provider.fetch_with_bootstrap(self.ctx, self._panopto_link)
        return pan.save_transcripts(
            replace(self._panopto_link, course_root=stage),
            data,
            site_config=self.ctx.site,
        )


def explicit_attachment_work(request: FetchRequest, session_factory: Callable[[], Any], site: SiteConfig) -> list[WorkItem]:
    """The one-off ``--url``/``--out`` override; deliberately not a provider."""
    assert request.url is not None and request.out is not None  # enforced by the CLI boundary
    destination = request.out
    attachment = Attachment(destination.name, request.url, original_filename=destination.name)
    return [WorkItem('attachments', request.url, {'destination': str(destination)},
                     AttachmentFetcher(session_factory, attachment, destination, site), source=attachment)]


# Registry order is execution order: it fixes the order planned resources are
# yielded in and the order unconfigured notices appear in fetch results.
PANOPTO = PanoptoProvider()
REGISTRY: dict[str, Provider] = {
    provider.kind: provider
    for provider in (AttachmentsProvider(), ReadingListProvider(), ExternalDocsProvider(),
                     YouTubeProvider(), PANOPTO)
}


def resource_kind(key):
    kind = key.split(':', 1)[0]
    return 'panopto' if kind == 'panopto-discovery' else kind


def requested_kinds(request):
    kinds = list(request.kinds or REGISTRY)
    if request.assets:
        selected = {resource_kind(key) for key in request.assets}
        kinds = [kind for kind in kinds if kind in selected]
    return kinds


def plan_resources(root, state, tree, pages, site, kinds=None) -> list[StaticResource]:
    """Deduplicated planned resources for *kinds*, in registry execution order."""
    selected = set(kinds) if kinds is not None else None
    records: list[StaticResource] = []
    for kind, provider in REGISTRY.items():
        if selected is not None and kind not in selected:
            continue
        records.extend(provider.plan(root, state, tree, pages, site))
    seen = set()
    unique = []
    for record in records:
        if record['asset_id'] in seen:
            continue
        seen.add(record['asset_id'])
        unique.append(record)
    return unique


def plan_catalog(root, state, tree, pages, site, kinds=None, *, resources=None) -> list[dict[str, Any]]:
    """Enumerate archived resources without browser, authentication or network."""
    resources = resources if resources is not None else plan_resources(root, state, tree, pages, site, kinds)
    catalog = [{'asset_id': item['asset_id'], 'kind': item['kind'], 'url': item['url'], 'metadata': item['metadata']}
               for item in resources]
    discovery = PANOPTO.discovery_resource(tree, pages, site)
    if discovery['metadata']['source_ids'] and (kinds is None or 'panopto' in kinds):
        catalog.append({key: value for key, value in discovery.items() if key != 'source'})
    return catalog
