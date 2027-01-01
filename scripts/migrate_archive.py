#!/usr/bin/env python3
"""One-shot archive migration from pre-v3 state fields to the current schema.

Preview by default (no writes); pass ``--apply`` to rewrite ``state.json`` in
place under the archive writer lock and verify the result through ``Store``.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from blackboard.archive_io import (
    ArchiveIntegrityError,
    atomic_write_json,
    load_course_tree,
    load_json_object,
)
from blackboard.course_lock import CourseLock
from blackboard.redaction import clean
from blackboard.resource_store import Store


def discover_archives(roots: list[Path], scan_dirs: list[Path]) -> list[Path]:
    """Return unique resolved archive roots from explicit paths and scanned trees."""
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        resolved = root.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            found.append(resolved)
    for base in scan_dirs:
        resolved_base = base.expanduser().resolve()
        for state_path in sorted(resolved_base.rglob('_blackboard/state.json')):
            archive_root = state_path.parent.parent
            if archive_root not in seen:
                seen.add(archive_root)
                found.append(archive_root)
    return found


def inspect_tree_legacy(root: Path) -> list[str]:
    """Report legacy course-tree indicators that a single ``pull --pages-only`` refreshes."""
    tree = load_course_tree(root / '_blackboard/course-tree.json')
    if not tree:
        return []
    reasons: list[str] = []
    if not tree.get('generation_id'):
        reasons.append('missing_generation_id')
    if not tree.get('site_origin') and not tree.get('site_config'):
        reasons.append('missing_site_metadata')
    nodes = tree.get('nodes')
    if isinstance(nodes, list) and any(isinstance(node, dict) and 'links' not in node for node in nodes):
        reasons.append('missing_embedded_links')
    return reasons


def migrate_state_dict(data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    """Return ``(migrated_copy, change_counts)`` without mutating *data*."""
    migrated = copy.deepcopy(data)
    counts = {'ignore_converted': 0, 'defer_converted': 0, 'cleanup_new_stripped': 0}
    resources = migrated.get('resources')
    if not isinstance(resources, dict):
        raise ArchiveIntegrityError('Invalid resources in course state')
    for resource in resources.values():
        if not isinstance(resource, dict):
            continue
        old_ignore = resource.pop('ignore', None)
        old_defer = resource.pop('defer', None)
        if old_ignore is not None and not isinstance(old_ignore, dict):
            raise ArchiveIntegrityError('Invalid legacy exclusion')
        if old_defer is not None and not isinstance(old_defer, dict):
            raise ArchiveIntegrityError('Invalid legacy retry note')
        if old_ignore is not None:
            reason = old_ignore.get('reason')
            if not isinstance(reason, str):
                raise ArchiveIntegrityError('Legacy exclusion requires a reason')
            if 'decision' not in resource:
                resource['decision'] = {
                    'decision': 'exclude',
                    'reason': reason,
                    'snapshot': old_ignore.get('snapshot', 'legacy'),
                }
            counts['ignore_converted'] += 1
        if old_defer is not None:
            note = clean(old_defer.get('reason', ''))
            if note:
                resource['previous_retry_note'] = note
            counts['defer_converted'] += 1
    file_cleanup = migrated.get('file_cleanup')
    if isinstance(file_cleanup, list):
        for entry in file_cleanup:
            if isinstance(entry, dict) and 'new' in entry:
                entry.pop('new', None)
                counts['cleanup_new_stripped'] += 1
    return migrated, counts


def migrate_archive(root: Path, *, apply: bool = False) -> dict[str, Any]:
    """Inspect or migrate one course archive; ``apply=False`` makes no writes."""
    root = root.expanduser().resolve()
    state_path = root / '_blackboard/state.json'
    data = load_json_object(state_path)
    if data is None:
        raise ArchiveIntegrityError(f'Missing state.json in {root}')
    migrated, counts = migrate_state_dict(data)
    needs_write = any(counts.values())
    tree_legacy = inspect_tree_legacy(root)
    if apply and needs_write:
        with CourseLock(root, operation='migrate'):
            fresh = load_json_object(state_path)
            if fresh is None:
                raise ArchiveIntegrityError(f'Missing state.json in {root}')
            migrated, counts = migrate_state_dict(fresh)
            if any(counts.values()):
                atomic_write_json(state_path, migrated)
            with Store(root):
                pass
    elif not needs_write:
        with Store(root):
            pass
    return {
        'root': str(root),
        'applied': apply and needs_write,
        'needs_migration': needs_write,
        'changes': counts,
        'tree_legacy': tree_legacy,
        'needs_pull_pages_only': bool(tree_legacy),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='One-shot migration for legacy Blackboard archive state files (dry-run by default).',
    )
    parser.add_argument('roots', nargs='*', type=Path, help='Course archive directory')
    parser.add_argument('--scan', action='append', type=Path, default=[],
                        help='Parent directory to scan recursively for _blackboard/state.json archives')
    parser.add_argument('--apply', action='store_true', help='Write migrated state.json in place')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    archives = discover_archives(args.roots, args.scan)
    if not archives:
        print('Specify at least one archive root or --scan directory containing archives.', file=sys.stderr)
        return 2
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for root in archives:
        try:
            results.append(migrate_archive(root, apply=args.apply))
        except Exception as exc:  # noqa: BLE001 - per-archive boundary: one bad archive must not stop the others
            errors.append({'root': str(root), 'error': str(exc)})
    print(json.dumps({'apply': args.apply, 'archives': results, 'errors': errors}, indent=2, ensure_ascii=False))
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
