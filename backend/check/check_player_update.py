"""Player source selection and atomic contract reconciliation regressions."""

from copy import deepcopy
from functools import wraps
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
    def apply(_db, pid, _profile, contracts, _actor, _today, *, season):
        assert season == '2026-2027'
        captured[pid] = next(iter(contracts.values()))
        return dict.fromkeys(player_update.COUNTERS, 0)
    monkeypatch.setattr(player_update, '_apply_player', apply)
    result = apply_player_update('2026-2027', 'tester', source=source, db=db)
    assert result['playersTotal'] == 2
    assert result['rowsByLeague'] == {'EPL': 1, 'LALIGA': 1}
    assert {contract['leagueId']: contract['teamId'] for contract in captured.values()} == {
        'EPL': 'EN_TEAM', 'LALIGA': 'ES_TEAM',
    }


PID = '0000006031'
ROOT = f'players/{PID}'
OLD = f'{ROOT}/contracts/S-AC_2025-06-30'
NEW = f'{ROOT}/contracts/S-AC_2026-08-01'


def source_row(start, end, **values):
    return {
        'p_id': 6031, 'p_name': 'Current Player', 'p_name_full': 'Current Player',
        'p_birth': '2000.01.01', 't_code': 'S-AC',
        'pt_begin': start, 'pt_end': end, 'pt_num': 14, 'pt_pos': 'DF',
        **values,
    }


def source_with_rows(rows):
    source = MagicMock(project='aifootballx')
    query = source.collection.return_value.where.return_value.where.return_value.select.return_value
    query.stream.side_effect = [[], [
        SimpleNamespace(id=row.get('__source_id', f'row-{row["pt_begin"]}'), to_dict=lambda row=row: row)
        for row in rows
    ]]
    return source


@pytest.fixture
def contract_db(monkeypatch):
    """Stage writes until the transaction succeeds; never connect to Firestore."""
    documents = {
        ROOT: {'name': 'Current Player', 'nameFull': 'Current Player', 'birth': '2000.01.01',
               'currentTeamId': 'S-AC', 'currentNo': '13', 'currentPos': 'DF'},
        OLD: {'teamId': 'S-AC', 'leagueId': 'LALIGA', 'competitionType': 'league',
              'from': '2025-06-30', 'to': None, 'no': '13', 'pos': 'DF',
              'createdBy': 'legacy-import',
              'sourcePlayerDocuments': ['aifootballx/Player/row-2025.06.30']},
        f'{ROOT}/contracts/national': {
            'teamId': 'ESP', 'competitionType': 'national', 'from': '2025-01-01', 'to': None,
        },
        'teams/S-AC': {'name': 'Athletic'},
        f'teams/S-AC/squad/{PID}': {
            'name': 'Current Player', 'no': '13', 'pos': 'DF',
            'contractId': 'S-AC_2025-06-30', 'since': '2025-06-30',
        },
    }
    db = MagicMock(project='jpd-did')
    refs, collections = {}, {}

    def snapshot(path):
        return SimpleNamespace(
            id=path.split('/')[-1], reference=reference(path), exists=path in documents,
            to_dict=lambda: deepcopy(documents.get(path)),
        )

    def reference(path):
        if path not in refs:
            ref = refs[path] = MagicMock(path=path, id=path.split('/')[-1])
            ref.collection.side_effect = lambda name: collection(f'{path}/{name}')
            def get(transaction=None, **kwargs):
                if transaction is not None:
                    assert not transaction.set.called and not transaction.delete.called
                return snapshot(path)
            ref.get.side_effect = get
            parts = path.split('/')
            ref.parent = SimpleNamespace(
                id=parts[-2], parent=reference('/'.join(parts[:-2])) if len(parts) > 2 else None,
            )
        return refs[path]

    def collection(path):
        if path not in collections:
            col = collections[path] = MagicMock()
            col.document.side_effect = lambda key: reference(f'{path}/{key}')
            def stream(transaction=None):
                if transaction is not None:
                    assert not transaction.set.called and not transaction.delete.called
                return [snapshot(key) for key in documents if key.rsplit('/', 1)[0] == path]
            col.stream.side_effect = stream
        return collections[path]

    class ContractQuery:
        def __init__(self, filters=()):
            self.filters = filters

        def where(self, *, filter):
            return ContractQuery((*self.filters, filter))

        def select(self, fields):
            return self

        def stream(self, **kwargs):
            def matches(data, item):
                value = data.get(item.field_path)
                if item.op_string == 'in':
                    return value in item.value
                if item.op_string == '==' or item.value is None:
                    return value == item.value
                if value is None:
                    return False
                return value >= item.value if item.op_string == '>=' else value <= item.value
            return [snapshot(path) for path, data in documents.items()
                    if '/contracts/' in path and all(matches(data, item) for item in self.filters)]

    def transactional(fn):
        @wraps(fn)
        def run(tx):
            result = fn(tx)
            for call in tx.set.call_args_list:
                ref, values = call.args
                documents[ref.path] = {**documents.get(ref.path, {}), **deepcopy(values)}
            for call in tx.delete.call_args_list:
                documents.pop(call.args[0].path, None)
            return result
        return run

    db.collection.side_effect = collection
    db.collection_group.side_effect = lambda name: ContractQuery()
    db.get_all.side_effect = lambda refs, **kwargs: [snapshot(ref.path) for ref in refs]
    db.transaction.side_effect = lambda: MagicMock()
    monkeypatch.setattr(player_update.firestore, 'transactional', transactional)
    return db, documents


@pytest.mark.parametrize('legacy_dots', [False, True])
@pytest.mark.parametrize('linked', [False, True])
def test_closing_previous_contract_and_starting_next_contract_are_atomic(contract_db, legacy_dots, linked):
    db, documents = contract_db
    if not linked:
        documents[OLD].pop('sourcePlayerDocuments')
    if legacy_dots:
        documents[OLD]['from'] = '2025.06.30'
    protected = deepcopy(documents[f'{ROOT}/contracts/national'])
    source = source_with_rows([
        source_row('2026.08.01', '9999.99.99'),
        source_row('2025.06.30', '2026.07.31', pt_num=13),
    ])
    result = apply_player_update('2026-2027', 'tester', source=source, db=db)
    assert result['issues'] == []
    assert result['contractsUpdated'] == result['contractsCreated'] == 1
    assert documents[OLD]['to'] == ('2026.07.31' if legacy_dots else '2026-07-31')
    assert documents[OLD]['createdBy'] == 'legacy-import'
    assert documents[NEW]['from'] == '2026-08-01' and documents[NEW]['to'] is None
    assert documents[ROOT]['currentNo'] == '14'
    assert documents[f'teams/S-AC/squad/{PID}']['contractId'] == 'S-AC_2026-08-01'
    assert f'playerRegistrationRosterVersions/S-AC' in documents
    assert documents[f'{ROOT}/contracts/national'] == protected


def test_provided_old_history_is_imported_with_its_explicit_period(contract_db):
    db, documents = contract_db
    source = source_with_rows([
        source_row('2026.08.01', '9999.99.99'),
        source_row('2025.06.30', '2026.07.31', pt_num=13),
        source_row('2023.08.19', '2024.08.28', pt_num=78, p_height=187),
    ])
    result = apply_player_update('2026-2027', 'tester', source=source, db=db)
    assert result['issues'] == []
    history = documents[f'{ROOT}/contracts/S-AC_2023-08-19']
    assert history['from'] == '2023-08-19' and history['to'] == '2024-08-28'
    assert history['no'] == '78'
    assert documents[ROOT]['height'] == 187
    assert documents[ROOT]['name'] == 'Current Player'


@pytest.mark.parametrize('end', [None, '2026.08.15'])
def test_real_overlap_still_blocks_all_player_writes(contract_db, end):
    db, documents = contract_db
    before = deepcopy(documents)
    source = source_with_rows([
        source_row('2026.08.01', '9999.99.99'),
        source_row('2025.06.30', end, pt_num=13),
    ])
    result = apply_player_update('2026-2027', 'tester', source=source, db=db)
    assert result['playersSkipped'] == 1
    assert '겹칩니다' in result['issues'][0]['reason']
    assert documents == before


@pytest.mark.parametrize('old_end', [None, '2026-06-30', '2026.07.31'])
def test_fast_path_checks_historical_closures_even_when_new_contract_already_matches(contract_db, monkeypatch, old_end):
    db, documents = contract_db
    documents[ROOT]['currentNo'] = '14'
    documents[OLD]['to'] = old_end
    documents[NEW] = {
        'teamId': 'S-AC', 'leagueId': 'LALIGA', 'competitionType': 'league',
        'from': '2026-08-01', 'to': None, 'no': '14', 'pos': 'DF',
        'sourcePlayerDocuments': ['aifootballx/Player/row-2026.08.01'],
    }
    documents[f'teams/S-AC/squad/{PID}'].update(
        no='14', contractId='S-AC_2026-08-01', since='2026-08-01',
    )
    monkeypatch.setattr(player_update, 'PREFETCH_MIN_PLAYERS', 1)
    source = source_with_rows([
        source_row('2026.08.01', '9999.99.99'),
        source_row('2025.06.30', '2026.07.31', pt_num=13),
    ])
    result = apply_player_update('2026-2027', 'tester', source=source, db=db)
    assert result['issues'] == []
    already_closed = old_end == '2026.07.31'
    assert result['fastPathUnchanged'] == int(already_closed)
    assert result['contractsUpdated'] == int(not already_closed)
    assert player_update.normalize_legacy_contract_end(documents[OLD]['to']) == '2026-07-31'


@pytest.mark.parametrize('fast_path', [False, True])
def test_historical_start_correction_updates_existing_document_and_keeps_references(contract_db, monkeypatch, fast_path):
    db, documents = contract_db
    documents[OLD]['to'] = '2026-07-31'
    # The current contract already exists, so only the historical date differs.
    documents[NEW] = {
        'teamId': 'S-AC', 'leagueId': 'LALIGA', 'competitionType': 'league',
        'from': '2026-08-01', 'to': None, 'no': '14', 'pos': 'DF',
        'sourcePlayerDocuments': ['aifootballx/Player/row-2026.08.01'],
    }
    if fast_path:
        monkeypatch.setattr(player_update, 'PREFETCH_MIN_PLAYERS', 1)
    source = source_with_rows([
        source_row('2025.06.29', '2026.07.31', pt_num=13, __source_id='row-2025.06.30'),
        source_row('2026.08.01', '9999.99.99'),
    ])
    result = apply_player_update('2026-2027', 'tester', source=source, db=db)
    assert result['issues'] == []
    assert result['contractsUpdated'] == 1 and result['contractsCreated'] == 0
    assert result['fastPathUnchanged'] == 0
    assert documents[OLD]['from'] == '2025-06-29'
    assert documents[OLD]['createdBy'] == 'legacy-import'
    assert f'{ROOT}/contracts/S-AC_2025-06-29' not in documents


def test_current_start_correction_changes_squad_since_without_creating_duplicate(contract_db):
    db, documents = contract_db
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.29', '9999.99.99', pt_num=13, __source_id='row-2025.06.30'),
    ]))
    assert result['issues'] == []
    assert result['contractsUpdated'] == 1 and result['contractsCreated'] == 0
    assert documents[OLD]['from'] == '2025-06-29'
    squad = documents[f'teams/S-AC/squad/{PID}']
    assert squad['since'] == '2025-06-29'
    assert squad['contractId'] == 'S-AC_2025-06-30'


def test_historical_changes_apply_when_player_has_no_in_season_contract(contract_db):
    db, documents = contract_db
    documents[OLD]['to'] = '2026-06-30'
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.30', '2026.06.29', pt_num=15, pt_pos='MF'),
    ]))
    assert result['issues'] == []
    assert result['playersProcessed'] == 1
    assert result['contractsUpdated'] == 1
    assert documents[OLD]['to'] == '2026-06-29'
    assert documents[OLD]['no'] == '15' and documents[OLD]['pos'] == 'MF'
    assert documents[ROOT]['currentTeamId'] is None
    assert f'teams/S-AC/squad/{PID}' not in documents


def test_ambiguous_start_correction_does_not_choose_a_contract_or_write(contract_db):
    db, documents = contract_db
    documents[OLD]['to'] = '2026-07-31'
    documents[f'{ROOT}/contracts/another'] = {
        **documents[OLD], 'from': '2025-07-01', 'sourcePlayerDocuments': [],
    }
    before = deepcopy(documents)
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.29', '2026.07.31', pt_num=13),
    ]))
    assert result['playersSkipped'] == 1
    assert '식별할 수 없습니다' in result['issues'][0]['reason']
    assert documents == before


def test_start_correction_that_overlaps_another_contract_is_rejected(contract_db):
    db, documents = contract_db
    documents[f'{ROOT}/contracts/preceding'] = {
        **documents[OLD], 'from': '2024-01-01', 'to': '2025-06-28', 'sourcePlayerDocuments': [],
    }
    before = deepcopy(documents)
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.27', '9999.99.99', pt_num=13),
    ]))
    assert result['playersSkipped'] == 1
    assert '겹' in result['issues'][0]['reason']
    assert documents == before


def test_missing_historical_match_cannot_relabel_old_open_contract_as_renewal(contract_db):
    db, documents = contract_db
    before = deepcopy(documents)
    # Both boundaries changed on the previous row; the open end alone must not
    # bind the new August contract to the still-open June target.
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.29', '2026.07.31', pt_num=13),
        source_row('2026.08.01', '9999.99.99'),
    ]))
    assert result['playersSkipped'] == 1
    assert '식별할 수 없습니다' in result['issues'][0]['reason']
    assert documents == before


@pytest.mark.parametrize('previous_height', [None, 0, 180])
def test_new_height_and_foot_update_existing_player_without_recreating_contract(contract_db, previous_height):
    db, documents = contract_db
    documents[ROOT].update(height=previous_height, foot='L')
    before_contract = deepcopy(documents[OLD])
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.30', '9999.99.99', pt_num=13, p_height=187, p_foot='R'),
    ]))
    assert result['issues'] == []
    assert result['playersUpdated'] == 1 and result['playersCreated'] == 0
    assert result['contractsCreated'] == result['contractsUpdated'] == 0
    assert documents[ROOT]['height'] == 187 and documents[ROOT]['foot'] == 'R'
    assert documents[OLD] == before_contract


@pytest.mark.parametrize('ended', [False, True])
def test_source_document_link_handles_team_and_both_date_changes(contract_db, monkeypatch, ended):
    db, documents = contract_db
    documents['teams/S-AT'] = {'name': 'Atletico'}
    monkeypatch.setattr(player_update, 'PREFETCH_MIN_PLAYERS', 1)
    # Keep the same source document while editing every contract value.
    row = source_row(
        '2025.06.29', '2026.06.29' if ended else '2027.07.31',
        __source_id='row-2025.06.30', t_code='S-AT', pt_num=15, pt_pos='MF',
    )
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([row]))
    assert result['issues'] == []
    assert result['contractsCreated'] == 0 and result['contractsUpdated'] == 1
    assert documents[OLD]['teamId'] == 'S-AT'
    assert documents[OLD]['from'] == '2025-06-29'
    assert documents[OLD]['to'] == ('2026-06-29' if ended else '2027-07-31')
    assert documents[OLD]['no'] == '15' and documents[OLD]['pos'] == 'MF'
    assert documents[OLD]['createdBy'] == 'legacy-import'
    assert f'teams/S-AC/squad/{PID}' not in documents
    if not ended:
        assert documents[ROOT]['currentTeamId'] == 'S-AT'
        assert documents[f'teams/S-AT/squad/{PID}']['contractId'] == 'S-AC_2025-06-30'
        assert documents[f'teams/S-AT/squad/{PID}']['since'] == '2025-06-29'
    else:
        assert documents[ROOT]['currentTeamId'] is None
    assert 'playerRegistrationRosterVersions/S-AC' in documents
    assert 'playerRegistrationRosterVersions/S-AT' in documents
    repeated = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([row]))
    assert repeated['issues'] == [] and repeated['fastPathUnchanged'] == 1
    assert repeated['contractsUpdated'] == repeated['contractsCreated'] == 0


def test_explicit_contract_id_rebinds_reuploaded_row_without_guessing_dates(contract_db):
    db, documents = contract_db
    documents[OLD].pop('sourcePlayerDocuments')
    documents['teams/S-AT'] = {'name': 'Atletico'}
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.29', '2027.07.31', t_code='S-AT', pt_num=15,
                   DID_CONTRACT_ID='S-AC_2025-06-30', __source_id='reuploaded-row'),
    ]))
    assert result['issues'] == []
    assert result['contractsCreated'] == 0 and result['contractsUpdated'] == 1
    assert documents[OLD]['from'] == '2025-06-29' and documents[OLD]['teamId'] == 'S-AT'
    assert documents[OLD]['sourcePlayerDocuments'] == ['aifootballx/Player/reuploaded-row']
    assert '_didContractId' not in documents[OLD]


def test_equal_end_alone_never_relabels_an_unlinked_history(contract_db):
    db, documents = contract_db
    documents[OLD]['to'] = '2026-07-31'
    documents[OLD].pop('sourcePlayerDocuments')
    before = deepcopy(documents)
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.29', '2026.07.31', pt_num=13),
    ]))
    assert result['playersSkipped'] == 1
    assert result['issues'][0]['sourceDocuments'] == 'row-2025.06.29'
    assert documents == before


def test_excel_number_periods_are_kept_even_when_both_ended_before_season(contract_db):
    db, documents = contract_db
    documents[OLD].update(
        {'from': '2023-12-17', 'no': '78', 'sourcePlayerDocuments': ['aifootballx/Player/row-2023.12.17']},
    )
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2023.12.17', '2025.07.31', pt_num=78),
        source_row('2025.08.01', '2026.07.16', pt_num=52),
    ]))
    assert result['issues'] == []
    assert documents[OLD]['to'] == '2025-07-31' and documents[OLD]['no'] == '78'
    later = documents[f'{ROOT}/contracts/S-AC_2025-08-01']
    assert later['from'] == '2025-08-01' and later['to'] == '2026-07-16' and later['no'] == '52'
    assert documents[ROOT]['currentTeamId'] is None


def test_future_excel_period_is_saved_without_changing_its_dates_or_current_number(contract_db):
    db, documents = contract_db
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.30', '2098.07.31', pt_num=13),
        source_row('2098.08.01', '9999.99.99', pt_num=52),
    ]))
    assert result['issues'] == []
    assert documents[OLD]['to'] == '2098-07-31'
    assert documents[f'{ROOT}/contracts/S-AC_2098-08-01']['from'] == '2098-08-01'
    assert documents[ROOT]['currentNo'] == '13'


def test_overlapping_excel_boundary_is_reported_without_adjusting_end(contract_db):
    db, documents = contract_db
    before = deepcopy(documents)
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.30', '2026.08.01', pt_num=13),
        source_row('2026.08.01', '9999.99.99', pt_num=52),
    ]))
    assert result['playersSkipped'] == 1
    assert '원본 계약 기간' in result['issues'][0]['reason']
    assert documents == before


def test_zero_number_is_a_supplied_value_not_an_unchanged_field(contract_db):
    db, documents = contract_db
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.30', '9999.99.99', pt_num=0),
    ]))
    assert result['issues'] == [] and documents[OLD]['no'] == '0'
    assert documents[ROOT]['currentNo'] == '0'


def test_null_optional_source_link_can_be_bootstrapped(contract_db):
    db, documents = contract_db
    documents[OLD]['sourcePlayerDocuments'] = None
    result = apply_player_update('2026-2027', 'tester', db=db, source=source_with_rows([
        source_row('2025.06.30', '9999.99.99', pt_num=13),
    ]))
    assert result['issues'] == []
    assert documents[OLD]['sourcePlayerDocuments'] == ['aifootballx/Player/row-2025.06.30']
