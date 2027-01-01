"""One acquisition provider per resource kind; ``course_service.fetch`` orchestrates.

Hooks: ``plan`` (scan tree), ``build`` (download to stage), ``reusable_entry``/
``check_revision`` (earlier-success reuse and remote confirmation), ``prefetch``
(once per kind before its first item) and, for Panopto, ``expand`` (complete recording list).
The ``--url``/``--out`` explicit attachment path is a one-off override in ``fetch``, not a provider.
"""
from __future__ import annotations

import contextlib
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
from . import grades as gb
from . import lti_http
from . import panopto_transcripts as pan
from . import reading_lists as rl
from .redaction import redact_urls_for_error
from .resource_store import (
    Store,
    DecisionInfo,
    resource_id,
    file_evidence,
    file_stat_key,
    record_stage_evidence,
    stable_url,
)
from .safe_fetch import FetchError, RateLimitedError, cdn_path_key, filename_from_content_disposition
from .site_config import SiteConfig
from .sync_models import Attachment, Page
from .url_policy import (
    canonical_ultra_course_url,
    is_safe_public_https_url,
    is_trusted_attachment_source_url,
)
from . import youtube_transcripts as yt

if TYPE_CHECKING:
    from .course_service import Session
    from .safe_fetch import HttpFetcher
    from .runtime import CommandRunner


_PROBE_WORKERS = 3
_PANOPTO_WORKERS = 3


class StaticResource(TypedDict):
    """One offline resource description plus its kind-specific source object (an AttachmentPlan,
    ReadingListTool, ExternalDoc, YouTubeLink or PanoptoLink) that never leaves the in-process plan."""
    resource_id: str
    kind: str
    url: str
    metadata: dict[str, Any]
    source: Any


@dataclass
class WorkItem:
    """One executable download: a resource identity plus its stage callback. ``source`` is the kind-specific
    object the plan attached (or an explicit ``Attachment``); it never leaves the in-process plan."""

    kind: str
    url: str
    metadata: dict[str, Any]
    callback: Callable[[Path], dict[str, Any]]
    source: Any = None

    @property
    def key(self) -> str:
        return resource_id(self.kind, self.url)


def _default_runner() -> CommandRunner:
    from .runtime import CommandRunner
    return CommandRunner()


@dataclass
class FetchContext:
    """Per-fetch context handed to the provider hooks.

    ``session_factory`` lazily returns the (possibly caller-owned) ``Session``; only
    authenticated downloads and live Panopto expansion use it. Offline planning never opens one.
    The ``panopto_*`` and ``attachment_probes`` fields are provider-private caches.
    """
    root: Path
    tree: dict[str, Any]
    pages: list[Page]
    site: SiteConfig
    request: FetchRequest
    snapshot: str
    session_factory: Callable[[], Session]
    runner: CommandRunner = field(default_factory=_default_runner)
    reading_list_resolved: dict[str, tuple[str, str]] = field(default_factory=dict)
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
    return {'resource_id': resource_id(kind, stable), 'kind': kind, 'url': stable,
            'metadata': metadata or {}, 'source': source}


class Provider:
    """Per-kind acquisition knowledge; see the module docstring."""

    kind: str
    #: Stateless HTTP/subprocess kinds may download in worker threads; session-bound kinds stay sequential.
    supports_concurrent_download: bool = False
    #: The kind's item list is completed live (``expand``) before anything is built.
    has_dynamic_discovery: bool = False
    #: Opt-in kinds run only when explicitly selected via ``--kind`` or ``--resource``.
    opt_in: bool = False

    def plan(self, root: Path, state: ArchiveState, tree: dict[str, Any],
             pages: list[Page], site: SiteConfig) -> list[StaticResource]:
        """Offline enumeration from the published tree; no session or network."""
        raise NotImplementedError

    def configured(self, ctx: FetchContext) -> bool:
        return True

    def unconfigured_notice(self, ctx: FetchContext) -> dict[str, Any]:
        raise NotImplementedError  # only reached when configured() is False

    def probe(self, ctx: FetchContext, url: str) -> Callable[[], dict[str, Any] | None] | None:
        """Remote revision probe for the refresh-reuse check, or None."""
        return None

    def build(self, ctx: FetchContext, resource: StaticResource) -> Callable[[Path], dict[str, Any]]:
        raise NotImplementedError

    def work_item(self, ctx: FetchContext, resource: StaticResource) -> WorkItem:
        return WorkItem(resource['kind'], resource['url'], resource['metadata'],
                         self.build(ctx, resource), source=resource['source'])

    def expand(self, ctx: FetchContext, seeds: list[StaticResource], *, catalog: dict[str, dict[str, Any]],
               decisions: dict[str, DecisionInfo], db: Store | None = None) -> tuple[list[StaticResource], list[dict[str, Any]]]:
        """Complete the kind's planned resources; static kinds have nothing to add."""
        return list(seeds), []

    def reusable_entry(self, db: Store, key: str, snapshot: str) -> dict[str, Any] | None:
        """The earlier success standing in for a download, or None to download again.

        By default a success outlives the snapshot that produced it. Kinds whose
        content changes within a term restrict reuse to *snapshot*; an uncaptioned
        video is asked again per snapshot until captions exist.
        """
        return db.reusable(key)

    def check_revision(self, db: Store, ctx: FetchContext, item: WorkItem, reusable: dict[str, Any],
                       *, batch_save: bool = False) -> dict[str, Any] | None:
        """Confirm *reusable* still covers *item*: the early row, or None to download."""
        return reusable

    def prefetch(self, db: Store, ctx: FetchContext, items: list[WorkItem]) -> None:
        """Run kind-wide work once, before the kind's first item executes."""

    def warm_transport(self, ctx: FetchContext) -> None:
        """Initialize shared transports once on the main thread before a fan-out."""


def _is_html_wrapper(attachment: Attachment) -> bool:
    """True for Blackboard's generated ``UNSAFE_HTML`` page that links the real document."""
    return is_unsafe_html_attachment_name(attachment.original_filename or attachment.text)


def attachment_download(session: Session, attachment: Attachment, destination: Path, stage: Path, *,
                        site_config: SiteConfig) -> dict[str, Any]:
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

    ``html_wrapper``: the local file is the document the ``UNSAFE_HTML`` page links
    to, so the probed page length cannot be compared with it.
    """

    session_factory: Callable[[], Session]
    attachment: Attachment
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
    attachment: Attachment
    destination: Path


def destination_priority(path: Path) -> int:
    text = str(path).casefold()
    if text.startswith("assessments/") or "assessment" in text:
        return 30
    if text.startswith("weeks/"):
        return 20
    if text.startswith("admin/"):
        return 0
    return 10


def plan_unique_attachments(pages: Iterable[Page], bucket_for_page: Callable[[Page], str]) -> list[AttachmentPlan]:
    """Choose one deterministic, hierarchy-preferred destination per source URL."""
    plans: dict[str, AttachmentPlan] = {}
    order: list[str] = []
    for page in pages:
        bucket = bucket_for_page(page)
        for attachment in page.attachments:
            href = attachment.href or ""
            if not href:
                continue
            # LTI launch and external-link handlers are kept on the page for the URL but
            # are not downloadable files; Books & Tools LTI placements stay discoverable
            # via ``external_links`` downstream.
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

    ``local_size`` is None when the probed length cannot be compared with the local file.
    """
    remote = cdn_path_key(head.get('effective_url') or '')
    if prior.get('cdn_path') != remote:
        return True
    length = head.get('content_length')
    return local_size is not None and isinstance(length, int) and length != local_size


def _is_html_wrapper_item(item: WorkItem) -> bool:
    return isinstance(item.callback, AttachmentFetcher) and item.callback.html_wrapper


class AttachmentsProvider(Provider):
    kind = 'attachments'
    supports_concurrent_download = True

    def plan(self, root: Path, state: ArchiveState, tree: dict[str, Any], pages: list[Page], site: SiteConfig) -> list[StaticResource]:
        planned = []
        for plan in plan_unique_attachments(pages, state.bucket_for_page):
            if is_trusted_attachment_source_url(plan.attachment.href, site_config=site):
                planned.append(_record('attachments', plan.attachment.href, plan, {'destination': str(plan.destination)}))
        return planned

    def probe(self, ctx: FetchContext, url: str) -> Callable[[], dict[str, Any] | None]:
        def revision_probe() -> dict[str, Any] | None:
            session = ctx.session_factory()
            _, fetcher = session.transport()
            return fetcher.probe(url, url_policy=is_safe_public_https_url)
        return revision_probe

    def build(self, ctx: FetchContext, resource: StaticResource) -> Callable[[Path], dict[str, Any]]:
        plan = resource['source']
        return AttachmentFetcher(ctx.session_factory, plan.attachment, plan.destination, ctx.site)

    def check_revision(self, db: Store, ctx: FetchContext, item: WorkItem, reusable: dict[str, Any], *,
                       batch_save: bool = False) -> dict[str, Any] | None:
        """Confirm a reusable attachment against the remote before keeping it.

        A changed CDN path or length downloads again, an unreachable remote keeps
        the local copy (``revision_check_skipped``), and a missing sign-in is recorded
        as the run's action item. The probe comes from ``prefetch`` when one ran, else runs live.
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
        db.resource(item.kind, item.url, {'checked_snapshot': ctx.snapshot}, save=not batch_save)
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

    def prefetch(self, db: Store, ctx: FetchContext, items: list[WorkItem]) -> None:
        """Probe reusable attachments concurrently over Keep-Alive connections.

        The session's cookie cache is warmed on the main thread before the fan-out;
        an acquisition failure there ends the prefetch so checks probe live instead.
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

    def warm_transport(self, ctx: FetchContext) -> None:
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

    def plan(self, root: Path, state: ArchiveState, tree: dict[str, Any], pages: list[Page], site: SiteConfig) -> list[StaticResource]:
        planned = []
        for tool in rl.iter_archived_reading_list_tools(root, tree=tree, pages=pages, site_config=site):
            for fmt in ('ris', 'xlsx'):
                sep = '&' if '?' in tool.launch_url else '?'
                planned.append(_record('reading-list', tool.launch_url + sep + 'export_format=' + fmt,
                                       tool, {'format': fmt}))
        return planned

    def configured(self, ctx: FetchContext) -> bool:
        return bool(ctx.site.leganto_origin)

    def unconfigured_notice(self, ctx: FetchContext) -> dict[str, Any]:
        return {'resource_id': 'reading-list:unconfigured', 'kind': 'reading-list',
                'url': None, 'status': 'unavailable',
                'reason': 'site-config-missing-leganto-origin'}

    def reusable_entry(self, db: Store, key: str, snapshot: str) -> dict[str, Any] | None:
        """Reading lists change within a term: only the same snapshot's success stands in."""
        return db.reusable(key, snapshot)

    def build(self, ctx: FetchContext, resource: StaticResource) -> Callable[[Path], dict[str, Any]]:
        tool = resource['source']
        fmt = resource['metadata']['format']
        def export(stage: Path) -> dict[str, Any]:
            _, fetcher = ctx.session_factory().transport()
            return rl.export_reading_list(fetcher, replace(tool, course_root=stage), formats=(fmt,),
                                          site_config=ctx.site,
                                          resolved_cache=ctx.reading_list_resolved)
        return export


class ExternalDocsProvider(Provider):
    kind = 'external-docs'
    supports_concurrent_download = True

    def plan(self, root: Path, state: ArchiveState, tree: dict[str, Any], pages: list[Page], site: SiteConfig) -> list[StaticResource]:
        return [_record('external-docs', doc.url, doc)
                for doc in ext.iter_external_documents(root, tree=tree, pages=pages, site_config=site)]

    def warm_transport(self, ctx: FetchContext) -> None:
        """Create the shared HTTP fetcher on the main thread before worker threads reuse it."""
        ctx.get_external_fetcher()

    def build(self, ctx: FetchContext, resource: StaticResource) -> Callable[[Path], dict[str, Any]]:
        doc = resource['source']
        def download(stage: Path) -> dict[str, Any]:
            return ext.download_document(
                replace(doc, course_root=stage),
                fetcher=ctx.get_external_fetcher(),
            )
        return download


class YouTubeProvider(Provider):
    kind = 'youtube'
    supports_concurrent_download = True

    def plan(self, root: Path, state: ArchiveState, tree: dict[str, Any], pages: list[Page], site: SiteConfig) -> list[StaticResource]:
        return [_record('youtube', yt.canonical_viewer_url(link.url), link)
                for link in yt.iter_youtube_links(root, pages=pages)]

    def reusable_entry(self, db: Store, key: str, snapshot: str) -> dict[str, Any] | None:
        """A captured transcript outlives the snapshot; ``no-captions`` is asked again per snapshot."""
        reusable = db.reusable(key)
        if reusable and reusable['previous_status'] != 'complete':
            return db.reusable(key, snapshot)
        return reusable

    def build(self, ctx: FetchContext, resource: StaticResource) -> Callable[[Path], dict[str, Any]]:
        link = resource['source']
        def video(stage: Path) -> dict[str, Any]:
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

    def plan(self, root: Path, state: ArchiveState, tree: dict[str, Any], pages: list[Page], site: SiteConfig) -> list[StaticResource]:
        return [_record('panopto', pan.canonical_viewer_url(link.url, site_config=site), link)
                for link in pan.iter_panopto_links(root, pages=pages, site_config=site)]

    @staticmethod
    def discovery_resource(tree: dict[str, Any], pages: list[Page], site: SiteConfig) -> StaticResource:
        sources = [page.content_id for page in pages if any(
            link.get('kind') == 'lti_launch' and str(link.get('handle', '')).lower() == 'panopto'
            for link in page.external_links)]
        return _record('panopto-discovery', canonical_ultra_course_url(tree['course_id'], site_config=site),
                       None, {'source_ids': sources})

    def configured(self, ctx: FetchContext) -> bool:
        return bool(ctx.site.panopto_origin)

    def unconfigured_notice(self, ctx: FetchContext) -> dict[str, Any]:
        resource = self.discovery_resource(ctx.tree, ctx.pages, ctx.site)
        if resource['metadata']['source_ids']:
            return {'resource_id': resource['resource_id'], 'kind': resource['kind'],
                    'url': resource['url'], 'status': 'unavailable',
                    'reason': 'site-config-missing-panopto-origin'}
        return {'resource_id': 'panopto:unconfigured', 'kind': 'panopto',
                'url': None, 'status': 'unavailable',
                'reason': 'site-config-missing-panopto-origin'}

    def reusable_entry(self, db: Store, key: str, snapshot: str) -> dict[str, Any] | None:
        """Recordings change within a term: only the same snapshot's success stands in."""
        return db.reusable(key, snapshot)

    def expand(self, ctx: FetchContext, seeds: list[StaticResource], *, catalog: dict[str, dict[str, Any]],
               decisions: dict[str, DecisionInfo], db: Store | None = None) -> tuple[list[StaticResource], list[dict[str, Any]]]:
        """Dynamic course-menu discovery for recordings the tree cannot list.

        Reuses a cached discovery run's recorded links, otherwise walks the course
        menu live over HTTP (archived tools, else the course menu) and persists the
        outcome as its own ``panopto-discovery`` resource.
        """
        results: list[dict[str, Any]] = []
        links = {item['url']: item['source'] for item in seeds}
        discovery = self.discovery_resource(ctx.tree, ctx.pages, ctx.site)
        discovery_url, discovery_key = discovery['url'], discovery['resource_id']
        selected = list(dict.fromkeys(ctx.request.resources or ()))
        selected_panopto = {key for key in selected if key in catalog and catalog[key]['kind'] == 'panopto'}
        for key in sorted(selected_panopto - set(decisions)):
            url = catalog[key]['url']
            links.setdefault(url, pan.PanoptoLink(url, course_root=ctx.root))
        # A selected attachment (or a decided recording) must not trigger dynamic menu discovery:
        # discovery is a network operation, gated before creating a state record or a session.
        need_discovery = not selected or discovery_key in selected or bool(selected_panopto - set(decisions))
        discovery_decision = decisions.get(discovery_key)
        if discovery_decision:
            results.append({'resource_id': discovery_key, 'kind': 'panopto-discovery',
                            'url': discovery_url,
                            'status': discovery_decision['decision'], 'reason': discovery_decision['reason']})
            need_discovery = False
        if not ctx.request.dry_run and need_discovery:
            with (contextlib.nullcontext(db) if db is not None else Store(ctx.root, create=True)) as discovery_db:
                discovery_key = discovery_db.resource('panopto-discovery', discovery_url)
                cached = None if ctx.request.refresh else discovery_db.reusable(discovery_key, ctx.snapshot)
                if cached:
                    for item in discovery_db.success(discovery_key).get('links', []):
                        link = pan.PanoptoLink(item['url'], course_root=ctx.root, link_title=item.get('title'))
                        links.setdefault(pan.canonical_viewer_url(link.url, site_config=ctx.site), link)
                else:
                    attempt = discovery_db.start(discovery_key, ctx.snapshot)
                    try:
                        session = ctx.session_factory()
                        _, fetcher = session.transport()
                        discovered = pan.discover_course_menu_panopto_links(
                            ctx.root, fetcher, course_id=ctx.tree['course_id'], pages=ctx.pages,
                            site_config=ctx.site)
                        for link in discovered:
                            links.setdefault(pan.canonical_viewer_url(link.url, site_config=ctx.site), link)
                        discovery_db.finish(attempt, 'complete', {
                            'links': [{'url': pan.canonical_viewer_url(l.url, site_config=ctx.site),
                                       'title': l.link_title} for l in discovered]})
                    except ACQUISITION_ERRORS as exc:
                        discovery_db.finish(attempt, 'failed', {'error': str(exc)})
                        failed = {'resource_id': discovery_key, 'status': 'failed',
                                  'error': redact_urls_for_error(str(exc)),
                                  'needs_action': needs_action(exc)}
                        if isinstance(exc, RateLimitedError) and (
                                exc.origin is None or ctx.site.matches_origin(exc.origin)):
                            # Stop the run cleanly once the discovery record is closed, not left pending.
                            failed['rate_limited'] = True
                        results.append(failed)
        if discovery_key in selected and not discovery_decision and not any(r['status'] == 'failed' for r in results):
            if not ctx.request.dry_run and links:
                # Discovery-only retries must still expose unacquired recordings.
                with (contextlib.nullcontext(db) if db is not None else Store(ctx.root, create=True)) as inventory_db:
                    try:
                        for url in links:
                            inventory_db.resource('panopto', url, save=False)
                    finally:
                        inventory_db.flush()
            results.append({'resource_id': discovery_key, 'kind': 'panopto-discovery',
                            'url': discovery_url,
                            'status': 'planned' if ctx.request.dry_run else 'complete'})
        return [_record('panopto', url, link) for url, link in links.items()], results

    def bootstrap_auth(self, ctx: FetchContext, link: pan.PanoptoLink) -> None:
        """Mint Panopto cookies once, purely over the HTTP LTI launch.

        The archived Panopto tools in ``ctx.pages`` are replayed first; when none are
        archived, the course menu is queried live and those tools are replayed instead.
        ``launch_lti_http`` merges the minted cookies into the session's cookie store; if
        no launch yields Panopto cookies, the session has expired (``SessionRequired``).
        """
        if ctx.panopto_bootstrapped:
            return
        ctx.panopto_bootstrapped = True
        if not ctx.site.panopto_origin:
            raise RuntimeError('Panopto auth bootstrap requires a configured Panopto origin')
        session = ctx.session_factory()
        _, fetcher = session.transport()
        cookie_store = getattr(fetcher, 'cookie_store', None)
        if cookie_store is None:
            raise RuntimeError('Panopto auth bootstrap requires the session cookie store')
        tool_urls = [tool['href'] for tool in pan.archived_panopto_tools(ctx.pages, site_config=ctx.site)]
        if not tool_urls and ctx.tree.get('course_id'):
            tool_urls = [
                tool['href'] for tool in pan.discover_course_menu_panopto_tools_http(
                    fetcher, course_id=ctx.tree['course_id'], site_config=ctx.site)
            ]
        bootstrap_error = ''
        try:
            minted = pan.bootstrap_cookies_http(
                tool_urls, fetcher=fetcher, site_config=ctx.site, cookie_store=cookie_store)
        except lti_http.LtiHttpError as exc:
            # A refused hop or transfer failure is reported (redacted), not masked as an expired session.
            minted = []
            bootstrap_error = ': ' + redact_urls_for_error(str(exc))
        except FetchError:
            minted = []
        if not minted:
            raise SessionRequired('Panopto session expired; sign in to Blackboard and re-run' + bootstrap_error)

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

    def prefetch(self, db: Store, ctx: FetchContext, items: list[WorkItem]) -> None:
        """Prefetch delivery payloads concurrently over Keep-Alive connections.

        The first pending recording goes through ``fetch_with_bootstrap`` (a main-thread
        LTI bootstrap when cookies are missing); the rest fan out over the HTTP fetcher.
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
        return ctx.request.refresh or not db.reusable(key, ctx.snapshot)

    def build(self, ctx: FetchContext, resource: StaticResource) -> Callable[[Path], dict[str, Any]]:
        link = resource['source']
        key = resource['resource_id']
        return _PanoptoRecordingFetcher(
            provider=self,
            ctx=ctx,
            key=key,
            _panopto_link=link,
        )


@dataclass(frozen=True)
class _PanoptoRecordingFetcher:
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


class GradesProvider(Provider):
    """Opt-in read-only archival of student grades, feedback, rubrics, and submissions."""

    kind = 'grades'
    opt_in = True

    def plan(self, root: Path, state: ArchiveState, tree: dict[str, Any],
             pages: list[Page], site: SiteConfig) -> list[StaticResource]:
        course_id = str(tree.get('course_id') or '').strip()
        if not course_id:
            return []
        url = gb.gradebook_url(course_id, site_config=site)
        return [_record('grades', url, course_id, {'course_id': course_id})]

    def build(self, ctx: FetchContext, resource: StaticResource) -> Callable[[Path], dict[str, Any]]:
        course_id = str(resource['source'])

        def run(stage: Path) -> dict[str, Any]:
            _, fetcher = ctx.session_factory().transport()
            payload = gb.fetch_gradebook(fetcher, course_id, site_config=ctx.site, pages=ctx.pages)
            return gb.save_gradebook(stage, payload, fetcher, site_config=ctx.site, pages=ctx.pages)

        return run

    def check_revision(self, db: Store, ctx: FetchContext, item: WorkItem, reusable: dict[str, Any], *,
                       batch_save: bool = False) -> dict[str, Any] | None:
        """Re-fetch whenever the remote gradebook fingerprint changes."""
        key = item.key
        prior = db.revision(key)
        course_id = str(item.source or ctx.tree.get('course_id') or '')
        try:
            _, fetcher = ctx.session_factory().transport()
            remote_fp = gb.fetch_gradebook_fingerprint(fetcher, course_id, site_config=ctx.site)
        except SessionRequired as exc:
            db.finish(db.start(key, ctx.snapshot), 'failed', {'error': str(exc)})
            return {**reusable, 'status': 'failed', 'error': redact_urls_for_error(str(exc)),
                    'needs_action': needs_action(exc)}
        except ACQUISITION_ERRORS as exc:
            return {**reusable, 'revision_check_skipped': True, 'reason': redact_urls_for_error(str(exc))}
        if prior.get('fingerprint') != remote_fp:
            return None
        return reusable


def explicit_attachment_work(request: FetchRequest, session_factory: Callable[[], Session], site: SiteConfig) -> list[WorkItem]:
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
                     YouTubeProvider(), PANOPTO, GradesProvider())
}
DEFAULT_KINDS: tuple[str, ...] = tuple(kind for kind, provider in REGISTRY.items() if not provider.opt_in)
OPT_IN_KINDS: frozenset[str] = frozenset(kind for kind, provider in REGISTRY.items() if provider.opt_in)


def resource_kind(key: str) -> str:
    kind = key.split(':', 1)[0]
    return 'panopto' if kind == 'panopto-discovery' else kind


def expected_resource_ids(planned: Iterable[dict[str, Any]], catalog: dict[str, dict[str, Any]]) -> list[str]:
    """Planned ids plus the registered dynamic/opt-in catalog rows, deduplicated in order.

    Kinds with dynamic discovery or opt-in registration appear in the store's
    catalog without a static planned row; they are still expected resources.
    """
    dynamic_kinds = {provider.kind for provider in REGISTRY.values()
                     if provider.has_dynamic_discovery or provider.opt_in}
    return list(dict.fromkeys(
        [item['resource_id'] for item in planned]
        + [key for key in catalog if resource_kind(key) in dynamic_kinds]))


def requested_kinds(request: FetchRequest) -> list[str]:
    if request.kinds:
        kinds = list(request.kinds)
    elif request.resources:
        kinds = list(REGISTRY)
    else:
        kinds = list(DEFAULT_KINDS)
    if request.resources:
        selected = {resource_kind(key) for key in request.resources}
        kinds = [kind for kind in kinds if kind in selected]
    return kinds


def plan_resources(root: Path, state: ArchiveState, tree: dict[str, Any], pages: list[Page], site: SiteConfig,
                  kinds: Iterable[str] | None = None) -> list[StaticResource]:
    """Deduplicated planned resources for *kinds*, in registry execution order."""
    selected = set(DEFAULT_KINDS) if kinds is None else set(kinds)
    records: list[StaticResource] = []
    for kind, provider in REGISTRY.items():
        if kind not in selected:
            continue
        records.extend(provider.plan(root, state, tree, pages, site))
    seen = set()
    unique = []
    for record in records:
        if record['resource_id'] in seen:
            continue
        seen.add(record['resource_id'])
        unique.append(record)
    return unique


def plan_catalog(root: Path, state: ArchiveState, tree: dict[str, Any], pages: list[Page], site: SiteConfig,
                kinds: Iterable[str] | None = None, *, resources: list[StaticResource] | None = None) -> list[dict[str, Any]]:
    """Enumerate archived resources without authentication or network."""
    resources = resources if resources is not None else plan_resources(root, state, tree, pages, site, kinds)
    catalog: list[dict[str, Any]] = [{'resource_id': item['resource_id'], 'kind': item['kind'], 'url': item['url'], 'metadata': item['metadata']}
                                    for item in resources]
    discovery = PANOPTO.discovery_resource(tree, pages, site)
    if discovery['metadata']['source_ids'] and (kinds is None or 'panopto' in kinds):
        catalog.append({key: value for key, value in discovery.items() if key != 'source'})
    return catalog
