"""League selection must reach the source query and contract output."""

from unittest.mock import MagicMock
from types import SimpleNamespace

import pytest

from backend.build.build_player_update import _source_contract, apply_player_update
from backend.build import build_player_update as player_update
from backend.system.system_firestore import BackendError


def test_laliga_contract_uses_selected_league_and_did_team_id():
    contract = _source_contract({
        't_code': 'ES_TEAM', 'pt_begin': '2026-08-01', 'pt_end': None,
        'pt_num': '9', 'pt_pos': 'FW',
    }, '2026-2027', 'LALIGA')
    assert contract['teamId'] == 'ES_TEAM'
    assert contract['leagueId'] == 'LALIGA'


def test_player_update_queries_both_supported_leagues():
    source, db = MagicMock(), MagicMock()
    source.project, db.project = 'aifootballx', 'jpd-did'
    source.collection.return_value.where.return_value.select.return_value.stream.return_value = []
    with pytest.raises(BackendError, match='EPL/LALIGA Player'):
        apply_player_update('2026-2027', 'tester', source=source, db=db)
    filters = [call.kwargs['filter'] for call in source.collection.return_value.where.return_value.where.call_args_list]
    assert {item.value for item in filters if item.field_path == 'l_code'} == {'EPL', 'LALIGA'}


def test_player_update_passes_each_league_to_its_contract(monkeypatch):
    source, db = MagicMock(), MagicMock()
    source.project, db.project = 'aifootballx', 'jpd-did'
    def document(pid, team):
        return SimpleNamespace(id=pid, to_dict=lambda: {
            'p_id': pid, 'p_name': f'Player {pid}', 'p_name_full': f'Player {pid}',
            'p_birth': '2000-01-01', 't_code': team,
            'pt_begin': '2026-08-01', 'pt_end': None,
        })
    query = source.collection.return_value.where.return_value.where.return_value.select.return_value
    query.stream.side_effect = [[document('1', 'EN_TEAM')], [document('2', 'ES_TEAM')]]
    captured = {}
    def apply(_db, pid, _profile, contracts, _actor, _today):
        captured[pid] = next(iter(contracts.values()))
        return dict.fromkeys(player_update.COUNTERS, 0)
    monkeypatch.setattr(player_update, '_apply_player', apply)
    result = apply_player_update('2026-2027', 'tester', source=source, db=db)
    assert result['playersTotal'] == 2
    assert result['rowsByLeague'] == {'EPL': 1, 'LALIGA': 1}
    assert {contract['leagueId']: contract['teamId'] for contract in captured.values()} == {
        'EPL': 'EN_TEAM', 'LALIGA': 'ES_TEAM',
    }
