"""Encrypted, exclusive transfer through the Studio console API."""

from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from camoufox.studio import profile_backup
from camoufox.studio.store import ProfileStore
from camoufox.studio.team.service import create_app

ORIGIN = 'https://team.test'
PREFIX = '/team/v1'
KEY = bytes(range(16))


def workspace(parent):
    store = ProfileStore(parent / 'workspace')
    setup = store.begin_team_setup()
    admin = store.initialize_team(setup, 'root', 'Admin', 'local-test-password')
    store.create_member(admin['id'], 'reader', 'Reader', 'viewer', 'local-viewer-password')
    key = parent / 'backup.key'
    key.write_bytes(KEY)
    key.chmod(0o600)
    return store, key


def client_for(store, key=None):
    app = create_app(store.root, origin=ORIGIN, staging_root=store.root.parent / 'staging',
                     profile_backup_key=key)
    return TestClient(app, base_url=ORIGIN)


def login(client, name='root', password='local-test-password'):
    result = client.post(PREFIX + '/login', headers={'Origin': ORIGIN},
                         json={'name': name, 'password': password})
    assert result.status_code == 200, result.text
    return {'Origin': ORIGIN, 'X-CSRF-Token': result.json()['csrf']}


@pytest.fixture
def transfer(tmp_path, monkeypatch):
    source, key = workspace(tmp_path / 'source')
    target, target_key = workspace(tmp_path / 'target')
    monkeypatch.setattr(profile_backup, '_runtime', lambda store, profile: {'runtime': 'same'})
    proxy = source.save_proxy({'name': 'Source route', 'server': 'http://192.0.2.1:8080'})
    target_proxy = target.save_proxy({'name': 'Target route', 'server': 'http://192.0.2.2:8080'})
    profile = source.save_profile({'name': 'Portable environment', 'proxy_id': proxy['id']})
    identity = {'browser_version': 'test', 'config': {'navigator.userAgent': 'test'},
                'options': {'firefox_user_prefs': {}}}
    source.set_identity(profile['id'], identity)
    other = target.save_profile({'name': 'Existing environment'})
    directory = source.profile_dir(profile['id'])
    directory.mkdir(parents=True)
    (directory / 'cookies.sqlite').write_bytes(b'synthetic website data')
    (directory / 'parent.lock').write_text('transient')
    return source, key, target, target_key, profile, target_proxy, identity, other


def export(client, headers, profile, workspace_id):
    return client.post(PREFIX + f"/profiles/{profile['id']}/backup", headers=headers,
                       json={'revision': profile['revision'], 'target_workspace_id': workspace_id})


def upload(client, headers, content, proxy=''):
    return client.post(PREFIX + '/profile-backups/import', content=content,
                       headers={**headers, 'Content-Type': 'application/octet-stream', 'X-Profile-Proxy': proxy})


def test_transfer_preserves_data_and_uses_only_destination_proxy(tmp_path, transfer):
    source, key, target, target_key, profile, proxy, identity, other = transfer
    with client_for(source, key) as origin, client_for(target, target_key) as destination:
        source_headers, target_headers = login(origin), login(destination)
        existing = target.get_profile(other['id'])
        assert origin.get(PREFIX + '/me').json()['capabilities']['profile_backups']
        profile_id = profile['id']
        denied = export(origin, {'Origin': ORIGIN}, profile, target.workspace_id())
        assert denied.status_code == 403
        wrong_target = export(origin, source_headers, profile, source.workspace_id())
        assert wrong_target.json()['error'] == 'profile_transfer_destination'
        backup = export(origin, source_headers, profile, target.workspace_id())
        assert backup.status_code == 200, backup.text
        assert backup.content.startswith(profile_backup.MAGIC)

        archive = tmp_path / 'test.cfxprofile'
        archive.write_bytes(backup.content)
        inspect = tmp_path / 'inspect'
        inspect.mkdir()
        record, data = profile_backup._unpack(archive, inspect, KEY)
        assert record['proxy_required'] and record['profile']['proxy_id'] is None
        assert '192.0.2.' not in str(record) and profile['proxy_id'] not in str(record)
        assert not (data / 'parent.lock').exists()

        assert upload(destination, target_headers, backup.content).json()['error'] == 'profile_transfer_proxy_required'
        invalid = upload(destination, target_headers, backup.content[:-1], proxy['id'])
        assert invalid.status_code == 400
        copied = upload(destination, target_headers, backup.content, proxy['id'])
        assert copied.status_code == 201, copied.text
        assert copied.json()['profile_id'] == profile_id
        assert upload(destination, target_headers, backup.content, proxy['id']).status_code == 201
        imported = target.get_profile(profile_id)
        assert imported['proxy_id'] == proxy['id'] and imported['identity'] == identity
        assert (target.profile_dir(profile_id) / 'cookies.sqlite').read_bytes() == b'synthetic website data'
        assert target.get_profile(other['id']) == existing

        archived = source.get_profile(profile_id)
        detail = origin.get(PREFIX + f'/profiles/{profile_id}').json()
        assert archived['archived'] and detail['retired'] and not detail['checked_out']
        restore = origin.post(PREFIX + f'/profiles/{profile_id}', headers=source_headers,
                              json={'data': {'archived': False}, 'revision': archived['revision']})
        assert restore.json()['error'] == 'profile_retired'
        repeated = export(origin, source_headers, archived, target.workspace_id())
        assert repeated.status_code == 200
        assert upload(destination, target_headers, repeated.content, proxy['id']).status_code == 201
        removed = origin.post(PREFIX + f'/profiles/{profile_id}/delete', headers=source_headers,
                              json={'request_id': str(uuid4()), 'revision': archived['revision'], 'remove_data': True})
        assert removed.status_code == 202
        origin.portal.call(lambda: origin.app.state.team.jobs[removed.json()['id']]['task'])
        assert origin.get(PREFIX + f'/profiles/{profile_id}').status_code == 404
        assert not source.profile_dir(profile_id).exists()
        assert not source.profile_exported(profile_id)
        assert target.get_profile(profile_id) == imported

        target.delete_profile(profile_id, remove_data=True)
        replay = upload(destination, target_headers, backup.content, proxy['id'])
        assert replay.json()['error'] == 'profile_transfer_conflict'


def test_backup_cannot_be_imported_into_a_different_workspace(tmp_path, transfer):
    source, key, target, _, profile, _, _, _ = transfer
    other, other_key = workspace(tmp_path / 'different-target')
    with client_for(source, key) as origin, client_for(other, other_key) as destination:
        exported = export(origin, login(origin), profile, target.workspace_id())
        assert exported.status_code == 200
        rejected = upload(destination, login(destination), exported.content)
        assert rejected.status_code == 409
        assert rejected.json()['error'] == 'profile_transfer_destination'
        assert not other.list_profiles()


def test_active_checkout_blocks_export_and_viewers_cannot_export(transfer):
    source, key, target, _, profile, _, _, _ = transfer
    checkout_id = str(uuid4())
    with client_for(source, key) as client:
        viewer = login(client, 'reader', 'local-viewer-password')
        assert export(client, viewer, profile, target.workspace_id()).status_code == 403
        admin = login(client)
        with source._write() as (connection, _):
            connection.execute('INSERT INTO team_checkouts VALUES (?, ?, ?, ?, ?, ?, ?)',
                               (checkout_id, profile['id'], checkout_id, checkout_id, 'checked_out', 'token', '{}'))
        rejected = export(client, admin, profile, target.workspace_id())
        assert rejected.json()['error'] == 'profile_checked_out'
        assert not source.get_profile(profile['id'])['archived']


def test_import_recovers_if_directory_moves_before_database_commit(tmp_path, transfer, monkeypatch):
    source, _, target, _, profile, proxy, _, _ = transfer
    with monkeypatch.context() as patch:
        outgoing = tmp_path / 'export'
        outgoing.mkdir()
        archive = profile_backup.export_profile(
            source, profile['id'], profile['revision'], target.workspace_id(), outgoing, KEY, lambda: None)
        first = tmp_path / 'first'
        first.mkdir()

        def interrupted(*args, **kwargs):
            raise OSError('commit interrupted')

        patch.setattr(target, '_event', interrupted)
        with pytest.raises(OSError, match='commit interrupted'):
            profile_backup.import_profile(target, archive, first, KEY, proxy['id'], lambda: None)
    with pytest.raises(KeyError):
        target.get_profile(profile['id'])
    assert target.profile_dir(profile['id']).is_dir()
    retry = tmp_path / 'retry'
    retry.mkdir()
    assert profile_backup.import_profile(target, archive, retry, KEY, proxy['id'], lambda: None) == {
        'profile_id': profile['id'],
    }
