"""Capture/publish and materialize are separate, idempotent operations."""
from __future__ import annotations
import contextlib
import os
import shlex
import sys
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

from .archive_io import ArchiveIntegrityError, is_dataless, safe_archive_path
from .archive_repository import ArchiveState, MetadataWriter
from .crawl_policy import evaluate_crawl_completeness
from . import providers
from .redaction import redact_urls_for_error
from .resource_store import (
    Acquisition,
    Store,
    asset_id,
    clean,
    run_in_stage,
    stable_url,
    validate_file_signature,
    _acquisition_errors,
    _needs_action,
)
from .sync_models import Attachment
from .site_config import SiteConfig, from_origin, site_config_from_dict
from .cli_requests import CLI_PATH, FetchRequest, BrowserOptions, UsageError

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    'BrowserSession': ('.browser_backend', 'BrowserSession'),
    'CookieStore': ('.cookie_store', 'CookieStore'),
    'RestCrawler': ('.rest_crawler', 'RestCrawler'),
    'HttpFetcher': ('.safe_fetch', 'HttpFetcher'),
    'cdn_path_key': ('.safe_fetch', 'cdn_path_key'),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRS.get(name)
    if target is not None:
        import importlib
        mod = importlib.import_module(target[0], __package__)
        val = getattr(mod, target[1])
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _lazy(name: str) -> Any:
    val = globals().get(name)
    if val is not None:
        return val
    return __getattr__(name)


def resolve_site(explicit: SiteConfig | None, tree: dict | None, *, course=None) -> SiteConfig:
    """Use the explicit site, published archive, or caller's course URL."""
    if explicit is not None:
        return explicit
    if tree:
        stored = tree.get('site_config')
        if isinstance(stored, dict):
            try:
                return site_config_from_dict(stored)
            except ValueError as exc:
                raise ArchiveIntegrityError('Published site configuration is invalid') from exc
        origin = str(tree.get('site_origin') or '').strip()
        if origin:
            return from_origin(origin)
    if course:
        from urllib.parse import urlsplit
        try:
            url = urlsplit(str(course))
            if url.scheme and url.netloc:
                return from_origin(f'{url.scheme}://{url.netloc}')
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
    raise UsageError('Specify --site URL or a full course URL for a new archive')


def resolve_course(value, site_config: SiteConfig):
    from .ultra_content import parse_course_id
    from .url_policy import require_blackboard_id
    try:
        if str(value).startswith('_'):
            return require_blackboard_id(value)
        return parse_course_id(value, None, site_config=site_config)
    except (RuntimeError, ValueError) as exc:
        raise UsageError(str(exc)) from exc


KINDS = ('attachments', 'reading-list', 'panopto', 'youtube', 'external-docs')


def _site_origin_mismatch(tree, site) -> bool:
    """True when a published tree's origin disagrees with the effective site."""
    origin = str(tree.get('site_origin') or '')
    return bool(origin) and origin != site.origin


def _verify_state_identity(db: Store, expected: dict[str, str]) -> None:
    """Fail closed unless the state file is bound to exactly this site/course."""
    if db.identity() != expected:
        raise ArchiveIntegrityError('Archive identity is missing or does not match the requested site/course; restore a complete archive or capture into a new directory')


class Session:
    def __init__(self, course_id, options: BrowserOptions, *, site_config: SiteConfig):
        self.site = site_config
        origin_token = self.site.origin.split('://', 1)[1].replace('.', '_').replace(':', '_')
        default_session = f"blackboard-{origin_token}-{course_id.strip('_')}"
        self.browser = _lazy('BrowserSession')(session=options.browser_session or default_session,
                                               backend=options.browser_backend)
        # Same-browser invariant by construction: the store reads cookies
        # through the very session object that navigates, so there is no
        # backend parameter to keep in sync.
        self.cookies = _lazy('CookieStore')(self.browser, domains=self.site.cookie_origins())
        self.fetcher = _lazy('HttpFetcher')(cookie_store=self.cookies, auth_origin=self.site.origin,
                                            site_config=self.site)

    def transport(self):
        """Return business transports without navigating or checking login."""
        return self.browser, self.fetcher

    def refresh_credentials(self):
        """Re-read browser cookies after an in-browser hop minted new ones."""
        self.cookies.refresh()

    def close(self):
        try:
            if hasattr(self.fetcher, 'close'):
                self.fetcher.close()
        finally:
            self.browser.close()


def ensure_writable(root):
    if not root.is_dir():
        raise ValueError('Course root must already exist')
    if (root / '_blackboard/course-tree.json').exists() and not (root / '_blackboard/state.json').exists():
        raise ArchiveIntegrityError(
            'Archive state is missing; restore a complete initialized archive or capture into a new course directory'
        )


def capture(root, course, session, *, dry_run=False, site_config: SiteConfig | None = None,
            pages=None, source_status=None) -> dict[str, Any]:
    state = ArchiveState(root)
    site = resolve_site(site_config, state.existing_tree, course=course)
    course_id = resolve_course(course, site)
    if state.existing_tree and state.existing_tree.get('course_id') != course_id:
        raise ArchiveIntegrityError('Course ID does not match existing archive')
    if state.existing_tree and _site_origin_mismatch(state.existing_tree, site):
        raise ArchiveIntegrityError('Site origin does not match existing archive')
    if state.existing_tree:
        state.validate_tree_structure(state.existing_tree)
    if pages is None:
        _, fetcher = session.transport()
        crawler = _lazy('RestCrawler')(fetcher, course_id, site_config=site)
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
        writer = MetadataWriter(state, course_id, run_id=generation, site_config=site)
        writer.write_page_artifacts(pages, gate, defer_publish=True)
        # Verify a generation before selecting it, regardless of optional integrations.
        verify_snapshot(state, writer.last_tree_payload, verify_page_files=False)
        if gate['safe_to_replace']:
            writer.publish_generation(generation)
        result = {'snapshot': generation, 'published': gate['safe_to_replace'], 'crawl': gate,
                  'outcome': 'complete' if gate['safe_to_replace'] else 'blocked',
                  'next': 'fetch' if gate['safe_to_replace'] else 'capture again after resolving crawl errors'}
        db.run('capture', result, run_id=generation, status='complete' if gate['safe_to_replace'] else 'blocked')
        return result


def verify_snapshot(state, tree, *, verify_page_files: bool = True):
    if not tree or not isinstance(tree.get('nodes'), list):
        raise ArchiveIntegrityError('Published course tree is missing or invalid')
    from .archive_checks import verify_node_links
    pages = state.load_tree_pages(tree, verify_page_files=verify_page_files)
    for node, page in zip(tree['nodes'], pages):
        verify_node_links(node, {'attachments': [a.to_dict() for a in page.attachments]})
        page_files_read = verify_page_files or not isinstance(node.get('links'), dict)
        if page_files_read and node.get('page_text_sha256') and node['page_text_sha256'] != page.text_hash:
            raise ArchiveIntegrityError('Tree/source text hash disagreement')
        if page_files_read and node.get('description_text_sha256'):
            from .content_rules import normalize_block, sha256_text
            if node['description_text_sha256'] != sha256_text(normalize_block(page.description_text)):
                raise ArchiveIntegrityError('Tree/source description hash disagreement')
        if 'due_at' in node and node.get('due_at') != page.due_at:
            raise ArchiveIntegrityError('Tree/source due-date disagreement')
        if node.get('parent_id') != page.parent_id:
            raise ArchiveIntegrityError('Tree/source parent disagreement')
    return pages


def read_files(root, key=None):
    with Store(root) as db:
        return db.files(key=key)


def _resource_catalog(db, planned):
    """Return known planned and registered resource identities, read-only."""
    catalog = {item['asset_id']: dict(item) for item in planned}
    for key, row in db.registered_resources().items():
        catalog.setdefault(key, row)
    return catalog


def _coverage(root, tree, pages, planned, *, db: Store | None = None):
    source_by_id: dict[str, dict[str, str]] = {}
    sources_by_url: dict[str, list[dict[str, str]]] = {}
    for page, node in zip(pages, tree['nodes']):
        src = {'id': page.content_id, 'title': page.title,
               'path': str(Path(node['page_dir']) / 'page.md')}
        source_by_id[page.content_id] = src
        seen_urls: set[str] = set()
        for u in ([a.href for a in page.attachments] +
                  [link.get('href', '') for link in page.external_links]):
            su = stable_url(u)
            if su and su not in seen_urls:
                seen_urls.add(su)
                sources_by_url.setdefault(su, []).append(src)

    def _compute(store: Store) -> dict[str, Any]:
        catalog = _resource_catalog(store, planned)
        # Dynamic recordings/discovery are not enumerated by the static tree.
        expected = list(dict.fromkeys([item['asset_id'] for item in planned] +
                    [key for key, row in catalog.items() if row['kind'] in ('panopto', 'panopto-discovery')]))
        verified_dirs: set[str] = set()
        available = {key for key in catalog if store.reusable(key, _verified_dirs=verified_dirs)}
        gaps, excluded = [], []
        for key in expected:
            row = catalog[key]
            info = store.decision_info(key) or {'decision': 'fetch', 'reason': ''}
            source_ids = row.get('metadata', {}).get('source_ids') or ()
            if source_ids:
                by_url = sources_by_url.get(row['url'], [])
                seen_ids: set[str] = set()
                sources = []
                for cid in source_ids:
                    if cid in source_by_id and cid not in seen_ids:
                        seen_ids.add(cid)
                        sources.append(source_by_id[cid])
                for src in by_url:
                    if src['id'] not in seen_ids:
                        seen_ids.add(src['id'])
                        sources.append(src)
            else:
                sources = list(sources_by_url.get(row['url'], ()))
            detail = {'asset_id': key, 'kind': row['kind'], 'url': row['url'],
                      'decision': info['decision'], 'reason': info['reason'],
                      'source_pages': sources, 'present': key in available}
            if info['decision'] == 'exclude':
                excluded.append(detail)
            elif key not in available:
                failure = store.failure(key)
                detail['last_error'] = ({'error_code': failure.get('error_code', 'download.failed'),
                                         'message': failure['error']} if failure else None)
                gaps.append(detail)
        # Retained historical exclusions remain visible even after source withdrawal.
        for key in catalog.keys() - set(expected):
            info = store.decision_info(key)
            if info and info['decision'] == 'exclude':
                excluded.append({'asset_id': key, **info, 'present': key in available,
                                 'url': catalog[key]['url'], 'source_pages': []})
        pending = store.pending_ids()
        cleanup = store.cleanup_pending()
        return {'complete': not gaps and not pending and not cleanup,
                'expected_resources': len(expected),
                'locally_available': sum(key in available for key in expected),
                'gaps': gaps, 'excluded': excluded, 'pending_resource_ids': pending,
                'pending_file_cleanup': len(cleanup)}

    if db is not None:
        return _compute(db)
    with Store(root) as store:
        return _compute(store)


def _identity_state_issue(existing_tree, identity, site_config):
    """Classify archive-identity readiness shared by status and validate.

    Returns 'identity-mismatch', 'identity-missing', 'site-config-required',
    or None (healthy). status maps the verdict to readiness ladders or a hard
    ArchiveIntegrityError; validate records it as an issue string.
    """
    if not identity:
        return 'identity-missing'
    expected_course_id = str(existing_tree.get('course_id') or '')
    tree_origin = str(existing_tree.get('site_origin') or '')
    if identity.get('course_id') != expected_course_id or (
        tree_origin and identity.get('origin') != tree_origin
    ):
        return 'identity-mismatch'
    if not site_config and not existing_tree.get('site_config') and not tree_origin:
        return 'site-config-required'
    return None


def status(root, *, site_config: SiteConfig | None = None):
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
            'next_steps': [shlex.join([sys.executable, str(cli), 'capture', '<COURSE_URL>', '--root', str(root)])],
        }
    pages = verify_snapshot(state, state.existing_tree, verify_page_files=False)
    if site_config and _site_origin_mismatch(state.existing_tree, site_config):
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
        verdict = _identity_state_issue(state.existing_tree, identity, site_config)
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
        inventory = _coverage(root, state.existing_tree, pages, planned, db=db)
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


def request_get(root, path: str, *, site_config: SiteConfig | None = None):
    """Raw read-only GET of a site-relative JSON path through the cookie chain."""
    state = ArchiveState(root)
    if not state.existing_tree:
        raise ArchiveIntegrityError('No published course tree; capture first')
    site = resolve_site(site_config, state.existing_tree)
    if not str(path).startswith('/'):
        path = '/' + str(path)
    url = site.origin.rstrip('/') + path
    # One short-lived resolved session per call: cookies come from the same
    # chain BrowserSession resolves (pinned/env-aware, never re-implemented
    # here). This command cleans up its own task group afterward; cookies
    # remain in the browser profile.
    browser = _lazy('BrowserSession')(session='blackboard-request')
    fetcher = None
    try:
        cookies = _lazy('CookieStore')(browser, domains=site.cookie_origins())
        fetcher = _lazy('HttpFetcher')(cookie_store=cookies, auth_origin=site.origin,
                                       site_config=site)
        result = fetcher.fetch_json(url, url_policy=site.matches_origin)
    finally:
        if fetcher is not None and hasattr(fetcher, 'close'):
            fetcher.close()
        browser.close()
    return {'path': path, 'data': result}


_CROSS_SNAPSHOT_KINDS = frozenset(('attachments', 'external-docs', 'youtube'))


def _reusable(db, key, kind, snapshot):
    """The earlier success that stands in for a download, by resource kind.

    Attachments, public documents and captured transcripts outlive a snapshot.
    A transcript recorded as ``no-captions`` is read again per snapshot, because
    captions can be generated after upload. Reading lists and Panopto change
    within a term, so they stay bound to the snapshot that enumerated them.
    """
    if kind not in _CROSS_SNAPSHOT_KINDS:
        return db.reusable(key, snapshot)
    reusable = db.reusable(key)
    if kind == 'youtube' and reusable and reusable['previous_status'] != 'complete':
        reusable = db.reusable(key, snapshot)
    return reusable


def _local_size(db, key, paths):
    """Registered size of the one local file an attachment published, or None."""
    if len(paths) != 1:
        return None
    sizes = [row['size'] for row in db.files(key=key) if row['path'] == paths[0]]
    return sizes[0] if len(sizes) == 1 else None


def _revision_changed(prior, head, local_size):
    """True when the probe shows another CDN path, or another length on the same path.

    ``local_size`` is None when the probed length cannot be compared with the
    local file: an HTML wrapper's page length, or several registered files.
    """
    remote = _lazy('cdn_path_key')(head.get('effective_url') or '')
    if prior.get('cdn_path') != remote:
        return True
    length = head.get('content_length')
    return local_size is not None and isinstance(length, int) and length != local_size


def _prepare_materialize(db, kind, url, metadata, snapshot, callback, *, refresh=False, probe=None, batch_save=False):
    """Run main-thread decision, reuse, and revision-probe checks before downloading.

    Returns ``(asset_key, early_row)`` where ``early_row`` is ``None`` when the
    resource must be downloaded.
    """
    key = asset_id(kind, url)
    info = db.decision_info(key)
    if info and info['decision'] != 'fetch':
        return key, {'asset_id': key, 'kind': kind, 'url': stable_url(url),
                     'status': info['decision'], 'reason': info['reason']}
    key = db.asset(kind, url, metadata, save=not batch_save)
    reusable = None if refresh else _reusable(db, key, kind, snapshot)
    if reusable and kind == 'attachments' and probe is not None:
        prior = db.revision(key)
        if prior.get('checked_snapshot') != snapshot:
            from .browser_backend import SessionRequired
            try:
                head = probe()
            except SessionRequired as exc:
                # Signing in is the user's action; record it so the run asks for it.
                db.finish(db.start(key, snapshot), 'failed', {'error': str(exc)})
                return key, {**reusable, 'status': 'failed', 'error': redact_urls_for_error(str(exc)), 'needs_action': _needs_action(exc)}
            except _acquisition_errors() as exc:
                # An unreachable remote says nothing about the revision: keep the
                # local copy, leave its state alone, and probe again next run.
                return key, {**reusable, 'revision_check_skipped': True, 'reason': redact_urls_for_error(str(exc))}
            if head is None:
                return key, {**reusable, 'revision_check_skipped': True, 'reason': 'Remote revision check failed'}
            # A wrapper page is probed by length but publishes the document it links to.
            local_size = None if getattr(callback, 'html_wrapper', False) else _local_size(db, key, reusable['files'])
            if _revision_changed(prior, head, local_size):
                reusable = None
            else:
                db.asset(kind, url, {'checked_snapshot': snapshot}, save=not batch_save)
    if reusable:
        return key, reusable
    return key, None


def materialize(db, kind, url, metadata, snapshot, root, callback, *, refresh=False, probe=None, batch_save=False):
    """Download one resource unless an earlier success still covers it.

    An attachment found reusable is confirmed against the remote first: a
    changed CDN path or length downloads again, an unreachable remote keeps the
    local copy, and a missing sign-in is recorded as the run's action item.
    """
    key, early = _prepare_materialize(db, kind, url, metadata, snapshot, callback,
                                      refresh=refresh, probe=probe, batch_save=batch_save)
    if early is not None:
        return early
    with db.acquisition(key, snapshot) as acquisition:
        acquisition.result = callback(acquisition.stage)
    return acquisition.outcome


def _decided_row(catalog, decided, key):
    row = catalog[key]
    return {'asset_id': key, 'kind': row['kind'], 'url': row['url'],
            'status': decided[key]['decision'], 'reason': decided[key]['reason']}


def _decided_only_result(snapshot, request, results, *, recovered=None, pending_ids=None):
    """Fetch payload for an answered-entirely-by-resource-decisions request.

    ``pending_ids is not None`` marks the settled variant returned after
    recovery; the offline fast path (before recovery) omits the field.
    """
    payload = {'snapshot': snapshot, 'dry_run': bool(request.dry_run), 'results': results,
               'recovered': recovered if recovered is not None else [],
               'complete': not pending_ids,
               'outcome': 'blocked' if pending_ids else 'complete',
               'dynamic_discovery_pending': False}
    if pending_ids is not None:
        payload['pending_resource_ids'] = pending_ids
    return payload


def _offline_fetch_plan(root, state, tree, site, expected_identity, *, db: Store | None = None, pages=None):
    """Verified pages plus the pre-recovery offline inventory.

    Read before any recovery, discovery or session activity: this is what
    makes a decided-only request a genuinely offline skip.
    """
    if pages is None:
        pages = verify_snapshot(state, tree, verify_page_files=False)
    snapshot = tree.get('generation_id') or 'legacy'
    with (contextlib.nullcontext(db) if db is not None else Store(root)) as planning_db:
        _verify_state_identity(planning_db, expected_identity)
        resources = providers.plan_resources(root, state, tree, pages, site)
        planned = providers.plan_catalog(root, state, tree, pages, site, resources=resources)
        catalog = _resource_catalog(planning_db, planned)
        decided = {key: info for key in catalog
                   if (info := planning_db.decision_info(key)) and info['decision'] != 'fetch'}
        pending_ids = planning_db.pending_ids()
    return pages, snapshot, resources, planned, catalog, decided, pending_ids


def _explicit_attachment_work(request, session_factory, site):
    """The one-off ``--url``/``--out`` override; deliberately not a provider."""
    assert request.out is not None  # enforced by the CLI boundary
    destination = request.out
    attachment = Attachment(destination.name, request.url, original_filename=destination.name)
    return [('attachments', request.url, {'destination': str(destination)},
             providers.AttachmentFetcher(session_factory, attachment, destination, site))]


def _partition_selected(work, selected_ids, decided, decided_row, answered_ids=()):
    """Restrict work to an explicit selection and split off decided rows."""
    if selected_ids:
        selected = set(selected_ids)
        found = {asset_id(kind, url) for kind, url, _, _ in work}
        # Registered decided resources remain addressable even when a later
        # snapshot no longer lists them.  They are reported as decided below.
        missing_selected = selected - found - set(decided) - set(answered_ids)
        if missing_selected:
            raise UsageError('Unknown or out-of-scope asset IDs: ' + ', '.join(sorted(missing_selected)))
        work = [w for w in work if asset_id(w[0], w[1]) in selected]
    decided_work = []
    retained = []
    for item in work:
        key = asset_id(item[0], item[1])
        if key in decided:
            decided_work.append(decided_row(key))
        else:
            retained.append(item)
    represented_decided = {item['asset_id'] for item in decided_work}
    if selected_ids:
        decided_work.extend(decided_row(key) for key in selected_ids
                            if key in decided and key not in represented_decided)
    return retained, decided_work


_PROBE_WORKERS = 6
_PANOPTO_WORKERS = 4
_DOWNLOAD_WORKERS = 6
_CONCURRENT_DOWNLOAD_KINDS = frozenset(('attachments', 'external-docs'))


def _prefetch_probes(db, ctx, work, registry):
    """Run independent attachment revision probes concurrently over Keep-Alive connections."""
    if db is None or ctx is None or ctx.request.refresh:
        return {}
    pending_probes: list[tuple[str, Callable[[], Any]]] = []
    verified_dirs: set[str] = set()
    for k, u, _m, _cb in work:
        if k != 'attachments':
            continue
        key = asset_id(k, u)
        info = db.decision_info(key)
        if info and info['decision'] != 'fetch':
            continue
        if not db.reusable(key, None, _verified_dirs=verified_dirs):
            continue
        if db.revision(key).get('checked_snapshot') == ctx.snapshot:
            continue
        probe_fn = registry[k].probe(ctx, u)
        if probe_fn is not None:
            pending_probes.append((key, probe_fn))
    if len(pending_probes) < 2:
        return {}
    # Initialise the session (and browser cookie read) once on the main thread
    # before fanning out pure HTTP probes across worker threads.
    session = ctx.session_factory()
    cookies = getattr(session, 'cookies', None)
    if cookies is not None and callable(getattr(cookies, 'cookie_header', None)):
        try:
            cookies.cookie_header()
        except _acquisition_errors():
            return {}
    from concurrent.futures import ThreadPoolExecutor

    def _run_probe(item: tuple[str, Callable[[], Any]]) -> tuple[str, str, Any]:
        key, fn = item
        try:
            return key, 'ok', fn()
        except _acquisition_errors() as exc:
            return key, 'err', exc

    prefetched: dict[str, tuple[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(pending_probes))) as pool:
        for key, status_tag, payload in pool.map(_run_probe, pending_probes):
            prefetched[key] = (status_tag, payload)
    return prefetched


def _prefetch_panopto(db, ctx, work):
    """Prefetch Panopto delivery payloads concurrently over Keep-Alive connections."""
    if db is None or ctx is None:
        return
    from . import panopto_transcripts as pan
    from .browser_backend import SessionRequired

    pending: list[tuple[str, pan.PanoptoLink]] = []
    verified_dirs: set[str] = set()
    for k, u, _m, cb in work:
        if k != 'panopto':
            continue
        key = asset_id(k, u)
        info = db.decision_info(key)
        if info and info['decision'] != 'fetch':
            continue
        if not ctx.request.refresh and db.reusable(key, ctx.snapshot, _verified_dirs=verified_dirs):
            continue
        link = getattr(cb, '_panopto_link', None)
        if link is not None:
            pending.append((key, link))
    if len(pending) < 2:
        return

    first_key, first_link = pending[0]
    try:
        first_data = providers.PANOPTO.fetch_with_bootstrap(ctx, first_link)
    except SessionRequired as exc:
        ctx.panopto_prefetched[first_key] = ('err', exc)
        return
    except _acquisition_errors() as exc:
        ctx.panopto_prefetched[first_key] = ('err', exc)
    else:
        ctx.panopto_prefetched[first_key] = ('ok', first_data)

    remaining = pending[1:]
    if not remaining:
        return
    _, fetcher = ctx.session_factory().transport()
    from concurrent.futures import ThreadPoolExecutor

    def _fetch_one(item: tuple[str, pan.PanoptoLink]) -> tuple[str, str, Any]:
        key, link = item
        try:
            return key, 'ok', pan.fetch_delivery_info(fetcher, link, site_config=ctx.site)
        except pan.PanoptoAuthError as exc:
            return key, 'err', SessionRequired(f'Panopto session expired: {exc}')
        except _acquisition_errors() as exc:
            return key, 'err', exc

    with ThreadPoolExecutor(max_workers=min(_PANOPTO_WORKERS, len(remaining))) as pool:
        for key, status_tag, payload in pool.map(_fetch_one, remaining):
            ctx.panopto_prefetched[key] = (status_tag, payload)


def _probe_for_item(registry, prefetched, ctx, kind, url):
    key = asset_id(kind, url)
    if key in prefetched:
        tag, payload = prefetched[key]

        def probe_fn(_tag=tag, _payload=payload):
            if _tag == 'err':
                raise _payload
            return _payload

        return probe_fn
    return registry[kind].probe(ctx, url)


def _warm_download_transport(ctx, kind: str, warmed: set[str]) -> None:
    """Initialize shared HTTP/cookie transports once on the main thread."""
    if ctx is None or kind in warmed:
        return
    warmed.add(kind)
    if kind == 'attachments':
        session_factory = getattr(ctx, 'session_factory', None)
        if callable(session_factory):
            try:
                session = session_factory()
                cookies = getattr(session, 'cookies', None)
                if cookies is not None and callable(getattr(cookies, 'cookie_header', None)):
                    cookies.cookie_header()
            except _acquisition_errors():
                pass
    elif kind == 'external-docs':
        get_fetcher = getattr(ctx, 'get_external_fetcher', None)
        if callable(get_fetcher):
            get_fetcher()


def _materialize_concurrent_run(db: Store, ctx, run, registry, prefetched) -> list[dict[str, Any]]:
    """Download a run of HTTP-only resources concurrently while serializing Store writes."""
    from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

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
            except BaseException as caught:
                exc = caught
            try:
                outcome = db.finalize_acquisition(record, exc=exc)
            except BaseException as finalize_exc:
                if first_exc is None:
                    first_exc = finalize_exc
                stop_submitting = True
            else:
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
        for idx, (k, u, m, callback) in enumerate(run):
            if stop_submitting:
                break
            key = asset_id(k, u)
            # Never submit two concurrent attempts for the same asset_id, and
            # keep at most _DOWNLOAD_WORKERS in-flight downloads.
            while active and (key in active_keys or len(active) >= _DOWNLOAD_WORKERS):
                _drain_one()
                if stop_submitting:
                    break
            if stop_submitting:
                break
            probe_fn = _probe_for_item(registry, prefetched, ctx, k, u)
            key, early = _prepare_materialize(db, k, u, m, ctx.snapshot, callback,
                                              refresh=ctx.request.refresh,
                                              probe=probe_fn, batch_save=True)
            if early is not None:
                slots[idx] = early
                if early.get('needs_action'):
                    stop_submitting = True
                    break
                continue
            _warm_download_transport(ctx, k, warmed)
            if pool is None:
                pool = ThreadPoolExecutor(max_workers=min(_DOWNLOAD_WORKERS, len(run)))
            record = db.begin_acquisition(key, ctx.snapshot)
            active_keys.add(key)
            fut = pool.submit(run_in_stage, record.stage, callback)
            active[fut] = (idx, record)
    except BaseException as exc:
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


def _materialize_work(db, ctx, work, prefix):
    """Materialize until authentication fails; keep earlier resource outcomes."""
    registry = providers.REGISTRY
    prefetched = _prefetch_probes(db, ctx, work, registry)
    panopto_prefetched = False
    results = list(prefix)
    batch_ctx = db.batch() if db is not None else nullcontext()
    try:
        with batch_ctx:
            i = 0
            while i < len(work):
                if any(row.get('needs_action') for row in results):
                    break
                k, u, m, callback = work[i]
                if db is not None and k in _CONCURRENT_DOWNLOAD_KINDS:
                    j = i + 1
                    while j < len(work) and work[j][0] in _CONCURRENT_DOWNLOAD_KINDS:
                        j += 1
                    if j - i >= 2:
                        results.extend(_materialize_concurrent_run(db, ctx, work[i:j], registry, prefetched))
                        i = j
                        continue
                if k == 'panopto' and not panopto_prefetched:
                    panopto_prefetched = True
                    _prefetch_panopto(db, ctx, work)
                probe_fn = _probe_for_item(registry, prefetched, ctx, k, u)
                if db is not None:
                    row = materialize(db, k, u, m, ctx.snapshot, ctx.root, callback,
                                      refresh=ctx.request.refresh,
                                      probe=probe_fn, batch_save=True)
                else:
                    row = materialize(db, k, u, m, ctx.snapshot, ctx.root, callback,
                                      refresh=ctx.request.refresh,
                                      probe=probe_fn)
                results.append(row)
                i += 1
    finally:
        if db is not None:
            db.flush()
    failed = any(r['status'] == 'failed' for r in results)
    outcome = ('needs-action' if any(r.get('needs_action') for r in results if r['status'] == 'failed')
               else 'partial' if failed else 'complete')
    return results, failed, outcome


def _dry_run_result(snapshot, pending_ids, kinds, discovery_skips, decided_work, work):
    results = discovery_skips + decided_work + [
        {'asset_id': asset_id(k, u), 'kind': k, 'url': stable_url(u)}
        for k, u, _, _ in work
    ]
    return {'snapshot': snapshot, 'dry_run': True, 'results': results,
            'pending_resource_ids': pending_ids, 'complete': not pending_ids,
            'outcome': 'blocked' if pending_ids else 'complete',
            'dynamic_discovery_pending': providers.PANOPTO.kind in kinds and not discovery_skips}


def fetch(root, request: FetchRequest, session, *, site_config: SiteConfig | None = None,
          archive: ArchiveState | None = None, db: Store | None = None):
    root = root.resolve()
    state = archive if archive is not None else ArchiveState(root)
    tree = state.existing_tree
    site = resolve_site(site_config, tree)
    if _site_origin_mismatch(tree, site):
        raise ArchiveIntegrityError('Site origin does not match existing archive')
    expected_identity = {'origin': site.origin, 'course_id': str(tree.get('course_id') or '')}
    # Verify the published course tree before opening mutable state so missing
    # or corrupt course-tree errors keep precedence over missing-state errors.
    pages = verify_snapshot(state, tree, verify_page_files=False)
    store_ctx = (contextlib.nullcontext(db) if db is not None
                 else Store(root, create=False, writable=not request.dry_run))
    with store_ctx as store:
        # Check the mutable state identity before recovery or any provider/session
        # work. A mismatched archive must never be allowed to settle pending files.
        pages, snapshot, resources, planned, catalog, decided, pending_ids = _offline_fetch_plan(
            root, state, tree, site, expected_identity, db=store, pages=pages)
        def finish(result):
            inventory = _coverage(root, tree, pages, planned, db=store)
            if request.dry_run and inventory['pending_file_cleanup']:
                result.update(complete=False, outcome='blocked')
            return {**result, 'coverage': inventory, 'gaps': inventory['gaps'], 'excluded': inventory['excluded']}
        selected_ids = list(dict.fromkeys(request.assets or []))
        unknown_selected = [key for key in selected_ids if key not in catalog]
        if unknown_selected:
            raise UsageError('Unknown or out-of-scope asset IDs: ' + ', '.join(unknown_selected))
        def decided_row(key):
            return _decided_row(catalog, decided, key)
        # A decided-only request is answered before recovery or any session work;
        # with unrelated pending attempts it is deferred until after recovery.
        explicit_key = asset_id('attachments', request.url) if request.url else None
        decided_only = ([explicit_key] if explicit_key in decided else
                        selected_ids if selected_ids and all(key in decided for key in selected_ids) else [])
        if decided_only and not pending_ids and not store.cleanup_pending():
            return finish(_decided_only_result(snapshot, request, [decided_row(key) for key in decided_only]))
        owns_session = False

        def session_for():
            """Construct browser/cookie transports only when a provider needs them."""
            nonlocal session, owns_session
            if session is None:
                session = Session(resolve_course(tree['course_id'], site),
                                  BrowserOptions(browser_session=request.browser_session,
                                                 browser_backend=request.browser_backend), site_config=site)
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
            work: list[tuple[str, str, dict[str, Any], Callable[[Path], dict[str, Any]]]] = []
            evidenced_kinds = {providers.resource_kind(item['asset_id']) for item in planned}
            discovery_skips = [provider.unconfigured_notice(ctx) for kind, provider in registry.items()
                               if kind in kinds and not provider.configured(ctx)
                               and (kind in (request.kinds or ()) or kind in evidenced_kinds)]
            for row in discovery_skips:
                if row['asset_id'] in decided:
                    row.update(status=decided[row['asset_id']]['decision'], reason=decided[row['asset_id']]['reason'])
            discovery_failures = []
            if request.url:
                work.extend(_explicit_attachment_work(request, session_for, site))
            else:
                if providers.PANOPTO.kind in kinds and providers.PANOPTO.configured(ctx):
                    recordings, discovery = providers.PANOPTO.expand(
                        ctx, [item for item in static_resources if item['kind'] == providers.PANOPTO.kind],
                        catalog=catalog, decisions=decided, db=store)
                    static_resources = [item for item in static_resources if item['kind'] != providers.PANOPTO.kind] + recordings
                    discovery_failures = [row for row in discovery if row['status'] == 'failed']
                    discovery_skips.extend(row for row in discovery if row['status'] != 'failed')
            if any(row.get('needs_action') for row in discovery_failures):
                # Discovery may not have enumerated selected dynamic assets yet.
                work, decided_work = [], []
            else:
                if not request.url:
                    work.extend((item['kind'], item['url'], item['metadata'], registry[item['kind']].build(ctx, item))
                                for item in static_resources)
                answered_ids = [row['asset_id'] for row in discovery_skips + discovery_failures]
                work, decided_work = _partition_selected(work, selected_ids, decided, decided_row, answered_ids)
            if request.dry_run:
                result = _dry_run_result(snapshot, pending_ids, kinds, discovery_skips, decided_work, work)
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


def validate(root, *, site_config: SiteConfig | None = None, deep: bool = False):
    state = ArchiveState(root)
    issues = []
    tree = state.existing_tree
    if not tree or not isinstance(tree.get('nodes'), list):
        raise ArchiveIntegrityError('Published course tree is missing or invalid')
    cloud_only_pages = 0
    if deep:
        pages = verify_snapshot(state, tree, verify_page_files=True)
    else:
        _, entries = state.validate_tree_structure(tree)
        any_dataless_page = False
        for content_id, page_dir, _node in entries:
            page_artifacts = (page_dir / 'source.json', page_dir / 'links.json', page_dir / 'page.md')
            if any(is_dataless(p) for p in page_artifacts):
                any_dataless_page = True
                cloud_only_pages += 1
        if any_dataless_page:
            pages = verify_snapshot(state, tree, verify_page_files=False)
            for content_id, page_dir, _node in entries:
                for name in ('source.json', 'links.json', 'page.md'):
                    artifact = page_dir / name
                    if not artifact.is_file():
                        issues.append(f'Missing page artifact: {artifact.relative_to(state.root)}')
        else:
            pages = verify_snapshot(state, tree, verify_page_files=True)
    cloud_only_files = 0
    with Store(root) as db:
        identity = db.identity()
        verdict = _identity_state_issue(state.existing_tree, identity, site_config)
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
            if not deep and is_dataless(path):
                try:
                    actual_size = os.lstat(path).st_size
                except OSError as exc:
                    issues.append(f['path'] + ': ' + str(exc))
                    continue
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
        site = resolve_site(site_config, state.existing_tree)
        planned = providers.plan_catalog(root, state, state.existing_tree, pages, site)
        inventory = _coverage(root, state.existing_tree, pages, planned, db=db)
    if site_config and _site_origin_mismatch(state.existing_tree, site_config):
        issues.append('Site config does not match the published course tree')
    pending = len(pending_ids) + inventory['pending_file_cleanup']
    coverage_ok = inventory['complete']
    return {'snapshot': state.existing_tree.get('generation_id'), 'site_origin': state.existing_tree.get('site_origin') or (identity or {}).get('origin'),
            'archive_identity': identity, 'nodes': len(pages), 'files': len(files),
            'cloud_only_pages': cloud_only_pages, 'cloud_only_files': cloud_only_files,
            'metadata_ok': True, 'coverage': inventory, 'gaps': inventory['gaps'], 'excluded': inventory['excluded'],
            'pending_attempts': pending, 'prepared_attempts': prepared_attempts,
            'issues': issues, 'ok': not issues and not pending and coverage_ok}
