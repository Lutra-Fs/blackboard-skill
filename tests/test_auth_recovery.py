from __future__ import annotations

import contextlib
import io
import json
import shlex
import sys
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from blackboard import cli
from blackboard import cli_requests
from blackboard import course_service as service
from blackboard import providers
from blackboard.browser_backend import BrowserUnavailable, SessionRequired
from blackboard.cli_requests import FetchRequest, BrowserOptions, attach_error_context
from blackboard.cookie_store import CookieStore
from blackboard.rest_crawler import RestCrawler
from blackboard.safe_fetch import FetchError, HttpFetcher
from blackboard.sync_models import Attachment, Page
from http_fixture import RawBody, ScriptedTransport, mock_response
from site_fixture import EXAMPLE_SITE

ORIGIN = EXAMPLE_SITE.origin
API = ORIGIN + '/learn/api/public/v1/courses/_1_1/contents'


def test_missing_cookies_only_block_protected_blackboard_requests():
    cookies = MagicMock()
    cookies.cookie_header.return_value = ''
    mock = ScriptedTransport(lambda _request: mock_response(200, body=b'{}'))
    fetcher = HttpFetcher(cookie_store=cookies, auth_origin=ORIGIN, transport=mock.transport)
    with pytest.raises(SessionRequired):
        fetcher.fetch_json(API)
    assert mock.requests == []
    # Unprotected requests still go out, and none carries a Cookie header.
    assert fetcher.fetch_json(ORIGIN + '/public/info') == {}
    assert fetcher.fetch_json('https://cdn.example.com/file') == {}
    assert [str(request.url) for request in mock.requests] == [ORIGIN + '/public/info', 'https://cdn.example.com/file']
    assert all(request.headers.get('Cookie') is None for request in mock.requests)


def test_cookie_read_failure_is_a_dependency_not_authentication():
    browser = MagicMock(spec=['cookies', 'close'], backend='ego')
    browser.cookies.side_effect = RuntimeError('fixture transport failure')
    cookies = CookieStore(browser, domains=EXAMPLE_SITE.cookie_origins())
    fetcher = HttpFetcher(cookie_store=cookies, auth_origin=ORIGIN)
    with pytest.raises(BrowserUnavailable):
        fetcher.fetch_json(API)


def test_session_reads_cookies_through_the_injected_provider():
    browser = MagicMock(spec=['cookies', 'close'], backend='fixture')
    browser.cookies.return_value = [{
        'name': 'fixture-cookie', 'value': 'fixture',
        'domain': 'learn.example.edu', 'path': '/', 'secure': True,
    }]
    mock = ScriptedTransport(mock_response(401))
    with patch.object(service, 'BrowserSession', side_effect=AssertionError('the injected provider must win')), \
            patch.object(service, 'HttpFetcher', partial(HttpFetcher, transport=mock.transport)):
        session = service.Session('_1_1', BrowserOptions(), site_config=EXAMPLE_SITE, cookie_provider=browser)
        _, fetcher = session.transport()
        assert session.browser is browser and session.cookies._browser is browser
        try:
            with pytest.raises(SessionRequired):
                fetcher.fetch_json(API)
            request, = mock.requests
            assert request.headers.get('Cookie') == 'fixture-cookie=fixture'
        finally:
            session.close()
    browser.close.assert_called_once()


@pytest.mark.parametrize('failure', [False, True])
def test_raw_request_cleans_up_its_own_group(failure):
    browser = MagicMock(spec=['cookies', 'close'])
    fetcher = MagicMock()
    if failure:
        fetcher.fetch_json.side_effect = SessionRequired('fixture auth failure')
    state = SimpleNamespace(existing_tree={'course_id': '_1_1'})
    with patch.object(service, 'ArchiveState', return_value=state), \
            patch.object(service, 'BrowserSession', return_value=browser) as factory, \
            patch.object(service, 'HttpFetcher', return_value=fetcher):
        if failure:
            with pytest.raises(SessionRequired):
                service.request_get('/tmp/course', '/learn/api/public/v1/courses', site_config=EXAMPLE_SITE)
        else:
            service.request_get('/tmp/course', '/learn/api/public/v1/courses', site_config=EXAMPLE_SITE)
    assert factory.call_args.kwargs == {'session': 'blackboard-request'}
    browser.close.assert_called_once()


@pytest.mark.parametrize('status,target,expected', [
    (401, API, SessionRequired),
    (403, API, FetchError),
    (401, 'https://cdn.example.com/file', FetchError),
])
def test_auth_http_status_is_origin_scoped(status, target, expected):
    # The request lands on *target* through a redirect before that status is returned.
    mock = ScriptedTransport(mock_response(status))
    mock.responses.insert(0, mock_response(302, headers={'Location': target}))
    fetcher = HttpFetcher(auth_origin=ORIGIN, transport=mock.transport)
    with pytest.raises(expected):
        fetcher.fetch_json(API)


def test_login_redirect_stops_before_dispatch_and_final_response_is_closed():
    target = ORIGIN + '/webapps/login/'
    redirect_body = RawBody()
    mock = ScriptedTransport(mock_response(302, headers={'Location': target}, stream=redirect_body))
    fetcher = HttpFetcher(auth_origin=ORIGIN, transport=mock.transport)
    # Sign-in wins even when the URL policy would also reject the target.
    with pytest.raises(SessionRequired):
        fetcher.fetch_json(API, url_policy=lambda url: url == API)
    assert [str(request.url) for request in mock.requests] == [API]
    assert redirect_body.close_count == 1


def test_html_without_login_route_is_not_an_auth_signal():
    mock = ScriptedTransport(mock_response(200, body=b'<html>sign in to Zoom</html>'))
    fetcher = HttpFetcher(auth_origin=ORIGIN, transport=mock.transport)
    with pytest.raises(FetchError):
        fetcher.fetch_json(API)


def test_metadata_auth_interruption_propagates_instead_of_becoming_partial():
    fetcher = MagicMock()
    fetcher.fetch_json.side_effect = SessionRequired('sign in')
    with pytest.raises(SessionRequired):
        RestCrawler(fetcher, '_1_1', site_config=EXAMPLE_SITE).crawl()
    assert fetcher.fetch_json.call_count == 1


def test_mixed_failure_keeps_auth_priority_and_stops_later_resources(tmp_path):
    urls = [f'{ORIGIN}/bbcswebdav/xid-{i}_1' for i in range(4)]
    page = Page(
        '_1_1', 'Week 1', None, None, 0, ['Week 1'],
        ORIGIN + '/ultra/courses/_1_1/outline', 'Notes',
        [Attachment(f'doc_{i}.pdf', url, original_filename=f'doc_{i}.pdf') for i, url in enumerate(urls)],
        [], [], [],
    )
    service.capture(tmp_path, '_1_1', None, pages=[page], source_status={'rest': {}}, site_config=EXAMPLE_SITE)
    barrier = threading.Barrier(service._DOWNLOAD_WORKERS, timeout=5)
    auth_failed = threading.Event()
    ran: list[int] = []
    lock = threading.Lock()

    def make_cb(idx: int):
        def cb(stage: Path) -> dict:
            with lock:
                ran.append(idx)
            barrier.wait()
            if idx == 1:
                auth_failed.set()
                raise SessionRequired('sign in')
            # Complete after the auth failure is drained so it stays the action item.
            auth_failed.wait(timeout=5)
            time.sleep(0.05)
            if idx == 0:
                return {'status': 'failed', 'reason': 'boom'}
            (stage / f'ok_{idx}.pdf').write_bytes(b'%PDF-1.4\nexample\n%%EOF\n')
            return {'status': 'downloaded'}
        return cb

    callbacks = {url: make_cb(idx) for idx, url in enumerate(urls)}
    session = SimpleNamespace(transport=lambda: (None, None))
    with patch.object(providers.AttachmentsProvider, 'build',
                      lambda self, ctx, resource: callbacks[resource['url']]):
        result = service.fetch(tmp_path, FetchRequest(kinds=('attachments',)), session, site_config=EXAMPLE_SITE)
    assert result['outcome'] == 'needs-action'
    assert not result['complete']
    assert [row['status'] for row in result['results']] == ['failed', 'failed', 'downloaded']
    assert not result['results'][0].get('needs_action')
    assert result['results'][1]['needs_action']
    assert sorted(ran) == list(range(service._DOWNLOAD_WORKERS))


@pytest.mark.parametrize('boundary,phase', [('capture', 'capture'), ('fetch', 'fetch')])
def test_pull_error_solution_selects_the_phase_and_preserves_scope(tmp_path, boundary, phase):
    output = io.StringIO()
    argv = ['pull', '_1_1', '--site', EXAMPLE_SITE.origin, '--root', str(tmp_path / 'course space'), '--kind', 'attachments',
            '--resource', 'attachments:fixture', '--browser-session', 'shared session', '--refresh']
    (tmp_path / 'course space').mkdir()
    with patch.object(service, 'Session'), \
            patch.object(service, 'capture', return_value={'outcome': 'complete'}), \
            patch.object(service, 'fetch', return_value={'outcome': 'complete'}), \
            patch.object(service, boundary, side_effect=SessionRequired('sign in')), \
            contextlib.redirect_stdout(output):
        assert cli.main(argv) == 4
    error = json.loads(output.getvalue())['errors'][0]
    assert error['code'] == 'blackboard.browser_session_required'
    command = shlex.split(error['solution'].splitlines()[1])
    assert command[2] == 'pull'
    assert ('--files-only' in command) == (phase == 'fetch')
    assert ('_1_1' in command) == (phase == 'capture')
    parsed = cli.build_parser().parse_args(command[2:])
    assert parsed.browser_session == 'shared session' and not hasattr(parsed, 'browser_backend')
    assert parsed.root == tmp_path / 'course space'
    assert parsed.resource == ['attachments:fixture'] and parsed.kind == ['attachments']
    assert not parsed.refresh


def test_auth_resource_result_emits_stable_code_and_solution():
    data = {'snapshot': 'snap', 'outcome': 'needs-action', 'results': [
        {'status': 'failed', 'needs_action': False}, {'status': 'failed', 'needs_action': True}]}
    output = io.StringIO()
    with patch.object(cli, 'execute', return_value=(data, 4)), contextlib.redirect_stdout(output):
        assert cli.main(['pull', '_1_1', '--root', '/tmp/course', '--browser-session', 'course-sync']) == 4
    payload = json.loads(output.getvalue())
    assert payload['data']['snapshot'] == 'snap'
    assert payload['errors'][0]['code'] == 'blackboard.browser_session_required'
    solution = shlex.split(payload['errors'][0]['solution'].splitlines()[1])
    assert solution[2:4] == ['pull', '--files-only']


@pytest.mark.parametrize('error_type', [OSError, KeyboardInterrupt])
def test_attach_error_context_attaches_solution_and_data(error_type):
    exc = error_type('boom')
    payload = {'pending': ['a.pdf']}
    attach_error_context(exc, solution='Free space and retry', data=payload)
    assert type(exc) is error_type
    assert exc.solution == 'Free space and retry'
    assert exc.data == payload


def test_attach_error_context_none_arguments_do_not_overwrite():
    exc = OSError('permission denied')
    original_data = {'pending': ['old.pdf']}
    attach_error_context(exc, solution='Original solution', data=original_data)
    attach_error_context(exc, solution=None, data=None)
    assert exc.solution == 'Original solution'
    assert exc.data == original_data
    attach_error_context(exc, solution='Updated solution')
    assert exc.solution == 'Updated solution'
    assert exc.data == original_data


def test_attach_error_context_none_arguments_do_not_create_attributes():
    exc = KeyboardInterrupt()
    attach_error_context(exc, solution=None, data=None)
    assert not hasattr(exc, 'solution')
    assert not hasattr(exc, 'data')


def test_registry_covers_every_kind_exactly_once():
    # The CLI validates --kind against cli_requests.KINDS; fetch dispatches
    # through providers.REGISTRY, so the two must cover the same kinds.
    assert set(providers.REGISTRY) == set(cli_requests.KINDS)
