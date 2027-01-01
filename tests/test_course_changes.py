from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from blackboard import course_service as svc
from blackboard.archive_io import ArchiveIntegrityError
from blackboard.cli import main, build_parser
from blackboard.cli_requests import FetchRequest, UsageError
from blackboard.content_rules import sha256_file
from blackboard import providers
from blackboard.course_changes import ChangeStale, change_diff, decide_resources, remove_files
from blackboard.resource_store import Store, resource_id
from site_fixture import EXAMPLE_SITE
from blackboard.sync_models import Page, Attachment

URL = EXAMPLE_SITE.origin + '/bbcswebdav/xid-123_1'
PDF = b'%PDF-1.4\nexample\n%%EOF\n'
REASON = 'New file includes all old material'


class ExpectedResourceIdsTests(unittest.TestCase):
    def test_planned_rows_plus_registered_dynamic_and_opt_in_kinds(self) -> None:
        planned = [{'resource_id': 'attachments:' + URL, 'kind': 'attachments'}]
        catalog = {row['resource_id']: row for row in planned}
        catalog.update({
            'panopto:https://example.com/Panopto/Pages/Viewer.aspx?id=1': {'kind': 'panopto'},
            'panopto-discovery:' + EXAMPLE_SITE.origin + '/ultra/courses/_1_1/outline': {'kind': 'panopto-discovery'},
            'grades:' + EXAMPLE_SITE.origin + '/webapps/gradebook': {'kind': 'grades'},
            'attachments:https://example.com/other.pdf': {'kind': 'attachments'},
        })
        self.assertEqual(providers.expected_resource_ids(planned, catalog), [
            'attachments:' + URL,
            'panopto:https://example.com/Panopto/Pages/Viewer.aspx?id=1',
            'panopto-discovery:' + EXAMPLE_SITE.origin + '/ultra/courses/_1_1/outline',
            'grades:' + EXAMPLE_SITE.origin + '/webapps/gradebook',
        ])
        self.assertEqual(providers.expected_resource_ids(planned, {row['resource_id']: row for row in planned}),
                         ['attachments:' + URL])


class ChangeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.page = Page('_1_1', 'Week 1', None, None, 0, ['Week 1'],
                         EXAMPLE_SITE.origin + '/ultra/courses/_1_1/outline', 'Body',
                         [Attachment('reading.pdf', URL)], [], [], [])
        self.capture()
        self.key = resource_id('attachments', URL)

    def capture(self, page=None, errors=None):
        return svc.capture(self.root, '_1_1', None,
                           pages=[page or self.page], source_status={'rest': {'errors': errors or []}},
                           site_config=EXAMPLE_SITE)

    def register(self, path='old.pdf', body=PDF, url=URL):
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', url)
            attempt = db.start(key, svc.status(self.root)['snapshot'])
            staged = self.root / ('stage-' + path)
            staged.write_bytes(body)
            db.prepare(attempt, [(staged, Path(path))])
            db.publish(attempt)
        return {'path': path, 'sha256': sha256_file(self.root / path)}

    def removal(self, url=URL):
        """Two files of one resource: removing either leaves the resource covered."""
        old = self.register()
        new = self.register('new.pdf', PDF + b'new', url)
        return old, new

    def remove(self, paths, reason=REASON, **kwargs):
        return remove_files(self.root, paths, reason, **kwargs)

    def decide(self, decision, reason='Reviewed source evidence', key=None, **kwargs):
        return decide_resources(self.root, [key or self.key], decision, reason, **kwargs)

    def entry(self, ref, reason=REASON, force=False):
        return {'old': ref, 'action': 'remove_old', 'reason': reason, 'force': force}

    def state_bytes(self):
        return (self.root / '_blackboard/state.json').read_bytes()

    def invoke(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(argv + ['--root', str(self.root)])
        return code, json.loads(out.getvalue())

    def test_removed_commands_and_strict_flag_are_invalid(self):
        invalid = (['doctor'], ['diff'], ['accept'], ['ignore'], ['unignore'], ['defer'], ['undefer'],
                   ['change'], ['change', 'apply'], ['capture'], ['sync'], ['fetch'], ['request'],
                   ['remove-file'], ['pull', '--pages-only', '--files-only'])
        for command in invalid:
            with self.subTest(command=command), self.assertRaises(UsageError):
                build_parser().parse_args(command + ['--root', str(self.root)])
        with self.assertRaises(UsageError):
            build_parser().parse_args(['validate', '--root', str(self.root), '--strict'])

    def test_status_diff_cli_and_leaf_help(self):
        code, payload = self.invoke(['status', '--diff'])
        self.assertEqual(code, 0)
        self.assertEqual(payload['command'], 'status')
        self.assertIn('snapshot', payload['data'])
        self.assertIn('pending_file_cleanup', payload['data'])
        for verb in ('pull', 'status', 'files', 'validate', 'decide', 'rm', 'get'):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exc:
                build_parser().parse_args([verb, '--help'])
            self.assertEqual(exc.exception.code, 0)

    def test_verify_cloud_requires_diff(self):
        code, payload = self.invoke(['status', '--verify-cloud'])
        self.assertEqual(code, 2)
        self.assertEqual(payload['errors'][0]['message'], '--verify-cloud requires --diff')
        code, payload = self.invoke(['status', '--diff', '--verify-cloud'])
        self.assertEqual(code, 0, payload)

    def test_unavailable_is_offline_success_with_an_explicit_gap(self):
        with Store(self.root, create=True) as db:
            db.resource('attachments', URL)
            db.finish(db.start(self.key, 'snapshot'), 'failed', {'error': 'HTTP 404'})
        self.decide('unavailable')
        with patch.object(svc, 'Session', side_effect=AssertionError('must stay offline')):
            code, payload = self.invoke(['pull', '--files-only', '--resource', self.key, '--refresh'])
        self.assertEqual(code, 0)
        self.assertEqual(payload['errors'], [])
        data = payload['data']
        self.assertFalse(data['coverage']['complete'])
        self.assertEqual(data['gaps'][0]['decision'], 'unavailable')
        self.assertEqual(data['gaps'][0]['last_error']['message'], 'HTTP 404')
        self.assertEqual(data['gaps'][0]['last_error']['error_code'], 'download.failed')
        self.assertEqual(data['gaps'][0]['source_pages'][0]['title'], 'Week 1')
        self.assertFalse(svc.validate(self.root)['ok'])

    def test_exclude_is_not_a_gap_and_decide_fetch_restores_default(self):
        self.decide('exclude')
        data = svc.status(self.root)
        self.assertEqual(data['gaps'], [])
        self.assertEqual(data['excluded'][0]['resource_id'], self.key)
        self.assertTrue(svc.validate(self.root)['ok'])
        with Store(self.root) as db:
            self.assertEqual([run['command'] for run in db.runs()], ['capture', 'decide'])
        self.decide('fetch')
        self.assertEqual(svc.status(self.root)['gaps'][0]['decision'], 'fetch')
        self.assertFalse(svc.validate(self.root)['ok'])

    def test_decisions_preserve_files_and_acquisition_facts(self):
        self.register()
        before = json.loads(self.state_bytes())['resources'][self.key]
        for decision in ('exclude', 'unavailable', 'fetch'):
            self.decide(decision)
            row = json.loads(self.state_bytes())['resources'][self.key]
            self.assertEqual(row['files'], before['files'])
            self.assertEqual(row['success'], before['success'])
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_fetch_decision_retries_only_on_a_later_fetch(self):
        self.decide('unavailable')
        with patch.object(svc, 'Session', side_effect=AssertionError('decide is offline')):
            self.decide('fetch')
        def download(url, dest, **kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF)
            return SimpleNamespace(content_disposition=None, effective_url=url)
        fetcher = SimpleNamespace(download=MagicMock(side_effect=download))
        result = svc.fetch(self.root, FetchRequest(kinds=('attachments',)),
                           SimpleNamespace(fetcher=fetcher, cookies=MagicMock()))
        self.assertTrue(result['coverage']['complete'])
        self.assertEqual(fetcher.download.call_count, 1)

    def test_new_failure_is_partial_and_requires_decision(self):
        def fail(*args, **kwargs):
            raise OSError('network offline')
        result = svc.fetch(self.root, FetchRequest(kinds=('attachments',)),
                           SimpleNamespace(fetcher=SimpleNamespace(download=fail), cookies=MagicMock()))
        self.assertEqual(result['outcome'], 'partial')
        self.assertEqual(result['gaps'][0]['decision'], 'fetch')

    def test_decide_dry_run_and_invalid_decisions_write_nothing(self):
        before = self.state_bytes()
        result = self.decide('exclude', dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertEqual(self.state_bytes(), before)
        invalid = (
            ([self.key], 'later', 'Reviewed'),
            ([self.key, self.key], 'exclude', 'Reviewed'),
            ([], 'exclude', 'Reviewed'),
            (['attachments:missing'], 'exclude', 'Reviewed'),
            ([self.key], 'exclude', ''),
        )
        for keys, decision, reason in invalid:
            with self.subTest(keys=keys, decision=decision), self.assertRaises(UsageError):
                decide_resources(self.root, keys, decision, reason)
            self.assertEqual(self.state_bytes(), before)

    def test_stale_snapshot_is_actionable(self):
        self.capture(replace(self.page, body_text='Teacher revision'))
        with self.assertRaises(ChangeStale) as error:
            self.decide('exclude', snapshot='stale')
        self.assertIn('status --diff', error.exception.solution)
        code, payload = self.invoke(['decide', '--resource', self.key, '--decision', 'exclude',
                                    '--reason', 'Reviewed', '--snapshot', 'stale'])
        self.assertEqual(code, 3)
        self.assertEqual(payload['errors'][0]['code'], 'blackboard.change_stale')
        self.assertIn('status --diff', payload['errors'][0]['solution'])

    def test_pending_acquisition_blocks_decisions_before_writes(self):
        with Store(self.root, create=True) as db:
            db.resource('attachments', URL)
            db.start(self.key, 'snapshot')
        before = self.state_bytes()
        with self.assertRaises(ArchiveIntegrityError):
            self.decide('exclude')
        self.assertEqual(self.state_bytes(), before)

    def test_rm_updates_inventory_and_keeps_fetch_reusable(self):
        old, new = self.removal()
        result = self.remove(['old.pdf'])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertTrue((self.root / 'new.pdf').exists())
        self.assertEqual(result['removed'], [old])
        self.assertEqual(result['completed'], [self.entry(old)])
        self.assertEqual(result['pending'], [])
        self.assertNotIn('replaced_by', result)
        with Store(self.root) as db:
            self.assertEqual(db.reusable(self.key)['files'], ['new.pdf'])
            self.assertEqual([f['path'] for f in db.files()], ['new.pdf'])
            self.assertEqual([run['command'] for run in db.runs()], ['capture', 'rm'])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_rm_dry_run_preserves_bytes(self):
        old, new = self.removal()
        before = self.state_bytes()
        result = self.remove(['old.pdf'], dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['removed'], [old])
        self.assertEqual(result['completed'], [])
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_rm_rejects_locally_modified_file_unless_forced(self):
        old, new = self.removal()
        (self.root / 'old.pdf').write_bytes(PDF + b'annotation')
        edited = {'path': 'old.pdf', 'sha256': sha256_file(self.root / 'old.pdf')}
        before = self.state_bytes()
        with self.assertRaises(ChangeStale) as error:
            self.remove(['old.pdf'])
        self.assertIn('local modifications', str(error.exception))
        self.assertIn('--force', str(error.exception))
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())
        result = self.remove(['old.pdf'], force=True)
        self.assertEqual(result['completed'], [self.entry(edited, force=True)])
        self.assertEqual(result['removed'], [edited])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertTrue((self.root / 'new.pdf').exists())
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_rm_rejects_path_escape_duplicates_and_unregistered(self):
        self.register()
        for paths in ([], ['../old.pdf'], ['/etc/passwd'], ['old.pdf', './old.pdf'], ['nosuch.pdf'], ['.']):
            with self.subTest(paths=paths), self.assertRaises(UsageError):
                self.remove(paths)
        self.assertTrue((self.root / 'old.pdf').exists())
        self.assertEqual(Store(self.root).cleanup_pending(), [])

    def test_rm_rejects_missing_file_and_symlink(self):
        self.register()
        (self.root / 'old.pdf').unlink()
        with self.assertRaises(ChangeStale) as error:
            self.remove(['old.pdf'])
        self.assertIn('missing on disk', str(error.exception))
        link = self.root / 'old.pdf'
        link.symlink_to(self.root / 'nosuch-target.pdf')
        with self.assertRaises(ArchiveIntegrityError):
            self.remove(['old.pdf'])

    def test_same_resource_multi_file_removal_needs_no_exclusion(self):
        first = self.register('a.pdf')
        second = self.register('b.pdf', PDF + b'b')
        keep = self.register('c.pdf', PDF + b'c')
        result = self.remove(['a.pdf', 'b.pdf'])
        self.assertEqual(result['removed'], [first, second])
        self.assertEqual(result['excluded_resources'], [])
        self.assertEqual(result['completed'], [self.entry(first), self.entry(second)])
        self.assertFalse((self.root / 'a.pdf').exists())
        self.assertFalse((self.root / 'b.pdf').exists())
        self.assertTrue((self.root / 'c.pdf').exists())
        with Store(self.root) as db:
            self.assertEqual(db.reusable(self.key)['files'], ['c.pdf'])
            self.assertEqual(db.cleanup_pending(), [])
        self.assertTrue(svc.validate(self.root)['ok'])
        self.assertEqual(keep['path'], 'c.pdf')

    def test_last_file_of_active_resource_requires_exclude_superseded(self):
        self.register()
        with self.assertRaises(UsageError) as error:
            self.remove(['old.pdf'])
        self.assertIn('--exclude-superseded', str(error.exception))
        self.assertIn(self.key, str(error.exception))
        self.assertTrue((self.root / 'old.pdf').exists())
        result = self.remove(['old.pdf'], exclude_superseded=True)
        self.assertEqual(result['excluded_resources'], [{'resource_id': self.key, 'decision': 'exclude', 'reason': REASON}])
        self.assertEqual([row['resource_id'] for row in result['excluded']], [self.key])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_multi_path_last_file_exclusion_is_atomic(self):
        self.capture(replace(self.page, attachments=[Attachment('a.pdf', URL), Attachment('b.pdf', URL + '-other')]))
        first = self.register('a.pdf')
        second = self.register('b.pdf', PDF + b'b', URL + '-other')
        other = resource_id('attachments', URL + '-other')
        with self.assertRaises(UsageError) as error:
            self.remove(['a.pdf', 'b.pdf'])
        self.assertIn(self.key, str(error.exception))
        self.assertIn(other, str(error.exception))
        self.assertTrue((self.root / 'a.pdf').exists())
        self.assertTrue((self.root / 'b.pdf').exists())
        result = self.remove(['a.pdf', 'b.pdf'], exclude_superseded=True)
        self.assertEqual([row['resource_id'] for row in result['excluded_resources']], sorted([self.key, other]))
        self.assertEqual(result['completed'], [self.entry(first), self.entry(second)])
        self.assertFalse((self.root / 'a.pdf').exists())
        self.assertFalse((self.root / 'b.pdf').exists())
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_unlink_failure_reports_pending_and_fetch_recovers(self):
        old, new = self.removal()
        original_unlink = Path.unlink
        def fail_old(path, *args, **kwargs):
            if path == (self.root / 'old.pdf').resolve():
                raise OSError('permission denied')
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_old), self.assertRaises(OSError) as exc:
            self.remove(['old.pdf'])
        self.assertEqual(len(exc.exception.data['pending']), 1)
        self.assertEqual(exc.exception.data['completed'], [])
        self.assertIn(' rm ', exc.exception.solution)
        self.assertIn('--reason', exc.exception.solution)
        self.assertNotIn('run fetch', exc.exception.solution)
        with Store(self.root) as db:
            self.assertEqual(len(db.cleanup_pending()), 1)
        with self.assertRaises(ArchiveIntegrityError):
            self.decide('fetch')
        # An excluded-only fetch must still settle pending file cleanup.
        with Store(self.root, create=True) as db:
            db.set_decision(self.key, 'exclude', 'Review complete', 'snapshot', kind='attachments', url=URL)
            db.save()
        svc.fetch(self.root, FetchRequest(resources=(self.key,)), None)
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_crash_after_unlink_before_state_save_is_recoverable(self):
        old, new = self.removal()
        original_save = Store.save
        def fail_after_unlink(db):
            if not (self.root / 'old.pdf').exists():
                raise OSError('state write interrupted')
            original_save(db)
        with patch.object(Store, 'save', fail_after_unlink), self.assertRaises(OSError):
            self.remove(['old.pdf'])
        with patch.object(svc, 'Session', side_effect=AssertionError('Cleanup is offline')):
            result = self.remove(['old.pdf'])
        self.assertEqual(result['completed'], [self.entry(old)])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_failed_removal_reports_pending_and_rerun_reports_completed(self):
        old, new = self.removal()
        original_unlink = Path.unlink
        def fail_old(path, *args, **kwargs):
            if path == (self.root / 'old.pdf').resolve():
                raise OSError('deletion failed')
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_old), self.assertRaises(OSError) as exc:
            self.remove(['old.pdf'])
        self.assertEqual(exc.exception.data['completed'], [])
        self.assertEqual(exc.exception.data['pending'], [self.entry(old)])
        with patch.object(svc, 'Session', side_effect=AssertionError('Cleanup is offline')):
            result = self.remove(['old.pdf'])
        self.assertEqual(result['completed'], [self.entry(old)])
        self.assertEqual(result['pending'], [])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_rm_retry_settles_cleanup_without_acquiring_other_gaps(self):
        old, new = self.removal()
        original_unlink = Path.unlink
        def fail_old(path, *args, **kwargs):
            if path == (self.root / 'old.pdf').resolve():
                raise OSError('permission denied')
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_old), self.assertRaises(OSError) as exc:
            self.remove(['old.pdf'])
        self.assertIn(' rm ', exc.exception.solution)
        self.assertNotIn('run fetch', exc.exception.solution)
        self.capture(replace(self.page, attachments=self.page.attachments + [Attachment('other.pdf', URL + '-other')]))
        with patch.object(svc, 'Session', side_effect=AssertionError('Cleanup is offline')):
            result = self.remove(['old.pdf'])
        self.assertEqual(result['completed'], [self.entry(old)])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertEqual(Store(self.root).cleanup_pending(), [])
        self.assertTrue(svc.status(self.root)['gaps'])

    def test_unrelated_pending_cleanup_is_rejected(self):
        old, new = self.removal()
        with Store(self.root, create=True) as db:
            db.begin_cleanup([self.entry(new, 'Different review')])
        before = self.state_bytes()
        for kwargs in ({}, {'dry_run': True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ArchiveIntegrityError) as error:
                self.remove(['old.pdf'], **kwargs)
            self.assertIn('rerun the original rm command', str(error.exception))
            self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_related_pending_cleanup_preview_matches_the_same_command(self):
        old, new = self.removal()
        with Store(self.root, create=True) as db:
            db.begin_cleanup([self.entry(old)])
        before = self.state_bytes()
        result = self.remove(['old.pdf'], dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['pending'], [])
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())
        settled = self.remove(['old.pdf'])
        self.assertEqual(settled['completed'], [self.entry(old)])
        self.assertEqual(Store(self.root).cleanup_pending(), [])

    def test_rm_replay_after_completion_is_idempotent(self):
        old, new = self.removal()
        first = self.remove(['old.pdf'])
        self.assertEqual(first['completed'], [self.entry(old)])
        again = self.remove(['old.pdf'])
        self.assertEqual(again['completed'], [self.entry(old)])
        self.assertEqual(again['pending'], [])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertEqual(Store(self.root).cleanup_pending(), [])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_pending_cleanup_dry_run_is_blocked_and_does_not_recover(self):
        old, new = self.removal()
        with Store(self.root, create=True) as db:
            db.begin_cleanup([self.entry(old)])
        before = self.state_bytes()
        result = svc.fetch(self.root, FetchRequest(dry_run=True, kinds=('attachments',)), None)
        self.assertEqual(result['outcome'], 'blocked')
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_diff_unchanged_and_invalid_cli_flags(self):
        self.capture()
        diff = change_diff(self.root)
        self.assertEqual(diff['pages']['changed_nodes'], [])
        self.assertEqual(diff['pages']['added_nodes'], [])
        self.assertEqual(diff['pages']['removed'], [])
        self.assertEqual(svc.status(self.root)['crawl']['diff']['changed_nodes'], [])
        invalid = (
            (['decide', '--decision', 'exclude', '--reason', 'Reviewed'], 'invalid-input'),
            (['rm', 'nosuch.pdf', '--reason', 'Reviewed'], 'invalid-input'),
            (['rm', '--reason', 'Reviewed'], 'invalid-input'),
            (['decide', '--site', EXAMPLE_SITE.origin, '--resource', self.key, '--decision', 'exclude', '--reason', 'r'],
             'invalid-input'),
            (['pull', '--pages-only', '--kind', 'attachments', '_1_1'], 'invalid-input'),
            (['pull', '--files-only', '_1_1'], 'invalid-input'),
            (['pull', '_1_1', '--url', URL], 'invalid-input'),
            (['pull', '_1_1', '--url', URL, '--out', 'x.pdf', '--resource', self.key], 'invalid-input'),
        )
        for argv, code_name in invalid:
            with self.subTest(argv=argv):
                code, payload = self.invoke(argv)
                self.assertEqual(code, 2, payload)
                self.assertEqual(payload['errors'][0]['code'], code_name)

    def test_diff_reports_body_changes_local_edits_and_real_files(self):
        before = svc.status(self.root)['snapshot']
        self.register()
        (self.root / 'old.pdf').write_bytes(PDF + b'local note')
        self.capture(replace(self.page, body_text='Updated body'))
        diff = change_diff(self.root)
        self.assertEqual(diff['before_snapshot'], before)
        self.assertEqual(diff['pages']['changed_nodes'][0]['id'], '_1_1')
        self.assertTrue(diff['files'][0]['locally_modified'])
        self.assertTrue((self.root / diff['source_pages'][0]['path']).exists())

    def test_complete_withdrawal_preserves_registered_file(self):
        self.register()
        self.capture(replace(self.page, attachments=[]))
        self.assertTrue((self.root / 'old.pdf').exists())
        self.assertTrue(change_diff(self.root)['pages']['removed'])

    def test_orphan_file_removal_after_withdrawal_needs_no_exclusion(self):
        self.register()
        self.capture(replace(self.page, attachments=[]))
        result = self.remove(['old.pdf'], 'Source withdrawn; v2 has no unique annotations')
        self.assertEqual(result['excluded_resources'], [])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertEqual([f['path'] for f in Store(self.root).files()], [])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_decide_and_rm_report_updated_coverage(self):
        old, new = self.removal()
        result = self.remove(['old.pdf'])
        self.assertTrue(result['coverage']['complete'])
        self.assertEqual(result['gaps'], [])
        self.assertEqual(result['excluded'], [])
        self.capture(replace(self.page, attachments=self.page.attachments + [Attachment('other.pdf', URL + '-other')]))
        other = resource_id('attachments', URL + '-other')
        unavailable = decide_resources(self.root, [other], 'unavailable', 'Link is broken')
        self.assertFalse(unavailable['coverage']['complete'])
        self.assertEqual([row['resource_id'] for row in unavailable['gaps']], [other])
        excluded = decide_resources(self.root, [other], 'exclude', 'Outside requested scope')
        self.assertEqual(excluded['gaps'], [])
        self.assertEqual([row['resource_id'] for row in excluded['excluded']], [other])

    def test_store_rejects_unmigrated_legacy_ignore_and_defer_with_hint(self):
        self.register()
        for field, value in (
            ('ignore', {'reason': 'Outside scope', 'snapshot': 'old'}),
            ('defer', {'reason': 'Former temporary pause'}),
        ):
            with self.subTest(field=field):
                state = json.loads(self.state_bytes())
                state['resources'][self.key][field] = value
                path = self.root / '_blackboard/state.json'
                path.write_text(json.dumps(state))
                with self.assertRaises(ArchiveIntegrityError) as ctx:
                    Store(self.root)
                self.assertIn('scripts/migrate_archive.py', str(ctx.exception))
                state['resources'][self.key].pop(field, None)
                path.write_text(json.dumps(state))

    def test_store_rejects_legacy_file_cleanup_new_field_with_hint(self):
        old = self.register()
        state = json.loads(self.state_bytes())
        state['file_cleanup'] = [{**self.entry(old), 'new': {'path': 'other.pdf', 'sha256': old['sha256']}}]
        (self.root / '_blackboard/state.json').write_text(json.dumps(state))
        with self.assertRaises(ArchiveIntegrityError) as ctx:
            Store(self.root)
        self.assertIn('scripts/migrate_archive.py', str(ctx.exception))

    def test_cleanup_entry_rejects_non_bool_force(self):
        old = self.register()
        state = json.loads(self.state_bytes())
        state['file_cleanup'] = [self.entry(old, force='yes')]
        (self.root / '_blackboard/state.json').write_text(json.dumps(state))
        with self.assertRaises(ArchiveIntegrityError):
            Store(self.root)

    def test_cli_decide_preview_has_no_state_changes(self):
        before = self.state_bytes()
        code, payload = self.invoke(['decide', '--resource', self.key, '--decision', 'exclude',
                                    '--reason', 'Reviewed', '--dry-run'])
        self.assertEqual(code, 0)
        self.assertEqual(payload['command'], 'decide')
        self.assertTrue(payload['data']['dry_run'])
        self.assertEqual(self.state_bytes(), before)

    def test_cli_rm_preview_and_force_have_the_documented_effect(self):
        old, new = self.removal()
        before = self.state_bytes()
        code, payload = self.invoke(['rm', 'old.pdf', '--reason', REASON, '--dry-run'])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload['command'], 'rm')
        self.assertTrue(payload['data']['dry_run'])
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())
        (self.root / 'old.pdf').write_bytes(PDF + b'edited')
        code, payload = self.invoke(['rm', 'old.pdf', '--reason', REASON])
        self.assertEqual(code, 3)
        self.assertEqual(payload['errors'][0]['code'], 'blackboard.change_stale')
        self.assertIn('--force', payload['errors'][0]['message'])
        self.assertTrue((self.root / 'old.pdf').exists())
        code, payload = self.invoke(['rm', 'old.pdf', 'new.pdf', '--reason', REASON, '--force'])
        self.assertEqual(code, 2)
        self.assertIn('--exclude-superseded', payload['errors'][0]['message'])
        code, payload = self.invoke(['rm', 'old.pdf', 'new.pdf', '--reason', REASON, '--force', '--exclude-superseded'])
        self.assertEqual(code, 0, payload)
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertFalse((self.root / 'new.pdf').exists())
        self.assertEqual([row['resource_id'] for row in payload['data']['excluded_resources']], [self.key])

    def test_rm_hashes_once_per_file(self):
        from blackboard import course_changes, resource_store

        first = self.register('a.pdf', PDF + b'a')
        second = self.register('b.pdf', PDF + b'b')
        self.register('c.pdf', PDF + b'c')
        sha_calls = 0

        def counted_sha256(path):
            nonlocal sha_calls
            sha_calls += 1
            return sha256_file(path)

        with (
            patch.object(course_changes, 'sha256_file', side_effect=counted_sha256),
            patch.object(resource_store, 'sha256_file', side_effect=counted_sha256),
        ):
            result = self.remove(['a.pdf', 'b.pdf'])

        self.assertEqual(result['completed'], [self.entry(first), self.entry(second)])
        self.assertFalse((self.root / 'a.pdf').exists())
        self.assertFalse((self.root / 'b.pdf').exists())
        self.assertEqual(sha_calls, 2)

    def test_status_and_status_diff_accept_site_and_reject_origin_mismatch(self):
        self.capture()
        tree_path = self.root / '_blackboard/course-tree.json'
        tree = json.loads(tree_path.read_text())
        tree.pop('site_config', None)
        tree.pop('site_origin', None)
        tree_path.write_text(json.dumps(tree))

        code, payload = self.invoke(['status'])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload['data']['readiness'], 'site-config-required')

        code, payload = self.invoke(['status', '--site', EXAMPLE_SITE.origin])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload['data']['readiness'], 'partial')

        code, payload = self.invoke(['status', '--diff', '--site', EXAMPLE_SITE.origin])
        self.assertEqual(code, 0, payload)
        self.assertIn('snapshot', payload['data'])

        self.capture()
        for argv in (['status', '--site', 'https://other.example.edu'],
                     ['status', '--diff', '--site', 'https://other.example.edu']):
            with self.subTest(argv=argv):
                code, payload = self.invoke(argv)
                self.assertEqual(code, 3, payload)
                self.assertIn('does not match', payload['errors'][0]['message'])

    def test_rm_newer_version_keeps_earlier_registered_file_covered(self):
        old, new = self.removal()
        result = self.remove(['new.pdf'], 'Keep the earlier complete copy')
        self.assertEqual(result['completed'], [self.entry(new, reason='Keep the earlier complete copy')])
        self.assertEqual(result['excluded_resources'], [])
        self.assertTrue(result['coverage']['complete'])
        self.assertEqual(result['gaps'], [])
        self.assertTrue((self.root / 'old.pdf').exists())
        self.assertFalse((self.root / 'new.pdf').exists())
        with Store(self.root) as db:
            reusable = db.reusable(self.key)
            self.assertIsNotNone(reusable)
            self.assertEqual(reusable['files'], [old['path']])
        self.assertTrue(svc.validate(self.root)['ok'])


if __name__ == '__main__':
    unittest.main()
