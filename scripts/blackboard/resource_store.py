"""Course-local acquisition facts; snapshots remain ordinary immutable files."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .archive_io import (
    ArchiveIntegrityError,
    atomic_write_json,
    fsync_directory,
    is_dataless,
    load_json_object,
    safe_archive_path,
)
from .content_rules import sha256_file
# Redaction of persisted values (key-name and query based) lives in
# ``redaction`` with the single shared secret-key vocabulary; this module
# re-exports the names its callers use.
from .redaction import clean, redact_urls_for_error, stable_url


_SHA256_RE = re.compile(r'[a-f0-9]{64}')
FileStatKey = tuple[int, int, int, int]
VERIFIED_EVIDENCE_KEY = '_verified_evidence'

MAX_ZIP_ENTRIES = 10_000
MAX_ZIP_COMPRESSION_RATIO = 100
ZIP_RATIO_MIN_UNCOMPRESSED_BYTES = 10 * 1024 * 1024  # 10 MiB floor for small Office XML docs
_ZIP_READ_CHUNK_BYTES = 1024 * 1024  # 1 MiB
MAX_IN_MEMORY_TEXT_BYTES = 32 * 1024 * 1024  # 32 MiB cap for in-memory text/JSON reads


_active_stage: ContextVar[Path | None] = ContextVar('active_stage', default=None)


def is_private_stage(root: Path) -> bool:
    return root == _active_stage.get()


def run_in_stage(stage: Path, callback: Callable[[Path], Any]) -> Any:
    """Invoke *callback(stage)* with *stage* bound as the active private stage."""
    token = _active_stage.set(stage)
    try:
        return callback(stage)
    finally:
        _active_stage.reset(token)


def write_stage_json(path: Path, data: Any) -> None:
    """Only for private provider output; publish fsyncs before linking."""
    with path.open('w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write('\n')


def file_stat_key(path: Path) -> FileStatKey | None:
    """Return (st_dev, st_ino, st_size, st_mtime_ns) for a non-empty regular file."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
            return None
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except (OSError, AttributeError):
        return None


def _verify_file_sha256(
    path: Path,
    expected_sha256: str,
    verified_hashes: dict[Path, tuple[FileStatKey, str]] | None = None,
) -> bool:
    stat_key = file_stat_key(path)
    if stat_key is not None and verified_hashes:
        cached = verified_hashes.get(path.resolve())
        if cached is not None and cached[0] == stat_key and cached[1] == expected_sha256:
            return True
    if path.is_symlink() or not path.is_file():
        return False
    if sha256_file(path) != expected_sha256:
        return False
    if verified_hashes is not None and stat_key is not None and file_stat_key(path) == stat_key:
        verified_hashes[path.resolve()] = (stat_key, expected_sha256)
    return True


def dumps(value):
    return json.dumps(clean(value), ensure_ascii=False, sort_keys=True)


def asset_id(kind: str, url: str) -> str:
    return kind + ':' + hashlib.sha256(stable_url(url).encode()).hexdigest()[:24]


def matches_registered_file(
    path: Path,
    expected_sha256: str,
    registered: list[dict[str, Any]],
    *,
    expected_size: int | None = None,
    require_nonempty: bool = False,
    verified_hashes: dict[Path, tuple[FileStatKey, str]] | None = None,
) -> bool:
    """Verify *path* matches *expected_sha256* without hydrating dataless iCloud files."""
    if path.is_symlink() or not path.is_file():
        return False
    if is_dataless(path):
        try:
            actual_size = os.lstat(path).st_size
        except OSError:
            return False
        if require_nonempty and actual_size == 0:
            return False
        if expected_size is not None and actual_size != expected_size:
            return False
        return any(
            f.get('sha256') == expected_sha256 and type(f.get('size')) is int and f['size'] == actual_size
            for f in registered
        )
    if require_nonempty:
        try:
            if os.lstat(path).st_size == 0:
                return False
        except OSError:
            return False
    return _verify_file_sha256(path, expected_sha256, verified_hashes)


def _validate_zip_container(
    z: zipfile.ZipFile,
    archive_size: int,
    prefix: str | None = None,
    *,
    max_entries: int | None = None,
    max_compression_ratio: int | None = None,
    ratio_min_uncompressed_bytes: int | None = None,
    chunk_size: int | None = None,
) -> None:
    """Validate ZIP/Office structure and stream-decompress members within strict bounds."""
    entry_limit = MAX_ZIP_ENTRIES if max_entries is None else max_entries
    ratio_limit = MAX_ZIP_COMPRESSION_RATIO if max_compression_ratio is None else max_compression_ratio
    ratio_floor = ZIP_RATIO_MIN_UNCOMPRESSED_BYTES if ratio_min_uncompressed_bytes is None else ratio_min_uncompressed_bytes
    read_chunk = _ZIP_READ_CHUNK_BYTES if chunk_size is None else chunk_size

    infos = z.infolist()
    if len(infos) > entry_limit:
        raise ArchiveIntegrityError(f'ZIP entry count exceeds limit ({entry_limit})')

    if prefix:
        has_content_types = False
        has_prefix = False
        for info in infos:
            if info.filename == '[Content_Types].xml':
                has_content_types = True
            if info.filename.startswith(prefix):
                has_prefix = True
            if has_content_types and has_prefix:
                break
        if not (has_content_types and has_prefix):
            raise ArchiveIntegrityError('Invalid Office/ZIP container')

    effective_limit = max(ratio_floor, archive_size * ratio_limit)

    declared_total = 0
    for info in infos:
        if info.file_size < 0:
            raise ArchiveIntegrityError('Invalid ZIP member size')
        declared_total += info.file_size
        if declared_total > effective_limit:
            raise ArchiveIntegrityError(
                f'ZIP compression ratio exceeds limit ({ratio_limit}:1)'
            )

    total_read = 0
    for info in infos:
        with z.open(info, 'r') as member:
            while True:
                to_read = min(read_chunk, effective_limit - total_read + 1)
                chunk = member.read(to_read)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > effective_limit:
                    raise ArchiveIntegrityError(
                        f'ZIP compression ratio exceeds limit ({ratio_limit}:1)'
                    )


def _validate_ris_file(path: Path, size: int, *, max_bytes: int | None = None) -> None:
    """Stream-validate RIS markers without loading the entire file into memory."""
    limit = MAX_IN_MEMORY_TEXT_BYTES if max_bytes is None else max_bytes
    if size > limit:
        raise ArchiveIntegrityError(f'RIS file exceeds size limit ({limit} bytes)')
    has_ty = False
    has_er = False
    total_chars = 0
    try:
        with path.open('r', encoding='utf-8-sig') as f:
            for line in f:
                total_chars += len(line)
                if total_chars > limit:
                    raise ArchiveIntegrityError(f'RIS file exceeds size limit ({limit} bytes)')
                if not has_ty and line.startswith('TY  - '):
                    has_ty = True
                if not has_er and line.startswith('ER  -'):
                    has_er = True
                if has_ty and has_er:
                    return
    except UnicodeDecodeError as exc:
        raise ArchiveIntegrityError('Invalid RIS records') from exc
    if not (has_ty and has_er):
        raise ArchiveIntegrityError('Invalid RIS records')


def validate_file_signature(path: Path, expected_name: str | None = None) -> int:
    """Check signatures/containers rather than trusting a suffix or HTTP MIME."""
    name = (expected_name or path.name).lower()
    if not path.is_file() or path.is_symlink():
        raise ArchiveIntegrityError('Missing, empty or symlink file')
    size = path.stat().st_size
    if size == 0:
        raise ArchiveIntegrityError('Missing, empty or symlink file')
    with path.open('rb') as f:
        head = f.read(1024)
    if name.endswith('.pdf'):
        if b'%PDF-' not in head:
            raise ArchiveIntegrityError('Expected PDF signature')
        with path.open('rb') as f:
            f.seek(max(0, size - 65536))
            if b'%%EOF' not in f.read():
                raise ArchiveIntegrityError('Incomplete PDF: EOF marker missing')
    elif name.endswith(('.xlsx', '.docx', '.pptx', '.zip')):
        prefix = {'xlsx': 'xl/', 'docx': 'word/', 'pptx': 'ppt/'}.get(name.rsplit('.', 1)[-1])
        try:
            with zipfile.ZipFile(path) as z:
                _validate_zip_container(z, size, prefix=prefix)
        except ArchiveIntegrityError:
            raise
        except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
            raise ArchiveIntegrityError('Expected Office/ZIP container') from exc
    elif name.endswith('.epub'):
        try:
            with zipfile.ZipFile(path) as z:
                _validate_zip_container(z, size)
                try:
                    mimetype_bytes = z.read('mimetype')
                except KeyError as exc:
                    raise ArchiveIntegrityError('Expected EPUB mimetype entry') from exc
                if mimetype_bytes.strip() != b'application/epub+zip':
                    raise ArchiveIntegrityError('Expected EPUB mimetype entry')
        except ArchiveIntegrityError:
            raise
        except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
            raise ArchiveIntegrityError('Expected EPUB container') from exc
    elif name.endswith(('.doc', '.xls', '.ppt')) and not head.startswith(bytes.fromhex('d0cf11e0a1b11ae1')):
        raise ArchiveIntegrityError('Expected legacy Office signature')
    elif name.endswith('.ris'):
        _validate_ris_file(path, size)
    elif name.endswith('.json'):
        if size > MAX_IN_MEMORY_TEXT_BYTES:
            raise ArchiveIntegrityError(f'JSON file exceeds size limit ({MAX_IN_MEMORY_TEXT_BYTES} bytes)')
        try:
            json.loads(path.read_text(encoding='utf-8'))  # Lists are valid caption documents.
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise ArchiveIntegrityError('Invalid JSON document') from exc
    elif head.lstrip().lower().startswith((b'<!doctype html', b'<html')) and not name.endswith(('.html', '.htm')):
        raise ArchiveIntegrityError('Unexpected HTML response')
    return size


def file_evidence(path: Path, expected_name: str | None = None) -> dict[str, Any]:
    """Check signatures/containers rather than trusting a suffix or HTTP MIME."""
    size = validate_file_signature(path, expected_name=expected_name)
    return {'sha256': sha256_file(path), 'size': size, 'validation': 'signature-container'}


class Acquisition:
    """Handle for one in-flight provider download inside ``Store.acquisition``.

    ``stage`` is the empty per-attempt staging directory the provider writes
    into; the caller stores the provider's outcome dict in ``result``. When
    the context manager exits it fills ``outcome`` with the final fetch
    result row (published or failed) for the
    caller to return.
    """

    def __init__(self, attempt: str, stage: Path, key: str = ''):
        self.attempt = attempt
        self.stage = stage
        self.key = key
        self.result: dict[str, Any]
        self.outcome: dict[str, Any] | None = None


def _acquisition_errors() -> tuple[type[BaseException], ...]:
    """Provider/network failures that end an acquisition as 'failed'.

    Imported lazily so the store module keeps its minimal import graph;
    anything else propagates and leaves the attempt to recover().
    """
    from .browser_backend import BrowserUnavailable, SessionRequired
    from .safe_fetch import FetchError
    from .runtime import CommandExecutionError
    return (ArchiveIntegrityError, FetchError, SessionRequired, BrowserUnavailable, CommandExecutionError, OSError)


def _needs_action(exc: BaseException) -> bool:
    from .browser_backend import SessionRequired
    return isinstance(exc, SessionRequired) and exc.retryable


class Store:
    """One atomic course state. Writers hold CourseLock; reads never create files."""
    def __init__(self, root: Path, *, create: bool = False, writable: bool | None = None):
        self.root = root.resolve()
        self.path = safe_archive_path(self.root, '_blackboard/state.json', label='course state')
        self.writable = create if writable is None else writable
        self._dirty = False
        self._prepared_source_hashes: dict[str, dict[Path, tuple[FileStatKey, str]]] = {}
        self._dirty_keys: set[str] = set()
        self._attempt_index: dict[str, tuple[str, str]] = {}
        self._files_by_path: dict[str, list[dict[str, Any]]] = {}
        self._file_keys_by_path: dict[str, set[str]] = {}
        self._batch_depth = 0
        self._batch_flush_every = 32
        self._batch_queue: list[str] = []
        self._batch_attempts: set[str] = set()
        self._batch_keys: set[str] = set()
        self._batch_files_by_path: dict[str, list[dict[str, Any]]] = {}
        self._last_batch_flush_exc: BaseException | None = None
        data = load_json_object(self.path)
        if data is None:
            if not create:
                raise ArchiveIntegrityError('State missing; restore an initialized archive or capture a new course')
            data = {'schema_version': 1, 'resources': {}, 'runs': []}
        # State is a validated JSON object; sub-structure is checked by
        # check(). The raw document is private: callers use the query/command
        # methods below instead of mutating the structure directly.
        self._data: dict[str, Any] = data
        resources = self._data.get('resources')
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
            if old_ignore and not isinstance(old_ignore.get('reason'), str):
                raise ArchiveIntegrityError('Legacy exclusion requires a reason')
            if old_ignore and 'decision' not in resource:
                resource['decision'] = {'decision': 'exclude', 'reason': old_ignore['reason'],
                                        'snapshot': old_ignore.get('snapshot', 'legacy')}
            if old_defer:
                resource['previous_retry_note'] = clean(old_defer.get('reason', ''))
        self.check()
        self._rebuild_indexes()

    def _rebuild_indexes(self) -> None:
        self._attempt_index = {}
        self._files_by_path = {}
        self._file_keys_by_path = {}
        for key, resource in self._data['resources'].items():
            for slot in ('pending', 'success', 'failure'):
                entry = resource.get(slot)
                if isinstance(entry, dict) and 'id' in entry:
                    self._attempt_index[entry['id']] = (key, slot)
            for item in resource.get('files', []):
                path = item['path']
                self._files_by_path.setdefault(path, []).append(item)
                self._file_keys_by_path.setdefault(path, set()).add(key)

    def identity(self) -> dict[str, str] | None:
        """The bound ``(origin, course_id)`` archive identity, if any."""
        return self._data.get('archive_identity')

    def pending_ids(self) -> list[str]:
        """Resource IDs with an unfinished (running/prepared) attempt, sorted."""
        return sorted(key for key, resource in self._data['resources'].items() if 'pending' in resource)

    def prepared_attempt_count(self) -> int:
        """Attempts persisted as prepared, i.e. crash-recoverable publications."""
        return sum(resource.get('pending', {}).get('status') == 'prepared'
                   for resource in self._data['resources'].values())

    def runs(self) -> list[dict[str, Any]]:
        """The bounded command-run history, oldest first."""
        return list(self._data['runs'])

    def registered_resources(self) -> dict[str, dict[str, Any]]:
        """Catalog row (kind, url, revision metadata) per registered resource."""
        return {key: {'asset_id': key, 'kind': resource['kind'], 'url': resource['url'],
                      'metadata': resource.get('revision', {})}
                for key, resource in self._data['resources'].items()}

    def registered_files(self, key: str) -> list[dict[str, Any]]:
        """Registered file evidence rows for *key* without filesystem checks."""
        resource = self._data['resources'].get(key)
        if resource is None:
            return []
        return [dict(evidence) for evidence in resource['files']]

    @staticmethod
    def _require(condition: Any) -> None:
        if not condition:
            raise ValueError('State invariant failed')

    def _check_envelope(self, verified_dirs: set[str]) -> None:
        require = self._require
        require(self._data['schema_version'] == 1)
        require(isinstance(self._data['resources'], dict) and isinstance(self._data['runs'], list))
        identity = self._data.get('archive_identity')
        if identity is not None:
            require(isinstance(identity, dict))
            require(isinstance(identity.get('origin'), str) and bool(identity['origin']))
            require(isinstance(identity.get('course_id'), str) and bool(identity['course_id']))
        require(isinstance(self._data.get('file_cleanup', []), list))
        for entry in self._data.get('file_cleanup', []):
            for side in ('old', 'new'):
                safe_archive_path(self.root, entry[side]['path'], root_resolved=True, verified_dirs=verified_dirs)
                require(_SHA256_RE.fullmatch(entry[side]['sha256']))
        for run in self._data['runs']:
            require(all(isinstance(run[k], str) for k in ('id', 'command', 'started_at', 'status')))

    def _check_resource(self, key: str, resource: dict[str, Any], verified_dirs: set[str]) -> None:
        require = self._require
        require(key == asset_id(resource['kind'], resource['url']))
        require(resource['url'] == stable_url(resource['url']))
        require(isinstance(resource['files'], list))
        paths = set()
        for item in resource['files']:
            safe_archive_path(self.root, item['path'], root_resolved=True, verified_dirs=verified_dirs)
            require(item['path'] not in paths)
            paths.add(item['path'])
            require(_SHA256_RE.fullmatch(item['sha256']))
            require(isinstance(item['size'], int) and item['size'] >= 0)
            require(all(isinstance(item[k], str) for k in ('validation', 'attempt_id', 'snapshot')))
        for slot in ('success', 'failure', 'pending'):
            if slot not in resource:
                continue
            item = resource[slot]
            require(all(isinstance(item[k], str) for k in ('id', 'snapshot', 'status', 'started_at')))
            if slot == 'success':
                require(item['status'] in ('complete', 'no-captions'))
                require(isinstance(item['paths'], list))
                require(all(path in paths for path in item['paths']))
                for link in item.get('links', []):
                    require(isinstance(link['url'], str) and link['url'] == stable_url(link['url']))
            elif slot == 'pending':
                require(item['status'] in ('running', 'prepared'))
                if item['status'] == 'prepared':
                    require(item['final_status'] in ('complete', 'no-captions'))
                    for f in item['files']:
                        safe_archive_path(self.root, f['source'], root_resolved=True, verified_dirs=verified_dirs)
                        safe_archive_path(self.root, f['path'], root_resolved=True, verified_dirs=verified_dirs)
                        require(_SHA256_RE.fullmatch(f['sha256']))
                        require(isinstance(f['size'], int) and f['size'] >= 0)
                        require(isinstance(f['validation'], str))
        if 'decision' in resource:
            info = resource['decision']
            require(info['decision'] in ('fetch', 'unavailable', 'exclude'))
            require(isinstance(info['reason'], str) and bool(info['reason'].strip()))
            require(isinstance(info['snapshot'], str))

    def check(self, *, keys: set[str] | None = None):
        verified_dirs: set[str] = set()
        try:
            self._check_envelope(verified_dirs)
            resources = self._data['resources']
            if keys is None:
                for key, resource in resources.items():
                    self._check_resource(key, resource, verified_dirs)
            else:
                for key in keys:
                    if key in resources:
                        self._check_resource(key, resources[key], verified_dirs)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ArchiveIntegrityError('Invalid or unsupported course state; preserved without overwrite') from exc

    def save(self):
        if not self.writable:
            raise ArchiveIntegrityError('Read-only course state')
        self.check(keys=self._dirty_keys)
        try:
            atomic_write_json(self.path, self._data)
            self._dirty = False
            self._dirty_keys.clear()
        except Exception:
            # Keep caller recovery decisions consistent with the durable state.
            self._data = load_json_object(self.path) or {'schema_version': 1, 'resources': {}, 'runs': []}
            self._dirty = False
            self._dirty_keys.clear()
            self._rebuild_indexes()
            raise

    def flush(self):
        """Persist deferred in-memory metadata updates and any buffered batch commits."""
        if self._batch_queue:
            self._flush_batch()
        if self._dirty:
            self.save()

    def _clear_batch_tracking(self) -> None:
        self._batch_queue.clear()
        self._batch_attempts.clear()
        self._batch_keys.clear()
        self._batch_files_by_path.clear()

    @contextmanager
    def batch(self, flush_every: int = 32) -> Iterator[Store]:
        """Buffer prepared acquisitions and commit them in bounded two-phase chunks.

        Reentrant: nested ``batch()`` blocks tighten ``flush_every`` if smaller
        and defer the final flush until the outermost batch exits.
        """
        if flush_every < 1:
            raise ValueError('flush_every must be at least 1')
        prev_flush_every = self._batch_flush_every
        if self._batch_depth == 0:
            self._batch_flush_every = flush_every
        else:
            self._batch_flush_every = min(self._batch_flush_every, flush_every)
        self._batch_depth += 1
        try:
            yield self
        finally:
            self._batch_depth -= 1
            self._batch_flush_every = prev_flush_every
            if self._batch_depth == 0:
                try:
                    self.flush()
                finally:
                    self._last_batch_flush_exc = None

    def _flush_batch(self) -> None:
        """Execute one two-phase commit (prepare save, link+fsync, final commit) for buffered attempts."""
        if not self._batch_queue:
            return
        self._last_batch_flush_exc = None
        chunk = list(self._batch_queue)
        self._clear_batch_tracking()

        # Phase A: persist all buffered prepared attempts to state.json in one atomic write.
        try:
            self.save()
        except BaseException as exc:
            self._last_batch_flush_exc = exc
            for attempt in chunk:
                self._prepared_source_hashes.pop(attempt, None)
                self._remove_stage(attempt)
            raise

        # Phase B: fsync staged source files, hard-link targets, and fsync unique parent directories.
        try:
            verified_dirs: set[str] = set()
            dirs_to_fsync: set[Path] = set()
            resolved_chunk: list[tuple[str, str, dict[str, Any]]] = []
            for attempt in chunk:
                attempt_hashes = self._prepared_source_hashes.get(attempt)
                key, pending = self.attempt(attempt)
                if pending['status'] != 'prepared':
                    raise ArchiveIntegrityError('Publication requires a prepared acquisition')
                for item in pending['files']:
                    source = safe_archive_path(self.root, item['source'], root_resolved=True, verified_dirs=verified_dirs)
                    target = safe_archive_path(self.root, item['path'], root_resolved=True, verified_dirs=verified_dirs)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists():
                        registered = self._files_by_path.get(item['path'], [])
                        if not self._matches_existing_target(target, item['sha256'], item['size'], registered, attempt_hashes):
                            raise ArchiveIntegrityError('Prepared destination changed; existing file preserved')
                    else:
                        if not _verify_file_sha256(source, item['sha256'], attempt_hashes):
                            raise ArchiveIntegrityError('Prepared source missing or changed')
                        with source.open('rb') as f:
                            os.fsync(f.fileno())
                        os.link(source, target)
                        dirs_to_fsync.add(target.parent)
                resolved_chunk.append((attempt, key, pending))

            for parent in sorted(dirs_to_fsync):
                fsync_directory(parent)

            # Phase C: settle all published attempts in memory and persist state.json once.
            for attempt, key, pending in resolved_chunk:
                resource = self._data['resources'][key]
                paths = {f['path']: f for f in resource['files']}
                for item in pending['files']:
                    previous = paths.get(item['path'])
                    if previous and previous['sha256'] != item['sha256']:
                        raise ArchiveIntegrityError('Registered original hash disagrees with publication')
                    if not previous:
                        entry = {k: item[k] for k in ('path', 'sha256', 'size', 'validation')} | {
                            'attempt_id': attempt,
                            'snapshot': pending['snapshot'],
                        }
                        resource['files'].append(entry)
                        paths[entry['path']] = entry
                        self._files_by_path.setdefault(entry['path'], []).append(entry)
                        self._file_keys_by_path.setdefault(entry['path'], set()).add(key)
                if 'revision' in pending:
                    resource['revision'] = pending['revision']
                self._dirty_keys.add(key)
                self.finish(attempt, pending['final_status'], {}, save=False)

            self.save()
        except BaseException as exc:
            self._last_batch_flush_exc = exc
            if self._dirty:
                self._data = load_json_object(self.path) or {'schema_version': 1, 'resources': {}, 'runs': []}
                self._dirty = False
                self._dirty_keys.clear()
                self._rebuild_indexes()
            raise
        finally:
            for attempt in chunk:
                self._prepared_source_hashes.pop(attempt, None)

        # Staging directories are removed only after settled success state is durable on disk.
        for attempt in chunk:
            self._remove_stage(attempt)

    def ensure_identity(self, origin: str, course_id: str) -> dict[str, str]:
        """Bind this state file to one site origin and course id.

        The state file remains the sole mutable acquisition authority. Existing
        identity is never silently replaced; a mismatch is a cross-site or
        cross-course integrity error.
        """
        identity = {"origin": str(origin).rstrip("/"), "course_id": str(course_id)}
        current = self._data.get('archive_identity')
        if current is not None and current != identity:
            raise ArchiveIntegrityError(
                'Course state identity does not match the requested site/course'
            )
        if current is None:
            self._data['archive_identity'] = identity
            self.save()
        return identity

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def asset(self, kind, url, metadata=None, *, save: bool = True):
        key = asset_id(kind, url)
        existed = key in self._data['resources']
        resource = self._data['resources'].setdefault(key, {'kind': kind, 'url': stable_url(url), 'files': []})
        revision = {k: clean(v) for k, v in (metadata or {}).items() if k in ('cdn_path', 'checked_snapshot')}
        changed = not existed
        if revision:
            merged = {**resource.get('revision', {}), **revision}
            if merged != resource.get('revision'):
                resource['revision'] = merged
                changed = True
        if changed:
            self._dirty_keys.add(key)
            if save:
                self.save()
            else:
                self._dirty = True
        return key

    def revision(self, key):
        return self._data['resources'][key].get('revision', {})

    def decision_info(self, key):
        return self._data['resources'].get(key, {}).get('decision')

    def set_decision(self, key, decision, reason, snapshot, *, kind, url):
        resource = self._data['resources'].setdefault(key, {'kind': kind, 'url': stable_url(url), 'files': []})
        resource['decision'] = {'decision': decision, 'reason': reason, 'snapshot': snapshot}
        self._dirty = True
        self._dirty_keys.add(key)

    def failure(self, key):
        return self._data['resources'].get(key, {}).get('failure')

    def cleanup_pending(self):
        return list(self._data.get('file_cleanup', []))

    def begin_cleanup(self, entries):
        self._data['file_cleanup'] = list(entries)
        self.save()

    def recover_cleanup(self, *, verified_hashes: dict[Path, tuple[FileStatKey, str]] | None = None):
        completed = []
        while self.cleanup_pending():
            entry = self.cleanup_pending()[0]
            old, new = entry['old'], entry['new']
            replacement = safe_archive_path(self.root, new['path'])
            target = safe_archive_path(self.root, old['path'])
            old_registered = self._files_by_path.get(old['path'])
            new_registered = self._files_by_path.get(new['path'])
            if not old_registered or not new_registered:
                raise ArchiveIntegrityError('Cleanup references unregistered files')
            if not matches_registered_file(
                replacement, new['sha256'], new_registered, verified_hashes=verified_hashes
            ):
                raise ArchiveIntegrityError('Cleanup replacement missing or changed; restore the reviewed file before retrying cleanup')
            if target.exists() or target.is_symlink():
                if not matches_registered_file(
                    target, old['sha256'], old_registered, verified_hashes=verified_hashes
                ):
                    raise ArchiveIntegrityError('Cleanup target changed; existing file preserved')
                target.unlink()
                fsync_directory(target.parent)
            # The intent was saved before unlink, so a crash here is recoverable.
            for key in list(self._file_keys_by_path.get(old['path'], ())):
                resource = self._data['resources'][key]
                resource['files'] = [f for f in resource['files'] if f['path'] != old['path']]
                success = resource.get('success')
                if success and old['path'] in success['paths']:
                    paths = [p for p in success['paths'] if p != old['path']]
                    if any(f['path'] == new['path'] for f in resource['files']):
                        paths.append(new['path'])
                    if paths:
                        success['paths'] = list(dict.fromkeys(paths))
                    else:
                        removed_success = resource.pop('success', None)
                        if removed_success and 'id' in removed_success:
                            self._attempt_index.pop(removed_success['id'], None)
                self._dirty_keys.add(key)
            self._files_by_path.pop(old['path'], None)
            self._file_keys_by_path.pop(old['path'], None)
            self._data['file_cleanup'].pop(0)
            self.save()
            completed.append(entry)
        return completed

    def success(self, key):
        return self._data['resources'].get(key, {}).get('success', {})

    def attempt(self, attempt):
        hit = self._attempt_index.get(attempt)
        if hit is not None:
            key, slot = hit
            resource = self._data['resources'].get(key)
            if resource is not None and resource.get(slot, {}).get('id') == attempt:
                return key, resource[slot]
        raise ArchiveIntegrityError('Unknown acquisition attempt: ' + attempt)

    def start(self, key, snapshot, *, save: bool = True):
        if self._batch_depth > 0 and key in self._batch_keys:
            self._flush_batch()
        resource = self._data['resources'][key]
        if 'pending' in resource:
            raise ArchiveIntegrityError('Recover unfinished acquisition before retrying')
        attempt = uuid.uuid4().hex
        resource['pending'] = {'id': attempt, 'snapshot': snapshot, 'started_at': datetime.now(timezone.utc).isoformat(), 'status': 'running'}
        self._attempt_index[attempt] = (key, 'pending')
        self._dirty_keys.add(key)
        if save and self._batch_depth == 0:
            self.save()
        else:
            self._dirty = True
        return attempt

    def finish(self, attempt, status, result, *, save: bool = True):
        key, pending = self.attempt(attempt)
        resource = self._data['resources'][key]
        outcome = {k: pending[k] for k in ('id', 'snapshot', 'started_at')}
        outcome.update(status=status, finished_at=datetime.now(timezone.utc).isoformat())
        if status in ('complete', 'no-captions'):
            outcome['paths'] = [f['path'] for f in pending.get('files', [])]
            if resource['kind'] == 'panopto-discovery':
                outcome['links'] = [{'url': stable_url(i['url']), 'title': clean(i.get('title'))}
                                    for i in result.get('links', [])]
            target_slot = 'success'
        else:
            outcome['error'] = redact_urls_for_error(str(result.get('error') or result.get('message') or result.get('reason') or status)).replace(str(self.root), '<course>')[:2000]
            outcome['error_code'] = str(result.get('error_code', 'download.failed'))
            target_slot = 'failure'
        previous = resource.get(target_slot)
        if isinstance(previous, dict) and 'id' in previous:
            self._attempt_index.pop(previous['id'], None)
        resource[target_slot] = outcome
        resource.pop('pending', None)
        self._attempt_index[attempt] = (key, target_slot)
        self._dirty_keys.add(key)
        if save and self._batch_depth == 0:
            self.save()
        else:
            self._dirty = True

    def reusable(self, key, snapshot=None, *, _verified_dirs: set[str] | None = None):
        if self._batch_depth > 0 and key in self._batch_keys:
            self._flush_batch()
        outcome = self.success(key)
        if not outcome or (snapshot is not None and outcome['snapshot'] != snapshot):
            return None
        if all(safe_archive_path(self.root, p, root_resolved=True, verified_dirs=_verified_dirs).is_file() for p in outcome['paths']):
            return {'asset_id': key, 'status': 'skipped', 'files': outcome['paths'], 'previous_status': outcome['status']}
        return None

    def _matches_existing_target(
        self, target: Path, expected_sha256: str, expected_size: int,
        registered: list[dict[str, Any]],
        verified_hashes: dict[Path, tuple[FileStatKey, str]] | None = None,
    ) -> bool:
        """Check the target without downloading dataless iCloud files."""
        return matches_registered_file(
            target, expected_sha256, registered, expected_size=expected_size, verified_hashes=verified_hashes
        )

    def prepare(
        self,
        attempt,
        sources,
        *,
        status='complete',
        result=None,
        verified_evidence: dict[Path, tuple[FileStatKey, dict[str, Any]]] | None = None,
    ):
        """Persist exact publication and completion intent before touching targets."""
        key, pending = self.attempt(attempt)
        prepared = []
        attempt_hashes: dict[Path, tuple[FileStatKey, str]] = {}
        has_path_dependency = False
        for source, relative in sources:
            source = Path(source)
            resolved_source = source.resolve()
            stat_key = file_stat_key(source)
            cached = verified_evidence.get(resolved_source) if verified_evidence else None
            if cached is not None and stat_key is not None and cached[0] == stat_key:
                evidence = dict(cached[1])
            else:
                evidence = file_evidence(source)
                after_key = file_stat_key(source)
                stat_key = after_key if after_key is not None and after_key == stat_key else None
            if stat_key is not None:
                attempt_hashes[resolved_source] = (stat_key, evidence['sha256'])
            target = safe_archive_path(self.root, relative, label='published file')
            rel_str = str(relative)
            registered = self._files_by_path.get(rel_str, [])
            in_flight = self._batch_files_by_path.get(rel_str, []) if self._batch_depth > 0 else []
            known_different = (
                any(f['sha256'] != evidence['sha256'] for f in registered)
                or any(f['sha256'] != evidence['sha256'] for f in in_flight)
            )
            use_digest_name = known_different or (target.exists() and not self._matches_existing_target(
                target, evidence['sha256'], evidence['size'], registered, attempt_hashes
            ))
            if use_digest_name:
                stem = target.stem.encode('utf-8')[:150].decode('utf-8', errors='ignore')
                target = target.with_name(f'{stem} [{evidence["sha256"]}]{target.suffix}')
            target_rel = str(target.relative_to(self.root))
            if use_digest_name and target.exists():
                target_registered = self._files_by_path.get(target_rel, [])
                if not self._matches_existing_target(
                    target, evidence['sha256'], evidence['size'], target_registered, attempt_hashes
                ):
                    raise ArchiveIntegrityError('Content-addressed destination collision')
            if self._batch_depth > 0:
                in_flight_target = self._batch_files_by_path.get(target_rel, [])
                if any(f['sha256'] != evidence['sha256'] for f in in_flight_target):
                    raise ArchiveIntegrityError('Content-addressed destination collision')
                if in_flight_target:
                    has_path_dependency = True
            prepared.append({**evidence, 'source': str(resolved_source.relative_to(self.root)), 'path': target_rel})
        if self._batch_depth > 0 and has_path_dependency and self._batch_queue:
            self._flush_batch()
            key, pending = self.attempt(attempt)
        pending.update(status='prepared', files=prepared, final_status=status)
        if result and result.get('cdn_path'):
            pending['revision'] = {'cdn_path': stable_url(result['cdn_path']), 'checked_snapshot': pending['snapshot']}
        self._dirty_keys.add(key)
        if attempt_hashes:
            self._prepared_source_hashes[attempt] = attempt_hashes
        else:
            self._prepared_source_hashes.pop(attempt, None)
        if self._batch_depth > 0:
            self._dirty = True
            if attempt not in self._batch_attempts:
                self._batch_queue.append(attempt)
                self._batch_attempts.add(attempt)
            self._batch_keys.add(key)
            for item in prepared:
                self._batch_files_by_path.setdefault(item['path'], []).append(item)
        else:
            self.save()
        return prepared

    def publish(self, attempt):
        if self._batch_depth > 0 and attempt in self._batch_attempts:
            _, pending = self.attempt(attempt)
            if pending['status'] != 'prepared':
                raise ArchiveIntegrityError('Publication requires a prepared acquisition')
            prepared = list(pending['files'])
            if len(self._batch_queue) >= self._batch_flush_every:
                self._flush_batch()
            return prepared
        attempt_hashes = self._prepared_source_hashes.get(attempt)
        try:
            key, pending = self.attempt(attempt)
            if pending['status'] != 'prepared':
                raise ArchiveIntegrityError('Publication requires a prepared acquisition')
            prepared = pending['files']
            for item in prepared:
                source = safe_archive_path(self.root, item['source'])
                target = safe_archive_path(self.root, item['path'])
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    registered = self._files_by_path.get(item['path'], [])
                    if not self._matches_existing_target(target, item['sha256'], item['size'], registered, attempt_hashes):
                        raise ArchiveIntegrityError('Prepared destination changed; existing file preserved')
                else:
                    if not _verify_file_sha256(source, item['sha256'], attempt_hashes):
                        raise ArchiveIntegrityError('Prepared source missing or changed')
                    with source.open('rb') as f:
                        os.fsync(f.fileno())
                    os.link(source, target)
                    fsync_directory(target.parent)
            resource = self._data['resources'][key]
            paths = {f['path']: f for f in resource['files']}
            for item in prepared:
                previous = paths.get(item['path'])
                if previous and previous['sha256'] != item['sha256']:
                    raise ArchiveIntegrityError('Registered original hash disagrees with publication')
                if not previous:
                    entry = {k: item[k] for k in ('path', 'sha256', 'size', 'validation')} | {'attempt_id': attempt, 'snapshot': pending['snapshot']}
                    resource['files'].append(entry)
                    self._files_by_path.setdefault(entry['path'], []).append(entry)
                    self._file_keys_by_path.setdefault(entry['path'], set()).add(key)
            if 'revision' in pending:
                resource['revision'] = pending['revision']
            self._dirty_keys.add(key)
            self.finish(attempt, pending['final_status'], {})
            return prepared
        finally:
            self._prepared_source_hashes.pop(attempt, None)

    def begin_acquisition(self, key: str, snapshot: str) -> Acquisition:
        """Start an acquisition attempt and create its isolated staging directory.

        Must be called on the main thread before any provider work begins.
        """
        attempt = self.start(key, snapshot, save=False)
        stage = self._stage_path(attempt)
        stage.mkdir(parents=True, exist_ok=False)
        return Acquisition(attempt, stage, key=key)

    def finalize_acquisition(self, record: Acquisition, *, exc: BaseException | None = None) -> dict[str, Any]:
        """Collect, prepare, publish/finish, and clean up a started acquisition.

        Must be called on the main thread. When *exc* is provided it is handled
        through the same error/cleanup path as exceptions raised during
        preparation or publication.
        """
        attempt = record.attempt
        stage = record.stage
        key = record.key
        try:
            if exc is not None:
                raise exc
            result = record.result
            verified_evidence = result.pop(VERIFIED_EVIDENCE_KEY, None) if isinstance(result, dict) else None
            status = result.get('status', 'failed')
            if status not in ('downloaded', 'skipped', 'no-captions'):
                self.finish(attempt, 'failed', result)
                record.outcome = {'asset_id': key, 'status': 'failed', 'result': clean(result)}
            else:
                sources = self._collect_stage_sources(stage, verified_evidence=verified_evidence)
                if not sources and status != 'no-captions':
                    raise ArchiveIntegrityError('Successful provider returned no files')
                report = json.loads(dumps(result).replace(str(stage), str(self.root)))
                self.prepare(attempt, sources,
                             status='no-captions' if status == 'no-captions' else 'complete',
                             result=report, verified_evidence=verified_evidence)
                published = self.publish(attempt)
                record.outcome = {'asset_id': key, 'status': status, 'files': [p['path'] for p in published]}
        except _acquisition_errors() as err:
            if err is self._last_batch_flush_exc:
                self._last_batch_flush_exc = None
                raise
            if attempt in self._attempt_index:
                _, row = self.attempt(attempt)
                if row['status'] != 'prepared':
                    self.finish(attempt, 'failed', {'error': str(err)})
            record.outcome = {'asset_id': key, 'status': 'failed', 'error': redact_urls_for_error(str(err)),
                              'needs_action': _needs_action(err)}
        except BaseException:
            if self._batch_depth == 0 and attempt in self._attempt_index:
                _, row = self.attempt(attempt)
                if row['status'] == 'running' and self._dirty:
                    self.save()
            raise
        finally:
            row = self.attempt(attempt)[1] if attempt in self._attempt_index else None
            if row is None or row['status'] != 'prepared':
                if stage.parent.exists():
                    shutil.rmtree(stage.parent)
        assert record.outcome is not None
        return record.outcome

    @contextmanager
    def acquisition(self, key: str, snapshot: str) -> Iterator[Acquisition]:
        """Run one provider download as a prepare/publish transaction.

        Creates a fresh per-attempt staging directory and yields an
        :class:`Acquisition`. The caller writes provider files into
        ``acquisition.stage`` and stores the provider's result dict in
        ``acquisition.result``. On clean exit the staged files are collected
        (provider-embedded staging paths rewritten to course-relative
        finals), the exact publication intent is persisted with ``prepare()``,
        and ``publish()`` links the files into the course. A failed provider
        status, a provider error, or a file-less success finishes the attempt
        'failed'; an unexpected exception propagates after cleanup, leaving
        the running attempt to ``recover()``. A prepared attempt keeps its
        staging directory so ``recover()`` can settle it.
        """
        record = self.begin_acquisition(key, snapshot)
        exc: BaseException | None = None
        token = _active_stage.set(record.stage)
        try:
            yield record
        except BaseException as caught:
            exc = caught
        finally:
            _active_stage.reset(token)
        self.finalize_acquisition(record, exc=exc)

    def _stage_path(self, attempt: str) -> Path:
        return safe_archive_path(self.root, Path('_blackboard/staging') / attempt / self.root.name)

    def _remove_stage(self, attempt: str) -> None:
        stage_parent = self._stage_path(attempt).parent
        if stage_parent.exists():
            shutil.rmtree(stage_parent)

    def _collect_stage_sources(
        self,
        stage: Path,
        *,
        verified_evidence: dict[Path, tuple[FileStatKey, dict[str, Any]]] | None = None,
    ) -> list[tuple[Path, Path]]:
        """Gather provider output files, rewriting embedded staging paths.

        Provider metadata may embed temporary absolute staging paths; those
        are rewritten to final course-relative paths before registration.
        Partial downloads (``.part``/``.tmp``) and reading-list manifests are
        deliberately never published.
        """
        sources = []
        for path in sorted(stage.rglob('*')):
            if not path.is_file() or path.name.endswith(('.part', '.tmp')) or path.name == 'manifest.json':
                continue
            sources.append((path, path.relative_to(stage)))
            if path.suffix.lower() in ('.json', '.md', '.vtt', '.srt'):
                if path.stat().st_size > MAX_IN_MEMORY_TEXT_BYTES:
                    raise ArchiveIntegrityError(
                        f'Staged text/JSON file exceeds size limit ({MAX_IN_MEMORY_TEXT_BYTES} bytes): {path.name}'
                    )
                try:
                    body = path.read_text(encoding='utf-8')
                    if str(stage) not in body:
                        continue
                    body = body.replace(str(stage), str(self.root))
                    if path.suffix.lower() == '.json':
                        body = dumps(json.loads(body)) + '\n'
                    else:
                        body = clean(body)
                except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
                    raise ArchiveIntegrityError(f'Invalid staged text/JSON file: {path.name}') from exc
                path.write_text(body, encoding='utf-8')
                if verified_evidence is not None:
                    verified_evidence.pop(path.resolve(), None)
        return sources

    def recover(self):
        self.recover_cleanup()
        recovered = []
        for resource in list(self._data['resources'].values()):
            pending = resource.get('pending')
            if not pending:
                continue
            if pending['status'] == 'prepared':
                self.publish(pending['id'])
                recovered.append(pending['id'])
            else:
                self.finish(pending['id'], 'interrupted', {'error': 'Acquisition interrupted before preparation'})
            self._remove_stage(pending['id'])
        runs_changed = False
        for run in self._data['runs']:
            if run['status'] == 'running':
                run.update(status='interrupted', finished_at=datetime.now(timezone.utc).isoformat())
                runs_changed = True
        if runs_changed or self._dirty:
            self.save()
        self._cleanup_stale_staging()
        return recovered

    def _cleanup_stale_staging(self) -> None:
        staging_root = safe_archive_path(self.root, Path('_blackboard/staging'))
        if not staging_root.is_dir():
            return
        active_attempts = {
            resource['pending']['id']
            for resource in self._data['resources'].values()
            if resource.get('pending')
        }
        settled_attempts = {
            evidence['attempt_id']
            for resource in self._data['resources'].values()
            for evidence in resource.get('files', [])
            if evidence.get('attempt_id')
        }
        for resource in self._data['resources'].values():
            for slot in ('success', 'failure'):
                if resource.get(slot, {}).get('id'):
                    settled_attempts.add(resource[slot]['id'])
        for attempt_dir in list(staging_root.iterdir()):
            if not attempt_dir.is_dir() or attempt_dir.is_symlink():
                continue
            if attempt_dir.name in active_attempts:
                continue
            course_stage = attempt_dir / self.root.name
            if not course_stage.is_dir() or course_stage.is_symlink():
                continue
            if any(path.name != self.root.name for path in attempt_dir.iterdir()):
                continue
            has_content = any(path.is_file() or path.is_symlink()
                              for path in course_stage.rglob('*'))
            if attempt_dir.name in settled_attempts or not has_content:
                shutil.rmtree(attempt_dir)
        try:
            staging_root.rmdir()
        except OSError:
            pass

    def run(self, command, data, *, run_id=None, status='complete'):
        key = run_id or uuid.uuid4().hex
        previous = next((r for r in self._data['runs'] if r['id'] == key), {})
        run = {'id': key, 'command': command, 'started_at': previous.get('started_at', datetime.now(timezone.utc).isoformat()),
               'finished_at': None if status == 'running' else datetime.now(timezone.utc).isoformat(), 'status': status}
        if data.get('snapshot'):
            run['snapshot'] = data['snapshot']
        if 'changes' in data:
            run['changes'] = clean(data['changes'])
        if 'results' in data:
            from collections import Counter
            run['counts'] = dict(Counter(r['status'] for r in data['results']))
        self._data['runs'] = [r for r in self._data['runs'] if r['id'] != key][-19:] + [run]
        self.save()
        return key

    def attempts(self):
        rows = []
        for key, resource in self._data['resources'].items():
            for slot in ('pending', 'success', 'failure'):
                if slot in resource:
                    rows.append({'asset_id': key, **{k:v for k,v in resource[slot].items()
                                                     if k in ('id', 'snapshot', 'status', 'started_at', 'finished_at', 'error')}})
        return sorted(rows, key=lambda r: r['started_at'], reverse=True)

    def files(self, key: str | None = None, *, offset: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        rows, _ = self.files_page(key, offset=offset, limit=limit)
        return rows

    def files_page(
        self, key: str | None = None, *, offset: int = 0, limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        resources = self._data['resources']
        if key:
            resource = resources.get(key)
            if resource is None:
                return [], 0
            entries = [(key, evidence) for evidence in resource['files']]
        else:
            entries = [
                (identity, evidence)
                for identity, resource in resources.items()
                for evidence in resource['files']
            ]
        entries.sort(key=lambda entry: (entry[1]['path'], entry[0]))
        end = None if limit is None else offset + limit
        out = []
        verified_dirs: set[str] = set()
        for identity, evidence in entries[offset:end]:
            resource = resources[identity]
            path = safe_archive_path(self.root, evidence['path'], root_resolved=True, verified_dirs=verified_dirs)
            present = path.is_file()
            out.append({**evidence, 'asset_id': identity, 'kind': resource['kind'], 'url': resource['url'],
                        'metadata': resource.get('revision', {}), 'present': present,
                        'status': 'available' if present else 'missing', 'absolute_path': str(path)})
        return out, len(entries)
