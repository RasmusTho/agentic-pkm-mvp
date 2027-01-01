from __future__ import annotations

from io import StringIO
import json
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from app.ops.bws_secret_admin import (
    BwsAdminConfig, BwsSecretAdmin, PrecommitRejection, SecretAdminError, SecretCopy,
)
from app.ops.host_secret_controller import HostSecretAdmissionError, HostSecretController, TerminalEvidence
from app.ops.secret_admin import SecretAdmin, SecretHistory, main

CANARY = 'canary-issued-provider-value-123456789'
PRIOR = 'prior-issued-provider-value-987654321'
IDENTITY = 'shared/openai.api-key'


class FakeProvider:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], SecretCopy] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.fail: dict[tuple[str, str], BaseException] = {}
        self.on_put = lambda: None

    def seed(self, identity=IDENTITY, value=PRIOR, projects=('non-prod', 'prod')):
        for project in projects:
            self.values[project, identity] = SecretCopy(str(uuid4()), value, 'owner text')

    def read(self, project, identity):
        self.calls.append(('read', project, identity))
        if error := self.fail.get(('read', project)):
            raise error
        return self.values.get((project, identity))

    def put(self, project, identity, previous, value, note):
        self.calls.append(('put', project, identity))
        self.on_put()
        if error := self.fail.get(('put', project)):
            raise error
        result = SecretCopy(previous.item_id if previous else str(uuid4()), value, note)
        self.values[project, identity] = result
        return result

    def delete(self, project, identity, current):
        self.calls.append(('delete', project, identity))
        if error := self.fail.get(('delete', project)):
            raise error
        del self.values[project, identity]


@pytest.fixture
def setup(tmp_path):
    provider = FakeProvider()
    controller = HostSecretController(tmp_path / 'controller')
    return SecretAdmin(provider, controller=controller), provider, controller


def history(controller):
    return [json.loads(line) for line in (controller.directory / 'secret-history.jsonl').read_text().splitlines()]


def test_check_scopes_required_set_to_selected_consumers(setup, capsys):
    admin, provider, _ = setup
    provider.seed()
    assert main(['check', 'dev', '--consumer', 'builderops-model-inquiry'], admin=admin) == 0
    assert {identity for _, _, identity in provider.calls} == {IDENTITY}
    assert PRIOR not in capsys.readouterr().out


@pytest.mark.parametrize(
    'secret',
    ['youtube.oauth-client-id', 'youtube.oauth-client-secret', 'youtube.token-store-key'],
)
def test_youtube_secret_writer_uses_shared_client_and_local_store(setup, secret):
    admin, provider, _ = setup
    for channel in ('dev', 'test', 'prod'):
        if secret == 'youtube.token-store-key':
            project = 'prod' if channel == 'prod' else 'non-prod'
            assert admin._identity(channel, secret) == (channel + '/' + secret, (project,))
        else:
            assert admin._identity(channel, secret) == ('shared/' + secret, ('non-prod', 'prod'))
    assert provider.calls == []


def test_inactive_optional_provider_credentials_do_not_block_check(setup):
    admin, provider, _ = setup
    provider.seed('shared/heimdal.raw-store-key', 'a' * 64)
    statuses = admin.check('dev', ['heimdal-api-ingress'])
    assert statuses == [{'secret': 'github.token', 'status': 'skipped'},
                        {'secret': 'heimdal.raw-store-key', 'status': 'ok'}]
    assert not any('openai' in identity for _, _, identity in provider.calls)


def test_youtube_partial_group_is_missing_before_deploy_admission(setup):
    admin, provider, _ = setup
    provider.seed('shared/youtube.oauth-client-id', '1234567890.apps.googleusercontent.com', ('non-prod', 'prod'))

    statuses = admin.check('dev', ['youtube-runtime-api'])

    assert statuses == [
        {'secret': 'youtube.oauth-client-id', 'status': 'ok'},
        {'secret': 'youtube.oauth-client-secret', 'status': 'missing'},
        {'secret': 'youtube.token-store-key', 'status': 'missing'},
    ]


def test_youtube_auth_cli_check_refuses_bws_store(setup):
    admin, provider, _ = setup
    provider.seed('shared/youtube.oauth-client-id', 'client', ('non-prod', 'prod'))
    provider.seed('shared/youtube.oauth-client-secret', 'secret', ('non-prod', 'prod'))
    provider.seed('dev/youtube.token-store-key', '0' * 64, ('non-prod',))

    with pytest.raises(SecretAdminError):
        admin.check('dev', ['youtube-auth-cli'])
    assert provider.calls == []


def test_malformed_optional_provider_credential_blocks_check(setup):
    admin, provider, _ = setup
    provider.seed('shared/heimdal.raw-store-key', 'a' * 64)
    provider.seed('shared/github.token', 'bad')
    assert admin.check('dev', ['heimdal-api-ingress'])[0]['status'] == 'invalid'


def test_absent_api_raw_key_skips_only_when_no_required_consumer_is_selected(setup):
    admin, provider, _ = setup
    api_status = admin.check('dev', ['heimdal-api-ingress'])
    assert api_status == [
        {'secret': 'github.token', 'status': 'skipped'},
        {'secret': 'heimdal.raw-store-key', 'status': 'skipped'},
    ]
    capture_status = admin.check('dev', ['heimdal-api-ingress', 'heimdal-capture-watch'])
    raw_status = next(row for row in capture_status if row['secret'] == 'heimdal.raw-store-key')
    assert raw_status == {'secret': 'heimdal.raw-store-key', 'status': 'missing'}
    assert not any(action == 'put' for action, *_ in provider.calls)


def test_external_identity_imports_from_stdin_without_value_disclosure(setup, capsys):
    admin, provider, _ = setup
    assert main(['import', 'dev', 'openai.api-key', '--stdin'], admin=admin, stdin=StringIO(CANARY)) == 0
    assert all(copy.value == CANARY for copy in provider.values.values())
    output = capsys.readouterr()
    assert json.loads(output.out) == {'status': 'imported'}
    assert CANARY not in output.out + output.err
    assert main(['import', 'dev', 'openai.api-key', CANARY], admin=admin) == 1
    assert CANARY not in str(capsys.readouterr())


@pytest.mark.parametrize('secret', ['openai.api-key', 'anthropic.api-key', 'github.token',
    'discord.webhook', 'heimdal.raw-store-key', 'heimdal.archive-pass', 'postgres.password'])
def test_generation_and_rotation_reject_external_and_protected_identities(setup, secret):
    admin, provider, _ = setup
    for channel in ('dev', 'test', 'prod'):
        for method in (admin.generate, admin.rotate):
            with pytest.raises(SecretAdminError):
                method(channel, secret)
    assert provider.calls == []


def test_initialized_postgres_password_cannot_be_rotated(setup):
    admin, provider, _ = setup
    provider.seed('dev/postgres.password', 'existing password', ('non-prod',))
    with pytest.raises(SecretAdminError):
        admin.rotate('dev', 'postgres.password')
    admin.import_stdin('dev', 'postgres.password', StringIO('existing password'))
    assert provider.values['non-prod', 'dev/postgres.password'].value == 'existing password'


def test_rotation_archives_prior_value_before_update(setup):
    admin, provider, controller = setup
    provider.seed()
    def check_history():
        records = history(controller)
        assert len([r for r in records if r['event'] == 'snapshot' and r['value'] == PRIOR]) == 2
        assert any(r['event'] == 'prepared' for r in records)
    provider.on_put = check_history
    admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    assert (controller.directory / 'secret-history.jsonl').stat().st_mode & 0o777 == 0o600
    assert CANARY not in (controller.directory / 'operations.jsonl').read_text()


def test_rotation_history_failure_does_not_change_active_value(setup, monkeypatch):
    admin, provider, _ = setup
    provider.seed()
    monkeypatch.setattr(SecretHistory, 'append', lambda *a, **k: (_ for _ in ()).throw(OSError(CANARY)))
    with pytest.raises(SecretAdminError) as error:
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    assert CANARY not in str(error.value)
    assert all(c.value == PRIOR for c in provider.values.values())
    assert not any(c[0] == 'put' for c in provider.calls)


def test_admin_shared_check_detects_missing_and_divergent_copies(setup):
    admin, provider, _ = setup
    provider.seed(projects=('non-prod',))
    assert admin.check('dev', ['builderops-model-inquiry'])[0]['status'] == 'missing'
    provider.seed(value=CANARY, projects=('prod',))
    assert admin.check('dev', ['builderops-model-inquiry'])[0]['status'] == 'divergent'


def test_shared_import_updates_both_project_copies_without_output(setup, capsys):
    admin, provider, _ = setup
    provider.seed()
    assert main(['import', 'prod', 'openai.api-key', '--stdin'], admin=admin, stdin=StringIO(CANARY)) == 0
    assert {c.value for c in provider.values.values()} == {CANARY}
    assert all(c.note.startswith('owner text\n[yggdrasil-secret-operation:') for c in provider.values.values())
    assert CANARY not in str(capsys.readouterr())


def test_typesafe_import_writes_both_projects_and_rejects_other_channels(setup, capsys):
    admin, provider, controller = setup
    assert main(['import', 'dev', 'typesafe.api-key', '--stdin'], admin=admin,
                stdin=StringIO(CANARY)) == 0
    copies = {('non-prod', 'shared/typesafe.api-key'), ('prod', 'shared/typesafe.api-key')}
    assert set(provider.values) == copies
    assert {copy.value for copy in provider.values.values()} == {CANARY}
    records = history(controller)
    assert {(record.get('project'), record.get('identity')) for record in records
            if record['event'] == 'snapshot'} == copies
    assert CANARY not in str(capsys.readouterr())
    provider.calls.clear()
    assert main(['import', 'test', 'typesafe.api-key', '--stdin'], admin=admin,
                stdin=StringIO(CANARY)) == 1
    assert provider.calls == []


def test_marr_import_records_genesis_before_one_send_and_blocks_ambiguous_recovery(setup):
    admin, provider, controller = setup
    observed: list[dict[str, object]] = []

    def fail_after_history():
        observed.extend(history(controller))
        raise RuntimeError(CANARY)

    provider.on_put = fail_after_history
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'typesafe.api-key', StringIO(CANARY))
    assert [(record['event'], record.get('project')) for record in observed[:4]] == [
        ('snapshot', 'non-prod'),
        ('snapshot', 'prod'),
        ('prepared', None),
        ('sent', 'non-prod'),
    ]
    for snapshot in observed[:2]:
        assert snapshot['previous_state'] == 'absent' and 'value' not in snapshot
    assert provider.calls == [
        ('read', 'non-prod', 'shared/typesafe.api-key'),
        ('read', 'prod', 'shared/typesafe.api-key'),
        ('put', 'non-prod', 'shared/typesafe.api-key'),
    ]

    calls = list(provider.calls)
    provider.on_put = lambda: None
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'typesafe.api-key', StringIO(PRIOR))
    with pytest.raises(HostSecretAdmissionError):
        with controller.admit('check', 'dev'):
            pytest.fail('ambiguous MARR write must keep the controller locked')
    assert provider.calls == calls
    assert not any(
        record['event'] in {'committed', 'rejected', 'terminal'}
        for record in history(controller)
    )


def test_typesafe_admin_check_reads_both_copies_for_the_exact_consumer_grant(setup):
    admin, provider, _ = setup
    provider.seed('shared/typesafe.api-key', CANARY)
    assert admin.check('dev', ['marr-server-dev']) == [
        {'secret': 'typesafe.api-key', 'status': 'ok'}
    ]
    assert provider.calls == [
        ('read', 'non-prod', 'shared/typesafe.api-key'), ('read', 'prod', 'shared/typesafe.api-key')]
    with pytest.raises(SecretAdminError):
        admin.check('test', ['marr-server-dev'])
    provider.calls.clear()
    admin.check('dev', ['builderops-ckm-semantic'])
    assert set(provider.calls) == {
        ('read', 'non-prod', 'shared/openai.api-key'),
        ('read', 'prod', 'shared/openai.api-key'),
    }


def test_target_scoped_check_reads_only_selected_shared_copy(setup):
    _, provider, controller = setup
    provider.seed(projects=('non-prod',))
    provider.seed(value='prod-copy-is-not-selected', projects=('prod',))
    target_admin = SecretAdmin(provider, controller=controller, target_project_scope='non-prod')
    with controller.admit('deploy', 'dev') as operation:
        statuses = target_admin.check_selected(
            operation, 'dev', ['builderops-model-inquiry']
        )
        operation.finish(TerminalEvidence(
            operation.operation_id, 'deploy', 'dev', 'committed', 'remote-terminal'
        ))
    assert statuses == [{'secret': 'openai.api-key', 'status': 'ok'}]
    assert provider.calls == [('read', 'non-prod', IDENTITY)]


def test_generic_shared_check_still_reads_both_copies(setup):
    admin, provider, _ = setup
    provider.seed(projects=('non-prod',))
    provider.seed(value='prod-copy-is-not-selected', projects=('prod',))
    assert admin.check('dev', ['builderops-model-inquiry']) == [
        {'secret': 'openai.api-key', 'status': 'divergent'}
    ]
    assert provider.calls == [
        ('read', 'non-prod', IDENTITY),
        ('read', 'prod', IDENTITY),
    ]


def test_typesafe_import_rejects_non_dev_scope_before_provider_access(setup):
    admin, provider, _ = setup
    with pytest.raises(SecretAdminError):
        admin.import_stdin('test', 'typesafe.api-key', StringIO(CANARY))
    assert provider.calls == []
    assert provider.values == {}


def test_admin_project_inventory_has_only_existing_channel_projects():
    org, nonprod, prod = [str(uuid4()) for _ in range(3)]
    current = BwsSecretAdmin(BwsAdminConfig(org, nonprod, prod), token_reader=lambda: CANARY)
    assert current.config.projects() == {'non-prod': nonprod, 'prod': prod}
    with pytest.raises(SecretAdminError):
        current._scope('marr-dev', 'shared/typesafe.api-key')
    assert current._scope('non-prod', 'shared/typesafe.api-key') == nonprod
    assert current._scope('prod', 'shared/typesafe.api-key') == prod
    for project, identity in (
        ('non-prod', 'dev/typesafe.api-key'),
        ('prod', 'prod/heimdal.archive-pass'),
        ('marr-dev', 'shared/openai.api-key'),
    ):
        with pytest.raises(SecretAdminError):
            current._scope(project, identity)


def test_bws_session_uses_project_get_for_configured_targets():
    org, nonprod, prod = [str(uuid4()) for _ in range(3)]

    def client_for(projects):
        project_ids = dict(projects)
        calls = []
        auth = NS(login_access_token=lambda *_: NS(
            success=True, data=NS(authenticated=True)
        ))
        def get(project_id):
            calls.append(('get', project_id))
            name = next((name for name, candidate in projects if candidate == project_id), None)
            return NS(success=True, data=NS(
                name=name, id=project_id, organization_id=org,
            ))
        project_api = NS(get=get, list=lambda *_: pytest.fail('organization project list used'))
        client = NS(auth=lambda: auth, projects=lambda: project_api)
        client.calls = calls
        client.project_ids = project_ids
        return client

    two_projects = client_for([('non-prod', nonprod), ('prod', prod)])
    admin = BwsSecretAdmin(BwsAdminConfig(org, nonprod, prod),
                           client_factory=lambda: two_projects, token_reader=lambda: CANARY)
    assert admin._session() is two_projects
    assert two_projects.calls == [('get', nonprod), ('get', prod)]

    target = BwsAdminConfig.for_non_prod_target(org, nonprod)
    target_client = client_for([('non-prod', nonprod), ('prod', prod)])
    target_admin = BwsSecretAdmin(
        target, client_factory=lambda: target_client, token_reader=lambda: CANARY,
    )
    assert target_admin._session() is target_client
    assert target_client.calls == [('get', nonprod)]
    assert target.projects() == {'non-prod': nonprod}


@pytest.mark.parametrize('mismatch', ('id', 'name', 'organization'))
def test_bws_project_get_mismatch_refuses_before_secret_lookup(mismatch):
    org, nonprod = str(uuid4()), str(uuid4())
    auth = NS(login_access_token=lambda *_: NS(success=True, data=NS(authenticated=True)))
    response = {
        'id': str(uuid4()) if mismatch == 'id' else nonprod,
        'name': 'unexpected' if mismatch == 'name' else 'non-prod',
        'organization_id': str(uuid4()) if mismatch == 'organization' else org,
    }
    project_api = NS(get=lambda _project_id: NS(
        success=True, data=NS(**response),
    ), list=lambda *_: pytest.fail('organization project list used'))
    secrets_api = NS(list=lambda *_: pytest.fail('secrets queried before project validation'))
    client = NS(auth=lambda: auth, projects=lambda: project_api,
                secrets=lambda: secrets_api)
    admin = BwsSecretAdmin(
        BwsAdminConfig.for_non_prod_target(org, nonprod),
        client_factory=lambda: client, token_reader=lambda: CANARY,
    )
    with pytest.raises(SecretAdminError):
        admin.read('non-prod', IDENTITY)


def test_secret_metadata_filters_before_value_get():
    org, other_org, nonprod, prod = [str(uuid4()) for _ in range(4)]
    valid_id = str(uuid4())
    metadata = [
        NS(id=str(uuid4()), key=IDENTITY, organization_id=other_org,
           project_ids=[nonprod]),
        NS(id=str(uuid4()), key=IDENTITY, organization_id=org,
           project_ids=[prod]),
        NS(id=str(uuid4()), key=IDENTITY, organization_id=org,
           project_ids=[nonprod, prod]),
        NS(id=str(uuid4()), key='shared/github.token', organization_id=org,
           project_ids=[nonprod]),
        NS(id=valid_id, key=IDENTITY, organization_id=org,
           project_ids=[nonprod]),
    ]
    auth = NS(login_access_token=lambda *_: NS(success=True, data=NS(authenticated=True)))
    project_api = NS(get=lambda project_id: NS(
        success=True, data=NS(id=project_id, name='non-prod', organization_id=org),
    ), list=lambda *_: pytest.fail('organization project list used'))
    calls = []
    secrets_api = NS(
        list=lambda organization_id: NS(
            success=True, data=NS(data=metadata),
        ) if organization_id == org else pytest.fail('wrong organization listed'),
        get=lambda item_id: calls.append(item_id) or NS(success=True, data=NS(
            id=item_id, key=IDENTITY, organization_id=org, project_id=nonprod,
            value=PRIOR, note='owner text',
        )),
    )
    client = NS(auth=lambda: auth, projects=lambda: project_api,
                secrets=lambda: secrets_api)
    admin = BwsSecretAdmin(
        BwsAdminConfig.for_non_prod_target(org, nonprod),
        client_factory=lambda: client, token_reader=lambda: CANARY,
    )
    result = admin.read('non-prod', IDENTITY)
    assert result is not None and result.value == PRIOR
    assert calls == [valid_id]

    for invalid in metadata[:-1]:
        metadata[:] = [invalid]
        calls.clear()
        assert admin.read('non-prod', IDENTITY) is None
        assert calls == []

    metadata[:] = [NS(id='malformed-id', key=IDENTITY, organization_id=org,
                      project_ids=[nonprod])]
    with pytest.raises(SecretAdminError):
        admin.read('non-prod', IDENTITY)
    assert calls == []
    metadata[:] = [NS(id=valid_id, key=IDENTITY, organization_id=org,
                      project_ids=[nonprod])] * 2
    with pytest.raises(SecretAdminError):
        admin.read('non-prod', IDENTITY)
    assert calls == []


def test_shared_import_history_records_genesis_tombstone_before_first_provision(setup):
    admin, provider, controller = setup
    def check_history():
        snapshots = [r for r in history(controller) if r['event'] == 'snapshot']
        assert {r['project'] for r in snapshots} == {'non-prod', 'prod'}
        assert all(r['previous_state'] == 'absent' and 'value' not in r for r in snapshots)
    provider.on_put = check_history
    admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))


def test_shared_import_missing_copy_tombstone_precedes_both_writes(setup):
    admin, provider, controller = setup
    provider.seed(projects=('non-prod',))
    def check_history():
        snapshots = [r for r in history(controller) if r['event'] == 'snapshot']
        assert [(r['project'], r['previous_state']) for r in snapshots] == [('non-prod', 'present'), ('prod', 'absent')]
    provider.on_put = check_history
    admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))


def test_shared_import_history_failure_leaves_both_copies_unchanged(setup, monkeypatch):
    admin, provider, _ = setup
    provider.seed()
    append = SecretHistory.append
    def fail_second(self, **record):
        if record['event'] == 'snapshot' and record['project'] == 'prod':
            raise OSError(CANARY)
        append(self, **record)
    monkeypatch.setattr(SecretHistory, 'append', fail_second)
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    assert all(c.value == PRIOR for c in provider.values.values())
    assert not any(c[0] == 'put' for c in provider.calls)


def test_shared_secret_partial_update_is_compensated_or_reported_divergent(setup):
    admin, provider, controller = setup
    provider.seed()
    provider.fail['put', 'prod'] = PrecommitRejection()
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    assert all(c.value == PRIOR for c in provider.values.values())
    assert history(controller)[-1]['result'] == 'aborted'
    operation_id = history(controller)[-1]['operation_id']
    assert provider.values['non-prod', IDENTITY].note == (
        f'owner text\n[yggdrasil-secret-operation:{operation_id}]'
    )
    assert provider.values['prod', IDENTITY].note == 'owner text'
    assert admin.check('dev', ['builderops-model-inquiry'])[0]['status'] == 'ok'


@pytest.mark.parametrize('compensation_fails', [False, True])
def test_shared_import_partial_failure_restores_absent_copy_or_reports_divergent(setup, compensation_fails):
    admin, provider, controller = setup
    provider.fail['put', 'prod'] = PrecommitRejection()
    if compensation_fails:
        provider.fail['delete', 'non-prod'] = PrecommitRejection()
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    assert bool(provider.values) == compensation_fails
    if compensation_fails:
        with pytest.raises(SecretAdminError):
            admin.check('dev', ['builderops-model-inquiry'])
        with pytest.raises(HostSecretAdmissionError):
            with controller.admit('deploy', 'dev'):
                pytest.fail('divergence admitted deploy')
    else:
        assert history(controller)[-1]['result'] == 'aborted'


def test_deferred_protected_key_rotation_is_refused_without_value_disclosure(setup, capsys):
    admin, provider, _ = setup
    for secret, commands in [('heimdal.raw-store-key', ['generate', 'rotate']),
                             ('heimdal.archive-pass', ['generate', 'rotate'])]:
        for command in commands:
            assert main([command, 'prod', secret], admin=admin, stdin=StringIO(CANARY)) == 1
    assert provider.calls == []
    assert CANARY not in str(capsys.readouterr())


@pytest.mark.parametrize('channel', ['dev', 'test', 'prod'])
def test_raw_store_key_first_import_is_shared_by_every_channel(setup, capsys, channel):
    admin, provider, _ = setup
    key = 'a' * 64
    args = ['import', channel, 'heimdal.raw-store-key', '--stdin']
    assert main(args, admin=admin, stdin=StringIO(key)) == 0
    assert {ref: copy.value for ref, copy in provider.values.items()} == {
        ('non-prod', 'shared/heimdal.raw-store-key'): key,
        ('prod', 'shared/heimdal.raw-store-key'): key,
    }
    for reader in ('dev', 'test', 'prod'):
        statuses = admin.check(reader, ['heimdal-capture-watch'])
        assert statuses == [{'secret': 'heimdal.raw-store-key', 'status': 'ok'}]
    # Re-importing the same key is safe.
    assert main(args, admin=admin, stdin=StringIO(key)) == 0
    assert key not in str(capsys.readouterr())


@pytest.mark.parametrize('retained', [('non-prod', 'prod'), ('non-prod',), ('prod',)])
@pytest.mark.parametrize('channel', ['dev', 'test', 'prod'])
def test_archive_pass_import_never_replaces_a_retained_value(setup, capsys, channel, retained):
    admin, provider, _ = setup
    identity, kept = 'shared/heimdal.archive-pass', 'fixture archive passphrase kept'
    args = ['import', channel, 'heimdal.archive-pass', '--stdin']
    # The first import serves every channel; repeating the same value is safe.
    assert main(args, admin=admin, stdin=StringIO(kept)) == 0
    assert main(args, admin=admin, stdin=StringIO(kept)) == 0
    assert {ref: copy.value for ref, copy in provider.values.items()} == {
        ('non-prod', identity): kept, ('prod', identity): kept}
    for reader in ('dev', 'test', 'prod'):
        assert admin.check(reader, ['heimdal-cold-volume']) == [
            {'secret': 'heimdal.archive-pass', 'status': 'ok'}]
    provider.values.clear()
    provider.seed(identity, kept, retained)
    before = dict(provider.values)
    provider.calls.clear()
    assert main(args, admin=admin, stdin=StringIO('fixture archive passphrase other')) == 1
    assert provider.values == before
    assert not any(action == 'put' for action, *_ in provider.calls)
    assert 'passphrase' not in str(capsys.readouterr())


@pytest.mark.parametrize('retained', [('non-prod', 'prod'), ('non-prod',), ('prod',)])
@pytest.mark.parametrize('channel', ['dev', 'test', 'prod'])
def test_raw_store_key_import_never_replaces_a_retained_key(setup, channel, retained):
    admin, provider, _ = setup
    provider.seed('shared/heimdal.raw-store-key', 'a' * 64, retained)
    before = dict(provider.values)
    with pytest.raises(SecretAdminError):
        admin.import_stdin(channel, 'heimdal.raw-store-key', StringIO('b' * 64))
    assert provider.values == before
    assert not any(action == 'put' for action, *_ in provider.calls)
    # The refusal is terminal, so it does not block later operations.
    assert admin.check(channel, ['heimdal-api-ingress'])


def test_shared_import_unknown_write_outcome_stays_pending_and_blocks_recovery(setup):
    admin, provider, controller = setup
    provider.seed()
    provider.fail['put', 'prod'] = RuntimeError(CANARY)
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    calls = list(provider.calls)
    provider.fail.clear()
    # Even matching or absent item-note readback cannot establish terminality.
    for action in [lambda: admin.import_stdin('dev', 'openai.api-key', StringIO(PRIOR)),
                   lambda: admin.check('dev', ['builderops-model-inquiry'])]:
        with pytest.raises(SecretAdminError):
            action()
    assert provider.calls == calls
    with pytest.raises(HostSecretAdmissionError):
        with controller.admit('deploy', 'dev'):
            pytest.fail('unknown write admitted deploy')


def test_delayed_shared_write_cannot_land_after_recovery_import(setup):
    admin, provider, _ = setup
    provider.fail['put', 'prod'] = TimeoutError()
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    provider.fail.clear()
    calls = list(provider.calls)
    # Model the still-running provider request landing after the timeout.
    provider.seed(value=CANARY, projects=('prod',))
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(PRIOR))
    assert provider.calls == calls
    assert all(c.value == CANARY for c in provider.values.values())


def test_shared_import_interruption_blocks_until_reimport_reconciles(setup, monkeypatch):
    admin, provider, controller = setup
    append = SecretHistory.append
    def crash_terminal(self, **record):
        if record['event'] == 'terminal':
            raise KeyboardInterrupt()
        append(self, **record)
    monkeypatch.setattr(SecretHistory, 'append', crash_terminal)
    with pytest.raises(KeyboardInterrupt):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    with pytest.raises(SecretAdminError):
        admin.check('dev', ['builderops-model-inquiry'])
    monkeypatch.setattr(SecretHistory, 'append', append)
    admin.import_stdin('dev', 'openai.api-key', StringIO(PRIOR))
    records = history(controller)
    assert records[-1]['previous_attempt'] is not None
    assert len([r for r in records if r['event'] == 'snapshot']) == 4
    assert all(c.value == PRIOR for c in provider.values.values())


def test_shared_import_cannot_interleave_with_deploy_check_to_compose(setup):
    admin, provider, controller = setup
    provider.seed()
    with controller.admit('deploy', 'dev') as operation:
        assert admin.check_selected(operation, 'dev', ['builderops-model-inquiry'])[0]['status'] == 'ok'
        with pytest.raises(SecretAdminError):
            admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
        assert all(c.value == PRIOR for c in provider.values.values())
        operation.finish(TerminalEvidence(operation.operation_id, 'deploy', 'dev', 'committed', 'remote-terminal'))


def test_admin_write_value_never_enters_argv_or_output(setup, monkeypatch, capsys):
    admin, provider, _ = setup
    import subprocess
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('subprocess called'))
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: pytest.fail('subprocess called'))
    provider.fail['put', 'prod'] = RuntimeError(CANARY)
    assert main(['import', 'dev', 'openai.api-key', '--stdin'], admin=admin, stdin=StringIO(CANARY)) == 1
    assert CANARY not in str(capsys.readouterr())


def test_sdk_adapter_authenticates_without_cache_and_uses_request_body(monkeypatch):
    from bitwarden_sdk import BitwardenClient
    org, nonprod, prod, item = [str(uuid4()) for _ in range(4)]
    config = BwsAdminConfig(org, nonprod, prod)
    commands = []
    class Inner:
        def run_command(self, raw):
            command = json.loads(raw)
            commands.append(command)
            response = {'success': True}
            if 'loginAccessToken' in command:
                response['data'] = {'authenticated': True, 'resetMasterPassword': False, 'forcePasswordReset': False}
            elif 'projects' in command:
                project_id = command['projects']['get']['id']
                project_name = 'non-prod' if project_id == nonprod else 'prod'
                response['data'] = {'id': project_id, 'name': project_name,
                    'organizationId': org, 'creationDate': '2026-01-01T00:00:00Z',
                    'revisionDate': '2026-01-01T00:00:00Z'}
            else:
                request = command['secrets']['create']
                response['data'] = {'id': item, 'key': request['key'], 'value': request['value'],
                    'note': request['note'], 'organizationId': org,
                    'projectId': request['projectIds'][0],
                    'creationDate': '2026-01-01T00:00:00Z', 'revisionDate': '2026-01-01T00:00:00Z'}
            return json.dumps(response)
    # Exercise the real SDK serialization boundary without constructing its native client.
    client = object.__new__(BitwardenClient)
    client.inner = Inner()
    adapter = BwsSecretAdmin(config, client_factory=lambda: client, token_reader=lambda: CANARY)
    result = adapter.put('non-prod', IDENTITY, None, PRIOR, 'owner\nmarker')
    assert result.value == PRIOR
    assert len(commands) == 4
    assert [command['projects']['get']['id'] for command in commands if 'projects' in command] == [
        nonprod, prod,
    ]
    assert 'stateFile' not in json.dumps(commands[0])
    assert commands[-1]['secrets']['create']['value'] == PRIOR
    assert commands[-1]['secrets']['create']['projectIds'] == [nonprod]
    marr_copy = adapter.put('non-prod', 'shared/typesafe.api-key', None, CANARY, 'marr owner note')
    assert marr_copy.value == CANARY
    assert commands[-1]['secrets']['create']['key'] == 'shared/typesafe.api-key'
    assert commands[-1]['secrets']['create']['projectIds'] == [nonprod]


def test_sdk_exception_is_unknown_not_typed_rejection():
    org, nonprod, prod = [str(uuid4()) for _ in range(3)]
    client = NS(auth=lambda: NS(login_access_token=lambda *a: (_ for _ in ()).throw(RuntimeError(CANARY))))
    adapter = BwsSecretAdmin(BwsAdminConfig(org, nonprod, prod),
                             client_factory=lambda: client, token_reader=lambda: CANARY)
    with pytest.raises(SecretAdminError) as error:
        adapter.put('non-prod', IDENTITY, None, PRIOR, 'note')
    assert not isinstance(error.value, PrecommitRejection)
    assert CANARY not in str(error.value)


def test_partial_history_record_fails_closed(setup):
    admin, provider, controller = setup
    admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    with (controller.directory / 'secret-history.jsonl').open('a') as sink:
        sink.write('{')
    calls = list(provider.calls)
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(PRIOR))
    assert provider.calls == calls


def test_history_fsync_failure_never_sends(setup, monkeypatch):
    admin, provider, controller = setup
    provider.seed()
    import os
    real = os.fsync
    def fail_history(fd):
        # Discover only fixture file identities, never inspect credential files.
        candidate = controller.directory / 'secret-history.jsonl'
        if candidate.exists() and os.fstat(fd).st_ino == candidate.stat().st_ino:
            raise OSError(CANARY)
        real(fd)
    monkeypatch.setattr(os, 'fsync', fail_history)
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    assert not any(call[0] == 'put' for call in provider.calls)
    assert all(copy.value == PRIOR for copy in provider.values.values())


def test_postsend_interruption_has_no_terminal_record_and_cannot_recover(setup):
    admin, provider, _ = setup
    provider.on_put = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    calls = list(provider.calls)
    provider.on_put = lambda: None
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(PRIOR))
    assert provider.calls == calls


def test_unknown_compensation_remains_pending(setup):
    admin, provider, _ = setup
    provider.fail['put', 'prod'] = PrecommitRejection()
    provider.fail['delete', 'non-prod'] = RuntimeError(CANARY)
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    calls = list(provider.calls)
    provider.fail.clear()
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(PRIOR))
    assert provider.calls == calls


def test_history_symlink_is_refused_before_provider_write(setup, tmp_path):
    admin, provider, controller = setup
    controller.directory.mkdir(mode=0o700)
    target = tmp_path / 'other'
    target.write_text('untouched')
    (controller.directory / 'secret-history.jsonl').symlink_to(target)
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY))
    assert target.read_text() == 'untouched'
    assert provider.calls == []


def test_invalid_import_is_exact_not_stripped_and_never_reads_provider(setup):
    admin, provider, _ = setup
    with pytest.raises(SecretAdminError):
        admin.import_stdin('dev', 'openai.api-key', StringIO(CANARY + '\n'))
    assert provider.calls == []


ROUTE_CANARY = 'route-canary-value-that-must-never-be-read-123456'


@pytest.fixture
def route_tripwires(monkeypatch):
    """Fail the test if the route path constructs any provider, admin, or value source."""
    import subprocess

    import app.ops.secret_admin as secret_admin

    def tripwire(*_args, **_kwargs):
        raise AssertionError('route must not construct a provider, admin, or value source')

    for name in ('configured_admin', 'SecretAdmin', 'HostSecretController', 'TokenPushAdmin',
                 'load_token_push_targets', 'validate_secret_value'):
        monkeypatch.setattr(secret_admin, name, tripwire)
    monkeypatch.setattr(subprocess, 'run', tripwire)
    monkeypatch.setattr(subprocess, 'Popen', tripwire)
    for binding in ('TYPESAFE_API_KEY', 'HEIMDAL_RAW_STORE_KEY', 'GITHUB_TOKEN', 'BWS_ACCESS_TOKEN'):
        monkeypatch.setenv(binding, ROUTE_CANARY)


def _route(capsys, *argv, contract=None):
    code = main(['route', *argv], stdin=StringIO(ROUTE_CANARY), contract=contract)
    out, err = capsys.readouterr()
    assert ROUTE_CANARY not in out + err
    return code, out, err


def test_route_environment_consumers_is_local_metadata_only(route_tripwires, capsys):
    from app.ops.host_secret_contract import HostSecretContract, load_host_secret_contract

    synthetic = HostSecretContract(
        keychain_service='yggdrasil.host-secrets',
        keychain_account_template='{channel}:{consumer}:{secret}',
        allowed=frozenset({('dev', 'heimdal-api-ingress', 'heimdal.raw-store-key'),
                           ('dev', 'heimdal-api-ingress', 'github.token'),
                           ('prod', 'heimdal-api-ingress', 'github.token')}),
        secret_definitions=(('heimdal.raw-store-key', 'HEIMDAL_RAW_STORE_KEY', 'raw-store-key'),
                            ('github.token', 'GITHUB_TOKEN', 'token')),
        optional_secrets=frozenset({'github.token'}),
    )
    code, out, _ = _route(capsys, 'dev', '--consumer', 'heimdal-api-ingress', contract=synthetic)
    assert code == 0
    assert json.loads(out) == {
        'channel': 'dev', 'consumer': 'heimdal-api-ingress',
        'evidence': 'declared-contract-metadata', 'values_read': False, 'live_access_verified': False,
        'routes': [
            {'secret': 'github.token', 'project': 'non-prod', 'identity': 'shared/github.token',
             'handoff': {'delivery': 'environment', 'binding': 'GITHUB_TOKEN'}, 'optional': True},
            {'secret': 'heimdal.raw-store-key', 'project': 'non-prod',
             'identity': 'shared/heimdal.raw-store-key',
             'handoff': {'delivery': 'environment', 'binding': 'HEIMDAL_RAW_STORE_KEY'},
             'optional': False},
        ],
    }
    code, out, _ = _route(capsys, 'prod', '--consumer', 'heimdal-api-ingress', contract=synthetic)
    assert code == 0
    assert [r['secret'] for r in json.loads(out)['routes']] == ['github.token']

    # Every declared environment tuple in the checked-in contract projects exactly its grants.
    contract = load_host_secret_contract()
    declared: dict[tuple[str, str], set[str]] = {}
    for channel, consumer, secret in contract.allowed:
        declared.setdefault((channel, consumer), set()).add(secret)
    for (channel, consumer), secrets_ in sorted(declared.items()):
        code, out, _ = _route(capsys, channel, '--consumer', consumer)
        assert code == 0, (channel, consumer)
        payload = json.loads(out)
        assert {r['secret'] for r in payload['routes']} == secrets_
        if consumer == 'youtube-auth-cli':
            assert all(r['handoff']['delivery'] == 'keychain' for r in payload['routes'])
            assert all('project' not in r and 'identity' not in r for r in payload['routes'])
        else:
            assert all(r['handoff']['delivery'] == 'environment' for r in payload['routes'])
        assert payload['values_read'] is False and payload['live_access_verified'] is False
    code, out, _ = _route(capsys, 'dev', '--consumer', 'marr-server-dev')
    assert json.loads(out)['routes'] == [{
        'secret': 'typesafe.api-key', 'project': 'non-prod', 'identity': 'shared/typesafe.api-key',
        'handoff': {'delivery': 'environment', 'binding': 'TYPESAFE_API_KEY'}, 'optional': False}]


def test_route_file_consumers_is_local_metadata_only(route_tripwires, capsys):
    expected = {
        'postgres-db': ('db', 'POSTGRES_PASSWORD_FILE'),
        'postgres-migrate': ('migrate', 'DATABASE_PASSWORD_FILE'),
        'postgres-api': ('api', 'DATABASE_PASSWORD_FILE'),
        'postgres-worker': ('worker', 'DATABASE_PASSWORD_FILE'),
        'postgres-watcher': ('watcher', 'DATABASE_PASSWORD_FILE'),
        'postgres-capture-watch': ('heimdal-capture-watch', 'DATABASE_PASSWORD_FILE'),
    }
    projects = {'dev': 'non-prod', 'test': 'non-prod', 'prod': 'prod'}
    for channel, project in projects.items():
        for consumer, (service, path_binding) in expected.items():
            code, out, _ = _route(capsys, channel, '--consumer', consumer)
            assert code == 0, (channel, consumer)
            assert json.loads(out) == {
                'channel': channel, 'consumer': consumer,
                'evidence': 'declared-contract-metadata',
                'values_read': False, 'live_access_verified': False,
                'routes': [{'secret': 'postgres.password', 'project': project,
                            'identity': f'{channel}/postgres.password', 'optional': False,
                            'handoff': {'delivery': 'file', 'service': service,
                                        'path_binding': path_binding}}],
            }
    # The source-identity witness is declared for dev/test only.
    code, out, _ = _route(capsys, 'test', '--consumer', 'postgres-source-witness')
    assert code == 0
    assert json.loads(out)['routes'][0]['handoff'] == {
        'delivery': 'file', 'service': 'source-identity-db-witness',
        'path_binding': 'DATABASE_PASSWORD_FILE'}
    assert _route(capsys, 'prod', '--consumer', 'postgres-source-witness')[0] == 1


@pytest.mark.parametrize('argv', [
    ('prod', '--consumer', 'marr-server-dev'),
    ('staging', '--consumer', 'karakeep-service-web'),
    ('dev', '--consumer', 'undeclared-route-consumer'),
    ('staging', '--consumer', 'postgres-api'),
    ('staging', '--consumer', 'heimdal-api-ingress'),
    ('dev',),
])
def test_route_undeclared_consumer_refuses_without_provider_access(route_tripwires, capsys, argv):
    code, out, err = _route(capsys, *argv)
    assert code == 1
    assert out == ''
    assert 'no secret operation was started' in err
    assert 'pending' not in err


def test_youtube_store_preparation_is_idempotent_and_preserves_existing_keys(setup, capsys):
    admin, provider, _ = setup
    for channel in ('dev', 'test', 'prod'):
        assert main(['prepare-youtube-store', channel], admin=admin) == 0
        identity = channel + '/youtube.token-store-key'
        project = 'prod' if channel == 'prod' else 'non-prod'
        saved = provider.values[project, identity]
        assert len(bytes.fromhex(saved.value)) == 32
        assert main(['prepare-youtube-store', channel], admin=admin) == 0
        assert provider.values[project, identity] is saved
        with pytest.raises(SecretAdminError):
            admin.import_stdin(channel, 'youtube.token-store-key', StringIO('ab' * 32))
        assert saved.value not in capsys.readouterr().out
        assert provider.values[project, identity] is saved
