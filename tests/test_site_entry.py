from __future__ import annotations

import contextlib
import io
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from blackboard import cli
from blackboard import course_service as service
from blackboard import site_config
from blackboard.safe_fetch import HttpFetcher, FetchError
from blackboard.sync_models import Page
from blackboard.url_policy import is_blackboard_url, is_safe_public_https_url, is_trusted_attachment_source_url
from http_fixture import ScriptedTransport, mock_response


class SiteEntryTests(unittest.TestCase):
    def test_public_launcher_and_recovery_hint_work_outside_skill_directory(self):
        launcher = Path(__file__).resolve().parents[1] / 'scripts/blackboard_cli.py'
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(launcher), 'status', '--root', directory],
                                    cwd=directory, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            hint = shlex.split(json.loads(result.stdout)['data']['next_steps'][0])
            self.assertEqual(Path(hint[1]), launcher)
            help_result = subprocess.run(hint + ['--help'], cwd=directory, capture_output=True, text=True)
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn('capture', help_result.stdout)

    def preview(self, course, *flags):
        with tempfile.TemporaryDirectory() as directory:
            crawler = MagicMock(rest_status={'errors': []})
            crawler.crawl.return_value = [Page('_1_1', 'Week', None, None, 0, ['Week'], '', 'Body')]
            session = MagicMock()
            session.transport.return_value = (None, None)
            output = io.StringIO()
            with patch.object(service, 'Session', return_value=session) as factory, \
                    patch.object(service, 'RestCrawler', return_value=crawler), \
                    contextlib.redirect_stdout(output):
                code = cli.main(['capture', course, '--root', directory, '--dry-run', *flags])
            return code, json.loads(output.getvalue()), factory

    def test_course_url_supplies_site_without_config(self):
        code, payload, factory = self.preview('https://learn.example.edu/ultra/courses/_1_1/outline')
        self.assertEqual(code, 0, payload)
        self.assertEqual(factory.call_args.kwargs['site_config'].origin, 'https://learn.example.edu')

    def test_site_and_id_need_no_config_file(self):
        code, payload, factory = self.preview('_1_1', '--site', 'https://learn.example.edu')
        self.assertEqual(code, 0, payload)
        self.assertEqual(factory.call_args.kwargs['site_config'].origin, 'https://learn.example.edu')

    def test_missing_site_for_new_id_is_usage_error(self):
        code, payload, factory = self.preview('_1_1')
        self.assertEqual(code, 2, payload)
        self.assertIn('--site', payload['errors'][0]['message'])
        factory.assert_not_called()

    def test_explicit_site_does_not_silently_accept_another_course_host(self):
        code, _, factory = self.preview('https://other.example.edu/ultra/courses/_1_1/outline',
                                        '--site', 'https://learn.example.edu')
        self.assertNotEqual(code, 0)
        factory.assert_not_called()

    def test_no_public_school_preset(self):
        self.assertFalse(hasattr(site_config, 'EXAMPLE_SITE'))
        with self.assertRaises(ValueError):
            site_config.load_site_config()

    def test_internal_site_reaches_transport_with_normal_policy(self):
        for origin in ('https://learn.internal', 'https://10.0.0.10:8443',
                       'https://[fd00::1]:8443', 'http://learn.local:8080'):
            with self.subTest(origin=origin):
                code, payload, _ = self.preview('_1_1', '--site', origin)
                self.assertEqual(code, 0, payload)
                site = site_config.from_origin(origin)
                url = origin + '/learn/api/public/v1/courses/_1_1'
                self.assertTrue(is_blackboard_url(url, site_config=site))
                mock = ScriptedTransport(mock_response(200, body=b'{}'))
                fetcher = HttpFetcher(auth_origin=site.origin, transport=mock.transport)
                self.assertEqual(fetcher.fetch_json(url), {})
                self.assertEqual([str(request.url) for request in mock.requests], [url])

    def test_internal_attachments_publish_and_fetch_without_extra_setup(self):
        from blackboard.sync_models import Attachment
        from blackboard.cli_requests import FetchRequest
        site = site_config.from_origin('https://learn.internal')
        url = site.url('/bbcswebdav/xid-123_1')
        page = Page('_1_1', 'Week', None, None, 0, ['Week'], site.url('/ultra/courses/_1_1/outline'),
                    'Body', [Attachment('reading.pdf', url, original_filename='reading.pdf')])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service.capture(root, '_1_1', None, site_config=site,
                            pages=[page], source_status={'rest': {}})
            mock = ScriptedTransport(mock_response(200, body=b'%PDF-1.4\nfixture\n%%EOF\n'))
            fetcher = HttpFetcher(auth_origin=site.origin, transport=mock.transport)
            session = SimpleNamespace(transport=lambda: (None, fetcher))
            result = service.fetch(root, FetchRequest(kinds=('attachments',)), session)
            self.assertEqual(result['outcome'], 'complete', result)
            self.assertEqual(len(mock.requests), 1)

    def test_internal_redirect_to_unselected_host_stays_rejected(self):
        mock = ScriptedTransport(
            mock_response(302, headers={'Location': 'https://learn.internal/files/reading.pdf'}),
            mock_response(200, body=b'{}'),
        )
        fetcher = HttpFetcher(auth_origin='https://learn.internal', transport=mock.transport)
        self.assertEqual(fetcher.fetch_json('https://learn.internal/bbcswebdav/xid-123_1'), {})
        allowed = mock.requests[1]
        self.assertEqual(str(allowed.url), 'https://learn.internal/files/reading.pdf')
        mock.responses = [mock_response(302, headers={'Location': 'https://unselected.internal/private'})]
        with self.assertRaises(FetchError):
            fetcher.fetch_json('https://learn.internal/bbcswebdav/xid-123_1')
        # The unselected host is rejected before anything is dispatched to it.
        self.assertEqual(
            [str(request.url) for request in mock.requests],
            ['https://learn.internal/bbcswebdav/xid-123_1', 'https://learn.internal/files/reading.pdf',
             'https://learn.internal/bbcswebdav/xid-123_1'],
        )

    def test_site_is_preserved_in_auth_repair_command(self):
        args = cli.build_parser().parse_args(['sync', '_1_1', '--site', 'https://learn.internal', '--root', '/tmp/course'])
        self.assertIn('--site https://learn.internal', cli.auth_solution(args))

    def test_advanced_config_repair_does_not_add_mutually_exclusive_site(self):
        args = cli.build_parser().parse_args(['sync', '_1_1', '--site-config', '/tmp/site.json', '--root', '/tmp/course'])
        args.site = site_config.from_origin('https://learn.internal')
        solution = cli.auth_solution(args)
        self.assertIn('--site-config ' + str(Path('/tmp/site.json').resolve()), solution)
        self.assertNotIn('--site ', solution)

    def test_explicit_internal_attachment_host_is_usable_but_not_arbitrary_redirects(self):
        site = site_config.SiteConfig(origin='https://learn.internal', trusted_hosts=('files.internal',))
        url = 'https://files.internal/reading.json'
        mock = ScriptedTransport(mock_response(200, body=b'{}'))
        fetcher = HttpFetcher(auth_origin=site.origin, site_config=site, transport=mock.transport)
        self.assertEqual(fetcher.fetch_json(url), {})
        # A redirect to the explicitly trusted host is followed.
        mock.responses = [mock_response(302, headers={'Location': url}), mock_response(200, body=b'{}')]
        self.assertEqual(fetcher.fetch_json(site.url('/bbcswebdav/xid-123_1')), {})
        redirected = mock.requests[2]
        self.assertEqual(str(redirected.url), url)
        mock.responses = [mock_response(302, headers={'Location': 'https://other.internal/private'})]
        with self.assertRaises(FetchError):
            fetcher.fetch_json(site.url('/bbcswebdav/xid-123_1'))
        self.assertEqual(
            [str(request.url) for request in mock.requests],
            [url, site.url('/bbcswebdav/xid-123_1'), url, site.url('/bbcswebdav/xid-123_1')],
        )
        with self.assertRaises(FetchError):
            fetcher.fetch_json(url, url_policy=lambda _: False)
        with self.assertRaises(FetchError):
            fetcher.fetch_json('http://learn.internal/reading.json')

    def test_empty_cookie_jar_reports_authentication_action_not_browser_failure(self):
        from blackboard.browser_backend import SessionRequired
        from blackboard.cookie_store import CookieStore
        store = CookieStore(SimpleNamespace(cookies=lambda _: []), domains=('https://learn.example.edu',))
        fetcher = HttpFetcher(cookie_store=store, auth_origin='https://learn.example.edu')
        with self.assertRaises(SessionRequired) as error:
            fetcher._build_request('https://learn.example.edu/learn/api/public/v1/courses/_1_1')
        self.assertEqual(error.exception.code, 'blackboard.browser_session_required')
        self.assertTrue(error.exception.retryable)
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with patch.object(service, 'request_get', side_effect=error.exception), contextlib.redirect_stdout(output):
                code = cli.main(['request', 'get', '/learn/api/public/v1/courses/_1_1', '--root', directory])
            payload = json.loads(output.getvalue())
            self.assertEqual(code, 4)
            self.assertEqual(payload['errors'][0]['code'], 'blackboard.browser_session_required')

    def test_unknown_site_config_field_lists_allowed_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'site.json'
            path.write_text(json.dumps({'origin': 'https://learn.example.edu', 'colour': 'blue'}), encoding='utf-8')
            with self.assertRaises(ValueError) as error:
                site_config.load_site_config(path)
        message = str(error.exception)
        self.assertIn('unsupported fields: colour', message)
        self.assertIn('allowed: display_timezone, leganto_origin, origin, panopto_origin, '
                     'trusted_host_suffixes, trusted_hosts, ultra_supported', message)
        self.assertNotIn('auth_mode', message)

    def test_only_browser_session_auth_mode_is_accepted(self):
        # The school-specific legacy label is no longer an alias: a config (or a
        # published tree) naming it is rejected instead of silently rerouted.
        self.assertEqual(site_config.site_config_from_dict(
            {'origin': 'https://learn.internal', 'auth_mode': 'browser-session'}).auth_mode, 'browser-session')
        self.assertEqual(site_config.from_origin('https://learn.internal').auth_mode, 'browser-session')
        for rejected in ('wsu', 'WSU', 'browser_session', 'password'):
            with self.subTest(auth_mode=rejected):
                with self.assertRaises(ValueError):
                    site_config.site_config_from_dict({'origin': 'https://learn.internal', 'auth_mode': rejected})
                with self.assertRaises(ValueError):
                    site_config.SiteConfig(origin='https://learn.internal', auth_mode=rejected)

    def test_published_tree_with_legacy_auth_label_fails_closed(self):
        from blackboard.archive_io import ArchiveIntegrityError
        from blackboard.archive_inventory import resolve_site
        tree = {'site_config': {'origin': 'https://learn.internal', 'auth_mode': 'wsu'}}
        with self.assertRaises(ArchiveIntegrityError):
            resolve_site(None, tree)
        # An explicit site still overrides the stored tree.
        explicit = site_config.from_origin('https://learn.internal')
        self.assertIs(resolve_site(explicit, tree), explicit)

    def test_explicit_internal_integrations_preserve_scheme_and_port(self):
        from blackboard.reading_lists import leganto_ris_export_target, leganto_excel_export_url
        from blackboard.panopto_transcripts import canonical_viewer_url
        site = site_config.SiteConfig(origin='https://learn.internal',
                                      leganto_origin='http://library.internal:8080',
                                      panopto_origin='http://video.internal:8081')
        list_url = site.leganto_origin + '/leganto/nui/lists/123'
        self.assertTrue(leganto_ris_export_target(list_url, site_config=site)[1].startswith(site.leganto_origin + '/'))
        self.assertTrue(leganto_excel_export_url(list_url, site_config=site).startswith(site.leganto_origin + '/'))
        viewer = site.panopto_origin + '/Panopto/Pages/Viewer.aspx?id=123&unused=1'
        self.assertEqual(canonical_viewer_url(viewer, site_config=site),
                         site.panopto_origin + '/Panopto/Pages/Viewer.aspx?id=123')
        # Both integration origins are dispatchable exactly as configured (scheme and port).
        mock = ScriptedTransport(lambda _request: mock_response(200, body=b'{}'))
        fetcher = HttpFetcher(auth_origin=site.origin, site_config=site, transport=mock.transport)
        self.assertEqual(fetcher.fetch_json(list_url), {})
        self.assertEqual(fetcher.fetch_json(viewer), {})
        self.assertEqual([str(request.url) for request in mock.requests], [list_url, viewer])

    def test_https_site_rejects_cleartext_http_on_trusted_hosts_and_suffixes(self):
        site = site_config.SiteConfig(
            origin='https://learn.internal',
            trusted_hosts=('files.internal', '127.0.0.1'),
            trusted_host_suffixes=('example.edu',),
        )
        cleartext_urls = (
            'http://files.internal/reading.json',
            'http://127.0.0.1:8080/syllabus.pdf',
            'http://files.example.edu/syllabus.pdf',
        )
        https_urls = (
            'https://files.internal/reading.json',
            'https://files.example.edu/syllabus.pdf',
        )
        allowed_mock = ScriptedTransport(lambda _request: mock_response(200, body=b'{}'))
        allowed_fetcher = HttpFetcher(auth_origin=site.origin, site_config=site, transport=allowed_mock.transport)
        for url in https_urls:
            with self.subTest(allowed=url):
                self.assertTrue(is_trusted_attachment_source_url(url, site_config=site))
                self.assertEqual(allowed_fetcher.fetch_json(url), {})
        self.assertEqual([str(request.url) for request in allowed_mock.requests], list(https_urls))

        mock = ScriptedTransport()
        fetcher = HttpFetcher(auth_origin=site.origin, site_config=site, transport=mock.transport)

        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / 'file.bin'
            for url in cleartext_urls:
                with self.subTest(rejected=url):
                    self.assertFalse(is_trusted_attachment_source_url(url, site_config=site))
                    with self.assertRaises(FetchError):
                        fetcher.fetch_json(url)
                    with self.assertRaises(FetchError):
                        fetcher.download(url, dest)
                    self.assertIsNone(fetcher.probe(url))
                    # A redirect from the origin to the cleartext URL is refused as well.
                    mock.responses = [mock_response(302, headers={'Location': url})]
                    with self.assertRaises(FetchError):
                        fetcher.fetch_json(site.url('/bbcswebdav/xid-123_1'))
            # Only the three redirecting origin requests were dispatched; no cleartext URL ever was.
            self.assertEqual([str(request.url) for request in mock.requests], [site.url('/bbcswebdav/xid-123_1')] * 3)

    def test_redirect_downgrade_to_cleartext_trusted_host_is_rejected_before_dispatch(self):
        site = site_config.SiteConfig(
            origin='https://learn.internal',
            trusted_hosts=('files.internal',),
            trusted_host_suffixes=('example.edu',),
        )
        mock = ScriptedTransport(
            mock_response(302, headers={'Location': 'http://files.example.edu/syllabus.pdf'}),
        )
        fetcher = HttpFetcher(auth_origin=site.origin, site_config=site, transport=mock.transport)
        with self.assertRaises(FetchError) as error:
            fetcher.fetch_json(
                'https://learn.internal/bbcswebdav/xid-123_1', url_policy=is_safe_public_https_url,
            )
        self.assertIn('Redirect target rejected', str(error.exception))
        # Exactly one hop was dispatched: the redirect target itself never was.
        self.assertEqual(
            [str(request.url) for request in mock.requests], ['https://learn.internal/bbcswebdav/xid-123_1'],
        )

    def test_http_origin_allows_http_trusted_hosts_and_suffixes(self):
        site = site_config.SiteConfig(
            origin='http://learn.local:8080',
            trusted_hosts=('files.local',),
            trusted_host_suffixes=('local.test',),
        )
        urls = (
            'http://learn.local:8080/bbcswebdav/xid-1',
            'http://files.local/syllabus.pdf',
            'http://cdn.local.test/syllabus.pdf',
            'https://files.local/syllabus.pdf',
        )
        mock = ScriptedTransport(lambda _request: mock_response(200, body=b'{}'))
        fetcher = HttpFetcher(auth_origin=site.origin, site_config=site, transport=mock.transport)
        for url in urls:
            with self.subTest(url=url):
                self.assertTrue(is_trusted_attachment_source_url(url, site_config=site))
                self.assertEqual(fetcher.fetch_json(url), {})
        self.assertEqual([str(request.url) for request in mock.requests], list(urls))
        self.assertFalse(is_trusted_attachment_source_url('https://learn.local:8080/bbcswebdav/xid-1', site_config=site))


if __name__ == '__main__':
    unittest.main()
