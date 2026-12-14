"""Encrypted, destination-bound backup of one stopped browser environment."""

import hashlib
import json
import os
import zipfile

from . import backup, manifest
from .checkouts import COMMIT, write_entry
from .distribution import default_addon_paths, profile_addon_paths
from .fingerprint_options import validate_environment
from .kernels import resolve_kernel
from .store import (
    PROFILE_EXPORT, PROFILE_FIELDS, StoreError, ValidationError, _identity_digest, _json, _now,
    validate_id, validate_profile,
)

MAX_ARCHIVE = 1024**3
MAGIC = b'TigerBrowser-Studio-Environment\x00\x01'
FORMAT = 'studio-environment-1'
IMPORT = 'profile_bundle_in:'


def _runtime(store, profile):
    try:
        executable, kernel = resolve_kernel(profile)
        paths = (profile_addon_paths(store, profile['identity']) if profile['identity']
                 else default_addon_paths())
        runtime = manifest.capture(store, create_host=True, executable_path=str(executable),
                                   addon_paths=paths, portable_browser=True)
    except (OSError, ValueError, StoreError):
        raise ValidationError('profile_transfer_runtime') from None
    return {
        'kernel': kernel, 'system': runtime['host']['system'], 'architecture': runtime['host']['machine'],
        **{field: runtime[field] for field in ('browser', 'addons', 'model', 'packages')},
    }


def _workspace(connection):
    if backup._metadata(connection, 'execution_barrier'):
        raise ValidationError('workspace_quarantined')
    return backup._metadata(connection, 'workspace_id')


def _idle(connection, profile_id):
    if connection.execute("SELECT 1 FROM team_runs WHERE profile_id = ? AND state != 'stopped'",
                          (profile_id,)).fetchone():
        raise ValidationError('profile_busy')
    if connection.execute(
            "SELECT 1 FROM team_checkouts WHERE profile_id = ? AND state IN ('checked_out','returning')",
            (profile_id,)).fetchone() or connection.execute(
                "SELECT 1 FROM workspace_metadata WHERE key LIKE ? AND json_extract(value, '$.profile_id') = ?",
                (COMMIT + '%', profile_id)).fetchone():
        raise ValidationError('profile_checked_out')


def export_profile(store, profile_id, revision, target_id, directory, key, authorize):
    """Publish the encrypted package only after its stopped source is durably retired."""
    target_id = validate_id(target_id)
    with store._connect() as connection:
        source_id = _workspace(connection)
        if source_id == target_id:
            raise ValidationError('profile_transfer_destination')
        profile = store._checked_profile(connection, profile_id, revision)
        existing = backup._metadata(connection, PROFILE_EXPORT + profile_id)
        if existing and existing != target_id:
            raise ValidationError('profile_transfer_destination')
        _idle(connection, profile_id)

    profile_dir = store.profile_dir(profile_id)
    files = (backup.profile_files(profile_dir, max_bytes=MAX_ARCHIVE)
             if os.path.lexists(profile_dir) else {})
    values = {field: profile[field] for field in PROFILE_FIELDS}
    values.update(archived=False, proxy_id=None)
    record = {
        'format': FORMAT, 'source_id': source_id, 'target_id': target_id, 'profile_id': profile_id,
        'profile': values, 'identity': profile['identity'], 'runtime': _runtime(store, profile),
        'proxy_required': profile['proxy_id'] is not None, 'files': files,
    }
    contents = _json(record, sort_keys=True).encode()
    if len(contents) > backup.MANIFEST_BYTES:
        raise ValidationError('size_limit')
    plain, encrypted = directory / 'profile.zip', directory / 'profile.cfxprofile'
    try:
        with zipfile.ZipFile(plain, 'x', compression=zipfile.ZIP_STORED) as archive:
            archive.writestr('manifest.json', contents)
            for name in sorted(files):
                archive.write(profile_dir / name, 'data/' + name)
        backup._encrypt(plain, encrypted, key, magic=MAGIC)
        if encrypted.stat().st_size > MAX_ARCHIVE:
            raise ValidationError('size_limit')
    finally:
        plain.unlink(missing_ok=True)
    # Verify what was actually written before fencing the original.
    checked, _ = _unpack(encrypted, directory, key)
    if checked != record:
        raise ValidationError('invalid_profile_archive')
    if os.path.lexists(profile_dir) and backup.profile_files(profile_dir, max_bytes=MAX_ARCHIVE) != files:
        raise ValidationError('profile_transfer_conflict')
    authorize()
    with store._write() as (connection, _):
        _workspace(connection)
        _idle(connection, profile_id)
        if (store._checked_profile(connection, profile_id, revision) != profile
                or backup._metadata(connection, PROFILE_EXPORT + profile_id) != existing):
            raise ValidationError('revision_conflict')
        if existing is None:
            if not profile['archived']:
                store._save_profile(connection, {'archived': True}, profile_id)
            connection.execute('INSERT INTO workspace_metadata VALUES (?, ?)',
                               (PROFILE_EXPORT + profile_id, target_id))
    return encrypted


def _unpack(encrypted, directory, key):
    plain = backup._decrypt(encrypted, key, directory, MAX_ARCHIVE, magic=MAGIC)
    data = directory / 'data'
    data.mkdir(mode=0o700)
    try:
        with zipfile.ZipFile(plain) as archive:
            entries = archive.infolist()
            if (len(entries) > backup.MAX_FILES or any(
                    item.compress_type != zipfile.ZIP_STORED or item.flag_bits & 1 for item in entries)):
                raise ValidationError('invalid_profile_archive')
            info = archive.getinfo('manifest.json')
            if info.file_size > backup.MANIFEST_BYTES:
                raise ValidationError('invalid_profile_archive')
            record = json.loads(archive.read(info))
            files = record['files']
            if (record['format'] != FORMAT or not isinstance(files, dict)
                    or len(entries) != len(files) + 1):
                raise ValidationError('invalid_profile_archive')
            folded = set()
            for entry in entries:
                if entry.filename == 'manifest.json':
                    continue
                prefix, _, name = entry.filename.partition('/')
                name = backup.checked_name(name)
                key_name = name.casefold()
                if (prefix != 'data' or key_name in folded or name not in files or
                        name in backup.LOCK_NAMES or entry.file_size != files[name]['size']):
                    raise ValidationError('invalid_profile_archive')
                folded.add(key_name)
                if write_entry(archive, entry, data / name) != files[name]:
                    raise ValidationError('invalid_profile_archive')
            if len(folded) != len(files):
                raise ValidationError('invalid_profile_archive')
            return record, data
    except (zipfile.BadZipFile, KeyError, TypeError, ValueError, RecursionError) as error:
        if isinstance(error, ValidationError):
            raise
        raise ValidationError('invalid_profile_archive') from None
    finally:
        plain.unlink(missing_ok=True)


def import_profile(store, encrypted, directory, key, proxy_id, authorize):
    record, data = _unpack(encrypted, directory, key)
    try:
        profile_id = validate_id(record['profile_id'])
        source_id = validate_id(record['source_id'])
        target_id = validate_id(record['target_id'])
        values = validate_profile(record['profile'])
        identity = record['identity']
        identity_digest = _identity_digest(identity) if identity is not None else None
        if values['proxy_id'] is not None or values['archived'] or type(record['proxy_required']) is not bool:
            raise ValidationError('invalid_profile_archive')
    except (KeyError, TypeError, AttributeError):
        raise ValidationError('invalid_profile_archive') from None
    if target_id != store.workspace_id() or source_id == target_id:
        raise ValidationError('profile_transfer_destination')
    if record['proxy_required'] and proxy_id is None:
        raise ValidationError('profile_transfer_proxy_required')
    if proxy_id is not None:
        validate_id(proxy_id)
    try:
        validate_environment(values['fingerprint'], values['os'], proxy_id is not None)
    except ValueError:
        raise ValidationError('profile_transfer_runtime') from None
    if _runtime(store, {**values, 'identity': identity}) != record['runtime']:
        raise ValidationError('profile_transfer_runtime')
    digest = hashlib.sha256(_json(record, sort_keys=True).encode()).hexdigest()
    marker = IMPORT + profile_id
    pending, complete = 'pending:' + digest, 'complete:' + digest
    destination = store.profile_dir(profile_id)
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    backup._directory(destination.parent)

    # Commit the package binding before moving files so an interrupted rename can be retried safely.
    authorize()
    with store._write() as (connection, _):
        _workspace(connection)
        current = backup._metadata(connection, marker)
        if current == complete and connection.execute(
                'SELECT 1 FROM profiles WHERE id = ?', (profile_id,)).fetchone():
            return {'profile_id': profile_id}
        if current not in (None, pending) or (current is None and os.path.lexists(destination)):
            raise ValidationError('profile_transfer_conflict')
        _check_destination(store, connection, profile_id, proxy_id, identity_digest)
        connection.execute('INSERT OR IGNORE INTO workspace_metadata VALUES (?, ?)', (marker, pending))

    already_moved = os.path.lexists(destination)
    if already_moved and backup.profile_files(destination, max_bytes=MAX_ARCHIVE) != record['files']:
        raise ValidationError('profile_transfer_conflict')
    authorize()
    with store._write() as (connection, _):
        _workspace(connection)
        if backup._metadata(connection, marker) != pending:
            raise ValidationError('profile_transfer_conflict')
        _check_destination(store, connection, profile_id, proxy_id, identity_digest)
        if not already_moved:
            data.rename(destination)
        now = _now()
        values.update(id=profile_id, proxy_id=proxy_id, identity=identity, revision=1, data_revision=0,
                      created_at=now, updated_at=now, last_launch_at=None)
        if identity_digest:
            store._remember_identity(connection, identity_digest)
        connection.execute('INSERT INTO profiles (id, proxy_id, archived, data) VALUES (?, ?, 0, ?)',
                           (profile_id, proxy_id, _json(values)))
        connection.execute('UPDATE workspace_metadata SET value = ? WHERE key = ?', (complete, marker))
        store._event(connection, 'profile.imported', profile_id)
    return {'profile_id': profile_id}


def _check_destination(store, connection, profile_id, proxy_id, identity_digest):
    if (connection.execute('SELECT 1 FROM profiles WHERE id = ?', (profile_id,)).fetchone()
            or identity_digest and connection.execute('SELECT 1 FROM identity_history WHERE digest = ?',
                                                      (identity_digest,)).fetchone()):
        raise ValidationError('profile_transfer_conflict')
    if proxy_id is not None:
        try:
            store._get(connection, 'proxies', proxy_id)
        except KeyError:
            raise ValidationError('profile_transfer_proxy_required') from None
