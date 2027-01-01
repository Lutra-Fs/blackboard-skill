"""Offline change facts, explicit resource decisions, and reviewed file removal."""
from __future__ import annotations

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
    site_origin_mismatch,
    verify_state_identity,
)
from .archive_io import AcquisitionError, ArchiveIntegrityError, is_dataless, safe_archive_path
from .archive_repository import snapshot_id
from .cli_requests import CLI_PATH, Interrupted, UsageError
from .content_rules import sha256_file
from .crawl_policy import tree_diff
from .resource_store import (
    FileStatKey,
    Store,
    clean,
    file_stat_key,
)
from .site_config import SiteConfig


class ChangeStale(ArchiveIntegrityError):
    code = 'blackboard.change_stale'

    def __init__(self, message: str, root: Path) -> None:
        cli = CLI_PATH
        command = shlex.join([sys.executable, str(cli), 'status', '--diff', '--root', str(root)])
        super().__init__(message, solution=(
            f'Run {command}, review current files and resource facts, then rerun with the current snapshot.'))


class RemovalFailed(OSError):
    """A reviewed removal stopped midway; ``data`` lists the files still pending cleanup."""

    code = 'blackboard.removal_failed'

    def __init__(self, exc: BaseException, *, solution: str, data: dict[str, Any]) -> None:
        super().__init__(str(exc))
        self.solution = solution
        self.data = data


def change_diff(root: Path, *, verify_cloud: bool = False, site_config: SiteConfig | None = None) -> dict[str, Any]:
    state, pages = load_snapshot(root)
    tree = state.existing_tree
    if site_config and site_origin_mismatch(tree, site_config):
        raise ArchiveIntegrityError('Site config does not match the published course tree')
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
        planned = providers.plan_catalog(root, state, tree, pages, resolve_site(site_config, tree))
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


def _normalize_paths(paths: list[str]) -> list[str]:
    """Course-relative, unique paths in caller order; the store registers them in this spelling."""
    if not paths:
        raise UsageError('At least one course-relative path is required')
    normalized: list[str] = []
    for raw in paths:
        relative = Path(raw)
        if not raw.strip() or relative == Path('.') or relative.is_absolute() or '..' in relative.parts:
            raise UsageError('File paths must be relative to the course root: ' + raw)
        normalized.append(str(relative))
    duplicates = sorted({rel for rel in normalized if normalized.count(rel) > 1})
    if duplicates:
        raise UsageError('File paths must be unique: ' + ', '.join(duplicates))
    return normalized


def _saved_removals(db: Store, snapshot: str) -> dict[str, dict[str, Any]]:
    """Pending cleanup entries plus completed removals on *snapshot*, keyed by path.

    A crash after unlink keeps the entry pending; a finished run only keeps its history.
    Either one lets a rerun recognise a file that is already gone instead of rejecting it.
    """
    saved: dict[str, dict[str, Any]] = {}
    for entry in db.cleanup_pending():
        saved.setdefault(entry['old']['path'], entry)
    for run in db.runs():
        if run.get('command') == 'rm' and run.get('snapshot') == snapshot:
            for row in run.get('changes', {}).get('files', []):
                if row.get('action') == 'remove_old':
                    saved.setdefault(row['old']['path'], row)
    return saved


def _registered_files(db: Store) -> dict[str, list[dict[str, Any]]]:
    registered: dict[str, list[dict[str, Any]]] = {}
    for row in db.files():
        registered.setdefault(row['path'], []).append(row)
    return registered


def decide_resources(
    root: Path,
    resource_ids: list[str],
    decision: str,
    reason: str,
    *,
    snapshot: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Record one explicit decision for each named resource, or preview it."""
    if not resource_ids:
        raise UsageError('At least one --resource is required')
    duplicates = sorted({key for key in resource_ids if resource_ids.count(key) > 1})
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
            raise ArchiveIntegrityError('Unfinished acquisitions exist; run pull --files-only to recover before recording new decisions')
        if db.cleanup_pending():
            raise ArchiveIntegrityError('Unfinished file cleanup exists; rerun the original rm command to finish it')
        planned = providers.plan_catalog(root, state, tree, pages, site)
        catalog = resource_catalog(db, planned)
        unknown = [key for key in resource_ids if key not in catalog]
        if unknown:
            raise UsageError('Resource must be known and occur once: ' + ', '.join(unknown))
        decisions_out = [{'resource_id': key, 'decision': decision, 'reason': reason_clean} for key in resource_ids]
        if not dry_run:
            for row in decisions_out:
                source = catalog[row['resource_id']]
                db.set_decision(row['resource_id'], row['decision'], row['reason'], current_snapshot,
                                kind=source['kind'], url=source['url'])
            db.run('decide', {'snapshot': current_snapshot, 'decisions': decisions_out})
        inventory = compute_coverage(root, tree, pages, planned, db=db)
    return {'snapshot': current_snapshot, 'dry_run': dry_run, 'decisions': decisions_out,
            'coverage': inventory, 'gaps': inventory['gaps'], 'excluded': inventory['excluded']}


def _removal_progress(root: Path, entries: list[dict[str, Any]], result: dict[str, Any]) -> dict[str, Any]:
    """Record what a stopped removal settled: pending files come from the store, the rest completed."""
    pending = Store(root).cleanup_pending()
    result['pending'] = pending
    result['completed'] = [entry for entry in entries if entry not in pending]
    return result


def _remove_recovery_solution(
    root: Path,
    paths: list[str],
    reason: str,
    exclude_superseded: bool,
    force: bool,
) -> str:
    argv = [sys.executable, str(CLI_PATH), 'rm', '--root', str(root), *paths, '--reason', reason]
    if exclude_superseded:
        argv.append('--exclude-superseded')
    if force:
        argv.append('--force')
    return ('Resolve the reported filesystem problem, then rerun the same rm command '
            'to finish file cleanup without downloading resources:\n' + shlex.join(argv))


def remove_files(
    root: Path,
    paths: list[str],
    reason: str,
    *,
    exclude_superseded: bool = False,
    force: bool = False,
    snapshot: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove reviewed registered local files.

    Every file must still match a registered digest (or size, for iCloud dataless files)
    unless *force* is set, so a local annotation is never deleted unnoticed. A file that
    is the last one owned by an active planned resource needs *exclude_superseded*.
    """
    reason_clean = _reason({'reason': reason})
    normalized = _normalize_paths(paths)
    state, pages = load_snapshot(root)
    tree = state.existing_tree
    current_snapshot = snapshot_id(tree)
    if snapshot is not None and snapshot != current_snapshot:
        raise ChangeStale('Snapshot no longer matches the published archive', root)
    site = resolve_site(None, tree)
    with Store(root, create=not dry_run) as db:
        verify_state_identity(db, {'origin': site.origin, 'course_id': str(tree['course_id'])})
        if db.pending_ids():
            raise ArchiveIntegrityError('Unfinished acquisitions exist; run pull --files-only to recover before removing files')
        unrelated = sorted(entry['old']['path'] for entry in db.cleanup_pending()
                           if entry['old']['path'] not in normalized)
        if unrelated:
            raise ArchiveIntegrityError('Unfinished file cleanup exists; rerun the original rm command to finish it')
        saved = _saved_removals(db, current_snapshot)
        planned = providers.plan_catalog(root, state, tree, pages, site)
        catalog = resource_catalog(db, planned)
        # Dynamic recordings/discovery and opt-in kinds are registered without a planned row; the
        # same active set ``compute_coverage`` expects is protected from removing its last file.
        planned_ids = set(providers.expected_resource_ids(planned, catalog))
        registered = _registered_files(db)
        verified_hashes: dict[Path, tuple[FileStatKey, str]] = {}
        old_refs: list[FileRef] = []
        forced: list[bool] = []
        for rel in normalized:
            path = safe_archive_path(root, rel, label='reviewed file')
            prior = saved.get(rel)
            already_unlinked = prior is not None and not path.exists() and not path.is_symlink()
            if rel not in registered and not already_unlinked:
                raise UsageError('File is not registered: ' + rel)
            if already_unlinked:
                # Crash recovery or replay: the unlink already happened, only the registration remains.
                assert prior is not None
                old_refs.append({'path': rel, 'sha256': prior['old']['sha256']})
                forced.append(bool(prior.get('force')))
                continue
            if path.is_symlink() or not path.is_file():
                raise ChangeStale('Registered file is missing on disk: ' + rel, root)
            rows = registered.get(rel, [])
            if is_dataless(path):
                # Never open a dataless placeholder; its size alone reveals a replaced file.
                actual_size = dataless_size(path)
                assert actual_size is not None
                matched = next((row for row in rows if row['size'] == actual_size), None)
                if matched is None and not force:
                    raise ChangeStale('File appears locally modified; pass --force to remove anyway: ' + rel, root)
                sha = matched['sha256'] if matched is not None else rows[0]['sha256']
            else:
                stat_key = file_stat_key(path)
                sha = sha256_file(path)
                matched = next((row for row in rows if row['sha256'] == sha), None)
                if matched is None and not force:
                    raise ChangeStale('File has local modifications; pass --force to remove anyway: ' + rel, root)
                if stat_key is not None and file_stat_key(path) == stat_key:
                    verified_hashes[path.resolve()] = (stat_key, sha)
            old_refs.append({'path': rel, 'sha256': sha})
            forced.append(matched is None)
        remove_set = {ref['path'] for ref in old_refs}
        superseded: set[str] = set()
        for rel in sorted(remove_set):
            for row in registered.get(rel, []):
                key = row['resource_id']
                if key not in planned_ids or (db.decision_info(key) or {'decision': 'fetch'})['decision'] != 'fetch':
                    continue
                # Another kept file of the same resource keeps it covered; only the last file supersedes it.
                if not any(item['path'] not in remove_set for item in db.registered_files(key)):
                    superseded.add(key)
        excluded_rows: list[dict[str, Any]] = []
        if superseded:
            if not exclude_superseded:
                raise UsageError('File belongs to an active planned resource; pass --exclude-superseded '
                                 'or run decide --decision exclude first: ' + ', '.join(sorted(superseded)))
            excluded_rows = [{'resource_id': key, 'decision': 'exclude', 'reason': reason_clean}
                             for key in sorted(superseded)]
        entries: list[dict[str, Any]] = [{'old': ref, 'action': 'remove_old', 'reason': reason_clean, 'force': flag}
                                         for ref, flag in zip(old_refs, forced, strict=True)]
        result: dict[str, Any] = {'snapshot': current_snapshot, 'dry_run': dry_run, 'removed': old_refs,
                                  'excluded_resources': excluded_rows,
                                  'completed': [], 'pending': []}
        if dry_run:
            inventory = compute_coverage(root, tree, pages, planned, db=db)
            result.update(coverage=inventory, gaps=inventory['gaps'], excluded=inventory['excluded'])
            return result
        for row in excluded_rows:
            source = catalog[row['resource_id']]
            db.set_decision(row['resource_id'], 'exclude', row['reason'], current_snapshot,
                            kind=source['kind'], url=source['url'])
        remaining = [entry for entry in entries if entry['old']['path'] in registered]
        result['completed'] = [entry for entry in entries if entry not in remaining]
        db.begin_cleanup(remaining)
        try:
            db.run('rm', {'snapshot': current_snapshot, 'changes': {'files': entries}})
            result['completed'].extend(db.recover_cleanup(verified_hashes=verified_hashes))
        except KeyboardInterrupt as exc:
            raise Interrupted('Removal interrupted', data=_removal_progress(root, entries, result),
                               solution=_remove_recovery_solution(
                                   root, normalized, reason_clean, exclude_superseded, force)) from exc
        except AcquisitionError as exc:
            exc.data = _removal_progress(root, entries, result)
            exc.solution = _remove_recovery_solution(root, normalized, reason_clean, exclude_superseded, force)
            raise
        except Exception as exc:
            raise RemovalFailed(
                exc,
                data=_removal_progress(root, entries, result),
                solution=_remove_recovery_solution(root, normalized, reason_clean, exclude_superseded, force),
            ) from exc
        inventory = compute_coverage(root, tree, pages, planned, db=db)
        result.update(coverage=inventory, gaps=inventory['gaps'], excluded=inventory['excluded'])
        return result
