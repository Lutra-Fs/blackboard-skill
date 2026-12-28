from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from blackboard import course_service
from blackboard import external_documents as ext
from blackboard import resource_store as store
from blackboard import youtube_transcripts as yt
from blackboard.cli import main
from blackboard.redaction import clean, is_secret_key

URL = 'https://example.com/guide.pdf'


def test_unmodified_stage_keeps_bytes_and_verified_evidence(tmp_path):
    with store.Store(tmp_path, create=True) as db:
        key = db.asset('attachments', URL)
        with patch.object(store, 'file_evidence', wraps=store.file_evidence) as evidence:
            with db.acquisition(key, 'snapshot') as acq:
                verified = {}
                for suffix in ('json', 'md', 'srt', 'vtt'):
                    path = acq.stage / f'item.{suffix}'
                    path.write_bytes(b'{ "text": "hello" }\r\n')
                    verified[path.resolve()] = (store.file_stat_key(path), store.file_evidence(path))
                evidence.reset_mock()
                acq.result = {'status': 'downloaded', store.VERIFIED_EVIDENCE_KEY: verified}
            evidence.assert_not_called()
        assert acq.outcome['status'] == 'downloaded'
        assert len(verified) == 4
        for source in verified:
            assert (tmp_path / source.name).read_bytes() == b'{ "text": "hello" }\r\n'


@pytest.mark.parametrize('batch', [False, True])
def test_existing_target_hashed_once(tmp_path, batch):
    target = tmp_path.resolve() / 'item.md'
    target.write_text('hello')
    with store.Store(tmp_path, create=True) as db:
        key = db.asset('attachments', URL)
        with patch.object(store, 'sha256_file', wraps=store.sha256_file) as digest:
            batching = db.batch() if batch else nullcontext()
            with batching, db.acquisition(key, 'snapshot') as acq:
                (acq.stage / target.name).write_text('hello')
                acq.result = {'status': 'downloaded'}
            assert acq.outcome['status'] == 'downloaded'
            assert sum(call.args[0] == target for call in digest.call_args_list) == 1


@pytest.mark.parametrize('reopen', [False, True])
def test_publish_rechecks_target_after_change_or_reopen(tmp_path, reopen):
    source = tmp_path / 'source.md'
    target = tmp_path / 'target.md'
    source.write_text('hello')
    target.write_text('hello')
    with store.Store(tmp_path, create=True) as db:
        attempt = db.start(db.asset('attachments', URL), 'snapshot')
        db.prepare(attempt, [(source, Path(target.name))])
        if not reopen:
            target.write_text('changed')
            with pytest.raises(store.ArchiveIntegrityError, match='destination changed'):
                db.publish(attempt)
            return
    with (
        store.Store(tmp_path, writable=True) as db,
        patch.object(store, 'sha256_file', wraps=store.sha256_file) as digest,
    ):
        db.publish(attempt)
        digest.assert_called_once_with(target.resolve())


def test_files_cli_only_stats_requested_page(tmp_path, capsys, monkeypatch):
    with store.Store(tmp_path, create=True) as db:
        key = db.asset('attachments', URL)
        with db.acquisition(key, 'snapshot') as acq:
            for name in ('c.md', 'b.md', 'a.md'):
                (acq.stage / name).write_text(name)
            acq.result = {'status': 'downloaded'}
        assert db.files_page(key, offset=3, limit=1) == ([], 3)
    (tmp_path / 'b.md').unlink()
    checked = []
    is_file = Path.is_file

    def counted(path):
        if path.suffix == '.md':
            checked.append(path.name)
        return is_file(path)

    monkeypatch.setattr(Path, 'is_file', counted)
    assert main(['files', '--root', str(tmp_path), '--offset', '1', '--limit', '1', '--format', 'data']) == 0
    page = json.loads(capsys.readouterr().out)
    assert checked == ['b.md']
    assert (page['total'], page['next_offset']) == (3, 2)
    assert page['files'][0]['status'] == 'missing'


def test_files_page_uses_direct_lookup_for_single_key(tmp_path):
    class NoScanDict(dict):
        def items(self):
            raise AssertionError('unexpected full resource scan via items()')

        def __iter__(self):
            raise AssertionError('unexpected full resource scan via __iter__()')

    with store.Store(tmp_path, create=True) as db:
        first = db.asset('attachments', 'https://example.com/first.pdf')
        with db.acquisition(first, 'snapshot') as acq:
            (acq.stage / 'b.md').write_text('bravo')
            (acq.stage / 'a.md').write_text('alpha')
            acq.result = {'status': 'downloaded'}
        second = db.asset('attachments', 'https://example.com/second.pdf')
        with db.acquisition(second, 'snapshot') as acq:
            (acq.stage / 'c.md').write_text('charlie')
            acq.result = {'status': 'downloaded'}

        original = db._data['resources']
        db._data['resources'] = NoScanDict(original)
        try:
            rows, total = db.files_page(key=first)
            assert total == 2
            assert [row['path'] for row in rows] == ['a.md', 'b.md']
            assert all(row['asset_id'] == first and row['present'] for row in rows)

            sliced, sliced_total = db.files_page(key=first, offset=1, limit=1)
            assert sliced_total == 2
            assert [row['path'] for row in sliced] == ['b.md']

            assert db.files_page(key='attachments:missing') == ([], 0)
            assert db.files_page(key='attachments:missing', offset=2, limit=5) == ([], 0)
        finally:
            db._data['resources'] = original

        all_none, total_none = db.files_page(key=None)
        all_empty, total_empty = db.files_page(key='')
        assert total_none == total_empty == 3
        assert [row['path'] for row in all_none] == ['a.md', 'b.md', 'c.md']
        assert all_empty == all_none


def test_registered_files_and_local_size_avoid_scans_and_stats(tmp_path, monkeypatch):
    class NoScanDict(dict):
        def items(self):
            raise AssertionError('unexpected full resource scan via items()')

        def __iter__(self):
            raise AssertionError('unexpected full resource scan via __iter__()')

    with store.Store(tmp_path, create=True) as db:
        key = db.asset('attachments', URL)
        with db.acquisition(key, 'snapshot') as acq:
            (acq.stage / 'guide.md').write_text('hello world')
            acq.result = {'status': 'downloaded'}
        other = db.asset('attachments', 'https://example.com/other.pdf')
        with db.acquisition(other, 'snapshot') as acq:
            (acq.stage / 'other.md').write_text('other')
            acq.result = {'status': 'downloaded'}

        original = db._data['resources']
        db._data['resources'] = NoScanDict(original)
        stat_calls = []
        monkeypatch.setattr(Path, 'is_file', lambda self: stat_calls.append(self) or True)
        try:
            reg = db.registered_files(key)
            assert len(reg) == 1
            assert reg[0]['path'] == 'guide.md'
            assert reg[0]['size'] == len('hello world')
            reg[0]['size'] = -1
            reg.clear()
            assert db.registered_files(key)[0]['size'] == len('hello world')
            assert db.registered_files('attachments:missing') == []

            assert course_service._local_size(db, key, ['guide.md']) == len('hello world')
            assert course_service._local_size(db, key, []) is None
            assert course_service._local_size(db, key, ['guide.md', 'extra.md']) is None
            assert course_service._local_size(db, key, ['wrong.md']) is None
            assert course_service._local_size(db, 'attachments:missing', ['guide.md']) is None
            assert stat_calls == []
        finally:
            db._data['resources'] = original


def test_private_providers_defer_fsync_to_publish(tmp_path):
    def download(url, path, *, headers):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'%PDF-1.4\nexample\n%%EOF\n')

    with store.Store(tmp_path, create=True) as db:
        key = db.asset('attachments', URL)
        with db.acquisition(key, 'snapshot') as acq:
            link = yt.YouTubeLink('https://www.youtube.com/watch?v=abc123', course_root=acq.stage)
            doc = ext.ExternalDoc(URL, course_root=acq.stage, normalized_bucket='Week_02')
            with patch('os.fsync') as sync:
                yt.save_transcripts(link, {}, languages=['en'], cookies_browser=None)
                acq.result = ext.download_document(doc, fetcher=SimpleNamespace(download=download))
                sync.assert_not_called()
        assert acq.outcome['status'] == 'downloaded'
        assert not store.is_private_stage(acq.stage)


def test_secret_key_cache_preserves_non_string_dict_keys():
    is_secret_key.cache_clear()
    assert clean({1: 'a', 'access_token': 'hidden'}) == {1: 'a'}
    assert is_secret_key('access_token')
    assert is_secret_key.cache_info().hits == 1
    assert is_secret_key.cache_info().maxsize == 4096
