"""Capture/publish and materialize are separate, idempotent operations."""
from __future__ import annotations
import contextlib
import shlex
import sys
import uuid
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

from .archive_io import ArchiveIntegrityError, is_dataless, safe_archive_path, safe_path_component
from .archive_inventory import (
    compute_coverage,
    dataless_size,
    identity_state_issue,
    resolve_site,
    resource_catalog,
    site_origin_mismatch,
    verify_state_identity,
)
from .archive_repository import ArchiveState, MetadataWriter, snapshot_id
from .crawl_policy import evaluate_crawl_completeness
from . import providers
from .browser_backend import BrowserSession
from .cookie_store import CookieProvider, CookieStore
from .redaction import clean, stable_url
from .resource_store import (
    Acquisition,
    DecisionInfo,
    Store,
    resource_id,
    run_in_stage,
    validate_file_signature,
)
from .rest_crawler import RestCrawler
from .safe_fetch import HttpFetcher, RateLimitedError
from .site_config import SiteConfig
from .sync_models import Page
from .url_policy import parse_course_id, require_blackboard_id
from .cli_requests import CLI_PATH, FetchRequest, BrowserOptions, UsageError

def resolve_course(value: str, site_config: SiteConfig) -> str:
    try:
        if value.startswith('_'):
            return require_blackboard_id(value)
        return parse_course_id(value, None, site_config=site_config)
    except (RuntimeError, ValueError) as exc:
        raise UsageError(str(exc)) from exc


class Session:
    """One course run: a ``CookieProvider`` (ego-browser by default), its cookie store and an HTTP fetcher.

    ``cookie_provider`` lets another runtime supply cookies; it must satisfy ``CookieProvider``
    and is closed with the session.
    """

    def __init__(self, course_id: str, options: BrowserOptions, *, site_config: SiteConfig,
                 cookie_provider: CookieProvider | None = None) -> None:
        self.site = site_config
        origin_token = self.site.origin.split('://', 1)[1].replace('.', '_').replace(':', '_')
        default_session = f"blackboard-{origin_token}-{course_id.strip('_')}"
        # Same-source invariant by construction: the store reads cookies only through this provider.
        self.browser = cookie_provider if cookie_provider is not None else BrowserSession(
            session=options.browser_session or default_session)
        self.cookies = CookieStore(self.browser, domains=self.site.cookie_origins())
        self.fetcher = HttpFetcher(cookie_store=self.cookies, auth_origin=self.site.origin,
                                   site_config=self.site)

    def transport(self) -> tuple[CookieProvider, HttpFetcher]:
        """Return business transports without reading cookies or checking login."""
        return self.browser, self.fetcher

    def close(self) -> None:
        try:
            if hasattr(self.fetcher, 'close'):
                self.fetcher.close()
        finally:
            self.browser.close()


def ensure_writable(root: Path) -> None:
    if not root.is_dir():
        raise ValueError('Course root must already exist')
    if (root / '_blackboard/course-tree.json').exists() and not (root / '_blackboard/state.json').exists():
        raise ArchiveIntegrityError(
            'Archive state is missing; restore a complete initialized archive or capture into a new course directory'
        )


def _has_unstageable_page_ids(pages: list[Page]) -> bool:
    seen: set[str] = set()
    for page in pages:
        try:
            content_id = safe_path_component(page.content_id, label='Blackboard content id')
        except ArchiveIntegrityError:
            return True
        if content_id in seen:
            return True
        seen.add(content_id)
    return False


def capture(root: Path, course: str, session: Session | None, *, dry_run: bool = False,
            site_config: SiteConfig | None = None, pages: list[Page] | None = None,
            source_status: dict[str, Any] | None = None) -> dict[str, Any]:
    state = ArchiveState(root)
    site = resolve_site(site_config, state.existing_tree, course=course)
    course_id = resolve_course(course, site)
    if state.existing_tree and state.existing_tree.get('course_id') != course_id:
        raise ArchiveIntegrityError('Course ID does not match existing archive')
    if state.existing_tree and site_origin_mismatch(state.existing_tree, site):
        raise ArchiveIntegrityError('Site origin does not match existing archive')
    if state.existing_tree:
        state.validate_tree_structure(state.existing_tree)
    if pages is None:
        assert session is not None
        _, fetcher = session.transport()
        crawler = RestCrawler(fetcher, course_id, site_config=site)
        pages = crawler.crawl()
        source_status = {'rest': crawler.rest_status}
    # Strip transient credentials from both structured metadata and body URLs.
    pages = [replace(p, url=stable_url(p.url), body_text=clean(p.body_text),
                     description_text=clean(p.description_text),
                     attachments=[replace(a, href=stable_url(a.href)) for a in p.attachments],
                     child_links=clean(p.child_links), external_links=clean(p.external_links),
                     unresolved_assets=clean(p.unresolved_assets)) for p in pages]
    gate = evaluate_crawl_completeness(pages, clean(source_status or {}), state.existing_tree)
    if dry_run:
        return {'published': False, 'dry_run': True, 'crawl': gate,
                'outcome': 'complete' if gate['safe_to_replace'] else 'blocked'}
    with Store(root, create=True) as db:
        generation = uuid.uuid4().hex
        db.ensure_identity(site.origin, course_id)
        skip_staging = (
            not gate['safe_to_replace']
            and ('duplicate-node-id' in gate['reasons'] or _has_unstageable_page_ids(pages))
        )
        if not skip_staging:
            writer = MetadataWriter(state, course_id, run_id=generation, site_config=site)
            writer.write_page_artifacts(pages, gate, defer_publish=True)
            # Verify a generation before selecting it, regardless of optional integrations.
            state.verify_snapshot(writer.last_tree_payload, verify_page_files=False)
            if gate['safe_to_replace']:
                writer.publish_generation(generation)
        result = {'snapshot': generation, 'published': gate['safe_to_replace'], 'crawl': gate,
                  'outcome': 'complete' if gate['safe_to_replace'] else 'blocked',
                  'next': 'pull --files-only' if gate['safe_to_replace']
                  else 'pull --pages-only again after resolving crawl errors'}
        db.run('capture', result, run_id=generation, status='complete' if gate['safe_to_replace'] else 'blocked')
        return result


def status(root: Path, *, site_config: SiteConfig | None = None) -> dict[str, Any]:
    state = ArchiveState(root)
    if not state.existing_tree:
        state_path = safe_archive_path(root, '_blackboard/state.json')
        if state_path.exists():
            raise ArchiveIntegrityError('Course state exists without a published course tree')
        cli = CLI_PATH
        return {
            'course_id': None,
            'snapshot': None,
            'readiness': 'no-snapshot',
            'ready': False,
            'next_steps': [shlex.join([sys.executable, str(cli), 'pull', '<COURSE_URL>', '--root', str(root)])],
        }
    pages = state.verify_snapshot(state.existing_tree, verify_page_files=False)
    if site_config and site_origin_mismatch(state.existing_tree, site_config):
        raise ArchiveIntegrityError('Site config does not match the published course tree')
    if not safe_archive_path(root, '_blackboard/state.json').exists():
        return {'course_id': state.existing_tree.get('course_id'),
                'snapshot': state.existing_tree.get('generation_id'),
                'readiness': 'state-missing', 'ready': False, 'state_missing': True,
                'next_steps': [
                    'Restore a complete initialized archive',
                    'Or capture this course into a new course directory',
                ]}
    with Store(root) as db:
        identity = db.identity()
        verdict = identity_state_issue(state.existing_tree, identity, site_config)
        if verdict == 'identity-mismatch':
            raise ArchiveIntegrityError('Archive identity does not match the published course tree')
        if verdict == 'identity-missing':
            return {'course_id': state.existing_tree.get('course_id'),
                    'site_origin': state.existing_tree.get('site_origin'),
                    'snapshot': state.existing_tree.get('generation_id'),
                    'readiness': 'identity-missing', 'ready': False,
                    'next_steps': [
                        'Restore a complete initialized archive or capture into a new course directory',
                    ]}
        if verdict == 'site-config-required':
            # This verdict is only reachable with a present identity.
            assert identity is not None
            return {'course_id': state.existing_tree.get('course_id'),
                    'site_origin': identity.get('origin'),
                    'archive_identity': identity,
                    'snapshot': state.existing_tree.get('generation_id'),
                    'readiness': 'site-config-required', 'ready': False,
                    'next_steps': ['Pass --site URL, or --site-config PATH when integration settings are needed']}
        files = db.files()
        attempts = db.attempts()
        runs = list(reversed(db.runs()))
        site = resolve_site(site_config, state.existing_tree)
        planned = providers.plan_catalog(root, state, state.existing_tree, pages, site)
        inventory = compute_coverage(root, state.existing_tree, pages, planned, db=db)
    generations_dir = safe_archive_path(root, '_blackboard/generations', root_resolved=True)
    published = state.existing_tree.get('generation_id')
    # A healthy verdict requires a present archive identity.
    assert identity is not None
    generations = sorted(
        p.name for p in generations_dir.iterdir()
        if p.is_dir() and not p.name.startswith('.') and p.name != published
    ) if generations_dir.exists() else []
    return {'course_id': state.existing_tree.get('course_id'), 'site_origin': state.existing_tree.get('site_origin') or identity.get('origin'),
            'archive_identity': identity, 'snapshot': state.existing_tree.get('generation_id'),
            'readiness': 'ready' if inventory['complete'] else 'partial', 'ready': inventory['complete'],
            'crawl': state.existing_tree.get('crawl'), 'files': {'registered': len(files), 'present': sum(f['present'] for f in files)},
            'runs': runs, 'attempts': attempts[:20], 'coverage': inventory, 'gaps': inventory['gaps'], 'excluded': inventory['excluded'],
            'other_generations': generations}


def request_get(root: Path, path: str, *, site_config: SiteConfig | None = None) -> dict[str, Any]:
    """Raw read-only GET of a site-relative JSON path through the cookie chain."""
    state = ArchiveState(root)
    if not state.existing_tree:
        raise ArchiveIntegrityError('No published course tree; pull first')
    site = resolve_site(site_config, state.existing_tree)
    if not path.startswith('/'):
        path = '/' + path
    url = site.origin.rstrip('/') + path
    # One short-lived cookie provider per call; it cleans up its own task group afterward.
    browser = BrowserSession(session='blackboard-request')
    fetcher = None
    try:
        cookies = CookieStore(browser, domains=site.cookie_origins())
        fetcher = HttpFetcher(cookie_store=cookies, auth_origin=site.origin,
                              site_config=site)
        result = fetcher.fetch_json(url, url_policy=site.matches_origin)
    finally:
        if fetcher is not None and hasattr(fetcher, 'close'):
            fetcher.close()
        browser.close()
    return {'path': path, 'data': result}


def _prepare_materialize(db: Store, item: providers.WorkItem, ctx: providers.FetchContext,
                         provider: providers.Provider, *, refresh: bool = False,
                         batch_save: bool = False) -> tuple[str, dict[str, Any] | None]:
    """Main-thread decision, reuse and revision checks; ``early_row`` is None when a download is needed.

    Which earlier success stands in for the download, and how it is confirmed
    against the remote, is the provider's knowledge.
    """
    key = item.key
    info = db.decision_info(key)
    if info and info['decision'] != 'fetch':
        return key, {'resource_id': key, 'kind': item.kind, 'url': stable_url(item.url),
                     'status': info['decision'], 'reason': info['reason']}
    key = db.resource(item.kind, item.url, item.metadata, save=not batch_save)
    reusable = None if refresh else provider.reusable_entry(db, key, ctx.snapshot)
    if reusable is None:
        return key, None
    return key, provider.check_revision(db, ctx, item, reusable, batch_save=batch_save)


def _is_primary_origin_rate_limit(exc: RateLimitedError, site: SiteConfig) -> bool:
    """Return whether *exc* originated from the primary Blackboard origin (or is unattributed)."""
    return exc.origin is None or site.matches_origin(exc.origin)


def materialize(db: Store, item: providers.WorkItem, ctx: providers.FetchContext, provider: providers.Provider,
                *, refresh: bool = False, batch_save: bool = False) -> dict[str, Any]:
    """Download one resource unless the provider's reusable earlier success still covers it."""
    key, early = _prepare_materialize(db, item, ctx, provider, refresh=refresh, batch_save=batch_save)
    if early is not None:
        return early
    rate_limited_exc: RateLimitedError | None = None
    with db.acquisition(key, ctx.snapshot) as acquisition:
        try:
            acquisition.result = item.callback(acquisition.stage)
        except RateLimitedError as caught:
            rate_limited_exc = caught
            raise
    assert acquisition.outcome is not None
    if rate_limited_exc is not None and _is_primary_origin_rate_limit(rate_limited_exc, ctx.site):
        return {**acquisition.outcome, 'rate_limited': True}
    return acquisition.outcome


def _decided_row(catalog: dict[str, dict[str, Any]], decided: dict[str, DecisionInfo], key: str) -> dict[str, Any]:
    row = catalog[key]
    return {'resource_id': key, 'kind': row['kind'], 'url': row['url'],
            'status': decided[key]['decision'], 'reason': decided[key]['reason']}


def _decided_only_result(snapshot: str, request: FetchRequest, results: list[dict[str, Any]], *,
                         recovered: list[str] | None = None, pending_ids: list[str] | None = None) -> dict[str, Any]:
    """Payload for a request answered entirely by resource decisions.

    ``pending_ids`` is set only on the settled (post-recovery) variant, so the
    offline fast path omits the field.
    """
    payload = {'snapshot': snapshot, 'dry_run': request.dry_run, 'results': results,
               'recovered': recovered if recovered is not None else [],
               'complete': not pending_ids,
               'outcome': 'blocked' if pending_ids else 'complete',
               'dynamic_discovery_pending': False}
    if pending_ids is not None:
        payload['pending_resource_ids'] = pending_ids
    return payload


def _offline_fetch_plan(root: Path, state: ArchiveState, tree: dict[str, Any], site: SiteConfig,
                        expected_identity: dict[str, str], *, db: Store | None = None,
                        pages: list[Page] | None = None,
                        request: FetchRequest | None = None) -> tuple[
    list[Page], str, list[providers.StaticResource], list[dict[str, Any]],
    dict[str, dict[str, Any]], dict[str, DecisionInfo], list[str]]:
    """Verified pages plus the pre-recovery offline inventory, read before any recovery, discovery or
    session activity so a decided-only request stays a genuinely offline skip."""
    if pages is None:
        pages = state.verify_snapshot(tree, verify_page_files=False)
    snapshot = snapshot_id(tree)
    with (contextlib.nullcontext(db) if db is not None else Store(root)) as planning_db:
        verify_state_identity(planning_db, expected_identity)
        default_resources = providers.plan_resources(root, state, tree, pages, site)
        planned = providers.plan_catalog(root, state, tree, pages, site, resources=default_resources)
        req_kinds = providers.requested_kinds(request) if request is not None else None
        extra_kinds = [kind for kind in (req_kinds or ()) if kind in providers.OPT_IN_KINDS]
        if extra_kinds:
            opt_in_resources = providers.plan_resources(root, state, tree, pages, site, kinds=extra_kinds)
            resources = default_resources + opt_in_resources
            opt_in_catalog = providers.plan_catalog(
                root, state, tree, pages, site, kinds=extra_kinds, resources=opt_in_resources)
        else:
            resources = default_resources
            opt_in_catalog = []
        catalog = resource_catalog(planning_db, planned + opt_in_catalog)
        decided = {key: info for key in catalog
                   if (info := planning_db.decision_info(key)) and info['decision'] != 'fetch'}
        pending_ids = planning_db.pending_ids()
    return pages, snapshot, resources, planned, catalog, decided, pending_ids


def _partition_selected(work: list[providers.WorkItem], selected_ids: list[str] | None, decided: dict[str, DecisionInfo],
                        decided_row: Callable[[str], dict[str, Any]],
                        answered_ids: Iterable[str] = ()) -> tuple[list[providers.WorkItem], list[dict[str, Any]]]:
    if selected_ids:
        selected = set(selected_ids)
        found = {item.key for item in work}
        # Registered decided resources stay addressable even when a later snapshot no longer lists them.
        missing_selected = selected - found - set(decided) - set(answered_ids)
        if missing_selected:
            raise UsageError('Unknown or out-of-scope resource IDs: ' + ', '.join(sorted(missing_selected)))
        work = [w for w in work if w.key in selected]
    decided_work = []
    retained = []
    for item in work:
        key = item.key
        if key in decided:
            decided_work.append(decided_row(key))
        else:
            retained.append(item)
    represented_decided = {item['resource_id'] for item in decided_work}
    if selected_ids:
        decided_work.extend(decided_row(key) for key in selected_ids
                            if key in decided and key not in represented_decided)
    return retained, decided_work


_DOWNLOAD_WORKERS = 3
_YOUTUBE_WORKERS = 3


def _download_workers_for(kind: str) -> int:
    """Return the per-kind worker cap for concurrent materialization runs."""
    if kind == 'youtube':
        return _YOUTUBE_WORKERS
    return _DOWNLOAD_WORKERS


def _materialize_concurrent_run(db: Store, ctx: providers.FetchContext,
                                run: list[providers.WorkItem],
                                *, max_workers: int | None = None) -> list[dict[str, Any]]:
    """Download a run of concurrent-capable resources while serializing Store writes.

    ``warm_transport`` runs on the main thread before the first worker, and each
    worker records into its own attempt's evidence dict, so no locking is needed.
    """
    from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

    worker_cap = max(1, _DOWNLOAD_WORKERS if max_workers is None else max_workers)

    registry = providers.REGISTRY
    slots: dict[int, dict[str, Any]] = {}
    active: dict[Future[dict[str, Any]], tuple[int, Acquisition]] = {}
    active_keys: set[str] = set()
    warmed: set[str] = set()
    stop_submitting = False
    first_exc: BaseException | None = None

    def _drain_completed(done: set[Future[dict[str, Any]]]) -> None:
        nonlocal stop_submitting, first_exc
        for fut in done:
            idx, record = active.pop(fut)
            active_keys.discard(record.key)
            exc: BaseException | None = None
            try:
                record.result = fut.result()
            except BaseException as caught:  # noqa: BLE001 - worker drain records the failure for finalize_acquisition
                exc = caught
            try:
                outcome = db.finalize_acquisition(record, exc=exc)
            except BaseException as finalize_exc:  # noqa: BLE001 - a failed finalize stops the run and is re-raised below
                if first_exc is None:
                    first_exc = finalize_exc
                stop_submitting = True
            else:
                if isinstance(exc, RateLimitedError) and _is_primary_origin_rate_limit(exc, ctx.site):
                    outcome = {**outcome, 'rate_limited': True}
                    stop_submitting = True
                slots[idx] = outcome
                if outcome.get('needs_action'):
                    stop_submitting = True

    def _drain_one() -> None:
        done, _ = wait(active.keys(), return_when=FIRST_COMPLETED)
        _drain_completed(done)

    def _drain_all() -> None:
        while active:
            _drain_one()

    pool: ThreadPoolExecutor | None = None
    try:
        for idx, item in enumerate(run):
            if stop_submitting:
                break
            key = item.key
            # Never submit two concurrent attempts for the same resource_id, and
            # keep at most worker_cap in-flight downloads.
            while active and (key in active_keys or len(active) >= worker_cap):
                _drain_one()
                if stop_submitting:
                    break
            if stop_submitting:
                break
            provider = registry[item.kind]
            key, early = _prepare_materialize(db, item, ctx, provider,
                                              refresh=ctx.request.refresh, batch_save=True)
            if early is not None:
                slots[idx] = early
                if early.get('needs_action'):
                    stop_submitting = True
                    break
                continue
            if item.kind not in warmed:
                warmed.add(item.kind)
                provider.warm_transport(ctx)
            if pool is None:
                pool = ThreadPoolExecutor(max_workers=min(worker_cap, len(run)))
            record = db.begin_acquisition(key, ctx.snapshot)
            active_keys.add(key)
            fut = pool.submit(run_in_stage, record.stage, item.callback,
                              verified_evidence=record.verified_evidence)
            active[fut] = (idx, record)
    except BaseException as exc:  # noqa: BLE001 - a submit failure must still drain the pool before re-raising
        if first_exc is None:
            first_exc = exc
        stop_submitting = True
    finally:
        _drain_all()
        if pool is not None:
            pool.shutdown(wait=True)

    if first_exc is not None:
        raise first_exc
    return [slots[i] for i in sorted(slots)]


def _materialize_work(db: Store, ctx: providers.FetchContext, work: list[providers.WorkItem],
                      prefix: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool, str]:
    """Materialize until an action item or rate limit stops the run, keeping earlier outcomes.

    A kind's ``prefetch`` runs only when execution first reaches that kind, so an
    earlier stop still precedes any Panopto request.
    """
    registry = providers.REGISTRY
    results = list(prefix)
    prefetched: set[str] = set()
    try:
        with db.batch():
            i = 0
            while i < len(work):
                if any(row.get('needs_action') or row.get('rate_limited') for row in results):
                    break
                item = work[i]
                provider = registry[item.kind]
                if provider.supports_concurrent_download:
                    j = i + 1
                    while j < len(work) and work[j].kind == item.kind:
                        j += 1
                    if j - i >= 2:
                        if item.kind not in prefetched:
                            prefetched.add(item.kind)
                            provider.prefetch(
                                db, ctx, [later for later in work[i:] if later.kind == item.kind]
                            )
                        results.extend(
                            _materialize_concurrent_run(
                                db, ctx, work[i:j], max_workers=_download_workers_for(item.kind)
                            )
                        )
                        i = j
                        continue
                if item.kind not in prefetched:
                    prefetched.add(item.kind)
                    provider.prefetch(db, ctx, [later for later in work[i:] if later.kind == item.kind])
                results.append(materialize(db, item, ctx, provider,
                                           refresh=ctx.request.refresh, batch_save=True))
                i += 1
    finally:
        db.flush()
    failed = any(r['status'] == 'failed' for r in results)
    outcome = ('needs-action' if any(r.get('needs_action') for r in results if r['status'] == 'failed')
               else 'partial' if failed else 'complete')
    return results, failed, outcome


def _dry_run_result(snapshot: str, pending_ids: list[str], discovery_skips: list[dict[str, Any]],
                    decided_work: list[dict[str, Any]], work: list[providers.WorkItem], *,
                    dynamic_discovery: bool) -> dict[str, Any]:
    results = discovery_skips + decided_work + [
        {'resource_id': item.key, 'kind': item.kind, 'url': stable_url(item.url)}
        for item in work
    ]
    return {'snapshot': snapshot, 'dry_run': True, 'results': results,
            'pending_resource_ids': pending_ids, 'complete': not pending_ids,
            'outcome': 'blocked' if pending_ids else 'complete',
            'dynamic_discovery_pending': dynamic_discovery and not discovery_skips}


def fetch(root: Path, request: FetchRequest, session: Session | None, *, site_config: SiteConfig | None = None,
          archive: ArchiveState | None = None, db: Store | None = None) -> dict[str, Any]:
    root = root.resolve()
    state = archive if archive is not None else ArchiveState(root)
    tree = state.existing_tree
    site = resolve_site(site_config, tree)
    if site_origin_mismatch(tree, site):
        raise ArchiveIntegrityError('Site origin does not match existing archive')
    expected_identity = {'origin': site.origin, 'course_id': str(tree.get('course_id') or '')}
    # Verify the published course tree before opening mutable state so missing
    # or corrupt course-tree errors keep precedence over missing-state errors.
    pages = state.verify_snapshot(tree, verify_page_files=False)
    store_ctx = (contextlib.nullcontext(db) if db is not None
                 else Store(root, create=False, writable=not request.dry_run))
    with store_ctx as store:
        # Check the mutable state identity before recovery or any provider/session work:
        # a mismatched archive must never settle pending files.
        pages, snapshot, resources, planned, catalog, decided, pending_ids = _offline_fetch_plan(
            root, state, tree, site, expected_identity, db=store, pages=pages, request=request)
        def finish(result: dict[str, Any]) -> dict[str, Any]:
            inventory = compute_coverage(root, tree, pages, planned, db=store)
            if request.dry_run and inventory['pending_file_cleanup']:
                result.update(complete=False, outcome='blocked')
            return {**result, 'coverage': inventory, 'gaps': inventory['gaps'], 'excluded': inventory['excluded']}
        selected_ids = list(dict.fromkeys(request.resources or []))
        unknown_selected = [key for key in selected_ids if key not in catalog]
        if unknown_selected:
            raise UsageError('Unknown or out-of-scope resource IDs: ' + ', '.join(unknown_selected))
        def decided_row(key: str) -> dict[str, Any]:
            return _decided_row(catalog, decided, key)
        # A decided-only request is answered before recovery or any session work;
        # with unrelated pending attempts it is deferred until after recovery.
        explicit_key = resource_id('attachments', request.url) if request.url else None
        decided_only = ([explicit_key] if explicit_key in decided else
                        selected_ids if selected_ids and all(key in decided for key in selected_ids) else [])
        if decided_only and not pending_ids and not store.cleanup_pending():
            return finish(_decided_only_result(snapshot, request, [decided_row(key) for key in decided_only]))
        owns_session = False

        def session_for() -> Session:
            """Construct cookie/HTTP transports only when a provider needs them."""
            nonlocal session, owns_session
            if session is None:
                session = Session(resolve_course(tree['course_id'], site),
                                  BrowserOptions(browser_session=request.browser_session), site_config=site)
                owns_session = True
            return session

        ctx = providers.FetchContext(root=root, tree=tree, site=site, request=request,
                                     snapshot=snapshot, pages=pages, session_factory=session_for)
        registry = providers.REGISTRY
        recovered = []
        if not request.dry_run:
            recovered = store.recover()
        # ``recover`` settles every pending resource before any provider work.
            pending_ids = []
        if decided_only:
            return finish(_decided_only_result(snapshot, request, [decided_row(key) for key in decided_only],
                                              recovered=recovered, pending_ids=pending_ids))
        try:
            kinds = providers.requested_kinds(request)
            planned_resources = [item for item in resources if item['kind'] in kinds]
            static_resources = [item for item in planned_resources if registry[item['kind']].configured(ctx)]
            work: list[providers.WorkItem] = []
            evidenced_kinds = {providers.resource_kind(item['resource_id']) for item in planned}
            discovery_skips = [provider.unconfigured_notice(ctx) for kind, provider in registry.items()
                               if kind in kinds and not provider.configured(ctx)
                               and (kind in (request.kinds or ()) or kind in evidenced_kinds)]
            for row in discovery_skips:
                if row['resource_id'] in decided:
                    row.update(status=decided[row['resource_id']]['decision'], reason=decided[row['resource_id']]['reason'])
            discovery_failures = []
            if request.url:
                work.extend(providers.explicit_attachment_work(request, session_for, site))
            else:
                for kind, provider in registry.items():
                    if kind in kinds and provider.configured(ctx) and provider.has_dynamic_discovery:
                        recordings, discovery = provider.expand(
                            ctx, [item for item in static_resources if item['kind'] == kind],
                            catalog=catalog, decisions=decided, db=store,
                        )
                        static_resources = [item for item in static_resources if item['kind'] != kind] + recordings
                        discovery_failures.extend(row for row in discovery if row['status'] == 'failed')
                        discovery_skips.extend(row for row in discovery if row['status'] != 'failed')
            if any(row.get('needs_action') for row in discovery_failures):
                # Discovery may not have enumerated selected dynamic resources yet.
                work, decided_work = [], []
            else:
                if not request.url:
                    work.extend(registry[item['kind']].work_item(ctx, item) for item in static_resources)
                answered_ids = [row['resource_id'] for row in discovery_skips + discovery_failures]
                work, decided_work = _partition_selected(work, selected_ids, decided, decided_row, answered_ids)
            if request.dry_run:
                dynamic_discovery = any(kind in kinds and provider.has_dynamic_discovery
                                        for kind, provider in registry.items())
                result = _dry_run_result(snapshot, pending_ids, discovery_skips, decided_work, work,
                                         dynamic_discovery=dynamic_discovery)
                return finish(result)
            run = store.run('fetch', {'snapshot': snapshot}, status='running')
            results, failed, outcome = _materialize_work(store, ctx, work,
                                                         discovery_skips + decided_work + discovery_failures)
            result = {'snapshot': snapshot, 'results': results, 'recovered': recovered,
                      'complete': not failed, 'outcome': outcome}
            store.run('fetch', result, run_id=run, status='failed' if failed else 'complete')
            return finish(result)
        finally:
            try:
                ctx.close()
            finally:
                if owns_session and session is not None:
                    session.close()


def validate(root: Path, *, site_config: SiteConfig | None = None, deep: bool = False) -> dict[str, Any]:
    state = ArchiveState(root)
    issues = []
    tree = state.existing_tree
    if not tree or not isinstance(tree.get('nodes'), list):
        raise ArchiveIntegrityError('Published course tree is missing or invalid')
    cloud_only_pages = 0
    if deep:
        pages = state.verify_snapshot(tree, verify_page_files=True)
    else:
        _, entries = state.validate_tree_structure(tree)
        any_dataless_page = False
        for _content_id, page_dir, _node in entries:
            page_artifacts = (page_dir / 'source.json', page_dir / 'links.json', page_dir / 'page.md')
            if any(is_dataless(p) for p in page_artifacts):
                any_dataless_page = True
                cloud_only_pages += 1
        if any_dataless_page:
            pages = state.verify_snapshot(tree, verify_page_files=False)
            for _content_id, page_dir, _node in entries:
                for name in ('source.json', 'links.json', 'page.md'):
                    artifact = page_dir / name
                    if not artifact.is_file():
                        issues.append(f'Missing page artifact: {artifact.relative_to(state.root)}')
        else:
            pages = state.verify_snapshot(tree, verify_page_files=True)
    cloud_only_files = 0
    with Store(root) as db:
        identity = db.identity()
        verdict = identity_state_issue(state.existing_tree, identity, site_config)
        if verdict == 'identity-mismatch':
            issues.append('Archive identity does not match the published course tree')
        elif verdict == 'identity-missing':
            issues.append('Archive identity is missing; restore a complete archive or capture into a new directory')
        elif verdict == 'site-config-required':
            issues.append('Archive site is missing; pass --site URL or --site-config PATH')
        files = db.files()
        for f in files:
            if not f['present']:
                issues.append('Missing registered file: ' + f['path'])
                continue
            path = Path(f['absolute_path'])
            if not deep:
                try:
                    actual_size = dataless_size(path)
                except OSError as exc:
                    issues.append(f['path'] + ': ' + str(exc))
                    continue
                if actual_size is not None:
                    if actual_size != f['size']:
                        issues.append(f"{f['path']}: Cloud placeholder size mismatch (expected {f['size']}, got {actual_size})")
                    else:
                        cloud_only_files += 1
                    continue
            try:
                validate_file_signature(path)
            except (RuntimeError, ValueError, OSError) as exc:
                issues.append(f['path'] + ': ' + str(exc))
        pending_ids = db.pending_ids()
        prepared_attempts = db.prepared_attempt_count()
        try:
            site = resolve_site(site_config, state.existing_tree)
        except UsageError:
            if verdict != 'site-config-required':
                issues.append('Archive site is missing; pass --site URL or --site-config PATH')
            planned = []
        else:
            planned = providers.plan_catalog(root, state, state.existing_tree, pages, site)
        inventory = compute_coverage(root, state.existing_tree, pages, planned, db=db)
    if site_config and site_origin_mismatch(state.existing_tree, site_config):
        issues.append('Site config does not match the published course tree')
    pending = len(pending_ids) + inventory['pending_file_cleanup']
    coverage_ok = inventory['complete']
    return {'snapshot': state.existing_tree.get('generation_id'), 'site_origin': state.existing_tree.get('site_origin') or (identity or {}).get('origin'),
            'archive_identity': identity, 'nodes': len(pages), 'files': len(files),
            'cloud_only_pages': cloud_only_pages, 'cloud_only_files': cloud_only_files,
            'metadata_ok': True, 'coverage': inventory, 'gaps': inventory['gaps'], 'excluded': inventory['excluded'],
            'pending_attempts': pending, 'prepared_attempts': prepared_attempts,
            'issues': issues, 'ok': not issues and not pending and coverage_ok}
