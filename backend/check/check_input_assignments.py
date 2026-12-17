from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from backend.system import system_firestore as store
from backend.system.system_firestore import BackendError, JpdDidData


def draft_data():
    return {
        'gmId': 'match-1', 'side': 'H', 'primaryUid': 'primary',
        'participants': {
            'primary': {'role': 'primary', 'name': '주 분석관'},
            'assistant': {'role': 'assistant', 'name': '부 분석관'},
        },
        'sharedState': {'halfStatus': 'H1'}, 'payload': {'status': 'H1', 'records': [{'id': 'record-1'}]},
        'clientState': {'saved': True}, 'revision': 3,
    }


@pytest.mark.parametrize('role', ['assistant', 'manager'])
def test_started_assignment_lists_removable_role_and_keeps_primary_visible(role):
    data = object.__new__(JpdDidData)
    snapshot = Mock()
    document = draft_data()
    document['participants']['assistant']['role'] = role
    snapshot.to_dict.return_value = document
    snapshot.reference = Mock()
    data.db = Mock()
    data.db.collection.return_value.stream.return_value = [snapshot]
    data.db.collection_group.return_value.select.return_value.stream.return_value = []
    data.get_documents_by_ids = lambda collection, ids: {
        'match-1': {'homeTeamId': 'home', 'awayTeamId': 'away', 'date': '2026.12.14'}
    } if collection == 'matches' else {}
    data._draft_has_records = Mock(return_value=True)

    rows = data.list_input_assignments()

    assert len(rows) == 1 and rows[0]['started'] is True
    assert [person['role'] for person in rows[0]['participants']] == ['primary', role]


@pytest.mark.parametrize('role', ['assistant', 'manager'])
def test_started_assignment_releases_secondary_role_without_clearing_input(monkeypatch, role):
    from backend.api.api_match_input import _draft_recorders

    original = draft_data()
    original['participants']['assistant']['role'] = role
    original['setup'] = {'formationKey': '4-3-3', 'lineup': [{'playerId': 'player-1'}]}
    snapshot = Mock(exists=True)
    snapshot.to_dict.return_value = deepcopy(original)
    reference = Mock()
    reference.get.return_value = snapshot
    transaction = Mock()
    data = object.__new__(JpdDidData)
    data.db = Mock()
    data.db.collection.return_value.document.return_value = reference
    data.db.transaction.return_value = transaction
    data._draft_has_records = Mock(return_value=True)
    data.sync_input_summary_from_draft = Mock()
    monkeypatch.setattr(store.firestore, 'transactional', lambda function: function)

    result = data.release_input_assignment('match-1', 'H', user_id='assistant', released_by='admin')

    assert result['participants'] == {'primary': original['participants']['primary']}
    assert result['payload'] == original['payload']
    assert result['clientState'] == original['clientState']
    assert result['setup'] == original['setup']
    assert result['revision'] == original['revision']
    assert 'assistant' not in _draft_recorders(result)[0]
    assert set(transaction.update.call_args.args[1]) == {'participants', 'primaryUid', 'updatedAt', 'updatedBy'}
    with pytest.raises(BackendError) as error:
        data.release_input_assignment('match-1', 'H', user_id='primary', released_by='admin')
    assert error.value.code == 'assignment_started'
    # A secondary role must not bypass protection when it owns the primary seat.
    snapshot.to_dict.return_value = {**deepcopy(original), 'primaryUid': 'assistant'}
    transaction.reset_mock()
    with pytest.raises(BackendError) as error:
        data.release_input_assignment('match-1', 'H', user_id='assistant', released_by='admin')
    assert error.value.code == 'assignment_started'
    transaction.update.assert_not_called()


def test_analyst_dashboard_excludes_management_account(monkeypatch):
    monkeypatch.setattr(store, '_management_recorder_uid', lambda: 'admin')
    reference = Mock()
    reference.parent.parent.id = 'match-1'
    snapshot = Mock(id='H', reference=reference)
    snapshot.to_dict.return_value = {
        'status': 'final', 'createdAt': datetime(2026, 12, 14, tzinfo=timezone.utc),
        'recorders': {'admin': {'name': '관리자', 'rank': 'main'}, 'analyst': {'name': '분석관', 'rank': 'sub'}},
        'kpi': {'DAP': 3},
    }
    data = object.__new__(JpdDidData)
    data.db = Mock()
    data.db.collection_group.return_value.select.return_value.stream.return_value = [snapshot]
    documents = {
        'matches': {'match-1': {'date': '2026.12.14', 'leagueId': 'EPL', 'seasonId': '20262027',
                               'round': 15, 'homeTeamId': 'home', 'awayTeamId': 'away'}},
        'teams': {'home': {'name': '홈'}, 'away': {'name': '원정'}},
        'recorders': {'admin': {'name': '관리자'}, 'analyst': {'name': '분석관'}},
        'leagues': {'EPL': {'name': '프리미어리그'}},
    }
    data.get_documents_by_ids = lambda collection, ids: {
        key: value for key, value in documents[collection].items() if key in ids
    }

    dashboard = data.build_analyst_dashboard()

    assert dashboard['summary']['analystCount'] == 1
    assert [analyst['uid'] for analyst in dashboard['analysts']] == ['analyst']
    assert dashboard['analysts'][0]['teamInputs'] == 1


@pytest.mark.parametrize('rank, role', [('sub', 'assistant'), ('manager', 'manager')])
def test_final_assignment_lists_raw_without_draft(rank, role):
    data = object.__new__(JpdDidData)
    snapshot = Mock(id='H')
    snapshot.reference.parent.parent.id = 'match-1'
    snapshot.reference.parent.parent.parent.id = 'matches'
    snapshot.to_dict.return_value = {'status': 'final', 'recorders': {
        'primary': {'rank': 'main', 'name': '주 분석관'},
        'assistant': {'rank': rank, 'name': '배정 인원'},
    }}
    data.db = Mock()
    data.db.collection.return_value.stream.return_value = []
    data.db.collection_group.return_value.select.return_value.stream.return_value = [snapshot]
    data.get_documents_by_ids = lambda collection, ids: {'match-1': {'homeTeamId': 'home', 'awayTeamId': 'away'}} if collection == 'matches' else {}
    rows = data.list_input_assignments()
    assert len(rows) == 1 and rows[0]['completed'] is True
    assert [entry['role'] for entry in rows[0]['participants']] == ['primary', role]


@pytest.mark.parametrize('rank', ['sub', 'main', 'manager'])
def test_final_release_changes_only_secondary_roster(monkeypatch, rank):
    data = object.__new__(JpdDidData)
    data.db = Mock()
    draft = data.db.collection.return_value.document.return_value
    draft.get.return_value = Mock(exists=True)
    draft.get.return_value.to_dict.return_value = draft_data()
    raw = draft.collection.return_value.document.return_value
    raw.get.return_value.to_dict.return_value = {'status': 'final', 'recorders': {
        'primary': {'rank': 'main'}, 'assistant': {'rank': rank}}}
    data.sync_input_summary_from_recording = Mock()
    data._input_summary_reference = Mock()
    data._input_summary_reference.return_value.get.return_value.to_dict.return_value = {'score': {'home': 2, 'away': 1}}
    monkeypatch.setattr(store.firestore, 'transactional', lambda function: function)
    if rank not in {'sub', 'manager'}:
        with pytest.raises(BackendError) as error:
            data.release_input_assignment('match-1', 'H', user_id='assistant', released_by='admin')
        assert error.value.code == 'assignment_started'
        data.db.transaction.return_value.update.assert_not_called()
        return
    result = data.release_input_assignment('match-1', 'H', user_id='assistant', released_by='admin')
    assert set(result['recorders']) == {'primary'}
    calls = data.db.transaction.return_value.update.call_args_list
    assert calls[0].args == (raw, {'recorders': {'primary': {'rank': 'main'}}, 'recorderIds': ['primary']})
    assert 'assistant' not in calls[1].args[1]['participants']
    assert 'payload' not in calls[1].args[1]
    data.sync_input_summary_from_recording.assert_called_once_with('match-1', 'H',
        recorders={'primary': {'rank': 'main'}}, score={'home': 2, 'away': 1})
