from __future__ import annotations
import contextlib
import httpx
import io
import json
import shlex
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import patch, MagicMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from blackboard import course_service as svc
from blackboard.providers import AttachmentPlan, plan_unique_attachments
from site_fixture import EXAMPLE_SITE
from blackboard import providers
from blackboard.cli_requests import FetchRequest  # noqa: E402
from blackboard.archive_io import ArchiveIntegrityError
from blackboard.cli import main
from blackboard import resource_store
from blackboard.resource_store import Store, resource_id, file_evidence
from blackboard.safe_fetch import FetchError, HttpFetcher
from http_fixture import ScriptedTransport, mock_response
from blackboard.sync_models import Page, Attachment

URL = 'https://learn.example.edu/bbcswebdav/xid-123_1'
PDF = b'%PDF-1.4\nexample\n%%EOF\n'

def page(id='_1_1', attachments=True):
    return Page(id, 'Week 1', None, None, 0, ['Week 1'], 'https://learn.example.edu/ultra/courses/_1_1/outline',
                'Source evidence', [Attachment('reading.pdf', URL, original_filename='reading.pdf')] if attachments else [], [], [], [])

def args(**kw):
    fields = {'dry_run':False,'kinds':('attachments',),'resources':None,'url':None,'out':None,'refresh':False,**kw}
    if 'kind' in fields: fields['kinds'] = tuple(fields.pop('kind'))
    if 'resource' in fields:
        resource = fields.pop('resource')
        fields['resources'] = tuple(resource) if resource else None
    return FetchRequest(**fields)

class CourseTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name)
    def tearDown(self): self.temp.cleanup()
    def test_materialize_outcome_requires_actual_failures_for_needs_action(self):
        from blackboard.browser_backend import SessionRequired

        def downloaded(stage):
            (stage / 'ok.pdf').write_bytes(PDF)
            return {'status': 'downloaded'}

        def failed(_stage):
            return {'status': 'failed', 'reason': 'nope'}

        def sign_in(_stage):
            raise SessionRequired('sign in required')

        cases = [([], 'complete'),
                 ([downloaded], 'complete'),
                 ([failed], 'partial'),
                 ([failed, sign_in], 'needs-action')]
        original_root = self.root
        for callbacks, expected in cases:
            with self.subTest(expected=expected, callbacks=len(callbacks)):
                temp = tempfile.TemporaryDirectory()
                self.addCleanup(temp.cleanup)
                self.root = Path(temp.name)
                urls = [URL.replace('123_1', f'{i}_1') for i in range(len(callbacks))]
                attachments = [Attachment(f'doc_{i}.pdf', url, original_filename=f'doc_{i}.pdf')
                               for i, url in enumerate(urls)]
                self.capture([replace(page(), attachments=attachments)])
                by_url = dict(zip(urls, callbacks, strict=True))
                session = SimpleNamespace(transport=lambda: (None, None))
                with patch.object(providers.AttachmentsProvider, 'build',
                                  lambda self, ctx, resource, _by_url=by_url: _by_url[resource['url']]):
                    result = svc.fetch(self.root, args(), session)
                self.assertEqual(result['outcome'], expected)
                self.assertEqual(result['complete'], expected == 'complete')
        self.root = original_root

    def test_external_command_failure_finishes_resource_instead_of_aborting(self):
        from blackboard.runtime import CommandExecutionError
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('youtube', 'https://www.youtube.com/watch?v=abc123')
            with db.acquisition(key, 'snapshot') as acq:
                raise CommandExecutionError('ERROR: upstream extractor failed')
            self.assertEqual(acq.outcome['status'], 'failed')
            self.assertIn('upstream extractor failed', acq.outcome['error'])
            self.assertEqual(db.attempts()[0]['status'], 'failed')

    def test_sync_keeps_blocked_candidate_visible_and_stops_fetch(self):
        self.capture()
        blocked = {'snapshot': 'candidate-id', 'published': False, 'outcome': 'blocked'}
        output = io.StringIO()
        with patch.object(svc, 'Session'), patch.object(svc, 'capture', return_value=blocked), \
                patch.object(svc, 'fetch', side_effect=AssertionError('blocked capture must stop fetch')) as fetch, \
                contextlib.redirect_stdout(output):
            code = main(['pull', '_1_1', '--root', str(self.root)])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(output.getvalue())['data']['snapshot'], 'candidate-id')
        fetch.assert_not_called()
    def capture(self, pages=None, errors=None):
        return svc.capture(self.root, '_1_1', None, pages=pages or [page()], source_status={'rest': {'errors':errors or []}}, site_config=EXAMPLE_SITE)
    def preview(self, flags, pages, rest_status):
        before = {str(p.relative_to(self.root)): p.read_bytes()
                  for p in self.root.rglob('*') if p.is_file()}
        crawler = MagicMock(rest_status=rest_status)
        crawler.crawl.return_value = pages
        session = MagicMock()
        session.transport.return_value = (None, None)
        output = io.StringIO()
        with patch.object(svc, 'Session', return_value=session), patch.object(svc, 'RestCrawler', return_value=crawler), \
                patch.object(svc, 'fetch') as fetch, contextlib.redirect_stdout(output):
            code = main([*flags, '_1_1', '--site', EXAMPLE_SITE.origin, '--root', str(self.root), '--dry-run'])
        fetch.assert_not_called()
        after = {str(p.relative_to(self.root)): p.read_bytes()
                 for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(after, before)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload['data']['dry_run'])
        self.assertIn('crawl', payload['data'])
        return code, payload

    def test_capture_and_sync_dry_run_complete_is_success(self):
        for flags in (['pull'], ['pull', '--pages-only']):
            with self.subTest(flags=flags):
                code, payload = self.preview(flags, [page()], {'errors': []})
                self.assertEqual(code, 0)
                self.assertTrue(payload['ok'])
                self.assertEqual(payload['data']['outcome'], 'complete')
                self.assertTrue(payload['data']['dry_run'])
                self.assertFalse(payload['data']['published'])
                self.assertFalse((self.root / '_blackboard').exists())

    def test_capture_and_sync_dry_run_incomplete_stays_blocked(self):
        cases = [([], {}, 'no-pages'),
                 ([page()], {'errors': [{'error': 'fixture failure'}]}, 'rest-errors'),
                 ([page()], {'pagination_truncated': True}, 'rest-pagination-truncated')]
        for flags in (['pull'], ['pull', '--pages-only']):
            for pages, rest_status, reason in cases:
                with self.subTest(flags=flags, reason=reason):
                    code, payload = self.preview(flags, pages, rest_status)
                    self.assertEqual(code, 3)
                    self.assertFalse(payload['ok'])
                    self.assertEqual(payload['data']['outcome'], 'blocked')
                    self.assertFalse(payload['data']['crawl']['complete'])
                    self.assertIn(reason, payload['data']['crawl']['reasons'])

    def test_capture_and_sync_dry_run_removal_is_complete(self):
        self.capture([page(), page('_2_1')])
        for flags in (['pull'], ['pull', '--pages-only']):
            code, payload = self.preview(flags, [page()], {'errors': []})
            self.assertEqual(code, 0)
            self.assertTrue(payload['data']['crawl']['safe_to_replace'])
            self.assertTrue(payload['data']['crawl']['diff']['removed'])

    def test_complete_removal_publishes_without_deleting_files(self):
        from blackboard.course_changes import change_diff
        original = self.capture()
        candidate = self.capture([page(attachments=False)])
        self.assertTrue(candidate['published'])
        self.assertEqual(svc.status(self.root)['snapshot'], candidate['snapshot'])
        self.assertTrue(change_diff(self.root)['pages']['removed'])
        self.assertEqual(change_diff(self.root)['before_snapshot'], original['snapshot'])
        self.assertTrue((self.root / '_blackboard/generations' / original['snapshot']).exists())
    def test_partial_never_published_even_when_larger(self):
        original = self.capture()
        candidate = self.capture([page(), page('_2_1')], [{'phase': 'page2', 'error': 'failed'}])
        self.assertFalse(candidate['published'])
        self.assertEqual(svc.status(self.root)['snapshot'], original['snapshot'])
    def test_read_missing_and_dry_run_do_not_create(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out): code=main(['files','--root',str(self.root)])
        self.assertEqual(code,3); self.assertFalse((self.root/'_blackboard').exists())
        svc.capture(self.root,'_1_1',None, dry_run=True,pages=[page()],source_status={'rest':{}}, site_config=EXAMPLE_SITE)
        self.assertFalse((self.root/'_blackboard').exists())
    def test_status_on_new_root_returns_pull_guidance(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out): code=main(['status','--root',str(self.root)])
        payload=json.loads(out.getvalue())
        self.assertEqual(code,0)
        self.assertEqual(payload['data']['readiness'],'no-snapshot')
        self.assertFalse(payload['data']['ready'])
        hint = shlex.split(payload['data']['next_steps'][0])
        self.assertEqual(hint[2:4], ['pull', '<COURSE_URL>'])
        self.assertEqual(hint[4], '--root')
    def test_file_publication_recovery_and_annotations(self):
        self.capture()
        with Store(self.root,create=True) as db:
            key=db.resource('attachments',URL)
            a=db.start(key,'snapshot'); temp=self.root/'staged.pdf';temp.write_bytes(PDF)
            prepared=db.prepare(a,[(temp,Path('Week/a.pdf'))])
            target=self.root/prepared[0]['path'];target.parent.mkdir(); target.write_bytes(PDF)
            # Crash after publishing bytes, before the transaction.
            db.recover(); self.assertTrue(db.reusable(key))
            target.write_bytes(PDF+b'local annotation')
            self.assertTrue(db.reusable(key));self.assertEqual(db.files()[0]['sha256'],prepared[0]['sha256'])
            target.unlink();self.assertIsNone(db.reusable(key))
    def test_same_name_different_bytes_no_overwrite(self):
        self.capture(); dest=self.root/'same.pdf';dest.write_bytes(PDF)
        with Store(self.root,create=True) as db:
            key=db.resource('attachments',URL);a=db.start(key,'snapshot')
            source=self.root/'new.pdf'; source.write_bytes(PDF+b'different')
            prepared=db.prepare(a,[(source,Path('same.pdf'))]);db.publish(a)
            self.assertNotEqual(prepared[0]['path'],'same.pdf');self.assertEqual(dest.read_bytes(),PDF)
    def test_wrong_document_signatures(self):
        for name in ('bad.pdf','bad.xlsx'):
            p=self.root/name;p.write_text('<html>login</html>')
            with self.assertRaises(ArchiveIntegrityError): file_evidence(p)
    def test_fetch_failure_does_not_rollback_snapshot(self):
        captured=self.capture()
        fetcher=SimpleNamespace(download=MagicMock(side_effect=FetchError('offline')))
        session=SimpleNamespace(login=lambda:None,fetcher=fetcher,runner=MagicMock(),transport=lambda:(None,fetcher))
        result=svc.fetch(self.root,args(),session)
        self.assertFalse(result['complete']);self.assertEqual(svc.status(self.root)['snapshot'],captured['snapshot'])
    def test_successful_rerun_does_not_make_attempt(self):
        self.capture()
        def download(url,dest,**kw):
            dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(PDF)
            return SimpleNamespace(content_disposition=None,effective_url=URL)
        fetcher=SimpleNamespace(download=MagicMock(side_effect=download))
        session=SimpleNamespace(login=lambda:None,fetcher=fetcher,runner=MagicMock(),transport=lambda:(None,fetcher))
        one=svc.fetch(self.root,args(),session);two=svc.fetch(self.root,args(),session)
        self.assertTrue(one['complete']); self.assertEqual(two['results'][0]['status'],'skipped')
        self.assertEqual(fetcher.download.call_count,1)
        with Store(self.root) as db:self.assertEqual(len(db.attempts()),1)
    def test_auth_interruption_then_fetch_reuses_completed_file(self):
        from blackboard.browser_backend import SessionRequired
        second_url = URL.replace('123_1', '456_1')
        second_page = replace(page('_2_1'), attachments=[Attachment('second.pdf', second_url)])
        captured = self.capture([page(), second_page])
        expired = True
        def download(url, dest, **kw):
            if expired and url == second_url:
                raise SessionRequired('session expired')
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF)
            return SimpleNamespace(content_disposition=None, effective_url=url)
        fetcher = SimpleNamespace(download=MagicMock(side_effect=download))
        session = SimpleNamespace(transport=lambda: (None, fetcher))
        first = svc.fetch(self.root, args(), session)
        self.assertEqual(first['outcome'], 'needs-action')
        self.assertEqual(first['snapshot'], captured['snapshot'])
        expired = False
        resumed = svc.fetch(self.root, args(), session)
        self.assertTrue(resumed['complete'])
        self.assertEqual(resumed['results'][0]['status'], 'skipped')
        self.assertEqual(fetcher.download.call_count, 3)
        with Store(self.root) as db:
            self.assertEqual(len(db.attempts()), 3)
    def test_redirect_before_dispatch_and_cookie_origin(self):
        credentials={'Cookie':'secret','Authorization':'Bearer secret'}
        for target in ('http://learn.example.edu/file','https://127.0.0.1/file'):
            mock=ScriptedTransport(mock_response(302, headers={'Location': target}))
            with self.assertRaises(FetchError):
                HttpFetcher(transport=mock.transport).fetch_json(URL, headers=credentials)
            # The rejected target is never dispatched: only the redirecting request was sent.
            self.assertEqual([str(sent.url) for sent in mock.requests],[URL])
        mock=ScriptedTransport(
            mock_response(302, headers={'Location': 'https://example.com/file'}), mock_response(200, body=b'{}'))
        HttpFetcher(transport=mock.transport).fetch_json(URL, headers=credentials)
        redirected=mock.requests[1]
        self.assertEqual(str(redirected.url),'https://example.com/file')
        self.assertIsNone(redirected.headers.get('Cookie'));self.assertIsNone(redirected.headers.get('Authorization'))
    def test_implicit_course_container_is_a_boundary_not_missing_page(self):
        p=replace(page(),parent_id='_container_1',parent_title='_container_1')
        result=self.capture([p])
        self.assertTrue(result['published'])
        self.assertEqual(result['crawl']['boundary_parent_ids'],['_container_1'])
    def test_parent_cycle_blocks(self):
        p=replace(page(),parent_id='_1_1')
        result=self.capture([p])
        self.assertFalse(result['published']);self.assertIn('parent-cycle',result['crawl']['reasons'])
    def test_signed_url_not_persisted(self):
        p=replace(page(), attachments=[Attachment('a.pdf',URL+'?randomsig=private')], body_text=URL+'?randomsig=private')
        self.capture([p])
        for file in (self.root/'_blackboard/generations').rglob('*'):
            if file.is_file():self.assertNotIn('private',file.read_text())

class IntegrationOutcomeTests(unittest.TestCase):
    setUp = CourseTests.setUp
    tearDown = CourseTests.tearDown
    capture = CourseTests.capture
    def test_ris_success_excel_failure_retries_only_excel(self):
        from blackboard import reading_lists as rl

        from collections import Counter
        self.capture()
        tool=rl.ReadingListTool(self.root,'_1_1','https://learn.example.edu/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1_1')
        calls=Counter()
        def export(browser,fetcher,tool,**kw):
            fmt=kw['formats'][0];calls[fmt]+=1
            if fmt=='xlsx' and calls[fmt]==1:return {'status':'failed','reason':'Excel unavailable'}
            out=tool.course_root/f'readings.{fmt}'
            if fmt=='ris':out.write_text('TY  - BOOK\nTI  - Native list\nER  -\n')
            else:
                with zipfile.ZipFile(out,'w') as z:
                    z.writestr('[Content_Types].xml','<Types/>');z.writestr('xl/workbook.xml','<workbook/>')
            return {'status':'downloaded'}
        session=SimpleNamespace(login=lambda:None,fetcher=None,runner=MagicMock(),
                                transport=lambda:(None,None))
        with patch.object(rl,'iter_archived_reading_list_tools',return_value=[tool]),patch.object(rl,'export_reading_list',side_effect=export):
            first=svc.fetch(self.root,args(kind=['reading-list']),session)
            second=svc.fetch(self.root,args(kind=['reading-list']),session)
        self.assertFalse(first['complete']);self.assertTrue(second['complete'])
        self.assertEqual(calls,{'ris':1,'xlsx':2})

    def test_reading_list_fetch_caches_resolution_across_formats(self):
        from blackboard import reading_lists as rl

        self.capture()
        launch_url = 'https://learn.example.edu/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1_1'
        list_url = 'https://example.leganto.exlibrisgroup.com/leganto/nui/lists/75083168910001571'
        tool = rl.ReadingListTool(self.root, '_1_1', launch_url)

        browser = SimpleNamespace(
            open_and_poll_json=MagicMock(return_value=(
                {'url': list_url, 'title': 'Reading List', 'citationCount': 1}, None,
            )),
        )
        downloaded_urls: list[str] = []

        def download(url, dest, *, url_policy=None, headers=None):
            downloaded_urls.append(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if '/ris/' in url:
                dest.write_text('TY  - BOOK\nTI  - Native list\nER  -\n', encoding='utf-8')
            else:
                with zipfile.ZipFile(dest, 'w') as z:
                    z.writestr('[Content_Types].xml', '<Types/>')
                    z.writestr('xl/workbook.xml', '<workbook/>')

        fetcher = SimpleNamespace(download=MagicMock(side_effect=download))
        session = SimpleNamespace(
            login=lambda: browser,
            fetcher=fetcher,
            runner=MagicMock(),
            transport=lambda: (browser, fetcher),
        )

        with patch.object(rl, 'iter_archived_reading_list_tools', return_value=[tool]):
            result = svc.fetch(self.root, args(kind=['reading-list']), session)

        self.assertTrue(result['complete'], result)
        self.assertEqual(len(result['results']), 2)
        self.assertEqual([r['status'] for r in result['results']], ['downloaded', 'downloaded'])
        # One compound poll resolves the launch; the second format reuses the cached resolution.
        browser.open_and_poll_json.assert_called_once()
        call = browser.open_and_poll_json.call_args
        self.assertEqual(call.args[0], launch_url)
        self.assertEqual(call.kwargs['timeout_seconds'], 4.0)
        self.assertEqual(call.kwargs['poll_interval_seconds'], rl.POLL_INTERVAL_SECONDS)
        self.assertIsNone(call.kwargs['cookie_urls'])  # no cookie store on the fetcher: nothing to capture
        self.assertEqual(len(downloaded_urls), 2)
        self.assertTrue(any('/ris/' in u for u in downloaded_urls))
        self.assertTrue(any('/excel/' in u for u in downloaded_urls))

    def test_reading_list_failed_resolution_not_cached_for_next_format(self):
        from blackboard import reading_lists as rl

        self.capture()
        launch_url = 'https://learn.example.edu/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1_1'
        list_url = 'https://example.leganto.exlibrisgroup.com/leganto/nui/lists/75083168910001571'
        tool = rl.ReadingListTool(self.root, '_1_1', launch_url)

        browser = SimpleNamespace()  # resolve_leganto_list is patched below; the browser is never driven.

        def download(url, dest, *, url_policy=None, headers=None):
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(dest, 'w') as z:
                z.writestr('[Content_Types].xml', '<Types/>')
                z.writestr('xl/workbook.xml', '<workbook/>')

        fetcher = SimpleNamespace(download=MagicMock(side_effect=download))
        session = SimpleNamespace(
            login=lambda: browser,
            fetcher=fetcher,
            runner=MagicMock(),
            transport=lambda: (browser, fetcher),
        )

        with patch.object(rl, 'iter_archived_reading_list_tools', return_value=[tool]), \
             patch.object(rl, 'resolve_leganto_list', side_effect=[None, (list_url, 'Reading List', 1)]) as resolve_mock:
            result = svc.fetch(self.root, args(kind=['reading-list']), session)

        self.assertFalse(result['complete'])
        self.assertEqual([r['status'] for r in result['results']], ['failed', 'downloaded'])
        self.assertEqual(resolve_mock.call_count, 2)
        self.assertEqual(fetcher.download.call_count, 1)
    def test_new_remote_revision_preserves_previous_file(self):
        self.capture();revision=['one']
        events=[]
        def probe(*a,**kw):
            events.append('probe')
            return {'effective_url':'https://cdn.example.com/'+revision[0]}
        def download(url,dest,**kw):
            dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(PDF+revision[0].encode())
            return SimpleNamespace(content_disposition=None,effective_url='https://cdn.example.com/'+revision[0])
        fetcher=SimpleNamespace(download=download,probe=probe)
        def transport():
            events.append('transport')
            return None, fetcher
        session=SimpleNamespace(fetcher=fetcher,runner=MagicMock(),transport=transport)
        first=svc.fetch(self.root,args(),session)
        revision[0]='two';self.capture();events.clear()
        second=svc.fetch(self.root,args(),session)
        self.assertTrue(second['complete'])
        self.assertNotEqual(first['results'][0]['files'],second['results'][0]['files'])
        self.assertTrue((self.root/first['results'][0]['files'][0]).exists())
        self.assertLess(events.index('transport'),events.index('probe'))

    def test_panopto_callback_receives_stage_and_saves_within_function(self):
        from blackboard import panopto_transcripts as pan

        self.capture()
        url='https://example.au.panopto.com/Panopto/Pages/Viewer.aspx?id=recording-1'
        link=pan.PanoptoLink(url,course_root=self.root,link_title='Lecture')
        planned=[{'resource_id':svc.resource_id('panopto',pan.canonical_viewer_url(url,site_config=EXAMPLE_SITE)),
                  'kind':'panopto','url':pan.canonical_viewer_url(url,site_config=EXAMPLE_SITE),'metadata':{}}]
        static=[{'resource_id':planned[0]['resource_id'],'kind':'panopto',
                 'url':planned[0]['url'],'metadata':{},'source':link}]
        browser=SimpleNamespace(open_and_poll_cookies=MagicMock(side_effect=AssertionError('should not poll cookies')))
        fetcher=SimpleNamespace(
            cookie_store=None,
            post_form_json=MagicMock(return_value={'Delivery':{'SessionName':'Lecture','AvailableCaptions':[]}}),
        )
        session=SimpleNamespace(login=lambda:browser,fetcher=fetcher,runner=MagicMock(),transport=lambda:(browser,fetcher))
        def save(link_arg,data,**kwargs):
            target=link_arg.course_root/'_blackboard/panopto/Lecture recording-1/transcript.json'
            target.parent.mkdir(parents=True)
            target.write_text('[]')
            return {'status':'downloaded'}
        with patch.object(providers,'plan_resources',return_value=static), \
             patch.object(providers,'plan_catalog',return_value=planned), \
             patch.object(pan,'discover_course_menu_panopto_links',return_value=[]), \
             patch.object(pan,'save_transcripts',side_effect=save) as save_transcripts:
            result=svc.fetch(self.root,args(kind=['panopto']),session)
        self.assertTrue(result['complete'],result)
        save_transcripts.assert_called_once()
        fetcher.post_form_json.assert_called_once()
        self.assertIn('_blackboard/staging',str(save_transcripts.call_args.args[0].course_root))

    def test_youtube_uses_public_metadata_and_explicit_cookie_fallback_config(self):
        from blackboard import youtube_transcripts as yt

        self.capture()
        url='https://www.youtube.com/watch?v=abc123'
        link=yt.YouTubeLink(url,course_root=self.root,link_title='Lecture')
        planned=[{'resource_id':svc.resource_id('youtube',url),'kind':'youtube','url':url,'metadata':{}}]
        static=[{'resource_id':planned[0]['resource_id'],'kind':'youtube','url':url,'metadata':{},'source':link}]
        fetcher=SimpleNamespace()
        session=SimpleNamespace(login=MagicMock(),fetcher=fetcher,runner=MagicMock(),transport=lambda:(None,fetcher))
        def save(link_arg,meta,**kwargs):
            target=link_arg.course_root/'_blackboard/youtube/Lecture abc123/transcript.vtt'
            target.parent.mkdir(parents=True)
            target.write_text('WEBVTT\n')
            return {'status':'downloaded'}
        with patch.object(providers,'plan_resources',return_value=static), \
             patch.object(providers,'plan_catalog',return_value=planned), \
             patch.object(yt,'fetch_video_metadata',return_value={'title':'Lecture'}) as metadata, \
             patch.object(yt,'save_transcripts',side_effect=save) as save_transcripts:
            result=svc.fetch(self.root,args(kind=['youtube'],youtube_cookies_browser='firefox'),session)
        self.assertTrue(result['complete'])
        metadata.assert_called_once()
        self.assertEqual(metadata.call_args.args, (url,))
        self.assertIsNone(metadata.call_args.kwargs['cookies_browser'])
        self.assertIsNot(metadata.call_args.kwargs['runner'], session.runner)
        self.assertEqual(save_transcripts.call_args.kwargs['cookies_browser'],'firefox')
    def test_file_pagination(self):
        self.capture()
        with Store(self.root,create=True) as db:
            for i in range(2):
                key=db.resource('attachments',URL+str(i));attempt=db.start(key,'x');src=self.root/f'stage{i}.pdf';src.write_bytes(PDF)
                db.prepare(attempt,[(src,Path(f'file{i}.pdf'))]);db.publish(attempt)
        out=io.StringIO()
        with contextlib.redirect_stdout(out):code=main(['files','--root',str(self.root),'--limit','1'])
        data=json.loads(out.getvalue())['data'];self.assertEqual(code,0);self.assertEqual(data['next_offset'],1);self.assertEqual(len(data['files']),1)
        out=io.StringIO()
        with contextlib.redirect_stdout(out): code=main(['files','--root',str(self.root),'--limit','2'])
        data=json.loads(out.getvalue())['data'];self.assertEqual(code,0);self.assertIsNone(data['next_offset']);self.assertEqual(len(data['files']),2)
    def test_files_paths_format_prints_all_pages(self):
        self.capture()
        with Store(self.root,create=True) as db:
            for i in range(3):
                key=db.resource('attachments',URL+str(i));attempt=db.start(key,'x');src=self.root/f'stage{i}.pdf';src.write_bytes(PDF)
                db.prepare(attempt,[(src,Path(f'file{i}.pdf'))]);db.publish(attempt)
        out=io.StringIO()
        with contextlib.redirect_stdout(out): code=main(['files','--root',str(self.root),'--limit','1','--format','paths'])
        lines=[l for l in out.getvalue().splitlines() if l]
        self.assertEqual(code,0);self.assertEqual(len(lines),3)

    def test_data_format_success_and_failure_streams(self):
        self.capture()
        out=io.StringIO()
        with contextlib.redirect_stdout(out): code=main(['status','--root',str(self.root),'--format','data'])
        data=json.loads(out.getvalue())
        self.assertEqual(code,0);self.assertEqual(data['readiness'],'partial');self.assertNotIn('schema_version',data)
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code=main(['rm','nosuch.pdf','--reason','reviewed',
                       '--root',str(self.root),'--format','data'])
        self.assertNotEqual(code,0);self.assertEqual(out.getvalue(),'')
        payload=json.loads(err.getvalue());self.assertEqual(payload['schema_version'],2);self.assertFalse(payload['ok'])

    def test_get_returns_json_data(self):
        self.capture()
        fetcher=MagicMock();fetcher.fetch_json.return_value={'courses': []}
        with patch.object(svc,'HttpFetcher',return_value=fetcher), \
             patch.object(svc,'CookieStore',return_value=MagicMock()) as store_cls, \
             patch.object(svc,'BrowserSession') as session_cls:
            out=io.StringIO()
            with contextlib.redirect_stdout(out): code=main(['get','/learn/api/public/v1/courses','--root',str(self.root)])
        self.assertEqual(code,0)
        data=json.loads(out.getvalue())['data']
        self.assertEqual(data['data'],{'courses': []});self.assertEqual(data['path'],'/learn/api/public/v1/courses')
        url=fetcher.fetch_json.call_args.args[0]
        self.assertTrue(url.startswith('https://learn.example.edu/'))
        self.assertTrue(url.endswith('/learn/api/public/v1/courses'))
        # The request owns its short-lived group, not the profile cookie store.
        session_cls.assert_called_once_with(session='blackboard-request')
        self.assertIs(store_cls.call_args.args[0], session_cls.return_value)
        self.assertEqual(store_cls.call_args.kwargs['domains'], EXAMPLE_SITE.cookie_origins())
        session_cls.return_value.close.assert_called_once()

    def test_request_get_enforces_exact_origin_on_redirects(self):
        from http_fixture import mock_response
        from blackboard.site_config import SiteConfig

        site = SiteConfig(origin='https://bb.example.edu')
        svc.capture(self.root, '_1_1', None, pages=[page()],
                    source_status={'rest': {'errors': []}}, site_config=site)

        dispatched: list[tuple[str, str, int, str]] = []
        routes = {
            ('bb.example.edu', 443, '/redirect-same'): (302, {'Location': 'https://bb.example.edu/data.json'}, b''),
            ('bb.example.edu', 443, '/data.json'): (200, {'Content-Type': 'application/json'}, b'{"ok": true}'),
            ('bb.example.edu', 443, '/redirect-domain'): (
                302, {'Location': 'https://bb.example.edu.canary.test/data.json'}, b'',
            ),
            ('bb.example.edu', 443, '/redirect-port'): (
                302, {'Location': 'https://bb.example.edu:8443/data.json'}, b'',
            ),
        }

        def handle(request: httpx.Request) -> httpx.Response:
            url = request.url
            port = url.port or (443 if url.scheme == 'https' else 80)
            dispatched.append((url.scheme, url.host, port, url.path))
            status, resp_headers, resp_body = routes[(url.host, port, url.path)]
            return mock_response(status, headers=resp_headers, body=resp_body)

        cookie_store = MagicMock()
        cookie_store.cookie_header.return_value = 'BbRouter=secret'

        with patch.object(svc, 'HttpFetcher', partial(HttpFetcher, transport=httpx.MockTransport(handle))), \
             patch.object(svc, 'CookieStore', return_value=cookie_store), \
             patch.object(svc, 'BrowserSession'):
            same = svc.request_get(self.root, '/redirect-same', site_config=site)
            self.assertEqual(same, {'path': '/redirect-same', 'data': {'ok': True}})

            for bad_path in ('/redirect-domain', '/redirect-port'):
                with self.subTest(path=bad_path):
                    with self.assertRaises(FetchError) as ctx:
                        svc.request_get(self.root, bad_path, site_config=site)
                    self.assertEqual(str(ctx.exception), 'Redirect target rejected before dispatch')

        self.assertTrue(all(host == 'bb.example.edu' and port == 443 for _, host, port, _ in dispatched))

    def test_status_lists_other_generations(self):
        published=self.capture()['snapshot']
        (self.root/'_blackboard/generations'/'20260101-000000-test').mkdir(parents=True)
        out=io.StringIO()
        with contextlib.redirect_stdout(out): code=main(['status','--root',str(self.root)])
        self.assertEqual(code,0)
        candidates=json.loads(out.getvalue())['data']['other_generations']
        self.assertEqual(candidates,['20260101-000000-test']);self.assertNotIn(published,candidates)


class JsonStateTests(unittest.TestCase):
    setUp = CourseTests.setUp
    tearDown = CourseTests.tearDown
    capture = CourseTests.capture

    def test_bounded_outcomes_and_no_captions_remain_reusable(self):
        self.capture()
        with Store(self.root, create=True) as store:
            key = store.resource('panopto', 'https://video.example.com/view', {'destination': '/unused', 'format': 'unused'})
            success = store.start(key, 'one')
            store.prepare(success, [], status='no-captions', result={'out_dir': str(self.root), 'huge': ['unused']*100})
            store.publish(success)
            failure = store.start(key, 'two')
            store.finish(failure, 'failed', {'error': 'provider offline'})
            self.assertEqual(store.reusable(key, 'one')['previous_status'], 'no-captions')
            self.assertIsNone(store.reusable(key, 'two'))
            latest = store.start(key, 'two')
            store.prepare(latest, [], status='no-captions'); store.publish(latest)
            self.assertEqual(store.attempts()[0]['id'], latest)
            for i in range(25):
                store.run('fetch', {'snapshot': str(i), 'results': [{'status':'skipped','unneeded':'detail'}]})
            state = json.loads((self.root/'_blackboard/state.json').read_text())
            resource = state['resources'][key]
            self.assertEqual(resource['failure']['id'], failure)
            self.assertEqual(resource['success']['id'], latest)
            self.assertEqual(len(state['runs']), 20)
            self.assertEqual(state['runs'][-1]['counts'], {'skipped':1})
        persisted = (self.root/'_blackboard/state.json').read_text()
        for unwanted in ('out_dir', 'huge', 'destination', 'unneeded', str(self.root)):
            self.assertNotIn(unwanted, persisted)
        with Store(self.root) as store:
            self.assertTrue(store.reusable(key, 'two'))

    def test_commit_failure_recovers_exact_paths_and_revision(self):
        self.capture()
        with Store(self.root, create=True) as store:
            key = store.resource('attachments', URL)
            attempt = store.start(key, 'snap')
            source = self.root/'stage.pdf'; source.write_bytes(PDF)
            store.prepare(attempt, [(source, Path('a.pdf'))], result={'cdn_path':'https://cdn.example.com/version?token=secret'})
            with patch('blackboard.resource_store.atomic_write_json', side_effect=OSError('simulated commit failure')):
                with self.assertRaises(OSError): store.publish(attempt)
            self.assertEqual(store.attempt(attempt)[1]['status'], 'prepared')
        with Store(self.root, create=True) as store:
            self.assertEqual(store.recover(), [attempt])
            self.assertEqual(store.revision(key), {'cdn_path':'https://cdn.example.com/version','checked_snapshot':'snap'})
            self.assertEqual(store.files()[0]['path'], 'a.pdf')
        settled = json.loads((self.root/'_blackboard/state.json').read_text())['resources'][key]
        self.assertNotIn('pending', settled)
        self.assertNotIn('source', settled['success'])

    def test_query_and_command_surface(self):
        self.capture()
        with Store(self.root, create=True) as db:
            self.assertEqual(db.identity(), {'origin': 'https://learn.example.edu', 'course_id': '_1_1'})
            self.assertEqual(db.pending_ids(), [])
            self.assertEqual(db.prepared_attempt_count(), 0)
            self.assertEqual([run['command'] for run in db.runs()], ['capture'])
            key = db.resource('attachments', URL, {'cdn_path': 'https://cdn.example.com/x'})
            attempt = db.start(key, 'snap')
            self.assertEqual(db.pending_ids(), [key])
            source = self.root / 'stage.pdf'; source.write_bytes(PDF)
            db.prepare(attempt, [(source, Path('a.pdf'))])
            self.assertEqual(db.prepared_attempt_count(), 1)
            db.publish(attempt)
            self.assertEqual(db.pending_ids(), [])
            self.assertEqual(db.registered_resources()[key], {
                'resource_id': key, 'kind': 'attachments', 'url': URL,
                'metadata': {'cdn_path': 'https://cdn.example.com/x'}})


    def test_panopto_discovery_retains_only_usable_links(self):
        self.capture()
        with Store(self.root, create=True) as store:
            key = store.resource('panopto-discovery', URL)
            store.finish(store.start(key, 'snap'), 'complete', {'links':[
                {'url':'https://video.example.com/view?id=123&token=secret','title':'Lecture','junk':'unused'}],
                'browser_session':'unused'})
        with Store(self.root) as store:
            self.assertTrue(store.reusable(key, 'snap'))
            self.assertEqual(store.success(key)['links'], [{'url':'https://video.example.com/view?id=123','title':'Lecture'}])

    def test_bad_state_is_preserved(self):
        self.capture()
        state = self.root / '_blackboard/state.json'
        state.write_text('{"schema_version":999}')
        with self.assertRaises(ArchiveIntegrityError): Store(self.root, create=True)
        self.assertEqual(state.read_text(), '{"schema_version":999}')
        out = io.StringIO()
        with contextlib.redirect_stdout(out): code = main(['status', '--root', str(self.root)])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out.getvalue())['data']['readiness'], 'damaged')

class PullCliTests(unittest.TestCase):
    """The flat pull verb: scope flags, course reuse, validation and recovery hints."""

    setUp = CourseTests.setUp
    tearDown = CourseTests.tearDown
    capture = CourseTests.capture

    def invoke(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main([*argv, '--root', str(self.root)])
        return code, json.loads(out.getvalue())

    def crawler(self, pages=None, errors=None):
        crawler = MagicMock(rest_status={'errors': errors or []})
        crawler.crawl.return_value = pages if pages is not None else [page()]
        return crawler

    def session_patch(self):
        session = MagicMock()
        session.transport.return_value = (None, None)
        return patch.object(svc, 'Session', return_value=session)

    def test_pull_without_course_reuses_the_published_archive(self):
        self.capture()
        session = MagicMock()
        session.transport.return_value = (None, None)
        with patch.object(svc, 'Session', return_value=session), \
                patch.object(svc, 'RestCrawler', return_value=self.crawler()), \
                patch.object(svc, 'capture', wraps=svc.capture) as capture, \
                patch.object(svc, 'fetch', return_value={'outcome': 'complete'}) as fetch:
            code, payload = self.invoke('pull')
        self.assertEqual(code, 0, payload)
        self.assertEqual(capture.call_args.args[1], '_1_1')
        fetch.assert_called_once()
        self.assertIsNone(fetch.call_args.kwargs['archive'])
        session.close.assert_called_once()

    def test_pull_pages_only_runs_capture_only_and_reports_next(self):
        with self.session_patch(), \
                patch.object(svc, 'RestCrawler', return_value=self.crawler()), \
                patch.object(svc, 'fetch', side_effect=AssertionError('pages-only must not fetch')):
            code, payload = self.invoke('pull', '_1_1', '--site', EXAMPLE_SITE.origin, '--pages-only')
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload['data']['published'])
        self.assertEqual(payload['data']['next'], 'pull --files-only')
        self.assertNotIn('results', payload['data'])
        with self.session_patch(), \
                patch.object(svc, 'RestCrawler', return_value=self.crawler(errors=[{'error': 'fixture'}])), \
                patch.object(svc, 'fetch', side_effect=AssertionError('pages-only must not fetch')):
            code, payload = self.invoke('pull', '_1_1', '--site', EXAMPLE_SITE.origin, '--pages-only')
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload['data']['next'], 'pull --pages-only again after resolving crawl errors')
        self.assertIn('rerun pull --pages-only', payload['errors'][0]['solution'])

    def test_pull_files_only_skips_capture_and_rejects_course(self):
        self.capture()
        with patch.object(svc, 'Session'), \
                patch.object(svc, 'capture', side_effect=AssertionError('files-only must not capture')), \
                patch.object(svc, 'fetch', return_value={'outcome': 'complete'}) as fetch:
            code, payload = self.invoke('pull', '--files-only', '--kind', 'attachments')
        self.assertEqual(code, 0, payload)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[1].kinds, ('attachments',))
        self.assertIsNotNone(fetch.call_args.kwargs['archive'])
        code, payload = self.invoke('pull', '--files-only', '_1_1')
        self.assertEqual(code, 2)
        self.assertIn('omit the course', payload['errors'][0]['message'])

    def test_pull_without_course_on_a_new_archive_is_a_usage_error(self):
        for argv in (['pull'], ['pull', '--pages-only']):
            with self.subTest(argv=argv):
                code, payload = self.invoke(*argv)
                self.assertEqual(code, 2)
                self.assertEqual(payload['errors'][0]['message'], 'Specify a course URL or ID for a new archive')
        self.assertFalse((self.root / '_blackboard').exists())

    def test_pull_pages_only_rejects_file_flags(self):
        for flag in (['--kind', 'attachments'], ['--resource', 'attachments:x'], ['--refresh'],
                     ['--url', URL], ['--out', 'x.pdf'], ['--youtube-cookies-browser', 'firefox']):
            with self.subTest(flag=flag), \
                    patch.object(svc, 'Session', side_effect=AssertionError('grammar rejection must precede session work')):
                code, payload = self.invoke('pull', '_1_1', '--pages-only', *flag)
            self.assertEqual(code, 2, payload)
            self.assertIn('--pages-only cannot be combined with', payload['errors'][0]['message'])
            self.assertIn(flag[0], payload['errors'][0]['message'])

    def test_pull_url_out_and_resource_rules(self):
        code, payload = self.invoke('pull', '_1_1', '--url', URL)
        self.assertEqual(code, 2)
        self.assertIn('--url and --out must be supplied together', payload['errors'][0]['message'])
        code, payload = self.invoke('pull', '_1_1', '--url', URL, '--out', 'x.pdf', '--resource', 'attachments:x')
        self.assertEqual(code, 2)
        self.assertIn('mutually exclusive', payload['errors'][0]['message'])

    def test_pull_recovery_hints_name_the_interrupted_phase(self):
        session = MagicMock()
        session.transport.return_value = (None, None)
        with patch.object(svc, 'Session', return_value=session), \
                patch.object(svc, 'capture', side_effect=KeyboardInterrupt):
            code, payload = self.invoke('pull', '_1_1', '--site', EXAMPLE_SITE.origin, '--refresh', '--kind', 'attachments')
        self.assertEqual(code, 130)
        solution = shlex.split(payload['errors'][0]['solution'].splitlines()[-1])
        self.assertEqual(solution[2:4], ['pull', '_1_1'])
        self.assertNotIn('--refresh', solution)
        self.assertNotIn('--files-only', solution)
        self.assertIn('--kind', solution)
        with patch.object(svc, 'Session', return_value=session), \
                patch.object(svc, 'capture', return_value={'outcome': 'complete'}), \
                patch.object(svc, 'fetch', side_effect=KeyboardInterrupt):
            code, payload = self.invoke('pull', '_1_1', '--site', EXAMPLE_SITE.origin, '--kind', 'attachments', '--refresh',
                                        '--browser-session', 'shared')
        self.assertEqual(code, 130)
        solution = shlex.split(payload['errors'][0]['solution'].splitlines()[-1])
        self.assertEqual(solution[2], 'pull')
        self.assertIn('--files-only', solution)
        self.assertNotIn('_1_1', solution)
        self.assertNotIn('--refresh', solution)
        self.assertIn('--kind', solution)
        self.assertIn('shared', solution)

    def test_pull_partial_solution_recommends_files_only(self):
        self.capture()
        with patch.object(svc, 'Session'), \
                patch.object(svc, 'capture', return_value={'outcome': 'complete'}), \
                patch.object(svc, 'fetch', return_value={'outcome': 'partial', 'results': [], 'gaps': []}):
            code, payload = self.invoke('pull', '_1_1')
        self.assertEqual(code, 1)
        self.assertIn('rerun pull --files-only', payload['errors'][0]['solution'])

    def test_pull_acquires_writer_lock_before_reading_course_tree(self):
        from blackboard import archive_repository
        from blackboard.cli_requests import LOCK_CONFLICT_EXIT_CODE
        from blackboard.course_lock import CourseLock

        self.capture()
        with CourseLock(self.root, operation='pull'), \
                patch.object(archive_repository, 'ArchiveState',
                             side_effect=AssertionError('ArchiveState must not open before CourseLock')):
            for argv in (('pull',), ('pull', '--files-only')):
                with self.subTest(argv=argv):
                    code, payload = self.invoke(*argv)
                    self.assertEqual(code, LOCK_CONFLICT_EXIT_CODE, payload)
                    self.assertEqual(payload['status'], 'locked')


class AcquisitionTransactionTests(unittest.TestCase):
    setUp = CourseTests.setUp
    tearDown = CourseTests.tearDown
    capture = CourseTests.capture

    def test_commit_path_publishes_files_and_removes_staging(self):
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with db.acquisition(key, 'snap') as acq:
                nested = acq.stage / 'Week 1'
                nested.mkdir()
                (nested / 'reading.pdf').write_bytes(PDF)
                acq.result = {'status': 'downloaded'}
            self.assertEqual(acq.outcome['status'], 'downloaded')
            published = self.root / acq.outcome['files'][0]
            self.assertTrue(published.is_file())
            self.assertEqual(published.read_bytes(), PDF)
            self.assertFalse(acq.stage.parent.exists())
            self.assertTrue(db.reusable(key, 'snap'))
            self.assertEqual(db.pending_ids(), [])

    def test_failed_provider_status_finishes_failed_and_removes_stage(self):
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with db.acquisition(key, 'snap') as acq:
                (acq.stage / 'partial.pdf').write_bytes(PDF)
                acq.result = {'status': 'failed', 'reason': 'provider offline'}
            self.assertEqual(acq.outcome,
                             {'resource_id': key, 'status': 'failed',
                              'result': {'status': 'failed', 'reason': 'provider offline'}})
            self.assertFalse(acq.stage.parent.exists())
            self.assertEqual(db.attempts()[0]['status'], 'failed')
            self.assertEqual(db.files(), [])

    def test_provider_error_rolls_back_without_touching_the_course(self):
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with db.acquisition(key, 'snap') as acq:
                raise FetchError('connection reset')
            self.assertEqual(acq.outcome['resource_id'], key)
            self.assertEqual(acq.outcome['status'], 'failed')
            self.assertEqual(acq.outcome['error'], 'connection reset')
            self.assertFalse(acq.stage.parent.exists())
            self.assertEqual(db.attempts()[0]['status'], 'failed')
            self.assertEqual(db.files(), [])

    def test_prepared_attempt_survives_commit_failure_for_recover(self):
        self.capture()
        real_write = resource_store.atomic_write_json

        def fail_final_commit(path, data):
            if isinstance(data, dict) and any('success' in r and 'pending' not in r
                                              for r in data.get('resources', {}).values()):
                raise OSError('simulated commit failure')
            real_write(path, data)

        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with patch('blackboard.resource_store.atomic_write_json', side_effect=fail_final_commit):
                with db.acquisition(key, 'snap') as acq:
                    (acq.stage / 'reading.pdf').write_bytes(PDF)
                    acq.result = {'status': 'downloaded'}
            self.assertEqual(acq.outcome['status'], 'failed')
            # A prepared publication keeps its staging directory and state intent.
            self.assertTrue((self.root / '_blackboard' / 'staging').exists())
        with Store(self.root, create=True) as db:
            self.assertEqual(db.recover(), [acq.attempt])
            self.assertTrue(db.reusable(key, 'snap'))
            self.assertEqual(db.files(key=key)[0]['path'], 'reading.pdf')
            self.assertFalse(acq.stage.parent.exists())

    def test_recover_cleans_interrupted_and_stale_staging(self):
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with self.assertRaises(RuntimeError):
                with db.acquisition(key, 'snap') as acq:
                    stage = acq.stage
                    (stage / 'partial.pdf').write_bytes(PDF)
                    raise RuntimeError('simulated interruption')
            interrupted_dir = stage.parent
            stage.mkdir(parents=True)
            (stage / 'partial.pdf').write_bytes(PDF)

            empty_orphan = self.root / '_blackboard/staging/orphan-attempt'
            empty_orphan.mkdir(parents=True)
            (empty_orphan / self.root.name).mkdir()

            unknown = self.root / '_blackboard/staging/unknown-attempt'
            unknown.mkdir(parents=True)
            (unknown / self.root.name / 'unreviewed.json').parent.mkdir(parents=True)
            (unknown / self.root.name / 'unreviewed.json').write_text('{}')

            self.assertEqual(db.recover(), [])
            self.assertFalse(interrupted_dir.exists())
            self.assertFalse(empty_orphan.exists())
            self.assertTrue(unknown.exists())

    def test_acquisition_performs_two_state_writes_per_download(self):
        self.capture()
        real_write = resource_store.atomic_write_json
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with patch('blackboard.resource_store.atomic_write_json', wraps=real_write) as write_mock:
                with db.acquisition(key, 'snap') as acq:
                    (acq.stage / 'reading.pdf').write_bytes(PDF)
                    acq.result = {'status': 'downloaded'}
                self.assertEqual(write_mock.call_count, 2)
                # Clean recover on settled state skips unnecessary state.json writes.
                self.assertEqual(db.recover(), [])
                self.assertEqual(write_mock.call_count, 2)

    def test_incremental_check_stays_linear_across_100_resources(self):
        self.capture()
        with Store(self.root, create=True) as db:
            keys = [
                db.resource('attachments', f'https://learn.example.edu/file-{i}.pdf', save=False)
                for i in range(100)
            ]
            db.flush()
            with patch.object(db, '_check_resource', wraps=db._check_resource) as check_res:
                for i, key in enumerate(keys):
                    with db.acquisition(key, 'snap') as acq:
                        (acq.stage / f'file-{i:03d}.pdf').write_bytes(PDF)
                        acq.result = {'status': 'downloaded'}
            # Each acquisition does 2 saves (prepare + publish), validating only the 1 dirty key each time.
            self.assertEqual(check_res.call_count, 200)
            # Full check() still validates all 100 resources (plus the captured one).
            with patch.object(db, '_check_resource', wraps=db._check_resource) as full_check_res:
                db.check()
            self.assertEqual(full_check_res.call_count, len(db.registered_resources()))

    def test_corrupted_resource_in_state_is_rejected_on_load(self):
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with db.acquisition(key, 'snap') as acq:
                (acq.stage / 'reading.pdf').write_bytes(PDF)
                acq.result = {'status': 'downloaded'}
        state_path = self.root / '_blackboard/state.json'
        corrupted = json.loads(state_path.read_text())
        corrupted['resources'][key]['files'][0]['sha256'] = 'not-a-valid-sha256'
        state_path.write_text(json.dumps(corrupted))
        with self.assertRaises(ArchiveIntegrityError):
            Store(self.root, create=True)

    def test_unexpected_exception_before_prepare_persists_running_attempt_for_recover(self):
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with self.assertRaises(RuntimeError):
                with db.acquisition(key, 'snap') as acq:
                    (acq.stage / 'partial.pdf').write_bytes(PDF)
                    raise RuntimeError('unexpected crash before prepare')
        # A fresh Store instance sees the persisted running attempt and settles it.
        with Store(self.root, create=True) as fresh:
            self.assertEqual(fresh.pending_ids(), [key])
            self.assertEqual(fresh.recover(), [])
            self.assertEqual(fresh.pending_ids(), [])
            self.assertEqual(fresh.failure(key)['status'], 'interrupted')

    def test_save_rollback_rebuilds_indexes_consistently(self):
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            attempt = db.start(key, 'snap')
            source = self.root / 'stage.pdf'
            source.write_bytes(PDF)
            db.prepare(attempt, [(source, Path('a.pdf'))])
            with patch('blackboard.resource_store.atomic_write_json', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    db.publish(attempt)
            # In-memory indexes must reflect disk state (attempt still prepared, file not registered).
            self.assertEqual(db.attempt(attempt)[1]['status'], 'prepared')
            self.assertNotIn('a.pdf', db._files_by_path)
            # Retry publish succeeds with rebuilt indexes.
            db.publish(attempt)
            self.assertEqual(db.attempt(attempt)[1]['status'], 'complete')
            self.assertIn('a.pdf', db._files_by_path)

    def test_batched_50_acquisitions_bounds_state_writes_and_deduplicates_dir_fsyncs(self):
        self.capture()
        real_write = resource_store.atomic_write_json
        real_open = resource_store.os.open
        real_close = resource_store.os.close
        real_fsync = resource_store.os.fsync
        dir_fsync_paths: list[Path] = []
        opened_dirs: dict[int, Path] = {}

        def tracking_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            p = Path(path)
            if p.is_dir():
                opened_dirs[fd] = p
            return fd

        def tracking_close(fd):
            opened_dirs.pop(fd, None)
            return real_close(fd)

        def tracking_fsync(fd):
            if fd in opened_dirs:
                dir_fsync_paths.append(opened_dirs[fd])
            return real_fsync(fd)

        with Store(self.root, create=True) as db:
            keys = [
                db.resource('attachments', f'https://learn.example.edu/batch-{i:02d}.pdf', save=False)
                for i in range(50)
            ]
            db.flush()
            with (
                patch('blackboard.resource_store.atomic_write_json', wraps=real_write) as write_mock,
                patch('blackboard.resource_store.os.open', side_effect=tracking_open),
                patch('blackboard.resource_store.os.close', side_effect=tracking_close),
                patch('blackboard.resource_store.os.fsync', side_effect=tracking_fsync),
            ):
                outcomes = []
                with db.batch(flush_every=32):
                    for i, key in enumerate(keys):
                        subdir = f'Week {i % 2 + 1}'
                        with db.acquisition(key, 'snap') as acq:
                            target_dir = acq.stage / subdir
                            target_dir.mkdir(parents=True, exist_ok=True)
                            (target_dir / f'batch-{i:02d}.pdf').write_bytes(PDF)
                            acq.result = {'status': 'downloaded'}
                        # Acquisition.outcome must be populated immediately after exiting acquisition().
                        self.assertEqual(acq.outcome['status'], 'downloaded')
                        self.assertEqual(acq.outcome['files'], [f'{subdir}/batch-{i:02d}.pdf'])
                        outcomes.append(acq.outcome)

            # 50 resources with flush_every=32 => 2 chunks => 2 * 2 = 4 atomic_write_json calls.
            self.assertLessEqual(write_mock.call_count, 4)
            # 2 chunks * 2 unique target subdirectories = 4 directory fsyncs (not 50).
            target_dir_fsyncs = [p for p in dir_fsync_paths if p.name.startswith('Week ')]
            self.assertEqual(len(target_dir_fsyncs), 4)
            self.assertEqual(len(outcomes), 50)
            self.assertEqual(db.pending_ids(), [])
            for i, key in enumerate(keys):
                self.assertTrue(db.reusable(key, 'snap'))
                self.assertTrue((self.root / f'Week {i % 2 + 1}' / f'batch-{i:02d}.pdf').is_file())
            staging_root = self.root / '_blackboard/staging'
            self.assertEqual(list(staging_root.iterdir()) if staging_root.exists() else [], [])

    def test_batch_reentrant_and_handles_duplicate_keys_and_in_flight_paths(self):
        self.capture()
        pdf_alt = b'%PDF-1.4\n1 0 obj << /Type /Catalog /Alt 1 >> endobj\n%%EOF\n'
        real_write = resource_store.atomic_write_json
        with Store(self.root, create=True) as db:
            k1 = db.resource('attachments', 'https://learn.example.edu/dup-1.pdf', save=False)
            k2 = db.resource('attachments', 'https://learn.example.edu/dup-2.pdf', save=False)
            k3 = db.resource('attachments', 'https://learn.example.edu/dup-3.pdf', save=False)
            db.flush()
            with patch('blackboard.resource_store.atomic_write_json', wraps=real_write) as write_mock:
                with db.batch(flush_every=32):
                    with db.batch(flush_every=32):
                        with db.acquisition(k1, 'snap') as acq1:
                            (acq1.stage / 'shared.pdf').write_bytes(PDF)
                            acq1.result = {'status': 'downloaded'}
                        # Inner batch exit must not flush prematurely.
                    self.assertEqual(write_mock.call_count, 0)
                    # Different content targeting same in-flight path gets collision-safe name without early flush.
                    with db.acquisition(k2, 'snap') as acq2:
                        (acq2.stage / 'shared.pdf').write_bytes(pdf_alt)
                        acq2.result = {'status': 'downloaded'}
                    self.assertEqual(write_mock.call_count, 0)
                    self.assertNotEqual(acq1.outcome['files'], acq2.outcome['files'])
                    self.assertTrue(acq2.outcome['files'][0].startswith('shared ['))
                    # Same content targeting same in-flight path triggers path-dependency flush first.
                    with db.acquisition(k3, 'snap') as acq3:
                        (acq3.stage / 'shared.pdf').write_bytes(PDF)
                        acq3.result = {'status': 'downloaded'}
                    self.assertEqual(write_mock.call_count, 2)
                    self.assertEqual(acq3.outcome['files'], ['shared.pdf'])
                    # Duplicate key k3 triggers flush before starting new attempt.
                    with db.acquisition(k3, 'snap2') as acq3b:
                        (acq3b.stage / 'shared.pdf').write_bytes(PDF)
                        acq3b.result = {'status': 'downloaded'}
                    self.assertEqual(write_mock.call_count, 4)
                # Final outer exit flushes acq3b.
                self.assertEqual(write_mock.call_count, 6)
            for key in (k1, k2, k3):
                self.assertTrue(db.reusable(key))
                for rel in db.success(key)['paths']:
                    self.assertTrue((self.root / rel).is_file())

    def test_batch_phase_a_prepare_save_failure_rolls_back_and_leaves_targets_untouched(self):
        self.capture()
        with Store(self.root, create=True) as db:
            keys = [
                db.resource('attachments', f'https://learn.example.edu/phase-a-{i}.pdf', save=False)
                for i in range(4)
            ]
            db.flush()
            with patch('blackboard.resource_store.atomic_write_json', side_effect=OSError('phase A disk full')):
                with self.assertRaisesRegex(OSError, 'phase A disk full'):
                    with db.batch(flush_every=4):
                        for i, key in enumerate(keys):
                            with db.acquisition(key, 'snap') as acq:
                                (acq.stage / f'phase-a-{i}.pdf').write_bytes(PDF)
                                acq.result = {'status': 'downloaded'}
            # Targets must remain untouched and in-memory state rolled back to disk.
            for i, key in enumerate(keys):
                self.assertFalse((self.root / f'phase-a-{i}.pdf').exists())
                self.assertFalse(db.reusable(key, 'snap'))
            self.assertEqual(db.pending_ids(), [])
        with Store(self.root, create=True) as fresh:
            self.assertEqual(fresh.recover(), [])
            self.assertEqual(fresh.pending_ids(), [])
            self.assertFalse((self.root / '_blackboard/staging').exists())

    def test_batch_phase_b_mid_link_failure_recovers_all_prepared_resources(self):
        self.capture()
        real_link = resource_store.os.link
        link_calls = 0

        def fail_on_third_link(src, dst):
            nonlocal link_calls
            link_calls += 1
            if link_calls == 3:
                raise OSError('simulated mid-Phase B link failure')
            return real_link(src, dst)

        with Store(self.root, create=True) as db:
            keys = [
                db.resource('attachments', f'https://learn.example.edu/phase-b-{i}.pdf', save=False)
                for i in range(5)
            ]
            db.flush()
            attempts = []
            with patch('blackboard.resource_store.os.link', side_effect=fail_on_third_link):
                with self.assertRaisesRegex(OSError, 'simulated mid-Phase B link failure'):
                    with db.batch(flush_every=5):
                        for i, key in enumerate(keys):
                            with db.acquisition(key, 'snap') as acq:
                                (acq.stage / f'phase-b-{i}.pdf').write_bytes(PDF)
                                acq.result = {'status': 'downloaded', 'cdn_path': f'https://cdn.example.com/b-{i}?token=sec'}
                                attempts.append(acq.attempt)
            # All 5 prepared staging dirs must survive so recover() can settle them.
            self.assertEqual(db.prepared_attempt_count(), 5)
            for attempt in attempts:
                self.assertTrue((self.root / '_blackboard/staging' / attempt).exists())

        with Store(self.root, create=True) as fresh:
            recovered = fresh.recover()
            self.assertEqual(set(recovered), set(attempts))
            self.assertEqual(fresh.pending_ids(), [])
            for i, key in enumerate(keys):
                self.assertTrue(fresh.reusable(key, 'snap'))
                self.assertTrue((self.root / f'phase-b-{i}.pdf').is_file())
                self.assertEqual(fresh.revision(key), {'cdn_path': f'https://cdn.example.com/b-{i}', 'checked_snapshot': 'snap'})
            self.assertFalse((self.root / '_blackboard/staging').exists())

    def test_batch_phase_c_commit_failure_recovers_all_prepared_resources(self):
        self.capture()
        real_write = resource_store.atomic_write_json

        def fail_phase_c_commit(path, data):
            if isinstance(data, dict) and any(
                'success' in r and 'pending' not in r
                for r in data.get('resources', {}).values()
            ):
                raise OSError('simulated Phase C commit failure')
            real_write(path, data)

        with Store(self.root, create=True) as db:
            keys = [
                db.resource('attachments', f'https://learn.example.edu/phase-c-{i}.pdf', save=False)
                for i in range(4)
            ]
            db.flush()
            attempts = []
            with patch('blackboard.resource_store.atomic_write_json', side_effect=fail_phase_c_commit):
                with self.assertRaisesRegex(OSError, 'simulated Phase C commit failure'):
                    with db.batch(flush_every=4):
                        for i, key in enumerate(keys):
                            with db.acquisition(key, 'snap') as acq:
                                (acq.stage / f'phase-c-{i}.pdf').write_bytes(PDF)
                                acq.result = {'status': 'downloaded'}
                                attempts.append(acq.attempt)
            # In-memory state rolled back to Phase A prepared state, staging dirs kept.
            self.assertEqual(db.prepared_attempt_count(), 4)
            for attempt in attempts:
                self.assertTrue((self.root / '_blackboard/staging' / attempt).exists())

        with Store(self.root, create=True) as fresh:
            recovered = fresh.recover()
            self.assertEqual(set(recovered), set(attempts))
            self.assertEqual(fresh.pending_ids(), [])
            for i, key in enumerate(keys):
                self.assertTrue(fresh.reusable(key, 'snap'))
                self.assertTrue((self.root / f'phase-c-{i}.pdf').is_file())
            self.assertFalse((self.root / '_blackboard/staging').exists())


class ResourceDecisionOfflineTests(unittest.TestCase):
    setUp = CourseTests.setUp
    tearDown = CourseTests.tearDown
    capture = CourseTests.capture

    def exclude(self, keys, reason):
        from blackboard.course_changes import decide_resources
        return decide_resources(self.root, keys, 'exclude', reason)

    def test_fetch_skips_ignored_resource_before_refresh_range_probe_or_download(self):
        self.capture()
        key = resource_id('attachments', URL)
        self.exclude( [key], 'not in placement scope')
        session = SimpleNamespace(
            login=MagicMock(side_effect=AssertionError('login must not run')),
            fetcher=SimpleNamespace(
                probe=MagicMock(side_effect=AssertionError('range probe must not run')),
                download=MagicMock(side_effect=AssertionError('download must not run')),
            ), runner=MagicMock(),
        )
        for options in (
            args(resource=[key], refresh=True),
            args(url=URL + '?token=private', out=Path('explicit.pdf'), refresh=True),
            args(refresh=True),
        ):
            result = svc.fetch(self.root, options, session)
            self.assertTrue(result['complete'])
            self.assertTrue(all(row['status'] == 'exclude' for row in result['results']))
        session.login.assert_not_called()
        session.fetcher.probe.assert_not_called()
        session.fetcher.download.assert_not_called()


    def test_fetch_rejects_mixed_resource_and_url_before_any_provider_work(self):
        # Grammar is owned by the CLI boundary; the service contract is that
        # the combination never reaches provider or session work.
        self.capture()
        key = resource_id('attachments', URL)
        self.exclude( [key], 'not in placement scope')
        with patch.object(svc, 'Session', side_effect=AssertionError('grammar rejection must precede session work')):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(['pull', '--files-only', '--root', str(self.root), '--resource', key,
                             '--url', URL + '-other', '--out', 'other.pdf'])
        self.assertEqual(code, 2)


    def test_ignored_explicit_url_does_not_discover_panopto_after_recovery(self):
        self.capture()
        key = resource_id('attachments', URL)
        self.exclude( [key], 'not in placement scope')
        pending_url = URL + '-pending'
        with Store(self.root, create=True) as db:
            pending_key = db.resource('attachments', pending_url)
            db.start(pending_key, 'snapshot')
        session = SimpleNamespace(
            login=MagicMock(side_effect=AssertionError('login must not run')),
            fetcher=SimpleNamespace(
                probe=MagicMock(side_effect=AssertionError('range probe must not run')),
                download=MagicMock(side_effect=AssertionError('download must not run')),
            ), runner=MagicMock(),
        )
        with patch('blackboard.panopto_transcripts.discover_course_menu_panopto_links',
                   side_effect=AssertionError('discovery must not run')) as discover:
            result = svc.fetch(self.root, args(url=URL + '?token=private', out=Path('explicit.pdf')), session)
        self.assertTrue(result['complete'])
        self.assertEqual(result['results'][0]['status'], 'exclude')
        discover.assert_not_called()
        session.login.assert_not_called()
        session.fetcher.probe.assert_not_called()
        session.fetcher.download.assert_not_called()


    def test_ignored_panopto_discovery_stays_offline(self):
        self.capture()
        from blackboard.url_policy import canonical_ultra_course_url
        discovery_url = canonical_ultra_course_url('_1_1', site_config=EXAMPLE_SITE)
        with Store(self.root, create=True) as db:
            discovery_key = db.resource('panopto-discovery', discovery_url)
        self.exclude( [discovery_key], 'Panopto outside this review')
        session = SimpleNamespace(login=MagicMock(side_effect=AssertionError('login must not run')),
                                  fetcher=SimpleNamespace(), runner=MagicMock())
        with patch('blackboard.panopto_transcripts.discover_course_menu_panopto_links',
                   side_effect=AssertionError('dynamic discovery must not run')) as discover:
            result = svc.fetch(self.root, args(kind=['panopto'], refresh=True), session)
        self.assertTrue(result['complete'])
        self.assertEqual(result['results'][0]['status'], 'exclude')
        discover.assert_not_called()
        session.login.assert_not_called()

    def test_acquisition_reuses_verified_evidence_single_hash_and_testzip(self):
        from blackboard.content_rules import sha256_file as real_sha256_file

        self.capture()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('[Content_Types].xml', '<Types/>')
            z.writestr('ppt/presentation.xml', '<presentation/>')
        pptx_bytes = buf.getvalue()

        sha_calls = 0
        zip_validate_calls = 0
        orig_validate_zip = resource_store._validate_zip_container

        def counted_sha256(path):
            nonlocal sha_calls
            sha_calls += 1
            return real_sha256_file(path)

        def counted_validate_zip(*args, **kwargs):
            nonlocal zip_validate_calls
            zip_validate_calls += 1
            return orig_validate_zip(*args, **kwargs)

        def fake_download(href, temp_path, *, url_policy=None):
            Path(temp_path).parent.mkdir(parents=True, exist_ok=True)
            Path(temp_path).write_bytes(pptx_bytes)
            return SimpleNamespace(effective_url=href, content_disposition=None)

        session = SimpleNamespace(transport=lambda: (None, SimpleNamespace(download=fake_download)))
        attachment = Attachment('slides.pptx', URL, original_filename='slides.pptx')

        with (
            patch.object(resource_store, 'sha256_file', side_effect=counted_sha256),
            patch.object(resource_store, '_validate_zip_container', side_effect=counted_validate_zip),
        ):
            with Store(self.root, create=True) as db:
                key = db.resource('attachments', URL)
                with db.acquisition(key, 'snapshot') as acq:
                    acq.result = providers.attachment_download(
                        session, attachment, Path('Week_1/slides.pptx'), acq.stage, site_config=EXAMPLE_SITE
                    )
                self.assertEqual(acq.outcome['status'], 'downloaded')
                self.assertEqual(db._prepared_source_hashes, {})

        self.assertEqual(sha_calls, 1)
        self.assertEqual(zip_validate_calls, 1)
        state_text = (self.root / '_blackboard/state.json').read_text(encoding='utf-8')
        self.assertNotIn('_verified_evidence', state_text)
        self.assertEqual(len(acq.verified_evidence), 1)
        self.assertEqual(json.loads(json.dumps(acq.result)), acq.result)
        self.assertTrue((self.root / 'Week_1/slides.pptx').is_file())

    def test_publish_detects_staged_file_modified_or_symlinked_after_prepare(self):
        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            attempt = db.start(key, 'snapshot')
            staged = self.root / 'staged-a.pdf'
            staged.write_bytes(PDF)
            db.prepare(attempt, [(staged, Path('Week_1/a.pdf'))])
            self.assertIn(attempt, db._prepared_source_hashes)
            staged.write_bytes(PDF + b'tampered')
            with self.assertRaises(ArchiveIntegrityError):
                db.publish(attempt)
            self.assertNotIn(attempt, db._prepared_source_hashes)

            # Also verify symlink swap is rejected even if target has identical bytes.
            db.finish(attempt, 'failed', {'error': 'cleanup'})
            attempt2 = db.start(key, 'snapshot')
            staged2 = self.root / 'staged-b.pdf'
            staged2.write_bytes(PDF)
            copy_file = self.root / 'copy-b.pdf'
            copy_file.write_bytes(PDF)
            db.prepare(attempt2, [(staged2, Path('Week_1/b.pdf'))])
            staged2.unlink()
            staged2.symlink_to(copy_file)
            with self.assertRaises(ArchiveIntegrityError):
                db.publish(attempt2)
            self.assertNotIn(attempt2, db._prepared_source_hashes)

    def test_acquisition_invalidates_verified_evidence_for_rewritten_json(self):
        from blackboard.content_rules import sha256_file as real_sha256_file

        self.capture()
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            with db.acquisition(key, 'snapshot') as acq:
                target = acq.stage / 'meta.json'
                target.write_text(json.dumps({'path': str(acq.stage / 'item.pdf')}), encoding='utf-8')
                ev = file_evidence(target)
                stat_key = resource_store.file_stat_key(target)
                resource_store.record_stage_evidence(target, stat_key, ev)
                acq.result = {'status': 'downloaded'}
            self.assertEqual(acq.outcome['status'], 'downloaded')
            published_path = self.root / 'meta.json'
            registered_sha = db.files(key=key)[0]['sha256']
            self.assertEqual(registered_sha, real_sha256_file(published_path))
            self.assertIn(str(self.root), published_path.read_text(encoding='utf-8'))

    def test_file_evidence_accepts_valid_zip_and_office_containers(self):

        containers = {
            'archive.zip': [('notes.txt', 'hello world')],
            'sheet.xlsx': [('[Content_Types].xml', '<Types/>'), ('xl/workbook.xml', '<workbook>' + (' ' * 500_000) + '</workbook>')],
            'doc.docx': [('[Content_Types].xml', '<Types/>'), ('word/document.xml', '<document/>')],
            'slides.pptx': [('[Content_Types].xml', '<Types/>'), ('ppt/presentation.xml', '<presentation/>')],
        }
        for filename, entries in containers.items():
            with self.subTest(filename=filename):
                path = self.root / filename
                with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                    for member_name, payload in entries:
                        zf.writestr(member_name, payload)
                ev = file_evidence(path)
                self.assertEqual(ev['size'], path.stat().st_size)
                self.assertEqual(ev['validation'], 'signature-container')

        missing_prefix = self.root / 'invalid.xlsx'
        with zipfile.ZipFile(missing_prefix, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('[Content_Types].xml', '<Types/>')
            zf.writestr('other/file.xml', '<other/>')
        with self.assertRaises(ArchiveIntegrityError):
            file_evidence(missing_prefix)

    def test_file_evidence_and_validate_reject_high_ratio_zip_bomb(self):

        bomb_path = self.root / 'bomb.zip'
        chunk = b'\x00' * (1024 * 1024)
        with (
            zipfile.ZipFile(bomb_path, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf,
            zf.open('zeros.bin', 'w') as member,
        ):
            for _ in range(20):
                member.write(chunk)

        start = time.monotonic()
        with self.assertRaises(ArchiveIntegrityError) as ctx:
            file_evidence(bomb_path)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 2.0)
        self.assertIn('ratio', str(ctx.exception).lower())

        # Register bomb.zip in a course archive and verify CLI validate rejects it cleanly.
        self.capture([page(attachments=False)])
        with Store(self.root, create=True) as db:
            key = db.resource('attachments', URL)
            attempt = db.start(key, 'snapshot')
            valid_zip = self.root / 'staged.zip'
            with zipfile.ZipFile(valid_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr('ok.txt', 'ok')
            db.prepare(attempt, [(valid_zip, Path('Week_1/bomb.zip'))])
            db.publish(attempt)
        (self.root / 'Week_1/bomb.zip').write_bytes(bomb_path.read_bytes())

        out = io.StringIO()
        start = time.monotonic()
        with contextlib.redirect_stdout(out):
            code = main(['validate', '--root', str(self.root)])
        elapsed = time.monotonic() - start
        payload = json.loads(out.getvalue())
        self.assertLess(elapsed, 2.0)
        self.assertEqual(code, 3)
        self.assertFalse(payload['ok'])
        self.assertTrue(any('bomb.zip' in issue and 'ratio' in issue.lower() for issue in payload['data']['issues']))

    def test_validate_zip_container_accepts_large_low_ratio_archive_over_1gib(self):
        one_mib = 1024 * 1024
        chunk_count = 1536  # 1.5 GiB uncompressed
        uncompressed_size = chunk_count * one_mib
        archive_size = uncompressed_size  # 1:1 stored ratio (e.g. course videos or dataset)
        shared_chunk = b'\x00' * one_mib

        class _FakeMember:
            def __init__(self, remaining: int):
                self._remaining = remaining

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int = -1) -> bytes:
                if self._remaining <= 0:
                    return b''
                n = self._remaining if size < 0 else min(size, self._remaining)
                self._remaining -= n
                return shared_chunk if n == one_mib else shared_chunk[:n]

        fake_info = SimpleNamespace(filename='lecture_videos.mp4', file_size=uncompressed_size)
        fake_zip = SimpleNamespace(
            infolist=lambda: [fake_info],
            open=lambda info, mode='r': _FakeMember(uncompressed_size),
        )

        # Legitimate >1 GiB low-ratio archive passes validation.
        resource_store._validate_zip_container(fake_zip, archive_size=archive_size)

        # The same >1 GiB payload packed into a tiny archive still trips the compression ratio limit.
        with self.assertRaises(ArchiveIntegrityError) as ctx:
            resource_store._validate_zip_container(fake_zip, archive_size=1_500_000)
        self.assertIn('ratio', str(ctx.exception).lower())

    def test_file_evidence_rejects_zip_exceeding_entry_count_limit(self):

        path = self.root / 'many.zip'
        with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for idx in range(6):
                zf.writestr(f'file_{idx}.txt', 'x')

        with patch.object(resource_store, 'MAX_ZIP_ENTRIES', 5), self.assertRaises(ArchiveIntegrityError) as ctx:
            file_evidence(path)
        self.assertIn('entry count', str(ctx.exception).lower())

    def test_file_evidence_rejects_forged_zip_size_header_during_streaming(self):
        import struct

        bomb_path = self.root / 'forged.zip'
        uncompressed_size = 12 * 1024 * 1024
        with zipfile.ZipFile(bomb_path, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr('zeros.bin', b'\x00' * uncompressed_size)

        # Spoof the declared uncompressed file_size in both local and central headers to 10 bytes.
        raw = bytearray(bomb_path.read_bytes())
        orig_bytes = struct.pack('<I', uncompressed_size)
        spoofed_bytes = struct.pack('<I', 10)
        self.assertGreaterEqual(raw.count(orig_bytes), 2)
        raw = raw.replace(orig_bytes, spoofed_bytes)
        bomb_path.write_bytes(bytes(raw))

        with zipfile.ZipFile(bomb_path) as zf:
            self.assertEqual(zf.infolist()[0].file_size, 10)

        with self.assertRaises(ArchiveIntegrityError):
            file_evidence(bomb_path)

        # Also verify the streaming byte/ratio guard directly when a member yields more bytes than declared.
        fake_info = SimpleNamespace(filename='zeros.bin', file_size=10)
        fake_zip = SimpleNamespace(
            infolist=lambda: [fake_info],
            open=lambda info, mode='r': io.BytesIO(b'\x00' * (12 * 1024 * 1024)),
        )
        with self.assertRaises(ArchiveIntegrityError) as ctx:
            resource_store._validate_zip_container(fake_zip, archive_size=12_000)
        self.assertIn('ratio', str(ctx.exception).lower())

    def test_file_evidence_rejects_corrupted_zip_member_crc(self):

        path = self.root / 'corrupt.zip'
        with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_STORED) as zf:
            zf.writestr('hello.txt', b'hello world')

        raw = bytearray(path.read_bytes())
        idx = raw.index(b'hello world')
        raw[idx] ^= 0xFF
        path.write_bytes(bytes(raw))

        with self.assertRaises(ArchiveIntegrityError):
            file_evidence(path)

    def test_file_evidence_validates_epub_container(self):

        valid_epub = self.root / 'book.epub'
        with zipfile.ZipFile(valid_epub, 'w', compression=zipfile.ZIP_STORED) as zf:
            zf.writestr('mimetype', b'application/epub+zip')
            zf.writestr('META-INF/container.xml', '<container/>')
        ev = file_evidence(valid_epub)
        self.assertEqual(ev['size'], valid_epub.stat().st_size)
        self.assertEqual(ev['validation'], 'signature-container')

        missing_mimetype = self.root / 'missing.epub'
        with zipfile.ZipFile(missing_mimetype, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('META-INF/container.xml', '<container/>')
        with self.assertRaises(ArchiveIntegrityError):
            file_evidence(missing_mimetype)

        wrong_mimetype = self.root / 'wrong.epub'
        with zipfile.ZipFile(wrong_mimetype, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('mimetype', b'application/octet-stream')
        with self.assertRaises(ArchiveIntegrityError):
            file_evidence(wrong_mimetype)

        not_a_zip = self.root / 'html.epub'
        not_a_zip.write_text('<html>login</html>', encoding='utf-8')
        with self.assertRaises(ArchiveIntegrityError):
            file_evidence(not_a_zip)

        padded_whitespace_epub = self.root / 'whitespace.epub'
        with zipfile.ZipFile(padded_whitespace_epub, 'w', compression=zipfile.ZIP_STORED) as zf:
            zf.writestr('mimetype', b'  application/epub+zip\r\n')
            zf.writestr('META-INF/container.xml', '<container/>')
        ev = file_evidence(padded_whitespace_epub)
        self.assertEqual(ev['validation'], 'signature-container')

    def test_file_evidence_rejects_oversized_epub_mimetype_with_bounded_memory(self):
        import struct
        import tracemalloc

        oversized_payload = b' ' * (20 * 1024 * 1024) + b'application/epub+zip'
        pad_bytes = b'A' * (250 * 1024)

        honest_epub = self.root / 'oversized_mimetype.epub'
        with zipfile.ZipFile(honest_epub, 'w') as zf:
            zf.writestr('mimetype', oversized_payload, compress_type=zipfile.ZIP_DEFLATED)
            zf.writestr('pad.bin', pad_bytes, compress_type=zipfile.ZIP_STORED)

        spoofed_epub = self.root / 'spoofed_mimetype.epub'
        raw = bytearray(honest_epub.read_bytes())
        orig_size_bytes = struct.pack('<I', len(oversized_payload))
        spoofed_size_bytes = struct.pack('<I', len(b'application/epub+zip'))
        self.assertGreaterEqual(raw.count(orig_size_bytes), 2)
        spoofed_epub.write_bytes(bytes(raw.replace(orig_size_bytes, spoofed_size_bytes)))
        with zipfile.ZipFile(spoofed_epub) as zf:
            self.assertEqual(zf.getinfo('mimetype').file_size, len(b'application/epub+zip'))

        for label, epub_path, expect_mimetype_msg in (
            ('honest', honest_epub, True),
            ('spoofed_header', spoofed_epub, False),
        ):
            with self.subTest(case=label):
                tracemalloc.start()
                try:
                    with self.assertRaises(ArchiveIntegrityError) as ctx:
                        file_evidence(epub_path)
                finally:
                    _, peak_bytes = tracemalloc.get_traced_memory()
                    tracemalloc.stop()
                if expect_mimetype_msg:
                    self.assertIn('mimetype', str(ctx.exception).lower())
                self.assertLess(peak_bytes, 10 * 1024 * 1024)

        # Also verify the bounded read guard directly when info.file_size is spoofed
        # to <= MAX_EPUB_MIMETYPE_BYTES while the decompressed member stream is oversized.
        read_sizes: list[int] = []

        class _SpoofedMember:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int = -1) -> bytes:
                read_sizes.append(size)
                if size < 0:
                    return b' ' * (20 * 1024 * 1024) + b'application/epub+zip'
                return b' ' * size

        fake_info = SimpleNamespace(filename='mimetype', file_size=len(b'application/epub+zip'))

        class _FakeZipFile:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def getinfo(self, name: str):
                if name != 'mimetype':
                    raise KeyError(name)
                return fake_info

            def open(self, info, mode: str = 'r'):
                return _SpoofedMember()

        with (
            patch.object(resource_store.zipfile, 'ZipFile', _FakeZipFile),
            patch.object(resource_store, '_validate_zip_container', return_value=None),
        ):
            tracemalloc.start()
            try:
                with self.assertRaises(ArchiveIntegrityError) as ctx:
                    file_evidence(honest_epub)
            finally:
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()
        self.assertIn('mimetype', str(ctx.exception).lower())
        self.assertEqual(read_sizes, [resource_store.MAX_EPUB_MIMETYPE_BYTES + 1])
        self.assertLess(peak_bytes, 10 * 1024 * 1024)

    def test_validate_file_signature_rejects_encrypted_zip_office_and_epub_members(self):

        def _mark_encrypted(raw: bytes) -> bytes:
            data = bytearray(raw)
            for sig, flag_offset in ((b'PK\x03\x04', 6), (b'PK\x01\x02', 8)):
                pos = 0
                while True:
                    idx = data.find(sig, pos)
                    if idx < 0:
                        break
                    data[idx + flag_offset] |= 0x01
                    pos = idx + 4
            return bytes(data)

        cases = [
            ('encrypted.zip', [('secret.txt', b'classified')]),
            ('encrypted.docx', [('[Content_Types].xml', '<Types/>'), ('word/document.xml', '<w:document/>')]),
            ('encrypted.epub', [('mimetype', b'application/epub+zip'), ('META-INF/container.xml', '<container/>')]),
        ]
        for filename, entries in cases:
            with self.subTest(filename=filename):
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                    for member_name, payload in entries:
                        zf.writestr(member_name, payload)
                path = self.root / filename
                path.write_bytes(_mark_encrypted(buf.getvalue()))
                with self.assertRaises(ArchiveIntegrityError):
                    resource_store.validate_file_signature(path)

    def test_external_document_acquisition_hashes_once(self):
        from blackboard import external_documents as ed
        from blackboard import safe_fetch
        from blackboard.content_rules import sha256_file as real_sha256_file

        self.capture()
        buf_docx = io.BytesIO()
        with zipfile.ZipFile(buf_docx, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('[Content_Types].xml', '<Types/>')
            zf.writestr('word/document.xml', '<w:document/>')
        buf_epub = io.BytesIO()
        with zipfile.ZipFile(buf_epub, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('mimetype', b'application/epub+zip')
            zf.writestr('META-INF/container.xml', '<container/>')

        docs = [
            ('https://example.com/files/reading.pdf', PDF, '.pdf'),
            ('https://example.com/files/notes.docx', buf_docx.getvalue(), '.docx'),
            ('https://example.com/files/book.epub', buf_epub.getvalue(), '.epub'),
        ]

        doc_sha_calls: list[Path] = []

        def counted_sha256(path):
            p = Path(path)
            if p.suffix.lower() != '.json':
                doc_sha_calls.append(p)
            return real_sha256_file(p)

        for url, payload, suffix in docs:
            doc_sha_calls.clear()

            def fake_download(_self, _url, dest, *, headers=None, _payload=payload):
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(_payload)

            with (
                patch.object(safe_fetch.HttpFetcher, 'download', new=fake_download),
                patch.object(resource_store, 'sha256_file', side_effect=counted_sha256),
            ):
                with Store(self.root, create=True) as db:
                    key = db.resource('external-docs', url)
                    with db.acquisition(key, 'snapshot') as acq:
                        doc = ed.ExternalDoc(url, course_root=acq.stage, normalized_bucket='10_Week_01')
                        acq.result = ed.download_document(doc)
                    self.assertEqual(acq.outcome['status'], 'downloaded')

            self.assertEqual(len(doc_sha_calls), 1, f'Expected 1 sha256_file call for {suffix}, got {doc_sha_calls}')

        state_text = (self.root / '_blackboard/state.json').read_text(encoding='utf-8')
        self.assertNotIn('_verified_evidence', state_text)

    def test_validate_skips_sha256_and_preserves_signature_checks(self):

        self.capture([page(attachments=False)])
        staged_pdf = self.root / 'staged.pdf'
        staged_pdf.write_bytes(PDF)
        staged_docx = self.root / 'staged.docx'
        with zipfile.ZipFile(staged_docx, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('[Content_Types].xml', '<Types/>')
            zf.writestr('word/document.xml', '<w:document/>')
        staged_zip = self.root / 'staged.zip'
        with zipfile.ZipFile(staged_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('ok.txt', 'ok')

        with Store(self.root, create=True) as db:
            for idx, (src, rel) in enumerate([
                (staged_pdf, Path('Week_1/valid.pdf')),
                (staged_docx, Path('Week_1/valid.docx')),
                (staged_zip, Path('Week_1/archive.zip')),
            ]):
                key = db.resource('attachments', f'{URL}-{idx}')
                attempt = db.start(key, 'snapshot')
                db.prepare(attempt, [(src, rel)])
                db.publish(attempt)

        with patch.object(resource_store, 'sha256_file', side_effect=AssertionError('validate must not hash files')):
            for deep in (False, True):
                with self.subTest(deep=deep):
                    result = svc.validate(self.root, site_config=EXAMPLE_SITE, deep=deep)
                    self.assertTrue(result['ok'])
                    self.assertEqual(result['issues'], [])
                    self.assertEqual(result['files'], 3)

        # Truncate the registered PDF and replace the ZIP with a high-ratio ZIP bomb.
        (self.root / 'Week_1/valid.pdf').write_bytes(b'%PDF-1.4\ntruncated without eof\n')
        chunk = b'\x00' * (1024 * 1024)
        with (
            zipfile.ZipFile(self.root / 'Week_1/archive.zip', 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf,
            zf.open('zeros.bin', 'w') as member,
        ):
            for _ in range(20):
                member.write(chunk)

        with patch.object(resource_store, 'sha256_file', side_effect=AssertionError('validate must not hash files')):
            damaged = svc.validate(self.root, site_config=EXAMPLE_SITE)
        self.assertFalse(damaged['ok'])
        self.assertIn('Week_1/valid.pdf: Incomplete PDF: EOF marker missing', damaged['issues'])
        self.assertTrue(
            any('Week_1/archive.zip: ZIP compression ratio exceeds limit' in issue for issue in damaged['issues']),
            damaged['issues'],
        )

    @staticmethod
    def _make_zip_bytes(*, flag_bits_or: int = 0, compress_method: int | None = None) -> bytes:
        import struct

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_STORED) as zf:
            zf.writestr('entry.txt', b'hello world')
        raw = bytearray(buf.getvalue())
        cd_offset = raw.index(b'PK\x01\x02')
        if flag_bits_or:
            local_flags = struct.unpack_from('<H', raw, 6)[0] | flag_bits_or
            cd_flags = struct.unpack_from('<H', raw, cd_offset + 8)[0] | flag_bits_or
            struct.pack_into('<H', raw, 6, local_flags)
            struct.pack_into('<H', raw, cd_offset + 8, cd_flags)
        if compress_method is not None:
            struct.pack_into('<H', raw, 8, compress_method)
            struct.pack_into('<H', raw, cd_offset + 10, compress_method)
        return bytes(raw)

    _DEEP_JSON = b'[' * 2_000 + b']' * 2_000

    @classmethod
    @contextlib.contextmanager
    def _force_deep_json_recursion_error(cls):
        real_loads = json.loads
        deep_text = cls._DEEP_JSON.decode('utf-8')

        def loads_with_depth_limit(s, *args, **kwargs):
            if s == deep_text:
                raise RecursionError('maximum recursion depth exceeded')
            return real_loads(s, *args, **kwargs)

        with patch.object(resource_store.json, 'loads', side_effect=loads_with_depth_limit):
            yield

    def test_file_evidence_and_acquisition_normalize_invalid_container_and_text_errors(self):
        cases = [
            ('encrypted.zip', self._make_zip_bytes(flag_bits_or=0x1), 'Expected Office/ZIP container'),
            ('unsupported.zip', self._make_zip_bytes(compress_method=9), 'Expected Office/ZIP container'),
            ('encrypted.epub', self._make_zip_bytes(flag_bits_or=0x1), 'Expected EPUB container'),
            ('unsupported.epub', self._make_zip_bytes(compress_method=9), 'Expected EPUB container'),
            ('reading.ris', b'\xff\xfeTY  - BOOK\nER  -\n', 'Invalid RIS records'),
            ('captions.json', b'{invalid', 'Invalid JSON document'),
            ('non_utf8.json', b'\xff\xfe{}', 'Invalid JSON document'),
            ('deep.json', self._DEEP_JSON, 'Invalid JSON document'),
        ]
        with self._force_deep_json_recursion_error():
            for idx, (filename, payload, expected_msg) in enumerate(cases):
                with self.subTest(filename=filename):
                    sample = self.root / f'sample-{idx}-{filename}'
                    sample.write_bytes(payload)
                    with self.assertRaises(ArchiveIntegrityError) as ctx:
                        file_evidence(sample, filename)
                    self.assertIn(expected_msg, str(ctx.exception))

                    case_root = self.root / f'case-{idx}'
                    case_root.mkdir()
                    with Store(case_root, create=True) as store:
                        key = store.resource('attachments', f'{URL}-{idx}', {'destination': f'files/{filename}'})
                        with store.acquisition(key, 'snap-1') as acq:
                            target = acq.stage / 'files' / filename
                            target.parent.mkdir(parents=True, exist_ok=True)
                            temp = target.with_name(target.name + '.part')
                            temp.write_bytes(payload)
                            file_evidence(temp, target.name)
                            temp.replace(target)
                            acq.result = {'status': 'downloaded'}
                        self.assertIsNotNone(acq.outcome)
                        self.assertEqual(acq.outcome['status'], 'failed')
                        self.assertIn(expected_msg, acq.outcome['error'])
                        self.assertEqual(store.pending_ids(), [])

    def test_collect_stage_sources_normalizes_invalid_staged_text_and_json_errors(self):
        cases = [
            ('notes.md', b'\xff\xfeinvalid'),
            ('captions.vtt', b'\xff\xfeWEBVTT\n'),
            ('captions.srt', b'\xff\xfe1\n00:00:00,000 --> 00:00:01,000\nhi\n'),
            ('broken.json', b'{invalid'),
            ('deep.json', self._DEEP_JSON),
        ]
        with self._force_deep_json_recursion_error():
            for idx, (filename, payload) in enumerate(cases):
                with self.subTest(filename=filename):
                    case_root = self.root / f'stage-case-{idx}'
                    case_root.mkdir()
                    with Store(case_root, create=True) as store:
                        key = store.resource('attachments', f'{URL}-stage-{idx}', {'destination': f'files/{filename}'})
                        with store.acquisition(key, 'snap-1') as acq:
                            target = acq.stage / 'files' / filename
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(payload)
                            acq.result = {'status': 'downloaded'}
                        self.assertIsNotNone(acq.outcome)
                        self.assertEqual(acq.outcome['status'], 'failed')
                        self.assertEqual(store.pending_ids(), [])

    def test_batch_attachment_fetch_continues_after_normalized_signature_errors(self):
        cases = [
            ('encrypted.zip', self._make_zip_bytes(flag_bits_or=0x1)),
            ('unsupported.zip', self._make_zip_bytes(compress_method=9)),
            ('encrypted.epub', self._make_zip_bytes(flag_bits_or=0x1)),
            ('unsupported.epub', self._make_zip_bytes(compress_method=9)),
            ('reading.ris', b'\xff\xfeTY  - BOOK\nER  -\n'),
            ('captions.json', b'{invalid'),
            ('deep.json', self._DEEP_JSON),
        ]
        with self._force_deep_json_recursion_error():
            for idx, (bad_name, bad_payload) in enumerate(cases):
                with self.subTest(bad_name=bad_name):
                    course_root = self.root / f'batch-{idx}'
                    bad_url = URL.replace('123_1', f'bad_{idx}_1')
                    good_url = URL.replace('123_1', f'good_{idx}_1')
                    batch_page = replace(
                        page(),
                        attachments=[
                            Attachment(bad_name, bad_url),
                            Attachment('lecture.pdf', good_url),
                        ],
                    )
                    svc.capture(
                        course_root,
                        '_1_1',
                        None,
                        pages=[batch_page],
                        source_status={'rest': {'errors': []}},
                        site_config=EXAMPLE_SITE,
                    )

                    def download(url, dest, *, _bad_url=bad_url, _bad_payload=bad_payload, **kw):
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(_bad_payload if url == _bad_url else PDF)
                        return SimpleNamespace(content_disposition=None, effective_url=url)

                    fetcher = SimpleNamespace(download=MagicMock(side_effect=download))
                    session = SimpleNamespace(transport=lambda fetcher=fetcher: (None, fetcher))
                    result = svc.fetch(course_root, args(), session, site_config=EXAMPLE_SITE)
                    self.assertEqual(result['outcome'], 'partial')
                    self.assertEqual(len(result['results']), 2)
                    self.assertEqual(result['results'][0]['status'], 'failed')
                    self.assertEqual(result['results'][1]['status'], 'downloaded')
                    with Store(course_root) as store:
                        self.assertEqual(store.pending_ids(), [])
                        files = store.files()
                        self.assertEqual(len(files), 1)
                        self.assertEqual((course_root / files[0]['path']).read_bytes(), PDF)

    def test_validate_file_signature_rejects_oversized_and_malformed_json_and_ris(self):
        json_path = self.root / 'captions.json'
        json_path.write_text('[{"text": "hello"}]', encoding='utf-8')
        self.assertEqual(
            resource_store.validate_file_signature(json_path, 'captions.json'),
            json_path.stat().st_size,
        )

        with patch.object(resource_store, 'MAX_IN_MEMORY_TEXT_BYTES', 8), self.assertRaises(ArchiveIntegrityError) as ctx:
            resource_store.validate_file_signature(json_path, 'captions.json')
        self.assertIn('size limit', str(ctx.exception).lower())

        bad_json = self.root / 'broken.json'
        bad_json.write_text('{not valid json', encoding='utf-8')
        with self.assertRaises(ArchiveIntegrityError):
            resource_store.validate_file_signature(bad_json, 'broken.json')

        bad_utf8_json = self.root / 'bad_utf8.json'
        bad_utf8_json.write_bytes(b'\xff\xfe{}')
        with self.assertRaises(ArchiveIntegrityError):
            resource_store.validate_file_signature(bad_utf8_json, 'bad_utf8.json')

        bom_crlf_ris = self.root / 'reading.ris'
        bom_crlf_ris.write_bytes(b'\xef\xbb\xbfTY  - BOOK\r\nTI  - Example\r\nER  - \r\n')
        self.assertEqual(
            resource_store.validate_file_signature(bom_crlf_ris, 'reading.ris'),
            bom_crlf_ris.stat().st_size,
        )

        with patch.object(resource_store, 'MAX_IN_MEMORY_TEXT_BYTES', 8), self.assertRaises(ArchiveIntegrityError) as ctx:
            resource_store.validate_file_signature(bom_crlf_ris, 'reading.ris')
        self.assertIn('size limit', str(ctx.exception).lower())

        bad_utf8_ris = self.root / 'bad_utf8.ris'
        bad_utf8_ris.write_bytes(b'\xff\xfeTY  - BOOK\nER  -\n')
        with self.assertRaises(ArchiveIntegrityError):
            resource_store.validate_file_signature(bad_utf8_ris, 'bad_utf8.ris')

    def test_acquisition_rejects_oversized_staged_text_and_json_files(self):
        self.capture([page(attachments=False)])
        with Store(self.root, create=True) as db:
            for ext, payload in [
                ('.json', '{"items": ["hello world"]}'),
                ('.md', '# Heading\nSome markdown content\n'),
                ('.vtt', 'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n'),
                ('.srt', '1\n00:00:00,000 --> 00:00:01,000\nHello\n'),
            ]:
                with self.subTest(ext=ext):
                    key = db.resource('attachments', f'{URL}/oversized{ext}')
                    with patch.object(resource_store, 'MAX_IN_MEMORY_TEXT_BYTES', 8):
                        with db.acquisition(key, 'snap-1') as acq:
                            (acq.stage / f'oversized{ext}').write_text(payload, encoding='utf-8')
                            acq.result = {'status': 'downloaded'}
                    self.assertEqual(acq.outcome['status'], 'failed')
                    self.assertIn('size limit', acq.outcome['error'].lower())

    def test_ris_entry_count_streams_bom_crlf_and_enforces_size_limit(self):
        from blackboard import reading_lists

        ris_path = self.root / 'list.ris'
        ris_path.write_bytes(
            b'\xef\xbb\xbfTY  - BOOK\r\nTI  - One\r\nER  -  \r\nTY  - JOUR\r\nTI  - Two\r\nER  -\r\n'
        )
        self.assertEqual(reading_lists.ris_entry_count(ris_path), 2)

        with patch.object(resource_store, 'MAX_IN_MEMORY_TEXT_BYTES', 16):
            self.assertEqual(reading_lists.ris_entry_count(ris_path), 0)

    def test_fetch_reuses_single_store_across_modes(self):
        from blackboard import panopto_transcripts as pan
        from blackboard.url_policy import canonical_ultra_course_url

        self.capture()
        discovery_url = canonical_ultra_course_url('_1_1', site_config=EXAMPLE_SITE)
        recording_url = f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=11111111-1111-1111-1111-111111111111'
        discovery_key = resource_id('panopto-discovery', discovery_url)
        attachment_key = resource_id('attachments', URL)

        def fake_download(url, dest, **_kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF)
            return SimpleNamespace(content_disposition='', effective_url='https://cdn.example.edu/files/v1/reading.pdf')

        session = SimpleNamespace(
            transport=lambda: (MagicMock(), SimpleNamespace(
                download=fake_download,
                probe=lambda _url, **_kw: {'effective_url': 'https://cdn.example.edu/files/v1/reading.pdf'},
            )),
            runner=MagicMock(),
            close=lambda: None,
        )

        # Prime attachment so incremental fetch exercises reuse + probe path.
        with patch.object(pan, 'discover_course_menu_panopto_links', return_value=[]):
            first = svc.fetch(self.root, args(kind=['attachments', 'panopto']), session, site_config=EXAMPLE_SITE)
        self.assertEqual(first['outcome'], 'complete')

        orig_init = Store.__init__
        orig_check = Store.check

        def run_counted(fn):
            init_calls = []
            full_check_calls = 0

            def wrapped_init(store_self, *a, **kw):
                orig_init(store_self, *a, **kw)
                init_calls.append(store_self.writable)

            def wrapped_check(store_self, *, keys=None):
                nonlocal full_check_calls
                if keys is None:
                    full_check_calls += 1
                return orig_check(store_self, keys=keys)

            with patch.object(Store, '__init__', wrapped_init), patch.object(Store, 'check', wrapped_check):
                result = fn()
            return result, init_calls, full_check_calls

        with self.subTest('incremental'):
            with patch.object(pan, 'discover_course_menu_panopto_links', return_value=[]):
                res, inits, full_checks = run_counted(
                    lambda: svc.fetch(self.root, args(kind=['attachments', 'panopto']), session, site_config=EXAMPLE_SITE)
                )
            self.assertEqual(res['outcome'], 'complete')
            self.assertEqual(inits, [True])
            self.assertEqual(full_checks, 1)

        with self.subTest('dry-run'):
            res, inits, full_checks = run_counted(
                lambda: svc.fetch(self.root, args(kind=['attachments', 'panopto'], dry_run=True), session, site_config=EXAMPLE_SITE)
            )
            self.assertTrue(res['dry_run'])
            self.assertEqual(inits, [False])
            self.assertEqual(full_checks, 1)

        with self.subTest('panopto-discovery-only-retry'):
            recording_urls = [
                recording_url,
                f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=22222222-2222-2222-2222-222222222222',
                f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=33333333-3333-3333-3333-333333333333',
            ]
            discovered = [
                pan.PanoptoLink(url, course_root=self.root, link_title=f'Lecture {idx}')
                for idx, url in enumerate(recording_urls, start=1)
            ]
            with patch.object(pan, 'discover_course_menu_panopto_links', return_value=discovered):
                res, inits, full_checks = run_counted(
                    lambda: svc.fetch(
                        self.root,
                        args(kind=['panopto'], resource=[discovery_key], refresh=True),
                        session,
                        site_config=EXAMPLE_SITE,
                    )
                )
            self.assertEqual(res['outcome'], 'complete')
            self.assertEqual(inits, [True])
            self.assertEqual(full_checks, 1)
            with Store(self.root) as db:
                registered = db.registered_resources()
                for url in recording_urls:
                    self.assertIn(resource_id('panopto', url), registered)

        with self.subTest('decided-only'):
            self.exclude([attachment_key], 'excluded for test')
            res, inits, full_checks = run_counted(
                lambda: svc.fetch(self.root, args(resource=[attachment_key]), session, site_config=EXAMPLE_SITE)
            )
            self.assertEqual(res['outcome'], 'complete')
            self.assertEqual(res['results'][0]['status'], 'exclude')
            self.assertEqual(inits, [True])
            self.assertEqual(full_checks, 1)

    def test_panopto_discovery_batches_recording_registration_saves(self):
        from blackboard import panopto_transcripts as pan, providers
        from blackboard.archive_repository import ArchiveState
        from blackboard.url_policy import canonical_ultra_course_url

        self.capture()
        discovery_url = canonical_ultra_course_url('_1_1', site_config=EXAMPLE_SITE)
        discovery_key = resource_id('panopto-discovery', discovery_url)
        recording_urls = [
            f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id={idx:08x}-1111-1111-1111-111111111111'
            for idx in range(1, 6)
        ]
        session = SimpleNamespace(
            transport=lambda: (MagicMock(), MagicMock()),
            runner=MagicMock(),
            close=lambda: None,
        )
        orig_save = Store.save
        provider = providers.PanoptoProvider()
        archive = ArchiveState(self.root)
        tree = archive.existing_tree
        assert tree is not None
        pages = archive.verify_snapshot(tree, verify_page_files=False)
        snapshot = 'snap-1'

        def count_expand_registration_saves(*, pass_db: bool, urls: list[str], dry_run: bool = False) -> tuple[int, list[dict[str, object]]]:
            links = [
                pan.PanoptoLink(url, course_root=self.root, link_title=f'Lecture {idx}')
                for idx, url in enumerate(urls, start=1)
            ]
            # Prime cached discovery so expand only executes the registration block.
            with Store(self.root, create=True) as prime_db:
                dkey = prime_db.resource('panopto-discovery', discovery_url)
                attempt = prime_db.start(dkey, snapshot)
                prime_db.finish(attempt, 'complete', {
                    'links': [{'url': pan.canonical_viewer_url(link.url, site_config=EXAMPLE_SITE),
                               'title': link.link_title} for link in links],
                })
            ctx = providers.FetchContext(
                root=self.root,
                tree=tree,
                site=EXAMPLE_SITE,
                request=args(kind=['panopto'], resource=[discovery_key], dry_run=dry_run),
                snapshot=snapshot,
                pages=pages,
                session_factory=lambda: session,
            )
            save_calls = 0

            def wrapped_save(store_self, *a, **kw):
                nonlocal save_calls
                save_calls += 1
                return orig_save(store_self, *a, **kw)

            if pass_db:
                with Store(self.root, create=True) as db:
                    with patch.object(Store, 'save', wrapped_save):
                        _, results = provider.expand(ctx, [], catalog={}, decisions={}, db=db)
                    self.assertFalse(db._dirty)
            else:
                with patch.object(Store, 'save', wrapped_save):
                    _, results = provider.expand(ctx, [], catalog={}, decisions={}, db=None)
            return save_calls, results

        with self.subTest('caller-supplied-db-batches-into-single-save'):
            saves, results = count_expand_registration_saves(pass_db=True, urls=recording_urls)
            self.assertEqual(saves, 1)
            self.assertEqual(results, [{'resource_id': discovery_key, 'kind': 'panopto-discovery',
                                        'url': discovery_url, 'status': 'complete'}])
            with Store(self.root) as db:
                registered = db.registered_resources()
                for url in recording_urls:
                    self.assertIn(resource_id('panopto', url), registered)

        with self.subTest('reregistering-existing-recordings-triggers-zero-saves'):
            saves, results = count_expand_registration_saves(pass_db=True, urls=recording_urls)
            self.assertEqual(saves, 0)
            self.assertEqual(results[0]['status'], 'complete')

        with self.subTest('db-none-persists-all-recordings-with-single-save'):
            more_urls = [
                f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id={idx:08x}-2222-2222-2222-222222222222'
                for idx in range(1, 5)
            ]
            saves, results = count_expand_registration_saves(pass_db=False, urls=more_urls)
            self.assertEqual(saves, 1)
            self.assertEqual(results[0]['status'], 'complete')
            with Store(self.root) as db:
                registered = db.registered_resources()
                for url in more_urls:
                    self.assertIn(resource_id('panopto', url), registered)

        with self.subTest('dry-run-triggers-zero-saves'):
            dry_urls = [
                f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id=99999999-3333-3333-3333-333333333333'
            ]
            saves, results = count_expand_registration_saves(pass_db=True, urls=dry_urls, dry_run=True)
            self.assertEqual(saves, 0)
            self.assertEqual(results[0]['status'], 'planned')
            with Store(self.root) as db:
                self.assertNotIn(resource_id('panopto', dry_urls[0]), db.registered_resources())

        with self.subTest('fetch-discovery-only-retry-batches-registration-save'):
            fresh_urls = [
                f'{EXAMPLE_SITE.panopto_origin}/Panopto/Pages/Viewer.aspx?id={idx:08x}-4444-4444-4444-444444444444'
                for idx in range(1, 6)
            ]
            fresh_discovered = [
                pan.PanoptoLink(url, course_root=self.root, link_title=f'Fresh {idx}')
                for idx, url in enumerate(fresh_urls, start=1)
            ]
            save_calls_during_registration = 0
            orig_expand = providers.PanoptoProvider.expand

            def wrapped_expand(prov_self, *a, **kw):
                nonlocal save_calls_during_registration
                orig_finish = Store.finish
                after_discovery_finish = False

                def tracked_finish(store_self, *fa, **fkw):
                    nonlocal after_discovery_finish
                    res = orig_finish(store_self, *fa, **fkw)
                    after_discovery_finish = True
                    return res

                def tracked_save(store_self, *sa, **skw):
                    nonlocal save_calls_during_registration
                    if after_discovery_finish:
                        save_calls_during_registration += 1
                    return orig_save(store_self, *sa, **skw)

                with patch.object(Store, 'finish', tracked_finish), patch.object(Store, 'save', tracked_save):
                    return orig_expand(prov_self, *a, **kw)

            with (
                patch.object(pan, 'discover_course_menu_panopto_links', return_value=fresh_discovered),
                patch.object(providers.PanoptoProvider, 'expand', wrapped_expand),
            ):
                res = svc.fetch(
                    self.root,
                    args(kind=['panopto'], resource=[discovery_key], refresh=True),
                    session,
                    site_config=EXAMPLE_SITE,
                )
            self.assertEqual(res['outcome'], 'complete')
            self.assertEqual(save_calls_during_registration, 1)
            with Store(self.root) as db:
                registered = db.registered_resources()
                for url in fresh_urls:
                    self.assertIn(resource_id('panopto', url), registered)

    def test_cli_fetch_loads_archive_state_and_store_once(self):
        from blackboard.archive_repository import ArchiveState

        self.capture()
        orig_archive_init = ArchiveState.__init__
        orig_store_init = Store.__init__
        archive_inits = 0
        store_inits = 0

        def counted_archive_init(arch_self, *a, **kw):
            nonlocal archive_inits
            archive_inits += 1
            return orig_archive_init(arch_self, *a, **kw)

        def counted_store_init(store_self, *a, **kw):
            nonlocal store_inits
            store_inits += 1
            return orig_store_init(store_self, *a, **kw)

        output = io.StringIO()
        with patch.object(ArchiveState, '__init__', counted_archive_init), \
                patch.object(Store, '__init__', counted_store_init), \
                contextlib.redirect_stdout(output):
            code = main(['pull', '--files-only', '--root', str(self.root), '--kind', 'attachments', '--dry-run'])
        self.assertEqual(code, 0)
        self.assertEqual(archive_inits, 1)
        self.assertEqual(store_inits, 1)

    def test_cli_sync_does_not_pass_stale_archive_state_to_fetch(self):
        self.capture()
        captured_kwargs = {}

        def fake_fetch(root, request, session, **kwargs):
            captured_kwargs.update(kwargs)
            return {'snapshot': 'new-snap', 'results': [], 'recovered': [], 'complete': True, 'outcome': 'complete'}

        output = io.StringIO()
        with patch.object(svc, 'Session'), \
                patch.object(svc, 'capture', return_value={'snapshot': 'new-snap', 'published': True, 'outcome': 'complete'}), \
                patch.object(svc, 'fetch', side_effect=fake_fetch) as fetch_mock, \
                contextlib.redirect_stdout(output):
            code = main(['pull', '_1_1', '--root', str(self.root)])
        self.assertEqual(code, 0)
        fetch_mock.assert_called_once()
        self.assertIsNone(captured_kwargs.get('archive'))

    def test_store_writable_flag_and_missing_tree_precedence(self):
        with self.assertRaises(ArchiveIntegrityError):
            Store(self.root, create=False, writable=True)

        # Missing course-tree.json takes precedence over missing state.json in fetch().
        with self.assertRaises(ArchiveIntegrityError) as ctx:
            svc.fetch(self.root, args(), None, site_config=EXAMPLE_SITE)
        self.assertNotIn('State missing', str(ctx.exception))

        # Dry-run Store enforces read-only mode even when state.json exists.
        self.capture()
        with Store(self.root, create=False, writable=False) as ro_db:
            self.assertFalse(ro_db.writable)
            with self.assertRaises(ArchiveIntegrityError):
                ro_db.save()


class MaterializeReuseTests(unittest.TestCase):
    """materialize() reuse scope, revision-probe failures and the remote length signal."""
    setUp = CourseTests.setUp
    tearDown = CourseTests.tearDown
    capture = CourseTests.capture

    def test_reuse_scope_follows_resource_kind(self):
        self.capture()
        launch = EXAMPLE_SITE.origin + '/webapps/blackboard/execute/blti/launchPlacement?blti_placement_id=_1_1'
        previous = {
            ('youtube', 'https://www.youtube.com/watch?v=captured'): 'downloaded',
            ('youtube', 'https://www.youtube.com/watch?v=uncaptioned'): 'no-captions',
            ('external-docs', 'https://public.example.edu/reading.pdf'): 'downloaded',
            ('reading-list', launch + '?export_format=ris'): 'downloaded',
            ('panopto', EXAMPLE_SITE.panopto_origin + '/Panopto/Pages/Viewer.aspx?id=rec-1'): 'downloaded',
        }
        with Store(self.root, create=True) as db:
            for (kind, url), status in previous.items():
                with db.acquisition(db.resource(kind, url), 'snap-1') as acq:
                    (acq.stage / 'earlier.txt').write_text('earlier')
                    acq.result = {'status': status}

        def refetched(stage):
            (stage / 'again.txt').write_text('again')
            return {'status': 'downloaded'}

        ctx = providers.FetchContext(root=self.root, tree={}, pages=[], site=EXAMPLE_SITE, request=args(),
                                     snapshot='snap-1', session_factory=lambda: None)

        def statuses(snapshot, **options):
            ctx.snapshot = snapshot
            with Store(self.root, create=True) as db:
                rows = [svc.materialize(db, providers.WorkItem(kind, url, {}, refetched), ctx,
                                        providers.REGISTRY[kind], **options)
                        for kind, url in previous]
            return [row['status'] for row in rows]

        self.assertEqual(statuses('snap-1'), ['skipped'] * 5)
        # A new snapshot keeps stable kinds; the caption-less video and the
        # term-scoped reading list and recording are read again.
        self.assertEqual(statuses('snap-2'), ['skipped', 'downloaded', 'skipped', 'downloaded', 'downloaded'])
        self.assertEqual(statuses('snap-2', refresh=True), ['downloaded'] * 5)

    def test_uncaptioned_video_is_retried_per_snapshot_until_captured(self):
        from blackboard import youtube_transcripts as yt

        self.capture()
        url = 'https://www.youtube.com/watch?v=abc123'
        link = yt.YouTubeLink(url, course_root=self.root, link_title='Lecture')
        planned = [{'resource_id': svc.resource_id('youtube', url), 'kind': 'youtube', 'url': url, 'metadata': {}}]
        static = [{'resource_id': planned[0]['resource_id'], 'kind': 'youtube', 'url': url, 'metadata': {}, 'source': link}]
        attempts = []

        def save(link_arg, meta, **kwargs):
            attempts.append(meta)
            if len(attempts) < 2:
                return {'status': 'no-captions'}
            (link_arg.course_root / 'transcript.vtt').write_text('WEBVTT\n')
            return {'status': 'downloaded'}

        session = SimpleNamespace(login=MagicMock(), fetcher=SimpleNamespace(), runner=MagicMock(),
                                  transport=lambda: (None, SimpleNamespace()))

        def fetch():
            return svc.fetch(self.root, args(kind=['youtube']), session)['results'][0]['status']

        with patch.object(providers, 'plan_resources', return_value=static), \
             patch.object(providers, 'plan_catalog', return_value=planned), \
             patch.object(yt, 'fetch_video_metadata', return_value={'title': 'Lecture'}), \
             patch.object(yt, 'save_transcripts', side_effect=save) as save_transcripts:
            self.assertEqual(fetch(), 'no-captions')
            self.assertEqual(fetch(), 'skipped')      # same snapshot: the verdict stands
            self.capture()                             # new snapshot: the video is asked again
            self.assertEqual(fetch(), 'downloaded')
            self.assertEqual(fetch(), 'skipped')      # captured once: stable
            self.capture()
            self.assertEqual(fetch(), 'skipped')      # and it survives the next snapshot
        self.assertEqual(save_transcripts.call_count, 2)

    def fetched_attachment(self):
        """A one-attachment fetch whose remote revision and failures a test controls."""
        remote = [{'effective_url': 'https://cdn.example.com/one'}]

        def probe(*a, **kw):
            value = remote[0]
            if isinstance(value, BaseException):
                raise value
            return value

        def download(url, dest, **kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF)
            return SimpleNamespace(content_disposition=None, effective_url='https://cdn.example.com/one')

        fetcher = SimpleNamespace(download=MagicMock(side_effect=download), probe=MagicMock(side_effect=probe))
        session = SimpleNamespace(fetcher=fetcher, runner=MagicMock(), transport=lambda: (None, fetcher))
        return remote, fetcher, lambda: svc.fetch(self.root, args(), session)

    def test_unreachable_revision_probe_keeps_local_copy_and_its_state(self):
        self.capture()
        remote, fetcher, fetch = self.fetched_attachment()
        key = fetch()['results'][0]['resource_id']
        second = self.capture()['snapshot']
        state_path = self.root / '_blackboard/state.json'

        def resource():
            with state_path.open() as f:
                return json.load(f)['resources'][key]

        before = resource()
        for failure, reason in ((None, 'Remote revision check failed'),
                                (FetchError('remote unreachable'), 'remote unreachable'),
                                (OSError('connection reset'), 'connection reset')):
            with self.subTest(failure=failure):
                remote[0] = failure
                result = fetch()
                self.assertEqual(result['outcome'], 'complete', result)
                row = result['results'][0]
                self.assertEqual((row['status'], row['revision_check_skipped'], row['reason']),
                                 ('skipped', True, reason))
                self.assertEqual(row['files'], before['success']['paths'])
                # No failed attempt and no checked_snapshot: the copy and its state are untouched.
                self.assertEqual(resource(), before)
        # The check stays due, so the next run probes again and records it once the remote answers.
        self.assertEqual(fetcher.probe.call_count, 3)
        remote[0] = {'effective_url': 'https://cdn.example.com/one'}
        settled = fetch()
        self.assertEqual(settled['results'][0]['status'], 'skipped')
        self.assertNotIn('revision_check_skipped', settled['results'][0])
        self.assertEqual(fetcher.probe.call_count, 4)
        with Store(self.root) as db:
            self.assertEqual(db.revision(key)['checked_snapshot'], second)
            self.assertEqual([attempt['status'] for attempt in db.attempts()], ['complete'])
        self.assertEqual(fetcher.download.call_count, 1)

    def test_revision_probe_needing_sign_in_stays_the_run_action_item(self):
        from blackboard.browser_backend import SessionRequired

        self.capture()
        remote, fetcher, fetch = self.fetched_attachment()
        first = fetch()
        key = first['results'][0]['resource_id']
        second = self.capture()['snapshot']
        remote[0] = SessionRequired('No browser cookies are available for this protected Blackboard request')
        blocked = fetch()
        self.assertEqual(blocked['outcome'], 'needs-action')
        row = blocked['results'][0]
        self.assertEqual((row['status'], row['needs_action']), ('failed', True))
        self.assertEqual(row['files'], first['results'][0]['files'])
        with Store(self.root) as db:
            self.assertEqual([attempt['status'] for attempt in db.attempts()], ['failed', 'complete'])
            # The failed check is not recorded as done: the earlier snapshot stays noted.
            self.assertEqual(db.revision(key)['checked_snapshot'], first['snapshot'])
        # After signing in, the same copy is confirmed instead of downloaded again.
        remote[0] = {'effective_url': 'https://cdn.example.com/one'}
        resumed = fetch()
        self.assertEqual(resumed['outcome'], 'complete')
        self.assertEqual(resumed['results'][0]['status'], 'skipped')
        self.assertEqual(fetcher.download.call_count, 1)
        with Store(self.root) as db:
            self.assertEqual(db.revision(key)['checked_snapshot'], second)

    def test_new_remote_length_downloads_again(self):
        self.capture()
        body, remote = [PDF], {'effective_url': 'https://cdn.example.com/one'}

        def probe(*a, **kw):
            return dict(remote)

        def download(url, dest, **kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body[0])
            return SimpleNamespace(content_disposition=None, effective_url='https://cdn.example.com/one')

        fetcher = SimpleNamespace(download=MagicMock(side_effect=download), probe=MagicMock(side_effect=probe))
        session = SimpleNamespace(fetcher=fetcher, runner=MagicMock(), transport=lambda: (None, fetcher))
        fetch = lambda: svc.fetch(self.root, args(), session)
        original = fetch()['results'][0]['files']
        # The same CDN path with the same length, no length, or a non-integer one keeps the copy.
        for length in (len(PDF), None, str(len(PDF)), len(PDF) + 0.5):
            with self.subTest(length=length):
                self.capture()
                remote['content_length'] = length
                unchanged = fetch()
                self.assertEqual(unchanged['results'][0]['status'], 'skipped', unchanged)
        self.assertEqual(fetcher.download.call_count, 1)
        self.capture()
        remote['content_length'] = len(PDF) + 3
        body[0] = PDF + b'v2!'
        changed = fetch()
        self.assertEqual(changed['results'][0]['status'], 'downloaded', changed)
        self.assertEqual(fetcher.download.call_count, 2)
        self.assertNotEqual(changed['results'][0]['files'], original)
        self.assertTrue((self.root / original[0]).is_file())

    def test_html_wrapper_page_length_is_not_compared_with_its_document(self):
        plain, wrapped = 'reading.pdf', 'UNSAFE_HTML_7.html'
        urls = {plain: URL, wrapped: URL.replace('123_1', '124_1')}
        published = {plain: plain, wrapped: 'slides.pdf'}
        self.capture()
        with Store(self.root, create=True) as db:
            for name, url in urls.items():
                key = db.resource('attachments', url, {'cdn_path': 'https://cdn.example.com/' + name})
                with db.acquisition(key, 'snap-1') as acq:
                    (acq.stage / published[name]).write_bytes(PDF)
                    acq.result = {'status': 'downloaded', 'cdn_path': 'https://cdn.example.com/' + name}

            refetched = []

            def download_again(stage):
                refetched.append(plain)
                return {'status': 'failed', 'reason': 're-fetched'}

            def fetcher_for(name):
                attachment = Attachment(name, urls[name], original_filename=name)
                return providers.AttachmentFetcher(lambda: None, attachment, Path('Week 1') / published[name], EXAMPLE_SITE)

            def confirm(name, head, callback):
                fetcher = SimpleNamespace(probe=MagicMock(return_value=head))
                ctx = providers.FetchContext(
                    root=self.root, tree={}, pages=[], site=EXAMPLE_SITE, request=args(), snapshot='snap-2',
                    session_factory=lambda: SimpleNamespace(transport=lambda: (None, fetcher)),
                )
                item = providers.WorkItem('attachments', urls[name], {}, callback)
                return svc.materialize(db, item, ctx, providers.AttachmentsProvider())

            longer = {'effective_url': 'https://cdn.example.com/' + wrapped, 'content_length': len(PDF) + 500}
            # The wrapper page is longer than the slides it links to; that is not a new revision.
            row = confirm(wrapped, longer, fetcher_for(wrapped))
            self.assertEqual(row['status'], 'skipped')
            self.assertEqual(refetched, [])
            self.assertEqual(db.revision(resource_id('attachments', urls[wrapped]))['checked_snapshot'], 'snap-2')
            # For a plain attachment the same signal is a new revision.
            row = confirm(plain, {'effective_url': 'https://cdn.example.com/' + plain, 'content_length': len(PDF) + 500}, download_again)
            self.assertEqual((row['status'], row['result']['reason']), ('failed', 're-fetched'))
            self.assertEqual(refetched, [plain])

    def test_attachment_callbacks_report_html_wrapper(self):
        ctx = providers.FetchContext(root=self.root, tree={}, pages=[], site=EXAMPLE_SITE, request=args(),
                                     snapshot='snap', session_factory=lambda: None)

        def planned(name):
            plan = AttachmentPlan(Attachment(name, URL, original_filename=name), Path('Week 1') / name)
            return providers.AttachmentsProvider().build(ctx, {'source': plan})

        self.assertFalse(planned('reading.pdf').html_wrapper)
        self.assertTrue(planned('UNSAFE_HTML_7.html').html_wrapper)
        explicit = providers.explicit_attachment_work(args(url=URL, out=Path('UNSAFE_HTML_7.html')), lambda: None, EXAMPLE_SITE)
        self.assertTrue(callable(explicit[0].callback) and explicit[0].callback.html_wrapper)


class ConcurrentDownloadTests(unittest.TestCase):
    setUp = CourseTests.setUp
    tearDown = CourseTests.tearDown
    capture = CourseTests.capture

    def _capture_attachments(self, count: int, *, same_name: bool = False):
        urls = [f'{EXAMPLE_SITE.origin}/bbcswebdav/xid-{i}_1' for i in range(count)]
        attachments = [
            Attachment(
                'slides.pdf' if same_name else f'doc_{i:02d}.pdf',
                url,
                original_filename='slides.pdf' if same_name else f'doc_{i:02d}.pdf',
            )
            for i, url in enumerate(urls)
        ]
        p = Page(
            '_1_1', 'Week 1', None, None, 0, ['Week 1'],
            f'{EXAMPLE_SITE.origin}/ultra/courses/_1_1/outline',
            'Notes', attachments, [], [], [],
        )
        captured = self.capture([p])
        return captured['snapshot'], urls

    def test_attachments_download_concurrently_with_barrier(self):

        count = svc._DOWNLOAD_WORKERS
        _snap, urls = self._capture_attachments(count)
        barrier = threading.Barrier(count, timeout=5)
        worker_threads: set[int] = set()
        lock = threading.Lock()
        main_tid = threading.get_ident()

        def download(url, dest, **kw):
            with lock:
                worker_threads.add(threading.get_ident())
            barrier.wait()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF + url.encode())
            return SimpleNamespace(content_disposition=None, effective_url=url)

        fetcher = SimpleNamespace(download=download)
        session = SimpleNamespace(transport=lambda: (None, fetcher))

        # Verify through svc.fetch (full integration path).
        res = svc.fetch(self.root, args(), session)
        self.assertTrue(res['complete'], res)
        self.assertEqual(len(res['results']), count)
        self.assertTrue(all(r['status'] == 'downloaded' for r in res['results']))
        self.assertEqual(len(worker_threads), count)
        self.assertNotIn(main_tid, worker_threads)
        with Store(self.root) as db:
            self.assertEqual(db.pending_ids(), [])
            self.assertEqual(len(db.files()), count)

    def test_external_docs_download_concurrently_with_private_stage(self):
        from blackboard import external_documents as ed

        self.capture()
        count = 3
        barrier = threading.Barrier(count, timeout=5)
        private_stage_flags: list[bool] = []
        fetcher_created_on: list[int] = []
        lock = threading.Lock()
        main_tid = threading.get_ident()

        class FakeFetcher:
            def download(self, url, dest, *, headers=None):
                barrier.wait()
                with lock:
                    private_stage_flags.append(resource_store.is_private_stage(Path(dest).parent.parent))
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(PDF + url.encode())

            def close(self):
                pass

        def get_external_fetcher(ctx):
            if ctx.external_fetcher is None:
                fetcher_created_on.append(threading.get_ident())
                ctx.external_fetcher = FakeFetcher()
            return ctx.external_fetcher

        urls = [f'https://docs.example.org/file_{i}.pdf' for i in range(count)]
        resources = [
            {'resource_id': resource_id('external-docs', url), 'kind': 'external-docs', 'url': url, 'metadata': {},
             'source': ed.ExternalDoc(url, course_root=self.root, normalized_bucket='10_Week_01')}
            for url in urls
        ]
        catalog = [{key: value for key, value in row.items() if key != 'source'} for row in resources]
        session = SimpleNamespace(transport=lambda: (None, None))
        with patch.object(providers, 'plan_resources', return_value=resources), \
                patch.object(providers, 'plan_catalog', return_value=catalog), \
                patch.object(providers.FetchContext, 'get_external_fetcher', get_external_fetcher):
            result = svc.fetch(self.root, args(kind=['external-docs']), session)
        self.assertTrue(result['complete'], result)
        self.assertEqual(len(result['results']), count)
        self.assertTrue(all(row['status'] == 'downloaded' for row in result['results']))
        self.assertEqual(private_stage_flags, [True] * count)
        self.assertEqual(fetcher_created_on, [main_tid])

    def test_concurrent_downloads_preserve_original_work_order(self):

        count = svc._DOWNLOAD_WORKERS
        _snap, urls = self._capture_attachments(count)
        # Force reverse completion order: (count-1) -> ... -> 0.
        release = [threading.Event() for _ in range(count)]
        release[-1].set()
        completion_order: list[int] = []
        lock = threading.Lock()

        def download(url, dest, **kw):
            idx = urls.index(url)
            self.assertTrue(release[idx].wait(timeout=5))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF + f'item-{idx}'.encode())
            with lock:
                completion_order.append(idx)
            if idx > 0:
                release[idx - 1].set()
            return SimpleNamespace(content_disposition=None, effective_url=url)

        fetcher = SimpleNamespace(download=download)
        session = SimpleNamespace(transport=lambda: (None, fetcher))
        res = svc.fetch(self.root, args(), session)
        self.assertTrue(res['complete'], res)
        self.assertEqual(completion_order, list(reversed(range(count))))
        expected_ids = [resource_id('attachments', u) for u in urls]
        self.assertEqual([r['resource_id'] for r in res['results']], expected_ids)

    def test_concurrent_filename_collision_disambiguates_on_main_thread(self):

        _snap, urls = self._capture_attachments(2, same_name=True)
        barrier = threading.Barrier(2, timeout=5)

        def download(url, dest, **kw):
            idx = urls.index(url)
            barrier.wait()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF + f'different-content-{idx}'.encode())
            return SimpleNamespace(content_disposition=None, effective_url=url)

        fetcher = SimpleNamespace(download=download)
        session = SimpleNamespace(transport=lambda: (None, fetcher))
        res = svc.fetch(self.root, args(), session)
        self.assertTrue(res['complete'], res)
        published_paths = [r['files'][0] for r in res['results']]
        self.assertEqual(len(set(published_paths)), 2)
        self.assertTrue(any(p.endswith('slides.pdf') for p in published_paths))
        self.assertTrue(any('[' in p and p.endswith('].pdf') for p in published_paths))
        bodies = {(self.root / p).read_bytes() for p in published_paths}
        self.assertEqual(bodies, {PDF + b'different-content-0', PDF + b'different-content-1'})

    def test_concurrent_needs_action_stops_submitting_and_drains_cleanly(self):
        from blackboard.browser_backend import SessionRequired

        count = 10
        _snap, urls = self._capture_attachments(count)
        started: list[int] = []
        lock = threading.Lock()
        first_wave_ready = threading.Barrier(svc._DOWNLOAD_WORKERS, timeout=5)
        auth_failed = threading.Event()

        def download(url, dest, **kw):
            idx = urls.index(url)
            with lock:
                started.append(idx)
            if idx < svc._DOWNLOAD_WORKERS:
                first_wave_ready.wait()
            if idx == 0:
                auth_failed.set()
                raise SessionRequired('sign in required')
            auth_failed.wait(timeout=5)
            time.sleep(0.05)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF + f'ok-{idx}'.encode())
            return SimpleNamespace(content_disposition=None, effective_url=url)

        fetcher = SimpleNamespace(download=download)
        session = SimpleNamespace(transport=lambda: (None, fetcher))
        res = svc.fetch(self.root, args(), session)
        self.assertEqual(res['outcome'], 'needs-action')
        self.assertFalse(res['complete'])
        # Only the first active wave (6 items) was submitted; items 6..9 were never started.
        self.assertEqual(sorted(started), list(range(svc._DOWNLOAD_WORKERS)))
        self.assertEqual(len(res['results']), svc._DOWNLOAD_WORKERS)
        self.assertEqual(res['results'][0]['status'], 'failed')
        self.assertTrue(res['results'][0]['needs_action'])
        self.assertTrue(all(r['status'] == 'downloaded' for r in res['results'][1:]))
        with Store(self.root) as db:
            self.assertEqual(db.pending_ids(), [])
        staging_root = self.root / '_blackboard/staging'
        self.assertFalse(staging_root.exists() and any(staging_root.iterdir()))

    def test_concurrent_unexpected_error_drains_active_futures_without_leaking_staging(self):

        count = svc._DOWNLOAD_WORKERS
        _snap, urls = self._capture_attachments(count)
        barrier = threading.Barrier(count, timeout=5)
        completed_siblings: list[int] = []
        lock = threading.Lock()

        def make_cb(idx: int):
            def cb(stage: Path) -> dict:
                barrier.wait()
                if idx == 1:
                    raise RuntimeError('unexpected worker crash')
                out = stage / f'file_{idx}.pdf'
                out.write_bytes(PDF + f'ok-{idx}'.encode())
                with lock:
                    completed_siblings.append(idx)
                return {'status': 'downloaded'}
            return cb

        callbacks = {u: make_cb(i) for i, u in enumerate(urls)}
        session = SimpleNamespace(transport=lambda: (None, None))
        with patch.object(providers.AttachmentsProvider, 'build',
                          lambda self, ctx, resource: callbacks[resource['url']]):
            with self.assertRaisesRegex(RuntimeError, 'unexpected worker crash'):
                svc.fetch(self.root, args(), session)
        # All sibling futures finished and were finalized; staging dirs were cleaned up.
        self.assertEqual(sorted(completed_siblings), [i for i in range(count) if i != 1])
        staging_root = self.root / '_blackboard/staging'
        self.assertFalse(staging_root.exists() and any(staging_root.iterdir()))

    def test_concurrent_rate_limited_stops_submitting_and_drains_cleanly(self):
        from blackboard.safe_fetch import RateLimitedError

        count = 8
        _snap, urls = self._capture_attachments(count)
        started: list[int] = []
        lock = threading.Lock()
        first_wave_ready = threading.Barrier(svc._DOWNLOAD_WORKERS, timeout=5)
        throttled = threading.Event()

        def download(url, dest, **kw):
            idx = urls.index(url)
            with lock:
                started.append(idx)
            if idx < svc._DOWNLOAD_WORKERS:
                first_wave_ready.wait()
            if idx == 0:
                throttled.set()
                raise RateLimitedError('HTTP 429 Too Many Requests', retry_after=15.0)
            throttled.wait(timeout=5)
            time.sleep(0.05)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(PDF + f'ok-{idx}'.encode())
            return SimpleNamespace(content_disposition=None, effective_url=url)

        fetcher = SimpleNamespace(download=download)
        session = SimpleNamespace(transport=lambda: (None, fetcher))
        res = svc.fetch(self.root, args(), session)
        self.assertFalse(res['complete'])
        self.assertEqual(sorted(started), list(range(svc._DOWNLOAD_WORKERS)))
        self.assertEqual(len(res['results']), svc._DOWNLOAD_WORKERS)
        self.assertEqual(res['results'][0]['status'], 'failed')
        self.assertTrue(res['results'][0].get('rate_limited'))
        with Store(self.root) as db:
            self.assertEqual(db.pending_ids(), [])

    def test_third_party_redirect_429_does_not_abort_materialize_work(self):
        import httpx
        from blackboard.safe_fetch import HttpFetcher
        from http_fixture import mock_response

        _snap, urls = self._capture_attachments(2)
        att1_url, att2_url = urls

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == att1_url:
                return mock_response(302, headers={'Location': 'https://93.184.216.34/redirected.pdf'})
            if request.url.host == '93.184.216.34':
                return mock_response(429, headers={'Retry-After': '31'})
            if str(request.url) == att2_url:
                return mock_response(200, body=PDF + b'benign-ok')
            return mock_response(404)

        fetcher = HttpFetcher(
            auth_origin=EXAMPLE_SITE.origin,
            site_config=EXAMPLE_SITE,
            transport=httpx.MockTransport(handler),
        )
        session = SimpleNamespace(transport=lambda: (None, fetcher))
        followup_called = False

        def followup_cb(stage: Path) -> dict:
            nonlocal followup_called
            followup_called = True
            out = stage / 'transcript.md'
            out.write_text('# Transcript\n', encoding='utf-8')
            return {'status': 'downloaded'}

        yt_url = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
        with Store(self.root, writable=True) as db:
            ctx = providers.FetchContext(
                root=self.root, tree={}, pages=[], site=EXAMPLE_SITE,
                request=args(), snapshot=_snap, session_factory=lambda: session,
            )
            att_provider = providers.REGISTRY['attachments']
            work = [
                providers.WorkItem(
                    'attachments', att1_url, {'destination': '10_Week_01/a0.pdf'},
                    att_provider.build(ctx, {
                        'resource_id': resource_id('attachments', att1_url),
                        'kind': 'attachments', 'url': att1_url, 'metadata': {},
                        'source': providers.AttachmentPlan(
                            Attachment(text='a0.pdf', href=att1_url), Path('10_Week_01/a0.pdf'),
                        ),
                    }),
                ),
                providers.WorkItem(
                    'attachments', att2_url, {'destination': '10_Week_01/a1.pdf'},
                    att_provider.build(ctx, {
                        'resource_id': resource_id('attachments', att2_url),
                        'kind': 'attachments', 'url': att2_url, 'metadata': {},
                        'source': providers.AttachmentPlan(
                            Attachment(text='a1.pdf', href=att2_url), Path('10_Week_01/a1.pdf'),
                        ),
                    }),
                ),
                providers.WorkItem('youtube', yt_url, {}, followup_cb),
            ]
            with patch('blackboard.safe_fetch.time.sleep'):
                results, failed, outcome = svc._materialize_work(db, ctx, work, [])
            self.assertEqual(db.pending_ids(), [])
        fetcher.close()

        self.assertTrue(failed)
        self.assertEqual(outcome, 'partial')
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]['status'], 'failed')
        self.assertFalse(results[0].get('rate_limited'))
        self.assertEqual(results[1]['status'], 'downloaded')
        self.assertEqual(results[2]['status'], 'downloaded')
        self.assertTrue(followup_called)

    def test_primary_origin_429_trips_breaker_and_stops_materialize_work(self):
        import httpx
        from blackboard.safe_fetch import HttpFetcher, RateLimitedError
        from http_fixture import mock_response

        _snap, urls = self._capture_attachments(2)
        att1_url, att2_url = urls

        def handler(request: httpx.Request) -> httpx.Response:
            return mock_response(429, headers={'Retry-After': '31'})

        fetcher = HttpFetcher(
            auth_origin=EXAMPLE_SITE.origin,
            site_config=EXAMPLE_SITE,
            transport=httpx.MockTransport(handler),
        )
        session = SimpleNamespace(transport=lambda: (None, fetcher))
        followup_called = False

        def followup_cb(stage: Path) -> dict:
            nonlocal followup_called
            followup_called = True
            return {'status': 'downloaded'}

        yt_url = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
        with Store(self.root, writable=True) as db:
            ctx = providers.FetchContext(
                root=self.root, tree={}, pages=[], site=EXAMPLE_SITE,
                request=args(), snapshot=_snap, session_factory=lambda: session,
            )
            att_provider = providers.REGISTRY['attachments']
            work = [
                providers.WorkItem(
                    'attachments', att1_url, {'destination': '10_Week_01/a0.pdf'},
                    att_provider.build(ctx, {
                        'resource_id': resource_id('attachments', att1_url),
                        'kind': 'attachments', 'url': att1_url, 'metadata': {},
                        'source': providers.AttachmentPlan(
                            Attachment(text='a0.pdf', href=att1_url), Path('10_Week_01/a0.pdf'),
                        ),
                    }),
                ),
                providers.WorkItem(
                    'attachments', att2_url, {'destination': '10_Week_01/a1.pdf'},
                    att_provider.build(ctx, {
                        'resource_id': resource_id('attachments', att2_url),
                        'kind': 'attachments', 'url': att2_url, 'metadata': {},
                        'source': providers.AttachmentPlan(
                            Attachment(text='a1.pdf', href=att2_url), Path('10_Week_01/a1.pdf'),
                        ),
                    }),
                ),
                providers.WorkItem('youtube', yt_url, {}, followup_cb),
            ]
            with patch('blackboard.safe_fetch.time.sleep'):
                results, failed, outcome = svc._materialize_work(db, ctx, work, [])
            self.assertEqual(db.pending_ids(), [])
            # Blackboard origin breaker is open after primary-origin 429.
            with self.assertRaises(RateLimitedError) as ctx_err:
                fetcher.fetch_json(f'{EXAMPLE_SITE.origin}/learn/api/public/v1/courses')
            self.assertIn('circuit breaker open', str(ctx_err.exception))
            self.assertEqual(ctx_err.exception.origin, EXAMPLE_SITE.origin)
        fetcher.close()

        self.assertTrue(failed)
        self.assertEqual(outcome, 'partial')
        self.assertTrue(any(row.get('rate_limited') for row in results))
        self.assertFalse(followup_called)

    def test_concurrent_duplicate_resource_id_never_runs_simultaneously(self):
        _snap, urls = self._capture_attachments(2)
        dup_url = urls[0]
        calls = 0

        def cb(stage: Path) -> dict:
            nonlocal calls
            calls += 1
            out = stage / 'dup.pdf'
            out.write_bytes(PDF)
            return {'status': 'downloaded', 'cdn_path': 'https://cdn.example.com/dup'}

        resource = {'resource_id': resource_id('attachments', dup_url), 'kind': 'attachments', 'url': dup_url,
                    'metadata': {}, 'source': None}
        catalog = [{key: value for key, value in resource.items() if key != 'source'}]
        session = SimpleNamespace(transport=lambda: (None, None))
        with patch.object(providers, 'plan_resources', return_value=[resource, dict(resource)]), \
                patch.object(providers, 'plan_catalog', return_value=catalog), \
                patch.object(providers.AttachmentsProvider, 'build', lambda self, ctx, item: cb):
            result = svc.fetch(self.root, args(), session)
        self.assertTrue(result['complete'], result)
        self.assertEqual(calls, 1)
        self.assertEqual([r['status'] for r in result['results']], ['downloaded', 'skipped'])

    def test_browser_backed_providers_stay_sequential(self):

        self.capture()
        main_tid = threading.get_ident()
        for kind in ('reading-list', 'panopto'):
            with self.subTest(kind=kind):
                active = 0
                max_active = 0
                threads_seen: set[int] = set()

                def make_cb(idx: int, *, threads_seen=threads_seen, kind=kind):
                    def cb(stage: Path) -> dict:
                        nonlocal active, max_active
                        active += 1
                        max_active = max(max_active, active)
                        threads_seen.add(threading.get_ident())
                        try:
                            out = stage / f'{kind}_{idx}.txt'
                            out.write_text('ok', encoding='utf-8')
                            return {'status': 'downloaded'}
                        finally:
                            active -= 1
                    return cb

                urls = [f'https://example.org/{kind}/{i}' for i in range(3)]
                resources = [{'resource_id': resource_id(kind, url), 'kind': kind, 'url': url,
                              'metadata': {}, 'source': None} for url in urls]
                catalog = [{key: value for key, value in row.items() if key != 'source'} for row in resources]
                callbacks = {url: make_cb(i) for i, url in enumerate(urls)}
                provider = providers.REGISTRY[kind]
                session = SimpleNamespace(transport=lambda: (None, None))
                with patch.object(providers, 'plan_resources', return_value=resources), \
                        patch.object(providers, 'plan_catalog', return_value=catalog), \
                        patch.object(type(provider), 'build',
                                     lambda self, ctx, resource, _callbacks=callbacks: _callbacks[resource['url']]), \
                        patch.object(providers.pan, 'discover_course_menu_panopto_links', return_value=[]), \
                        patch.object(providers.pan, 'fetch_delivery_info', return_value={}):
                    result = svc.fetch(self.root, args(kind=[kind]), session)
                self.assertTrue(result['complete'], result)
                self.assertEqual(len(result['results']), 3)
                self.assertEqual(max_active, 1)
                self.assertEqual(threads_seen, {main_tid})

    def test_youtube_materializes_concurrently_bounded_by_worker_cap(self):
        self.capture()
        cap = svc._YOUTUBE_WORKERS
        self.assertEqual(cap, 3)
        count = cap * 2
        main_tid = threading.get_ident()
        first_wave = threading.Barrier(cap, timeout=5)
        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        worker_threads: set[int] = set()

        def make_cb(idx: int):
            def cb(stage: Path) -> dict:
                nonlocal in_flight, max_in_flight
                with lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    worker_threads.add(threading.get_ident())
                try:
                    if idx < cap:
                        first_wave.wait()
                    # Reverse completion timing within the wave to verify deterministic ordering.
                    time.sleep(0.02 * (count - idx))
                    out = stage / f'_blackboard/youtube/vid_{idx}/transcript_en.md'
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(f'# Transcript {idx}\n', encoding='utf-8')
                    return {'status': 'downloaded'}
                finally:
                    with lock:
                        in_flight -= 1
            return cb

        urls = [f'https://www.youtube.com/watch?v=vid0000000{i}' for i in range(count)]
        resources = [
            {'resource_id': resource_id('youtube', url), 'kind': 'youtube', 'url': url, 'metadata': {}, 'source': None}
            for url in urls
        ]
        catalog = [{key: value for key, value in row.items() if key != 'source'} for row in resources]
        callbacks = {url: make_cb(i) for i, url in enumerate(urls)}
        session = SimpleNamespace(transport=lambda: (None, None))
        with patch.object(providers, 'plan_resources', return_value=resources), \
                patch.object(providers, 'plan_catalog', return_value=catalog), \
                patch.object(providers.YouTubeProvider, 'build',
                             lambda self, ctx, resource: callbacks[resource['url']]):
            result = svc.fetch(self.root, args(kind=['youtube']), session)

        self.assertTrue(result['complete'], result)
        self.assertEqual(max_in_flight, cap)
        self.assertNotIn(main_tid, worker_threads)
        self.assertEqual(len(worker_threads), cap)
        expected_ids = [resource_id('youtube', url) for url in urls]
        self.assertEqual([row['resource_id'] for row in result['results']], expected_ids)
        self.assertTrue(all(row['status'] == 'downloaded' for row in result['results']))
        with Store(self.root) as db:
            self.assertEqual(db.pending_ids(), [])
            self.assertEqual(len(db.files()), count)
        staging_root = self.root / '_blackboard/staging'
        self.assertFalse(staging_root.exists() and any(staging_root.iterdir()))

    def test_youtube_concurrent_run_handles_cached_reuse_and_partial_failure(self):
        from blackboard.runtime import CommandExecutionError

        self.capture()
        urls = [f'https://www.youtube.com/watch?v=mix0000000{i}' for i in range(4)]
        resources = [
            {'resource_id': resource_id('youtube', url), 'kind': 'youtube', 'url': url, 'metadata': {}, 'source': None}
            for url in urls
        ]
        catalog = [{key: value for key, value in row.items() if key != 'source'} for row in resources]
        session = SimpleNamespace(transport=lambda: (None, None))

        # Pre-archive video 0 so it is reused on the second fetch.
        def seed_cb(stage: Path) -> dict:
            out = stage / '_blackboard/youtube/mix0/transcript_en.md'
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text('# Cached\n', encoding='utf-8')
            return {'status': 'downloaded'}

        with patch.object(providers, 'plan_resources', return_value=resources[:1]), \
                patch.object(providers, 'plan_catalog', return_value=catalog[:1]), \
                patch.object(providers.YouTubeProvider, 'build', lambda self, ctx, resource: seed_cb):
            seeded = svc.fetch(self.root, args(kind=['youtube']), session)
        self.assertTrue(seeded['complete'], seeded)

        called: list[int] = []
        lock = threading.Lock()

        def make_cb(idx: int):
            def cb(stage: Path) -> dict:
                with lock:
                    called.append(idx)
                if idx == 1:
                    raise CommandExecutionError('yt-dlp failed for video 1')
                out = stage / f'_blackboard/youtube/mix{idx}/transcript_en.md'
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(f'# Transcript {idx}\n', encoding='utf-8')
                return {'status': 'downloaded'}
            return cb

        callbacks = {url: make_cb(i) for i, url in enumerate(urls)}
        with patch.object(providers, 'plan_resources', return_value=resources), \
                patch.object(providers, 'plan_catalog', return_value=catalog), \
                patch.object(providers.YouTubeProvider, 'build',
                             lambda self, ctx, resource: callbacks[resource['url']]):
            result = svc.fetch(self.root, args(kind=['youtube']), session)

        self.assertFalse(result['complete'])
        self.assertEqual(result['outcome'], 'partial')
        self.assertEqual(sorted(called), [1, 2, 3])
        self.assertEqual([row['status'] for row in result['results']], ['skipped', 'failed', 'downloaded', 'downloaded'])
        with Store(self.root) as db:
            self.assertEqual(db.pending_ids(), [])
            self.assertEqual(len(db.files()), 3)
        staging_root = self.root / '_blackboard/staging'
        self.assertFalse(staging_root.exists() and any(staging_root.iterdir()))

    def test_external_docs_and_youtube_use_separate_per_kind_pools_and_caps(self):
        self.capture()
        ext_urls = [f'https://docs.example.org/doc_{i}.pdf' for i in range(3)]
        yt_urls = [f'https://www.youtube.com/watch?v=sep0000000{i}' for i in range(4)]
        resources = [
            {'resource_id': resource_id('external-docs', url), 'kind': 'external-docs', 'url': url,
             'metadata': {}, 'source': None}
            for url in ext_urls
        ] + [
            {'resource_id': resource_id('youtube', url), 'kind': 'youtube', 'url': url,
             'metadata': {}, 'source': None}
            for url in yt_urls
        ]
        catalog = [{key: value for key, value in row.items() if key != 'source'} for row in resources]

        ext_barrier = threading.Barrier(3, timeout=5)
        yt_barrier = threading.Barrier(2, timeout=5)
        lock = threading.Lock()
        in_flight = {'external-docs': 0, 'youtube': 0}
        max_in_flight = {'external-docs': 0, 'youtube': 0}
        mixed_pool_detected = False
        events: list[tuple[str, str]] = []

        def make_ext_cb(idx: int):
            def cb(stage: Path) -> dict:
                nonlocal mixed_pool_detected
                with lock:
                    in_flight['external-docs'] += 1
                    max_in_flight['external-docs'] = max(max_in_flight['external-docs'], in_flight['external-docs'])
                    if in_flight['youtube'] > 0:
                        mixed_pool_detected = True
                    events.append(('start', 'external-docs'))
                try:
                    ext_barrier.wait()
                    out = stage / f'doc_{idx}.pdf'
                    out.write_bytes(PDF + f'ext-{idx}'.encode())
                    return {'status': 'downloaded'}
                finally:
                    with lock:
                        in_flight['external-docs'] -= 1
                        events.append(('end', 'external-docs'))
            return cb

        def make_yt_cb(idx: int):
            def cb(stage: Path) -> dict:
                nonlocal mixed_pool_detected
                with lock:
                    in_flight['youtube'] += 1
                    max_in_flight['youtube'] = max(max_in_flight['youtube'], in_flight['youtube'])
                    if in_flight['external-docs'] > 0:
                        mixed_pool_detected = True
                    events.append(('start', 'youtube'))
                try:
                    if idx < 2:
                        yt_barrier.wait()
                    time.sleep(0.02)
                    out = stage / f'_blackboard/youtube/sep{idx}/transcript_en.md'
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(f'# Transcript {idx}\n', encoding='utf-8')
                    return {'status': 'downloaded'}
                finally:
                    with lock:
                        in_flight['youtube'] -= 1
                        events.append(('end', 'youtube'))
            return cb

        ext_callbacks = {url: make_ext_cb(i) for i, url in enumerate(ext_urls)}
        yt_callbacks = {url: make_yt_cb(i) for i, url in enumerate(yt_urls)}
        session = SimpleNamespace(transport=lambda: (None, None))
        with patch.object(svc, '_DOWNLOAD_WORKERS', 3), \
                patch.object(svc, '_YOUTUBE_WORKERS', 2), \
                patch.object(providers, 'plan_resources', return_value=resources), \
                patch.object(providers, 'plan_catalog', return_value=catalog), \
                patch.object(providers.ExternalDocsProvider, 'warm_transport', lambda self, ctx: None), \
                patch.object(providers.ExternalDocsProvider, 'build',
                             lambda self, ctx, resource: ext_callbacks[resource['url']]), \
                patch.object(providers.YouTubeProvider, 'build',
                             lambda self, ctx, resource: yt_callbacks[resource['url']]):
            result = svc.fetch(self.root, args(kind=['external-docs', 'youtube']), session)

        self.assertTrue(result['complete'], result)
        self.assertFalse(mixed_pool_detected)
        self.assertEqual(max_in_flight['external-docs'], 3)
        self.assertEqual(max_in_flight['youtube'], 2)
        last_ext_end = max(i for i, ev in enumerate(events) if ev == ('end', 'external-docs'))
        first_yt_start = min(i for i, ev in enumerate(events) if ev == ('start', 'youtube'))
        self.assertLess(last_ext_end, first_yt_start)
        expected_ids = [row['resource_id'] for row in resources]
        self.assertEqual([row['resource_id'] for row in result['results']], expected_ids)

    def test_materialize_batches_checked_snapshot_and_runs_probes_concurrently(self):
        urls = [f'{EXAMPLE_SITE.origin}/bbcswebdav/file_{i}.pdf' for i in range(3)]
        p = Page(
            '_10_1', 'Week 1', 'Content', None, 1, ['Content', 'Week 1'],
            f'{EXAMPLE_SITE.origin}/ultra/courses/_10_1/outline', 'Notes',
            [Attachment(f'File_{i}.pdf', u) for i, u in enumerate(urls)], [], [], [],
        )
        first = self.capture([p])
        with Store(self.root, create=True) as db:
            for i, u in enumerate(urls):
                key = db.resource('attachments', u, {'cdn_path': f'https://cdn.example/f{i}', 'checked_snapshot': first['snapshot']})
                attempt = db.start(key, first['snapshot'])
                rel = Path(f'11_Week_01/File_{i}.pdf')
                stage = self.root / '_blackboard/staging' / attempt / self.root.name / rel
                stage.parent.mkdir(parents=True, exist_ok=True)
                stage.write_bytes(PDF)
                db.prepare(attempt, [(stage, rel)], result={'cdn_path': f'https://cdn.example/f{i}'})
                db.publish(attempt)
        second = self.capture([p])
        barrier = threading.Barrier(3, timeout=5)
        probe_threads = set()

        def fake_probe(url, **_kwargs):
            probe_threads.add(threading.get_ident())
            barrier.wait()
            return {'effective_url': f'https://cdn.example/f{urls.index(url)}?sig=new'}

        fetcher = SimpleNamespace(probe=fake_probe)
        session = SimpleNamespace(transport=lambda: (None, fetcher), close=lambda: None)
        with Store(self.root, create=True) as db:
            with patch.object(db, 'save', wraps=db.save) as save_spy:
                result = svc.fetch(self.root, args(kind=['attachments']), session, db=db)
            self.assertTrue(result['complete'], result)
            self.assertEqual(len(result['results']), 3)
            self.assertTrue(all(r['status'] == 'skipped' for r in result['results']))
            # All probes met at the barrier concurrently, and the three
            # checked_snapshot updates shared one batched save: the running-run
            # save, the batch flush, and the final run save.
            self.assertEqual(len(probe_threads), 3)
            self.assertEqual(save_spy.call_count, 3)
            for u in urls:
                self.assertEqual(db.revision(resource_id('attachments', u))['checked_snapshot'], second['snapshot'])

    def test_begin_and_finalize_acquisition_lifecycle(self):
        self.capture()
        with Store(self.root, create=True) as db:
            k1 = db.resource('attachments', URL)
            rec1 = db.begin_acquisition(k1, 'snap')
            self.assertEqual(db.pending_ids(), [k1])
            self.assertTrue(rec1.stage.is_dir())
            (rec1.stage / 'ok.pdf').write_bytes(PDF)
            rec1.result = {'status': 'downloaded'}
            outcome1 = db.finalize_acquisition(rec1)
            self.assertEqual(outcome1['status'], 'downloaded')
            self.assertEqual(db.pending_ids(), [])
            self.assertFalse(rec1.stage.parent.exists())

            k2 = db.resource('attachments', URL + '?v=2')
            rec2 = db.begin_acquisition(k2, 'snap')
            outcome2 = db.finalize_acquisition(rec2, exc=FetchError('boom'))
            self.assertEqual(outcome2['status'], 'failed')
            self.assertIn('boom', outcome2['error'])
            self.assertEqual(db.pending_ids(), [])
            self.assertFalse(rec2.stage.parent.exists())


def _plan_page(content_id: str, attachments: list[Attachment]) -> Page:
    return Page(
        content_id=content_id,
        title="Doc",
        parent_title="Content",
        parent_id="ultra-outline",
        depth=1,
        breadcrumbs=["Content", "Doc"],
        url=f"https://learn.example.edu/ultra/courses/_1_1/outline/document/{content_id}",
        body_text="body",
        attachments=list(attachments),
    )


class AttachmentPlanTests(unittest.TestCase):
    def test_mixed_page_only_plans_real_attachments(self) -> None:
        """LTI launch URLs and external links are not downloadable files; real files are unaffected."""
        real = Attachment(
            text="real.pdf",
            href="https://learn.example.edu/bbcswebdav/pid-3/real.pdf",
            source_kind="rest-file-attachment",
        )
        lti = Attachment(
            text="Panopto",
            href="https://example.au.panopto.com/Panopto/LTI/LTI.aspx",
            source_kind="rest-lti-launch",
        )
        ext = Attachment(
            text="TED",
            href="https://www.ted.com/talks/x",
            source_kind="rest-external-link",
        )
        body_link = Attachment(text="body.pdf", href="https://learn.example.edu/bbcswebdav/pid-4/body.pdf")
        plans = plan_unique_attachments([_plan_page("_1_1", [real, lti, ext, body_link])], lambda page: "10_Content")
        self.assertEqual([plan.attachment.href for plan in plans], [real.href, body_link.href])

    def test_week_destination_wins_over_admin_for_same_url(self) -> None:
        href = "https://learn.example.edu/bbcswebdav/shared/file.pdf"
        attachment = Attachment(text="file.pdf", href=href)
        admin = Page(
            content_id="admin",
            title="Subject Information",
            parent_title=None,
            parent_id=None,
            depth=0,
            breadcrumbs=["Subject Information"],
            url="https://learn.example.edu/admin",
            body_text="",
            attachments=[attachment],
        )
        week = Page(
            content_id="week",
            title="Resources",
            parent_title="Week 3",
            parent_id="module",
            depth=1,
            breadcrumbs=["Week 3", "Resources"],
            url="https://learn.example.edu/week",
            body_text="",
            attachments=[attachment],
        )
        plans = plan_unique_attachments([admin, week], lambda page: page.bucket)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].destination, Path("weeks/week-03/file.pdf"))


class DeepDiscussionCaptureTests(unittest.TestCase):
    def test_capture_publishes_20_deep_discussion_reply_chain_without_orphaned_staging(self) -> None:
        from blackboard.archive_repository import ArchiveState

        course_id = "_100_1"
        forum_id = "_200_1"
        msg_ids = [f"_{1000000000 + i}_1" for i in range(1, 21)]
        responses: dict[str, object] = {
            f"/learn/api/public/v1/courses/{course_id}/announcements": {"results": []},
            f"/learn/api/public/v1/calendars/items?courseId={course_id}": {"results": []},
            f"/learn/api/public/v1/lti/placements?courseId={course_id}&type=Application": {"results": []},
            f"/learn/api/public/v1/courses/{course_id}/contents?recursive=true": {"results": []},
            f"/learn/api/v1/courses/{course_id}/contents/INTERACTIVE/children": {
                "results": [
                    {
                        "id": "_fl1_1",
                        "title": "Deep Thread Forum",
                        "contentHandler": {"id": "resource/x-bb-forumlink"},
                        "contentDetailUrl": f"/learn/api/v1/courses/{course_id}/discussionboards/_conf1_1/forums/{forum_id}",
                    }
                ]
            },
            f"/learn/api/v1/courses/{course_id}/discussionboards/default/forums/{forum_id}/messages": {
                "results": [
                    {
                        "id": msg_ids[0],
                        "subject": "Root Message",
                        "body": {"rawText": "<p>Root body</p>"},
                        "userId": "_9001_1",
                        "postDate": "2026-07-20T10:00:00.000Z",
                        "messageStatus": {"numberOfChildren": 1},
                    }
                ]
            },
        }
        for idx in range(len(msg_ids) - 1):
            responses[
                f"/learn/api/v1/courses/{course_id}/discussionboards/default/forums/{forum_id}/messages/{msg_ids[idx]}/replies"
            ] = {
                "results": [
                    {
                        "id": msg_ids[idx + 1],
                        "subject": f"Reply {idx + 2}",
                        "body": {"rawText": f"<p>Reply body {idx + 2}</p>"},
                        "givenName": "Student",
                        "familyName": f"User{idx + 2}",
                        "postDate": "2026-07-20T11:00:00.000Z",
                        "messageStatus": {"numberOfChildren": 1 if idx + 2 < len(msg_ids) else 0},
                    }
                ]
            }

        def fetch_json(url: str, *, url_policy=None):
            for path, payload in responses.items():
                if url == f"{EXAMPLE_SITE.origin}{path}":
                    return payload
            raise AssertionError(f"Unexpected REST call: {url}")

        session = SimpleNamespace(transport=lambda: (None, SimpleNamespace(fetch_json=fetch_json)))
        with tempfile.TemporaryDirectory() as tmp:
            course_root = Path(tmp)
            result = svc.capture(course_root, course_id, session, site_config=EXAMPLE_SITE)
            self.assertTrue(result["published"])
            gen_dir = course_root / "_blackboard" / "generations"
            self.assertEqual([p for p in gen_dir.iterdir() if p.name.endswith(".staging")], [])
            state = ArchiveState(course_root)
            verified_pages = state.verify_snapshot(state.existing_tree, verify_page_files=True)
            msg_pages = [p for p in verified_pages if p.node_type == "discussion_message"]
            self.assertEqual(len(msg_pages), 20)
            by_id = {p.content_id: p for p in verified_pages}
            for msg in msg_pages:
                self.assertIn(msg.parent_id, by_id)


if __name__=='__main__': unittest.main()
