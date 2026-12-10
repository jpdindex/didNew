"""Fixture-date rosters use explicit history periods, including cache refreshes."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend.system.system_firestore import BackendError, JpdDidData
from backend.check.check_player_requests import MemoryDB


def roster_data(rows):
    data = object.__new__(JpdDidData)
    data.db = MagicMock()
    snapshots = []
    for collection, pid, ident, values in rows:
        parent = SimpleNamespace(id=pid, parent=SimpleNamespace(id=collection))
        snapshots.append(SimpleNamespace(
            id=ident, reference=SimpleNamespace(parent=SimpleNamespace(parent=parent)),
            to_dict=lambda values=values: values,
        ))
    query = data.db.collection_group.return_value.where.return_value.limit.return_value
    query.stream.return_value = snapshots
    data.db.get_all.return_value = [SimpleNamespace(
        id='P', exists=True, to_dict=lambda: {'name': 'Proctor'},
    )]
    return data


@pytest.mark.parametrize('match_date,number', [
    ('2025.07.31', '78'), ('2025-08-01', '52'), ('2026-07-16', '52'),
    ('2026-07-17', None),
])
def test_fixture_uses_the_number_effective_on_its_date(match_date, number):
    data = roster_data([
        ('players', 'P', 'old', {'teamId': 'E-AV', 'from': '2023.12.17', 'to': '2025.07.31', 'no': '78'}),
        ('players', 'P', 'new', {'teamId': 'E-AV', 'from': '2025-08-01', 'to': '2026-07-16', 'no': '52'}),
        ('coaches', 'P', 'coach', {'teamId': 'E-AV', 'from': '2000-01-01', 'to': None, 'no': '99'}),
        ('players', 'P', 'national', {'teamId': 'E-AV', 'competitionType': 'national',
                                     'from': '2000-01-01', 'to': None, 'no': '9'}),
    ])
    players = data.list_players_for_team('E-AV', match_date=match_date, league_id='EPL')
    assert [value['no'] for _, value in players] == ([] if number is None else [number])


def test_roster_rejects_multiple_effective_periods_instead_of_picking_latest():
    data = roster_data([
        ('players', 'P', 'old', {'teamId': 'E-AV', 'from': '2025.01.01', 'to': None, 'no': '78'}),
        ('players', 'P', 'new', {'teamId': 'E-AV', 'from': '2025.08.01', 'to': None, 'no': '52'}),
    ])
    with pytest.raises(BackendError) as error:
        data.list_players_for_team('E-AV', match_date='2025-08-01', league_id='EPL')
    assert error.value.code == 'ambiguous_match_contract'


@pytest.mark.parametrize('end', [None, '9999.99.99'])
def test_open_ended_dates_have_the_same_roster_meaning(end):
    assert JpdDidData._contract_covers_match_date({'from': '2025.08.01', 'to': end}, '2026-12-10')


def test_malformed_contract_dates_are_not_treated_as_valid_boundaries():
    with pytest.raises(BackendError) as error:
        JpdDidData._contract_covers_match_date({'from': '2025-01-01', 'to': '2026.06.31'}, '2026-06-01')
    assert error.value.code == 'invalid_match_contract_date'


@pytest.mark.parametrize('eligible', [False, True])
def test_imported_roster_refresh_reads_contracts_not_old_snapshot(eligible):
    data = object.__new__(JpdDidData)
    data.db = MemoryDB()
    match = SimpleNamespace(date='2025-08-01', leagueId='EPL', homeTeamId='T', awayTeamId='A',
                            score=SimpleNamespace(home=0, away=0))
    lineup = SimpleNamespace(no='78', name='Proctor', pos='GK', slot='gk', order=1, type='START',
                             inHalf=None, inSeconds=None, outHalf=None, outSeconds=None)
    recording = SimpleNamespace(lineup={'P': lineup}, formationKey='4-3-3', fieldSide='left',
                                inputMode='분석', halves={})
    data._legacy_recordings = lambda _: {'H': recording}
    data._legacy_lineup_fingerprint = lambda _: 'unchanged-raw'
    reads = []
    def players(team, *, match_date, league_id):
        reads.append((team, match_date))
        return [('P', {'name': 'Proctor', 'no': '52', 'pos': 'GK'})] if team == 'T' and eligible else []
    data.list_players_for_team = players
    path = 'matches/M/inputSnapshots/squads'
    data.db.documents[path] = {
        'schemaVersion': 3, 'rosterPolicyVersion': 1, 'source': data._input_squad_source(match),
        'registrationRosterVersions': {'T': 0, 'A': 0},
        'H': [{'playerId': 'P', 'name': 'Proctor', 'no': '78', 'pos': 'GK'}], 'A': [],
    }
    raw_path = 'matches/M/recordings/H'
    data.db.documents[raw_path] = {'lineup': {'P': {'no': '78'}}, 'records': ['untouched']}
    before = deepcopy(data.db.documents[raw_path])
    assert data._get_or_create_input_squads_snapshot('M', match)[1] is True
    assert not reads
    data.db.documents['playerRegistrationRosterVersions/T'] = {'version': 1}
    squads, cached, snapshot = data._get_or_create_input_squads_snapshot('M', match)
    assert cached is False and ('T', '2025-08-01') in reads
    assert [player['no'] for player in squads['H']] == (['52'] if eligible else [])
    if not eligible:
        assert 'contract_missing:P' in snapshot['legacyLineup']['H']['issues']
        assert snapshot['legacyLineup']['H']['lineup'][0]['no'] == '78'
    assert data.db.documents[raw_path] == before
    assert data._get_or_create_input_squads_snapshot('M', match)[1] is True
