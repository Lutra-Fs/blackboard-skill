"""Blackboard command implementation; use the public skill launcher."""
from __future__ import annotations
import argparse
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from .archive_io import AcquisitionError, ArchiveIntegrityError
from .browser_backend import BrowserUnavailable, SessionRequired
from .cli_requests import (
    CLI_PATH,
    FetchRequest,
    BrowserOptions,
    KINDS,
    LOCK_CONFLICT_EXIT_CODE,
    Interrupted,
    LockBusyError,
    UsageError,
)
from .redaction import clean, redact_urls_for_error


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


EPILOG = f"""\
Seven flat verbs; each command's --help lists its flags.

pull     [COURSE] pages then files (default), --pages-only, or --files-only from the published snapshot
status   snapshot, coverage and recent runs; --diff reviews page changes and local file edits
files    page through registered files (--format paths prints present files)
validate check snapshot, state and registered files offline
decide   record a reviewed fetch/unavailable/exclude decision per resource
rm       remove reviewed registered files; refuses local edits unless --force
get      raw read-only GET of a site-relative JSON path through the browser session

Complete against the requested scope: metadata publication is not file acquisition.
Protected network requests use an externally authenticated ego-browser session.

exit codes: 0 command complete | 1 failed/partial | 2 invalid input | 3 blocked integrity
            | 4 dependency/session action | {LOCK_CONFLICT_EXIT_CODE} writer-lock busy | 130 interrupted
"""

#: File-fetch flags; --pages-only rejects them because no file phase runs.
FETCH_FLAGS = ('kind', 'resource', 'refresh', 'url', 'out', 'youtube_cookies_browser')
FORMAT_HELP = 'Output format: json envelope (default), data (indented data JSON, no envelope)'


def _add_site(sub: Any) -> None:
    site = sub.add_mutually_exclusive_group()
    site.add_argument('--site', help='Blackboard origin; unnecessary with a course URL or existing archive')
    site.add_argument('--site-config', type=Path,
                      help='JSON site config (keys: origin, trusted_hosts, trusted_host_suffixes, '
                           'leganto_origin, panopto_origin, display_timezone, ultra_supported)')


def build_parser():
    p = Parser(
        prog="blackboard",
        description="Blackboard Learn course evidence and acquisition; run directly from the skill directory.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument('--version', action='version', version='blackboard 3.0')
    commands = p.add_subparsers(dest='command', required=True)
    help_text = {
        'pull': 'Capture and publish a course snapshot, then fetch files from it',
        'status': 'Read the current snapshot, coverage, and recent acquisition outcomes',
        'files': 'Query registered files and stable resource identities',
        'validate': 'Validate snapshot, state and registered files offline',
        'decide': 'Record an explicit fetch, unavailable, or exclude decision per resource',
        'rm': 'Remove reviewed registered archive files',
        'get': 'Raw read-only GET of a site-relative JSON path through the session cookie chain',
    }
    for name, description in help_text.items():
        sub = commands.add_parser(name, help=description, description=description)
        sub.add_argument('--root', type=Path, required=True, help='Existing course directory')
        if name == 'pull':
            _add_site(sub)
            sub.add_argument('course', nargs='?',
                             help='Blackboard course URL or Blackboard ID; omitted reuses the published archive')
            scope = sub.add_mutually_exclusive_group()
            scope.add_argument('--pages-only', action='store_true',
                               help='Capture and publish the snapshot without downloading files')
            scope.add_argument('--files-only', action='store_true',
                               help='Fetch missing/failed resources from the published snapshot without re-crawling pages')
            sub.add_argument('--format', choices=('json', 'data'), default='json', help=FORMAT_HELP)
            sub.add_argument('--dry-run', action='store_true',
                             help='Preview without persistent changes; the default pull previews the capture phase only')
            sub.add_argument('--browser-session',
                             help='ego-browser task-space name; course commands derive it from the course ID')
            sub.add_argument('--kind', choices=KINDS, action='append',
                             help='Restrict resource kinds; repeatable; default is all course-material kinds '
                                  '(pass --kind grades to fetch personal grades, feedback, rubrics, and submissions)')
            sub.add_argument('--resource', action='append',
                             help='Stable resource ID; repeat for multiple (mutually exclusive with --url)')
            sub.add_argument('--refresh', action='store_true',
                             help='Recheck even successful resources; preserves old files')
            sub.add_argument('--url', help='Fetch one explicitly known trusted attachment URL (mutually exclusive with --resource)')
            sub.add_argument('--out', type=Path, help='Course-relative destination for --url')
            sub.add_argument('--youtube-cookies-browser', metavar='BROWSER',
                             help='Optional yt-dlp browser name used only after a public-caption attempt fails')
        elif name == 'status':
            _add_site(sub)
            sub.add_argument('--format', choices=('json', 'data'), default='json', help=FORMAT_HELP)
            sub.add_argument('--diff', action='store_true',
                             help='Review page changes and local file edits against the previous snapshot')
            sub.add_argument('--verify-cloud', action='store_true',
                             help='With --diff, materialize and hash iCloud dataless files when checking local edits')
        elif name == 'files':
            sub.add_argument('--format', choices=('json', 'data', 'paths'), default='json',
                             help='Output format: json envelope (default), data (indented data JSON, no envelope), '
                                  'paths (every present file across all pages; missing count on stderr)')
            sub.add_argument('--resource', help='Filter to one stable resource ID')
            sub.add_argument('--limit', type=int, default=100,
                             help='Page size (1..10000); follow data.next_offset for more pages')
            sub.add_argument('--offset', type=int, default=0, help='Page start; nonnegative')
        elif name == 'validate':
            _add_site(sub)
            sub.add_argument('--format', choices=('json', 'data'), default='json', help=FORMAT_HELP)
            sub.add_argument('--deep', action='store_true',
                             help='Force full content verification including iCloud dataless files')
        elif name == 'decide':
            sub.add_argument('--format', choices=('json', 'data'), default='json', help=FORMAT_HELP)
            sub.add_argument('--resource', action='append', required=True,
                             help='Stable resource ID; repeat for multiple resources')
            sub.add_argument('--decision', choices=('fetch', 'unavailable', 'exclude'), required=True,
                             help='fetch retries acquisition, unavailable keeps a gap, exclude moves the resource out of scope')
            sub.add_argument('--reason', required=True, help='Content-grounded review reason')
            sub.add_argument('--snapshot', help='Require this published snapshot; rejects a stale review')
            sub.add_argument('--dry-run', action='store_true', help='Validate and preview without writes')
        elif name == 'rm':
            sub.add_argument('paths', nargs='+',
                             help='Course-relative registered file path; repeat for multiple files')
            sub.add_argument('--format', choices=('json', 'data'), default='json', help=FORMAT_HELP)
            sub.add_argument('--reason', required=True, help='Content-grounded review reason')
            sub.add_argument('--exclude-superseded', action='store_true',
                             help='Exclude active planned resources that keep no other file after this removal')
            sub.add_argument('--force', action='store_true',
                             help='Remove files whose local content no longer matches the registered digest')
            sub.add_argument('--snapshot', help='Require this published snapshot; rejects a stale review')
            sub.add_argument('--dry-run', action='store_true', help='Validate and preview without writes')
        elif name == 'get':
            _add_site(sub)
            sub.add_argument('path', help='Site-relative path, e.g. /learn/api/public/v1/courses/_123_1')
            sub.add_argument('--format', choices=('json', 'data'), default='json', help=FORMAT_HELP)
    return p


EXIT_BY_OUTCOME = {'complete': 0, 'partial': 1, 'blocked': 3, 'needs-action': 4, 'failed': 1}


def pull(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """Capture pages and/or fetch files; the scope flags select the phases that run."""
    from . import course_service as service
    from .archive_repository import ArchiveState
    from .course_lock import CourseLock
    if args.pages_only:
        rejected = ['--' + name.replace('_', '-') for name in FETCH_FLAGS if getattr(args, name, None)]
        if rejected:
            raise UsageError('--pages-only cannot be combined with ' + ', '.join(rejected))
    if args.files_only and args.course:
        raise UsageError('--files-only reads the published snapshot; omit the course argument')
    if bool(args.url) != bool(args.out):
        raise UsageError('--url and --out must be supplied together')
    if args.url and args.resource:
        raise UsageError('--url and --resource are mutually exclusive')
    if args.out:
        from .archive_io import safe_archive_path
        safe_archive_path(root, args.out, label='attachment destination')
    service.ensure_writable(root)
    if not args.files_only and not args.course and not (root / '_blackboard/course-tree.json').exists():
        raise UsageError('Specify a course URL or ID for a new archive')

    def write():
        archive = ArchiveState(root)
        tree_context = archive.existing_tree
        if not args.files_only and not args.course and not tree_context:
            raise UsageError('Specify a course URL or ID for a new archive')
        course: str = args.course if args.course else str((tree_context or {}).get('course_id') or '')
        site = service.resolve_site(args.site, tree_context, course=course)
        options = BrowserOptions(browser_session=args.browser_session)
        # The file phase builds a session lazily, so a decided-only fetch never opens a browser.
        session = (None if args.files_only
                   else service.Session(service.resolve_course(course, site), options, site_config=site))
        try:
            if not args.files_only:
                result = service.capture(root, course, session, dry_run=args.dry_run, site_config=site)
                if args.pages_only or args.dry_run or result.get('outcome') != 'complete':
                    return result, EXIT_BY_OUTCOME.get(result.get('outcome') or 'failed', 1)
            fetch_request = FetchRequest(kinds=tuple(args.kind or ()),
                                         resources=tuple(args.resource or ()),
                                         url=args.url, out=args.out,
                                         refresh=args.refresh, dry_run=args.dry_run,
                                         youtube_cookies_browser=args.youtube_cookies_browser,
                                         browser_session=args.browser_session)
            try:
                result = service.fetch(
                    root,
                    fetch_request,
                    session,
                    site_config=site,
                    archive=archive if args.files_only else None,
                )
            except SessionRequired as exc:
                exc.solution = auth_solution(args, 'fetch')
                raise
            except KeyboardInterrupt as exc:
                raise Interrupted(solution='Interrupted; resume acquisition with:\n' + recovery_invocation(args, 'fetch')) from exc
            return result, EXIT_BY_OUTCOME.get(str(result.get('outcome') or 'failed'), 1)
        finally:
            if session is not None:
                session.close()

    if args.dry_run:
        return write()
    with CourseLock(root, operation='pull'):
        return write()


def change(root: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    """Record decisions or remove files under the writer lock unless previewing."""
    from . import course_service as service
    from .course_changes import decide_resources, remove_files
    from .course_lock import CourseLock

    def write(preview: bool) -> tuple[dict[str, Any], int]:
        if args.command == 'decide':
            return decide_resources(root, args.resource, args.decision, args.reason,
                                    snapshot=args.snapshot, dry_run=preview), 0
        return remove_files(root, args.paths, args.reason,
                            exclude_superseded=args.exclude_superseded, force=args.force,
                            snapshot=args.snapshot, dry_run=preview), 0

    if args.dry_run:
        return write(preview=True)
    service.ensure_writable(root)
    with CourseLock(root, operation=args.command):
        return write(preview=False)


def execute(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    command = args.command
    if getattr(args, 'youtube_cookies_browser', None) is not None:
        from .youtube_transcripts import validate_cookies_browser
        try:
            args.youtube_cookies_browser = validate_cookies_browser(args.youtube_cookies_browser)
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
    if command == 'status' and args.verify_cloud and not args.diff:
        raise UsageError('--verify-cloud requires --diff')
    origin = getattr(args, 'site', None)
    try:
        if origin:
            from .site_config import from_origin
            args.site = from_origin(origin)
        elif getattr(args, 'site_config', None):
            from .site_config import load_site_config
            args.site = load_site_config(args.site_config)
        else:
            args.site = None
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    # --root is argparse-required for every command.
    root = args.root.expanduser().resolve()
    if command == 'pull':
        return pull(root, args)
    if command == 'status':
        if args.diff:
            from .course_changes import change_diff
            return change_diff(root, verify_cloud=args.verify_cloud, site_config=args.site), 0
        from . import course_service as service
        return service.status(root, site_config=args.site), 0
    if command == 'get':
        from . import course_service as service
        return service.request_get(root, args.path, site_config=args.site), 0
    if command == 'validate':
        from . import course_service as service
        result = service.validate(root, site_config=args.site, deep=args.deep)
        pending = result.get('pending_attempts', result.get('prepared_attempts', 0))
        return result, 0 if result['ok'] else (3 if result['issues'] or pending else 1)
    if command == 'files':
        if args.limit < 1 or args.limit > 10000 or args.offset < 0:
            raise UsageError('--limit must be 1..10000 and --offset nonnegative')
        from .resource_store import Store
        with Store(root) as db:
            if args.format != 'paths':
                files, total = db.files_page(key=args.resource, offset=args.offset, limit=args.limit)
                end = args.offset + args.limit
                return {'files': files, 'total': total, 'next_offset': end if end < total else None}, 0
            files = db.files(key=args.resource)
        missing = sum(1 for f in files if not f['present'])
        if missing:
            print(f'{missing} registered file(s) missing on disk', file=sys.stderr)
        return {'files': files, 'total': len(files), 'next_offset': None}, 0
    return change(root, args)


def _common_flags(args: argparse.Namespace, argv: list[str]) -> None:
    if getattr(args, 'site', None) and not getattr(args, 'site_config', None):
        site = args.site.origin if hasattr(args.site, 'origin') else args.site
        argv.extend(['--site', site])
    for name in ('root', 'site_config', 'browser_session'):
        value = getattr(args, name, None)
        if value is not None:
            if name in ('root', 'site_config'):
                value = Path(value).expanduser().resolve()
            argv.extend(['--' + name.replace('_', '-'), str(value)])


def _pull_recovery(args: argparse.Namespace, phase: str) -> str:
    """Reproduce one interrupted pull phase without forcing successful files to refresh."""
    argv = [sys.executable, str(CLI_PATH), 'pull']
    if phase == 'fetch':
        argv.append('--files-only')
    elif args.pages_only:
        argv.append('--pages-only')
    if phase == 'capture' and args.course:
        argv.append(args.course)
    _common_flags(args, argv)
    if not args.pages_only:
        for name in ('kind', 'resource'):
            for value in getattr(args, name, None) or ():
                argv.extend(['--' + name, value])
        for name in ('url', 'out', 'youtube_cookies_browser'):
            value = getattr(args, name, None)
            if value is not None:
                argv.extend(['--' + name.replace('_', '-'), str(value)])
    if args.dry_run:
        argv.append('--dry-run')
    return shlex.join(argv)


def recovery_invocation(args: argparse.Namespace, phase: str | None = None) -> str:
    """Reproduce the interrupted command, omitting flags that would repeat completed work."""
    if args.command == 'pull':
        return _pull_recovery(args, phase or ('fetch' if args.files_only else 'capture'))
    argv = [sys.executable, str(CLI_PATH), args.command]
    if args.command == 'get':
        argv.append(args.path)
    elif args.command == 'decide':
        for value in args.resource:
            argv.extend(['--resource', value])
        argv.extend(['--decision', args.decision, '--reason', args.reason])
    elif args.command == 'rm':
        argv.extend(args.paths)
        argv.extend(['--reason', args.reason])
        for name in ('exclude_superseded', 'force'):
            if getattr(args, name, False):
                argv.append('--' + name.replace('_', '-'))
    if getattr(args, 'snapshot', None):
        argv.extend(['--snapshot', args.snapshot])
    _common_flags(args, argv)
    return shlex.join(argv)


def auth_solution(args: argparse.Namespace, phase: str | None = None) -> str:
    """Keep recovery choices here so callers need not infer acquisition phases."""
    if args.command != 'pull':
        return f'Restore authentication externally in the same browser cookie profile, then run:\n{recovery_invocation(args)}'
    phase = phase or ('fetch' if getattr(args, 'files_only', False) else 'capture')
    reuse = ('Valid completed files will be reused; --refresh is intentionally omitted.'
             if phase == 'fetch' else 'Interrupted metadata enumeration will restart.')
    return f'Restore authentication externally in the same browser cookie profile, then run:\n{recovery_invocation(args, phase)}\n{reuse}'


def error_context(exc: BaseException) -> tuple[str, dict[str, Any] | None, str | None]:
    """``(code, data, solution)`` a typed exception declares; builtins carry none."""
    if isinstance(exc, (AcquisitionError, UsageError, LockBusyError, Interrupted)):
        return exc.code or type(exc).__name__, exc.data, exc.solution
    return type(exc).__name__, None, None


def main(argv: list[str] | None = None) -> int:
    command = 'unknown'; args = None
    data: dict[str, Any] = {}
    try:
        args = build_parser().parse_args(argv)
        command = args.command
        data, code = execute(args)
        errors = [] if code == 0 else [{'code': f"{command}.{'blocked' if code == 3 else 'needs-action' if code == 4 else 'incomplete'}", 'message': 'Inspect data for blocked or failed items'}]
        if code == 1 and command == 'pull' and not args.pages_only:
            errors[0]['solution'] = ('Inspect data.results and data.gaps, repair the failed acquisition or review '
                                     'resource decisions, then rerun pull --files-only. Confirmed unavailable items '
                                     'still remain coverage gaps.')
        if code == 3 and command == 'pull' and not args.files_only:
            errors[0]['solution'] = ('Resolve data.crawl.reasons, restore authentication externally if needed, '
                                     'then rerun pull' + (' --pages-only' if args.pages_only else '')
                                     + '. The previous snapshot was preserved.')
        if data.get('outcome') == 'needs-action' and any(row.get('needs_action') for row in data.get('results', [])):
            errors = [{'code': 'blackboard.browser_session_required',
                       'message': 'Authentication is required; acquisition stopped.',
                       'solution': auth_solution(args, 'fetch')}]
    except KeyboardInterrupt as exc:
        _code, exc_data, solution = error_context(exc)
        solution = solution or ('Rerun the interrupted operation:\n' + recovery_invocation(args) if args else 'Rerun the requested command.')
        code, errors = 130, [{'code': 'interrupted', 'message': 'Operation interrupted', 'solution': solution}]
        data = exc_data or {}
    except Exception as exc:  # noqa: BLE001 - top-level CLI boundary maps any failure to a JSON error
        exc_code, exc_data, solution = error_context(exc)
        if isinstance(exc, LockBusyError): code = LOCK_CONFLICT_EXIT_CODE
        elif isinstance(exc, ArchiveIntegrityError): code = 3
        elif isinstance(exc, (UsageError, argparse.ArgumentError)): code = 2
        elif isinstance(exc, BrowserUnavailable): code = 4
        elif isinstance(exc, SessionRequired): code = 4 if exc.retryable else 1
        else: code = 1
        data = {'readiness': 'damaged', 'ready': False} if isinstance(exc, ArchiveIntegrityError) and command in ('status','validate') else {}
        if exc_data is not None:
            data = exc_data
        errors = [{'code': exc_code, 'message': redact_urls_for_error(str(exc))}]
        if solution:
            errors[0]['solution'] = solution
        if isinstance(exc, SessionRequired) and args is not None:
            errors[0]['solution'] = solution or auth_solution(args)
    payload = clean({'schema_version': 2, 'command': command, 'ok': code == 0,
                     'status': 'complete' if code == 0 else {3:'blocked',4:'needs-action',LOCK_CONFLICT_EXIT_CODE:'locked',130:'interrupted'}.get(code,'failed'),
                     'data': data, 'errors': [{k: v for k, v in e.items() if k != 'code'} for e in errors]})
    # The shared secret-key vocabulary treats a literal 'code' key as an
    # OAuth grant parameter; these codes are short machine taxonomy tokens,
    # not secrets, so they are re-attached after the envelope scrub.
    for entry, error in zip(payload['errors'], errors, strict=True):
        entry['code'] = error['code']
    envelope = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        if args and args.format == 'paths' and command == 'files' and code == 0:
            print('\n'.join(f['absolute_path'] for f in data['files'] if f['present']))
        elif args and args.format == 'data' and code == 0:
            print(json.dumps(payload['data'], ensure_ascii=False, indent=2))
        elif args and args.format in ('data', 'paths') and code != 0:
            print(envelope, file=sys.stderr)
        else:
            print(envelope)
        sys.stdout.flush()
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 141
    return code


if __name__ == '__main__':
    raise SystemExit(main())
