"""Offline change facts, explicit resource decisions, and reviewed file removal."""
from __future__ import annotations

import re
import shlex
import sys
from typing import Any, TypedDict
from pathlib import Path

from . import providers
from .archive_inventory import (
    compute_coverage,
    dataless_size,
    load_snapshot,
    resolve_site,
    resource_catalog,
    verify_state_identity,
)
from .archive_io import ArchiveIntegrityError, is_dataless, safe_archive_path
from .archive_repository import snapshot_id
from .cli_requests import CLI_PATH, UsageError, attach_error_context
from .content_rules import sha256_file
from .crawl_policy import tree_diff
from .resource_store import (
    FileStatKey,
    Store,
    clean,
    file_stat_key,
    matches_registered_file,
    validate_file_signature,
)


class ChangeStale(ArchiveIntegrityError):
    code = 'blackboard.change_stale'

    def __init__(self, message: str, root: Path) -> None:
        super().__init__(message)
        cli = CLI_PATH
        command = shlex.join([sys.executable, str(cli), 'change', 'diff', '--root', str(root)])
        self.solution = f'Run {command}, review current files and resource facts, then rerun with the current snapshot.'


def change_diff(root: Path, *, verify_cloud: bool = False) -> dict[str, Any]:
    state, pages = load_snapshot(root)
    tree = state.existing_tree
    previous = tree.get('previous_snapshot')
    before = state.load_generation_tree(previous) if previous else None
    with Store(root) as db:
        files = db.files()
        pending_cleanup = db.cleanup_pending()
        for row in files:
            if not row['present']:
                row['cloud_only'] = False
                row['current_sha256'] = None
                row['locally_modified'] = False
                continue
            path = Path(row['absolute_path'])
            actual_size = None if verify_cloud else dataless_size(path)
            if actual_size is not None:
                row['cloud_only'] = True
                row['current_sha256'] = None
                row['locally_modified'] = True if actual_size != row['size'] else None
            else:
                row['cloud_only'] = False
                row['current_sha256'] = sha256_file(path)
                row['locally_modified'] = row['current_sha256'] != row['sha256']
        planned = providers.plan_catalog(root, state, tree, pages, resolve_site(None, tree))
        inventory = compute_coverage(root, tree, pages, planned, db=db)
    return {'snapshot': snapshot_id(tree),
            'before_snapshot': previous,
            'pages': tree_diff(before, tree) if 'previous_snapshot' in tree else None,
            'source_pages': [{'id': n['id'], 'title': n['title'],
                              'path': str(Path(n['page_dir']) / 'page.md'),
                              'attachment_urls': n.get('attachment_urls', [])}
                             for n in tree['nodes']],
            'files': files, 'coverage': inventory, 'gaps': inventory['gaps'],
            'excluded': inventory['excluded'], 'pending_file_cleanup': pending_cleanup}


def _reason(entry: dict[str, Any]) -> str:
    value = entry.get('reason')
    if not isinstance(value, str) or not value.strip():
        raise UsageError('Every change requires a non-empty reason')
    return clean(value.strip())


class FileRef(TypedDict):
    path: str
    sha256: str


def _file_ref(
    root: Path,
    ref: Any,
    registered: dict[str, list[dict[str, Any]]],
    *,
    removal_saved: bool = False,
    verified_hashes: dict[Path, tuple[FileStatKey, str]] | None = None,
) -> FileRef:
    if not isinstance(ref, dict) or not isinstance(ref.get('path'), str):
        raise UsageError('File references require a course-relative path and sha256')
    if not isinstance(ref.get('sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', ref['sha256']):
        raise UsageError('sha256 must be a lowercase 64-digit hexadecimal fingerprint')
    relative = Path(ref['path'])
    if relative.is_absolute() or '..' in relative.parts:
        raise UsageError('File paths must be relative to the course root')
    path = safe_archive_path(root, relative)
    if str(relative) not in registered and not (removal_saved and not path.exists()):
        raise UsageError('File is not registered: ' + str(relative))
    if not (removal_saved and not path.exists()):
        stat_key = file_stat_key(path) if verified_hashes is not None and not is_dataless(path) else None
        if not matches_registered_file(
            path, ref['sha256'], registered.get(str(relative), []), verified_hashes=verified_hashes
        ):
            raise ChangeStale('Reviewed file missing or changed: ' + str(relative), root)
        if verified_hashes is not None and stat_key is not None and file_stat_key(path) == stat_key:
            verified_hashes[path.resolve()] = (stat_key, ref['sha256'])
    return {'path': str(relative), 'sha256': ref['sha256']}


def _registered_files(db: Store) -> dict[str, list[dict[str, Any]]]:
    registered: dict[str, list[dict[str, Any]]] = {}
    for row in db.files():
        registered.setdefault(row['path'], []).append(row)
    return registered


def decide_resources(
    root: Path,
    asset_ids: list[str],
    decision: str,
    reason: str,
    *,
    snapshot: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Record one explicit decision for each named resource, or preview it."""
    if not asset_ids:
        raise UsageError('At least one --asset is required')
    duplicates = sorted({key for key in asset_ids if asset_ids.count(key) > 1})
    if duplicates:
        raise UsageError('Resource must be known and occur once: ' + ', '.join(duplicates))
    if decision not in ('fetch', 'unavailable', 'exclude'):
        raise UsageError('decision must be fetch, unavailable, or exclude')
    reason_clean = _reason({'reason': reason})
    state, pages = load_snapshot(root)
    tree = state.existing_tree
    current_snapshot = snapshot_id(tree)
    if snapshot is not None and snapshot != current_snapshot:
        raise ChangeStale('Snapshot no longer matches the published archive', root)
    site = resolve_site(None, tree)
    with Store(root, create=not dry_run) as db:
        verify_state_identity(db, {'origin': site.origin, 'course_id': str(tree['course_id'])})
        if db.pending_ids():
            raise ArchiveIntegrityError('Unfinished acquisitions exist; run fetch to recover before recording new decisions')
        if db.cleanup_pending():
            raise ArchiveIntegrityError('Unfinished file cleanup exists; rerun the original change remove-file command to finish it')
        planned = providers.plan_catalog(root, state, tree, pages, site)
        catalog = resource_catalog(db, planned)
        unknown = [key for key in asset_ids if key not in catalog]
        if unknown:
            raise UsageError('Resource must be known and occur once: ' + ', '.join(unknown))
        decisions_out = [{'asset_id': key, 'decision': decision, 'reason': reason_clean} for key in asset_ids]
        if not dry_run:
            for row in decisions_out:
                source = catalog[row['asset_id']]
                db.set_decision(row['asset_id'], row['decision'], row['reason'], current_snapshot,
                                kind=source['kind'], url=source['url'])
            db.run('change decide', {'snapshot': current_snapshot, 'decisions': decisions_out})
        inventory = compute_coverage(root, tree, pages, planned, db=db)
    return {'snapshot': current_snapshot, 'dry_run': dry_run, 'decisions': decisions_out,
            'coverage': inventory, 'gaps': inventory['gaps'], 'excluded': inventory['excluded']}


def _remove_recovery_solution(
    root: Path,
    path: str,
    sha256: str,
    reason: str,
    replaced_by: str | None,
    replaced_by_sha256: str | None,
    exclude_superseded: bool,
) -> str:
    argv = [sys.executable, str(CLI_PATH), 'change', 'remove-file', '--root', str(root),
            '--path', path, '--sha256', sha256, '--reason', reason]
    if replaced_by is not None and replaced_by_sha256 is not None:
        argv.extend(['--replaced-by', replaced_by, '--replaced-by-sha256', replaced_by_sha256])
    if exclude_superseded:
        argv.append('--exclude-superseded')
    return ('Resolve the reported filesystem problem, then rerun the same change remove-file command '
            'to finish file cleanup without downloading resources:\n' + shlex.join(argv))


def remove_file(
    root: Path,
    path: str,
    sha256: str,
    reason: str,
    *,
    replaced_by: str | None = None,
    replaced_by_sha256: str | None = None,
    exclude_superseded: bool = False,
    snapshot: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove one reviewed local file, keeping an optional reviewed replacement."""
    reason_clean = _reason({'reason': reason})
    if bool(replaced_by) != bool(replaced_by_sha256):
        raise UsageError('--replaced-by and --replaced-by-sha256 must be supplied together')
    state, pages = load_snapshot(root)
    tree = state.existing_tree
    current_snapshot = snapshot_id(tree)
    if snapshot is not None and snapshot != current_snapshot:
        raise ChangeStale('Snapshot no longer matches the published archive', root)
    site = resolve_site(None, tree)
    norm_path = str(Path(path)) if isinstance(path, str) else path
    norm_replaced = str(Path(replaced_by)) if isinstance(replaced_by, str) else replaced_by
    reviewed = clean({'old': {'path': norm_path, 'sha256': sha256},
                      'new': None if replaced_by is None else {'path': norm_replaced, 'sha256': replaced_by_sha256},
                      'action': 'remove_old', 'reason': reason_clean})
    with Store(root, create=not dry_run) as db:
        verify_state_identity(db, {'origin': site.origin, 'course_id': str(tree['course_id'])})
        if db.pending_ids():
            raise ArchiveIntegrityError('Unfinished acquisitions exist; run fetch to recover before removing files')
        pending = db.cleanup_pending()
        if any(row != reviewed for row in pending):
            raise ArchiveIntegrityError('Unfinished file cleanup exists; rerun the original change remove-file command to finish it')
        saved_removals = list(pending)
        for run in db.runs():
            if run.get('command') == 'change remove-file' and run.get('snapshot') == current_snapshot:
                saved_removals.extend(row for row in run.get('changes', {}).get('files', [])
                                      if row.get('action') == 'remove_old')
        removal_saved = reviewed in saved_removals
        planned = providers.plan_catalog(root, state, tree, pages, site)
        planned_ids = {row['asset_id'] for row in planned}
        catalog = resource_catalog(db, planned)
        registered = _registered_files(db)
        verified_hashes: dict[Path, tuple[FileStatKey, str]] = {}
        old = _file_ref(root, {'path': path, 'sha256': sha256}, registered,
                        removal_saved=removal_saved, verified_hashes=verified_hashes)
        new = None
        if replaced_by is not None:
            new = _file_ref(root, {'path': replaced_by, 'sha256': replaced_by_sha256},
                            registered, verified_hashes=verified_hashes)
            if old['path'] == new['path']:
                raise UsageError('Old and replacement files must differ')
            replacement = safe_archive_path(root, new['path'])
            if is_dataless(replacement):
                if not matches_registered_file(
                    replacement, new['sha256'], registered.get(new['path'], []), require_nonempty=True
                ):
                    raise ArchiveIntegrityError('Missing, empty or symlink file')
            else:
                validate_file_signature(replacement)
        new_assets = {row['asset_id'] for row in registered[new['path']]} if new is not None else set()
        superseded = {row['asset_id'] for row in registered.get(old['path'], [])} & planned_ids - new_assets
        superseded = {key for key in superseded
                      if (db.decision_info(key) or {'decision': 'fetch'})['decision'] == 'fetch'}
        excluded_rows: list[dict[str, Any]] = []
        if superseded:
            if not exclude_superseded:
                raise UsageError('File belongs to an active planned resource; pass --exclude-superseded '
                                 'or run change decide --decision exclude first: ' + ', '.join(sorted(superseded)))
            excluded_rows = [{'asset_id': key, 'decision': 'exclude', 'reason': reason_clean}
                             for key in sorted(superseded)]
        entry = {'old': old, 'new': new, 'action': 'remove_old', 'reason': reason_clean}
        result: dict[str, Any] = {'snapshot': current_snapshot, 'dry_run': dry_run, 'removed': old,
                                  'replaced_by': new, 'excluded_resources': excluded_rows,
                                  'completed': [], 'pending': []}
        if dry_run:
            inventory = compute_coverage(root, tree, pages, planned, db=db)
            result.update(coverage=inventory, gaps=inventory['gaps'], excluded=inventory['excluded'])
            return result
        for row in excluded_rows:
            source = catalog[row['asset_id']]
            db.set_decision(row['asset_id'], 'exclude', row['reason'], current_snapshot,
                            kind=source['kind'], url=source['url'])
        remaining = [] if old['path'] not in registered else [entry]
        result['completed'] = [entry] if not remaining else []
        db.begin_cleanup(remaining)
        try:
            db.run('change remove-file', {'snapshot': current_snapshot, 'changes': {'files': [entry]}})
            result['completed'].extend(db.recover_cleanup(verified_hashes=verified_hashes))
        except (Exception, KeyboardInterrupt) as exc:
            result['pending'] = Store(root).cleanup_pending()
            result['completed'] = [] if entry in result['pending'] else [entry]
            attach_error_context(
                exc,
                data=result,
                solution=_remove_recovery_solution(
                    root, path, sha256, reason_clean, replaced_by, replaced_by_sha256, exclude_superseded),
            )
            raise
        inventory = compute_coverage(root, tree, pages, planned, db=db)
        result.update(coverage=inventory, gaps=inventory['gaps'], excluded=inventory['excluded'])
        return result
