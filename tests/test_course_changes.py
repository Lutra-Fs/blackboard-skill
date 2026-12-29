from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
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
from blackboard.course_changes import ChangeStale, change_diff, decide_resources, remove_file
from blackboard.resource_store import Store, asset_id
from site_fixture import EXAMPLE_SITE
from blackboard.sync_models import Page, Attachment

URL = EXAMPLE_SITE.origin + '/bbcswebdav/xid-123_1'
PDF = b'%PDF-1.4\nexample\n%%EOF\n'
REASON = 'New file includes all old material'


class ChangeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.page = Page('_1_1', 'Week 1', None, None, 0, ['Week 1'],
                         EXAMPLE_SITE.origin + '/ultra/courses/_1_1/outline', 'Body',
                         [Attachment('reading.pdf', URL)], [], [], [])
        self.capture()
        self.key = asset_id('attachments', URL)

    def capture(self, page=None, errors=None):
        return svc.capture(self.root, '_1_1', None,
                           pages=[page or self.page], source_status={'rest': {'errors': errors or []}},
                           site_config=EXAMPLE_SITE)

    def register(self, path='old.pdf', body=PDF, url=URL):
        with Store(self.root, create=True) as db:
            key = db.asset('attachments', url)
            attempt = db.start(key, svc.status(self.root)['snapshot'])
            staged = self.root / ('stage-' + path)
            staged.write_bytes(body)
            db.prepare(attempt, [(staged, Path(path))])
            db.publish(attempt)
        return {'path': path, 'sha256': sha256_file(self.root / path)}

    def removal(self, url=URL):
        old = self.register()
        new = self.register('new.pdf', PDF + b'new', url)
        return old, new

    def remove(self, old, new=None, reason=REASON, **kwargs):
        if new is None:
            return remove_file(self.root, old['path'], old['sha256'], reason, **kwargs)
        return remove_file(self.root, old['path'], old['sha256'], reason,
                           replaced_by=new['path'], replaced_by_sha256=new['sha256'], **kwargs)

    def decide(self, decision, reason='Reviewed source evidence', key=None, **kwargs):
        return decide_resources(self.root, [key or self.key], decision, reason, **kwargs)

    def entry(self, old, new=None, reason=REASON):
        return {'old': old, 'new': new, 'action': 'remove_old', 'reason': reason}

    def state_bytes(self):
        return (self.root / '_blackboard/state.json').read_bytes()

    def invoke(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(argv + ['--root', str(self.root)])
        return code, json.loads(out.getvalue())

    def test_removed_commands_and_strict_flag_are_invalid(self):
        invalid = (['doctor'], ['diff'], ['accept'], ['ignore'], ['unignore'], ['defer'], ['undefer'],
                   ['change', 'apply'])
        for command in invalid:
            with self.subTest(command=command), self.assertRaises(UsageError):
                build_parser().parse_args(command + ['--root', str(self.root)])
        with self.assertRaises(UsageError):
            build_parser().parse_args(['validate', '--root', str(self.root), '--strict'])

    def test_change_cli_leaf_help_and_json_command(self):
        code, payload = self.invoke(['change', 'diff'])
        self.assertEqual(code, 0)
        self.assertEqual(payload['command'], 'change diff')
        self.assertIn('snapshot', payload['data'])
        for action in ('diff', 'decide', 'remove-file'):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exc:
                build_parser().parse_args(['change', action, '--help'])
            self.assertEqual(exc.exception.code, 0)

    def test_unavailable_is_offline_success_with_an_explicit_gap(self):
        with Store(self.root, create=True) as db:
            db.asset('attachments', URL)
            db.finish(db.start(self.key, 'snapshot'), 'failed', {'error': 'HTTP 404'})
        self.decide('unavailable')
        with patch.object(svc, 'Session', side_effect=AssertionError('must stay offline')):
            code, payload = self.invoke(['fetch', '--asset', self.key, '--refresh'])
        self.assertEqual(code, 0)
        self.assertEqual(payload['errors'], [])
        data = payload['data']
        self.assertFalse(data['coverage']['complete'])
        self.assertEqual(data['gaps'][0]['decision'], 'unavailable')
        self.assertEqual(data['gaps'][0]['last_error']['message'], 'HTTP 404')
        self.assertEqual(data['gaps'][0]['last_error']['error_code'], 'download.failed')
        self.assertEqual(data['gaps'][0]['source_pages'][0]['title'], 'Week 1')
        self.assertFalse(svc.validate(self.root)['ok'])

    def test_exclude_is_not_a_gap_and_fetch_restores_default(self):
        self.decide('exclude')
        data = svc.status(self.root)
        self.assertEqual(data['gaps'], [])
        self.assertEqual(data['excluded'][0]['asset_id'], self.key)
        self.assertTrue(svc.validate(self.root)['ok'])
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
                           SimpleNamespace(transport=lambda: (None, fetcher)))
        self.assertTrue(result['coverage']['complete'])
        self.assertEqual(fetcher.download.call_count, 1)

    def test_new_failure_is_partial_and_requires_decision(self):
        def fail(*args, **kwargs):
            raise OSError('network offline')
        result = svc.fetch(self.root, FetchRequest(kinds=('attachments',)),
                           SimpleNamespace(transport=lambda: (None, SimpleNamespace(download=fail))))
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
        self.assertIn('change diff', error.exception.solution)
        code, payload = self.invoke(['change', 'decide', '--asset', self.key, '--decision', 'exclude',
                                    '--reason', 'Reviewed', '--snapshot', 'stale'])
        self.assertEqual(code, 3)
        self.assertEqual(payload['errors'][0]['code'], 'blackboard.change_stale')
        self.assertIn('change diff', payload['errors'][0]['solution'])

    def test_pending_acquisition_blocks_decisions_before_writes(self):
        with Store(self.root, create=True) as db:
            db.asset('attachments', URL)
            db.start(self.key, 'snapshot')
        before = self.state_bytes()
        with self.assertRaises(ArchiveIntegrityError):
            self.decide('exclude')
        self.assertEqual(self.state_bytes(), before)

    def test_remove_old_updates_inventory_and_keeps_fetch_reusable(self):
        old, new = self.removal()
        result = self.remove(old, new)
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertTrue((self.root / 'new.pdf').exists())
        self.assertEqual(result['removed'], old)
        self.assertEqual(result['replaced_by'], new)
        self.assertEqual(result['completed'], [self.entry(old, new)])
        with Store(self.root) as db:
            self.assertEqual(db.reusable(self.key)['files'], ['new.pdf'])
            self.assertEqual([f['path'] for f in db.files()], ['new.pdf'])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_remove_dry_run_preserves_bytes(self):
        old, new = self.removal()
        before = self.state_bytes()
        result = self.remove(old, new, dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['removed'], old)
        self.assertEqual(result['replaced_by'], new)
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_edited_file_or_changed_replacement_rejects_removal(self):
        old, new = self.removal()
        for path in ('old.pdf', 'new.pdf'):
            original = (self.root / path).read_bytes()
            (self.root / path).write_bytes(original + b'annotation')
            before = self.state_bytes()
            with self.subTest(path=path), self.assertRaises(ChangeStale):
                self.remove(old, new)
            self.assertEqual(self.state_bytes(), before)
            (self.root / path).write_bytes(original)

    def test_path_escape_and_conflicting_replacement_are_rejected(self):
        old, new = self.removal()
        with self.assertRaises(UsageError):
            remove_file(self.root, '../old.pdf', old['sha256'], REASON)
        with self.assertRaises(UsageError):
            self.remove(old, old)
        with self.assertRaises(UsageError):
            remove_file(self.root, old['path'], old['sha256'], REASON, replaced_by=new['path'])
        with self.assertRaises(UsageError):
            remove_file(self.root, old['path'], old['sha256'], REASON, replaced_by_sha256=new['sha256'])
        with self.assertRaises(UsageError):
            remove_file(self.root, old['path'], 'NOT-A-HASH', REASON)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_cross_resource_replacement_requires_scope_decision(self):
        old = self.register()
        new = self.register('new.pdf', PDF + b'new', URL + '-replacement')
        with self.assertRaises(UsageError) as error:
            self.remove(old, new)
        self.assertIn('--exclude-superseded', str(error.exception))
        result = self.remove(old, new, exclude_superseded=True)
        self.assertEqual([row['asset_id'] for row in result['excluded_resources']], [self.key])
        self.assertEqual([row['asset_id'] for row in result['excluded']], [self.key])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_orphan_removal_of_active_resource_requires_exclude_superseded(self):
        old = self.register()
        with self.assertRaises(UsageError) as error:
            remove_file(self.root, old['path'], old['sha256'], 'Superseded by the new week')
        self.assertIn('--exclude-superseded', str(error.exception))
        result = remove_file(self.root, old['path'], old['sha256'], 'Superseded by the new week',
                             exclude_superseded=True)
        self.assertIsNone(result['replaced_by'])
        self.assertEqual([row['asset_id'] for row in result['excluded_resources']], [self.key])
        self.assertFalse((self.root / 'old.pdf').exists())

    def test_unlink_failure_reports_pending_and_fetch_recovers(self):
        old, new = self.removal()
        original_unlink = Path.unlink
        def fail_old(path, *args, **kwargs):
            if path == (self.root / 'old.pdf').resolve():
                raise OSError('permission denied')
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_old), self.assertRaises(OSError) as exc:
            self.remove(old, new)
        self.assertEqual(len(exc.exception.data['pending']), 1)
        self.assertIn('change remove-file', exc.exception.solution)
        self.assertNotIn('run fetch', exc.exception.solution)
        with Store(self.root) as db:
            self.assertEqual(len(db.cleanup_pending()), 1)
        with self.assertRaises(ArchiveIntegrityError):
            self.decide('fetch')
        # An excluded-only fetch must still settle pending file cleanup.
        with Store(self.root, create=True) as db:
            db.set_decision(self.key, 'exclude', 'Review complete', 'snapshot', kind='attachments', url=URL)
            db.save()
        svc.fetch(self.root, FetchRequest(assets=(self.key,)), None)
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
            self.remove(old, new)
        with patch.object(svc, 'Session', side_effect=AssertionError('Cleanup is offline')):
            result = self.remove(old, new)
        self.assertEqual(result['completed'], [self.entry(old, new)])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_failed_removal_reports_pending_and_rerun_reports_completed(self):
        old, new = self.removal()
        original_unlink = Path.unlink
        def fail_old(path, *args, **kwargs):
            if path == (self.root / 'old.pdf').resolve():
                raise OSError('deletion failed')
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_old), self.assertRaises(OSError) as exc:
            self.remove(old, new)
        self.assertEqual(exc.exception.data['completed'], [])
        self.assertEqual(exc.exception.data['pending'], [self.entry(old, new)])
        with patch.object(svc, 'Session', side_effect=AssertionError('Cleanup is offline')):
            result = self.remove(old, new)
        self.assertEqual(result['completed'], [self.entry(old, new)])
        self.assertEqual(result['pending'], [])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_remove_file_retry_settles_cleanup_without_acquiring_other_gaps(self):
        old, new = self.removal()
        original_unlink = Path.unlink
        def fail_old(path, *args, **kwargs):
            if path == (self.root / 'old.pdf').resolve():
                raise OSError('permission denied')
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_old), self.assertRaises(OSError) as exc:
            self.remove(old, new)
        self.assertIn('change remove-file', exc.exception.solution)
        self.assertNotIn('run fetch', exc.exception.solution)
        self.capture(replace(self.page, attachments=self.page.attachments + [Attachment('other.pdf', URL + '-other')]))
        with patch.object(svc, 'Session', side_effect=AssertionError('Cleanup is offline')):
            result = self.remove(old, new)
        self.assertEqual(result['completed'], [self.entry(old, new)])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertEqual(Store(self.root).cleanup_pending(), [])
        self.assertTrue(svc.status(self.root)['gaps'])

    def test_cleanup_retry_still_checks_reviewed_replacement(self):
        old, new = self.removal()
        with Store(self.root, create=True) as db:
            db.begin_cleanup([self.entry(old, new)])
        (self.root / 'new.pdf').write_bytes(PDF + b'changed replacement')
        before = self.state_bytes()
        with self.assertRaises(ChangeStale):
            self.remove(old, new)
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_unrelated_pending_cleanup_is_rejected(self):
        old, new = self.removal()
        with Store(self.root, create=True) as db:
            db.begin_cleanup([self.entry(old, new, 'Different review')])
        before = self.state_bytes()
        for kwargs in ({}, {'dry_run': True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ArchiveIntegrityError) as error:
                self.remove(old, new, **kwargs)
            self.assertIn('rerun the original change remove-file command', str(error.exception))
            self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_pending_cleanup_preview_matches_the_same_command(self):
        old, new = self.removal()
        with Store(self.root, create=True) as db:
            db.begin_cleanup([self.entry(old, new)])
        before = self.state_bytes()
        result = self.remove(old, new, dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['pending'], [])
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_remove_file_replay_after_completion_is_idempotent(self):
        old, new = self.removal()
        first = self.remove(old, new)
        self.assertEqual(first['completed'], [self.entry(old, new)])
        again = self.remove(old, new)
        self.assertEqual(again['completed'], [self.entry(old, new)])
        self.assertEqual(again['pending'], [])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertEqual(Store(self.root).cleanup_pending(), [])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_pending_cleanup_dry_run_is_blocked_and_does_not_recover(self):
        old, new = self.removal()
        with Store(self.root, create=True) as db:
            db.begin_cleanup([self.entry(old, new)])
        before = self.state_bytes()
        result = svc.fetch(self.root, FetchRequest(dry_run=True, kinds=('attachments',)), None)
        self.assertEqual(result['outcome'], 'blocked')
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_diff_unchanged_capture_and_invalid_cli_flags(self):
        self.capture()
        diff = change_diff(self.root)
        self.assertEqual(diff['pages']['changed_nodes'], [])
        self.assertEqual(diff['pages']['added_nodes'], [])
        self.assertEqual(diff['pages']['removed'], [])
        self.assertEqual(svc.status(self.root)['crawl']['diff']['changed_nodes'], [])
        code, payload = self.invoke(['change', 'decide', '--decision', 'exclude', '--reason', 'Reviewed'])
        self.assertEqual(code, 2)
        self.assertEqual(payload['errors'][0]['code'], 'invalid-input')
        code, payload = self.invoke(['change', 'remove-file', '--path', 'old.pdf',
                                    '--sha256', '0' * 64, '--reason', 'Reviewed', '--replaced-by', 'new.pdf'])
        self.assertEqual(code, 2)
        self.assertIn('--replaced-by and --replaced-by-sha256 must be supplied together',
                      payload['errors'][0]['message'])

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

    def test_orphan_file_removal_after_withdrawal_needs_no_replacement(self):
        old = self.register()
        self.capture(replace(self.page, attachments=[]))
        result = remove_file(self.root, old['path'], old['sha256'],
                             'Source withdrawn; v2 has no unique annotations')
        self.assertIsNone(result['replaced_by'])
        self.assertEqual(result['excluded_resources'], [])
        self.assertFalse((self.root / 'old.pdf').exists())
        self.assertEqual([f['path'] for f in Store(self.root).files()], [])
        self.assertTrue(svc.validate(self.root)['ok'])

    def test_decide_and_remove_report_updated_coverage(self):
        old, new = self.removal()
        result = self.remove(old, new)
        self.assertTrue(result['coverage']['complete'])
        self.assertEqual(result['gaps'], [])
        self.assertEqual(result['excluded'], [])
        self.capture(replace(self.page, attachments=self.page.attachments + [Attachment('other.pdf', URL + '-other')]))
        other = asset_id('attachments', URL + '-other')
        unavailable = decide_resources(self.root, [other], 'unavailable', 'Link is broken')
        self.assertFalse(unavailable['coverage']['complete'])
        self.assertEqual([row['asset_id'] for row in unavailable['gaps']], [other])
        excluded = decide_resources(self.root, [other], 'exclude', 'Outside requested scope')
        self.assertEqual(excluded['gaps'], [])
        self.assertEqual([row['asset_id'] for row in excluded['excluded']], [other])

    def test_legacy_ignore_and_defer_migrate_without_a_timer(self):
        self.register()
        state = json.loads(self.state_bytes())
        row = state['resources'][self.key]
        row['ignore'] = {'reason': 'Outside scope', 'snapshot': 'old', 'ignored_at': 'old'}
        row['defer'] = {'reason': 'Former temporary pause', 'until': '2099-01-01', 'source_fingerprint': 'obsolete'}
        path = self.root / '_blackboard/state.json'
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        with Store(self.root) as db:
            self.assertEqual(db.decision_info(self.key)['decision'], 'exclude')
        self.assertEqual(path.read_bytes(), before)
        self.decide('fetch')
        row = json.loads(self.state_bytes())['resources'][self.key]
        self.assertNotIn('ignore', row)
        self.assertNotIn('defer', row)
        self.assertEqual(row['previous_retry_note'], 'Former temporary pause')

    def test_legacy_defer_alone_is_fetch_not_unavailable(self):
        self.register()
        state = json.loads(self.state_bytes())
        state['resources'][self.key]['defer'] = {'reason': 'Earlier failure'}
        (self.root / '_blackboard/state.json').write_text(json.dumps(state))
        with Store(self.root) as db:
            self.assertIsNone(db.decision_info(self.key))

    def test_cli_decide_preview_has_no_state_changes(self):
        before = self.state_bytes()
        code, payload = self.invoke(['change', 'decide', '--asset', self.key, '--decision', 'exclude',
                                    '--reason', 'Reviewed', '--dry-run'])
        self.assertEqual(code, 0)
        self.assertEqual(payload['command'], 'change decide')
        self.assertTrue(payload['data']['dry_run'])
        self.assertEqual(self.state_bytes(), before)

    def test_cli_remove_file_preview_has_no_file_or_state_changes(self):
        old, new = self.removal()
        before = self.state_bytes()
        code, payload = self.invoke(['change', 'remove-file', '--path', old['path'], '--sha256', old['sha256'],
                                    '--replaced-by', new['path'], '--replaced-by-sha256', new['sha256'],
                                    '--reason', REASON, '--dry-run'])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload['command'], 'change remove-file')
        self.assertTrue(payload['data']['dry_run'])
        self.assertEqual(self.state_bytes(), before)
        self.assertTrue((self.root / 'old.pdf').exists())

    def test_remove_file_hashes_once_per_file_and_single_testzip(self):
        from blackboard import course_changes, resource_store

        def make_pptx(label: str) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w') as z:
                z.writestr('[Content_Types].xml', '<Types/>')
                z.writestr('ppt/presentation.xml', f'<presentation>{label}</presentation>')
            return buf.getvalue()

        old = self.register('old.pptx', make_pptx('v1'))
        new = self.register('new.pptx', make_pptx('v2'))

        sha_calls = 0
        zip_validate_calls = 0
        orig_validate_zip = resource_store._validate_zip_container

        def counted_sha256(path):
            nonlocal sha_calls
            sha_calls += 1
            return sha256_file(path)

        def counted_validate_zip(*args, **kwargs):
            nonlocal zip_validate_calls
            zip_validate_calls += 1
            return orig_validate_zip(*args, **kwargs)

        with (
            patch.object(course_changes, 'sha256_file', side_effect=counted_sha256),
            patch.object(resource_store, 'sha256_file', side_effect=counted_sha256),
            patch.object(resource_store, '_validate_zip_container', side_effect=counted_validate_zip),
        ):
            result = remove_file(self.root, old['path'], old['sha256'], 'Updated slides supersede old deck',
                                 replaced_by=new['path'], replaced_by_sha256=new['sha256'])

        self.assertEqual(len(result['completed']), 1)
        self.assertFalse((self.root / 'old.pptx').exists())
        self.assertTrue((self.root / 'new.pptx').exists())
        self.assertEqual(sha_calls, 2)
        self.assertEqual(zip_validate_calls, 1)


if __name__ == '__main__':
    unittest.main()
