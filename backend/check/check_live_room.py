from copy import deepcopy
import json

import pytest

from backend.api.api_match_input import DraftWriteRequest, InputSetupWriteRequest, FinalizeCommandRequest
from backend.system import system_live_room as live
from backend.system.system_firestore import BackendError, JpdDidData


class MemoryDB:
    def __init__(self, documents):
        self.documents = deepcopy(documents)
        self.fail_commit = False

    def collection(self, path):
        return MemoryCollection(self, path)

    def transaction(self, **kwargs):
        return MemoryTransaction(self)

    def get_all(self, references, **kwargs):
        return iter(reference.get() for reference in references)

    def batch(self):
        return MemoryBatch(self)

    def recursive_delete(self, reference):
        for path in list(self.documents):
            if path == reference.path or path.startswith(reference.path + '/'):
                del self.documents[path]


class MemoryBatch:
    def __init__(self, db):
        self.db, self.writes, self.deletes = db, [], []

    def set(self, reference, values, merge=False):
        self.writes.append((reference, values, merge))

    def delete(self, reference):
        self.deletes.append(reference.path)

    def commit(self, **kwargs):
        for path in self.deletes:
            self.db.documents.pop(path, None)
        for reference, values, merge in self.writes:
            reference.set(values, merge=merge)


class MemoryTransaction:
    def __init__(self, db):
        self.db, self.writes = db, {}

    def set(self, reference, values, merge=False):
        self.writes[reference.path] = live._merge(self.db.documents.get(reference.path, {}), values) if merge else deepcopy(values)

    def commit(self):
        if self.db.fail_commit:
            raise RuntimeError('commit lost')
        self.db.documents.update(self.writes)


class MemoryReference:
    def __init__(self, db, path):
        self.db, self.path, self.id = db, path, path.rsplit('/', 1)[-1]

    def get(self, **kwargs):
        return live.Snapshot(self, self.db.documents.get(self.path))

    def collection(self, name):
        return MemoryCollection(self.db, self.path + '/' + name)

    def set(self, values, merge=False, **kwargs):
        self.db.documents[self.path] = live._merge(self.db.documents.get(self.path, {}), values) if merge else deepcopy(values)


class MemoryCollection:
    def __init__(self, db, path):
        self.db, self._collection_path = db, path
        self.id = path.rsplit('/', 1)[-1]
        self.parent = MemoryReference(db, path.rsplit('/', 1)[0]) if '/' in path else None

    def document(self, key):
        return MemoryReference(self.db, self._collection_path + '/' + key)

    def where(self, *, filter):
        assert filter.field_path == 'expiresAt' and filter.op_string == '>'
        snapshots = [snapshot for snapshot in self.stream()
                     if (expires := snapshot.to_dict().get('expiresAt')) and expires > filter.value]
        class Query:
            def stream(self, **kwargs):
                return iter(snapshots)
        return Query()

    def stream(self, **kwargs):
        return iter(live.Snapshot(MemoryReference(self.db, path), values) for path, values in list(self.db.documents.items()) if path.rsplit('/', 1)[0] == self._collection_path)


@pytest.fixture
def data(monkeypatch):
    def transactional(function):
        def run(transaction):
            result = function(transaction)
            transaction.commit()
            return result
        return run
    monkeypatch.setattr(live.firestore, 'transactional', transactional)
    result = object.__new__(JpdDidData)
    result.db = MemoryDB({'inputDrafts/m_H': {'gmId': 'm', 'side': 'H', 'revision': 0, 'primaryUid': 'p',
        'participants': {'p': {'role': 'primary'}, 'a': {'role': 'assistant'}}, 'payload': payload()}})
    result.sync_input_summary_from_draft = lambda *args, **kwargs: None
    return result


def payload(records=None, cards=None):
    return {'gmId': 'm', 'side': 'H', 'inputMode': '분석', 'fieldSide': 'left', 'formationKey': '4-3-3',
        'homeScore': 0, 'awayScore': 0, 'status': 'H1', 'halves': {'H1': {'seconds': 1}, 'H2': {'seconds': 0}},
        'lineup': [], 'records': records or [], 'cards': cards or [], 'recorderLevel': 'advanced'}


def record(key='r', player='one'):
    return {'id': key, 'half': 'H1', 'halfSeconds': 1, 'seq': 0, 'act': 'P', 'res': 'O', 'area': 1, 'playerId': player}


def command(key='c', records=None, scope='state_records', base=0, cards=None, **fields):
    return DraftWriteRequest(commandId=key, baseRevision=base, roomEpoch=0, payload=payload(records, cards), clientState={'seconds': 1}, syncScope=scope, **fields)


def test_live_ack_does_not_wait_for_derived_summary(data, monkeypatch):
    scheduled = []
    monkeypatch.setattr(live, '_queue_summary', lambda *args: scheduled.append(args))
    data.sync_input_summary_from_draft = lambda *args: pytest.fail('summary must not run before ACK')
    receipt = live.execute_command(data, 'm', 'H', 'draft', command('start', scope='state'), 'p', defer_summary=True)
    assert receipt['savedRevision'] == 1
    assert scheduled == [(data, 'm', 'H')]


def test_manager_deletion_fences_live_input_then_recursively_deletes_both_sides(data):
    data.db.documents.update({
        'matches/m': {'date': '2026.12.15'},
        'matches/m/recordings/H/records/raw': {'id': 'raw'},
        'matches/m/inputSnapshots/squads': {'players': []},
        'matches/m/inputSummaries/current': {'gmId': 'm'},
        'inputDrafts/m_A': {'participants': {'other': {'role': 'primary'}}},
        'inputDrafts/m_H/records/r': record(),
        'inputDrafts/m_A/commands/old': {'commandId': 'old'},
        'matches/keep': {'date': '2026.12.15'},
        'inputDrafts/keep_H': {'keep': True},
    })
    notified = []
    def notify():
        # No analyst response is consulted. Notification happens after the
        # durable fence, before physical cleanup of RAW and Draft trees.
        assert 'matches/m/recordings/H/records/raw' in data.db.documents
        assert data.db.documents['inputDrafts/m_H']['matchDeleted']
        for side, uid in [('H', 'p'), ('A', 'other')]:
            with pytest.raises(BackendError) as caught:
                live.execute_command(data, 'm', side, 'draft', command('late', [record()], scope='records'), uid)
            assert caught.value.code == 'match_deleted'
        notified.append(True)
    data.delete_schedule_match('m', notify=notify)
    assert notified == [True]
    assert set(data.db.documents) == {'matchDeletions/m', 'matches/keep', 'inputDrafts/keep_H'}
    # Offline replay and an idempotent deletion retry cannot recreate anything.
    with pytest.raises(BackendError) as caught:
        live.execute_command(data, 'm', 'H', 'draft', command('offline', [record()], scope='records'), 'p')
    assert caught.value.code == 'match_deleted'
    data.delete_schedule_match('m')
    assert set(data.db.documents) == {'matchDeletions/m', 'matches/keep', 'inputDrafts/keep_H'}


def test_deletion_rejects_cached_match_lookup_join_and_presence(data):
    data.db.documents['matchDeletions/m'] = {'deletedAt': live.utc_now()}
    for action in [lambda: data.get_match('m'),
                   lambda: data.join_input_draft_participant('m', 'H', user_id='p', role='primary'),
                   lambda: live.update_presence(data, 'm', 'H', 'p', 'late', True)]:
        with pytest.raises(BackendError) as caught:
            action()
        assert caught.value.code == 'match_deleted'
    assert 'inputDrafts/m_H/presence/late' not in data.db.documents


def test_final_update_already_running_cannot_leave_raw_after_match_deletion(data):
    data.db.documents['matches/m'] = {'date': '2026.12.15'}
    def promote(draft):
        data.delete_schedule_match('m')
        # Simulate a different worker completing an already-started RAW batch.
        data.db.documents['matches/m/recordings/H/records/late'] = record()
        return {'status': 'ok'}
    with pytest.raises(BackendError) as caught:
        live.finalize_command(data, 'm', 'H', FinalizeCommandRequest(commandId='final', baseRevision=0, roomEpoch=0), 'p', promote)
    assert caught.value.code == 'match_deleted'
    assert set(data.db.documents) == {'matchDeletions/m'}


def test_deletion_cleanup_does_not_depend_on_socket_notification_success(data):
    data.db.documents['matches/m'] = {'date': '2026.12.15'}
    def failed_notification():
        raise RuntimeError('socket already closed')
    data.delete_schedule_match('m', notify=failed_notification)
    assert set(data.db.documents) == {'matchDeletions/m'}


def test_raw_restore_already_running_cannot_recreate_a_deleted_draft(data):
    data.db.documents['matches/m'] = {'date': '2026.12.15'}
    data.db.documents['inputDrafts/m_H'].update(liveClosed=True, payload=None)
    def restore(*args, **kwargs):
        data.delete_schedule_match('m')
        data.db.documents['inputDrafts/m_H/records/late'] = record()
    data.restore_input_draft_from_raw = restore
    with pytest.raises(BackendError) as caught:
        live.restore_command(data, 'm', 'H', FinalizeCommandRequest(commandId='restore', baseRevision=0, roomEpoch=0), 'p')
    assert caught.value.code == 'match_deleted'
    assert set(data.db.documents) == {'matchDeletions/m'}


def test_primary_and_assistant_interleaved_acts_merge_with_stale_independent_bases(data):
    for index in range(20):
        uid = 'p' if index % 2 == 0 else 'a'
        live.execute_command(data, 'm', 'H', 'draft', command(f'c{index}', [record(f'r{index}')], scope='records', base=max(0, index - 1)), uid)
    draft = data.get_input_draft('m', 'H')
    assert len(draft['payload']['records']) == 20
    assert draft['revision'] == 20


def test_lost_ack_retry_returns_same_revision_without_reapplying(data):
    request = command(records=[record()])
    first = live.execute_command(data, 'm', 'H', 'draft', request, 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('later', [record(player='two')], base=1), 'p')
    retried = live.execute_command(data, 'm', 'H', 'draft', request, 'p')
    assert first == retried
    assert retried['savedRevision'] == 1
    assert data.get_input_draft('m', 'H')['revision'] == 2
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == 'two'


def test_atomic_failure_does_not_leave_data_or_command_receipt(data):
    before = deepcopy(data.db.documents)
    data.db.fail_commit = True
    with pytest.raises(RuntimeError):
        live.execute_command(data, 'm', 'H', 'draft', command(records=[record()]), 'p')
    assert data.db.documents == before


def test_duplicate_id_with_different_content_is_rejected(data):
    live.execute_command(data, 'm', 'H', 'draft', command(records=[record()]), 'p')
    with pytest.raises(BackendError) as caught:
        live.execute_command(data, 'm', 'H', 'draft', command(records=[record(player='other')]), 'p')
    assert caught.value.code == 'command_id_reused'


def test_independent_and_same_record_peer_edits_continue_without_conflict(data):
    live.execute_command(data, 'm', 'H', 'draft', command('primary', [record('p')]), 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('assistant', [record('a')], scope='records'), 'a')
    assert {item['id'] for item in data.get_input_draft('m', 'H')['payload']['records']} == {'p', 'a'}
    live.execute_command(data, 'm', 'H', 'draft', command('next', [record('p', 'other')], scope='records'), 'a')
    assert data.get_input_draft('m', 'H')['revision'] == 3
    assert next(row for row in data.get_input_draft('m', 'H')['payload']['records'] if row['id'] == 'p')['playerId'] == 'other'


def test_same_uid_in_another_tab_saves_in_order(data):
    live.execute_command(data, 'm', 'H', 'draft', command('first', [record()]), 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('second', [record(player='new')]), 'p')
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == 'new'


def test_queued_edit_follows_exact_predecessor_across_transactions(data):
    first = command('first', [record()], scope='records')
    following = command('following', [record(player='two')], scope='records',
                        predecessorCommands={'record:r': 'first'})
    live.execute_command(data, 'm', 'H', 'draft', first, 'p')
    receipt = live.execute_command(data, 'm', 'H', 'draft', following, 'p')
    assert receipt['savedRevision'] == 2
    assert receipt['event']['records'][0]['playerId'] == 'two'
    assert 'lastCommandId' not in receipt['event']['records'][0]
    assert live.execute_command(data, 'm', 'H', 'draft', following, 'p') == receipt


@pytest.mark.parametrize('peer', ['a', 'p'])
@pytest.mark.parametrize('base', [0, 2])
def test_legacy_predecessor_does_not_block_ordered_collaboration(data, peer, base):
    live.execute_command(data, 'm', 'H', 'draft', command('first', [record()], scope='records'), 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('peer', [record(player='peer')], scope='records', base=1), peer)
    live.execute_command(data, 'm', 'H', 'draft', command('following', [record(player='mine')], scope='records',
        base=base, predecessorCommands={'record:r': 'first'}), 'p')
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == 'mine'


def test_another_users_legacy_predecessor_does_not_change_authority(data):
    live.execute_command(data, 'm', 'H', 'draft', command('peer', [record()], scope='records'), 'a')
    live.execute_command(data, 'm', 'H', 'draft', command('mine', [record(player='mine')], scope='records',
        predecessorCommands={'record:r': 'peer'}), 'p')
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == 'mine'


def test_state_and_card_can_follow_own_pending_command(data):
    for scope, target, fields in [('state', 'state', {}), ('cards', 'card:c', {
        'cards': [{'id': 'c', 'half': 'H1', 'halfSeconds': 1, 'playerId': 'one', 'card': 'Y'}]})]:
        live.execute_command(data, 'm', 'H', 'draft', command(scope, scope=scope, **fields), 'p')
        request = command(scope + '-next', scope=scope, predecessorCommands={target: scope}, **fields)
        live.execute_command(data, 'm', 'H', 'draft', request, 'p')


def test_substitution_does_not_advance_lineup_edit_conflict_version(data):
    setup = InputSetupWriteRequest(commandId='setup', baseRevision=0, roomEpoch=0, payload=payload(), clientState={}, syncScope='setup')
    live.execute_command(data, 'm', 'H', 'setup', setup, 'p')
    sub = {'id': 's', 'half': 'H1', 'seconds': 1, 'outPlayer': 'one', 'inPlayer': 'two'}
    request = InputSetupWriteRequest(commandId='sub', baseRevision=1, roomEpoch=0, payload=payload(), clientState={'subs': [sub]}, syncScope='substitutions')
    live.execute_command(data, 'm', 'H', 'setup', request, 'a')
    root = data.db.documents['inputDrafts/m_H']
    assert root['setupCommandRevision'] == 1
    assert root['setupCommandId'] == 'setup'


def test_fifty_chained_same_record_edits_cross_batch_boundaries(data):
    for offset in range(0, 50, 20):
        commands = []
        for index in range(offset, min(50, offset + 20)):
            commands.append(('draft', command(f'c{index}', [record(player=str(index))], scope='records',
                predecessorCommands={'record:r': f'c{index - 1}'} if index else {})))
        result = live.execute_batch(data, 'm', 'H', commands, 'p')
        assert all(item['status'] == 'ack' for item in result['results'])
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == '49'


def test_cards_do_not_erase_act_and_tombstone_survives_retry(data):
    live.execute_command(data, 'm', 'H', 'draft', command('act', [record()]), 'p')
    card = {'id': 'card', 'half': 'H1', 'halfSeconds': 1, 'playerId': 'one', 'card': 'Y'}
    live.execute_command(data, 'm', 'H', 'draft', command('card', scope='cards', cards=[card], base=1), 'a')
    assert len(data.get_input_draft('m', 'H')['payload']['records']) == 1
    deletion = command('delete', scope='cards', base=2, deletedCardIds=['card'])
    live.execute_command(data, 'm', 'H', 'draft', deletion, 'a')
    live.execute_command(data, 'm', 'H', 'draft', deletion, 'a')
    assert data.get_input_draft('m', 'H')['payload']['cards'] == []
    assert data.get_input_draft('m', 'H')['revision'] == 3


def test_substitutions_share_revision_and_do_not_erase_other_events(data):
    def setup(key, sub):
        return InputSetupWriteRequest(commandId=key, baseRevision=0, roomEpoch=0, payload=payload(),
            clientState={'subs': [sub]}, syncScope='substitutions')
    first = {'id': 's1', 'half': 'H1', 'seconds': 1, 'outPlayer': 'one', 'inPlayer': 'two'}
    second = {**first, 'id': 's2', 'seconds': 2, 'outPlayer': 'three', 'inPlayer': 'four'}
    live.execute_command(data, 'm', 'H', 'setup', setup('s1', first), 'p')
    live.execute_command(data, 'm', 'H', 'setup', setup('s2', second), 'a')
    reference = data._input_setup_reference('m', 'H')
    assert len(data._with_input_setup_subs(reference, data._normalise_input_setup(reference.get().to_dict()['setup']))['subs']) == 2
    assert data.get_input_draft('m', 'H')['revision'] == 2


@pytest.mark.parametrize('uid,scope', [('outsider', 'records'), ('a', 'state'), ('a', 'checkpoint')])
def test_authority_enforced_for_each_command(data, uid, scope):
    with pytest.raises(BackendError) as caught:
        live.execute_command(data, 'm', 'H', 'draft', command(scope=scope), uid)
    assert caught.value.status_code == 403


def test_old_session_cannot_reopen_a_restored_draft(data):
    data.db.documents['inputDrafts/m_H']['roomEpoch'] = 1
    with pytest.raises(BackendError) as caught:
        live.execute_command(data, 'm', 'H', 'draft', command(), 'p')
    assert caught.value.code == 'room_changed'


def test_presence_leases_are_per_connection_and_expire(data):
    live.update_presence(data, 'm', 'H', 'p', 'tab1', True)
    live.update_presence(data, 'm', 'H', 'p', 'tab2', True)
    live.update_presence(data, 'm', 'H', 'p', 'tab1', False)
    assert live.room_state(data, 'm', 'H')['participants']['p']['online']
    data.db.documents['inputDrafts/m_H/presence/tab2']['expiresAt'] = live.utc_now()
    assert not live.room_state(data, 'm', 'H')['participants']['p']['online']


def test_room_state_is_json_safe_for_the_live_socket(data):
    # Participant timestamps once made send_json fail, which silently dropped
    # the socket from fan-out so no later ACK or pong reached the browser.
    data.db.documents['inputDrafts/m_H']['participants']['p'].update(joinedAt=live.utc_now(), lastSeenAt=live.utc_now())
    room = live.room_state(data, 'm', 'H')
    json.dumps(room)
    assert room['participants']['p']['role'] == 'primary'


def test_presence_checks_deletion_without_locking_or_writing_match(data, monkeypatch):
    reads, writes = [], []
    before = deepcopy(data.db.documents['inputDrafts/m_H'])
    get, set_values = MemoryReference.get, MemoryTransaction.set
    def read(reference, **kwargs):
        reads.append((reference.path, kwargs))
        return get(reference, **kwargs)
    def write(transaction, reference, values, **kwargs):
        writes.append(reference.path)
        return set_values(transaction, reference, values, **kwargs)
    monkeypatch.setattr(MemoryReference, 'get', read)
    monkeypatch.setattr(MemoryTransaction, 'set', write)
    for connected in (True, True, False):
        reads.clear()
        live.update_presence(data, 'm', 'H', 'p', 'tab', connected)
        assert [path for path, _ in reads] == ['inputDrafts/m_H', 'matchDeletions/m', 'inputDrafts/m_H/presence/tab']
        assert 'transaction' not in reads[0][1]
        assert reads[0][1]['field_paths'] == ['participants', 'primaryUid', 'revision', 'roomEpoch', 'liveClosed']
        assert reads[1][1]['transaction'] is not None
    assert writes == ['inputDrafts/m_H/presence/tab'] * 3
    assert data.db.documents['inputDrafts/m_H'] == before


@pytest.mark.parametrize('failure', ['read', 'commit', 'wrapped_commit'])
def test_presence_recovers_read_and_commit_contention_with_fresh_transaction(data, monkeypatch, failure):
    from google.api_core.exceptions import Aborted
    transactions, sleeps = [], []
    get, commit = MemoryReference.get, MemoryTransaction.commit
    def read(reference, **kwargs):
        if reference.path.endswith('/presence/tab'):
            transactions.append(kwargs['transaction'])
            if failure == 'read' and len(transactions) == 1:
                raise Aborted('read contention')
        return get(reference, **kwargs)
    def commit_once(transaction):
        if failure != 'read' and len(transactions) == 1:
            if failure == 'wrapped_commit':
                raise ValueError('Failed to commit transaction in 1 attempts.') from Aborted('commit contention')
            raise Aborted('commit contention')
        return commit(transaction)
    monkeypatch.setattr(MemoryReference, 'get', read)
    monkeypatch.setattr(MemoryTransaction, 'commit', commit_once)
    monkeypatch.setattr(live.time, 'sleep', sleeps.append)
    live.update_presence(data, 'm', 'H', 'p', 'tab', True)
    assert len(transactions) == 2 and transactions[0] is not transactions[1]
    assert sleeps == [0.05]
    assert data.db.documents['inputDrafts/m_H/presence/tab']['connected'] is True


def test_presence_transient_retry_budget_is_bounded(data, monkeypatch):
    from google.api_core.exceptions import Aborted
    reads, sleeps = [], []
    get = MemoryReference.get
    def read(reference, **kwargs):
        reads.append(reference.path)
        if '/presence/' in reference.path:
            raise Aborted('busy')
        return get(reference, **kwargs)
    monkeypatch.setattr(MemoryReference, 'get', read)
    monkeypatch.setattr(live.time, 'sleep', sleeps.append)
    with pytest.raises(BackendError) as caught:
        live.update_presence(data, 'm', 'H', 'p', 'tab', True)
    assert caught.value.code == 'presence_busy' and caught.value.status_code == 503
    assert len(reads) == 9 and sleeps == [0.05, 0.1]
    assert 'inputDrafts/m_H/presence/tab' not in data.db.documents


@pytest.mark.parametrize('failure', ['membership', 'owner', 'revoked_on_retry', 'unrelated_value_error'])
def test_presence_never_retries_authority_or_unrelated_errors(data, monkeypatch, failure):
    from google.api_core.exceptions import Aborted
    sleeps = []
    monkeypatch.setattr(live.time, 'sleep', sleeps.append)
    if failure == 'membership':
        del data.db.documents['inputDrafts/m_H']['participants']['p']
    elif failure == 'owner':
        data.db.documents['inputDrafts/m_H/presence/tab'] = {'uid': 'a'}
    else:
        get = MemoryReference.get
        def read(reference, **kwargs):
            if '/presence/' in reference.path:
                if failure == 'unrelated_value_error':
                    raise ValueError('bad data')
                del data.db.documents['inputDrafts/m_H']['participants']['p']
                raise Aborted('revoked during contention')
            return get(reference, **kwargs)
        monkeypatch.setattr(MemoryReference, 'get', read)
    with pytest.raises(ValueError if failure == 'unrelated_value_error' else BackendError) as caught:
        live.update_presence(data, 'm', 'H', 'p', 'tab', True)
    if failure != 'unrelated_value_error':
        assert caught.value.code == ('session_owner_required' if failure == 'owner' else 'participant_required')
    assert sleeps == ([0.05] if failure == 'revoked_on_retry' else [])


@pytest.mark.parametrize('event_count', [0, 1000])
def test_lobby_state_is_two_projected_heads_without_event_or_presence_scans(data, event_count):
    calls = []
    root = data.db.documents['inputDrafts/m_H']
    root.update(revision=7, roomEpoch=2, setup={'revision': 3}, sharedState={'halfStatus': 'H1', 'seconds': 20, 'participantRole': 'primary'})
    root['sharedState'].update(homeScore=1, awayScore=0)
    data.db.documents['inputDrafts/m_A'] = {'payload': {'homeScore': 0, 'awayScore': 3}}
    for index in range(event_count):
        data.db.documents[f'inputDrafts/m_H/records/r{index}'] = record(f'r{index}')
    def get_all(references, *, field_paths, **kwargs):
        calls.append((len(references), field_paths))
        return [live.Snapshot(reference, data.db.documents.get(reference.path)) for reference in references]
    data.db.get_all = get_all
    result = live.lobby_state(data, 'm')
    assert len(calls) == 1 and calls[0][0] == 2
    assert set(calls[0][1]) == {'revision', 'roomEpoch', 'setup.revision', 'liveClosed', 'sharedState',
                               'payload.homeScore', 'payload.awayScore'}
    assert result['H'] == {'revision': 7, 'roomEpoch': 2, 'setupRevision': 3, 'closed': False,
                           'score': 1, 'sharedState': {'halfStatus': 'H1', 'seconds': 20, 'homeScore': 1, 'awayScore': 0}}
    assert result['A']['revision'] == 0
    assert result['A']['score'] == 3
    assert all('records' not in state and 'participants' not in state and 'payload' not in state for state in result.values())


@pytest.mark.parametrize('missing', [False, True])
def test_rejected_presence_logs_actual_draft_snapshot_without_writing(data, caplog, missing):
    import json
    import logging
    caplog.set_level(logging.INFO, logger='backend.system.system_live_room')
    if missing:
        del data.db.documents['inputDrafts/m_H']
    with pytest.raises(BackendError) as caught:
        live.update_presence(data, 'm', 'H', 'unjoined', 'socket-1', True)
    assert caught.value.code == 'participant_required'
    event = json.loads(caplog.records[-1].message.split('Draft admission ', 1)[1])
    assert event['event'] == 'presence_rejected'
    assert event['uid'] == 'unjoined'
    assert event['sessionId'] == 'socket-1'
    assert event['draftExists'] is not missing
    assert event['participantUids'] == ([] if missing else ['a', 'p'])
    assert event['draftPath'] == 'inputDrafts/m_H'
    assert 'inputDrafts/m_H/presence/socket-1' not in data.db.documents


def test_final_update_freezes_edits_closes_room_and_deduplicates(data):
    request = FinalizeCommandRequest(commandId='final', baseRevision=0, roomEpoch=0)
    calls = []
    def promote(draft):
        calls.append(draft)
        with pytest.raises(BackendError) as caught:
            live.execute_command(data, 'm', 'H', 'draft', command(), 'p')
        assert caught.value.code == 'room_closing'
        return {'status': 'ok', 'recordsSaved': 0}
    first = live.finalize_command(data, 'm', 'H', request, 'p', promote)
    assert live.finalize_command(data, 'm', 'H', request, 'p', promote) == first
    assert len(calls) == 1
    assert data.db.documents['inputDrafts/m_H']['liveClosed']
    assert first['roomEpoch'] == data.db.documents['inputDrafts/m_H']['roomEpoch'] == 1


def test_interrupted_final_update_resumes_same_command(data):
    request = FinalizeCommandRequest(commandId='final', baseRevision=0, roomEpoch=0)
    with pytest.raises(RuntimeError):
        live.finalize_command(data, 'm', 'H', request, 'p', lambda _: (_ for _ in ()).throw(RuntimeError('RAW failed')))
    result = live.finalize_command(data, 'm', 'H', request, 'p', lambda _: {'status': 'ok'})
    assert result['commandId'] == 'final'


def test_raw_restore_is_frozen_and_deduplicated(data):
    root = data.db.documents['inputDrafts/m_H']
    root.update(liveClosed=True, payload=None)
    calls = []
    def restore(*args, **kwargs):
        calls.append(args)
        with pytest.raises(BackendError) as caught:
            live.execute_command(data, 'm', 'H', 'draft', command(), 'p')
        assert caught.value.code in {'room_closed', 'room_closing'}
        data.db.documents['inputDrafts/m_H'].update(liveClosed=False, payload=payload(), revision=1)
    data.restore_input_draft_from_raw = restore
    request = FinalizeCommandRequest(commandId='restore', baseRevision=0, roomEpoch=0)
    first = live.restore_command(data, 'm', 'H', request, 'p')
    assert live.restore_command(data, 'm', 'H', request, 'p') == first
    assert len(calls) == 1
    assert first['savedRevision'] == 2
    assert data.db.documents['inputDrafts/m_H']['liveRestoring'] is None


def test_full_raw_restore_creates_editable_draft_with_all_records(data):
    from backend.api.api_match_input import _draft_response
    root = data.db.documents['inputDrafts/m_H']
    root.update(liveClosed=True, payload=None)
    raw = payload([record(f'r{i}') for i in range(955)])
    raw['status'] = 'final'
    data.read_input_state_from_raw = lambda *args: {'payload': raw, 'clientState': {'restoredFromRaw': True}}
    request = FinalizeCommandRequest(commandId='restore-full', baseRevision=0, roomEpoch=0)
    receipt = live.restore_command(data, 'm', 'H', request, 'p')
    response = _draft_response(data.get_input_draft('m', 'H'))
    assert len(response.payload.records) == 955
    assert response.revision == receipt['savedRevision']
    assert not data.db.documents['inputDrafts/m_H']['liveClosed']


def test_final_correction_access_is_read_only_and_restore_rechecks_current_level(data, monkeypatch):
    from backend.api import api_match_input as api
    from backend.system.system_firestore import CurrentUser

    data.db.documents['inputDrafts/m_H'].update(liveClosed=True, payload=None, participants={}, primaryUid=None, roomEpoch=2)
    data.db.documents['recorders/p'] = {'level': 'advanced'}
    data.db.documents['matches/m/recordings/H'] = {'status': 'final', 'recorders': {'p': {'rank': 'main'}}}
    raw = payload([record()])
    raw['status'] = 'final'
    data.read_input_state_from_raw = lambda *args: {'payload': raw, 'clientState': {'restoredFromRaw': True}}
    monkeypatch.setattr(api, 'JpdDidData', lambda: data)
    monkeypatch.setattr(api, '_publish_draft_response', lambda response: None)
    user = CurrentUser(uid='p', claims={})
    original = deepcopy(data.db.documents)

    access = api.read_correction_access('m', 'H', api.ParticipantJoinRequest(role='primary'), user)
    assert access == {'role': 'primary', 'level': 'advanced', 'control': True, 'revision': 0, 'roomEpoch': 2}
    assert data.db.documents == original

    request = api.RestoreCommandRequest(commandId='restore', baseRevision=0, roomEpoch=2, role='primary')
    data.db.documents['recorders/p']['level'] = 'basic'
    with pytest.raises(BackendError, match='authorized advanced analyst'):
        api.restore_raw_to_draft('m', 'H', user, request)
    assert data.db.documents['inputDrafts/m_H'] == original['inputDrafts/m_H']

    data.db.documents['recorders/p']['level'] = 'advanced'
    response = api.restore_raw_to_draft('m', 'H', user, request)
    assert response.participant.model_dump() == {'role': 'primary', 'level': 'advanced', 'control': True}
    assert response.payload.records[0].id == 'r'
    assert api.restore_raw_to_draft('m', 'H', user, request).savedRevision == response.savedRevision


@pytest.mark.parametrize('existing_manager', [False, True])
def test_manager_corrects_final_raw_with_original_primary_retained(data, monkeypatch, existing_manager):
    from backend.api import api_match_input as api
    from backend.system.system_firestore import CurrentUser

    root = data.db.documents['inputDrafts/m_H']
    root.update(liveClosed=True, payload=None, roomEpoch=2)
    if existing_manager:
        root['participants']['manager'] = {'role': 'manager', 'level': 'advanced'}
    data.db.documents['recorders/manager'] = {'level': 'advanced'}
    data.db.documents['matches/m/recordings/H'] = {'status': 'final', 'recorders': {'p': {'rank': 'main'}}}
    raw = payload([record()])
    raw['status'] = 'final'
    data.read_input_state_from_raw = lambda *args: {'payload': raw, 'clientState': {'restoredFromRaw': True}}
    monkeypatch.setattr(api, 'JpdDidData', lambda: data)
    monkeypatch.setattr(api, '_publish_draft_response', lambda response: None)
    user = CurrentUser(uid='manager', claims={})
    original = deepcopy(data.db.documents)

    access = api.read_correction_access('m', 'H', api.ParticipantJoinRequest(role='manager'), user)
    assert access['role'] == 'manager' and access['control'] and access['level'] == 'advanced'
    assert data.db.documents == original

    request = api.RestoreCommandRequest(commandId='manager-restore', baseRevision=0, roomEpoch=2, role='manager')
    response = api.restore_raw_to_draft('m', 'H', user, request)
    assert response.participant.model_dump() == {'role': 'manager', 'level': 'advanced', 'control': True}
    restored = data.db.documents['inputDrafts/m_H']
    assert restored['primaryUid'] is None
    assert restored['participants']['p']['role'] == 'primary'
    assert live.require_draft_writer(restored, 'manager', control=True)
    assert response.payload.records[0].id == 'r'
    assert api.restore_raw_to_draft('m', 'H', user, request).savedRevision == response.savedRevision
    assert live.finalize_command(data, 'm', 'H', api.FinalizeCommandRequest(
        commandId='manager-final', baseRevision=response.savedRevision, roomEpoch=2,
    ), 'manager', lambda _: {'status': 'ok'})['commandId'] == 'manager-final'


def test_live_manager_keeps_primary_control_and_demoted_manager_cannot_correct(data):
    data.get_recording_statuses = lambda _: {'H': None, 'A': None}
    data.db.documents['recorders/manager'] = {'level': 'advanced'}
    original = deepcopy(data.db.documents['inputDrafts/m_H'])
    resolved = data.resolve_input_draft_participant('m', 'H', original, user_id='manager', role='manager')
    assert resolved['primaryUid'] == 'p'
    with pytest.raises(BackendError):
        live.require_draft_writer(resolved, 'manager', control=True)

    data.db.documents['recorders/manager']['level'] = 'basic'
    with pytest.raises(BackendError) as caught:
        data.resolve_input_draft_participant('m', 'H', resolved, user_id='manager', role='manager', correction=True)
    assert caught.value.code == 'manager_requires_advanced'


@pytest.mark.parametrize('half', ['ready', 'H1', 'H2_done', 'final'])
@pytest.mark.parametrize('raw_status', [None, 'final'])
def test_correction_draft_never_reopens_final_raw_on_schedule(data, half, raw_status):
    del data.sync_input_summary_from_draft
    if raw_status:
        data.db.documents['matches/m/recordings/H'] = {'status': raw_status}
    updates = []
    data._update_input_summary_side = lambda *args, **kwargs: updates.append(kwargs)
    draft = {'sharedState': {'halfStatus': half}, 'participants': {'manager': {'role': 'manager'}}}
    data.sync_input_summary_from_draft('m', 'H', draft)
    state = updates[0]['input_state']
    assert state['rawStatus'] == raw_status
    assert state['lifecycleStatus'] == ('final' if raw_status == 'final' else half)
    assert state['completed'] == (raw_status == 'final' or half == 'final')
    assert state['participants'][0]['role'] == 'manager'
    assert draft['sharedState']['halfStatus'] == half


def test_final_bootstrap_ignores_old_summary_that_was_overwritten_by_correction(data):
    from types import SimpleNamespace
    match = SimpleNamespace(homeTeamId='home', awayTeamId='away', leagueId='EPL', seasonId='20242025',
                            round=36, date='2025.05.11', kickoffTime='14:15', stadiumId=None, matchType='league',
                            score=SimpleNamespace(home=1, away=3))
    data.get_match = lambda _: match
    data.db.documents['matches/m/recordings/H'] = {'status': 'final', 'fieldSide': 'left'}
    data.db.documents['matches/m/inputSummaries/current'] = {'inputStatus': {
        'H': {'rawStatus': None, 'completed': False, 'lifecycleStatus': 'H1'},
        'A': {'rawStatus': 'final', 'completed': True, 'lifecycleStatus': 'final'},
    }}
    data._get_or_create_input_squads_snapshot = lambda *args: ({'H': [], 'A': []}, True, {})
    data._final_lobby_session_from_snapshot = lambda *args: {'status': 'ok', 'gmId': 'm', 'side': 'H'}
    result = data.build_input_bootstrap('m', 'H')
    assert result['inputStatus']['H']['rawStatus'] == 'final'
    assert result['inputStatus']['H']['lifecycleStatus'] == 'final'
    assert result['inputStatus']['H']['completed']
    assert result['inputSetup'] == {'H': None, 'A': None}
    assert result['score'] == {'home': 1, 'away': 3}


def test_summary_refresh_keeps_final_raw_done_while_preserving_manager_roster(data):
    from types import SimpleNamespace
    match = SimpleNamespace(homeTeamId='home', awayTeamId='away', leagueId='EPL', seasonId='20242025',
                            round=36, date='2025.05.11', kickoffTime='14:15', stadiumId=None, score=SimpleNamespace(home=0, away=2))
    data.get_documents_by_ids = lambda *args: {}
    data.get_recording_heads_many = lambda *args: {'m': {'H': {'status': 'final'}, 'A': {'status': 'final'}}}
    data.get_input_draft_participants_many = lambda *args: {'m': {'H': {'status': 'H1', 'participants': [{'uid': 'p', 'role': 'manager'}]}, 'A': {}}}
    result = data.refresh_input_summary('m', match)
    assert result['inputStatus']['H']['lifecycleStatus'] == 'final'
    assert result['inputStatus']['H']['completed']
    assert result['collaboration']['H']['participants'][0]['role'] == 'manager'


def test_basic_participant_cannot_claim_advanced_final_authority(data):
    data.db.documents['inputDrafts/m_H']['participants']['p']['level'] = 'basic'
    with pytest.raises(BackendError) as caught:
        live.execute_command(data, 'm', 'H', 'draft', command(), 'p')
    assert caught.value.code == 'recorder_level_mismatch'


class SDKTransport:
    """Only the RPC boundary is replaced; references/queries/transactions are real SDK objects."""
    def __init__(self, client, documents):
        self.client = client
        self.prefix = f'projects/{client.project}/databases/(default)/documents/'
        self.documents = deepcopy(documents)
        self.reads = []
        self.queries = []
        self.read_calls = 0
        self.commits = 0
        self.transaction_modes = []

    def begin_transaction(self, **kwargs):
        from google.cloud.firestore_v1.types import BeginTransactionResponse
        options = kwargs['request']['options']
        self.transaction_modes.append(options._pb.WhichOneof('mode') if options is not None else 'read_write')
        return BeginTransactionResponse(transaction=b'sdk-test')

    def rollback(self, **kwargs):
        pass

    def _document(self, path, values):
        from google.cloud.firestore_v1 import _helpers
        from google.cloud.firestore_v1.types import Document
        return Document(name=self.prefix + path, fields=_helpers.encode_dict(values))

    def batch_get_documents(self, request, **kwargs):
        from google.cloud.firestore_v1.types import BatchGetDocumentsResponse
        self.read_calls += 1
        self.reads.extend(request['documents'])
        for name in request['documents']:
            path = name.removeprefix(self.prefix)
            if path in self.documents:
                yield BatchGetDocumentsResponse(found=self._document(path, self.documents[path]))
            else:
                yield BatchGetDocumentsResponse(missing=name)

    def run_query(self, request, **kwargs):
        from google.cloud.firestore_v1.types import RunQueryResponse
        parent = request['parent'].removeprefix(self.prefix.rstrip('/')).strip('/')
        collection_id = request['structured_query'].from_[0].collection_id
        collection_path = f'{parent}/{collection_id}' if parent else collection_id
        self.queries.append(collection_path)
        for path, values in self.documents.items():
            if path.rsplit('/', 1)[0] == collection_path:
                yield RunQueryResponse(document=self._document(path, values))

    def commit(self, request, **kwargs):
        from google.cloud.firestore_v1 import _helpers
        from google.cloud.firestore_v1.types import CommitResponse
        self.commits += 1
        for write in request['writes']:
            path = write.update.name.removeprefix(self.prefix)
            self.documents[path] = _helpers.decode_dict(write.update.fields, self.client)
        return CommitResponse()


@pytest.fixture
def sdk_data():
    from google.auth.credentials import AnonymousCredentials
    from google.cloud.firestore_v1 import Client
    client = Client(project='live-room-sdk-tests', credentials=AnonymousCredentials())
    transport = SDKTransport(client, {'inputDrafts/m_H': {'gmId': 'm', 'side': 'H', 'revision': 0,
        'primaryUid': 'p', 'participants': {'p': {'role': 'primary'}}, 'payload': payload()},
        'inputDrafts/m_H/records/r': record()})
    client._firestore_api_internal = transport
    result = object.__new__(JpdDidData)
    result.db = client
    result.sync_input_summary_from_draft = lambda *args, **kwargs: None
    yield result
    client.close()


def test_real_sdk_snapshot_reads_nested_collections_without_collection_path(sdk_data):
    assert not hasattr(sdk_data.db.collection('inputDrafts'), 'path')
    assert not hasattr(sdk_data.db.collection('inputDrafts').document('m_H').collection('records'), 'path')
    draft = sdk_data.get_input_draft('m', 'H')
    assert draft['payload']['records'][0]['id'] == 'r'
    assert draft['payload']['cards'] == []
    assert sdk_data.db._firestore_api_internal.transaction_modes == ['read_only']


def test_snapshot_read_abort_restarts_the_entire_read_only_snapshot(sdk_data, monkeypatch):
    from google.api_core.exceptions import Aborted
    rpc = sdk_data.db._firestore_api_internal
    run_query = rpc.run_query
    aborted = False
    def contended(request, **kwargs):
        nonlocal aborted
        if request['structured_query'].from_[0].collection_id == 'cards' and not aborted:
            aborted = True
            rpc.documents['inputDrafts/m_H']['revision'] = 7
            rpc.documents['inputDrafts/m_H/records/r']['playerId'] = 'new'
            raise Aborted('contention while streaming cards')
        return run_query(request, **kwargs)
    monkeypatch.setattr(rpc, 'run_query', contended)
    monkeypatch.setattr(live.time, 'sleep', lambda _: None)
    draft = sdk_data.get_input_draft('m', 'H')
    assert draft['revision'] == 7
    assert draft['payload']['records'][0]['playerId'] == 'new'
    assert rpc.transaction_modes == ['read_only', 'read_only']
    assert rpc.queries.count('inputDrafts/m_H/records') == 2


def test_repeated_read_abort_returns_retryable_503_without_writes(sdk_data, monkeypatch):
    from google.api_core.exceptions import Aborted
    rpc = sdk_data.db._firestore_api_internal
    original = deepcopy(rpc.documents)
    def contended(*args, **kwargs):
        raise Aborted('contention')
    delays = []
    monkeypatch.setattr(rpc, 'run_query', contended)
    monkeypatch.setattr(live.time, 'sleep', delays.append)
    with pytest.raises(BackendError) as error:
        sdk_data.get_input_draft('m', 'H')
    assert error.value.code == 'draft_snapshot_busy'
    assert error.value.status_code == 503
    assert rpc.transaction_modes == ['read_only'] * 3
    assert delays == [0.05, 0.1]
    assert rpc.documents == original


def test_snapshot_permission_failure_is_not_retried(sdk_data, monkeypatch):
    from google.api_core.exceptions import PermissionDenied
    rpc = sdk_data.db._firestore_api_internal
    def forbidden(*args, **kwargs):
        raise PermissionDenied('permission')
    monkeypatch.setattr(rpc, 'run_query', forbidden)
    with pytest.raises(PermissionDenied):
        sdk_data.get_input_draft('m', 'H')
    assert rpc.transaction_modes == ['read_only']


def test_real_sdk_command_transactions_merge_events_and_deduplicate(sdk_data):
    first = command('sdk-act', [record(player='edited')])
    receipt = live.execute_command(sdk_data, 'm', 'H', 'draft', first, 'p')
    assert live.execute_command(sdk_data, 'm', 'H', 'draft', first, 'p') == receipt
    card = {'id': 'card', 'half': 'H1', 'halfSeconds': 1, 'playerId': 'one', 'card': 'Y'}
    live.execute_command(sdk_data, 'm', 'H', 'draft', command('sdk-card', scope='cards', cards=[card], base=1), 'p')
    setup = InputSetupWriteRequest(commandId='sdk-sub', baseRevision=2, roomEpoch=0, payload=payload(),
        clientState={'subs': [{'id': 's', 'half': 'H1', 'seconds': 2, 'outPlayer': 'one', 'inPlayer': 'two'}]}, syncScope='substitutions')
    live.execute_command(sdk_data, 'm', 'H', 'setup', setup, 'p')
    draft = sdk_data.get_input_draft('m', 'H')
    assert draft['revision'] == 3
    assert draft['payload']['records'][0]['playerId'] == 'edited'
    assert draft['payload']['cards'][0]['id'] == 'card'
    assert draft['_liveSetup']['subs'][0]['id'] == 's'


def test_halftime_setup_submit_restores_lineup_and_subs_without_changing_raw(sdk_data):
    rpc = sdk_data.db._firestore_api_internal
    raw_path = 'matches/m/recordings/H'
    rpc.documents[raw_path] = {'status': 'H1_done', 'lineup': {'one': {'type': 'START'}}, 'marker': 'published'}
    raw_before = deepcopy(rpc.documents[raw_path])
    root = rpc.documents['inputDrafts/m_H']
    root.update(status='H1_done', sharedState={'halfStatus': 'H1_done', 'h1Seconds': 2700})
    root['payload']['status'] = 'H1_done'
    # TeamSelection submits the swapped lineup and its substitution history together.
    lineup = [{'playerId': 'one', 'slot': 'b0', 'type': 'BENCH', 'order': 1, 'no': '10', 'name': 'One', 'pos': 'FW'},
              {'playerId': 'two', 'slot': 'o0', 'type': 'START', 'order': 1, 'no': '20', 'name': 'Two', 'pos': 'FW'}]
    sub = {'id': 'halftime-sub', 'half': 'H2', 'seconds': 1, 'outPlayer': 'one', 'inPlayer': 'two'}
    request = InputSetupWriteRequest(commandId='halftime-submit', baseRevision=0, roomEpoch=0,
        payload={**payload(), 'status': 'H1_done', 'lineup': lineup},
        clientState={'side': 'left', 'subs': [sub]}, syncScope='setup')
    receipt = live.execute_command(sdk_data, 'm', 'H', 'setup', request, 'p')
    assert live.execute_command(sdk_data, 'm', 'H', 'setup', request, 'p') == receipt
    heads, setups = live.read_lobby_snapshot(sdk_data, 'm')
    assert heads['H']['status'] == 'H1_done'
    assert setups['H']['lineupIsBaseline'] is True
    assert {row['playerId']: row['slot'] for row in setups['H']['lineup']} == {'one': 'o0', 'two': 'b0'}
    assert setups['H']['lineupIsBaseline'] is True
    assert setups['H']['subs'] == [sub]
    restored = sdk_data.get_input_draft('m', 'H')
    assert restored['_liveSetup']['subs'] == [sub]
    assert restored['payload']['records'][0]['id'] == 'r'
    assert rpc.documents[raw_path] == raw_before


def test_empty_legacy_base_does_not_hide_saved_players():
    lineup = [{'playerId': 'starter', 'slot': 'gk', 'type': 'START', 'order': 1},
              {'playerId': 'bench', 'slot': 'b0', 'type': 'BENCH', 'order': 1}]
    setup = JpdDidData._normalise_input_setup({'formationKey': '4-3-3', 'lineup': lineup, 'baseLineup': []})
    assert setup['lineup'] == lineup
    assert setup['lineupIsBaseline'] is False


def test_populated_base_remains_authoritative_for_substitution_replay():
    base = [{'playerId': 'starter', 'type': 'START', 'slot': 'gk'}]
    setup = JpdDidData._normalise_input_setup({'formationKey': '4-3-3', 'lineup': [], 'baseLineup': base})
    assert setup['lineup'] == base
    assert setup['lineupIsBaseline'] is True


@pytest.mark.parametrize('history_size', [1, 1000])
def test_modern_ack_reads_only_changed_event_and_never_scans_history(sdk_data, history_size):
    from backend.api.api_match_input import _command_ack
    rpc = sdk_data.db._firestore_api_internal
    for index in range(history_size):
        rpc.documents[f'inputDrafts/m_H/records/history-{index}'] = record(f'history-{index}')
    receipt = live.execute_command(sdk_data, 'm', 'H', 'draft', command('small-ack', [record(player='edited')]), 'p')
    ack = _command_ack('m', 'H', receipt).model_dump(mode='json')
    assert rpc.queries == []
    assert len(rpc.reads) == 3  # receipt, root, affected record; independent of history size
    assert len(ack['event']['records']) == 1
    assert 'payload' not in ack and 'clientState' not in ack
    assert rpc.documents['inputDrafts/m_H']['lastEvent'] == receipt['event']
    assert live.execute_command(sdk_data, 'm', 'H', 'draft', command('small-ack', [record(player='edited')]), 'p') == receipt


def test_card_and_substitution_ack_do_not_query_existing_event_tables(sdk_data):
    rpc = sdk_data.db._firestore_api_internal
    card = {'id': 'card', 'half': 'H1', 'halfSeconds': 1, 'playerId': 'one', 'card': 'Y'}
    ack = live.execute_command(sdk_data, 'm', 'H', 'draft', command('card', scope='cards', cards=[card]), 'p')
    assert [item['id'] for item in ack['event']['cards']] == ['card']
    request = InputSetupWriteRequest(commandId='sub', baseRevision=1, roomEpoch=0, payload=payload(),
        clientState={'subs': [{'id': 's', 'half': 'H1', 'seconds': 2, 'outPlayer': 'one', 'inPlayer': 'two'}]}, syncScope='substitutions')
    ack = live.execute_command(sdk_data, 'm', 'H', 'setup', request, 'p')
    assert [item['id'] for item in ack['event']['subs']] == ['s']
    assert rpc.queries == []


def test_entry_draft_skips_setup_already_fetched_by_parallel_entry(sdk_data):
    rpc = sdk_data.db._firestore_api_internal
    draft = sdk_data.get_input_draft('m', 'H', include_setup=False)
    assert '_liveSetup' not in draft
    assert set(rpc.queries) == {'inputDrafts/m_H/records', 'inputDrafts/m_H/cards'}


def test_fifty_acts_use_three_bulk_reads_and_commits_with_original_receipts(sdk_data):
    rpc = sdk_data.db._firestore_api_internal
    requests = [('draft', command(f'c{i}', [record(f'r{i}')], scope='records')) for i in range(50)]
    for start in range(0, 50, 20):
        response = live.execute_batch(sdk_data, 'm', 'H', requests[start:start + 20], 'p')
        assert all(item['status'] == 'ack' for item in response['results'])
    assert rpc.read_calls == 3
    assert rpc.commits == 3
    assert rpc.queries == []
    assert rpc.documents['inputDrafts/m_H']['revision'] == 50
    assert all(f'inputDrafts/m_H/records/r{i}' in rpc.documents for i in range(50))
    retry = live.execute_batch(sdk_data, 'm', 'H', requests[:20], 'p')
    assert [item['savedRevision'] for item in retry['results']] == list(range(1, 21))
    assert retry['event'] is None
    assert rpc.documents['inputDrafts/m_H']['revision'] == 50


def test_batch_preserves_create_player_edit_delete_order_and_event_revisions(data, monkeypatch):
    monkeypatch.setattr(live, '_queue_summary', lambda *args: None)
    requests = [('draft', command('create', [record('same')], scope='records')),
                ('draft', command('player', [record('same', player='two')], scope='records')),
                ('draft', command('delete', scope='records', deletedRecordIds=['same']))]
    response = live.execute_batch(data, 'm', 'H', requests, 'p')
    assert [item['savedRevision'] for item in response['results']] == [1, 2, 3]
    assert response['event']['events'][0]['records'][0]['playerId'] == 'one'
    assert response['event']['events'][1]['records'][0]['playerId'] == 'two'
    assert response['event']['events'][2]['deletedRecordIds'] == ['same']
    assert data.get_input_draft('m', 'H')['payload']['records'] == []
    assert data.db.documents['inputDrafts/m_H/records/same']['commandRevision'] == 3


def test_batch_concurrent_edits_and_unrelated_act_and_card_all_continue(data, monkeypatch):
    monkeypatch.setattr(live, '_queue_summary', lambda *args: None)
    live.execute_command(data, 'm', 'H', 'draft', command('peer', [record('same')], scope='records'), 'a')
    card = {'id': 'card', 'half': 'H1', 'halfSeconds': 1, 'playerId': 'one', 'card': 'Y'}
    response = live.execute_batch(data, 'm', 'H', [
        ('draft', command('conflict', [record('same', player='two')], scope='records')),
        ('draft', command('dependent', [record('same', player='three')], scope='records')),
        ('draft', command('independent', [record('new')], scope='records')),
        ('draft', command('card', scope='cards', cards=[card])),
    ], 'p')
    assert [item.get('code', item['status']) for item in response['results']] == ['ack', 'ack', 'ack', 'ack']
    assert set(item['id'] for item in data.get_input_draft('m', 'H')['payload']['records']) == {'same', 'new'}
    assert len(response['event']['events']) == 4
    assert response['event']['events'][2]['records'][0]['id'] == 'new'
    assert 'records' not in response['event']['events'][3]


def edit(at, device='device-one', sequence=1, before=None):
    return {'changedAtMs': at, 'deviceId': device, 'sequence': sequence, 'before': before or {}}


def test_late_offline_edit_is_acknowledged_with_newer_server_record(data):
    live.execute_command(data, 'm', 'H', 'draft', command('new', [record(player='new')], scope='records', edit=edit(300)), 'p')
    older = command('old', [record(player='old')], scope='records', edit=edit(100, 'offline'))
    receipt = live.execute_command(data, 'm', 'H', 'draft', older, 'a')
    assert receipt['event']['records'][0]['playerId'] == 'new'
    assert receipt['savedRevision'] == 2
    assert live.execute_command(data, 'm', 'H', 'draft', older, 'a') == receipt


@pytest.mark.parametrize('reverse', [False, True])
def test_independent_fields_of_same_record_merge_in_any_delivery_order(data, reverse):
    original = record()
    live.execute_command(data, 'm', 'H', 'draft', command('initial', [original], scope='records', edit=edit(100)), 'p')
    edits = [('player', {**original, 'playerId': 'two'}, 200, 'p'), ('area', {**original, 'area': 8}, 300, 'a')]
    for key, row, at, uid in reversed(edits) if reverse else edits:
        live.execute_command(data, 'm', 'H', 'draft', command(key, [row], scope='records',
            edit=edit(at, key, before={'record:r': original})), uid)
    stored = data.get_input_draft('m', 'H')['payload']['records'][0]
    assert (stored['playerId'], stored['area']) == ('two', 8)


def test_equal_times_use_device_sequence_then_first_server_admission(data):
    live.execute_command(data, 'm', 'H', 'draft', command('second', [record(player='two')], scope='records', edit=edit(100, sequence=2)), 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('first', [record(player='one')], scope='records', edit=edit(100, sequence=1)), 'p')
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == 'two'
    peer = command('peer', [record(player='peer')], scope='records', edit=edit(100, 'other-device'))
    receipt = live.execute_command(data, 'm', 'H', 'draft', peer, 'a')
    assert receipt['event']['records'][0]['playerId'] == 'peer'
    live.execute_command(data, 'm', 'H', 'draft', command('later', [record(player='later')], scope='records', edit=edit(100, 'third-device')), 'p')
    assert live.execute_command(data, 'm', 'H', 'draft', peer, 'a') == receipt
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == 'later'


def test_equal_time_older_device_sequence_stays_old_across_peer_write(data):
    for key, player, device, sequence, uid in [('a2', 'a2', 'a', 2, 'p'), ('b', 'b', 'b', 1, 'a'), ('a1', 'a1', 'a', 1, 'p')]:
        live.execute_command(data, 'm', 'H', 'draft', command(key, [record(player=player)], scope='records', edit=edit(100, device, sequence)), uid)
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == 'b'


def test_ordered_sdk_edits_keep_point_reads_and_hide_merge_metadata(sdk_data):
    rpc = sdk_data.db._firestore_api_internal
    for key, at in [('new', 300), ('late', 100)]:
        receipt = live.execute_command(sdk_data, 'm', 'H', 'draft', command(key, [record(player=key)], scope='records', edit=edit(at)), 'p')
    assert receipt['event']['records'][0]['playerId'] == 'new'
    assert '_editVersions' not in receipt['event']['records'][0]
    assert rpc.queries == []
    assert rpc.read_calls == 6


def test_late_state_cannot_rewind_clock_or_reopen_finished_half(data):
    newer = command('new-state', scope='state', edit=edit(300))
    newer.payload.status = 'H1_done'
    newer.clientState = {'seconds': 2700, 'clockStartedAt': None, 'h1Seconds': 2700}
    live.execute_command(data, 'm', 'H', 'draft', newer, 'p')
    for key, at in [('old-state', 100), ('wrong-reopen', 400)]:
        live.execute_command(data, 'm', 'H', 'draft', command(key, scope='state', edit=edit(at)), 'p')
    shared = data.db.documents['inputDrafts/m_H']['sharedState']
    assert shared['halfStatus'] == 'H1_done'
    assert shared['seconds'] == 2700


def test_newer_time_does_not_grant_assistant_setup_or_state_authority(data):
    with pytest.raises(BackendError) as caught:
        live.execute_command(data, 'm', 'H', 'draft', command('state', scope='state', edit=edit(999999)), 'a')
    assert caught.value.code == 'primary_required'
    setup = InputSetupWriteRequest(commandId='setup', baseRevision=0, roomEpoch=0, payload=payload(), clientState={}, edit=edit(999999))
    with pytest.raises(BackendError) as caught:
        live.execute_command(data, 'm', 'H', 'setup', setup, 'a')
    assert caught.value.code == 'primary_required'


@pytest.mark.parametrize('kind,scope,uid,code', [
    ('draft', 'state', 'a', 'primary_required'),
    ('draft', 'checkpoint', 'a', 'primary_required'),
    ('draft', 'records', 'unjoined', 'participant_required'),
    ('setup', 'setup', 'a', 'primary_required'),
    ('setup', 'substitutions', 'unjoined', 'participant_required'),
])
def test_legacy_api_cannot_bypass_participant_or_primary_checks(data, monkeypatch, kind, scope, uid, code):
    from backend.api import api_match_input as api
    from backend.system.system_firestore import CurrentUser
    before = deepcopy(data.db.documents)
    monkeypatch.setattr(api, 'JpdDidData', lambda: data)
    data.get_match = lambda *_: None
    data.get_input_draft = lambda *_: deepcopy(data.db.documents['inputDrafts/m_H'])
    data.save_input_draft = lambda *args, **kwargs: pytest.fail('rejected mutation must never write')
    data.save_input_setup = lambda *args, **kwargs: pytest.fail('rejected mutation must never write')
    user = CurrentUser(uid=uid, claims={})
    request = (command(scope=scope) if kind == 'draft' else InputSetupWriteRequest(payload=payload(), clientState={}, syncScope=scope))
    request = request.model_copy(update={'commandId': None})
    with pytest.raises(BackendError) as caught:
        (api._save_draft_mutation if kind == 'draft' else api._save_setup_mutation)('m', 'H', request, user)
    assert caught.value.code == code
    assert data.db.documents == before


def test_participant_role_alone_never_grants_lifecycle_control(data):
    current = data.db.documents['inputDrafts/m_H']
    current['participants']['a']['role'] = 'primary'
    with pytest.raises(BackendError) as caught:
        live.require_draft_writer(current, 'a', control=True)
    assert caught.value.code == 'primary_required'


def test_late_delete_or_edit_does_not_remove_or_resurrect_newer_record(data):
    live.execute_command(data, 'm', 'H', 'draft', command('new', [record()], scope='records', edit=edit(300)), 'p')
    receipt = live.execute_command(data, 'm', 'H', 'draft', command('old-delete', scope='records', deletedRecordIds=['r'], edit=edit(200)), 'a')
    assert receipt['event']['records'][0]['id'] == 'r'
    live.execute_command(data, 'm', 'H', 'draft', command('new-delete', scope='records', deletedRecordIds=['r'], edit=edit(400)), 'p')
    receipt = live.execute_command(data, 'm', 'H', 'draft', command('old-edit', [record()], scope='records', edit=edit(350)), 'a')
    assert receipt['event']['deletedRecordIds'] == ['r']
    assert data.get_input_draft('m', 'H')['payload']['records'] == []


@pytest.mark.parametrize('at', [200, 300, 400, 10000])
def test_deleted_act_is_not_restored_by_any_ordinary_save(data, at):
    original = record()
    live.execute_command(data, 'm', 'H', 'draft', command('create', [original], scope='records', edit=edit(100)), 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('delete', scope='records', deletedRecordIds=['r'], edit=edit(300)), 'p')
    receipt = live.execute_command(data, 'm', 'H', 'draft', command('echo', [original], scope='records',
        edit=edit(at, before={'record:r': original})), 'a')
    assert receipt['event']['deletedRecordIds'] == ['r']
    assert data.get_input_draft('m', 'H')['payload']['records'] == []
    assert data.db.documents['inputDrafts/m_H/records/r']['deleted'] is True


def test_new_act_id_remains_editable_after_deleting_a_previous_act(data):
    original = record()
    live.execute_command(data, 'm', 'H', 'draft', command('create', [original], scope='records', edit=edit(100)), 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('delete', scope='records', deletedRecordIds=['r'], edit=edit(300)), 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('new-act', [record('replacement', player='new')], scope='records',
        edit=edit(500)), 'p')
    receipt = live.execute_command(data, 'm', 'H', 'draft', command('late', [record(player='late')], scope='records', edit=edit(400)), 'a')
    assert receipt['event']['deletedRecordIds'] == ['r']
    assert data.get_input_draft('m', 'H')['payload']['records'][0]['playerId'] == 'new'


def test_snapshot_explicitly_reports_deleted_acts_for_reconnect(data):
    from backend.api.api_match_input import _draft_response
    live.execute_command(data, 'm', 'H', 'draft', command('create', [record()], scope='records'), 'p')
    live.execute_command(data, 'm', 'H', 'draft', command('delete', scope='records', deletedRecordIds=['r']), 'p')
    response = _draft_response(data.get_input_draft('m', 'H'))
    assert response.payload.records == []
    assert response.deletedRecordIds == ['r']


@pytest.mark.parametrize('kind', ['cards', 'substitutions'])
def test_deleted_card_or_substitution_is_not_restored_by_a_newer_save(data, kind):
    row = ({'id': 'event', 'half': 'H2', 'halfSeconds': 1, 'playerId': 'one', 'card': 'Y'}
           if kind == 'cards' else {'id': 'event', 'half': 'H2', 'seconds': 1, 'outPlayer': 'one', 'inPlayer': 'two'})
    def request(key, rows, at, deleted=False):
        if kind == 'cards':
            return command(key, scope='cards', cards=rows, deletedCardIds=['event'] if deleted else [], edit=edit(at))
        return InputSetupWriteRequest(commandId=key, baseRevision=0, roomEpoch=0, payload=payload(),
            clientState={'subs': rows}, syncScope='substitutions', deletedSubIds=['event'] if deleted else [], edit=edit(at))
    command_kind = 'draft' if kind == 'cards' else 'setup'
    live.execute_command(data, 'm', 'H', command_kind, request('create', [row], 100), 'p')
    live.execute_command(data, 'm', 'H', command_kind, request('delete', [], 200, True), 'p')
    result = live.execute_command(data, 'm', 'H', command_kind, request('echo', [row], 300), 'a')
    field = 'deletedCardIds' if kind == 'cards' else 'deletedSubIds'
    assert result['event'][field] == ['event']
    assert data.db.documents[f'inputDrafts/m_H/{kind}/event']['deleted'] is True
    draft = data.get_input_draft('m', 'H')
    if kind == 'cards':
        from backend.api.api_match_input import _draft_response
        assert _draft_response(draft).deletedCardIds == ['event']
        assert draft['payload']['cards'] == []
    else:
        root = data._input_setup_reference('m', 'H')
        setup = data._with_input_setup_subs(root, data._normalise_input_setup(root.get().to_dict()['setup']))
        assert setup['subs'] == []
        assert setup['deletedSubIds'] == ['event']


def test_batch_delete_cannot_be_undone_by_a_following_stale_save(data):
    live.execute_command(data, 'm', 'H', 'draft', command('create', [record()], scope='records', edit=edit(100)), 'p')
    result = live.execute_batch(data, 'm', 'H', [
        ('draft', command('delete', scope='records', deletedRecordIds=['r'], edit=edit(200))),
        ('draft', command('echo', [record()], scope='records', edit=edit(300))),
        ('draft', command('other', [record('other')], scope='records', edit=edit(400))),
    ], 'p')
    assert all(item['status'] == 'ack' for item in result['results'])
    assert [row['id'] for row in data.get_input_draft('m', 'H')['payload']['records']] == ['other']


def test_full_setup_keeps_substitution_out_of_baseline_and_delete_restores_starter(data):
    before = [
        {'playerId': 'starter', 'slot': 'o0', 'order': 1, 'type': 'START', 'name': 'Starter', 'no': '8', 'pos': 'MF'},
        {'playerId': 'bench', 'slot': 'b0', 'order': 1, 'type': 'BENCH', 'name': 'Bench', 'no': '20', 'pos': 'MF'},
    ]
    sub = {'id': 'half-time', 'half': 'H2', 'seconds': 1, 'outPlayer': 'starter', 'inPlayer': 'bench'}
    initial = payload()
    initial['lineup'] = before
    live.execute_command(data, 'm', 'H', 'setup', InputSetupWriteRequest(
        commandId='initial', baseRevision=0, roomEpoch=0, payload=initial, clientState={'subs': []}), 'p')
    applied = payload()
    applied['lineup'] = [dict(before[0], slot='b0', type='BENCH'), dict(before[1], slot='o0', type='START')]
    live.execute_command(data, 'm', 'H', 'setup', InputSetupWriteRequest(
        commandId='lobby-submit', baseRevision=1, roomEpoch=0, payload=applied, clientState={'subs': [sub]}), 'p')
    reference = data._input_setup_reference('m', 'H')
    def setup():
        return data._with_input_setup_subs(reference, data._normalise_input_setup(reference.get().to_dict()['setup']))
    assert {row['playerId']: row['slot'] for row in setup()['lineup']} == {'starter': 'o0', 'bench': 'b0'}
    assert {row['playerId']: row['name'] for row in setup()['lineup']} == {'starter': 'Starter', 'bench': 'Bench'}
    assert setup()['subs'] == [sub]
    live.execute_command(data, 'm', 'H', 'setup', InputSetupWriteRequest(
        commandId='input-delete', baseRevision=2, roomEpoch=0, payload=initial,
        clientState={'subs': []}, deletedSubIds=[sub['id']], syncScope='substitutions'), 'p')
    assert setup()['subs'] == []
    assert {row['playerId']: row['slot'] for row in setup()['lineup']} == {'starter': 'o0', 'bench': 'b0'}
    # A stale lobby's full configuration still needs its history to reconstruct
    # the baseline, but must never recreate the deleted substitution itself.
    live.execute_command(data, 'm', 'H', 'setup', InputSetupWriteRequest(
        commandId='stale-lobby-submit', baseRevision=3, roomEpoch=0, payload=applied,
        clientState={'subs': [sub]}), 'p')
    assert setup()['subs'] == []
    assert {row['playerId']: row['slot'] for row in setup()['lineup']} == {'starter': 'o0', 'bench': 'b0'}


def test_baseline_normalization_does_not_swap_an_unapplied_substitution():
    lineup = [{'playerId': 'starter', 'slot': 'o0', 'type': 'START'},
              {'playerId': 'bench', 'slot': 'b0', 'type': 'BENCH'}]
    sub = {'half': 'H2', 'seconds': 1, 'outPlayer': 'starter', 'inPlayer': 'bench'}
    first = JpdDidData._lineup_before_substitutions(lineup, [sub])
    assert first == JpdDidData._lineup_before_substitutions(first, [sub])
    assert first[0]['playerId'] == 'starter' and first[0]['slot'] == 'o0'


def test_baseline_normalization_reverses_a_chain_without_mixing_player_profiles():
    lineup = [{'playerId': 'a', 'slot': 'b0', 'type': 'BENCH', 'name': 'A'},
              {'playerId': 'b', 'slot': 'b1', 'type': 'BENCH', 'name': 'B'},
              {'playerId': 'c', 'slot': 'o0', 'type': 'START', 'name': 'C'}]
    subs = [{'id': 'one', 'half': 'H2', 'seconds': 1, 'outPlayer': 'a', 'inPlayer': 'b'},
            {'id': 'two', 'half': 'H2', 'seconds': 60, 'outPlayer': 'b', 'inPlayer': 'c'}]
    restored = JpdDidData._lineup_before_substitutions(lineup, subs)
    assert {row['playerId']: row['slot'] for row in restored} == {'a': 'o0', 'b': 'b0', 'c': 'b1'}
    assert {row['playerId']: row['name'] for row in restored} == {'a': 'A', 'b': 'B', 'c': 'C'}


def test_late_setup_preserves_newer_formation_and_saved_baseline(data):
    for key, at, formation in [('new', 300, '4-3-3'), ('old', 100, '4-4-2')]:
        values = payload()
        values['formationKey'] = formation
        request = InputSetupWriteRequest(commandId=key, baseRevision=0, roomEpoch=0, payload=values, clientState={}, edit=edit(at))
        live.execute_command(data, 'm', 'H', 'setup', request, 'p')
    setup = data.db.documents['inputDrafts/m_H']['setup']
    assert setup['formationKey'] == '4-3-3'
    assert setup['baseLineup'] == []


def test_failed_batch_commit_persists_no_partial_events_or_receipts(data):
    data.db.fail_commit = True
    with pytest.raises(RuntimeError):
        live.execute_batch(data, 'm', 'H', [('draft', command('one', [record('one')], scope='records')),
                                         ('draft', command('two', [record('two')], scope='records'))], 'p')
    assert data.db.documents['inputDrafts/m_H']['revision'] == 0
    assert len(data.db.documents) == 1


def test_batch_mixed_card_and_substitution_preserves_each_receipt(sdk_data):
    card = {'id': 'card', 'half': 'H1', 'halfSeconds': 1, 'playerId': 'one', 'card': 'Y'}
    sub = InputSetupWriteRequest(commandId='sub', baseRevision=0, roomEpoch=0, payload=payload(),
        clientState={'subs': [{'id': 's', 'half': 'H1', 'seconds': 2, 'outPlayer': 'one', 'inPlayer': 'two'}]}, syncScope='substitutions')
    response = live.execute_batch(sdk_data, 'm', 'H', [('draft', command('act', [record('new')], scope='records')),
        ('draft', command('card', scope='cards', cards=[card])), ('setup', sub)], 'p')
    assert [item['savedRevision'] for item in response['results']] == [1, 2, 3]
    assert sdk_data.db._firestore_api_internal.commits == 1
    draft = sdk_data.get_input_draft('m', 'H')
    assert len(draft['payload']['cards']) == 1
    assert len(draft['_liveSetup']['subs']) == 1


def test_batch_api_uses_one_match_check_and_returns_individual_durable_acks(sdk_data, monkeypatch):
    from backend.api import api_match_input as api
    from backend.system.system_firestore import CurrentUser
    checked = []
    sdk_data.get_match = lambda gm_id: checked.append(gm_id) or object()
    monkeypatch.setattr(api, 'JpdDidData', lambda: sdk_data)
    request = api.BatchWriteRequest(commands=[{'kind': 'draft', 'request': command(f'c{i}', [record(f'r{i}')], scope='records').model_dump(mode='json')} for i in range(20)])
    result = api._save_batch_mutation('m', 'H', request, CurrentUser(uid='p', claims={}))
    assert checked == ['m']
    assert [item['savedRevision'] for item in result['results']] == list(range(1, 21))
    assert result['event']['revision'] == 20
    assert sdk_data.db._firestore_api_internal.commits == 1



def test_kpi_halves_share_one_records_only_snapshot_per_team(sdk_data):
    from backend.system.system_firestore import NotFoundError
    rpc = sdk_data.db._firestore_api_internal
    rpc.documents['inputDrafts/m_A'] = {'gmId': 'm', 'side': 'A', 'payload': {**payload(), 'side': 'A'}}
    rpc.documents['inputDrafts/m_H/records/h2'] = {**record('h2'), 'half': 'H2', 'act': 'SH', 'res': 'GOAL', 'isShot': True}
    def no_raw(*args):
        raise NotFoundError('no RAW')
    sdk_data.get_recording = no_raw
    views = sdk_data.read_match_dashboard_kpis_bootstrap('m', ['H1', 'H2'])
    assert views['H']['H1']['Goal'] == 0
    assert views['H']['H2']['Goal'] == 1
    assert rpc.queries.count('inputDrafts/m_H/records') == 1
    assert rpc.queries.count('inputDrafts/m_A/records') == 1
    assert all(not path.endswith(('/cards', '/substitutions')) for path in rpc.queries)
    assert rpc.transaction_modes == ['read_only', 'read_only']


def test_setup_bootstrap_returns_saved_setup_without_reading_records_or_kpis(sdk_data):
    from types import SimpleNamespace
    from backend.system.system_firestore import NotFoundError
    rpc = sdk_data.db._firestore_api_internal
    root = rpc.documents['inputDrafts/m_H']
    root['setup'] = {'formationKey': '4-3-3', 'fieldSide': 'left', 'lineup': []}
    root['payload']['status'] = 'H2_done'
    rpc.documents['inputDrafts/m_A'] = {'gmId': 'm', 'side': 'A', 'payload': {**payload(), 'side': 'A'}}
    status = {'rawStatus': None, 'lifecycleStatus': 'H2_done', 'completed': False}
    rpc.documents['matches/m/inputSummaries/current'] = {'inputStatus': {'H': status, 'A': status}}
    sdk_data.get_match = lambda gm_id: SimpleNamespace(homeTeamId='h', awayTeamId='a', leagueId='l', seasonId='s',
        round=1, date='2026.10.15', kickoffTime=None, stadiumId='stadium', matchType='league', score=SimpleNamespace(home=0, away=0))
    sdk_data._get_or_create_input_squads_snapshot = lambda *args: ({'H': [], 'A': []}, True, {})
    def no_raw(*args):
        raise NotFoundError('no RAW')
    sdk_data.get_recording = no_raw
    before = deepcopy(rpc.documents)
    result = sdk_data.build_input_bootstrap('m', 'H')
    assert result['session']['summaryOnly'] is True
    assert result['lobbyState']['H']['revision'] == root.get('revision', 0)
    assert result['lobbyState']['H']['setupRevision'] == root['setup'].get('revision', 0)
    assert result['session']['sharedState']['halfStatus'] == 'H2_done'
    assert result['inputSetup']['H']['formationKey'] == '4-3-3'
    assert result['dashboardKpiHalves'] == []
    assert not any(path.endswith(('/records', '/cards')) for path in rpc.queries)
    assert rpc.queries.count('inputDrafts/m_H/substitutions') == 1
    assert rpc.transaction_modes == ['read_only']
    assert rpc.documents == before


def test_kpi_raw_halves_share_one_read_and_final_total_stays_cached(sdk_data):
    from types import SimpleNamespace
    calls = []
    sdk_data.get_recording = lambda gm_id, side: SimpleNamespace(kpi=SimpleNamespace(model_dump=lambda **kwargs: {'GOAL': 5}))
    def records(gm_id, side):
        calls.append(side)
        return [('one', SimpleNamespace(half='H1', halfSeconds=1, seq=1, act='SH', res='GOAL', area=1,
            playerId=None, shootPosX=None, shootPosY=None, shootDspRange=None, isShot=True))]
    sdk_data.list_records = records
    views = sdk_data.read_match_dashboard_kpis_bootstrap('m', ['H1', 'H2'])
    assert sorted(calls) == ['A', 'H']
    assert views['H']['H1']['Goal'] == 1
    assert views['H']['H2']['Goal'] == 0
    calls.clear()
    assert sdk_data.read_match_dashboard_kpis('m')['H']['Goal'] == 5
    assert calls == []



def test_missing_selected_snapshot_is_not_read_again_for_kpis(sdk_data):
    from backend.system.system_firestore import NotFoundError
    rpc = sdk_data.db._firestore_api_internal
    del rpc.documents['inputDrafts/m_H']
    def no_raw(*args):
        raise NotFoundError('no RAW')
    sdk_data.get_recording = no_raw
    views = sdk_data.read_match_dashboard_kpis_bootstrap('m', ['H1', 'H2'], drafts={'H': None})
    assert views['H']['H1']['Goal'] == views['H']['H2']['Goal'] == 0
    assert all(not name.endswith('inputDrafts/m_H') for name in rpc.reads)
    assert rpc.transaction_modes == ['read_only']


@pytest.mark.parametrize('lifecycle', ['ready', 'final'])
def test_ready_and_final_bootstrap_still_skip_event_reads(sdk_data, lifecycle):
    from types import SimpleNamespace
    rpc = sdk_data.db._firestore_api_internal
    status = {'rawStatus': 'final' if lifecycle == 'final' else None, 'lifecycleStatus': lifecycle, 'completed': lifecycle == 'final'}
    rpc.documents['matches/m/inputSummaries/current'] = {'inputStatus': {'H': status, 'A': status}}
    rpc.documents['inputDrafts/m_H']['setup'] = {'formationKey': '4-3-3', 'fieldSide': 'left', 'lineup': []}
    rpc.documents['inputDrafts/m_H']['payload']['status'] = lifecycle
    sdk_data.get_match = lambda gm_id: SimpleNamespace(homeTeamId='h', awayTeamId='a', leagueId='l', seasonId='s',
        round=1, date='2026.10.15', kickoffTime=None, stadiumId='stadium', matchType='league', score=SimpleNamespace(home=0, away=0))
    sdk_data._get_or_create_input_squads_snapshot = lambda *args: ({'H': [], 'A': []}, True, {})
    sdk_data._final_lobby_session_from_snapshot = lambda *args: {'status': 'ok', 'gmId': 'm', 'side': 'H'}
    result = sdk_data.build_input_bootstrap('m', 'H')
    assert result['dashboardKpiHalves'] == []
    assert not any(path.endswith(('/records', '/cards')) for path in rpc.queries)
    assert rpc.transaction_modes == (['read_only'] if lifecycle == 'ready' else [])
    if lifecycle == 'ready':
        assert result['inputSetup']['H']['formationKey'] == '4-3-3'
        assert result['session']['status'] == 'missing'
    else:
        assert result['inputSetup'] == {'H': None, 'A': None}
        assert rpc.queries == []



@pytest.mark.parametrize('raw_status', [None, 'final'])
def test_queued_summary_batches_latest_raw_and_draft_without_changing_live_score(sdk_data, monkeypatch, raw_status):
    del sdk_data.sync_input_summary_from_draft
    rpc = sdk_data.db._firestore_api_internal
    if raw_status:
        rpc.documents['matches/m/recordings/H'] = {'status': raw_status}
    draft = rpc.documents['inputDrafts/m_H']
    draft['sharedState'] = {'halfStatus': 'H1', 'homeScore': 2, 'awayScore': 3}
    draft['participants'] = {'manager': {'role': 'manager', 'name': 'Manager'}}
    before = deepcopy(rpc.documents)
    updates = []
    sdk_data._update_input_summary_side = lambda *args, **kwargs: updates.append(kwargs)
    tasks = []
    class QueuedPool:
        def submit(self, action): tasks.append(action)
    monkeypatch.setattr(live, '_summary_pool', QueuedPool())
    monkeypatch.setattr(live, '_summary_pending', {})
    monkeypatch.setattr(live, '_summary_running', False)
    live._queue_summary(sdk_data, 'm', 'H')
    assert rpc.read_calls == 0  # Submission/ACK does not run derived reads.
    tasks.pop(0)()
    assert rpc.read_calls == 1 and len(rpc.reads) == 2
    assert rpc.queries == [] and rpc.commits == 0
    state = updates[0]['input_state']
    assert state['rawStatus'] == raw_status
    assert state['lifecycleStatus'] == ('final' if raw_status else 'H1')
    assert state['participants'][0]['role'] == 'manager'
    assert updates[0]['score'] == (None if raw_status == 'final' else {'home': 2})
    assert rpc.documents == before
    # No status survives in a process cache: the next refresh sees new RAW.
    rpc.documents['matches/m/recordings/H'] = {'status': 'final'}
    live._queue_summary(sdk_data, 'm', 'H')
    tasks.pop(0)()
    assert rpc.read_calls == 2 and updates[-1]['input_state']['rawStatus'] == 'final'


@pytest.mark.parametrize('recording_state', [{}, {'status': 'final'}])
def test_summary_reuses_explicit_recording_read_even_when_document_was_missing(sdk_data, recording_state):
    del sdk_data.sync_input_summary_from_draft
    updates = []
    sdk_data._update_input_summary_side = lambda *args, **kwargs: updates.append(kwargs)
    sdk_data.sync_input_summary_from_draft('m', 'H', {'sharedState': {'halfStatus': 'H1'}},
                                          recording_state=recording_state)
    assert sdk_data.db._firestore_api_internal.read_calls == 0
    assert updates[0]['input_state']['rawStatus'] == recording_state.get('status')


@pytest.mark.parametrize('raw_status', [None, 'final'])
def test_bootstrap_without_summary_does_not_reread_fresh_raw_heads(sdk_data, raw_status):
    from types import SimpleNamespace
    rpc = sdk_data.db._firestore_api_internal
    if raw_status:
        rpc.documents['matches/m/recordings/H'] = {'status': raw_status, 'fieldSide': 'left'}
    sdk_data.get_match = lambda _: SimpleNamespace(homeTeamId='h', awayTeamId='a', leagueId='l', seasonId='s',
        round=1, date='2026.10.15', kickoffTime=None, stadiumId=None, matchType='league', score=SimpleNamespace(home=0, away=0))
    sdk_data._get_or_create_input_squads_snapshot = lambda *args: ({'H': [], 'A': []}, True, {})
    sdk_data._final_lobby_session_from_snapshot = lambda *args: {'status': 'ok', 'gmId': 'm', 'side': 'H'}
    before = deepcopy(rpc.documents)
    result = sdk_data.build_input_bootstrap('m', 'H')
    assert result['inputStatus']['H']['rawStatus'] == raw_status
    assert sum(path.endswith('/matches/m/recordings/H') for path in rpc.reads) == 1
    assert not any(path.endswith(('/records', '/cards')) for path in rpc.queries)
    assert rpc.documents == before
    assert rpc.transaction_modes == (['read_only'] if not raw_status else [])


def test_lobby_setup_snapshot_retries_with_a_fresh_consistent_revision(sdk_data, monkeypatch):
    from google.api_core.exceptions import Aborted
    rpc = sdk_data.db._firestore_api_internal
    rpc.documents['inputDrafts/m_H']['setup'] = {'formationKey': '4-3-3', 'fieldSide': 'left', 'lineup': []}
    original = rpc.run_query
    def once(request, **kwargs):
        if rpc.documents['inputDrafts/m_H']['revision'] == 0:
            rpc.documents['inputDrafts/m_H'].update(revision=3, setup={'formationKey': '4-4-2', 'fieldSide': 'right', 'lineup': []})
            raise Aborted('setup changed')
        return original(request, **kwargs)
    monkeypatch.setattr(rpc, 'run_query', once)
    monkeypatch.setattr(live.time, 'sleep', lambda _: None)
    heads, setups = live.read_lobby_snapshot(sdk_data, 'm')
    assert heads['H']['revision'] == 3
    assert setups['H']['formationKey'] == '4-4-2'
    assert setups['H']['fieldSide'] == 'right'
    assert rpc.transaction_modes == ['read_only', 'read_only']
    assert not any(path.endswith(('/records', '/cards')) for path in rpc.queries)


def _score_command(key, home, away, *, status='H1', seconds=99, base=0):
    body = payload([record('goal')])
    body.update(homeScore=home, awayScore=away, status=status, halves={'H1': {'seconds': seconds}, 'H2': {'seconds': 0}})
    return DraftWriteRequest(commandId=key, baseRevision=base, roomEpoch=0, payload=body,
        clientState={'seconds': seconds, 'h1Seconds': seconds, 'halfStatus': status, 'homeScore': home, 'awayScore': away},
        syncScope='state_records', scoreOnly=True)


@pytest.mark.parametrize('uid', ['p', 'a'])
def test_score_only_correction_changes_score_but_never_the_clock(data, uid):
    live.execute_command(data, 'm', 'H', 'draft', DraftWriteRequest(commandId='done', baseRevision=0, roomEpoch=0,
            payload={**payload(), 'status': 'H1_done', 'halves': {'H1': {'seconds': 2700}, 'H2': {'seconds': 0}}},
            clientState={'seconds': 2700, 'h1Seconds': 2700, 'halfStatus': 'H1_done'}, syncScope='state'), 'p')
    # The correction screen's own clock (H1, 99s) must not replace the finished half.
    live.execute_command(data, 'm', 'H', 'draft', _score_command('goal', 1, 0, base=1), uid)
    draft = data.get_input_draft('m', 'H')
    assert (draft['sharedState']['homeScore'], draft['sharedState']['awayScore']) == (1, 0)
    assert draft['sharedState']['halfStatus'] == 'H1_done'
    assert draft['sharedState']['h1Seconds'] == 2700
    assert draft['payload']['status'] == 'H1_done'
    assert draft['status'] == 'H1_done'
    assert draft['payload']['homeScore'] == 1
