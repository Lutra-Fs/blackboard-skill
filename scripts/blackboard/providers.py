"""One acquisition provider per resource kind.

Each provider owns its kind's knowledge: how the published tree is scanned
for candidates (``plan``) and how one resource is downloaded into the per-attempt
staging directory (``build``). Panopto additionally expands its recording list.
``course_service.fetch`` orchestrates: it sequences providers, filters by
request scope and stored decisions, and runs every download through
``Store.acquisition``. The ``--url``/``--out`` explicit attachment path is a
one-off override in ``fetch`` and deliberately not a provider.
"""
from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from .archive_io import ArchiveIntegrityError, safe_archive_path
from .archive_repository import ArchiveState
from .attachment_plan import plan_unique_attachments
from .browser_backend import has_browser_method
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
from .resource_store import (
    Store,
    VERIFIED_EVIDENCE_KEY,
    asset_id,
    file_evidence,
    file_stat_key,
    stable_url,
    _needs_action,
)
from .redaction import redact_urls_for_error
from .site_config import SiteConfig
from .sync_models import Page
from .ultra_content import canonical_ultra_course_url
from .url_policy import is_safe_public_https_url, is_trusted_attachment_source_url
from . import youtube_transcripts as yt

if TYPE_CHECKING:
    from .safe_fetch import HttpFetcher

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


def _default_runner():
    from .runtime import CommandRunner
    return CommandRunner()


def _is_html_wrapper(attachment: Any) -> bool:
    """True for Blackboard's generated ``UNSAFE_HTML`` page that links the real document."""
    return is_unsafe_html_attachment_name(attachment.original_filename or attachment.text)


@dataclass
class FetchContext:
    """Per-fetch context handed to the provider hooks.

    ``session_factory`` lazily returns the (possibly caller-owned)
    ``course_service.Session``; only browser-backed downloads and live
    Panopto expansion use it. Offline planning never opens a browser.
    """
    root: Path
    tree: dict[str, Any]
    pages: list[Page]
    site: SiteConfig
    request: FetchRequest
    snapshot: str
    session_factory: Callable[[], Any]
    runner: Any = field(default_factory=_default_runner)
    panopto_prefetched: dict[str, tuple[str, Any]] = field(default_factory=dict)
    panopto_bootstrapped: bool = False
    reading_list_resolved: dict[str, tuple[str, str, int]] = field(default_factory=dict)
    external_fetcher: HttpFetcher | None = None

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


def attachment_download(session, attachment, destination, stage, *, site_config: SiteConfig):
    from .safe_fetch import cdn_path_key, filename_from_content_disposition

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
        result[VERIFIED_EVIDENCE_KEY] = {target.resolve(): (stat_key, evidence)}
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


class AttachmentsProvider(Provider):
    kind = 'attachments'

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

    def build(self, ctx, resource):
        tool = resource['source']
        fmt = resource['metadata']['format']
        def export(stage):
            session = ctx.session_factory()
            browser, fetcher = session.transport()
            return rl.export_reading_list(browser, fetcher, replace(tool, course_root=stage),
                                          wait_seconds=2, retry_count=2, formats=(fmt,),
                                          site_config=ctx.site,
                                          refresh_credentials=session.refresh_credentials,
                                          resolved_cache=ctx.reading_list_resolved)
        return export


class ExternalDocsProvider(Provider):
    kind = 'external-docs'

    def plan(self, root, state, tree, pages, site):
        return [_record('external-docs', doc.url, doc)
                for doc in ext.iter_external_documents(root, tree=tree, pages=pages, site_config=site)]

    def build(self, ctx, resource):
        doc = resource['source']
        def download(stage):
            return ext.download_document(
                replace(doc, course_root=stage),
                runner=ctx.runner,
                fetcher=ctx.get_external_fetcher(),
            )
        return download


class YouTubeProvider(Provider):
    kind = 'youtube'

    def plan(self, root, state, tree, pages, site):
        return [_record('youtube', yt.canonical_viewer_url(link.url), link)
                for link in yt.iter_youtube_links(root, pages=pages)]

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


_AUTH_TIMEOUT_SECONDS = 2.0


class PanoptoProvider(Provider):
    kind = 'panopto'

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
                                        'needs_action': _needs_action(exc)})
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

        Cookies are re-read at short intervals until the navigation turns them
        over, for at most ``_AUTH_TIMEOUT_SECONDS``; the former fixed wait was
        paid even when the cookies were already there.
        """
        if ctx.panopto_bootstrapped:
            return
        ctx.panopto_bootstrapped = True
        session = ctx.session_factory()
        browser, fetcher = session.transport()
        tools = pan.archived_panopto_tools(ctx.pages, site_config=ctx.site)
        target_url = tools[0]['href'] if tools else link.url
        cookie_store = getattr(fetcher, 'cookie_store', None)
        if (
            cookie_store is not None
            and has_browser_method(browser, 'open_and_poll_cookies')
            and hasattr(cookie_store, 'domains')
            and callable(getattr(cookie_store, 'update', None))
        ):
            match_url = pan.delivery_info_url(ctx.site)
            cached_header_fn = getattr(cookie_store, 'cached_cookie_header', None)
            previous_header = cached_header_fn(match_url) if callable(cached_header_fn) else None
            cookies = browser.open_and_poll_cookies(
                target_url,
                list(cookie_store.domains),
                match_url=match_url,
                previous_header=previous_header,
                timeout_seconds=_AUTH_TIMEOUT_SECONDS,
                poll_interval_seconds=pan.POLL_INTERVAL_SECONDS,
            )
            cookie_store.update(cookies)
            return
        before = pan.panopto_cookie_header(fetcher, site_config=ctx.site)
        browser.open(target_url)
        refresh = getattr(session, 'refresh_credentials', None)
        deadline = time.monotonic() + _AUTH_TIMEOUT_SECONDS
        while True:
            if callable(refresh):
                refresh()
            after = pan.panopto_cookie_header(fetcher, site_config=ctx.site)
            # Without a cookie store nothing is observable; otherwise the stale
            # cookies must differ before the navigation counts as minted.
            if cookie_store is None or (after and after != before):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(pan.POLL_INTERVAL_SECONDS, remaining))

    def fetch_with_bootstrap(self, ctx: FetchContext, link: pan.PanoptoLink) -> dict[str, Any]:
        """Fetch one Panopto recording over HTTP, bootstrapping auth at most once per run."""
        from .browser_backend import SessionRequired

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
