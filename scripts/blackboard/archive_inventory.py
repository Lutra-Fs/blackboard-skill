"""Deep offline inspection of a published archive.

Sits below ``course_service`` and ``course_changes``: every function here reads
the immutable course tree and the resource ``Store`` only. Nothing opens a
browser, a session or the network, which is what lets ``status``, ``validate``,
``fetch --dry-run`` and the change commands inspect an archive as it is.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .archive_io import ArchiveIntegrityError, is_dataless
from .archive_repository import ArchiveState
from .cli_requests import UsageError
from .redaction import stable_url
from .resource_store import Store
from .site_config import SiteConfig, from_origin, site_config_from_dict
from .sync_models import Page


def resolve_site(explicit: SiteConfig | None, tree: dict[str, Any] | None, *, course=None) -> SiteConfig:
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
        try:
            url = urlsplit(str(course))
            if url.scheme and url.netloc:
                return from_origin(f'{url.scheme}://{url.netloc}')
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
    raise UsageError('Specify --site URL or a full course URL for a new archive')


def site_origin_mismatch(tree: dict[str, Any], site: SiteConfig) -> bool:
    """True when a published tree's origin disagrees with the effective site."""
    origin = str(tree.get('site_origin') or '')
    return bool(origin) and origin != site.origin


def verify_state_identity(db: Store, expected: dict[str, str]) -> None:
    """Fail closed unless the state file is bound to exactly this site/course."""
    if db.identity() != expected:
        raise ArchiveIntegrityError('Archive identity is missing or does not match the requested site/course; restore a complete archive or capture into a new directory')


def identity_state_issue(
    existing_tree: dict[str, Any],
    identity: dict[str, str] | None,
    site_config: SiteConfig | None,
) -> str | None:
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


def resource_catalog(db: Store, planned: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return known planned and registered resource identities, read-only."""
    catalog = {item['asset_id']: dict(item) for item in planned}
    for key, row in db.registered_resources().items():
        catalog.setdefault(key, row)
    return catalog


def compute_coverage(
    root: Path,
    tree: dict[str, Any],
    pages: list[Page],
    planned: list[dict[str, Any]],
    *,
    db: Store | None = None,
) -> dict[str, Any]:
    """Offline inventory of expected resources: gaps, exclusions and pending work."""
    source_by_id: dict[str, dict[str, str]] = {}
    sources_by_url: dict[str, list[dict[str, str]]] = {}
    for page, node in zip(pages, tree['nodes'], strict=True):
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
        catalog = resource_catalog(store, planned)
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


def dataless_size(path: Path) -> int | None:
    """``lstat`` size of an iCloud dataless placeholder, or None for a local file.

    Neither check opens the file, so inspecting an evicted placeholder never
    triggers a download; the size alone reveals a replaced or rewritten file.
    """
    if not is_dataless(path):
        return None
    return os.lstat(path).st_size


def load_snapshot(root: Path, *, verify_page_files: bool = False) -> tuple[ArchiveState, list[Page]]:
    """Open the published archive and verify its tree before any mutable state.

    Page files are read only for legacy trees whose nodes lack an embedded
    ``links`` index. Verifying the tree first keeps a corrupt or missing
    course tree ahead of any state-file error.
    """
    state = ArchiveState(root)
    return state, state.verify_snapshot(state.existing_tree, verify_page_files=verify_page_files)
